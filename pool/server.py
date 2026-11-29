#!/usr/bin/env python3
"""Lazarus public mining-pool dashboard. Scrapes DATUM + Knots; no admin UI exposed."""
from __future__ import annotations

import contextlib
import gzip
import html
import json
import logging
import os
import queue
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from typing import NamedTuple
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from collections import defaultdict, deque
from urllib.parse import parse_qs, unquote, urlparse

import rentals
import supporters

ROOT = Path(__file__).resolve().parent
DB = Path(os.environ.get("POOL_DB") or (ROOT / "pool.sqlite"))
STATIC = ROOT / "static"
CONF = json.loads((ROOT / "config.json").read_text())
NO_WRITE = os.environ.get("POOL_UI_NO_WRITE") == "1"

POOL_FEE = float(CONF.get("pool_fee_percent", 0))
# Public-stratum fee when primed is not answering; primed's stats.json is authoritative.
STRATUM_FEE = float(CONF.get("stratum_fee_percent", 100.0))
STRATUM_HOST = CONF.get("stratum_host", "stratum.lazarus-xbt.xyz")
STRATUM_PORT = int(CONF.get("stratum_port", 23334))
DATUM_URL = CONF.get("datum_url", "http://127.0.0.1:7152")
DATUM_CLIENT_URLS = [(DATUM_URL, "stratum", STRATUM_PORT)]
MEMPOOL_API = CONF.get("mempool_api", "http://10.21.21.27:8999")
# Explorer pool slug for the blocks_found drift check. Not the difficulty floor.
EXPLORER_POOL_SLUG = CONF.get("explorer_pool_slug", "lazarus")
# The writer loop is about ten seconds. The explorer count is not a ten-second signal,
# and a full block list is only fetched once a difference has already lasted.
BLOCKS_FOUND_CHECK_S = 600
BLOCKS_FOUND_FAIL_S = 60
COOKIE = Path(CONF.get("cookie_file", "/home/umbrel/umbrel/app-data/bitcoin-knots/data/bitcoin/.cookie"))
RPC_URL = CONF.get("rpc_url", "http://127.0.0.1:9332")
AUTH_FILE = Path(CONF.get("datum_auth_file", "/home/umbrel/blake2b/secrets/datum-admin.env"))
EXPLORER = CONF.get("explorer_url", "https://mempool.lazarus-xbt.xyz")
COINBASE_TAG = CONF.get("coinbase_tag", "Lazarus")
# Solo blocks carry their own tag so this scanner can tell them apart. A solo block pays its
# finder inside its own coinbase, so it must never close a TIDES round: the window did not
# earn it and is owed nothing from it. Checked before COINBASE_TAG, since "Lazarus/solo"
# contains "Lazarus".
SOLO_TAG = CONF.get("solo_coinbase_tag", "Lazarus/solo")
# Solo stratum gateways, in the order they should appear. Each serves /solo.json.
SOLO_APIS = CONF.get(
    "solo_apis",
    [
        {"name": "ASIC", "url": "http://127.0.0.1:7154", "port": 23335},
        {"name": "GPU", "url": "http://127.0.0.1:7155", "port": 3334},
    ],
)
SUBSIDY = 3.125

PRIME_STATS = CONF.get("datum_prime_stats", "http://127.0.0.1:28916/stats.json")
# Manual window make-goods: block hash → {txid, height}. The coinbase of a
# pool-only block cannot be rewritten; once the pool spends it to pay the window,
# record the payout here so the UI stops saying the window is still owed.
OWED_SETTLEMENTS_PATH = Path(CONF.get("owed_settlements", str(ROOT / "owed-settlements.json")))
_owed_settlements_cache = {"mtime": None, "doc": {}}


def owed_settlements():
    """block hash → {txid, height} for window debts paid after the fact."""
    try:
        mtime = OWED_SETTLEMENTS_PATH.stat().st_mtime
    except OSError:
        return {}
    if _owed_settlements_cache["mtime"] == mtime:
        return _owed_settlements_cache["doc"]
    try:
        raw = json.loads(OWED_SETTLEMENTS_PATH.read_text())
    except Exception:
        raw = {}
    doc = {}
    if isinstance(raw, dict):
        for h, rec in raw.items():
            if not isinstance(rec, dict) or not rec.get("txid"):
                continue
            doc[str(h).lower()] = {
                "txid": str(rec["txid"]),
                "height": rec.get("height"),
            }
    _owed_settlements_cache["mtime"] = mtime
    _owed_settlements_cache["doc"] = doc
    return doc


def apply_owed_settlement(row):
    """Attach the make-good tx, if we have one, to a Prime/payout block row."""
    rec = owed_settlements().get(str(row.get("hash") or "").lower())
    if rec:
        row["owed_txid"] = rec["txid"]
        row["owed_resolved"] = True
    else:
        row.setdefault("owed_txid", "")
        row.setdefault("owed_resolved", False)
    return row


def stamp_owed_status(row, tip=None):
    """Where a block's make-good stands (owed/queued/broadcast/paid/failed), on a block row
    that owes the window something. The fee wallet records its txid at signing time, so a
    txid alone does not mean paid; `owed_resolved` is made to mean exactly that."""
    if int(row.get("owed_sats") or 0) <= 0 or not row.get("height"):
        row.setdefault("owed_status", "")
        row.setdefault("owed_payable_at", 0)
        return row
    if tip is None:
        tip = int(rpc("getblockcount") or 0)
    ms = makegood_status(row["height"], row.get("hash"), tip)
    row["owed_status"] = ms["status"]
    row["owed_payable_at"] = ms["payable_at"]
    row["owed_blocks_to_payable"] = ms["blocks_to_payable"]
    if ms["txid"]:
        row["owed_txid"] = ms["txid"]
    row["owed_resolved"] = ms["status"] == "paid"
    return row

# primed's stats.json, fetched at most every few seconds and kept as the last good copy.
# Everything the UI says about the Prime -- window, per-miner hashrate, gateways, blocks,
# owed, uptime, pubkey -- reads from this one document.
_prime_doc_cache = {"doc": {}, "ts": 0.0, "ok_ts": 0.0}


def prime_doc(max_age=4.0):
    now = time.time()
    if now - _prime_doc_cache["ts"] < max_age:
        return _prime_doc_cache["doc"]
    _prime_doc_cache["ts"] = now
    raw = curl(PRIME_STATS, timeout=3)
    try:
        doc = json.loads(raw) if raw else {}
    except Exception:
        doc = {}
    if isinstance(doc, dict) and doc.get("window") is not None:
        _prime_doc_cache["doc"] = doc
        _prime_doc_cache["ok_ts"] = now
    return _prime_doc_cache["doc"]


def prime_reachable(stale_after=30.0):
    prime_doc()
    return bool(_prime_doc_cache["doc"]) and (time.time() - _prime_doc_cache["ok_ts"]) < stale_after


def _datum_prime_pubkey():
    return ((prime_doc().get("pool") or {}).get("pubkey")) or ""


def datum_pool_min_diff():
    """Prime's DATUM share-difficulty floor, from stats.json ``pool.min_diff``.

    That field is the smallest share difficulty Prime accepts and the vardiff floor it
    sends to gateways. None when this stats document does not include the key, so the
    API leaves ``datum.min_diff`` out rather than inventing one.
    """
    pool = prime_doc().get("pool")
    if not isinstance(pool, dict) or "min_diff" not in pool:
        return None
    raw = pool.get("min_diff")
    if isinstance(raw, bool) or (isinstance(raw, float) and not raw.is_integer()):
        print("datum_min_diff_unreadable", raw, flush=True)
        return None
    try:
        n = int(raw)
    except (TypeError, ValueError):
        print("datum_min_diff_unreadable", raw, flush=True)
        return None
    if n < 1:
        print("datum_min_diff_unreadable", n, flush=True)
        return None
    return n


lock = threading.Lock()
# Readers are pooled, not shared behind `lock`; see _reader().
_READER_POOL = 12
_reader_pool = queue.LifoQueue(maxsize=_READER_POOL)


def datum_user_pass():
    user, pw = "mike", ""
    if AUTH_FILE.exists():
        for line in AUTH_FILE.read_text().splitlines():
            if line.startswith("DATUM_ADMIN_USER="):
                user = line.split("=", 1)[1]
            if line.startswith("DATUM_ADMIN_PASSWORD="):
                pw = line.split("=", 1)[1]
    return user, pw


db_conn = sqlite3.connect(DB, check_same_thread=False, timeout=10)
db_conn.row_factory = sqlite3.Row


def _pragma(sql):
    err = None
    for _ in range(40):
        try:
            return db_conn.execute(sql)
        except sqlite3.OperationalError as e:
            err = e
            time.sleep(0.25)
    print("pragma", sql, err, flush=True)
    return None


# Three UI processes share this file; WAL lets the read replicas overlap the writer.
_pragma("PRAGMA journal_mode=WAL")
_pragma("PRAGMA busy_timeout=8000")
_pragma("PRAGMA synchronous=NORMAL")
# An automatic checkpoint only runs when no reader is mid-scan, and a busy dashboard on a
# 15M-row samples table never leaves that gap: the WAL reached 1.7 GB, every read had to
# search it, and address pages went from milliseconds to over a minute. Cap it and let the
# writer keep it trimmed.
_pragma("PRAGMA journal_size_limit=268435456")
_pragma("PRAGMA wal_autocheckpoint=2000")
db_conn.executescript(
    """
    CREATE TABLE IF NOT EXISTS samples (
      ts INTEGER, address TEXT, worker TEXT, hr_ghs REAL, vdiff INTEGER,
      shares_acc INTEGER, shares_rej INTEGER, diff_acc INTEGER, last_share_s REAL
    );
    CREATE TABLE IF NOT EXISTS miners (
      address TEXT PRIMARY KEY, first_ts INTEGER, last_ts INTEGER,
      best_hr_ghs REAL, shares_acc INTEGER, shares_rej INTEGER, diff_acc INTEGER
    );
    CREATE TABLE IF NOT EXISTS pool_samples (
      ts INTEGER PRIMARY KEY, hr_ghs REAL, miners INTEGER, shares_acc INTEGER, shares_rej INTEGER
    );
    -- Hour averages of pool_samples, kept for good. pool_samples is pruned at seven days, so
    -- this is what the 30-day and all-time hashrate charts are drawn from.
    CREATE TABLE IF NOT EXISTS pool_hourly (
      ts INTEGER PRIMARY KEY, hr_ghs REAL, miners REAL, n INTEGER
    );
    CREATE TABLE IF NOT EXISTS found_blocks (
      height INTEGER PRIMARY KEY, hash TEXT, ts INTEGER, reward_btc REAL,
      finder TEXT, pool_fee_btc REAL, miner_btc REAL, coinbase TEXT
    );
    -- Solo blocks. Deliberately not in `found_blocks`: everything downstream of that table
    -- (rounds, round_payouts, effort) is TIDES accounting, and a solo block belongs to the
    -- one miner named in its coinbase.
    CREATE TABLE IF NOT EXISTS solo_blocks (
      height INTEGER PRIMARY KEY, hash TEXT, ts INTEGER, reward_btc REAL,
      finder TEXT, pool_fee_btc REAL, miner_btc REAL, coinbase TEXT
    );
    -- Covers the address history chart: hr_ghs is in the index, so a day of one address's
    -- samples is read straight from it. Without hr_ghs each of the (over a million, for a
    -- big farm) matching rows costs a lookup into the 3 GB table and the query took 83s.
    CREATE INDEX IF NOT EXISTS idx_samples_addr_ts_hr ON samples(address, ts, hr_ghs);
    CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
    -- Tagged blocks the scanner has passed that primed's block log did not have yet. Looked at
    -- again on every pass until the log has them, the chain drops them, or the chain is
    -- SCAN_PENDING_BLOCKS past them (see `recheck_pending_blocks`).
    CREATE TABLE IF NOT EXISTS scan_pending (height INTEGER PRIMARY KEY, hash TEXT, first_tip INTEGER);
    CREATE TABLE IF NOT EXISTS round_work (
      address TEXT PRIMARY KEY, work REAL NOT NULL DEFAULT 0, last_diff_acc INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS rounds (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      started_ts INTEGER, closed_ts INTEGER, height INTEGER, hash TEXT,
      reward_btc REAL, fee_btc REAL, miner_btc REAL, total_work REAL, status TEXT
    );
    CREATE TABLE IF NOT EXISTS round_payouts (
      round_id INTEGER, address TEXT, work REAL, share REAL, amount_btc REAL, status TEXT,
      PRIMARY KEY (round_id, address)
    );
    CREATE TABLE IF NOT EXISTS worker_shares (
      address TEXT NOT NULL,
      worker TEXT NOT NULL,
      last_shares_acc INTEGER DEFAULT 0,
      last_shares_rej INTEGER DEFAULT 0,
      lifetime_acc INTEGER DEFAULT 0,
      lifetime_rej INTEGER DEFAULT 0,
      PRIMARY KEY (address, worker)
    );
    CREATE TABLE IF NOT EXISTS prime_miners (
      address TEXT PRIMARY KEY,
      work REAL NOT NULL DEFAULT 0,
      share_percent REAL NOT NULL DEFAULT 0,
      last_ts INTEGER,
      peak_work REAL NOT NULL DEFAULT 0
    );
    -- What a gateway operator calls themselves, learned from the secondary coinbase tag on a
    -- block that gateway found. Keyed by gateway (the signing key prefix, stable across
    -- reconnects); `identity` is its payout address, refreshed while it is connected.
    CREATE TABLE IF NOT EXISTS gateway_tags (
      gateway TEXT PRIMARY KEY,
      tag TEXT,
      identity TEXT,
      height INTEGER,
      ts INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_gateway_tags_identity ON gateway_tags(identity);
    """
)
db_conn.commit()


def _ensure_samples_ts_index():
    if NO_WRITE:
        return
    err = None
    for _ in range(40):
        try:
            db_conn.execute("CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts)")
            db_conn.commit()
            return
        except sqlite3.OperationalError as e:
            err = e
            time.sleep(0.5)
    if err:
        print("idx_samples_ts", err, flush=True)


threading.Thread(target=_ensure_samples_ts_index, daemon=True).start()


def _ensure_column(table, col, decl):
    cols = {r["name"] for r in db(f"PRAGMA table_info({table})")}
    if col not in cols:
        db(f"ALTER TABLE {table} ADD COLUMN {col} {decl}", write=True)


def _session_delta(cur, prev):
    cur = int(cur or 0)
    prev = int(prev or 0)
    return (cur - prev) if cur >= prev else cur


def backfill_share_lifetimes():
    done = db("SELECT value FROM meta WHERE key='shares_lifetime_backfilled'", one=True)
    if done and str(done["value"]) == "1":
        return
    rows = db("SELECT address, worker, ts, shares_acc, shares_rej FROM samples ORDER BY address, worker, ts")
    acc = {}
    for r in rows or []:
        key = (r["address"], r["worker"] or "")
        st = acc.setdefault(key, {"last_a": 0, "last_r": 0, "life_a": 0, "life_r": 0})
        cur_a = int(r["shares_acc"] or 0)
        cur_r = int(r["shares_rej"] or 0)
        st["life_a"] += _session_delta(cur_a, st["last_a"])
        st["life_r"] += _session_delta(cur_r, st["last_r"])
        st["last_a"], st["last_r"] = cur_a, cur_r
    for (addr, worker), st in acc.items():
        db(
            "INSERT OR REPLACE INTO worker_shares(address,worker,last_shares_acc,last_shares_rej,lifetime_acc,lifetime_rej) VALUES(?,?,?,?,?,?)",
            (addr, worker, st["last_a"], st["last_r"], st["life_a"], st["life_r"]),
            write=True,
        )
    for row in db("SELECT address FROM miners") or []:
        rollup_miner_shares(row["address"])
    db("INSERT OR REPLACE INTO meta(key,value) VALUES('shares_lifetime_backfilled','1')", write=True)


def init_share_accounting():
    _ensure_column("miners", "shares_lifetime", "INTEGER DEFAULT 0")
    _ensure_column("miners", "shares_session", "INTEGER DEFAULT 0")
    _ensure_column("miners", "shares_rej_lifetime", "INTEGER DEFAULT 0")
    db(
        "CREATE TABLE IF NOT EXISTS prime_miners (address TEXT PRIMARY KEY, work REAL NOT NULL DEFAULT 0, share_percent REAL NOT NULL DEFAULT 0, last_ts INTEGER, peak_work REAL NOT NULL DEFAULT 0)",
        write=True,
    )
    _ensure_column("prime_miners", "work_seen", "REAL DEFAULT 0")
    _ensure_column("prime_miners", "work_seen_ts", "INTEGER")
    _ensure_column("prime_miners", "hr_ghs_est", "REAL DEFAULT 0")
    backfill_share_lifetimes()


def rollup_miner_shares(address):
    tot = db(
        "SELECT COALESCE(SUM(lifetime_acc),0) AS a, COALESCE(SUM(lifetime_rej),0) AS r, COALESCE(SUM(last_shares_acc),0) AS s FROM worker_shares WHERE address=?",
        (address,),
        one=True,
    )
    life_a = int(tot["a"]) if tot else 0
    life_r = int(tot["r"]) if tot else 0
    sess = int(tot["s"]) if tot else 0
    db(
        "UPDATE miners SET shares_lifetime=?, shares_rej_lifetime=?, shares_session=?, shares_acc=?, shares_rej=? WHERE address=?",
        (life_a, life_r, sess, life_a, life_r, address),
        write=True,
    )
    return life_a, life_r, sess


def credit_session_shares(address, worker, shares_acc, shares_rej):
    worker = worker or ""
    if not address:
        return 0, 0
    row = db("SELECT * FROM worker_shares WHERE address=? AND worker=?", (address, worker), one=True)
    cur_a, cur_r = int(shares_acc or 0), int(shares_rej or 0)
    if row:
        life_a = int(row["lifetime_acc"]) + _session_delta(cur_a, row["last_shares_acc"])
        life_r = int(row["lifetime_rej"]) + _session_delta(cur_r, row["last_shares_rej"])
        db(
            "UPDATE worker_shares SET last_shares_acc=?, last_shares_rej=?, lifetime_acc=?, lifetime_rej=? WHERE address=? AND worker=?",
            (cur_a, cur_r, life_a, life_r, address, worker),
            write=True,
        )
    else:
        life_a, life_r = cur_a, cur_r
        db(
            "INSERT INTO worker_shares(address,worker,last_shares_acc,last_shares_rej,lifetime_acc,lifetime_rej) VALUES(?,?,?,?,?,?)",
            (address, worker, cur_a, cur_r, life_a, life_r),
            write=True,
        )
    rollup_miner_shares(address)
    return life_a, cur_a


def address_share_totals(address):
    tot = db(
        "SELECT COALESCE(SUM(lifetime_acc),0) AS a, COALESCE(SUM(lifetime_rej),0) AS r, COALESCE(SUM(last_shares_acc),0) AS s FROM worker_shares WHERE address=?",
        (address,),
        one=True,
    )
    if not tot:
        return 0, 0, 0
    return int(tot["a"]), int(tot["r"]), int(tot["s"])


def pool_share_totals():
    tot = db("SELECT COALESCE(SUM(lifetime_acc),0) AS a, COALESCE(SUM(lifetime_rej),0) AS r FROM worker_shares", one=True)
    return (int(tot["a"]), int(tot["r"])) if tot else (0, 0)


def _tip_percent(pinfo):
    """The tip an address gives the pool, as a percentage of what its window share earns: the
    tip in Prime's sample split over that share of the sample reward, so an address with one
    machine of four tipping 1% shows 0.25. Two decimals; 0 if none."""
    try:
        tip = int((pinfo or {}).get("tip_sats") or 0)
        share = float((pinfo or {}).get("window_percent") or 0) / 100.0
        value = int((state.get("prime_meta") or {}).get("sample_value") or 0) or 312_500_000
    except (TypeError, ValueError):
        return 0.0
    if tip <= 0 or share <= 0:
        return 0.0
    return round(min(100.0, 100.0 * tip / (share * value)), 2)


def fetch_prime_window():
    """Per-identity view of the TIDES window plus the Prime-wide figures, from primed's stats."""
    data = prime_doc()
    win = data.get("window") or {}
    pool = data.get("pool") or {}
    by = {}
    # Optional tips (primed `window.tips`): what a block found now would give the pool out of
    # each tipping identity's own share. Empty on a Prime from before tips.
    tips = {}
    for t in win.get("tips") or []:
        try:
            tips[str(t.get("identity") or "").strip()] = int(t.get("sats") or 0)
        except (TypeError, ValueError, AttributeError):
            continue
    for m in win.get("miners") or []:
        ident = (m.get("identity") or "").strip()
        if not ident:
            continue
        try:
            work = int(float(m.get("work") or 0))
        except (TypeError, ValueError):
            work = 0
        by[ident] = {
            "window_work": work,
            "window_percent": float(m.get("share_percent") or 0),
            "window_sats": int(m.get("payout_sats") or 0),
            # Earned in earlier blocks but not yet placed in a coinbase (under the payout
            # floor, or no room). Prime pays it on top of the next output that fits, so it
            # is already inside window_sats when it is; this is what is still waiting.
            "carry_sats": int(m.get("carry_sats") or 0),
            # What this identity tips the pool per block at the moment, out of its own share
            # (a username ending `.tip<percent>`); 0 for an identity that does not tip.
            "tip_sats": tips.get(ident, 0),
            # DATUM rebate the next found block credits to this identity's balance (carry):
            # its share of the public stratum's fee point. Paid with a later output once the
            # balance clears the floor, so it is not part of window_sats.
            "rebate_sats": int(m.get("rebate_sats") or 0),
            "payable": bool(m.get("payable")),
            # Ledger writes one credit row per accepted share (no coalesce), so this
            # is accepted shares still inside the TIDES window for this identity.
            "window_shares": int(m.get("credits") or 0),
            "credits": int(m.get("credits") or 0),
            # primed measures these itself from the credit stream; no need to estimate.
            "hr_ghs": float(m.get("hashrate_ghs") or 0),
            "last_share_s": float(m["last_share_s"]) if m.get("last_share_s") is not None else None,
            # Which fee schedule this identity's work is under: "datum" (own gateway) or
            # "stratum" (our public gateway). Mixed work is reported by primed as the
            # path that holds the majority; stratum_work is the public-stratum part.
            "fee_path": str(m.get("fee_path") or "").lower(),
            "stratum_work": int(float(m.get("stratum_work") or 0)),
            # Part of stratum_work done inside this address's grace, and the unix
            # time the grace ends. Absent on a stats document from before the knobs.
            "grace_work": _nonneg_int(m.get("grace_work")),
            "stratum_grace_until": _opt_int(m.get("stratum_grace_until")),
        }
        if not by[ident]["fee_path"]:
            by[ident]["fee_path"] = "stratum" if by[ident]["stratum_work"] * 2 > work else "datum"
    try:
        stratum_fee_bps = _bps_or(pool.get("stratum_fee_bps"), _bps_or(pool.get("fee_bps"), 0))
    except (TypeError, ValueError):
        stratum_fee_bps = 0
    # How the window's work splits by path. The rebate pot is stratum work's fee point and
    # it is shared by DATUM work, so DATUM's uplift over its proportional share is
    # rebate × stratum_share / datum_share — the headline the UI advertises.
    stratum_work = sum(v["stratum_work"] for v in by.values())
    total_work = sum(v["window_work"] for v in by.values())
    datum_work = max(0, total_work - stratum_work)
    grace_work = sum(min(v["grace_work"], v["stratum_work"]) for v in by.values())
    rebate_bps = int(pool.get("datum_rebate_bps") or 0)
    grace_rebate_bps = _opt_int(pool.get("stratum_grace_rebate_bps"))
    datum_uplift = _datum_uplift_percent(stratum_work, datum_work, rebate_bps, grace_work, grace_rebate_bps)
    meta = {
        "stratum_fee_bps": stratum_fee_bps,
        "datum_work": datum_work,
        "stratum_work": stratum_work,
        "datum_work_percent": (100.0 * datum_work / total_work) if total_work else 0.0,
        "stratum_work_percent": (100.0 * stratum_work / total_work) if total_work else 0.0,
        # Percent above its proportional share that DATUM work earns right now, from the rebate.
        "datum_uplift_percent": datum_uplift,
        "datum_miners": sum(1 for v in by.values() if v["fee_path"] != "stratum" and v["window_work"] > 0),
        # DATUM rebate: bps of stratum work's value handed to DATUM work, and of solo-block
        # rewards owed to it. 0 when primed predates the feature or has it off.
        "datum_rebate_bps": int(pool.get("datum_rebate_bps") or 0),
        "solo_rebate_bps": int(pool.get("solo_rebate_bps") or 0),
        # None when this stats document has no grace knobs, so a caller can tell
        # "not published" from a real zero. Do not fill the published 25% here.
        "stratum_grace_hours": _opt_int(pool.get("stratum_grace_hours")),
        "stratum_grace_datum_hours": _opt_int(pool.get("stratum_grace_datum_hours")),
        "stratum_grace_fee_bps": _opt_int(pool.get("stratum_grace_fee_bps")),
        "stratum_grace_rebate_bps": grace_rebate_bps,
        "stratum_grace_rearm_hours": _opt_int(pool.get("stratum_grace_rearm_hours")),
        "stratum_grace_epoch": _opt_int(pool.get("stratum_grace_epoch")),
        "sample_rebate_sats": int(win.get("sample_rebate_sats") or 0),
        "sample_rebate_owed_credited_sats": int(win.get("sample_rebate_owed_credited_sats") or 0),
        "rebate_owed_sats": int(win.get("rebate_owed_sats") or 0),
        "shares": int(win.get("shares") or 0),
        "work": 0,
        "target_work": 0,
        "window_multiple": 8,
        # window.identities in stats.json is the interned identity table (all-time); the
        # miners list is who holds work in the window right now.
        "identities": len(by),
        "identities_lifetime": int(win.get("identities") or len(by)),
        "fill_percent": float(win.get("fill_percent") or 0),
        "sample_value": int(win.get("sample_value") or 0),
        "sample_fee_sats": int(win.get("sample_fee_sats") or 0),
        "sample_pool_sats": int(win.get("sample_pool_sats") or 0),
        # TIDES carry: earnings the floor kept out of earlier coinbases, held per identity
        # and paid on top of the next output that clears it (out of the pool's remainder).
        "sample_carry_paid_sats": int(win.get("sample_carry_paid_sats") or 0),
        "sample_deferred_sats": int(win.get("sample_deferred_sats") or 0),
        "carry_total_sats": int(win.get("carry_total_sats") or 0),
        "carry_holders": int(win.get("carry_holders") or 0),
        "hashrate_ghs": float((data.get("hashrate") or {}).get("pool_ghs") or 0),
        "hashrate_window_s": int((data.get("hashrate") or {}).get("window_s") or 0),
        "uptime_s": int(data.get("uptime_s") or 0),
        "started_ts": int(data.get("started_ts") or 0),
        "build": data.get("build") or {},
        "pool": pool,
        "node": data.get("node") or {},
        "totals": data.get("totals") or {},
        "clients": data.get("clients") or [],
        "blocks": data.get("blocks") or [],
        "owed_sats": int(data.get("owed") or 0),
        "reachable": prime_reachable(),
    }
    try:
        meta["work"] = int(float(win.get("work") or 0))
        meta["target_work"] = int(float(win.get("target_work") or 0))
    except (TypeError, ValueError):
        pass
    try:
        meta["window_multiple"] = int(pool.get("window_multiple") or 8)
    except (TypeError, ValueError):
        meta["window_multiple"] = 8
    return by, meta


def tides_window_snapshot():
    """Live TIDES window: N × network difficulty of accepted work, not today's hashrate."""
    meta = state.get("prime_meta") or {}
    work = float(meta.get("work") or 0)
    target = float(meta.get("target_work") or 0)
    try:
        multiple = int(meta.get("window_multiple") or 8)
    except (TypeError, ValueError):
        multiple = 8
    fill = (100.0 * work / target) if target > 0 else 0.0
    return {
        "window_multiple": multiple,
        "window_work": int(work),
        "window_target_work": int(target),
        "window_fill_percent": fill,
        "window_shares": int(meta.get("shares") or 0),
    }


# One unit of Prime window work is one difficulty-1 share (2**32 hashes).
_PRIME_HASHES_PER_WORK = float(1 << 32)
_PRIME_HR_CAP_GHS = 2000000.0


# Displayed hashrate uses a monotonic credit counter, not raw window_work.
# Once the TIDES window is full, Prime trims old rows: window_work can sit flat
# or fall between polls even while the miner is still submitting at full speed.
# We only ever *add* on positive deltas; a trim just updates last_work.
_HR_AVG_S = 300
_hr_hist = defaultdict(deque)
_hr_last_work = {}

_GW_HR_AVG_S = 300
_gw_diff_hist = defaultdict(deque)
_gw_last_diff = {}
# Per stratum session (address, host:port, worker): its last accepted-diff counter and when it
# was last seen, so each poll credits only what each session added since the previous poll.
_gw_session_diff = {}
_gw_cum_diff = defaultdict(int)
_GW_SESSION_KEEP_S = 3600


def _rolling_credit_hr(hist, last_map, addr, value, ts, avg_s):
    prev = last_map.get(addr)
    total = hist[addr][-1][1] if hist[addr] else 0.0
    last_inc = ts
    if prev is None:
        last_map[addr] = value
    else:
        if value > prev:
            total += value - prev
            last_inc = ts
        last_map[addr] = value
    q = hist[addr]
    q.append((float(ts), float(total)))
    cutoff = ts - avg_s
    while len(q) > 1 and q[0][0] < cutoff:
        q.popleft()
    if len(q) < 2:
        est = 0.0
    else:
        dc = q[-1][1] - q[0][1]
        dt = max(1.0, q[-1][0] - q[0][0])
        if dt < 15 or dc < 0.5:
            est = 0.0
        else:
            est = dc * _PRIME_HASHES_PER_WORK / dt / 1e9
            if est > _PRIME_HR_CAP_GHS:
                est = _PRIME_HR_CAP_GHS
    last_share_s = float(max(0.0, ts - last_inc))
    return est, last_share_s


# --- Authoritative per-identity hashrate, straight from Prime's credited work. ---
# Prime's ledger records each credited share in 60s buckets of difficulty-1 work. Delivered
# hashrate is simply that work over a rolling wall-clock window times 2**32. This is the payout
# source of truth, is stateless, and (unlike window_work deltas or gateway diff sums) does not
# under-count busy or reconnecting miners. Cached briefly so a request storm does not reparse.
LEDGER_PATH = Path(CONF.get("ledger_path", "/home/umbrel/blake2b/lazarus-prime/ledger.json"))
BLOCKS_LOG = Path(CONF.get("prime_blocks_log", str(LEDGER_PATH.with_name("blocks.jsonl"))))
LEDGER_HR_WINDOW_S = int(CONF.get("ledger_hr_window_s", 600))
_ledger_hr_cache = {"ts": 0.0, "by_addr": {}, "pool_ghs": 0.0, "age": {}}
# Lifetime finds per gateway, from primed's blocks.jsonl (survives Prime restarts).
_block_log_cache = {"sig": None, "found": {}, "finder": {}, "n": 0}
_block_log_latest_cache = {"sig": None, "latest": {}}


def _block_log_latest():
    """(signature, hash -> latest record) from primed's blocks.jsonl.

    The log is append-only and primed writes a line per state change (pending, submitted,
    settled), so the last line for a hash is the one that counts. Parsed once per change of
    the file; every reader below shares this copy."""
    try:
        st = BLOCKS_LOG.stat()
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return None, {}
    c = _block_log_latest_cache
    if c["sig"] == sig:
        return sig, c["latest"]
    latest = {}
    try:
        with BLOCKS_LOG.open() as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                h = rec.get("hash")
                if h:
                    latest[h] = rec
    except OSError:
        return None, {}
    c.update(sig=sig, latest=latest)
    return sig, latest


def gateway_finds_from_log():
    """Non-orphan finds per gateway signing-key prefix, latest line per block hash.

    primed's in-memory client.block_candidates resets on restart; this file does not.
    """
    sig, latest = _block_log_latest()
    if sig is None:
        return {}, {}, 0
    cached = _block_log_cache
    if cached["sig"] == sig:
        return cached["found"], cached["finder"], cached["n"]
    found = {}
    finder = {}
    last_ts = {}
    for rec in latest.values():
        if str(rec.get("kind") or "").startswith("orphan"):
            continue
        gw = str(rec.get("gateway") or "")
        if not gw:
            continue
        found[gw] = found.get(gw, 0) + 1
        ts = int(rec.get("ts") or 0)
        ident = str(rec.get("finder") or "")
        if ident and ts >= last_ts.get(gw, -1):
            last_ts[gw] = ts
            finder[gw] = ident
    n = sum(found.values())
    cached.update(sig=sig, found=found, finder=finder, n=n)
    return found, finder, n


# --- Make-goods: what a partial or pool-only coinbase still owes each identity -------------
# A gateway that publishes a coinbase with fewer outputs than the split Prime issued (a
# "partial"), or with none at all ("pool-only"), leaves the dropped payees unpaid by that
# block. primed records the issued split and the shortfall (`owed_sats`) in blocks.jsonl and
# clears those payees' carry there and then; the fee wallet signs a make-good spending the
# reserved pool output back to them, parks it in makegood-queue/pending until the coinbase
# matures at height + 100, and makegood-queue.py broadcasts it. From the miner's side that
# used to look like carry vanishing with no output to show for it, so every step is a row
# here: owed -> queued -> broadcast -> paid.
MAKEGOOD_QUEUE = Path(CONF.get("makegood_queue", "/home/umbrel/blake2b/makegood-queue"))
MAKEGOOD_KINDS = ("partial", "pool-only")
# Statuses that still count as money on its way; "paid" and "failed" do not.
MAKEGOOD_PENDING = ("owed", "queued", "broadcast")
_makegood_owed_cache = {"sig": None, "rows": []}
_makegood_jobs_cache = {"sig": None, "jobs": {}}
_makegood_tx_cache = {}  # txid -> (checked_at, confirmations or None)

# Custody fee (Mike, 2026-10-17). A pool-only or partial coinbase leaves the pool holding the
# dropped payees' money until it matures. From `custody_from_height` on, the fee wallet pays
# `custody_fee_bps` less in the make-good to the payees whose own gateway is actively mining such
# coinbases (fee_wallet.py `active_offenders`, plus the block's own finder), and keeps the
# difference for that custody; every other payee is paid in full. The wallet decides who pays
# when it signs and records it in the queue job (`custody_charged`, `custody_bps`), so this page
# never recomputes it: a payee paid the fee only if its job names it. The two keys here must match
# FEE_CUSTODY_BPS / FEE_CUSTODY_FROM_HEIGHT. 0 = off, and a fee without a start height is off too
# (the wallet refuses to start that way).
CUSTODY_FEE_BPS = int(CONF.get("custody_fee_bps", 0) or 0)
CUSTODY_FROM_HEIGHT = int(CONF.get("custody_from_height", 0) or 0)
if not 0 <= CUSTODY_FEE_BPS < 10000 or (CUSTODY_FEE_BPS and CUSTODY_FROM_HEIGHT <= 0):
    print("custody_fee_off: needs 0 < custody_fee_bps < 10000 and custody_from_height > 0", flush=True)
    CUSTODY_FEE_BPS = 0


def custody_on():
    return CUSTODY_FEE_BPS > 0 and CUSTODY_FROM_HEIGHT > 0


def dust_floor(addr):
    """Smallest output the fee wallet will pay to `addr`. Copied from fee_wallet.py so the two
    agree to the satoshi; change both or neither."""
    if addr.startswith("1"):
        return 546
    if addr.startswith("3"):
        return 540
    if addr.startswith("bc1p"):
        return 330
    return 294


def custody_cut_sats(address, sats, bps):
    """The fee wallet's `custody_cut` for one charged payee: `sats * bps // 10000`, or 0 when
    the rest would be under the address's dust floor (the wallet then pays it in full)."""
    sats = int(sats or 0)
    if bps <= 0:
        return 0
    cut = sats * int(bps) // 10000
    return 0 if sats - cut < dust_floor(str(address or "")) else cut


def stamp_custody(row, job=None):
    """Add `custody_fee_sats`, `net_sats` and `custody` to a make-good row. `sats` stays the
    gross the coinbase left unpaid; `net_sats` is what the make-good pays.

    `custody` is "charged" when the wallet's signed job names this address in `custody_charged`,
    "pending" for a block at or after the start height that is still owed with no job (it may apply
    if the payee's gateway is out of date; the wallet decides when it signs), else ""."""
    fee, mark = 0, ""
    if job is not None and row.get("address") in (job.get("custody_charged") or []):
        try:
            bps = int(job.get("custody_bps") or 0)
        except (TypeError, ValueError):
            bps = 0
        fee = custody_cut_sats(row.get("address"), row.get("sats"), bps)
        mark = "charged" if fee else ""
    elif job is None and custody_on() and int(row.get("height") or 0) >= CUSTODY_FROM_HEIGHT and row.get("status") == "owed":
        mark = "pending"
    row["custody_fee_sats"] = fee
    row["net_sats"] = int(row.get("sats") or 0) - fee
    row["custody"] = mark
    return row


def _makegood_net(row):
    """What a make-good row pays: `net_sats` once stamped, else its gross."""
    return int(row["net_sats"] if "net_sats" in row else row.get("sats") or 0)


def custody_view():
    """The custody fee as the API and pages show it; percent 0 when it is off."""
    on = custody_on()
    return {
        "bps": CUSTODY_FEE_BPS if on else 0,
        "percent": CUSTODY_FEE_BPS / 100.0 if on else 0.0,
        "from_height": CUSTODY_FROM_HEIGHT if on else 0,
    }


def _split_items(rec):
    """[(address, sats)] of the split primed issued for a block, in coinbase order."""
    items = []
    for x in rec.get("split") or []:
        try:
            if isinstance(x, dict):
                a, s = x.get("address") or x.get("identity") or "", x.get("sats") or 0
            else:
                a, s = x[0], x[1]
            a, s = str(a or ""), int(s or 0)
        except (TypeError, ValueError, IndexError):
            continue
        if a and s > 0:
            items.append((a, s))
    return items


def makegood_unpaid(rec, onchain_sats, pool_addr):
    """(address, sats) the block's coinbase left unpaid out of the split primed issued.

    The same rule the fee wallet signs by, so what this page promises is what the make-good
    pays: walk the issued split in order, and an entry is unpaid when its address has no
    on-chain coinbase value left to cover it. The pool's own share is never owed to anyone.
    A pool-only coinbase has no miner outputs, so everything but the pool share is unpaid."""
    remaining = dict(onchain_sats or {})
    unpaid = []
    for addr, sats in _split_items(rec):
        if addr == pool_addr:
            continue
        if remaining.get(addr, 0) <= 0:
            unpaid.append((addr, sats))
        else:
            remaining[addr] -= sats
    return unpaid


def _makegood_owed_scan():
    """(rows, complete): one row per (block, address) that a partial or pool-only block owes:
    primed's record of the issued split, against what the coinbase actually paid. Cached on
    blocks.jsonl. `complete` is False when the log or a block's coinbase could not be read, so
    a caller that sums the rows can tell a short list from the whole one."""
    sig, latest = _block_log_latest()
    if sig is None:
        return [], False
    c = _makegood_owed_cache
    if c["sig"] == sig:
        return c["rows"], True
    prime_pool = str(((prime_doc().get("pool") or {}).get("address")) or "")
    rows = []
    complete = True
    for rec in latest.values():
        kind = str(rec.get("kind") or "")
        owed = int(rec.get("owed_sats") or 0)
        if kind not in MAKEGOOD_KINDS or owed <= 0:
            continue
        h = str(rec.get("hash") or "")
        height = int(rec.get("height") or 0)
        if not h or not height:
            continue
        by = coinbase_splits(h)
        if by is None:
            complete = False  # RPC miss: answer with what we have, do not cache it as the truth
            continue
        onchain = {a: int(round(float(b) * 1e8)) for a, b in by.items()}
        # A pool-only coinbase names the pool address itself; use it when Prime is not up.
        pool_addr = prime_pool or (next(iter(onchain)) if kind == "pool-only" and len(onchain) == 1 else "")
        unpaid = makegood_unpaid(rec, {} if kind == "pool-only" else onchain, pool_addr)
        total = sum(s for _, s in unpaid)
        # primed books a pool-only block's whole issued split as owed, the pool's own share
        # included (it is repaid to the pool as change); a partial's `owed_sats` is the
        # dropped payees alone. Same identity the fee wallet checks before signing.
        if kind == "pool-only":
            total += sum(s for a, s in _split_items(rec) if a == pool_addr)
        for addr, sats in unpaid:
            rows.append(
                {
                    "height": height,
                    "hash": h,
                    "ts": int(rec.get("ts") or 0),
                    "kind": kind,
                    "address": addr,
                    "sats": sats,
                    # The unpaid tail summing to primed's own `owed_sats` is the check the fee
                    # wallet makes before it signs; when it fails this row is an estimate.
                    "verified": total == owed,
                }
            )
    if complete:
        c.update(sig=sig, rows=rows)
    return rows, complete


def makegood_owed_rows():
    return _makegood_owed_scan()[0]


def makegood_jobs():
    """makegood-<height> -> the fee wallet's queue job, with `state` pending|sent|failed.

    The job files are small and a job moves between the three folders exactly once, so the
    folders' mtimes are the cache key."""
    sig = []
    for folder in ("pending", "sent", "failed"):
        try:
            sig.append((folder, (MAKEGOOD_QUEUE / folder).stat().st_mtime_ns))
        except OSError:
            sig.append((folder, None))
    sig = tuple(sig)
    c = _makegood_jobs_cache
    if c["sig"] == sig:
        return c["jobs"]
    jobs = {}
    for folder, mtime in sig:
        if mtime is None:
            continue
        for p in sorted((MAKEGOOD_QUEUE / folder).glob("makegood-*.json")):
            try:
                job = json.loads(p.read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(job, dict):
                continue
            job = dict(job)
            job["state"] = folder
            jobs[str(job.get("id") or p.stem)] = job
    c.update(sig=sig, jobs=jobs)
    return jobs


def tx_confirmations(txid):
    """Confirmations of a transaction, 0 while it sits in the mempool, None if nothing knows
    it yet. The node answers for the mempool and, with txindex, for the chain; the explorer
    covers the rest. Cached, longer once the answer can no longer change much."""
    txid = str(txid or "").lower()
    if not _BLOCKHASH_RE.match(txid):
        return None
    now = time.time()
    hit = _makegood_tx_cache.get(txid)
    if hit and now - hit[0] < (600.0 if (hit[1] or 0) >= 6 else 60.0):
        return hit[1]
    confs = None
    raw = rpc("getrawtransaction", [txid, True])
    if isinstance(raw, dict):
        confs = int(raw.get("confirmations") or 0)
    else:
        try:
            st = json.loads(curl(f"{MEMPOOL_API.rstrip('/')}/api/tx/{txid}/status", timeout=3) or "null")
        except (ValueError, TypeError):
            st = None
        if isinstance(st, dict):
            if st.get("confirmed") and st.get("block_height"):
                tip = int(rpc("getblockcount") or 0)
                confs = max(1, tip - int(st["block_height"]) + 1) if tip else 1
            else:
                confs = 0
    _makegood_tx_cache[txid] = (now, confs)
    return confs


def makegood_status(height, blockhash, tip, jobs=None, settlements=None):
    """Where the make-good for one block stands.

    owed      primed has booked the debt; the fee wallet has not signed a payment yet
              (it normally does within a minute of the block).
    queued    signed and waiting: a coinbase output cannot be spent before it matures, and the
              network will not relay the spend before payable_height() (6,480 blocks after the block for
              blocks before 979919, Knots #419; 25,920 from block 979919 on, Knots 29.4.3 #468).
    broadcast sent to the network, not yet in a block.
    paid      confirmed on chain.
    failed    the node refused the transaction; needs an operator."""
    jobs = makegood_jobs() if jobs is None else jobs
    settlements = owed_settlements() if settlements is None else settlements
    payable_at = payable_height(height)
    out = {
        "payable_at": payable_at,
        "blocks_to_payable": max(0, payable_at - int(tip)) if tip else maturity_confs(height),
        "status": "owed",
        "txid": "",
        "confirmations": 0,
        "sent_at": None,
    }
    job = jobs.get(f"makegood-{int(height)}")
    settlement = settlements.get(str(blockhash or "").lower())
    check = False
    if job:
        out["txid"] = str(job.get("txid") or job.get("expected_txid") or "")
        out["sent_at"] = job.get("sent_at")
        state = job.get("state")
        if state == "failed":
            out["status"] = "failed"
        elif state == "sent":
            out["status"], check = "broadcast", True
        else:
            out["status"] = "queued"
    elif settlement:
        # Recorded by hand or by the fee wallet at signing time; the chain says the rest.
        out["txid"] = str(settlement.get("txid") or "")
        out["status"], check = "queued", True
    if check and out["txid"]:
        confs = tx_confirmations(out["txid"])
        if confs is not None:
            out["confirmations"] = confs
            out["status"] = "paid" if confs >= 1 else "broadcast"
    return out


def makegood_rows_for(address, tip=None):
    """This address's make-goods, newest first, each with where its payment stands."""
    rows = [dict(r) for r in makegood_owed_rows() if r["address"] == address]
    if not rows:
        return []
    if tip is None:
        tip = int(rpc("getblockcount") or 0)
    jobs = makegood_jobs()
    settlements = owed_settlements()
    for r in rows:
        r.update(makegood_status(r["height"], r["hash"], tip, jobs, settlements))
        r["btc"] = r["sats"] / 1e8
        stamp_custody(r, jobs.get(f"makegood-{int(r['height'])}"))
    rows.sort(key=lambda r: -r["height"])
    return rows


def makegoods_payload():
    """Every make-good the pool owes or has paid, one row per block, for /api/makegoods."""
    tip = int(rpc("getblockcount") or 0)
    jobs = makegood_jobs()
    settlements = owed_settlements()
    by_block = {}
    for r in makegood_owed_rows():
        b = by_block.get(r["hash"])
        if b is None:
            b = by_block[r["hash"]] = {
                "height": r["height"],
                "hash": r["hash"],
                "ts": r["ts"],
                "kind": r["kind"],
                "owed_sats": 0,
                "custody_fee_sats": 0,
                "net_sats": 0,
                "payees": 0,
                "verified": True,
            }
        # owed_sats stays the gross the coinbase left unpaid; net_sats is what the make-good
        # pays after the custody fee, and the totals below are sums of it.
        job = jobs.get(f"makegood-{int(r['height'])}")
        fee = stamp_custody({"address": r["address"], "sats": r["sats"]}, job or {})["custody_fee_sats"]
        b["owed_sats"] += r["sats"]
        b["custody_fee_sats"] += fee
        b["net_sats"] += r["sats"] - fee
        b["payees"] += 1
        b["verified"] = b["verified"] and bool(r["verified"])
    blocks = []
    for b in by_block.values():
        b.update(makegood_status(b["height"], b["hash"], tip, jobs, settlements))
        blocks.append(b)
    blocks.sort(key=lambda b: -b["height"])
    pending = [b for b in blocks if b["status"] in MAKEGOOD_PENDING]
    return {
        "tip": tip,
        "maturity_confs": current_maturity_confs(tip),
        "pending_sats": sum(b["net_sats"] for b in pending),
        "pending_blocks": len(pending),
        "paid_sats": sum(b["net_sats"] for b in blocks if b["status"] == "paid"),
        "failed_blocks": sum(1 for b in blocks if b["status"] == "failed"),
        # Kept as the custody fee on make-goods that are pending or paid (not failed ones).
        "custody_fee_sats": sum(b["custody_fee_sats"] for b in blocks if b["status"] in MAKEGOOD_EARNED),
        "custody": custody_view(),
        "blocks": blocks,
    }


# --- Earned in the last 24 hours ------------------------------------------------------------
EARNED_WINDOW_S = 86400
# A make-good counts as earned from the moment primed books it, whatever stage its payment has
# reached: owed, queued and broadcast are the same debt on its way, and paid is that debt
# settled. A failed one is money the node refused to move; it is reported beside the total, not
# inside it, until an operator requeues it.
MAKEGOOD_EARNED = MAKEGOOD_PENDING + ("paid",)


def earned_window(address, fb_rows, makegoods, now=None, window_s=EARNED_WINDOW_S):
    """What `address` earned from blocks found in the last `window_s` seconds, in sats: its
    coinbase outputs and its make-goods, as two figures.

    The two never overlap. A make-good row is an entry of the split primed issued that the
    coinbase did not pay (`makegood_unpaid`, the rule the fee wallet signs by), so for one
    block an address's coinbase output and its make-good are different sats of the same
    issued split, and their sum is what the block owed it.

    `fb_rows` is every found block (hash, ts) and `makegoods` this address's rows with their
    status. A block is in the window by its header time, the same for both figures; a
    make-good on a block the site has not scanned yet falls back to primed's own time for it.
    None when a coinbase in the window, or the make-good record, cannot be read."""
    now = int(time.time() if now is None else now)
    since = now - int(window_s)
    block_ts = {fb["hash"]: int(fb["ts"] or 0) for fb in fb_rows}
    block_sats = 0
    blocks = 0
    for h, ts in block_ts.items():
        if ts < since:
            continue
        splits = coinbase_splits(h)
        if splits is None:
            return None
        sats = round(miner_coinbase_btc(address, h, splits) * 1e8)
        if sats > 0:
            block_sats += sats
            blocks += 1
    if not _makegood_owed_scan()[1]:
        return None
    in_window = [r for r in makegoods if block_ts.get(r["hash"], int(r.get("ts") or 0)) >= since]
    counted = [r for r in in_window if r["status"] in MAKEGOOD_EARNED]
    # Make-goods count at what they pay: the gross less any custody fee, which is reported beside.
    makegood_sats = sum(_makegood_net(r) for r in counted)
    return {
        "block_sats": block_sats,
        "makegood_sats": makegood_sats,
        "total_sats": block_sats + makegood_sats,
        "blocks": blocks,
        "makegood_blocks": len({r["hash"] for r in counted}),
        "makegood_custody_fee_sats": sum(int(r["sats"]) - _makegood_net(r) for r in counted),
        "makegood_failed_sats": sum(_makegood_net(r) for r in in_window if r["status"] == "failed"),
        "window_s": int(window_s),
        "since_ts": since,
    }


def _merge_persistent_gateway_finds(clients):
    """Stamp lifetime finds onto live rows and re-add gateways that found blocks then dropped."""
    found, finder, nfound = gateway_finds_from_log()
    tags = {}
    for r in db("SELECT gateway, identity FROM gateway_tags") or []:
        if r["identity"]:
            tags[str(r["gateway"])] = str(r["identity"])
    by = {}
    extras = []
    for row in clients:
        gw = str(row.get("gateway") or "")
        if found:
            row["block_candidates"] = int(found.get(gw, 0)) if gw else int(row.get("block_candidates") or 0)
        row["offline"] = bool(row.get("offline"))
        if gw:
            by[gw] = row
        else:
            extras.append(row)
    for gw, n in found.items():
        if n <= 0 or gw in by:
            continue
        by[gw] = {
            "id": 0,
            "gateway": gw,
            "user_agent": "",
            "generation": "",
            "own": False,
            "offline": True,
            "fee_path": "datum",
            "identity": finder.get(gw) or tags.get(gw) or "",
            "connected_s": 0,
            "accepted": 0,
            "rejected": 0,
            "last_reject": "",
            "last_share_s": None,
            "work": 0,
            "coinbasers": 0,
            "block_candidates": n,
        }
    out = extras + list(by.values())
    out.sort(
        key=lambda g: (
            bool(g.get("offline")),
            g.get("own"),
            -(g.get("block_candidates") or 0),
            -(g.get("work") or 0),
        )
    )
    return out, nfound


def _ledger_hashrate(window_s=None):
    """(by_addr_ghs, pool_ghs): delivered hashrate per identity and for the pool.

    primed measures these from its credit stream and reports them in stats.json
    (``window.miners[].hashrate_ghs``, ``hashrate.pool_ghs``); that is the source. The
    old Prime's ``ledger.json`` walk is kept only as a fallback while stats are unreachable.
    """
    now = time.time()
    if now - _ledger_hr_cache["ts"] < 5 and _ledger_hr_cache["by_addr"]:
        return _ledger_hr_cache["by_addr"], _ledger_hr_cache["pool_ghs"]
    doc = prime_doc()
    win = doc.get("window") or {}
    if win.get("miners") is not None and prime_reachable():
        by, age = {}, {}
        for m in win.get("miners") or []:
            ident = (m.get("identity") or "").strip()
            if not ident:
                continue
            by[ident] = min(float(m.get("hashrate_ghs") or 0), _PRIME_HR_CAP_GHS)
            if m.get("last_share_s") is not None:
                age[ident] = float(m["last_share_s"])
        pool = float((doc.get("hashrate") or {}).get("pool_ghs") or sum(by.values()))
        _ledger_hr_cache.update({"ts": now, "by_addr": by, "pool_ghs": pool, "age": age})
        return by, pool
    window_s = int(window_s or LEDGER_HR_WINDOW_S)
    try:
        with open(LEDGER_PATH) as f:
            credits = json.load(f).get("credits", [])
    except Exception:
        return _ledger_hr_cache["by_addr"], _ledger_hr_cache["pool_ghs"]
    by, age, pool = {}, {}, 0.0
    if credits:
        newest = max(c["ts"] for c in credits)
        cut = newest - window_s
        work, last = {}, {}
        for c in credits:
            ident = c["identity"]
            if c["ts"] > cut:
                work[ident] = work.get(ident, 0) + c["work"]
            if c["ts"] > last.get(ident, 0):
                last[ident] = c["ts"]
        for ident, w in work.items():
            ghs = min(w * _PRIME_HASHES_PER_WORK / float(window_s) / 1e9, _PRIME_HR_CAP_GHS)
            by[ident] = ghs
            pool += ghs
        for ident, ts_last in last.items():
            age[ident] = float(max(0, newest - ts_last))
    _ledger_hr_cache.update({"ts": now, "by_addr": by, "pool_ghs": pool, "age": age})
    return by, pool


def _ledger_last_share_s(addr):
    _ledger_hashrate()
    return _ledger_hr_cache["age"].get(addr)


def _prime_hr_from_work(addr, work, ts):
    by, _pool = _ledger_hashrate()
    est = float(by.get(addr) or 0.0)
    last = _ledger_last_share_s(addr)
    last_share_s = last if last is not None else 0.0
    return est, last_share_s, work, ts


def _gateway_hr_from_diff(addr, diff_total, ts):
    return _rolling_credit_hr(_gw_diff_hist, _gw_last_diff, addr, diff_total, ts, _GW_HR_AVG_S)[0]


def _update_gateway_hr(miners, ts):
    """House-stratum accepted-diff rate per address, from each session's own counter.

    Each session's diff_acc is a running total since it connected. Summing them per address
    and differencing the sum double-counts whenever a session drops out of one scrape and is
    back in the next (a failed page fetch, a row missing): the sum dips, then the whole
    session total comes back as new work. DouPool (1.4 PH/s on its own gateway, ~70 TH/s
    here) showed as 1.5 PH/s of public stratum that way. Differencing per session credits
    only what each session added since it was last seen; a session seen for the first time
    adds nothing until its next poll.
    """
    added = defaultdict(int)
    present = set()
    for m in miners or []:
        if (m.get("via") or "") != "stratum":
            continue
        addr = m.get("address") or ""
        if not addr:
            continue
        present.add(addr)
        key = (addr, m.get("host") or "", m.get("worker") or "")
        cur = int(m.get("diff_acc") or 0)
        prev = _gw_session_diff.get(key)
        if prev is not None and cur > prev[0]:
            added[addr] += cur - prev[0]
        _gw_session_diff[key] = (cur, ts)
    for key in [k for k, (_, seen) in _gw_session_diff.items() if ts - seen > _GW_SESSION_KEEP_S]:
        del _gw_session_diff[key]
    rates = {}
    for addr in present:
        _gw_cum_diff[addr] += added[addr]
        rates[addr] = _gateway_hr_from_diff(addr, _gw_cum_diff[addr], ts)
    state["gateway_hr"] = rates
    return rates


def persist_prime_miners(by, ts):
    for addr, info in by.items():
        work = int(info.get("window_work") or 0)
        hr, last_share_s, seen_w, seen_t = _prime_hr_from_work(addr, work, ts)
        info["hr_ghs"] = hr
        info["last_share_s"] = last_share_s
        prev = db("SELECT peak_work FROM prime_miners WHERE address=?", (addr,), one=True)
        peak = max(int(prev["peak_work"] or 0) if prev else 0, work)
        if prev:
            db(
                "UPDATE prime_miners SET work=?, share_percent=?, last_ts=?, peak_work=?, work_seen=?, work_seen_ts=?, hr_ghs_est=? WHERE address=?",
                (work, info.get("window_percent") or 0, ts, peak, seen_w, seen_t, hr, addr),
                write=True,
            )
        else:
            db(
                "INSERT INTO prime_miners(address,work,share_percent,last_ts,peak_work,work_seen,work_seen_ts,hr_ghs_est) VALUES(?,?,?,?,?,?,?,?)",
                (addr, work, info.get("window_percent") or 0, ts, peak, seen_w, seen_t, hr),
                write=True,
            )
        row = db("SELECT address FROM miners WHERE address=?", (addr,), one=True)
        if row:
            db("UPDATE miners SET last_ts=? WHERE address=?", (ts, addr), write=True)
        else:
            db(
                "INSERT INTO miners(address,first_ts,last_ts,best_hr_ghs,shares_acc,shares_rej,diff_acc,shares_lifetime,shares_session,shares_rej_lifetime) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (addr, ts, ts, 0, 0, 0, info.get("window_work") or 0, 0, 0, 0),
                write=True,
            )
    live_ids = set(by)
    for row in db("SELECT address FROM prime_miners") or []:
        addr = row["address"]
        if addr in live_ids:
            continue
        db(
            "UPDATE prime_miners SET share_percent=0, hr_ghs_est=0 WHERE address=?",
            (addr,),
            write=True,
        )


def _bps_or(val, fallback):
    """Basis points from primed. 0 is a real fee (free), not 'missing'."""
    if val is None or val == "":
        return int(round(fallback))
    return int(val)


def _opt_int(val):
    """Integer from primed, or None when the key is absent. 0 is a real value."""
    if isinstance(val, bool) or val is None or val == "":
        return None
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return None


def _nonneg_int(val):
    n = _opt_int(val)
    return n if n is not None and n > 0 else 0


def _datum_uplift_percent(stratum_work, datum_work, rebate_bps, grace_work, grace_rebate_bps):
    """Percent above its proportional share that DATUM work earns from the rebate.

    Full-fee stratum work is credited at rebate_bps. Grace work is credited at
    grace_rebate_bps when that knob is in the stats document. When the knob is
    absent, grace work is left out of the pot rather than given the full rebate.
    """
    datum_work = int(datum_work or 0)
    if datum_work <= 0:
        return 0.0
    full = max(0, int(stratum_work or 0) - int(grace_work or 0))
    credited = int(rebate_bps or 0) * full
    if grace_rebate_bps is not None:
        credited += int(grace_rebate_bps) * int(grace_work or 0)
    if credited <= 0:
        return 0.0
    return (credited / datum_work) / 100.0


def _window_fee_percent(window_work, stratum_work, grace_work, datum_fee, stratum_fee, grace_fee):
    """Fee percent on work already in the window. Grace work uses grace_fee when known."""
    ww = int(window_work or 0)
    if ww <= 0:
        return float(datum_fee)
    sw = min(max(0, int(stratum_work or 0)), ww)
    gw = min(max(0, int(grace_work or 0)), sw)
    # No grace rate in this stats document: do not invent one. Bill that work
    # at the stratum rate the document does publish.
    gw_fee = stratum_fee if grace_fee is None else grace_fee
    full = sw - gw
    datum_w = ww - sw
    return (gw_fee * gw + stratum_fee * full + datum_fee * datum_w) / ww


def _miner_stratum_fees(pinfo, datum_fee, stratum_fee, grace_fee, now):
    """Current rate for the miner page, and the window blend for the estimate.

    An address still inside stratum_grace_until is shown at the grace rate.
    After that clock, a pure-stratum address is shown at the full stratum rate.
    est_fee_percent still blends grace_work already in the window, so shares
    keep the terms they were done under.
    """
    pinfo = pinfo or {}
    path = str(pinfo.get("fee_path") or "")
    ww = int(pinfo.get("window_work") or 0)
    sw = min(max(0, int(pinfo.get("stratum_work") or 0)), ww) if ww else 0
    gw = min(max(0, int(pinfo.get("grace_work") or 0)), sw)
    if ww:
        est = _window_fee_percent(ww, sw, gw, datum_fee, stratum_fee, grace_fee)
    else:
        est = stratum_fee if path == "stratum" else datum_fee
    until = pinfo.get("stratum_grace_until")
    in_grace = (
        isinstance(until, (int, float))
        and not isinstance(until, bool)
        and float(until) > float(now)
        and path == "stratum"
        and grace_fee is not None
    )
    if in_grace:
        shown = grace_fee
    elif path == "stratum" and (ww == 0 or sw >= ww):
        shown = stratum_fee
    else:
        shown = est
    return {
        "fee_percent_path": shown,
        "est_fee_percent": est,
        "in_stratum_grace": bool(in_grace),
        "stratum_grace_until": int(until) if isinstance(until, (int, float)) and not isinstance(until, bool) else None,
        "grace_fee_percent": grace_fee,
    }


def _append_stratum_grace(fee_clause, stratum_fee, prime):
    """Name the grace, then the full rate, when primed published the knobs."""
    prime = prime or {}
    hours = _opt_int(prime.get("stratum_grace_hours"))
    g_bps = prime.get("stratum_grace_fee_bps")
    if hours is None or isinstance(g_bps, bool) or not isinstance(g_bps, (int, float)):
        return fee_clause
    d_hours = _opt_int(prime.get("stratum_grace_datum_hours"))
    bit = f", with a {hours} h grace at {g_bps / 100:g}%"
    if d_hours:
        bit += f" ({d_hours} h if the address had DATUM work here in the prior 30 days)"
    bit += f", then {stratum_fee:g}%"
    return fee_clause + bit


def _fee_percent_for_path(fee_path):
    """Fee rate (percent) primed applies to work that arrived on `fee_path`."""
    pool = prime_doc().get("pool") or {}
    stratum = str(fee_path or "").lower() == "stratum"
    try:
        if stratum:
            return _bps_or(pool.get("stratum_fee_bps"), _bps_or(pool.get("fee_bps"), STRATUM_FEE * 100)) / 100.0
        return _bps_or(pool.get("fee_bps"), POOL_FEE * 100) / 100.0
    except (TypeError, ValueError):
        return STRATUM_FEE if stratum else POOL_FEE


def prime_info_for(address):
    live = (state.get("prime") or {}).get(address) if isinstance(state.get("prime"), dict) else None
    if live:
        out = dict(live)
        if out.get("hr_ghs") is None:
            row = db("SELECT hr_ghs_est, work_seen_ts FROM prime_miners WHERE address=?", (address,), one=True)
            if row:
                out["hr_ghs"] = float(row["hr_ghs_est"] or 0)
                seen = int(row["work_seen_ts"] or 0) if row["work_seen_ts"] else 0
                out.setdefault("last_share_s", float(max(0, int(time.time()) - seen)) if seen else 0.0)
        return out
    # Not in the live TIDES window — leftover sqlite work/percent is yesterday's credit,
    # not what a block found now would pay. Do not show it as current attribution.
    row = db("SELECT peak_work, last_ts, hr_ghs_est, work_seen_ts FROM prime_miners WHERE address=?", (address,), one=True)
    if not row:
        return {}
    seen = int(row["work_seen_ts"] or 0) if row["work_seen_ts"] else 0
    age = (int(time.time()) - seen) if seen else 10**9
    hr = float(row["hr_ghs_est"] or 0)
    if age >= 600:
        hr = 0.0
    elif hr > 1e-6:
        hr = hr * max(0.0, 1.0 - age / 600.0)
    return {
        "window_work": 0,
        "window_percent": 0.0,
        "window_sats": 0,
        "window_shares": 0,
        "carry_sats": 0,
        "payable": False,
        "window_peak": int(row["peak_work"] or 0),
        "window_last_ts": int(row["last_ts"] or 0),
        "hr_ghs": hr,
        "last_share_s": float(age) if seen else 0.0,
    }


def _share_age_s(value, *, missing=1e9):
    """Seconds since last share. 0 means just now — do not treat it as missing."""
    if value is None:
        return missing
    try:
        return float(value)
    except (TypeError, ValueError):
        return missing


def _prime_is_live(info, window_s=180):
    info = info or {}
    hr = float(info.get("hr_ghs") or 0)
    age = _share_age_s(info.get("last_share_s"), missing=0.0 if hr > 1e-6 else 1e9)
    return hr > 1e-6 and age < window_s


def attach_share_fields(rec):
    addr = rec.get("address") or ""
    worker = rec.get("worker") or ""
    life_a, life_r, _ = address_share_totals(addr)
    # A worker behind a DATUM gateway (prime_worker_records) carries Prime's own count for that
    # name. worker_shares is the house stratum's book: a stratum session of the same name is
    # a different machine.
    own_counts = bool(rec.get("prime_worker"))
    if own_counts:
        rec["shares_lifetime"] = int(rec.get("shares_lifetime") or 0)
    else:
        wrow = db("SELECT lifetime_acc FROM worker_shares WHERE address=? AND worker=?", (addr, worker), one=True)
        rec["shares_lifetime"] = int(wrow["lifetime_acc"]) if wrow else life_a
    rec["shares_session"] = int(rec.get("shares_session") if rec.get("shares_session") is not None else (rec.get("shares_acc") or 0))
    rec["shares_acc"] = rec["shares_lifetime"] or rec["shares_session"]
    rec["shares_rej"] = life_r if rec.get("shares_rej") is None else rec.get("shares_rej")
    info = prime_info_for(addr)
    rec["window_work"] = int(info.get("window_work") or 0)
    rec["window_percent"] = float(info.get("window_percent") or 0)
    rec["window_sats"] = int(info.get("window_sats") or 0)
    rec["window_shares"] = int(info.get("window_shares") or info.get("credits") or 0)
    rec["fee_path"] = info.get("fee_path") or ""
    rec["via"] = rec.get("via") or ("prime" if rec.get("ua") in ("DATUM gateway", "Prime window") else "stratum")
    _led_by, _ = _ledger_hashrate()
    phr = float(_led_by.get(addr) or 0.0) or float(info.get("hr_ghs") or 0)
    gwh = float((state.get("gateway_hr") or {}).get(addr) or 0)
    rec["credited_hr_ghs"] = phr
    rec["gateway_hr_ghs"] = gwh
    # The session's own reported rate. Records are re-attached on every request, and hr_ghs
    # below becomes the address-level credited rate, so keep the first (true) value.
    if "firmware_hr_ghs" not in rec:
        rec["firmware_hr_ghs"] = float(rec.get("hr_ghs") or 0)
    if not own_counts and (rec.get("via") in ("gateway", "prime") or rec.get("ua") in ("DATUM gateway", "Prime window")):
        ww = int(info.get("window_work") or rec.get("window_work") or 0)
        if ww and int(rec.get("shares_lifetime") or 0) < ww:
            rec["shares_lifetime"] = ww
            rec["shares_acc"] = ww
    display = phr if phr > 1e-6 else (gwh if gwh > 1e-6 else rec["firmware_hr_ghs"])
    if rec.get("path_hr_ghs") is not None:
        # The DATUM side of a mixed address: this row is one path, not the whole identity.
        display = float(rec.get("path_hr_ghs") or 0)
    if display > 1e-6:
        rec["hr_ghs"] = display
        if (gwh > 1e-6 or own_counts) and rec.get("last_share_s") is not None:
            pass
        elif info.get("last_share_s") is not None:
            rec["last_share_s"] = _share_age_s(info.get("last_share_s"), missing=0.0)
    return rec


def datum_portion_ghs(addr, credited_ghs, gateway_ghs):
    """The part of an address's credited rate that did not come through the house stratum.

    Prime credits one rate per identity whichever path the work took; the house stratum's
    accepted-diff rate is what arrived here. The difference is the miner's own gateway."""
    return max(0.0, float(credited_ghs or 0) - float(gateway_ghs or 0))


def datum_side_of_stratum_miner(info, credited_ghs, gateway_ghs):
    """GH/s an address on the house stratum is *also* delivering through a DATUM gateway
    right now, or 0.0 when it is a plain stratum miner.

    Prime's client list cannot answer this: an operator's gateway passes its users' own
    addresses through, so the identity on a live client is the operator's, not the
    miner's. What Prime does report per identity is the credited rate over every path and
    how much of the window's work came in on the stratum. Both have to agree before a
    stratum miner is called mixed: window work on the gateway path, and a credited rate
    the house stratum's own accepted-diff rate does not account for. The rate check keeps a
    miner who switched to the stratum hours ago from staying "both" until its old gateway
    work leaves the window; the work check keeps rate-estimate noise on a pure stratum
    miner from inventing a gateway."""
    ww = int(info.get("window_work") or 0)
    sw = min(int(info.get("stratum_work") or 0), ww)
    if ww <= 0 or ww - sw < ww * 0.02:
        return 0.0
    phr = float(credited_ghs or 0)
    dhr = datum_portion_ghs(None, phr, gateway_ghs)
    if dhr < max(phr * 0.10, 1.0):
        return 0.0
    return dhr


def datum_side_record(addr, gw, info, path_hr, last_s=None):
    """A worker row for the DATUM side of an address that is also on the house stratum, so
    the miner page lists both paths instead of only the stratum sessions."""
    ww = int(info.get("window_work") or 0)
    return {
        "address": addr,
        "worker": gw.get("name") or "gateway",
        "user": addr,
        "host": "",
        "hr_ghs": path_hr,
        # The rate this row alone stands for. attach_share_fields rewrites hr_ghs to the
        # address-level credited figure; this survives so the workers table can show the split.
        "path_hr_ghs": path_hr,
        "vdiff": 0,
        "diff_acc": ww,
        "shares_acc": ww,
        "shares_session": 0,
        "shares_lifetime": ww,
        "diff_rej": 0,
        "shares_rej": 0,
        "last_share_s": _share_age_s(last_s if last_s is not None else gw.get("last_share_s"), missing=0.0),
        "ua": "DATUM gateway",
        "online": True,
        "via": "prime",
        "gateway_name": gw.get("name") or "",
        "gateway": gw.get("gateway") or "",
        "window_work": ww,
        "window_percent": float(info.get("window_percent") or 0),
        # Optional tip, as a percentage of what the address earns; 0 if it does not tip.
        "tip_percent": _tip_percent(info),
        "window_sats": int(info.get("window_sats") or 0),
        "window_shares": int(info.get("window_shares") or info.get("credits") or 0),
    }


# A worker name is whatever a miner typed into its machine, relayed by its gateway and cut to
# 32 printable characters by primed. Cut again here: this is the last stop before a page.
PRIME_WORKER_NAME_MAX = 32
# A worker is listed while primed still counts work for it: its rate is over ten minutes.
PRIME_WORKER_LIVE_S = 600


def _prime_worker_row(w, client):
    """One entry of a primed client's `workers` / `workers_overflow`, or None if it is not one."""
    if not isinstance(w, dict):
        return None
    ident = str(w.get("identity") or "").strip()
    if not ident:
        return None
    try:
        row = {
            "identity": ident,
            "name": "".join(ch if 33 <= ord(ch) < 127 else "_" for ch in str(w.get("name") or ""))[:PRIME_WORKER_NAME_MAX],
            "hr_ghs": min(max(float(w.get("hashrate_ghs") or 0), 0.0), _PRIME_HR_CAP_GHS),
            "work": max(int(w.get("work") or 0), 0),
            "shares": max(int(w.get("shares") or 0), 0),
            "last_share_s": max(float(w.get("last_share_s") or 0), 0.0),
            "names": max(int(w.get("names") or 0), 0),
        }
    except (TypeError, ValueError):
        return None
    row["gateway"] = str(client.get("gateway") or "")
    row["gateway_name"] = str(client.get("secondary_tag") or client.get("name") or "").strip()[:40]
    return row


def prime_workers_by_address(clients=None):
    """address -> {"named": [...], "unnamed": [...], "more": [...]} from primed's client rows.

    `named` are the workers a DATUM gateway forwarded for that address, `unnamed` is work sent
    under the bare address, and `more` is what primed evicted past its limits (a count of
    names and their work). An address is absent when no connected DATUM gateway reports
    workers for it: an older primed, or an address only on the house stratum, whose workers
    come from the gateway itself. Display only; nothing here feeds a payout.
    """
    if clients is None:
        clients = (state.get("prime_meta") or {}).get("clients") or []
    out = {}
    for c in clients or []:
        if not isinstance(c, dict) or c.get("offline") or _is_own_gateway(c):
            continue
        workers = c.get("workers")
        if not isinstance(workers, list):
            continue
        for key, source in (("named", workers), ("more", c.get("workers_overflow") or [])):
            for w in source if isinstance(source, list) else []:
                row = _prime_worker_row(w, c)
                if row is None:
                    continue
                book = out.setdefault(row["identity"], {"named": [], "unnamed": [], "more": []})
                book["unnamed" if key == "named" and not row["name"] else key].append(row)
    return out


def _prime_worker_live(row):
    return row["hr_ghs"] > 1e-6 and row["last_share_s"] < PRIME_WORKER_LIVE_S


def prime_worker_records(addr, info, book, fallback_gw=None):
    """Miner rows for the workers hashing for `addr` through DATUM gateways, one per name.

    Empty when no named worker is live: the caller then shows the single gateway row it always
    has. Work under the bare address and work primed evicted each get one row beside the named
    ones, so the rows still add up. The window fields are the address's, as on every row.
    """
    book = book or {}
    named = sorted((w for w in book.get("named") or [] if _prime_worker_live(w)), key=lambda w: (w["name"], w["gateway"]))
    if not named:
        return []
    fallback_gw = fallback_gw or {}
    ww = int(info.get("window_work") or 0)

    def record(w, worker, **extra):
        rec = {
            "address": addr,
            "worker": worker,
            "user": f"{addr}.{worker}" if w["name"] else addr,
            "host": "",
            "hr_ghs": w["hr_ghs"],
            # attach_share_fields rewrites hr_ghs to the address's credited rate; this is the row's own
            "path_hr_ghs": w["hr_ghs"],
            "vdiff": 0,
            # accepted difficulty and share count since this gateway session began
            "diff_acc": w["work"],
            "shares_acc": w["work"],
            "shares_session": w["shares"],
            "shares_lifetime": w["work"],
            "diff_rej": 0,
            "shares_rej": 0,
            "last_share_s": w["last_share_s"],
            "ua": "DATUM gateway",
            "online": True,
            "via": "prime",
            "prime_worker": True,
            "gateway_name": w["gateway_name"] or fallback_gw.get("name") or "",
            "gateway": w["gateway"] or fallback_gw.get("gateway") or "",
            "window_work": ww,
            "window_percent": float(info.get("window_percent") or 0),
            # Optional tip, as a percentage of what the address earns; 0 if it does not tip.
            "tip_percent": _tip_percent(info),
            "window_sats": int(info.get("window_sats") or 0),
            "window_shares": int(info.get("window_shares") or info.get("credits") or 0),
        }
        rec.update(extra)
        return rec

    def together(rows):
        live = [w for w in rows if _prime_worker_live(w)]
        if not live:
            return None
        first = live[0]
        return {
            "identity": addr,
            "name": "",
            "hr_ghs": sum(w["hr_ghs"] for w in live),
            "work": sum(w["work"] for w in live),
            "shares": sum(w["shares"] for w in live),
            "last_share_s": min(w["last_share_s"] for w in live),
            "names": sum(w["names"] for w in live),
            "gateway": first["gateway"] if all(w["gateway"] == first["gateway"] for w in live) else "",
            "gateway_name": first["gateway_name"] if all(w["gateway_name"] == first["gateway_name"] for w in live) else "",
        }

    recs = [record(w, w["name"]) for w in named]
    bare = together(book.get("unnamed") or [])
    if bare:
        recs.append(record(bare, "", worker_unnamed=True))
    more = together(book.get("more") or [])
    if more:
        recs.append(record(more, "", worker_overflow=more["names"]))
    return recs


def prime_worker_names_missing(addr, book):
    """True when a DATUM gateway is hashing for `addr` and forwards no worker name for it.

    Either the gateway has both `pool_pass_workers` and `pool_pass_full_users` off, or the
    machines are set up with the bare address. False when primed does not report workers at
    all (nothing to say), and when any named worker is live."""
    book = book or {}
    if any(_prime_worker_live(w) for w in book.get("named") or []):
        return False
    return any(_prime_worker_live(w) for w in book.get("unnamed") or [])


def merge_prime_online(miners):
    by = state.get("prime") or {}
    if not isinstance(by, dict):
        by = {}
    have = {m.get("address") for m in miners}
    workers = prime_workers_by_address()
    for m in miners:
        addr = m.get("address") or ""
        info = by.get(addr) or prime_info_for(addr)
        if info:
            m["window_work"] = int(info.get("window_work") or 0)
            m["window_percent"] = float(info.get("window_percent") or 0)
            m["window_sats"] = int(info.get("window_sats") or 0)
            m["window_shares"] = int(info.get("window_shares") or info.get("credits") or 0)
        if addr in by:
            if m.get("ua") in ("DATUM gateway", "Prime window") or m.get("via") in ("gateway", "prime"):
                if m.get("via") != "stratum":
                    m["via"] = "prime"
            elif m.get("via") == "stratum":
                m["via"] = "stratum"
            elif m.get("host") or (m.get("ua") and m.get("ua") != "DATUM gateway"):
                m["via"] = "stratum"
        attach_share_fields(m)
    extras = []
    # An address hashing through its own DATUM gateway *and* the house stratum at once. The
    # stratum sessions are already in `miners`; without this row the gateway side is
    # invisible, the page calls the miner "stratum" while the window bills it "datum", and
    # the workers add up to a fraction of the credited rate.
    stratum_here = {m.get("address") for m in miners if (m.get("via") or "stratum") == "stratum"}
    names = None
    for addr in have & set(by) & stratum_here:
        info = by.get(addr) or {}
        dhr = datum_side_of_stratum_miner(info, info.get("hr_ghs"), (state.get("gateway_hr") or {}).get(addr))
        if dhr <= 0:
            continue
        if names is None:
            names = gateway_names_by_address()
        named = prime_worker_records(addr, info, workers.get(addr), names.get(addr))
        if named:
            extras.extend(attach_share_fields(rec) for rec in named)
            continue
        rec = datum_side_record(addr, names.get(addr) or {}, info, dhr, last_s=info.get("last_share_s"))
        rec["worker_names_missing"] = prime_worker_names_missing(addr, workers.get(addr))
        attach_share_fields(rec)
        extras.append(rec)
    for addr, info in by.items():
        if addr in have:
            continue
        if _prime_is_live(info):
            if names is None:
                names = gateway_names_by_address()
            named = prime_worker_records(addr, info, workers.get(addr), names.get(addr))
            if named:
                extras.extend(attach_share_fields(rec) for rec in named)
                continue
        last_s = _share_age_s(info.get("last_share_s"), missing=0.0)
        ww = int(info.get("window_work") or 0)
        rec = {
            "address": addr,
            "worker": "window",
            "user": addr,
            "host": "",
            "hr_ghs": float(info.get("hr_ghs") or 0),
            "vdiff": 0,
            "diff_acc": ww,
            "shares_acc": ww,
            "shares_session": 0,
            "shares_lifetime": ww,
            "diff_rej": 0,
            "shares_rej": 0,
            "last_share_s": last_s,
            "ua": "Prime window",
            "online": _prime_is_live(info),
            "via": "prime",
            "window_work": ww,
            "window_percent": float(info.get("window_percent") or 0),
            # Optional tip, as a percentage of what the address earns; 0 if it does not tip.
            "tip_percent": _tip_percent(info),
            "window_sats": int(info.get("window_sats") or 0),
            "window_shares": int(info.get("window_shares") or info.get("credits") or 0),
            "worker_names_missing": prime_worker_names_missing(addr, workers.get(addr)),
        }
        attach_share_fields(rec)
        rec["online"] = rec.get("online") or _prime_is_live(rec)
        if rec.get("online"):
            extras.append(rec)
    return miners + extras


def ensure_open_round():
    openr = db("SELECT id FROM rounds WHERE status='open' ORDER BY id DESC", one=True)
    if not openr:
        db(
            "INSERT INTO rounds(started_ts,status,total_work) VALUES(?, 'open', 0)",
            (int(time.time()),),
            write=True,
        )


def _new_reader():
    c = sqlite3.connect(DB, check_same_thread=False, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=8000")
    return c


@contextlib.contextmanager
def _reader():
    """Borrow one of a few reader connections.

    One shared connection behind one lock serialised every query in the process, so a
    cold cache turned each request into a queue: the address-history query is seconds of
    work, and 24 of them back to back meant the inflight table filled and /api/miner
    started answering 503. WAL lets readers overlap each other and the writer.

    A small pool rather than one per thread: this server is thread-per-connection, and a
    fresh connection starts with an empty page cache, so a few long-lived readers are
    both bounded and warm."""
    try:
        c = _reader_pool.get_nowait()
    except queue.Empty:
        c = _new_reader()
    try:
        yield c
    finally:
        try:
            _reader_pool.put_nowait(c)
        except queue.Full:
            c.close()


def _checkpoint_wal():
    """Force the WAL back into the database. `wal_autocheckpoint` gives up whenever a
    reader is mid-scan, so on the writer we ask for it outright on a schedule; RESTART
    rather than TRUNCATE so it does not wait for readers to drain."""
    if NO_WRITE:
        return
    try:
        with lock:
            row = db_conn.execute("PRAGMA wal_checkpoint(RESTART)").fetchone()
        print("wal_checkpoint", tuple(row) if row else None, flush=True)
    except sqlite3.Error as e:
        print("wal_checkpoint", e, flush=True)


def db(q, args=(), one=False, write=False):
    if write and NO_WRITE:
        return None
    if write:
        # Writes stay on the one connection under the one lock: a single writer per
        # process, and only the :8888 instance writes at all.
        with lock:
            cur = db_conn.execute(q, args)
            db_conn.commit()
            return cur.lastrowid
    with _reader() as c:
        rows = c.execute(q, args).fetchall()
    return rows[0] if one and rows else (rows if not one else None)


def _curl_quote(s):
    """Quote a value for a curl config file (`-K`): double quotes, backslash escapes."""
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def curl(url, digest=False, timeout=3, headers=None):
    # Credentials go to curl through a config file on stdin (`-K -`), never on the command
    # line, where every local process could read them from /proc/*/cmdline.
    cmd = ["curl", "-sS", "--max-time", str(timeout), "-K", "-"]
    conf = [f"url = {_curl_quote(url)}"]
    for h in headers or ():
        conf.append(f"header = {_curl_quote(h)}")
    if digest:
        u, p = datum_user_pass()
        conf += ["digest", f"user = {_curl_quote(f'{u}:{p}')}"]
    try:
        return subprocess.run(
            cmd, input="\n".join(conf).encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=timeout + 5, check=True,
        ).stdout.decode("utf-8", "replace")
    except Exception:
        return ""


def rpc(method, params=None):
    if not COOKIE.exists():
        return None
    auth = COOKIE.read_text().strip()
    payload = json.dumps({"jsonrpc": "1.0", "id": "p", "method": method, "params": params or []})
    conf = "\n".join(
        [
            f"url = {_curl_quote(RPC_URL)}",
            f"user = {_curl_quote(auth)}",
            f"data-binary = {_curl_quote(payload)}",
            'header = "content-type:text/plain"',
        ]
    )
    try:
        out = subprocess.run(
            ["curl", "-sS", "--max-time", "8", "-K", "-"],
            input=conf.encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15, check=True,
        ).stdout
        return json.loads(out).get("result")
    except Exception:
        return None


def rpc_batch(calls, timeout=20):
    """Several node calls in one request: `calls` is [(method, params)], the answer their results
    in the same order (None where a call failed), or None if the node did not answer. One curl
    for the lot, where rpc() forks one per call."""
    if not calls:
        return []
    if not COOKIE.exists():
        return None
    auth = COOKIE.read_text().strip()
    payload = json.dumps([{"jsonrpc": "1.0", "id": i, "method": m, "params": prm or []} for i, (m, prm) in enumerate(calls)])
    conf = "\n".join(
        [
            f"url = {_curl_quote(RPC_URL)}",
            f"user = {_curl_quote(auth)}",
            f"data-binary = {_curl_quote(payload)}",
            'header = "content-type:text/plain"',
        ]
    )
    try:
        out = subprocess.run(
            ["curl", "-sS", "--max-time", str(timeout), "-K", "-"],
            input=conf.encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout + 5, check=True,
        ).stdout
        rows = json.loads(out)
    except Exception:
        return None
    if not isinstance(rows, list):
        return None
    got = {r.get("id"): r.get("result") for r in rows if isinstance(r, dict)}
    return [got.get(i) for i in range(len(calls))]


# Short-lived response cache for the anonymous API. Every one of these endpoints forks curl
# to bitcoind or the mempool API, or walks the database, per request; behind Cloudflare
# that is a fork-per-request the whole internet can drive. Payloads change on the order of
# seconds anyway.
_resp_cache = {}
_resp_cache_lock = threading.Lock()
_RESP_CACHE_MAX = 512
_BLOCKHASH_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_PEER_V4_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.\d{1,3}\.\d{1,3}(?::\d+)?$")
_PEER_V4_PART_RE = re.compile(r"^(\d{1,3})(?:\.(\d{1,3}))?[\d.:]*$")
_PEER_V6_RE = re.compile(r"^\[?([0-9a-fA-F]{0,4}):([0-9a-fA-F]{0,4}):[0-9a-fA-F:.]*\]?(?::\d+)?$")


def _mask_peer(value):
    """A miner's network address, coarse enough to tell two rigs apart and no finer. The API is
    public and CORS-open, and served whole it mapped every payout address to a home IP and the
    firmware behind it."""
    out = []
    for part in str(value or "").split("+"):
        m = _PEER_V4_RE.match(part)
        if m:
            out.append(f"{m.group(1)}.{m.group(2)}.x.x")
            continue
        # Several sessions are joined with "+" and the string is cut at a fixed length, so the
        # last one can be the front of an address: all digits and dots, but not a whole one.
        m = _PEER_V4_PART_RE.match(part)
        if m:
            out.append(f"{m.group(1)}.{m.group(2)}.x.x" if m.group(2) else "x")
            continue
        m = _PEER_V6_RE.match(part) if ":" in part else None
        out.append(f"{m.group(1)}:{m.group(2)}::x" if m else part)
    return "+".join(out)


def public_view(doc):
    """`doc` with every miner peer address masked, for anything that leaves over HTTP. The
    full value stays in memory, where it is only used to tell sessions apart."""
    if isinstance(doc, dict):
        return {k: (_mask_peer(v) if k == "host" and isinstance(v, str) else public_view(v)) for k, v in doc.items()}
    if isinstance(doc, list):
        return [public_view(v) for v in doc]
    return doc

# A fixed set of locks shared by hash of the key. One lock per key, kept for ever, was a table
# any client could grow without limit: keys are request paths (`/api/miner/<anything>`).
_cache_compute_locks = [threading.Lock() for _ in range(64)]
_cache_refreshing = set()
# Stale hits are answered at once and refreshed in the background. Without a ceiling those
# refreshes (an RPC, a database walk, a curl fork each) escaped the request throttle entirely:
# a few hundred primed keys asked for again every few seconds ran a few hundred at a time.
_BG_REFRESH = threading.BoundedSemaphore(4)


# How long a request waits for another thread's build of its key (or of a key on the same lock)
# before it gives up. Under the 20 s the socket and the Pages worker allow, so a builder that
# never returns costs each request this long and no more.
_COMPUTE_WAIT_S = 10.0
# Set while this thread runs a builder for cached(): a cached() call made from inside one is
# nested, and must not wait for a compute lock.
_cache_tls = threading.local()
_cache_busy_logged = [0.0]


class CacheBusy(Exception):
    """The build of this key did not finish within _COMPUTE_WAIT_S and there is no older copy
    to give instead. Answered as a 503."""


def _compute_lock(key):
    return _cache_compute_locks[hash(key) % len(_cache_compute_locks)]


def cache_peek(key):
    """The last payload built for `key`, however old, or None. Lets the busy path answer
    a miner looking at its own stats with slightly stale numbers instead of a 503."""
    with _resp_cache_lock:
        hit = _resp_cache.get(key)
    return hit[1] if hit else None


def _cache_store(key, val):
    now = time.time()
    with _resp_cache_lock:
        if len(_resp_cache) >= _RESP_CACHE_MAX:
            for k in sorted(_resp_cache, key=lambda k: _resp_cache[k][0])[: _RESP_CACHE_MAX // 4]:
                _resp_cache.pop(k, None)
        _resp_cache[key] = (now, val)
    return val


# A stale copy may stand in while a background thread rebuilds it, but only this many TTLs old.
# Past that the request rebuilds it itself. Without the bound, a refresh that could not start (all
# _BG_REFRESH slots busy) or never finished left the old copy going out indefinitely: on
# 2026-09-22 the public 6h chart was served 2.4 hours old while the samples were current.
_STALE_TTLS = 5
_STALE_FLOOR_S = 20


def cached(key, ttl, fn):
    """Fresh hit, else a recent-enough stale payload while one thread refreshes, else rebuild.

    If the rebuild raises, the last good payload is returned rather than an error: an old answer
    is better than none, and the failure is logged so a stuck builder is visible.

    Builders call cached() for other keys (`pool` reads `overflow`, a miner page reads `solo`),
    and 64 locks are shared by every key. A thread therefore only ever waits for a compute lock
    while it holds none: a nested call takes its lock if it is free and builds without it if
    not. Waiting there hung the reader on 2026-10-08, when the inner key hashed to the lock
    the thread already held, and two threads holding one lock each and wanting the other's
    would hang the same way. Building without the lock can build one payload twice, which is
    only wasted work. The wait that remains is bounded: past _COMPUTE_WAIT_S the last good
    payload goes out, or CacheBusy if there is none.
    """
    now = time.time()
    with _resp_cache_lock:
        hit = _resp_cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
        age = (now - hit[0]) if hit else None
        stale = hit[1] if hit and age < max(ttl * _STALE_TTLS, _STALE_FLOOR_S) else None
        last_good = hit[1] if hit else None
        refreshing = key in _cache_refreshing
    if stale is not None:
        if not refreshing:

            def _bg():
                try:
                    _cache_store(key, fn())
                except Exception as e:
                    print("cache", key, e, flush=True)
                finally:
                    _BG_REFRESH.release()
                    with _resp_cache_lock:
                        _cache_refreshing.discard(key)

            # no slot free: the stale copy goes out and the next request for it tries again
            if _BG_REFRESH.acquire(blocking=False):
                with _resp_cache_lock:
                    start = key not in _cache_refreshing
                    if start:
                        _cache_refreshing.add(key)
                if start:
                    threading.Thread(target=_bg, daemon=True).start()
                else:
                    _BG_REFRESH.release()
        return stale
    lock = _compute_lock(key)
    depth = getattr(_cache_tls, "building", 0)
    if depth:
        locked = lock.acquire(blocking=False)
    else:
        locked = lock.acquire(timeout=_COMPUTE_WAIT_S)
        if not locked:
            now = time.time()
            if now - _cache_busy_logged[0] > 10:
                _cache_busy_logged[0] = now
                print("cache", key, f"waited {_COMPUTE_WAIT_S:.0f}s for its compute lock: a builder is stuck or slow", flush=True)
            if last_good is None:
                raise CacheBusy(key)
            return last_good
    try:
        now = time.time()
        with _resp_cache_lock:
            hit = _resp_cache.get(key)
            if hit and now - hit[0] < ttl:
                return hit[1]
        _cache_tls.building = depth + 1
        try:
            return _cache_store(key, fn())
        except Exception as e:
            if last_good is None:
                raise
            print("cache", key, "rebuild failed, serving copy aged %.0fs:" % age, e, flush=True)
            return last_good
        finally:
            _cache_tls.building = depth
    finally:
        if locked:
            lock.release()


# Bitcoin (ticker BTCB2) USD: volume-weighted average of NonKYC's two books, BTCB2/USDT and
# BTCB2/BTC. Each is weighted by its 24h volume in USD (USDT treated as $1); the BTC book's last
# price is turned into USD with the BTC/USD quote the rentals page already keeps.
_NONKYC_USDT = "https://api.nonkyc.io/api/v2/ticker/BTCB2_USDT"
_NONKYC_BTC = "https://api.nonkyc.io/api/v2/ticker/BTCB2_BTC"
_NONKYC_USDT_URL = "https://nonkyc.io/market/BTCB2_USDT"
_NONKYC_BTC_URL = "https://nonkyc.io/market/BTCB2_BTC"
_price_lock = threading.Lock()
_price_cache = {"doc": None, "ts": 0.0, "refreshing": False}


def _pos_float(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    if v != v or v <= 0:
        return None
    return v


def _http_json(url, timeout=8):
    raw = curl(url, timeout=timeout)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def _nonkyc_ticker(url):
    """(last, 24h volume in USD) of one NonKYC book; the last price is in the book's own quote coin."""
    d = _http_json(url)
    if not isinstance(d, dict):
        return None, None
    return _pos_float(d.get("last_price")), _pos_float(d.get("usd_volume_est"))


def _btc_usd():
    def get_text(url):
        raw = curl(url, timeout=8, headers=("Accept: application/json",))
        if not raw:
            raise RuntimeError("empty response")
        return raw

    try:
        return _pos_float(rentals.btc_usd_catalog(get_text)[0])
    except Exception:
        return None


def volume_weighted_usd(quotes):
    """quotes: iterable of (last, volume_usd). Weight by volume; fall back to a simple mean."""
    priced = [(p, v) for p, v in quotes if p is not None]
    if not priced:
        return None, "none"
    weighted = [(p, v) for p, v in priced if v]
    if weighted:
        return sum(p * v for p, v in weighted) / sum(v for _, v in weighted), "volume_weighted"
    return sum(p for p, _ in priced) / len(priced), "average"


def _fiat_from_sha_basket(usd):
    """Scale EUR/GBP/… from the mempool backend's SHA basket so those currencies stay relative to USD."""
    extras = {}
    raw = curl(f"{MEMPOOL_API.rstrip('/')}/api/v1/prices", timeout=3)
    try:
        fx = json.loads(raw) if raw else {}
    except Exception:
        fx = {}
    if not isinstance(fx, dict):
        return extras
    sha = _pos_float(fx.get("USD"))
    if not sha:
        return extras
    for k, v in fx.items():
        if k in ("time", "USD"):
            continue
        n = _pos_float(v)
        if n:
            extras[k] = round(usd * (n / sha), 2)
    return extras


def _price_quotes():
    """((USDT last, volume), (BTC last, volume), BTC/USD). A book that did not answer is (None, None)."""
    box = {"usdt": (None, None), "btc": (None, None), "btc_usd": None}

    def run(key, fn, *args):
        box[key] = fn(*args)

    threads = [
        threading.Thread(target=run, args=("usdt", _nonkyc_ticker, _NONKYC_USDT), daemon=True),
        threading.Thread(target=run, args=("btc", _nonkyc_ticker, _NONKYC_BTC), daemon=True),
        threading.Thread(target=run, args=("btc_usd", _btc_usd), daemon=True),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    return box["usdt"], box["btc"], box["btc_usd"]


def _price_sources(usdt_last=None, usdt_vol=None, btc_last=None, btc_vol=None, btc_usd=None, btc_last_usd=None):
    return {
        "nonkyc": {"pair": "BTCB2_USDT", "last": usdt_last, "volume": usdt_vol, "url": _NONKYC_USDT_URL},
        "nonkyc_btc": {
            "pair": "BTCB2_BTC",
            "last": btc_last,
            "last_usd": btc_last_usd,
            "btc_usd": btc_usd,
            "volume": btc_vol,
            "url": _NONKYC_BTC_URL,
        },
    }


def _price_compute():
    """BTCB2 USD plus mempool-shaped fiat keys. Last good print is kept if both books fail."""
    now = time.time()
    (usdt_last, usdt_vol), (btc_last, btc_vol), btc_usd = _price_quotes()
    # Without a BTC/USD quote the BTC book has no USD price and is left out.
    btc_last_usd = round(btc_last * btc_usd, 2) if btc_last and btc_usd else None
    usd, method = volume_weighted_usd(((usdt_last, usdt_vol), (btc_last_usd, btc_vol)))
    n_quotes = sum(1 for v in (usdt_last, btc_last_usd) if v is not None)
    if usd is not None:
        doc = {
            "USD": round(usd, 2),
            "time": int(now),
            "stale": False,
            "pair": "BTCB2",
            "method": method,
            "sources": _price_sources(usdt_last, usdt_vol, btc_last, btc_vol, btc_usd, btc_last_usd),
            "average_of": n_quotes,
        }
        doc.update(_fiat_from_sha_basket(usd))
        with _price_lock:
            _price_cache["doc"] = doc
            _price_cache["ts"] = now
        return doc
    with _price_lock:
        _price_cache["ts"] = now
        if _price_cache["doc"]:
            stale = dict(_price_cache["doc"])
            stale["stale"] = True
            return stale
    return {
        "USD": None,
        "time": int(now),
        "stale": True,
        "pair": "BTCB2",
        "method": "none",
        "sources": _price_sources(),
        "average_of": 0,
    }


def _price_refresh_bg():
    try:
        _price_compute()
    except Exception as e:
        print("price", e, flush=True)
    finally:
        with _price_lock:
            _price_cache["refreshing"] = False


def price_payload():
    now = time.time()
    with _price_lock:
        doc = _price_cache["doc"]
        age = now - _price_cache["ts"]
        if doc and age < 45:
            return doc
        if doc:
            if not _price_cache["refreshing"]:
                _price_cache["refreshing"] = True
                threading.Thread(target=_price_refresh_bg, daemon=True).start()
            stale = dict(doc)
            stale["stale"] = True
            return stale
    return _price_compute()


def mempool_prices_payload():
    """Same shape as stock mempool /api/v1/prices: {time, USD, EUR, …}."""
    p = price_payload()
    out = {"time": int(p.get("time") or time.time())}
    if p.get("USD") is not None:
        out["USD"] = p["USD"]
    for k, v in p.items():
        if k in ("USD", "time", "stale", "pair", "sources", "average_of", "method"):
            continue
        if isinstance(v, (int, float)):
            out[k] = v
    return out


# BT-Miners BTCB2 collection (WooCommerce Store API). Public, no key. Category 1470 is
# https://bt-miners.com/collections/btcb2-miners/ — BLAKE2b/Siacoin boxes that hash this chain.
_BT_MINERS_COLLECTION = "https://bt-miners.com/collections/btcb2-miners/"
_BT_MINERS_API = (
    "https://bt-miners.com/wp-json/wc/store/v1/products?category=1470&per_page=50&orderby=price&order=asc"
)
_HR_IN_TITLE = re.compile(r"(\d+(?:\.\d+)?)\s*(T|G|M|K)H/?s", re.I)
_hardware_lock = threading.Lock()
_hardware_cache = {"miners": None, "ts": 0.0, "refreshing": False, "error": ""}


def _wc_attr(product, name):
    want = name.strip().lower()
    for a in product.get("attributes") or []:
        if (a.get("name") or "").strip().lower() != want:
            continue
        terms = a.get("terms") or []
        if not terms:
            return ""
        default = next((t for t in terms if t.get("default")), terms[0])
        return str(default.get("name") or "")
    return ""


def _ths_from_product(product):
    """Advertised BLAKE2b hashrate in TH/s. Title first: dual-mode boxes (HS5) put HNS in the attribute."""
    title = html.unescape(product.get("name") or "")
    m = _HR_IN_TITLE.search(title)
    if m:
        n = float(m.group(1))
        unit = m.group(2).upper()
        return n * {"T": 1.0, "G": 1e-3, "M": 1e-6, "K": 1e-9}[unit]
    raw = _wc_attr(product, "Hashrate")
    try:
        hs = float(raw)
    except (TypeError, ValueError):
        return None
    return (hs / 1e12) if hs > 0 else None


def _usd_from_wc_prices(prices):
    if not isinstance(prices, dict):
        return None
    raw = prices.get("price")
    if raw in (None, "", []):
        return None
    try:
        minor = int(prices.get("currency_minor_unit") or 2)
        return float(raw) / (10 ** minor)
    except (TypeError, ValueError):
        return None


def _watts_from_product(product):
    raw = _wc_attr(product, "Power")
    try:
        w = float(raw)
    except (TypeError, ValueError):
        return None
    return w if w > 0 else None


def _normalize_bt_miners(raw):
    miners = []
    for p in raw or []:
        if not isinstance(p, dict):
            continue
        name = html.unescape(p.get("name") or "").strip()
        url = (p.get("permalink") or "").strip()
        if not name or not url:
            continue
        if "hosting" in name.lower() and "miner" not in name.lower():
            continue
        ths = _ths_from_product(p)
        if ths is None or ths <= 0:
            continue
        imgs = p.get("images") or []
        image = ""
        if imgs and isinstance(imgs[0], dict):
            image = imgs[0].get("thumbnail") or imgs[0].get("src") or ""
        watts = _watts_from_product(p)
        miners.append(
            {
                "id": p.get("id"),
                "name": name,
                "model": html.unescape(_wc_attr(p, "pcname") or name),
                "url": url,
                "sku": html.unescape(p.get("sku") or ""),
                "ths": ths,
                "watts": watts,
                "price_usd": _usd_from_wc_prices(p.get("prices") or {}),
                "in_stock": bool(p.get("is_in_stock")),
                "condition": html.unescape(_wc_attr(p, "Condition") or ""),
                "image": image,
            }
        )
    miners.sort(key=lambda m: (-(m.get("ths") or 0), m.get("name") or ""))
    return miners


def _hardware_fetch():
    raw = curl(
        _BT_MINERS_API,
        timeout=12,
        headers=(
            "User-Agent: LazarusPool/1.0 (+https://pool.lazarus-xbt.xyz)",
            "Accept: application/json",
        ),
    )
    if not raw:
        raise RuntimeError("bt-miners catalog empty")
    data = json.loads(raw)
    if not isinstance(data, list):
        raise RuntimeError("bt-miners catalog unexpected")
    miners = _normalize_bt_miners(data)
    if not miners:
        raise RuntimeError("bt-miners catalog parsed empty")
    return miners


def _hardware_refresh_bg():
    try:
        miners = _hardware_fetch()
        with _hardware_lock:
            _hardware_cache["miners"] = miners
            _hardware_cache["ts"] = time.time()
            _hardware_cache["error"] = ""
    except Exception as e:
        print("hardware", e, flush=True)
        with _hardware_lock:
            _hardware_cache["error"] = str(e)
            if _hardware_cache["miners"] is None:
                _hardware_cache["ts"] = time.time()
    finally:
        with _hardware_lock:
            _hardware_cache["refreshing"] = False


def hardware_catalog(max_age=900.0):
    """Listed BTCB2 machines. Stale-while-revalidate so a shop outage does not stall the UI."""
    now = time.time()
    with _hardware_lock:
        miners = _hardware_cache["miners"]
        age = now - _hardware_cache["ts"]
        err = _hardware_cache["error"]
        if miners and age < max_age:
            return miners, err
        if not _hardware_cache["refreshing"]:
            _hardware_cache["refreshing"] = True
            threading.Thread(target=_hardware_refresh_bg, daemon=True).start()
        if miners:
            return miners, err
    try:
        miners = _hardware_fetch()
        with _hardware_lock:
            _hardware_cache["miners"] = miners
            _hardware_cache["ts"] = time.time()
            _hardware_cache["error"] = ""
        return miners, ""
    except Exception as e:
        print("hardware", e, flush=True)
        with _hardware_lock:
            _hardware_cache["error"] = str(e)
            return _hardware_cache["miners"] or [], str(e)


def hardware_payload():
    catalog, err = hardware_catalog()
    pool = cache_peek("pool") or {}
    if not pool.get("ths_btc_day"):
        try:
            pool = cached("pool", 5.0, pool_payload) or pool
        except Exception:
            pass
    px = price_payload()
    usd = px.get("USD")
    try:
        usd = float(usd) if usd is not None else None
    except (TypeError, ValueError):
        usd = None
    ths_gross = float(pool.get("ths_btc_day") or 0)
    ths_datum = float(pool.get("ths_btc_day_datum_bonus") or pool.get("ths_btc_day_datum") or 0)
    ths_stratum = float(pool.get("ths_btc_day_stratum") or 0)
    if ths_datum <= 0 and ths_gross > 0:
        ths_datum = ths_gross
    miners = []
    for m in catalog:
        ths = float(m.get("ths") or 0)
        xbt = (ths * ths_datum) if ths_datum > 0 and ths > 0 else None
        xbt_stratum = (ths * ths_stratum) if ths_stratum > 0 and ths > 0 else None
        row = dict(m)
        row["xbt_day"] = xbt
        row["usd_day"] = (xbt * usd) if xbt is not None and usd is not None else None
        row["xbt_day_stratum"] = xbt_stratum
        row["usd_day_stratum"] = (xbt_stratum * usd) if xbt_stratum is not None and usd is not None else None
        miners.append(row)
    return {
        "source": "BT-Miners",
        "source_url": _BT_MINERS_COLLECTION,
        "miners": miners,
        "price_usd": usd,
        "ths_btc_day": ths_datum,
        "ths_btc_day_stratum": ths_stratum,
        "difficulty": pool.get("difficulty"),
        "error": err or "",
        "note": "Estimates use current network difficulty and the 3.125 XBT base subsidy, through a DATUM gateway on Lazarus (0% fee). Electricity is not included. Prices are BT-Miners list prices.",
    }


def rentals_payload():
    """Blake2b rigs on RouteHash, with a Lazarus yield through your own DATUM gateway."""
    pool = cache_peek("pool") or {}
    if not pool.get("ths_btc_day"):
        try:
            pool = cached("pool", 5.0, pool_payload) or pool
        except Exception:
            pass
    px = price_payload()
    usd = px.get("USD")
    try:
        usd = float(usd) if usd is not None else None
    except (TypeError, ValueError):
        usd = None
    ths_gross = float(pool.get("ths_btc_day") or 0)
    ths_datum = float(pool.get("ths_btc_day_datum_bonus") or pool.get("ths_btc_day_datum") or 0)
    if ths_datum <= 0 and ths_gross > 0:
        ths_datum = ths_gross

    def get_text(url):
        raw = curl(
            url,
            timeout=12,
            headers=(
                "User-Agent: LazarusPool/1.0 (+https://pool.lazarus-xbt.xyz)",
                "Accept: application/json",
            ),
        )
        if not raw:
            raise RuntimeError("empty response")
        return raw

    return rentals.payload(ths_btc_day=ths_datum or None, xbt_usd=usd, get_text=get_text)


# Identities are DATUM usernames minus the worker suffix: an address, or whatever a
# gateway forwarded. Anything else is not a miner we could know about.
_ADDRESS_RE = re.compile(r"^[A-Za-z0-9._~-]{1,128}$")
# Concurrent expensive requests; extras 503. Stats/static still run when this is full.
_inflight = threading.BoundedSemaphore(24)


def parse_hr(s):
    m = re.search(r"([0-9.]+)\s*(H|KH|MH|GH|TH|PH)/s", s or "", re.I)
    if not m:
        return 0.0
    n = float(m.group(1))
    unit = m.group(2).upper()
    mul = {"H": 1e-9, "KH": 1e-6, "MH": 1e-3, "GH": 1, "TH": 1e3, "PH": 1e6}
    return n * mul.get(unit, 1)


def split_user(u):
    u = (u or "").strip()
    if "." in u:
        addr, worker = u.split(".", 1)
    else:
        addr, worker = u, ""
    return addr, worker


# merge_prime_online() asks the database about every identity in Prime's window, and a miner
# page needs the merged list twice. Built per request, that list kept both read replicas busy
# and every other request waiting behind it (2026-10-13). One build is shared for a few
# seconds instead; responses built from it are already cached for 5 s.
_ONLINE_TTL_S = 3.0
_online_cache = {"ts": 0.0, "rows": None}
_online_lock = threading.Lock()


def online_miners():
    """The merged online list: a fresh copy of each row, so a caller may change its own."""
    c = _online_cache
    rows = c["rows"]
    if rows is None or time.time() - c["ts"] >= _ONLINE_TTL_S:
        with _online_lock:
            rows = c["rows"]
            if rows is None or time.time() - c["ts"] >= _ONLINE_TTL_S:
                rows = merge_prime_online(list(state.get("miners") or []))
                c["rows"], c["ts"] = rows, time.time()
    return [dict(m) for m in rows]


def ascii_from_hex(hx):
    try:
        raw = bytes.fromhex(hx)
    except Exception:
        return ""
    return "".join(chr(x) if 32 <= x < 127 else "." for x in raw)


def secondary_coinbase_tag(coinbase_hex):
    """The gateway operator's own name from a DATUM coinbase, or "" if it carries none.

    `datum_gateway` writes the first push after the BIP34 height as
    ``<primary tag> 0x0F <secondary tag> 0x00``: the pool sets the primary ("Lazarus"), whoever
    runs the gateway sets the secondary. Our own gateway leaves it empty.
    """
    try:
        raw = bytes.fromhex(coinbase_hex or "")
    except Exception:
        return ""
    if not raw:
        return ""
    height_len = raw[0]
    if not 1 <= height_len <= 8 or len(raw) <= 1 + height_len:
        return ""
    i = 1 + height_len
    push = raw[i]
    if push == 0x4C:  # OP_PUSHDATA1
        i += 1
        if i >= len(raw):
            return ""
        push = raw[i]
    tags = raw[i + 1 : i + 1 + push]
    if len(tags) != push or 0x0F not in tags:
        return ""
    tag = tags.split(b"\x0f", 1)[1].split(b"\x00", 1)[0]
    return "".join(chr(b) for b in tag if 32 <= b < 127).strip()[:40]


def _fetch_overflow():
    """Gateway overflow status and the sessions it is relaying to other pools.

    The gateway answers `/proxied.json` with `{"overflow": {...}, "proxied": [...]}`; an
    old gateway (or a solo one) has no such route and answers HTML, which is treated as
    "no overflow feature"."""
    try:
        raw = curl(DATUM_URL + "/proxied.json", timeout=3)
        doc = json.loads(raw)
    except Exception:
        return {"overflow": None, "proxied": []}
    if not isinstance(doc, dict):
        return {"overflow": None, "proxied": []}
    rows = []
    for p in doc.get("proxied") or []:
        addr, worker = split_user(p.get("user") or "")
        rows.append(
            {
                "address": p.get("identity") or addr,
                "worker": p.get("worker") or worker,
                "user": p.get("user") or "",
                "host": p.get("host") or "",
                "ua": p.get("ua") or "",
                "upstream": p.get("upstream") or "",
                "upstream_url": p.get("upstream_url") or "",
                "miner_url": p.get("miner_url") or p.get("upstream_url") or "",
                "connected_s": int(p.get("connected_s") or 0),
                "submits": int(p.get("submits") or 0),
                "accepted": int(p.get("accepted") or 0),
                "rejected": int(p.get("rejected") or 0),
                # The upstream's own words for the last share it refused. Without it a relay
                # that is submitting steadily and being rejected reads as a healthy one.
                "last_reject": str(p.get("last_reject") or ""),
                "via": "relayed",
                "online": True,
            }
        )
    ov = doc.get("overflow")
    if isinstance(ov, dict):
        ov = {
            "mode": ov.get("mode"),
            "active": bool(ov.get("active")),
            "active_since_unix": ov.get("active_since_unix") or 0,
            "share_pct": float(ov.get("share_pct") or 0),
            "enter_pct": ov.get("enter_pct"),
            "exit_pct": ov.get("exit_pct"),
            "pool_hs": float(ov.get("pool_hs") or 0),
            "stratum_hs": float(ov.get("stratum_hs") or 0),
            "datum_hs": float(ov.get("datum_hs") or 0),
            "net_hs": float(ov.get("net_hs") or 0),
            "meter_ok": bool(ov.get("meter_ok")),
            "meter_updated_unix": ov.get("meter_updated_unix") or 0,
            "proxied_sessions": int(ov.get("proxied_sessions") or 0),
            "proxied_total": int(ov.get("proxied_total") or 0),
            "upstreams": [
                {
                    "name": u.get("name"),
                    "url": u.get("url"),
                    "host": u.get("host"),
                    "port": u.get("port"),
                    "healthy": bool(u.get("healthy")),
                    "sessions": int(u.get("sessions") or 0),
                }
                for u in (ov.get("upstreams") or [])
            ],
        }
    else:
        ov = None
    return {"overflow": ov, "proxied": rows}


def overflow_doc():
    return cached("overflow", 5.0, _fetch_overflow)


def _scrape_datum_home(url):
    home = curl(url + "/")
    text_home = re.sub(r"<[^>]+>", " ", home)
    pool_hr = parse_hr(
        re.search(r"Estimated Hashrate:\s*([0-9.]+\s*\w+/s(?:ec)?)", text_home, re.I).group(1)
        if re.search(r"Estimated Hashrate:\s*([0-9.]+\s*\w+/s(?:ec)?)", text_home, re.I)
        else ""
    )
    if "GH/sec" in text_home:
        m = re.search(r"Estimated Hashrate:\s*([0-9.]+)\s*GH", text_home)
        if m:
            pool_hr = float(m.group(1))
    acc = rej = 0
    ma = re.search(r"Local Shares Accepted:\s*(\d+)", text_home)
    mr = re.search(r"Local Shares Rejected:\s*(\d+)", text_home)
    if ma:
        acc = int(ma.group(1))
    if mr:
        rej = int(mr.group(1))
    return pool_hr, acc, rej


def _scrape_datum_clients(url, via, stratum_port):
    clients = curl(url + "/clients", digest=True)
    miners = []
    for row in re.findall(r"<TR>(.*?)</TR>", clients, re.I | re.S):
        tds = re.findall(r"<TD[^>]*>(.*?)</TD>", row, re.I | re.S)
        if len(tds) < 11 or "Auth Username" in tds[2]:
            continue

        def strip(x):
            return re.sub(r"<[^>]+>", "", x).strip()

        host = strip(tds[1])
        user = strip(tds[2])
        last = strip(tds[4])
        vdiff = strip(tds[5])
        diffa = strip(tds[6])
        diffr = strip(tds[7])
        hr_s = strip(tds[8])
        ua = strip(tds[10])
        addr, worker = split_user(user)
        am = re.search(r"(\d+)\s*\((\d+)\)", diffa)
        rm = re.search(r"(\d+)\s*\((\d+)\)", diffr)
        last_s = 0.0
        lm = re.search(r"([0-9.]+)\s*s", last)
        if lm:
            last_s = float(lm.group(1))
        hr_ghs = parse_hr(hr_s)
        rec = {
            "address": addr,
            "worker": worker,
            "user": user,
            "host": host,
            "hr_ghs": hr_ghs,
            "vdiff": int(vdiff) if vdiff.isdigit() else 0,
            "diff_acc": int(am.group(1)) if am else 0,
            "shares_acc": int(am.group(2)) if am else 0,
            "diff_rej": int(rm.group(1)) if rm else 0,
            "shares_rej": int(rm.group(2)) if rm else 0,
            "last_share_s": last_s,
            "ua": ua,
            "online": True,
            "via": via,
            "stratum_port": stratum_port,
        }
        rec["shares_session"] = rec["shares_acc"]
        rec["shares_lifetime"] = rec["shares_acc"]
        miners.append(rec)
    return miners


def scrape():
    pool_hr = acc = rej = 0
    miners = []
    seen = set()
    for url, via, port in DATUM_CLIENT_URLS:
        try:
            phr, a, r = _scrape_datum_home(url)
            pool_hr += phr
            acc += a
            rej += r
            for rec in _scrape_datum_clients(url, via, port):
                key = (rec.get("address"), rec.get("worker"), rec.get("via"), rec.get("host"))
                if key in seen:
                    continue
                seen.add(key)
                miners.append(rec)
        except Exception as e:
            print("scrape", url, e, flush=True)
    ts = int(time.time())
    gateway_hr = _update_gateway_hr(miners, ts)
    for rec in miners:
        db(
            "INSERT INTO samples(ts,address,worker,hr_ghs,vdiff,shares_acc,shares_rej,diff_acc,last_share_s) VALUES(?,?,?,?,?,?,?,?,?)",
            (ts, rec["address"], rec["worker"], rec["hr_ghs"], rec["vdiff"], rec["shares_acc"], rec["shares_rej"], rec["diff_acc"], rec["last_share_s"]),
            write=True,
        )
        prev = db("SELECT * FROM miners WHERE address=?", (rec["address"],), one=True)
        if prev:
            db(
                "UPDATE miners SET last_ts=?, best_hr_ghs=MAX(best_hr_ghs,?), diff_acc=? WHERE address=?",
                (ts, rec["hr_ghs"], rec["diff_acc"], rec["address"]),
                write=True,
            )
        else:
            db(
                "INSERT INTO miners(address,first_ts,last_ts,best_hr_ghs,shares_acc,shares_rej,diff_acc,shares_lifetime,shares_session,shares_rej_lifetime) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (rec["address"], ts, ts, rec["hr_ghs"], rec["shares_acc"], rec["shares_rej"], rec["diff_acc"], rec["shares_acc"], rec["shares_acc"], rec["shares_rej"]),
                write=True,
            )
        life, sess = credit_session_shares(rec["address"], rec["worker"], rec["shares_acc"], rec["shares_rej"])
        rec["shares_session"] = sess
        rec["shares_lifetime"] = life
        credit_round_work(rec["address"], rec["diff_acc"])
    last_prune = int(state.get("last_prune_ts") or 0)
    if ts - last_prune >= 1800:
        db("DELETE FROM samples WHERE ts < ?", (ts - 3 * 86400,), write=True)
        rollup_pool_hourly(ts)
        db("DELETE FROM pool_samples WHERE ts < ?", (ts - 7 * 86400,), write=True)
        state["last_prune_ts"] = ts
        _checkpoint_wal()
    prime_by, prime_meta = fetch_prime_window()
    persist_prime_miners(prime_by, ts)
    stratum_addrs = {m.get("address") for m in miners}
    gw_hr = 0.0
    gw_n = 0
    for addr, info in prime_by.items():
        if addr in stratum_addrs:
            # On the house stratum and, if it also runs its own gateway, sampled once more
            # here for the part that did not come through the stratum. Otherwise the history
            # would show only the stratum sessions while one is connected and the whole
            # credited rate the moment it drops, and swing between the two on every switch.
            dhr = datum_side_of_stratum_miner(info, info.get("hr_ghs"), gateway_hr.get(addr))
            if dhr > 0:
                db(
                    "INSERT INTO samples(ts,address,worker,hr_ghs,vdiff,shares_acc,shares_rej,diff_acc,last_share_s) VALUES(?,?,?,?,?,?,?,?,?)",
                    (ts, addr, "gateway", dhr, 0, 0, 0, int(info.get("window_work") or 0), float(info.get("last_share_s") or 0)),
                    write=True,
                )
            continue
        hr = float(info.get("hr_ghs") or 0)
        gw_hr += hr
        gw_n += 1
        db(
            "INSERT INTO samples(ts,address,worker,hr_ghs,vdiff,shares_acc,shares_rej,diff_acc,last_share_s) VALUES(?,?,?,?,?,?,?,?,?)",
            (ts, addr, "gateway", hr, 0, 0, 0, int(info.get("window_work") or 0), float(info.get("last_share_s") or 0)),
            write=True,
        )
        db(
            "UPDATE miners SET last_ts=?, best_hr_ghs=MAX(best_hr_ghs,?) WHERE address=?",
            (ts, hr, addr),
            write=True,
        )
    state["prime"] = prime_by
    state["prime_meta"] = prime_meta
    merged = merge_prime_online(list(miners))
    _lby, _lpool = _ledger_hashrate()
    from_clients = sum(float(m.get("hr_ghs") or 0) for m in merged)
    live_hr = _lpool if _lpool > 1e-9 else (from_clients or pool_hr)
    n_miners = count_miners(merged)
    if live_hr > 0:
        db(
            "INSERT OR REPLACE INTO pool_samples(ts,hr_ghs,miners,shares_acc,shares_rej) VALUES(?,?,?,?,?)",
            (ts, live_hr, n_miners, acc, rej),
            write=True,
        )
    return {"pool_hr_ghs": live_hr, "shares_acc": acc, "shares_rej": rej, "miners": miners, "ts": ts, "prime": prime_by, "prime_meta": prime_meta, "gateway_hr": gateway_hr}


def credit_round_work(address, diff_acc):
    if not address:
        return
    ensure_open_round()
    row = db("SELECT work, last_diff_acc FROM round_work WHERE address=?", (address,), one=True)
    prev = int(row["last_diff_acc"]) if row else 0
    cur = int(diff_acc or 0)
    delta = cur - prev if cur >= prev else cur
    if delta < 0:
        delta = 0
    if row:
        db(
            "UPDATE round_work SET work=work+?, last_diff_acc=? WHERE address=?",
            (delta, cur, address),
            write=True,
        )
    else:
        db(
            "INSERT INTO round_work(address,work,last_diff_acc) VALUES(?,?,?)",
            (address, float(delta), cur),
            write=True,
        )


def value_output_count(vouts):
    n = 0
    for v in vouts or []:
        if float(v.get("value") or 0) > 0:
            n += 1
    return n


def vout_address(v):
    spk = (v or {}).get("scriptPubKey") or {}
    return spk.get("address") or ((spk.get("addresses") or [None])[0])


def splits_from_vouts(vouts):
    by = {}
    for v in vouts or []:
        amt = float(v.get("value") or 0)
        addr = vout_address(v)
        if not addr or amt <= 0:
            continue
        by[addr] = by.get(addr, 0.0) + amt
    return by


# TIDES coinbase splits by block hash. None = RPC miss (do not cache).
_cb_split_cache = {}


def pool_output_parts(pool_addr, on_chain_btc, pb, reward_btc=None):
    """Split a pool-address coinbase output into miner TIDES share vs fee.

    Anyone who mines to the pool wallet (the S11 does) lands in the same
    script as the pool fee. On-chain those are one output; the issued
    split still knows the miner share, so the fee is the remainder.
    """
    total = float(on_chain_btc or 0)
    if not pool_addr:
        return 0.0, total
    miner_sats = 0
    for item in (pb or {}).get("split") or []:
        if isinstance(item, dict):
            addr, sats = item.get("address"), item.get("sats")
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            addr, sats = item[0], item[1]
        else:
            continue
        if addr == pool_addr:
            miner_sats += int(sats or 0)
    if miner_sats:
        miner_btc = min(miner_sats / 1e8, total)
        return miner_btc, max(0.0, total - miner_btc)
    # Pool wallet is not a TIDES payee here: the whole output is fee + remainder.
    # Do not fall back to pool_fee_percent (0% DATUM) — that tagged every remainder as a miner
    # and made the Found table's Pool column all zeros.
    if pb is not None:
        fee_sats = pb.get("fee_sats")
        if fee_sats is None and pb.get("pool_sats") is not None:
            fee_sats = max(0, int(pb.get("pool_sats") or 0) - int(pb.get("miner_to_pool_sats") or 0))
        if fee_sats is not None:
            fee_btc = min(total, int(fee_sats) / 1e8)
            return max(0.0, total - fee_btc), fee_btc
    return 0.0, total


def miner_coinbase_btc(address, blockhash, splits):
    """What a block's coinbase paid `address` as a miner. Mining to the pool wallet must not
    count the pool fee as miner earnings, so for that address it is the output less the fee."""
    amt = float(splits.get(address) or 0)
    if amt <= 0:
        return 0.0
    pool_addr = ((prime_doc().get("pool") or {}).get("address") or "")
    if pool_addr and address == pool_addr:
        pb = next((b for b in (prime_doc().get("blocks") or []) if b.get("hash") == blockhash), None)
        amt, _fee = pool_output_parts(pool_addr, amt, pb, sum(splits.values()) or 1.0)
    return amt


def _is_pool_block(blockhash):
    """Whether this is a block the pool has on record. `/api/found/<hash>` costs the node a
    verbose `getblock`, and asked about any block on the chain it was a free way to keep the
    node that builds our templates busy."""
    for table in ("found_blocks", "solo_blocks"):
        try:
            if db(f"SELECT 1 FROM {table} WHERE hash=? LIMIT 1", (blockhash,), one=True):
                return True
        except Exception:
            pass
    return any(b.get("hash") == blockhash for b in (prime_summary().get("blocks") or []))


def found_outputs_payload(blockhash):
    """Coinbase outputs for one found block, with the pool-address fee split applied."""
    splits = coinbase_splits(blockhash)
    if not splits:
        return None
    pr = prime_summary()
    pool_addr = pr.get("address") or ""
    pb = next((b for b in (pr.get("blocks") or []) if b.get("hash") == blockhash), None)
    fb = db("SELECT reward_btc FROM found_blocks WHERE hash=?", (blockhash,), one=True)
    reward = float((fb["reward_btc"] if fb else 0) or 0) or sum(splits.values()) or 1.0
    outs = []
    for addr, amt in sorted(splits.items(), key=lambda kv: -kv[1]):
        amt = float(amt or 0)
        if pool_addr and addr == pool_addr:
            miner_btc, fee_btc = pool_output_parts(pool_addr, amt, pb, reward)
            if miner_btc > 0:
                outs.append({"address": addr, "btc": miner_btc, "share": miner_btc / reward, "to": "miner"})
            if fee_btc > 0:
                outs.append({"address": addr, "btc": fee_btc, "share": fee_btc / reward if reward else 0, "to": "pool"})
        else:
            outs.append({"address": addr, "btc": amt, "share": amt / reward if reward else 0, "to": "miner"})
    return {"hash": blockhash, "outputs": outs}


_cb_split_table = {"ok": False}


def _init_cb_splits_table():
    if _cb_split_table["ok"] or NO_WRITE:
        return
    try:
        db(
            "CREATE TABLE IF NOT EXISTS coinbase_splits (hash TEXT, address TEXT, btc REAL, PRIMARY KEY (hash, address))",
            write=True,
        )
        _cb_split_table["ok"] = True
    except Exception as e:
        print("coinbase_splits table", e, flush=True)


def coinbase_splits(blockhash):
    """Address -> BTC actually paid in that block's coinbase.

    A coinbase never changes, so the split is kept in sqlite once fetched: a miner's
    lifetime Paid/Immature walks every block the pool found, which would otherwise be one
    getblock per block per restart."""
    if not blockhash:
        return None
    if blockhash in _cb_split_cache:
        return _cb_split_cache[blockhash]
    _init_cb_splits_table()
    try:  # read-only replicas share the writer's table
        rows = db("SELECT address, btc FROM coinbase_splits WHERE hash=?", (blockhash,)) or []
    except Exception:
        rows = []
    if rows:
        by = {r["address"]: float(r["btc"] or 0) for r in rows}
        _cb_split_cache[blockhash] = by
        return by
    blk = rpc("getblock", [blockhash, 2])
    if not blk:
        return None
    tx0 = (blk.get("tx") or [None])[0] or {}
    by = splits_from_vouts(tx0.get("vout"))
    _cb_split_cache[blockhash] = by
    if _cb_split_table["ok"] and by and int(blk.get("confirmations") or 0) >= 6:
        for addr, amt in by.items():
            db("INSERT OR REPLACE INTO coinbase_splits(hash,address,btc) VALUES(?,?,?)", (blockhash, addr, float(amt)), write=True)
    return by


MATURITY_CONFS = 100
# Knots #419 (long coinbase maturity, soft fork): a coinbase created from LONG_MATURITY_START
# needs 6,480 blocks on top before it can be spent, and a 29.4.2 node will not relay or mine a
# spend of any younger coinbase. Shown as confirmations counting the coinbase's own block, so
# 6,481: spendable once the chain reaches height + 6,480. Coinbases from before the window keep
# 100 under consensus. Consensus releases the window at LONG_MATURITY_RELEASE, but 29.4.3's relay
# policy still asks every coinbase below ROLLING_MATURITY_START for 6,480, so in practice each
# window coin unlocks 6,480 blocks after its own block, not all at the release height.
LONG_MATURITY_START = int(CONF.get("long_maturity_start", 973440))
LONG_MATURITY_RELEASE = int(CONF.get("long_maturity_release", 979920))
LONG_MATURITY_CONFS = int(CONF.get("long_maturity_confs", 6481))
# Knots 29.4.3 (#468): a coinbase created from ROLLING_MATURITY_START needs 25,920 blocks (180
# days) on top, under consensus and relay alike, each counted from its own block. 25,921 in the
# same own-block convention as LONG_MATURITY_CONFS.
# TODO: the rule covers coinbases until RDTS expires (parent median time past 2027-09-01 00:00
# UTC); coinbases after that go back to 100. Not modelled by time here; set
# rolling_maturity_end in the config once the expiry height is known.
ROLLING_MATURITY_START = int(CONF.get("rolling_maturity_start", 979919))
ROLLING_MATURITY_CONFS = int(CONF.get("rolling_maturity_confs", 25921))
ROLLING_MATURITY_END = int(CONF.get("rolling_maturity_end", 0)) or None


def rolling_maturity(height):
    height = int(height)
    return height >= ROLLING_MATURITY_START and (ROLLING_MATURITY_END is None or height < ROLLING_MATURITY_END)


def long_maturity(height):
    return LONG_MATURITY_START <= int(height) < min(LONG_MATURITY_RELEASE, ROLLING_MATURITY_START)


def maturity_confs(height):
    """Confirmations the coinbase of the block at `height` needs before it can be spent."""
    if rolling_maturity(height):
        return ROLLING_MATURITY_CONFS
    return LONG_MATURITY_CONFS if long_maturity(height) else MATURITY_CONFS


# ---- an address's balance, spendable and locked (the explorer's address page) ----
# A mined coin cannot be spent until the chain has built this many blocks on it; anything that
# is not a coinbase output is spendable once it is in a block. The explorer's own balance is one
# figure for both. Asked of the node coin by coin (gettxout says which are coinbase outputs),
# so an address with more coins than this is not broken down.
ADDRESS_UTXO_CAP = 3000
_CHAIN_ADDRESS_RE = re.compile(r"^[A-Za-z0-9]{20,100}$")


def coinbase_lock_blocks(height):
    """Blocks that must pass before the coinbase of the block at `height` can be spent: it is
    spendable in block `height + this`."""
    if rolling_maturity(height):
        return ROLLING_MATURITY_CONFS - 1
    if LONG_MATURITY_START <= int(height) < ROLLING_MATURITY_START:
        return LONG_MATURITY_CONFS - 1
    return MATURITY_CONFS


def split_address_balance(utxos, coinbase, tip):
    """Spendable and locked sats of an address's unspent outputs.

    `utxos` is the explorer's list ({txid, vout, value, status:{confirmed, block_height}});
    `coinbase` maps (txid, vout) to whether that output is a coinbase's, and leaves out an
    output the node no longer has (spent since the list was read, or being spent in the
    mempool). A coin is spendable if the next block may spend it."""
    out = {"spendable_sats": 0, "locked_sats": 0, "unconfirmed_sats": 0, "utxos": 0, "locked_utxos": 0,
           "next_unlock_height": None, "last_unlock_height": None}
    for u in utxos:
        key = (u.get("txid"), u.get("vout"))
        value = int(u.get("value") or 0)
        st = u.get("status") or {}
        if not st.get("confirmed"):
            out["unconfirmed_sats"] += value
            out["utxos"] += 1
            continue
        if key not in coinbase:
            continue
        out["utxos"] += 1
        height = int(st.get("block_height") or 0)
        unlock = height + coinbase_lock_blocks(height) if coinbase[key] else height + 1
        if int(tip) + 1 >= unlock:
            out["spendable_sats"] += value
        else:
            out["locked_sats"] += value
            out["locked_utxos"] += 1
            out["next_unlock_height"] = unlock if out["next_unlock_height"] is None else min(out["next_unlock_height"], unlock)
            out["last_unlock_height"] = unlock if out["last_unlock_height"] is None else max(out["last_unlock_height"], unlock)
    return out


def address_spendable_payload(addr):
    """{address, tip, spendable_sats, locked_sats, ...} for the explorer's address page, or
    {too_many: true} past ADDRESS_UTXO_CAP coins. None if the explorer or the node did not answer."""
    raw = curl(f"{MEMPOOL_API.rstrip('/')}/api/address/{addr}/utxo", timeout=20)
    try:
        utxos = json.loads(raw or "")
    except ValueError:
        return None
    if not isinstance(utxos, list):
        return None
    doc = {"address": addr, "utxo_cap": ADDRESS_UTXO_CAP}
    if len(utxos) > ADDRESS_UTXO_CAP:
        return {**doc, "too_many": True, "utxos": len(utxos)}
    tip = rpc("getblockcount")
    if not isinstance(tip, int):
        return None
    confirmed = [u for u in utxos if (u.get("status") or {}).get("confirmed")]
    coinbase = {}
    for i in range(0, len(confirmed), 500):
        chunk = confirmed[i:i + 500]
        got = rpc_batch([("gettxout", [u.get("txid"), u.get("vout")]) for u in chunk])
        if got is None:
            return None
        for u, r in zip(chunk, got):
            if isinstance(r, dict):
                coinbase[(u.get("txid"), u.get("vout"))] = bool(r.get("coinbase"))
    return {**doc, "too_many": False, "tip": tip, **split_address_balance(utxos, coinbase, tip)}


def current_maturity_confs(tip):
    """What a coinbase earned now needs: the 180-day figure once blocks are mined under it, and
    before that the long figure until the last window block matures."""
    tip = int(tip or 0)
    if rolling_maturity(tip + 1):
        return ROLLING_MATURITY_CONFS
    return LONG_MATURITY_CONFS if LONG_MATURITY_START <= tip < LONG_MATURITY_RELEASE + LONG_MATURITY_CONFS else MATURITY_CONFS


def mature_height(height):
    """Height at which consensus allows this block's coinbase to be spent."""
    height = int(height)
    if rolling_maturity(height):
        return height + ROLLING_MATURITY_CONFS - 1
    if long_maturity(height):
        return height + LONG_MATURITY_CONFS - 1
    return height + MATURITY_CONFS


# Relay is stricter than consensus, and not only inside the window. Knots' mempool calls
# CheckTxInputs with the long maturity and a start height of 0, so *every* coinbase spend needs
# LONG_MATURITY_CONFS - 1 confirmations to be accepted or relayed, whatever height it was mined
# at, and that call is not gated on the deployment being active. Observed on the hub: make-goods
# for blocks 973362-973407, well past 100 confirmations and below the window's start height, come
# back bad-txns-premature-spend-of-coinbase on every retry. 29.4.3 keeps that 6,480 for every
# coinbase below ROLLING_MATURITY_START (validation.cpp passes CoinbaseMaturityBeforeRolling()),
# and asks the 180-day figure from there on.
RELAY_MATURITY_CONFS = LONG_MATURITY_CONFS


def relay_maturity_confs(height):
    """Confirmations a Knots 29.4.3 mempool asks before it relays a spend of this coinbase."""
    return ROLLING_MATURITY_CONFS if rolling_maturity(height) else RELAY_MATURITY_CONFS


def payable_height(height):
    """Height at which a spend of this block's coinbase can actually be broadcast.

    The later of what consensus requires and what the mempool will relay. A miner who mines its
    own spend can go at mature_height; anything that has to travel the network waits for this.
    """
    height = int(height)
    return max(mature_height(height), height + relay_maturity_confs(height) - 1)


def payout_status_for_height(height, tip):
    if not height or not tip:
        return "paid"
    if int(tip) < mature_height(height):
        return "immature"
    return "paid"


def restore_unsplit_effort():
    """If a Lazarus block paid only the pool address, put that round's work back."""
    db(
        "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)",
        write=True,
    )
    if db("SELECT value FROM meta WHERE key='unsplit_restored'", one=True):
        return
    fb = db("SELECT height, hash FROM found_blocks ORDER BY height DESC", one=True)
    if not fb or not fb["hash"]:
        return
    blk = rpc("getblock", [fb["hash"], 2]) or {}
    tx0 = (blk.get("tx") or [None])[0] or {}
    if value_output_count(tx0.get("vout")) >= 2:
        db("INSERT OR REPLACE INTO meta(key,value) VALUES('unsplit_restored',?)", ("skip",), write=True)
        return
    rnd = db("SELECT id FROM rounds WHERE height=?", (fb["height"],), one=True)
    if not rnd:
        return
    rid = int(rnd["id"])
    rows = db("SELECT address, work FROM round_payouts WHERE round_id=?", (rid,)) or []
    ensure_open_round()
    restored = 0
    for r in rows:
        addr, work = r["address"], float(r["work"] or 0)
        if not addr or work <= 0:
            continue
        existing = db("SELECT work FROM round_work WHERE address=?", (addr,), one=True)
        if existing:
            db("UPDATE round_work SET work=work+? WHERE address=?", (work, addr), write=True)
        else:
            db("INSERT INTO round_work(address,work,last_diff_acc) VALUES(?,?,0)", (addr, work), write=True)
        restored += 1
    db("UPDATE rounds SET status='unsplit' WHERE id=?", (rid,), write=True)
    db("UPDATE round_payouts SET status='carried' WHERE round_id=?", (rid,), write=True)
    db("INSERT OR REPLACE INTO meta(key,value) VALUES('unsplit_restored',?)", (str(fb["height"]),), write=True)
    print("restored_unsplit", fb["height"], "identities", restored, flush=True)


def close_round_for_block(height, blockhash, reward, fee_btc, miner_btc, vouts=None):
    ensure_open_round()
    already = db("SELECT id FROM rounds WHERE height=?", (height,), one=True)
    if already:
        return
    openr = db("SELECT id FROM rounds WHERE status='open' ORDER BY id DESC", one=True)
    rid = int(openr["id"])
    rows = db("SELECT address, work FROM round_work WHERE work > 0")
    total = sum(float(r["work"]) for r in rows) if rows else 0.0
    work_by = {r["address"]: float(r["work"]) for r in (rows or [])}
    db(
        "UPDATE rounds SET closed_ts=?, height=?, hash=?, reward_btc=?, fee_btc=?, miner_btc=?, total_work=?, status='immature' WHERE id=?",
        (int(time.time()), height, blockhash, reward, fee_btc, miner_btc, total, rid),
        write=True,
    )
    # Pay what the coinbase actually paid (TIDES). sqlite round_work is only a UI estimate.
    paid = splits_from_vouts(vouts) if vouts is not None else None
    if paid is None:
        paid = coinbase_splits(blockhash) or {}
    if paid:
        reward_split = sum(paid.values()) or 1.0
        for addr, amt in paid.items():
            share = amt / reward_split
            db(
                "INSERT OR REPLACE INTO round_payouts(round_id,address,work,share,amount_btc,status) VALUES(?,?,?,?,?,?)",
                (rid, addr, work_by.get(addr, 0.0), share, amt, "immature"),
                write=True,
            )
    elif total > 0:
        for r in rows:
            share = float(r["work"]) / total
            amt = miner_btc * share
            db(
                "INSERT OR REPLACE INTO round_payouts(round_id,address,work,share,amount_btc,status) VALUES(?,?,?,?,?,?)",
                (rid, r["address"], float(r["work"]), share, amt, "immature"),
                write=True,
            )
    db("DELETE FROM round_work", write=True)
    db("INSERT INTO rounds(started_ts,status,total_work) VALUES(?, 'open', 0)", (int(time.time()),), write=True)


def record_round_only(height, blockhash, ts, reward, fee_btc, miner_btc, vouts):
    """A closed round for a block booked late, without touching the open round.

    `close_round_for_block` ends whatever round is open and deletes its work. That is right
    for the block that has just been found and wrong for one booked after a later block
    already closed a round: the work it would take belongs to the round still running. So a
    late block gets its own row, with what its coinbase paid and no work figure; the open
    round and `round_work` are left exactly as they were."""
    if db("SELECT id FROM rounds WHERE height=?", (height,), one=True):
        return
    rid = db(
        "INSERT INTO rounds(started_ts,closed_ts,height,hash,reward_btc,fee_btc,miner_btc,total_work,status)"
        " VALUES(?,?,?,?,?,?,?,0,'immature')",
        (ts, ts, height, blockhash, reward, fee_btc, miner_btc),
        write=True,
    )
    if rid is None:
        return
    paid = splits_from_vouts(vouts)
    total = sum(paid.values()) or 1.0
    for addr, amt in paid.items():
        db(
            "INSERT OR REPLACE INTO round_payouts(round_id,address,work,share,amount_btc,status) VALUES(?,?,?,?,?,?)",
            (rid, addr, 0.0, amt / total, amt, "immature"),
            write=True,
        )


def mature_rounds():
    tip = rpc("getblockcount") or 0
    rows = db("SELECT id, height FROM rounds WHERE status='immature'")
    for r in rows or []:
        if r["height"] and int(tip) >= mature_height(r["height"]):
            db("UPDATE rounds SET status='payable' WHERE id=?", (r["id"],), write=True)
            # Coinbase payout: already in that block. After 100 confs it is paid, not a balance we owe.
            db(
                "UPDATE round_payouts SET status='paid' WHERE round_id=? AND status='immature'",
                (r["id"],),
                write=True,
            )


def learn_gateway_tags(budget=4):
    """Learn what each gateway operator calls themselves, from blocks their gateway found.

    primed records *which* gateway found each block, so the secondary tag on that block's
    coinbase names that gateway's operator. Reading the tag off the block's own outputs would
    not: the first output is the largest payee in the window, usually somebody else entirely.

    One RPC per newly-learnable gateway, a few per tick. A row is written even when the block
    carried no tag, so gateways that never set one are not re-fetched until they find a newer
    block. Our own gateway is skipped -- its `identity` is just whichever stratum address it
    last reported, so a tag there would name the wrong miner.
    """
    if NO_WRITE:  # read-only replicas share the writer's database; do not spend RPC on it
        return
    meta = state.get("prime_meta") or {}
    blocks = meta.get("blocks") or []
    if not blocks:
        return
    own = {
        c.get("gateway")
        for c in meta.get("clients") or []
        if _is_own_gateway(c)
    }
    best = {}
    for b in blocks:
        gw = str(b.get("gateway") or "")
        h = int(b.get("height") or 0)
        if not gw or gw in own or not h or not b.get("hash"):
            continue
        if h > int((best.get(gw) or (0, ""))[0]):
            best[gw] = (h, b["hash"])
    known = {
        r["gateway"]: int(r["height"] or 0)
        for r in db("SELECT gateway, height FROM gateway_tags") or []
    }
    spent = 0
    for gw, (h, hsh) in sorted(best.items(), key=lambda kv: -kv[1][0]):
        if spent >= budget:
            break
        if gw in known and known[gw] >= h:
            continue
        blk = rpc("getblock", [hsh, 2])
        spent += 1
        if not blk:
            continue
        vin = ((blk.get("tx") or [{}])[0].get("vin") or [{}])[0]
        tag = secondary_coinbase_tag(vin.get("coinbase") or "")
        db(
            "INSERT INTO gateway_tags(gateway,tag,height,ts) VALUES(?,?,?,?) "
            "ON CONFLICT(gateway) DO UPDATE SET tag=excluded.tag, height=excluded.height, ts=excluded.ts",
            (gw, tag, h, int(time.time())),
            write=True,
        )


def refresh_gateway_identities():
    """Keep each learned gateway's payout address (and live secondary tag) current."""
    if NO_WRITE:
        return
    ts = int(time.time())
    for c in (state.get("prime_meta") or {}).get("clients") or []:
        gw = str(c.get("gateway") or "")
        ident = str(c.get("identity") or "").strip()
        if not gw or _is_own_gateway(c):
            continue
        tag = str(c.get("secondary_tag") or c.get("name") or "").strip()[:40]
        if ident:
            db("UPDATE gateway_tags SET identity=? WHERE gateway=?", (ident, gw), write=True)
        if tag:
            db(
                "INSERT INTO gateway_tags(gateway, tag, identity, height, ts) VALUES(?,?,?,?,?) "
                "ON CONFLICT(gateway) DO UPDATE SET tag=excluded.tag, identity=excluded.identity, ts=excluded.ts",
                (gw, tag, ident, 0, ts),
                write=True,
            )


def gateway_names_by_address():
    """address -> {name, gateway, connected} for addresses running their own DATUM gateway.

    `name` is the operator's `pool_tag_secondary`: from a live share when Prime has seen one,
    otherwise from a block that gateway found. Empty until then; the caller decides what to show.
    """
    meta = state.get("prime_meta") or {}
    tags = {}
    # Highest height last so a later find (or a live share written at height 0, then a
    # real block) wins when the same payout address has used more than one gateway key.
    for r in db("SELECT gateway, tag, identity, height FROM gateway_tags ORDER BY height ASC") or []:
        ident = str(r["identity"] or "").strip()
        if ident:
            tags[ident] = (str(r["gateway"]), str(r["tag"] or "").strip())
    # One payout address can sit behind several gateway keys at once, and primed keeps the
    # sessions it has seen go offline. `gateways` holds each key's own name and state so a
    # worker keeps the gateway it hashes through (issue #109); the address-level fields
    # describe a live session when there is one, never an offline record marked connected.
    out = {}
    for c in meta.get("clients") or []:
        ident = str(c.get("identity") or "").strip()
        if not ident or _is_own_gateway(c):
            continue
        gw = str(c.get("gateway") or "")
        online = not c.get("offline")
        live_tag = str(c.get("secondary_tag") or c.get("name") or "").strip()[:40]
        db_gw, db_tag = tags.get(ident, ("", ""))
        # Same payout address is the same operator even if they rotated the gateway key.
        name = live_tag or db_tag
        entry = out.setdefault(ident, {"name": "", "gateway": "", "connected": False, "gateways": {}})
        if gw:
            known = entry["gateways"].get(gw)
            if known is None or (online and not known["connected"]):
                entry["gateways"][gw] = {"name": name, "connected": online}
        if not entry["gateway"] or (online and not entry["connected"]):
            entry.update(name=name, gateway=gw or db_gw, connected=online)
    for ident, (gw, tag) in tags.items():
        if ident not in out:
            out[ident] = {"name": tag, "gateway": gw, "connected": False,
                          "gateways": {gw: {"name": tag, "connected": False}} if gw else {}}
    return out


# --- Out-of-date gateways --------------------------------------------------------------------
# A gateway on an out-of-date DATUM build drops payees from the coinbase (partial) or pays the
# whole reward to the pool (pool-only); the newest builds in gateways.json split correctly. Who
# counts as mining through one is the fee wallet's rule (fee_wallet.py `offenders_from`, the same
# as the admin dashboard's offender list): the payout identity of a connected gateway session
# that sends pool-only full jobs on at least 10% of 200 or more accepted, or whose gateway's
# latest block in the last 30 days (orphans aside) was pool-only or partial. Those identities are
# the payees the wallet charges the custody fee, so the miner page warns exactly them.
# Every build, v0.5.0beta included, mines the odd pool-only share after a reconnect or a new height
# (on 2026-10-19 all live sessions but two were at 1.1% or less; the two paying only the pool were
# at 99.98%), so 0.5% of 50 warned a current gateway for one share (Mike, 2026-10-19).
# A gateway on v0.5.0 or later is called out for its blocks only when two of its last five were
# pool-only or partial: the newest build still finds the odd one through its own coinbaser
# timeout or coinbase fit, nothing its miner can change (Mike, 2026-10-24, after 978754).
OFFENDER_MIN_ACCEPTED = 200
OFFENDER_POOL_ONLY_RATE = 0.10
OFFENDER_BLOCK_WINDOW_S = 30 * 86400
CURRENT_BUILD_MIN = (0, 5, 0)
OFFENDER_RECENT_BLOCKS = 5
OFFENDER_RECENT_BAD = 2
_offender_blocks_cache = {"key": None, "latest": {}}


# Every build the pool recommends counts as current, as in the fee wallet (Mike, 2026-11-24):
# Ratum from RATUM_BUILD_MIN, FlyTheElephant's master, and lazarus-gateway beside the C
# gateway's v0.5.0 line. One partial or pool-only block does not warn them; two of five do.
RATUM_BUILD_MIN = (0, 1, 66)
FTE_CURRENT_COMMITS = ("280cf54",)


def current_gateway_build(user_agent):
    """A gateway build with the partial-split and pool-only fixes, by its user agent: the C
    gateway at CURRENT_BUILD_MIN or later (`v0.5.0-beta/<hash>`), Ratum at RATUM_BUILD_MIN or
    later (`ratum-gateway/0.1.74/<hash>`), FlyTheElephant's master (`v0.4.1-beta/280cf54…`), or
    lazarus-gateway."""
    ua = str(user_agent or "")
    m = re.match(r"v(\d+)\.(\d+)\.(\d+)", ua)
    if m and tuple(int(x) for x in m.groups()) >= CURRENT_BUILD_MIN:
        return True
    m = re.match(r"ratum-gateway/(\d+)\.(\d+)\.(\d+)", ua)
    if m and tuple(int(x) for x in m.groups()) >= RATUM_BUILD_MIN:
        return True
    if ua.startswith("lazarus-gateway/"):
        return True
    m = re.match(r"v\d+\.\d+\.\d+[^/]*/([0-9a-f]{7,40})", ua)
    return bool(m) and m.group(1).startswith(FTE_CURRENT_COMMITS)


def block_offender_kind(kinds, user_agent):
    """The kind that calls this gateway out for its blocks, or '': `kinds` newest first."""
    if not kinds or kinds[0] not in MAKEGOOD_KINDS:
        return ""
    if current_gateway_build(user_agent) and sum(k in MAKEGOOD_KINDS for k in kinds[:OFFENDER_RECENT_BLOCKS]) < OFFENDER_RECENT_BAD:
        return ""
    return kinds[0]


def _gateway_latest_blocks(now):
    """gateway -> kinds of its non-orphan blocks in the last 30 days, newest first, from blocks.jsonl."""
    sig, by_hash = _block_log_latest()
    if sig is None:
        return {}
    c = _offender_blocks_cache
    # The window slides, so the key carries the time too; ten minutes is plenty for a warning.
    key = (sig, int(now) // 600)
    if c["key"] == key:
        return c["latest"]
    found = {}
    for rec in by_hash.values():
        gw, kind, ts = rec.get("gateway"), str(rec.get("kind") or ""), int(rec.get("ts") or 0)
        if not gw or kind.startswith("orphan") or now - ts > OFFENDER_BLOCK_WINDOW_S:
            continue
        found.setdefault(gw, []).append((ts, kind))
    out = {gw: [k for _ts, k in sorted(v, reverse=True)] for gw, v in found.items()}
    c.update(key=key, latest=out)
    return out


def gateway_offenders(clients=None, now=None):
    """identity -> short reason, for every payout identity the fee wallet would charge now."""
    now = time.time() if now is None else now
    if clients is None:
        clients = (state.get("prime_meta") or {}).get("clients") or []
    latest = _gateway_latest_blocks(now)
    out = {}
    for c in clients or []:
        if not isinstance(c, dict):
            continue
        ident = str(c.get("identity") or "")
        if not ident or c.get("offline"):
            continue
        try:
            acc, pof = int(c.get("accepted") or 0), int(c.get("pool_only_full_jobs") or 0)
        except (TypeError, ValueError):
            continue
        kind = block_offender_kind(latest.get(str(c.get("gateway") or ""), []), c.get("user_agent"))
        if kind:
            out.setdefault(ident, f"gateway's latest block was {kind}")
        elif acc >= OFFENDER_MIN_ACCEPTED and pof / acc >= OFFENDER_POOL_ONLY_RATE:
            out.setdefault(ident, f"gateway sends pool-only work ({100.0 * pof / acc:.1f}% of accepted jobs)")
    return out


def gateway_outdated_for(address, makegoods=(), clients=None, now=None):
    """(outdated, reason, custody_fee_recent) for the miner page.

    `outdated` is True while `address` is the identity of a gateway the rule above calls out of
    date; `reason` says why, or that a make-good in the last 7 days carried a custody fee, or is
    ''. `custody_fee_recent` is that make-good test alone."""
    now = time.time() if now is None else now
    reason = gateway_offenders(clients, now).get(address, "")
    recent = any(int(r.get("custody_fee_sats") or 0) > 0 and int(r.get("ts") or 0) >= now - 7 * 86400 for r in makegoods or [])
    if reason:
        return True, reason, recent
    return False, ("a make-good in the last 7 days carried a custody fee" if recent else ""), recent


def stamp_gateway_names(rows, names=None):
    """Attach `gateway_name` / `gateway` / `gateway_connected` from `gateway_names_by_address`.

    A row that already names its gateway (a worker from `prime_worker_records`) keeps it and gets
    that gateway's own name and state; only rows without one take the address-level entry.
    """
    names = names if names is not None else gateway_names_by_address()
    for rec in rows or []:
        who = names.get(rec.get("address") or "")
        if not who:
            continue
        own = rec.get("gateway") or ""
        if own:
            g = (who.get("gateways") or {}).get(own)
            rec["gateway_name"] = (g or {}).get("name") or rec.get("gateway_name") or who.get("name") or ""
            rec["gateway_connected"] = bool(g["connected"]) if g else bool(rec.get("online"))
            continue
        rec["gateway_name"] = who.get("name") or ""
        rec["gateway"] = who.get("gateway") or ""
        rec["gateway_connected"] = bool(who.get("connected"))
    return rows


def solo_blocks_rows(limit=50):
    rows = db(
        "SELECT height,hash,ts,reward_btc,finder,pool_fee_btc,miner_btc FROM solo_blocks"
        " ORDER BY height DESC LIMIT ?",
        (limit,),
    )
    return [dict(r) for r in rows]


def _solo_is_hashing(m):
    """Connected or proving work right now — not a leftover identity from the solo book."""
    return float(m.get("hashrate_ghs") or 0) > 1e-9 or int(m.get("workers") or 0) > 0


def _collect_solo():
    """Merge the standalone solo gateways. Includes idle book identities.

    The gateways' /solo.json is a lifetime scoreboard (who ever submitted) plus whoever
    is connected. The public table only wants the hashing ones; the per-address page
    still needs the book so a finder can see their own row after they disconnect.
    """
    endpoints, miners = [], {}
    hashrate_ghs = 0.0
    for gw in SOLO_APIS:
        doc = {}
        try:
            raw = curl(gw["url"].rstrip("/") + "/solo.json", timeout=3)
            doc = json.loads(raw) if raw else {}
        except Exception:
            doc = {}
        up = bool(doc.get("mode") == "solo")
        ghs = float(doc.get("hashrate") or 0) / 1e9
        hashrate_ghs += ghs
        live_n = 0
        for m in doc.get("miners") or []:
            ident = m.get("identity") or ""
            if not ident:
                continue
            hr = float(m.get("hashrate") or 0) / 1e9
            workers = int(m.get("workers") or 0)
            e = miners.setdefault(ident, _solo_row(ident))
            e["hashrate_ghs"] += hr
            e["workers"] += workers
            e["work"] += int(m.get("work") or 0)
            e["shares"] += int(m.get("shares") or 0)
            e["blocks"] += int(m.get("blocks") or 0)
            e["best_diff"] = max(e["best_diff"], int(m.get("best_diff") or 0))
            e["via"] = gw.get("name") or "stratum"
            e["fee_percent"] = (doc.get("fee_bps") or 0) / 100.0
            if hr > 1e-9 or workers > 0:
                live_n += 1
        endpoints.append(
            {
                "name": gw.get("name") or doc.get("profile") or "solo",
                "host": STRATUM_HOST,
                "port": gw.get("port"),
                "online": up,
                "fee_percent": (doc.get("fee_bps") or 0) / 100.0,
                "height": doc.get("height") or 0,
                "template_age_s": doc.get("template_age_s"),
                "vardiff": doc.get("vardiff") or {},
                "hashrate_ghs": ghs,
                "miners": live_n,
            }
        )
    return endpoints, miners, hashrate_ghs


def solo_payload():
    """Everything the UI shows about solo.

    Solo is served only by standalone gateways: they build their own templates, pay the
    finder directly in the coinbase, and never talk to Prime. Nothing here touches the
    TIDES window and nothing here is ever owed.
    """
    endpoints, miners, hashrate_ghs = _collect_solo()
    blocks = solo_blocks_rows()
    # The chain is the authority on who found what; the gateways' own counters are only a
    # live view and reset if an instance is replaced.
    for b in blocks:
        if b["finder"] in miners:
            miners[b["finder"]]["blocks_onchain"] = miners[b["finder"]].get("blocks_onchain", 0) + 1
    live = [m for m in miners.values() if _solo_is_hashing(m)]
    live.sort(key=lambda m: (-m["hashrate_ghs"], -m["work"]))
    return {
        "enabled": any(e["online"] for e in endpoints),
        "fee_percent": next((e["fee_percent"] for e in endpoints if e["online"]), 2.5),
        "endpoints": endpoints,
        "hashrate_ghs": hashrate_ghs,
        "miners": live,
        "miner_count": len(live),
        "blocks": blocks,
        "blocks_found": len(blocks),
        "ts": int(time.time()),
    }


def _solo_row(ident):
    return {
        "address": ident,
        "hashrate_ghs": 0.0,
        "workers": 0,
        "work": 0,
        "shares": 0,
        "blocks": 0,
        "blocks_onchain": 0,
        "best_diff": 0,
        "via": "",
        "fee_percent": 0.0,
    }


def _addr_key(addr):
    """Bech32 is case-insensitive; base58 is not. Solo identities are already folded."""
    a = (addr or "").strip()
    if a.lower().startswith(("bc1", "tb1", "bcrt1")):
        return a.lower()
    return a


def _solo_row_for(miners, addr):
    key = _addr_key(addr)
    return next((m for m in miners if _addr_key(m.get("address")) == key), None)


def solo_miner_payload(addr):
    endpoints, miners, _hr = _collect_solo()
    blocks = solo_blocks_rows()
    me = miners.get(addr) or _solo_row_for(miners.values(), addr)
    if me:
        me = dict(me)
        me["blocks_onchain"] = sum(1 for b in blocks if _addr_key(b.get("finder")) == _addr_key(addr))
    key = _addr_key(addr)
    return {
        "address": addr,
        "found": me is not None,
        "solo": me or _solo_row(addr),
        "blocks": [b for b in blocks if _addr_key(b.get("finder")) == key],
        "endpoints": endpoints,
        "ts": int(time.time()),
    }


def pool_fee_script():
    """The scriptPubKey the pool's own outputs pay to.

    The script, not the address: the same script renders as a different address on a
    different network, and the solo gateways publish exactly this hex as `fee_script`.
    """
    return (((prime_doc().get("pool") or {}).get("script")) or CONF.get("payout_script") or "").lower()


# Least share of a solo block's reward that has to reach the pool's fee script for the block to
# be listed (the fee is several times this; see `record_solo_block`).
SOLO_MIN_FEE_SHARE = 0.01


def record_solo_block(height, blockhash, blk, tx0, coinbase_text):
    """A block found by a solo miner: logged, never settled.

    The finder is the value output that is not the pool's fee. Matching on the pool's
    script rather than on output order, because the order is the gateway's choice and not
    something the chain guarantees.
    """
    vouts = tx0.get("vout") or []
    reward = sum(float(v.get("value") or 0) for v in vouts)
    fee_spk = pool_fee_script()
    finder, fee_btc = "", 0.0
    for v in vouts:
        val = float(v.get("value") or 0)
        if val <= 0:
            continue
        spk = v.get("scriptPubKey") or {}
        if fee_spk and str(spk.get("hex") or "").lower() == fee_spk:
            fee_btc += val
            continue
        a = spk.get("address") or (spk.get("addresses") or [None])[0]
        if a and not finder:
            finder = a
    # A solo block from the pool's gateways pays the pool its fee. The tag alone is free to
    # forge (and with it a finder of the forger's choosing); a coinbase that also pays the
    # pool a real share of the reward is, whoever mined it, a block that paid the pool.
    if fee_spk and fee_btc < reward * SOLO_MIN_FEE_SHARE:
        print("solo_tag_without_pool_fee", height, blockhash, "ignored", flush=True)
        return
    db(
        "INSERT OR REPLACE INTO solo_blocks(height,hash,ts,reward_btc,finder,pool_fee_btc,miner_btc,coinbase)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (height, blockhash, blk.get("time"), reward, finder, fee_btc, reward - fee_btc, coinbase_text[:200]),
        write=True,
    )
    print("solo_block", height, finder or "?", "reward", round(reward, 8), "fee", round(fee_btc, 8), flush=True)


def _prime_knows_block(blockhash):
    """Whether primed's block log has this hash; None when there is no log to ask (a host
    without primed), in which case the coinbase tag is all there is to go on."""
    sig, latest = _block_log_latest()
    if sig is None:
        return None
    return blockhash in latest


# How many blocks past a tagged block the scanner keeps asking primed's log about it. primed
# logs a block when the finding share reaches it, which for a gateway's block is after the
# gateway's own node has started relaying it: seconds in practice. 100 blocks is most of a day.
SCAN_PENDING_BLOCKS = 100


def insert_found_block(height, blockhash, blk, vouts, coinbase_text):
    """Write the `found_blocks` row for a pool block. Returns (existed, reward, fee, miner):
    whether the height already had a row, and the figures the round tables want."""
    reward = sum(float(v.get("value") or 0) for v in vouts)
    addrs = [a for a in (vout_address(v) for v in vouts) if a]
    miner_btc = reward * (1 - POOL_FEE / 100.0)
    fee_btc = reward * (POOL_FEE / 100.0)
    finder = addrs[0] if addrs else ""
    existed = db("SELECT height FROM found_blocks WHERE height=?", (height,), one=True)
    db(
        "INSERT OR REPLACE INTO found_blocks(height,hash,ts,reward_btc,finder,pool_fee_btc,miner_btc,coinbase) VALUES(?,?,?,?,?,?,?,?)",
        (height, blockhash, blk.get("time"), reward, finder, fee_btc, miner_btc, coinbase_text[:200]),
        write=True,
    )
    return bool(existed), reward, fee_btc, miner_btc


def _book_found_block(height, blockhash, blk, vouts, coinbase_text):
    existed, reward, fee_btc, miner_btc = insert_found_block(height, blockhash, blk, vouts, coinbase_text)
    if value_output_count(vouts) < 2:
        print("unsplit_template", height, "keeping_round_work", flush=True)
    elif existed:
        return
    elif db("SELECT 1 FROM rounds WHERE height > ? LIMIT 1", (height,), one=True):
        # booked after a later block closed its round: the open round is not this block's
        record_round_only(height, blockhash, blk.get("time"), reward, fee_btc, miner_btc, vouts)
        print("found_block_booked_late", height, blockhash, flush=True)
    else:
        close_round_for_block(height, blockhash, reward, fee_btc, miner_btc, vouts)


def _scan_block(height, tip):
    """Look at the main-chain block at `height`. False when the node did not answer, so the
    caller asks about this height again instead of moving past it."""
    h = rpc("getblockhash", [height])
    if not h:
        return False
    blk = rpc("getblock", [h, 2])
    if not blk:
        return False
    tx0 = (blk.get("tx") or [None])[0] or {}
    vin = (tx0.get("vin") or [{}])[0]
    text = ascii_from_hex(vin.get("coinbase") or "")
    vouts = tx0.get("vout") or []
    if SOLO_TAG in text:
        record_solo_block(height, h, blk, tx0, text)
        return True
    if COINBASE_TAG not in text:
        return True
    # The tag is a string anyone can put in a coinbase. On its own it let whoever mined a
    # block make this site announce it as the pool's: a row in the found table and the
    # luck figures, the round closed and its work deleted, the operator emailed, and with
    # one output a public "the pool kept a whole block". A block is the pool's if primed
    # recorded the share that found it.
    #
    # primed does not always record it first. A gateway hands a block to its own node as well
    # as to primed, so the block can be at this node's tip seconds before the log has the
    # hash. Skipping it here for good is how 975444 went missing: it is held and asked about
    # again on later passes.
    if _prime_knows_block(h) is False:
        db(
            "INSERT OR REPLACE INTO scan_pending(height,hash,first_tip) VALUES(?,?,?)",
            (height, h, int(tip)),
            write=True,
        )
        print("tagged_block_not_in_prime_log", height, h, "pending", flush=True)
        return True
    _book_found_block(height, h, blk, vouts, text)
    return True


def recheck_pending_blocks(tip):
    """Second and later looks at tagged blocks primed's log did not have when first scanned."""
    for row in db("SELECT height, hash FROM scan_pending ORDER BY height") or []:
        height, h = int(row["height"]), row["hash"]
        cur = rpc("getblockhash", [height])
        if not cur:
            continue  # the node did not answer: this pass learns nothing about the block
        if cur != h:
            # Reorged out. The block that replaced it has never been scanned, so it gets the
            # look any new block does; that re-holds the height under the new hash if need be.
            print("pending_block_reorged_out", height, h, "now", cur, flush=True)
            if _scan_block(height, tip):
                db("DELETE FROM scan_pending WHERE height=? AND hash=?", (height, h), write=True)
            continue
        if _prime_knows_block(h):
            blk = rpc("getblock", [h, 2])
            if not blk:
                continue
            tx0 = (blk.get("tx") or [None])[0] or {}
            text = ascii_from_hex(((tx0.get("vin") or [{}])[0]).get("coinbase") or "")
            _book_found_block(height, h, blk, tx0.get("vout") or [], text)
            db("DELETE FROM scan_pending WHERE height=? AND hash=?", (height, h), write=True)
            print("pending_block_booked", height, h, flush=True)
        elif int(tip) >= height + SCAN_PENDING_BLOCKS:
            db("DELETE FROM scan_pending WHERE height=? AND hash=?", (height, h), write=True)
            print(
                "ERROR tagged_block_never_in_prime_log", height, h,
                f"gave up after {SCAN_PENDING_BLOCKS} blocks: a forged tag, or a pool block primed never"
                " recorded (check the coinbase; pool/tools/backfill_found_blocks.py --also books it)",
                flush=True,
            )


def scan_found_blocks():
    if NO_WRITE:  # read-only replicas share the writer's database; do not spend RPC on it
        return
    tip = rpc("getblockcount")
    if not tip:
        return
    recheck_pending_blocks(tip)
    row = db("SELECT value FROM meta WHERE key='scan_height'", one=True)
    if row and row["value"]:
        start = int(row["value"]) + 1
    else:
        start = max(961640, int(tip) - 80)
    if start > tip:
        return
    end = min(int(tip), start + 39)
    last_ok = start - 1
    for height in range(start, end + 1):
        if not _scan_block(height, tip):
            break
        last_ok = height
    if last_ok >= start:
        db("INSERT OR REPLACE INTO meta(key,value) VALUES('scan_height',?)", (str(last_ok),), write=True)


state = {"pool_hr_ghs": 0, "shares_acc": 0, "shares_rej": 0, "miners": [], "ts": 0, "prime": {}, "prime_meta": {}}


def _meta_get(key):
    row = db("SELECT value FROM meta WHERE key=?", (key,), one=True)
    if not row or row["value"] is None or row["value"] == "":
        return None
    return str(row["value"])


def _meta_set(key, value):
    db("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, str(value)), write=True)


def _meta_int(key):
    raw = _meta_get(key)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def blocks_found_guard_view():
    """(explorer count, unix time of the last successful check). None until a check has succeeded."""
    return _meta_int("blocks_found_explorer"), _meta_int("blocks_found_checked_at")


def _blocks_found_check_due(now):
    checked = _meta_int("blocks_found_checked_at")
    if checked is not None and now - checked < BLOCKS_FOUND_CHECK_S:
        return False
    failed = _meta_int("blocks_found_check_failed_at")
    if failed is not None and (checked is None or failed > checked) and now - failed < BLOCKS_FOUND_FAIL_S:
        return False
    return True


def explorer_pool_count():
    """Explorer ``blockCount.all`` for our pool. Raises when the document has no such count."""
    raw = curl(
        f"{MEMPOOL_API.rstrip('/')}/api/v1/mining/pool/{EXPLORER_POOL_SLUG}",
        timeout=8,
    )
    if not raw:
        raise RuntimeError("explorer pool summary empty")
    doc = json.loads(raw)
    n = (doc.get("blockCount") or {}).get("all") if isinstance(doc, dict) else None
    if isinstance(n, bool) or not isinstance(n, int):
        raise RuntimeError("explorer blockCount.all missing")
    return n


def explorer_pool_blocks():
    """height -> block hash, from the explorer's pool block list, newest page first.

    Raises when a page is missing or the pages stop moving backward, so a short read
    is not treated as the explorer's whole list.
    """
    base = f"{MEMPOOL_API.rstrip('/')}/api/v1/mining/pool/{EXPLORER_POOL_SLUG}/blocks"
    out = {}
    url = base
    prev_floor = None
    for _ in range(80):
        raw = curl(url, timeout=20)
        if not raw:
            raise RuntimeError("empty explorer block page")
        page = json.loads(raw)
        if not isinstance(page, list):
            raise RuntimeError("explorer block page is not a list")
        if not page:
            return out
        floor = None
        for b in page:
            if not isinstance(b, dict):
                continue
            h = b.get("height")
            hid = b.get("id")
            if isinstance(h, bool) or not isinstance(h, int) or not isinstance(hid, str) or len(hid) != 64:
                continue
            out[h] = hid.lower()
            floor = h if floor is None else min(floor, h)
        if floor is None:
            raise RuntimeError("explorer block page had no heights")
        if prev_floor is not None and floor >= prev_floor:
            raise RuntimeError("explorer block pages did not move backward")
        prev_floor = floor
        if len(page) < 100:
            return out
        url = f"{base}/{floor}"
    raise RuntimeError("explorer block list did not end")


def our_found_blocks():
    """height -> hash of every row in found_blocks."""
    out = {}
    for r in db("SELECT height, hash FROM found_blocks") or []:
        if r["hash"] is None:
            continue
        out[int(r["height"])] = str(r["hash"]).lower()
    return out


def blocks_found_height_diff(ours, theirs):
    """Heights whose hash is missing or different on the other side.

    ``ours`` and ``theirs`` are height -> hash. A height in both with the same hash is
    in neither list. A height in both with different hashes is in both.
    """
    only_ours = sorted(h for h, hx in ours.items() if theirs.get(h) != hx)
    only_theirs = sorted(h for h, hx in theirs.items() if ours.get(h) != hx)
    return only_ours, only_theirs


def _blocks_found_log():
    log = logging.getLogger("pool.blocks_found")
    if not log.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.WARNING)
        log.propagate = False
    return log


def _warn_blocks_found_drift(ours_n, explorer_n, streak):
    log = _blocks_found_log()
    try:
        theirs = explorer_pool_blocks()
    except Exception as e:
        log.warning(
            "blocks_found differs from the explorer for %s checks: ours=%s explorer=%s"
            " (block list unreadable: %s)",
            streak,
            ours_n,
            explorer_n,
            e,
        )
        return
    if len(theirs) < explorer_n:
        log.warning(
            "blocks_found differs from the explorer for %s checks: ours=%s explorer=%s"
            " explorer_list=%s (list shorter than the explorer count; heights not compared)",
            streak,
            ours_n,
            explorer_n,
            len(theirs),
        )
        return
    only_ours, only_theirs = blocks_found_height_diff(our_found_blocks(), theirs)
    log.warning(
        "blocks_found differs from the explorer for %s checks: ours=%s explorer=%s"
        " heights_only_ours=%s heights_only_explorer=%s",
        streak,
        ours_n,
        explorer_n,
        only_ours,
        only_theirs,
    )


def check_blocks_found_drift(now=None, force=False):
    """Compare ``blocks_found`` with the explorer. Record the result. Do not change the count.

    Runs from the writer's loop, not a second process: the loop already owns this database,
    and a replica (``POOL_UI_NO_WRITE``) must not check or log the same drift again.
    A difference is logged at warning once it has lasted more than two successful checks.
    """
    if NO_WRITE:
        return
    now = time.time() if now is None else float(now)
    if not force and not _blocks_found_check_due(now):
        return
    try:
        explorer_n = explorer_pool_count()
    except Exception as e:
        _meta_set("blocks_found_check_failed_at", str(int(now)))
        print("blocks_found_check_failed", type(e).__name__, str(e)[:160], flush=True)
        return
    row = db("SELECT COUNT(*) AS n FROM found_blocks", one=True)
    ours_n = int(row["n"]) if row else 0
    _meta_set("blocks_found_explorer", str(explorer_n))
    _meta_set("blocks_found_checked_at", str(int(now)))
    if explorer_n == ours_n:
        _meta_set("blocks_found_mismatch_streak", "0")
        return
    streak = int(_meta_get("blocks_found_mismatch_streak") or "0") + 1
    _meta_set("blocks_found_mismatch_streak", str(streak))
    if streak <= 2:
        return
    _warn_blocks_found_drift(ours_n, explorer_n, streak)


# ---- supporters: addresses that tip (see supporters.py) ----
ALERTS_DB = Path(CONF.get("alerts_db") or str(Path(DB).with_name("alerts.sqlite")))
MAIL_ENV = CONF.get("mail_env") or "/etc/lazarus/pool-mail.env"
_supporter_cache = {"sig": None, "hour": None, "table": {}}
# Addresses with supporter standing whatever they tip (config `supporters_always`): the pool's
# own, for testing the alerts and the export on real machines.
SUPPORTERS_ALWAYS = frozenset(str(a) for a in (CONF.get("supporters_always") or []))
_alerts = None
_alerts_lock = threading.Lock()


def supporter_table():
    """{address: standing} for every address that tipped in the last seven days, from primed's
    block log. Rebuilt when the log changes, and once an hour so old blocks age out."""
    sig, latest = _block_log_latest()
    if sig is None:
        return {}
    c = _supporter_cache
    hour = int(time.time() // 3600)
    if c["sig"] != sig or c["hour"] != hour:
        c.update(sig=sig, hour=hour, table=supporters.supporter_table(latest.values(), time.time()))
    return c["table"]


def supporter_addresses():
    return {a for a, r in supporter_table().items() if r.get("supporter")} | SUPPORTERS_ALWAYS


def supporter_status(addr):
    """The API's `support` block for one address."""
    doc = supporters.public_status(supporter_table().get(addr))
    if addr in SUPPORTERS_ALWAYS:
        doc["supporter"] = True
    return doc


SUPPORTER_BOARD = 10


def supporter_board():
    """The home page's supporters: addresses with supporter standing, most tipped over the
    last seven days first, at most SUPPORTER_BOARD. The pool's own addresses (config
    `supporters_always`) are left off: the board is the miners'."""
    rows = [
        {"address": a, "tip_sats_7d": int(r.get("tip_sats") or 0), "tip_percent_7d": float(r.get("percent") or 0.0)}
        for a, r in supporter_table().items()
        if r.get("supporter") and a not in SUPPORTERS_ALWAYS
    ]
    rows.sort(key=lambda r: (-r["tip_sats_7d"], r["address"]))
    count = len(rows)
    rows = rows[:SUPPORTER_BOARD]
    # Shown by the name its gateway mines under (the operator's own tag), where it has one; an
    # address mining through someone else's gateway has none and is shown by address.
    names = gateway_names_by_address()
    for r in rows:
        r["gateway_name"] = str((names.get(r["address"]) or {}).get("name") or "")[:40]
    return {
        "days": supporters.SUPPORTER_DAYS,
        "min_percent": supporters.SUPPORTER_MIN_PERCENT,
        "count": count,
        "supporters": rows,
    }


def stamp_supporters(doc):
    """Mark the supporter rows of a miners payload (every list of rows that carry an address)."""
    sup = supporter_addresses()
    if isinstance(doc, dict):
        for v in doc.values():
            if isinstance(v, list):
                for row in v:
                    if isinstance(row, dict) and row.get("address"):
                        row["supporter"] = row["address"] in sup
    return doc


def alerts():
    """The email subscriptions, opened on first use (None if the file cannot be opened)."""
    global _alerts
    with _alerts_lock:
        if _alerts is None:
            try:
                _alerts = supporters.Alerts(ALERTS_DB, supporters.Mailer(supporters.read_mail_env(MAIL_ENV)), _PUBLIC_SITE)
            except (OSError, sqlite3.Error) as e:
                print("alerts", e, flush=True)
                return None
        return _alerts


def live_workers_of(addresses):
    """{address: set of worker names hashing now through DATUM gateways} for `addresses`; ""
    stands for work that carries no worker name."""
    by = prime_workers_by_address()
    out = {}
    for addr in addresses:
        book = by.get(addr) or {}
        def hashing(w):
            # tighter than the ten minutes a row stays on the Workers tab
            return w["hr_ghs"] > 1e-6 and w["last_share_s"] < supporters.LIVE_SHARE_S

        live = {w["name"] for w in book.get("named") or [] if hashing(w)}
        if any(hashing(w) for w in (book.get("unnamed") or []) + (book.get("more") or [])):
            live.add("")
        out[addr] = live
    return out


def alerts_loop():
    """Once a minute: tell subscribed supporters which workers stopped and which came back.
    Skipped while primed's stats are not being read, so a Prime that is restarting, or a
    scrape that failed, is never reported as every worker offline."""
    while True:
        time.sleep(60)
        try:
            a = alerts()
            if not a or not a.mailer.ready:
                continue
            meta = state.get("prime_meta") or {}
            if not state.get("prime") or not meta:
                continue
            addrs = a.subscribed_addresses()
            if addrs:
                a.check(live_workers_of(addrs), supporter_addresses())
        except Exception as e:
            print("alerts", type(e).__name__, str(e)[:160], flush=True)


# The pages an alert link opens: confirm, unsubscribe, and the two dead ends. One self-contained
# page in the site's own dress, English or Chinese by the same rule as the stats page (the
# language cookie, else the browser).
_ALERT_PAGES = {
    "on": (
        ("Worker alerts are on", "You are set. We will email you when a worker on this address stops hashing for 15 minutes, and again when it comes back."),
        ("矿机提醒已开启", "设置完成。此地址下的矿机停止提交 15 分钟时，我们会给你发邮件；恢复时会再发一封。"),
    ),
    "off": (
        ("Worker alerts are off", "No more alerts for this address will be sent to you, and your email address has been deleted from our records."),
        ("矿机提醒已关闭", "我们不会再向你发送此地址的提醒，你的邮箱地址也已从记录中删除。"),
    ),
    "invalid": (
        ("This link is no longer valid", "Confirmation links work for two days. Ask for the alerts again from your stats page and open the new link."),
        ("此链接已失效", "确认链接两天内有效。请在你的矿工页面重新申请提醒，并打开新邮件中的链接。"),
    ),
    "none": (
        ("Nothing to turn off", "These alerts were already off."),
        ("无需关闭", "这些提醒已经是关闭状态。"),
    ),
}
_ALERT_FACTS = (
    ("Sent from", "发件地址", "alerts@lazarus-xbt.xyz"),
    ("At most", "每日上限", ("12 emails a day", "每天 12 封")),
    ("To stop", "如何停止", ("the link at the bottom of any alert", "任意提醒邮件底部的链接")),
)


def _alert_page(kind, addr=None):
    (en_t, en_b), (zh_t, zh_b) = _ALERT_PAGES[kind]
    good = kind in ("on", "off")

    def both(en, zh):
        return f'<span class="en">{html.escape(en)}</span><span class="zh">{html.escape(zh)}</span>'

    facts = ""
    if kind == "on":
        rows = "".join(
            f"<div><dt>{both(en, zh)}</dt><dd>{both(*v) if isinstance(v, tuple) else html.escape(v)}</dd></div>" for en, zh, v in _ALERT_FACTS
        )
        facts = f"<dl class=\"alert-facts\">{rows}</dl>"
    address = f'<p class="addr"><code>{html.escape(addr)}</code></p>' if addr else ""
    stats = f'<a class="btn" href="/miner/{html.escape(addr)}">{both("Open my stats", "打开我的矿工页面")}</a>' if addr else ""
    home = f'<a class="btn ghost" href="/">{both("Lazarus Pool", "Lazarus Pool 首页")}</a>'
    mark = "\u2713" if good else "!"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<meta name="theme-color" content="#16130f">
<title>{html.escape(en_t)} - Lazarus Pool</title>
<script>
(function () {{
  var c = (document.cookie.match(/(?:^|; )lz_lang=([^;]*)/) || [])[1];
  var n = decodeURIComponent(c || "") || navigator.language || "";
  if (/^zh\\b/i.test(n)) {{ document.documentElement.lang = "zh-CN"; document.documentElement.classList.add("lang-zh"); }}
}})();
</script>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500&family=IBM+Plex+Sans:wght@400;500;600&family=Newsreader:opsz,wght@6..72,400;6..72,500&display=swap">
<link rel="stylesheet" href="/static/pool.css?v=ft13">
<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">
<style>
  .zh {{ display: none; }} .lang-zh .zh {{ display: inline; }} .lang-zh .en {{ display: none; }}
  body {{ min-height: 100vh; display: grid; grid-template-rows: auto 1fr; }}
  .alert-top {{ padding: 1.1rem 1.25rem; border-bottom: 1px solid color-mix(in oklch, var(--ink) 12%, transparent); }}
  .alert-main {{ display: grid; place-items: start center; padding: clamp(2rem, 9vh, 6rem) 1.25rem 3rem; }}
  .alert-card {{ width: min(34rem, 100%); padding: clamp(1.5rem, 4vw, 2.25rem); border: 1px solid color-mix(in oklch, var(--ink) 16%, transparent); border-left: 3px solid var(--brass); border-radius: 6px; background: var(--bg-card); }}
  .alert-card.good {{ border-left-color: #3fb26b; }}
  .alert-mark {{ display: grid; place-items: center; width: 2.6rem; height: 2.6rem; margin-bottom: 1rem; border-radius: 50%; border: 1.5px solid var(--brass); color: var(--brass); font-size: 1.3rem; font-weight: 600; }}
  .good .alert-mark {{ border-color: #3fb26b; color: #3fb26b; }}
  .alert-card h1 {{ margin: 0 0 0.6rem; font-family: var(--serif); font-weight: 500; font-size: clamp(1.6rem, 4vw, 2rem); letter-spacing: -0.01em; line-height: 1.15; color: var(--ink); }}
  .alert-card p {{ margin: 0 0 1rem; color: color-mix(in oklch, var(--ink) 86%, var(--muted)); font-size: 1rem; line-height: 1.6; }}
  .alert-card .addr {{ padding: 0.6rem 0.75rem; border-radius: 4px; background: var(--bg-inset); overflow-wrap: anywhere; font-size: 0.85rem; }}
  .alert-facts {{ display: block; margin: 0 0 1.4rem; padding: 0.9rem 0 0; border-top: 1px solid color-mix(in oklch, var(--ink) 12%, transparent); font-size: 0.92rem; }}
  .alert-facts div {{ display: flex; gap: 0.75rem; margin: 0 0 0.45rem; }}
  .alert-facts dt {{ flex: 0 0 7rem; color: var(--muted); }} .alert-facts dd {{ flex: 1; margin: 0; color: var(--ink); overflow-wrap: anywhere; }}
  .alert-actions {{ display: flex; flex-wrap: wrap; gap: 0.6rem; margin-top: 0.4rem; }}
</style>
</head>
<body>
<header class="alert-top"><a class="wordmark" href="/">Lazarus <em>Pool</em></a></header>
<main class="alert-main">
  <section class="alert-card{' good' if good else ''}">
    <div class="alert-mark" aria-hidden="true">{mark}</div>
    <h1>{both(en_t, zh_t)}</h1>
    <p>{both(en_b, zh_b)}</p>
    {address}
    {facts}
    <div class="alert-actions">{stats}{home}</div>
  </section>
</main>
</body>
</html>
"""


def loop():
    global state
    while True:
        t0 = time.time()
        try:
            state = scrape()
        except Exception as e:
            print("scrape", e, flush=True)
        try:
            restore_unsplit_effort()
            scan_found_blocks()
            check_blocks_found_drift()
            mature_rounds()
            refresh_gateway_identities()
            learn_gateway_tags()
            warm_coinbase_splits()
        except Exception as e:
            print("scan", e, flush=True)
        time.sleep(max(0.5, 10 - (time.time() - t0)))


def warm_coinbase_splits(budget=8):
    """Fetch (and persist) the coinbase split of a few found blocks per pass, so a miner's
    lifetime Paid/Immature never has to walk the whole list against the node on demand."""
    if NO_WRITE:
        return
    rows = db("SELECT hash FROM found_blocks ORDER BY height DESC") or []
    n = 0
    for r in rows:
        h = r["hash"]
        if not h or h in _cb_split_cache:
            continue
        if coinbase_splits(h) is None:
            break
        n += 1
        if n >= budget:
            break


_node_info_cache = {"ts": 0.0, "doc": None}


def node_info():
    now = time.time()
    if _node_info_cache["doc"] and now - _node_info_cache["ts"] < 5:
        return _node_info_cache["doc"]
    mi = rpc("getmininginfo") or {}
    bi = rpc("getblockchaininfo") or {}
    doc = {
        "height": mi.get("blocks") or bi.get("blocks"),
        "difficulty": node_difficulty(mi) if node_difficulty(mi) is not None else node_difficulty(bi),
        "networkhashps": mi.get("networkhashps"),
        "chain": bi.get("chain"),
    }
    _node_info_cache["ts"] = now
    _node_info_cache["doc"] = doc
    return doc


def mempool_blocks():
    try:
        raw = curl(f"{MEMPOOL_API}/api/v1/blocks")
        blocks = json.loads(raw)
        out = []
        for b in blocks if isinstance(blocks, list) else []:
            pool = (b.get("extras") or {}).get("pool") or {}
            out.append(
                {
                    "height": b.get("height"),
                    "id": b.get("id"),
                    "timestamp": b.get("timestamp"),
                    "pool": pool.get("name") or "Unknown",
                    "tx_count": b.get("tx_count"),
                    "explorer": f"{EXPLORER}/block/{b.get('id')}",
                }
            )
        return out
    except Exception:
        return []


# Bitcoin (before and after BLAKE2b) measures block proof as difficulty × 2^32 hashes.
# getmininginfo.networkhashps is work/time over the last 120 blocks, so it already
# embeds however fast those blocks arrived. Mixing that nethash with a 600s target
# spacing double-counts a hot network: TTF comes out too long and luck too high.
POW2_32 = float(1 << 32)
RETARGET_BLOCKS = 2016
_luck_cache = {
    "ts": 0.0,
    "expected": None,
    "nfound": 0,
    "full_ts": 0.0,
    "last_ts": 0,
    "last_hs": 0.0,
    "sum_expected": 0.0,
    "since_ts": 0,
    "epoch_sig": None,
}
# Difficulty at each retarget height, from the node's block headers. Immutable once a
# boundary is buried, so it is kept for the life of the process.
_epoch_cache = {"by_height": {}, "list": [], "list_ts": 0.0, "list_first": None, "list_tip_epoch": None}


def hashes_per_block(difficulty):
    try:
        d = float(difficulty or 0)
    except (TypeError, ValueError):
        return 0.0
    return d * POW2_32 if d > 0 else 0.0


def node_difficulty(doc):
    """Difficulty from a node RPC reply, in the classic unit. Knots 29.4.2 renamed the field to
    `difficulty_blake2b` and scaled it by 2**32, and dropped the `getdifficulty` call."""
    if not isinstance(doc, dict):
        return None
    if doc.get("difficulty") is not None:
        return float(doc["difficulty"])
    if doc.get("difficulty_blake2b") is not None:
        return float(doc["difficulty_blake2b"]) / 4294967296.0
    return None


def _epoch_header(height):
    """(time, difficulty) of the block at `height`, or None when the node cannot answer."""
    hit = _epoch_cache["by_height"].get(height)
    if hit:
        return hit
    h = rpc("getblockhash", [int(height)])
    if not h:
        return None
    bh = rpc("getblockheader", [h])
    if not bh or node_difficulty(bh) is None:
        return None
    out = (int(bh.get("time") or 0), node_difficulty(bh))
    _epoch_cache["by_height"][height] = out
    return out


def difficulty_epochs(first_ts, tip_height):
    """Sorted [(start_ts, difficulty)] for every retarget epoch from the one containing
    `first_ts` to the tip. Empty when the node is unreachable (caller falls back to the
    current difficulty for everything).

    Difficulty on this chain has moved by whole multiples between retargets (the fork
    reset it and it has been climbing 4× a step since), so charging a week-old hash at
    today's difficulty understates expected blocks by an order of magnitude.
    """
    try:
        tip = int(tip_height or 0)
    except (TypeError, ValueError):
        tip = 0
    if tip <= 0:
        return _epoch_cache["list"]
    tip_epoch = tip // RETARGET_BLOCKS
    now = time.time()
    if (
        _epoch_cache["list"]
        and _epoch_cache["list_tip_epoch"] == tip_epoch
        and _epoch_cache["list_first"] is not None
        and _epoch_cache["list_first"] <= int(first_ts or 0)
        and now - _epoch_cache["list_ts"] < 300
    ):
        return _epoch_cache["list"]
    epochs = []
    h = tip_epoch * RETARGET_BLOCKS
    while h >= 0:
        hdr = _epoch_header(h)
        if hdr is None:
            return _epoch_cache["list"]  # node hiccup: keep whatever we had
        epochs.append((hdr[0], hdr[1]))
        # Stop once this epoch started before the first sample; it covers the rest.
        if hdr[0] <= int(first_ts or 0) or h == 0:
            break
        h -= RETARGET_BLOCKS
    epochs.sort()
    _epoch_cache.update({"list": epochs, "list_ts": now, "list_first": int(first_ts or 0), "list_tip_epoch": tip_epoch})
    return epochs


def _difficulty_at(epochs, ts, fallback):
    d = None
    for start, diff in epochs:
        if ts >= start:
            d = diff
        else:
            break
    return d if d is not None else fallback


def _luck_add_rows(rows, last_ts, last_hs, total, epochs, fallback_diff):
    """Accumulate expected blocks: Σ hashrate·dt / (difficulty(t)·2^32), difficulty
    taken from the retarget epoch each interval fell in."""
    for r in rows or []:
        ts = int(r["ts"] or 0)
        hs = float(r["hr_ghs"] or 0) * 1e9
        if last_ts:
            dt = ts - last_ts
            if 0 < dt < 3600:
                need = hashes_per_block(_difficulty_at(epochs, last_ts, fallback_diff))
                if need > 0:
                    total += last_hs * dt / need
        last_ts, last_hs = ts, hs
    return last_ts, last_hs, total


def expected_blocks_from_samples(difficulty, tip_height=None):
    """Expected pool blocks over pool_samples: ∫ pool_hashrate dt / (difficulty(t) × 2^32),
    with difficulty(t) from the chain's retarget history, not just today's value.

    Returns (expected, since_ts): since_ts is the first sample integrated, so the caller
    can count found blocks over the same span. Incremental after the first full pass; a
    full rescan once an hour (samples are pruned at 7 days, so luck is a rolling week).
    """
    need = hashes_per_block(difficulty)
    if need <= 0:
        return None, 0
    now = time.time()
    if now - _luck_cache["ts"] < 30 and _luck_cache["expected"] is not None:
        return _luck_cache["expected"], _luck_cache["since_ts"]
    first = db("SELECT MIN(ts) AS t FROM pool_samples", one=True)
    since_ts = int(first["t"]) if first and first["t"] else 0
    if since_ts <= 0:
        return None, 0
    epochs = difficulty_epochs(since_ts, tip_height)
    sig = (len(epochs), epochs[0] if epochs else None)
    last_ts = int(_luck_cache.get("last_ts") or 0)
    last_hs = float(_luck_cache.get("last_hs") or 0)
    total = float(_luck_cache.get("sum_expected") or 0)
    full_age = now - float(_luck_cache.get("full_ts") or 0)
    # A fresh epoch list can re-price old intervals (first successful RPC after a start
    # with the node down), so any change in it forces a full pass.
    if last_ts <= 0 or full_age > 3600 or sig != _luck_cache.get("epoch_sig") or since_ts != _luck_cache.get("since_ts"):
        last_ts, last_hs, total = _luck_add_rows(
            db("SELECT ts, hr_ghs FROM pool_samples ORDER BY ts") or [], 0, 0.0, 0.0, epochs, difficulty
        )
        _luck_cache["full_ts"] = now
    else:
        last_ts, last_hs, total = _luck_add_rows(
            db("SELECT ts, hr_ghs FROM pool_samples WHERE ts > ? ORDER BY ts", (last_ts,)) or [],
            last_ts,
            last_hs,
            total,
            epochs,
            difficulty,
        )
    if last_ts <= 0:
        return None, 0
    _luck_cache.update({
        "ts": now,
        "expected": total,
        "last_ts": last_ts,
        "last_hs": last_hs,
        "sum_expected": total,
        "since_ts": since_ts,
        "epoch_sig": sig,
    })
    return total, since_ts


def luck_and_ttf(pool_hr_ghs, net_hs, difficulty, first_ts=None, tip_height=None):
    """(share, ttf_s, nfound, expected, luck, interval, luck_found, luck_since_ts).

    nfound is every block the pool has found; luck compares only the blocks found
    inside the span the expected figure integrates (luck_found since luck_since_ts)."""
    pool_hs = float(pool_hr_ghs or 0) * 1e9
    need = hashes_per_block(difficulty)
    net_hs = float(net_hs or 0)
    if net_hs <= 0 and need:
        net_hs = need / 600.0
    share = (pool_hs / net_hs) if net_hs else 0.0
    # Mean time to a pool block at the current target, not 600 / share.
    ttf_s = (need / pool_hs) if pool_hs > 0 and need > 0 else None
    found = db("SELECT COUNT(*) AS n FROM found_blocks", one=True)
    nfound = int(found["n"]) if found else 0
    expected, since_ts = expected_blocks_from_samples(difficulty, tip_height)
    if expected is None:
        since_ts = int(first_ts or time.time())
        elapsed = max(0, int(time.time()) - since_ts)
        expected = (elapsed * pool_hs / need) if need > 0 and pool_hs > 0 else 0.0
    if since_ts:
        in_span = db("SELECT COUNT(*) AS n FROM found_blocks WHERE ts >= ?", (since_ts,), one=True)
        luck_found = int(in_span["n"]) if in_span else nfound
    else:
        luck_found = nfound
    luck = (luck_found / expected * 100.0) if expected and expected > 0.01 else None
    interval = (need / net_hs) if net_hs > 0 and need > 0 else None
    return share, ttf_s, nfound, expected, luck, interval, luck_found, since_ts


OWN_GATEWAY_UA_PREFIX = "lazarus-gateway/"


def _is_own_gateway(client):
    """Whether a DATUM session is the pool's own public stratum. primed decides that (by where
    it connects from, or its key) and reports it as the session's fee path. The user agent is
    whatever the gateway chose to send: any stranger sending ours was listed as the pool's own
    and dropped from the DATUM figures, and every third party running lazarus-gateway was too."""
    path = str(client.get("fee_path") or "")
    if path:
        return path == "stratum"
    return str(client.get("user_agent") or "").startswith(OWN_GATEWAY_UA_PREFIX)


def _gateway_software(ua):
    """Which gateway program a DATUM user agent names, and its version: "ratum-gateway/0.1.28/f0569180c986"
    is Ratum (iohzrd's Rust gateway and its forks), "lazarus-gateway/0.1" ours, and anything of the stock
    "v0.4.1-beta[+flavor]/<git hash>" form the C datum_gateway, whichever fork built it. The generation
    field is the wire protocol, not the program: Ratum speaks the Convoy generation too."""
    ua = str(ua or "")
    m = re.match(r"(ratum-gateway|lazarus-gateway)/([0-9][\w.-]*)", ua, re.I)
    if m:
        return {"name": m.group(1).lower(), "version": m.group(2)}
    m = re.match(r"v?(\d+\.\d+[\w.-]*?)(?:\+[\w.-]+)?(?:/|$)", ua)
    if m:
        return {"name": "datum_gateway", "version": m.group(1)}
    return {"name": "", "version": ""}


def _gateway_row(c):
    ua = str(c.get("user_agent") or "")
    tag = str(c.get("secondary_tag") or c.get("name") or "").strip()[:40]
    return {
        "id": c.get("id"),
        "gateway": c.get("gateway"),
        "user_agent": ua,
        "software": _gateway_software(ua),
        "generation": c.get("generation"),
        # The pool's own public stratum connects to Prime like anyone else's gateway.
        "own": _is_own_gateway(c),
        "fee_path": str(c.get("fee_path") or "").lower(),
        "identity": c.get("identity") or "",
        "secondary_tag": tag,
        "name": tag,
        "connected_s": int(c.get("connected_s") or 0),
        "accepted": int(c.get("accepted") or 0),
        "rejected": int(c.get("rejected") or 0),
        "last_reject": c.get("last_reject") or "",
        "last_share_s": c.get("last_share_s"),
        "work": int(c.get("work") or 0),
        "coinbasers": int(c.get("coinbasers") or 0),
        "block_candidates": int(c.get("block_candidates") or 0),
        "offline": bool(c.get("offline")),
    }


def _block_row(b):
    """One Prime block record for the UI: what the coinbase did and where the block stands."""
    split = b.get("split") or []
    submit = str(b.get("submit") or "pending")
    kind = str(b.get("kind") or "")
    # primed marks orphans on `kind` ("orphan:split"); `submit` is the node's submitblock verdict.
    if kind.startswith("orphan"):
        status = "orphaned"
    elif b.get("settled") is True:
        status = "in chain"
    elif submit in ("accepted", "duplicate"):
        status = "submitted"
    elif submit == "inconclusive":
        # valid block, but a competing tip: the node accepted it without making it the best chain.
        # It confirms once a block lands on top of it (a lagging gateway node), or ends up orphaned.
        status = "pending"
    elif submit.startswith("rejected"):
        status = "rejected"
    else:
        status = "pending"
    return apply_owed_settlement({
        "height": b.get("height"),
        "hash": b.get("hash"),
        "ts": b.get("ts"),
        "kind": b.get("kind") or "",
        "submit": submit,
        "status": status,
        "finder": b.get("finder") or "",
        "gateway": b.get("gateway") or "",
        "coinbase_value": int(b.get("coinbase_value") or 0),
        "pool_sats": int(b.get("pool_sats") or 0),
        "owed_sats": int(b.get("owed_sats") or 0),
        "outputs": len(split),
        "split": [{"address": a, "sats": int(s)} for a, s in split if a],
    })


def prime_summary():
    """The Prime as the UI shows it: identity, health, gateways, window, blocks, owed."""
    _by, meta = fetch_prime_window()
    pool = meta.get("pool") or {}
    totals = meta.get("totals") or {}
    clients = [_gateway_row(c) for c in meta.get("clients") or []]
    clients, log_found = _merge_persistent_gateway_finds(clients)
    known_tags = {
        str(r["gateway"]): str(r["tag"] or "").strip()
        for r in db("SELECT gateway, tag FROM gateway_tags") or []
        if r["tag"]
    }
    for g in clients:
        if g.get("own") or g.get("secondary_tag"):
            continue
        tag = known_tags.get(str(g.get("gateway") or ""))
        if tag:
            g["secondary_tag"] = tag
            g["name"] = tag
    blocks = [_block_row(b) for b in meta.get("blocks") or []]
    blocks.sort(key=lambda b: -(b["height"] or 0))
    pool_addr = pool.get("address") or ""
    tip = int(rpc("getblockcount") or 0) if any(int(b.get("owed_sats") or 0) > 0 for b in blocks) else 0
    for b in blocks:
        miner_to_pool = sum(int(o.get("sats") or 0) for o in b["split"] if o.get("address") == pool_addr)
        b["miner_to_pool_sats"] = miner_to_pool
        b["fee_sats"] = max(0, int(b.get("pool_sats") or 0) - miner_to_pool)
        stamp_owed_status(b, tip)
    try:
        fee_bps = _bps_or(pool.get("fee_bps"), POOL_FEE * 100)
    except (TypeError, ValueError):
        fee_bps = int(round(POOL_FEE * 100))
    return {
        "reachable": bool(meta.get("reachable")),
        "name": (meta.get("build") or {}).get("name") or "primed",
        "version": (meta.get("build") or {}).get("version") or "",
        "uptime_s": meta.get("uptime_s") or 0,
        "started_ts": meta.get("started_ts") or 0,
        "pubkey": pool.get("pubkey") or "",
        "prime_id": pool.get("prime_id"),
        "tag": pool.get("tag") or COINBASE_TAG,
        "address": pool.get("address") or "",
        "fee_bps": fee_bps,
        "stratum_fee_bps": _bps_or(meta.get("stratum_fee_bps"), fee_bps),
        "datum_rebate_bps": int(meta.get("datum_rebate_bps") or 0),
        "solo_rebate_bps": int(meta.get("solo_rebate_bps") or 0),
        "stratum_grace_hours": meta.get("stratum_grace_hours"),
        "stratum_grace_datum_hours": meta.get("stratum_grace_datum_hours"),
        "stratum_grace_fee_bps": meta.get("stratum_grace_fee_bps"),
        "stratum_grace_rebate_bps": meta.get("stratum_grace_rebate_bps"),
        "stratum_grace_rearm_hours": meta.get("stratum_grace_rearm_hours"),
        "stratum_grace_epoch": meta.get("stratum_grace_epoch"),
        "rebate_owed_sats": int(meta.get("rebate_owed_sats") or 0),
        "sample_rebate_sats": int(meta.get("sample_rebate_sats") or 0),
        "datum_work_percent": float(meta.get("datum_work_percent") or 0),
        "stratum_work_percent": float(meta.get("stratum_work_percent") or 0),
        "datum_uplift_percent": float(meta.get("datum_uplift_percent") or 0),
        "datum_miners": int(meta.get("datum_miners") or 0),
        "min_payout_sats": int(pool.get("min_payout") or 0),
        "advertise": pool.get("advertise") or "",
        "hashrate_ghs": meta.get("hashrate_ghs") or 0,
        "hashrate_window_s": meta.get("hashrate_window_s") or 0,
        "node": meta.get("node") or {},
        "window": {
            "multiple": meta.get("window_multiple") or 8,
            "work": meta.get("work") or 0,
            "target_work": meta.get("target_work") or 0,
            "fill_percent": meta.get("fill_percent") or 0,
            "identities": meta.get("identities") or 0,
            "identities_lifetime": meta.get("identities_lifetime") or 0,
            "shares": meta.get("shares") or 0,
            "sample_value": meta.get("sample_value") or 0,
            "sample_fee_sats": meta.get("sample_fee_sats") or 0,
            "sample_pool_sats": meta.get("sample_pool_sats") or 0,
        },
        "totals": {
            "shares_accepted": int(totals.get("shares_accepted") or 0),
            "shares_rejected": int(totals.get("shares_rejected") or 0),
            "work_accepted": int(totals.get("work_accepted") or 0),
            "lifetime_shares": int(totals.get("lifetime_shares") or 0),
            "lifetime_work": int(totals.get("lifetime_work") or 0),
            "connections": int(totals.get("connections") or 0),
            "handshake_failures": int(totals.get("handshake_failures") or 0),
            "coinbasers": int(totals.get("coinbasers") or 0),
            "block_candidates": int(log_found or totals.get("block_candidates") or 0),
            "blocks_submitted": int(totals.get("blocks_submitted") or 0),
        },
        "owed_sats": max(
            0,
            int(meta.get("owed_sats") or 0)
            - sum(int(b.get("owed_sats") or 0) for b in blocks if b.get("owed_resolved")),
        ),
        "gateways": clients,
        "gateways_online": sum(1 for g in clients if not g.get("offline")),
        "gateways_remote": sum(1 for g in clients if not g["own"] and not g.get("offline")),
        "blocks": blocks,
    }


def prime_coinbaser_preview():
    """The coinbase Prime would dictate for the next block: the TIDES split at the
    current reward, every miner output in issue order, the pool's fee/remainder last.
    Straight from primed's own split (``window.miners[].payout_sats``), not recomputed."""
    by, meta = fetch_prime_window()
    value = int(meta.get("sample_value") or 0)
    miners = []
    for addr, info in by.items():
        sats = int(info.get("window_sats") or 0)
        if sats > 0 and info.get("payable"):
            miners.append({
                "address": addr,
                "sats": sats,
                "share_percent": float(info.get("window_percent") or 0),
                "work": int(info.get("window_work") or 0),
                "window_shares": int(info.get("window_shares") or info.get("credits") or 0),
                "fee_path": info.get("fee_path") or "",
                "hr_ghs": float(info.get("hr_ghs") or 0),
                "last_share_s": info.get("last_share_s"),
            })
    miners.sort(key=lambda m: -m["sats"])
    miner_sats = sum(m["sats"] for m in miners)
    unpaid = [
        {
            "address": addr,
            "work": int(info.get("window_work") or 0),
            "share_percent": float(info.get("window_percent") or 0),
            "carry_sats": int(info.get("carry_sats") or 0),
            "reason": "under the payout floor · carried forward" if info.get("payable") else "address not payable",
        }
        for addr, info in by.items()
        if int(info.get("window_sats") or 0) <= 0 and (int(info.get("window_work") or 0) > 0 or int(info.get("carry_sats") or 0) > 0)
    ]
    carry_total = int(meta.get("carry_total_sats") or 0)
    carry_paid = int(meta.get("sample_carry_paid_sats") or 0)
    pool_sats = int(meta.get("sample_pool_sats") or max(0, value - miner_sats))
    fee_sats = int(meta.get("sample_fee_sats") or 0)
    pool_addr = (meta.get("pool") or {}).get("address") or ""
    # Who each output belongs to, for the donut's labels: an address on the DATUM path is
    # running its own gateway. The operator's secondary coinbase tag (pool_tag_secondary)
    # comes from a live share when Prime has seen one, otherwise from a block they found.
    names = gateway_names_by_address()
    outputs = []
    for m in miners:
        o = dict(m, to="miner")
        who = names.get(m["address"])
        if who and m.get("fee_path") == "datum":
            o["name"] = who.get("name") or ""
            o["gateway_name"] = who.get("name") or ""
            o["gateway"] = who.get("gateway") or ""
            o["gateway_connected"] = bool(who.get("connected"))
        outputs.append(o)
    if pool_sats > 0:
        outputs.append({"address": pool_addr, "sats": pool_sats, "to": "pool"})
    return {
        "scheme": "TIDES",
        "value": value,
        "outputs": len(outputs),
        "miner_outputs": len(miners),
        "miner_sats": miner_sats,
        "pool_sats": pool_sats,
        "fee_sats": fee_sats,
        "fee_percent": (meta.get("pool") or {}).get("fee_bps", int(round(POOL_FEE * 100))) / 100.0,
        "stratum_fee_percent": int(meta.get("stratum_fee_bps") or 0) / 100.0,
        # Effective fee on this split: fee_sats over the block value. Between the DATUM
        # and stratum rates, weighted by whose work fills the window.
        "effective_fee_percent": (100.0 * fee_sats / value) if value else 0.0,
        "unplaced_sats": max(0, pool_sats - fee_sats),
        # Carry from earlier blocks riding in these outputs (comes out of the pool's
        # remainder, which is why pool_sats can be under fee_sats), and what is still held.
        "carry_paid_sats": carry_paid,
        "carry_total_sats": carry_total,
        "carry_holders": int(meta.get("carry_holders") or 0),
        "deferred_sats": int(meta.get("sample_deferred_sats") or 0),
        # DATUM bonus this split credits to DATUM miners' balances. Not one of the outputs
        # above: it rides on their next output, so it comes out of the pool's remainder later.
        "rebate_sats": int(meta.get("sample_rebate_sats") or 0),
        "rebate_percent": int((meta.get("pool") or {}).get("datum_rebate_bps") or 0) / 100.0,
        "rebate_owed_sats": int(meta.get("rebate_owed_sats") or 0),
        "pool_address": pool_addr,
        "window_multiple": meta.get("window_multiple") or 8,
        "window_fill_percent": meta.get("fill_percent") or 0,
        "miners": outputs,
        "unpaid": unpaid,
    }


def _hasher_path(m):
    """Live arrival path for one miner row: own DATUM gateway vs public stratum."""
    via = str(m.get("via") or "").lower()
    if via in ("prime", "gateway"):
        return "datum"
    return "stratum"


def _path_hashrate(miners):
    """Credited live hashrate split by hasher path. One entry per payout address.

    Same identity-level credited rate as the pool ticker (Prime ledger), classified by
    whether that address is hashing through its own DATUM gateway or the public stratum
    right now. Not TIDES window share, and not overflow.datum_hs (that meter is for relay).

    An address on both paths (a row marked "both", or stratum session rows plus the DATUM-side
    row merge_prime_online adds) is split: the house stratum's accepted-diff rate is the part
    that came here, the rest arrived through the miner's gateway. Taking only the first row
    put a 1.4 PH/s gateway miner with ~70 TH/s of stratum rigs wholly on the stratum, since its
    stratum session rows come first and carry the address-level credited rate (2026-11-07).
    """
    by = {}
    for m in miners or []:
        a = m.get("address") or ""
        if not a:
            continue
        hr = float(m.get("credited_hr_ghs") or 0)
        if hr < 1e-6:
            hr = float(m.get("hr_ghs") or 0)
        e = by.setdefault(a, {"hr": hr, "paths": set(), "here": 0.0})
        if e["hr"] < 1e-6:
            e["hr"] = hr
        via = str(m.get("via") or "").lower()
        if via == "both":
            e["paths"].update(("datum", "stratum"))
        else:
            e["paths"].add(_hasher_path(m))
        e["here"] = max(e["here"], float(m.get("gateway_hr_ghs") or 0))
    gw_rates = state.get("gateway_hr") or {}
    datum = stratum = 0.0
    n_datum = n_stratum = 0
    for a, e in by.items():
        hr = e["hr"]
        if e["paths"] == {"datum", "stratum"}:
            here = min(hr, e["here"] or float(gw_rates.get(a) or 0))
            stratum += here
            datum += hr - here
            n_stratum += 1
            n_datum += 1
        elif "datum" in e["paths"]:
            datum += hr
            n_datum += 1
        else:
            stratum += hr
            n_stratum += 1
    return datum, stratum, n_datum, n_stratum


_DATUM_GW_MIN_PCT = 0.5
_DATUM_GW_HASHING_S = 180


def _datum_gateway_slices(gateways, datum_hr_ghs):
    """Live DATUM hashrate by named gateway. Percents are of DATUM hashrate, not the pool.

    House public stratum (`own` / fee_path stratum) is excluded. Slice weights are each
    hashing gateway's session work per connected second (average rate since connect), then
    scaled so they sum to the same credited `datum_hr_ghs` as the path pie. Every gateway
    at or above 0.5% of DATUM hashrate keeps its own slice; the rest fold into Other.
    """
    try:
        datum = float(datum_hr_ghs or 0)
    except (TypeError, ValueError):
        datum = 0.0
    if datum <= 1e-12:
        return [], 0
    buckets = {}
    for g in gateways or []:
        if g.get("own") or g.get("offline"):
            continue
        if str(g.get("fee_path") or "").lower() == "stratum":
            continue
        try:
            work = float(g.get("work") or 0)
            accepted = int(g.get("accepted") or 0)
            last = g.get("last_share_s")
            last_s = float(last) if last is not None else 1e9
            connected = max(float(g.get("connected_s") or 0), 30.0)
        except (TypeError, ValueError):
            continue
        if work <= 0 or accepted <= 0 or last_s >= _DATUM_GW_HASHING_S:
            continue
        tag = str(g.get("secondary_tag") or g.get("name") or "").strip()
        gw = str(g.get("gateway") or "")
        key = tag.lower() if tag else (gw or f"id:{g.get('id')}")
        b = buckets.get(key)
        if b is None:
            b = {"name": tag, "gateway": gw, "weight": 0.0, "sessions": 0}
            buckets[key] = b
        b["weight"] += work / connected
        b["sessions"] += 1
        if tag:
            b["name"] = tag
        if gw and not b["gateway"]:
            b["gateway"] = gw
    items = sorted(buckets.values(), key=lambda x: -x["weight"])
    total_w = sum(x["weight"] for x in items)
    if total_w <= 0:
        return [], 0
    n = len(items)
    head, tail = [], []
    for x in items:
        if 100.0 * x["weight"] / total_w >= _DATUM_GW_MIN_PCT:
            head.append(x)
        else:
            tail.append(x)
    if tail:
        head.append(
            {
                "name": "",
                "gateway": "",
                "weight": sum(x["weight"] for x in tail),
                "sessions": sum(int(x["sessions"]) for x in tail),
                "other": True,
            }
        )
    items = head
    out = []
    for x in items:
        frac = x["weight"] / total_w
        out.append(
            {
                "name": x["name"],
                "gateway": x.get("gateway") or "",
                "hr_ghs": datum * frac,
                "percent": 100.0 * frac,
                "sessions": int(x["sessions"]),
                "other": bool(x.get("other")),
            }
        )
    return out, n


def _public_datum():
    """The ``datum`` object on ``/api/pool``. ``min_diff`` is added only when Prime publishes it."""
    doc = {
        "pool_host": CONF.get("datum_prime_host", STRATUM_HOST),
        "pool_port": int(CONF.get("datum_prime_port", 28915)),
        "pool_pubkey": _datum_prime_pubkey(),
        "pool_pass_workers": True,
        "pool_pass_full_users": False,
        "pooled_mining_only": True,
    }
    min_diff = datum_pool_min_diff()
    if min_diff is not None:
        doc["min_diff"] = min_diff
    return doc


def pool_payload():
    node = node_info()
    miners = online_miners()
    seen_addr = set()
    pool_hr = 0.0
    for m in miners:
        a = m.get("address") or ""
        if not a or a in seen_addr:
            continue
        seen_addr.add(a)
        credited = float(m.get("credited_hr_ghs") or 0)
        pool_hr += credited if credited > 1e-6 else float(m.get("hr_ghs") or 0)
    _lby, _lpool = _ledger_hashrate()
    if _lpool > 1e-9:
        pool_hr = _lpool
    elif pool_hr < 1e-9:
        pool_hr = state.get("pool_hr_ghs") or 0
    datum_hr, stratum_hr, datum_hr_miners, stratum_hr_miners = _path_hashrate(miners)
    split = datum_hr + stratum_hr
    if pool_hr > 1e-9 and split > 1e-9:
        scale = pool_hr / split
        datum_hr *= scale
        stratum_hr *= scale
    elif pool_hr > 1e-9 and split <= 1e-9:
        stratum_hr = pool_hr
        datum_hr = 0.0
    path_den = datum_hr + stratum_hr
    datum_hr_pct = (100.0 * datum_hr / path_den) if path_den > 1e-12 else 0.0
    stratum_hr_pct = (100.0 * stratum_hr / path_den) if path_den > 1e-12 else 0.0
    online = len(seen_addr)
    net = float(node.get("networkhashps") or 0)
    first = db("SELECT MIN(first_ts) AS t FROM miners", one=True)
    first_ts = first["t"] if first and first["t"] else state.get("ts")
    share, ttf_s, nfound, expected, luck, interval, luck_found, luck_since = luck_and_ttf(
        pool_hr, net, node.get("difficulty"), first_ts, node.get("height")
    )
    # Sessions (rigs) vs. distinct payout addresses: the ticker names both. Every public
    # stratum session is one worker; an address seen only through its own gateway is one
    # worker too, since Prime cannot see behind that gateway.
    # Sessions that have not authorized an address yet are not counted (the miners table
    # skips them too), so this agrees with the rows below it.
    named = [m for m in miners if m.get("address")]
    stratum_addrs = {m.get("address") for m in named if (m.get("via") or "stratum") == "stratum"}
    workers = sum(1 for m in named if (m.get("via") or "stratum") == "stratum") + len(
        {m.get("address") for m in named if (m.get("via") or "stratum") != "stratum"} - stratum_addrs
    )
    # Daily estimate at the current target (same work units as TTF), not 144 × share.
    # 144 assumes 10-minute blocks; this chain has been running much faster than that.
    need = hashes_per_block(node.get("difficulty"))
    blocks_per_day = (86400.0 / ttf_s) if ttf_s else 0.0
    est_btc_day = blocks_per_day * SUBSIDY * (1 - POOL_FEE / 100.0)
    ths_btc_day = ((1e12 * 86400.0 / need) * SUBSIDY) if need else 0.0
    known = db("SELECT COUNT(*) AS n FROM miners", one=True)
    since = int(time.time()) - 86400
    hist = db(
        "SELECT (ts / 60) * 60 AS ts, AVG(hr_ghs) AS hr_ghs, AVG(miners) AS miners "
        "FROM pool_samples WHERE ts > ? GROUP BY (ts / 60) ORDER BY 1",
        (since,),
    )
    win = tides_window_snapshot()
    prime = prime_summary()
    explorer_n, explorer_at = blocks_found_guard_view()
    # /api/pool is polled every 10s. Full coinbase splits for ~100 blocks were ~900 KB of
    # that payload (and gzipped on every request). Found-by-Lazarus reads /api/payouts.
    prime_pub = {k: v for k, v in prime.items() if k != "blocks"}
    nblocks = int(win["window_multiple"] or 8)
    fill = win["window_fill_percent"]
    datum_fee = prime["fee_bps"] / 100.0 if prime.get("reachable") else POOL_FEE
    stratum_fee = prime["stratum_fee_bps"] / 100.0 if prime.get("reachable") else STRATUM_FEE
    rebate_pct = (prime.get("datum_rebate_bps") or 0) / 100.0
    uplift_pct = float(prime.get("datum_uplift_percent") or 0)
    if datum_fee == 0 and stratum_fee == 0:
        fee_clause = "100%, no fee"
    elif datum_fee == stratum_fee:
        fee_clause = f"{100-datum_fee:g}% to miners, {datum_fee:g}% fee"
    else:
        fee_clause = f"{datum_fee:g}% fee through your own DATUM gateway, {stratum_fee:g}% on the public stratum"
        fee_clause = _append_stratum_grace(fee_clause, stratum_fee, prime)
    payout = (
        f"A found block pays the TIDES window in its coinbase ({fee_clause}): "
        f"{nblocks} network-blocks of accepted work, currently {fill:.0f}% full. "
        f"Hashrate is not your cut — a new rig starts near 0% and ramps as its work enters and older work ages out."
    )
    datum_gateways, datum_gateway_count = _datum_gateway_slices(prime.get("gateways") or [], datum_hr)
    return {
        "name": "Lazarus",
        "tagline": "Proverbs 11:1",
        "fee_percent": POOL_FEE,
        "fees": {
            "datum_percent": datum_fee,
            "stratum_percent": stratum_fee,
            # Of the stratum fee, this many points are credited to DATUM miners' balances on
            # every found block (pro rata by DATUM work) and paid with their next output that
            # clears the floor; the pool keeps stratum_percent − this.
            "datum_rebate_percent": rebate_pct,
            "solo_rebate_percent": (prime.get("solo_rebate_bps") or 0) / 100.0,
            "rebate_owed_btc": (prime.get("rebate_owed_sats") or 0) / 1e8,
            "sample_rebate_btc": (prime.get("sample_rebate_sats") or 0) / 1e8,
            # What the pot means to a DATUM miner: percent above its proportional share that
            # DATUM work earns right now (rebate × stratum work ÷ DATUM work in the window).
            "datum_uplift_percent": uplift_pct,
            "datum_work_percent": float(prime.get("datum_work_percent") or 0),
            "stratum_work_percent": float(prime.get("stratum_work_percent") or 0),
            "datum_miners": int(prime.get("datum_miners") or 0),
            "note": (
                "The fee is taken per miner from that miner's window share, by the path the work arrived on. Switching paths keeps the accepted work."
                + (
                    " The public stratum is a donation, validation and fallback endpoint"
                    + _append_stratum_grace("", stratum_fee, prime)
                    + "."
                    if _opt_int(prime.get("stratum_grace_hours")) is not None
                    and isinstance(prime.get("stratum_grace_fee_bps"), (int, float))
                    and not isinstance(prime.get("stratum_grace_fee_bps"), bool)
                    else ""
                )
                + (" " + custody_fee_sentence("en") if custody_on() else "")
            ),
            # Custody fee on make-goods for pool-only and partial coinbases (percent 0: off).
            "custody": custody_view(),
        },
        "stratum": f"stratum+tcp://{STRATUM_HOST}:{STRATUM_PORT}",
        "stratum_asic": f"stratum+tcp://{STRATUM_HOST}:{STRATUM_PORT}",
        "host": STRATUM_HOST,
        "port": STRATUM_PORT,
        "pool_hr_ghs": pool_hr,
        # Live credited hashrate by hasher path (DATUM gateway vs public stratum). Percents
        # sum to 100 of pool_hr_ghs. Window work split is fees.datum_work_percent.
        "datum_hr_ghs": datum_hr,
        "stratum_hr_ghs": stratum_hr,
        "datum_hr_percent": datum_hr_pct,
        "stratum_hr_percent": stratum_hr_pct,
        "datum_hr_miners": datum_hr_miners,
        "stratum_hr_miners": stratum_hr_miners,
        # DATUM slice only: hashing remote gateways, percents of datum_hr_ghs.
        "datum_gateways": datum_gateways,
        "datum_gateway_count": datum_gateway_count,
        "miners_online": online,
        "workers_online": max(workers, online),
        "miners_seen": int(known["n"]) if known else online,
        "shares_accepted": pool_share_totals()[0] or (state.get("shares_acc") or 0),
        "shares_session": state.get("shares_acc") or 0,
        "shares_rejected": pool_share_totals()[1] or (state.get("shares_rej") or 0),
        "shares_note": "Accepted stays with your address whether you mine on the public stratum or through your own DATUM gateway. Window % is what the next block pays, not today's hashrate.",
        "window_shares": win["window_shares"],
        "window_work": win["window_work"],
        "window_target_work": win["window_target_work"],
        "window_fill_percent": fill,
        "window_multiple": nblocks,
        "height": node.get("height"),
        "difficulty": node.get("difficulty"),
        "network_hr_hs": net,
        "pool_share": share,
        "est_btc_day": est_btc_day,
        "ths_btc_day": ths_btc_day,
        "ths_btc_day_datum": ths_btc_day * (1 - datum_fee / 100.0),
        "ths_btc_day_stratum": ths_btc_day * (1 - stratum_fee / 100.0),
        # DATUM including the rebate credit at today's work split (0 uplift when it is off).
        "ths_btc_day_datum_bonus": ths_btc_day * (1 - datum_fee / 100.0) * (1 + uplift_pct / 100.0),
        "ttf_seconds": ttf_s,
        "block_interval_seconds": interval,
        "blocks_found": nfound,
        # The newest of them: the "block found" popup names this, not the tip, which may already be
        # the block after it by the time the scanner has recorded the find.
        "last_found_height": (db("SELECT MAX(height) AS h FROM found_blocks", one=True) or {"h": None})["h"],
        "blocks_found_explorer": explorer_n,
        "blocks_found_checked_at": explorer_at,
        "blocks_expected": expected,
        # Luck is found / expected over the span the hashrate samples cover (they are kept
        # for a week), at the difficulty in force when each hash was done.
        "luck_percent": luck,
        "luck_blocks_found": luck_found,
        "luck_since_ts": luck_since,
        "subsidy_btc": SUBSIDY,
        "finder_payout_btc": SUBSIDY * (1 - POOL_FEE / 100.0),
        "payout": payout,
        "payout_scheme": "TIDES",
        "datum": _public_datum(),
        "prime": prime_pub,
        # Network-share valve on the house stratum: over the line, new miners are relayed
        # to other BLAKE2b pools and paid there. Absent when the gateway lacks the feature.
        "overflow": overflow_doc().get("overflow"),
        "payouts_onchain": True,
        "explorer": EXPLORER,
        "updated": state.get("ts") or int(time.time()),
        "history": [
            {
                "ts": int(r["ts"]),
                "hr_ghs": round(float(r["hr_ghs"] or 0), 3),
                "miners": int(round(float(r["miners"] or 0))),
            }
            for r in (hist or [])
        ],
    }


def count_miners(rows):
    """Miners in a list of online rows: a stratum session each, and a DATUM address once however
    many workers its gateway names (its prime_worker rows)."""
    return sum(1 for m in rows if not m.get("prime_worker")) + len(
        {m.get("address") for m in rows if m.get("prime_worker") and m.get("address")}
    )


def rollup_online_by_address(online):
    """One row per address on the miners list; detail page keeps all sessions."""
    order = []
    by = {}
    # A DATUM gateway is one miner on the list, however many workers it names: its worker rows
    # (prime_worker) are folded into one entry per address and count once. The workers are on
    # the miner's own page (/api/miner keeps every row).
    stratum_addrs = {m.get("address") for m in online or [] if m.get("address") and not m.get("prime_worker")}
    prime_seen = set()
    for m in online or []:
        addr = m.get("address") or ""
        if not addr:
            continue
        extra_worker_row = False
        if m.get("prime_worker"):
            m = dict(m)
            m["worker"] = (m.get("gateway_name") or "gateway") if addr in stratum_addrs else "window"
            extra_worker_row = addr in prime_seen
            prime_seen.add(addr)
        if addr not in by:
            by[addr] = dict(m)
            by[addr]["sessions"] = 1
            order.append(addr)
            continue
        cur = by[addr]
        if _hasher_path(cur) != _hasher_path(m):
            cur["via"] = "both"
        if not extra_worker_row:
            cur["sessions"] = int(cur.get("sessions") or 1) + 1
        cur["diff_acc"] = int(cur.get("diff_acc") or 0) + int(m.get("diff_acc") or 0)
        cur["shares_acc"] = int(cur.get("shares_acc") or 0) + int(m.get("shares_acc") or 0)
        cur["shares_session"] = int(cur.get("shares_session") or 0) + int(m.get("shares_session") or 0)
        cur["shares_lifetime"] = int(cur.get("shares_lifetime") or 0) + int(m.get("shares_lifetime") or 0)
        cur["firmware_hr_ghs"] = float(cur.get("firmware_hr_ghs") or 0) + float(m.get("firmware_hr_ghs") or m.get("hr_ghs") or 0)
        gwh = float((state.get("gateway_hr") or {}).get(addr) or 0)
        phr = float(cur.get("credited_hr_ghs") or 0)
        cur["hr_ghs"] = phr if phr > 1e-6 else (gwh if gwh > 1e-6 else cur["firmware_hr_ghs"])
        cur["credited_hr_ghs"] = phr
        cur["gateway_hr_ghs"] = gwh
        # 0 means "just now" and must survive the merge; only None is missing.
        merged_age = min(_share_age_s(cur.get("last_share_s")), _share_age_s(m.get("last_share_s")))
        if merged_age < 1e9:
            cur["last_share_s"] = merged_age
        if (m.get("host") or "") and (cur.get("host") or "") != (m.get("host") or ""):
            cur["host"] = f"{cur.get('host') or ''}+{m.get('host')}"[:120]
    out = []
    for addr in order:
        rec = by[addr]
        if int(rec.get("sessions") or 1) > 1 and not rec.get("worker"):
            rec["worker"] = f"{rec['sessions']} sessions"
        if rec.get("prime_worker") and rec.get("via") == "prime":
            # Worker rows count from when their gateway session began. The address's figure
            # was its window work before there were worker rows, and is never less than it.
            floor = int(rec.get("window_work") or 0)
            for k in ("shares_lifetime", "shares_acc", "diff_acc"):
                rec[k] = max(int(rec.get(k) or 0), floor)
        out.append(rec)
    return out


def address_found_blocks(address, fb_rows):
    """On-chain blocks this address found.

    The finder is the gateway or stratum worker primed recorded (a DATUM gateway
    finds blocks under its pool address), not the first coinbase output. None
    when primed's block log cannot be read: an empty list would look like this
    address found nothing.
    """
    if not address:
        return []
    sig, latest = _block_log_latest()
    if sig is None:
        return None
    key = _addr_key(address)
    onchain = {}
    for fb in fb_rows or []:
        hsh = fb["hash"]
        if hsh:
            onchain[hsh] = fb
    rows = []
    for hsh, rec in latest.items():
        if _addr_key(rec.get("finder")) != key:
            continue
        kind = str(rec.get("kind") or "")
        if kind.lower().startswith("orphan"):
            continue
        fb = onchain.get(hsh)
        if fb is None:
            continue
        reward = fb["reward_btc"] if "reward_btc" in fb.keys() else None
        if reward is None:
            cv = rec.get("coinbase_value")
            if isinstance(cv, (int, float)) and not isinstance(cv, bool):
                reward = int(cv) / 1e8
        height = fb["height"] if fb["height"] is not None else rec.get("height")
        ts = int(fb["ts"] or 0) or int(rec.get("ts") or 0)
        rows.append(
            {
                "height": int(height) if height is not None else None,
                "hash": hsh,
                "ts": ts,
                "reward_btc": round(float(reward), 8) if reward is not None else None,
                "kind": kind,
            }
        )
    rows.sort(key=lambda r: -(r["height"] or 0))
    return rows


# `/api/miner/<addr>` returns the newest PAYOUTS_PAGE coinbase outputs by default. A miner on
# the 45-day maturity has far more than that waiting, so `payouts_offset` / `payouts_limit`
# page back through the rest (XBT-143).
PAYOUTS_PAGE = 50
PAYOUTS_PAGE_MAX = 200


def payouts_page_args(query):
    """(offset, limit) from a query string; anything unusable falls back to the first page."""
    q = parse_qs(query or "")

    def num(key, default, lo, hi):
        try:
            return max(lo, min(hi, int((q.get(key) or [default])[0])))
        except (TypeError, ValueError):
            return default

    return num("payouts_offset", 0, 0, 10_000_000), num("payouts_limit", PAYOUTS_PAGE, 1, PAYOUTS_PAGE_MAX)


def miner_payload(address, payouts_offset=0, payouts_limit=PAYOUTS_PAGE):
    recs = [m for m in online_miners() if m["address"] == address]
    # One sample row per worker per scrape: the address's rate at a scrape is the SUM over
    # its workers; the minute bucket then averages the scrapes that fell in it. (A plain
    # AVG(hr_ghs) here would read as the average worker, not the address.)
    hist = db(
        "SELECT (ts / 60) * 60 AS ts, AVG(tot) AS hr FROM "
        "(SELECT ts, SUM(hr_ghs) AS tot FROM samples WHERE address=? AND ts > ? GROUP BY ts) "
        "GROUP BY (ts / 60) ORDER BY 1",
        (address, int(time.time()) - 86400),
    )
    stored = db("SELECT * FROM miners WHERE address=?", (address,), one=True)
    pinfo = prime_info_for(address) if address else {}
    _led_by, _ = _ledger_hashrate()
    credited = float(_led_by.get(address) or 0.0) or float(pinfo.get("hr_ghs") or 0)
    gwh = float((state.get("gateway_hr") or {}).get(address) or 0)
    firmware = sum(float(m.get("firmware_hr_ghs") or m.get("hr_ghs") or 0) for m in recs)
    # Prefer gateway accepted-diff rate (all stratum sessions); Prime window_work
    # under-counts once the TIDES window is full and trim lands in the same poll.
    hr = credited if credited > 1e-6 else (gwh if gwh > 1e-6 else firmware)
    node = node_info()
    net_hs = float(node.get("networkhashps") or 0)
    net_ghs = net_hs / 1e9
    share = (hr / net_ghs) if net_ghs else 0
    miner_need = hashes_per_block(node.get("difficulty"))
    miner_hs = float(hr or 0) * 1e9
    # Billed at the rate for the path this address's window work is on (public stratum vs
    # own gateway), not a single rate for everyone. primed charges each unit of work at its
    # own path's rate, so window work that arrived both ways is billed at the blend, not at
    # whichever path happens to hold the majority.
    _pm_fee = state.get("prime_meta") or {}
    _g_bps = _pm_fee.get("stratum_grace_fee_bps")
    _grace_fee = (_g_bps / 100.0) if isinstance(_g_bps, (int, float)) and not isinstance(_g_bps, bool) else None
    _path_guess = pinfo.get("fee_path") or ("stratum" if any((m.get("via") or "stratum") == "stratum" for m in recs) else "datum")
    _pinfo_fee = dict(pinfo)
    _pinfo_fee["fee_path"] = _path_guess
    _fee_view = _miner_stratum_fees(
        _pinfo_fee,
        _fee_percent_for_path("datum"),
        _fee_percent_for_path("stratum"),
        _grace_fee,
        time.time(),
    )
    path_fee = _fee_view["est_fee_percent"]
    gross_day = ((miner_hs * 86400.0 / miner_need) * SUBSIDY) if miner_need and miner_hs else 0.0
    est = gross_day * (1 - path_fee / 100.0)
    # The DATUM case for this address, at today's window split: 0% fee plus the rebate
    # uplift. For a stratum miner this is what switching gains; for a DATUM miner it is the
    # bonus already accruing. Zero when the rebate is off.
    _pm = state.get("prime_meta") or {}
    uplift_pct = float(_pm.get("datum_uplift_percent") or 0)
    datum_fee_pct = _fee_percent_for_path("datum")
    est_datum_day = gross_day * (1 - datum_fee_pct / 100.0) * (1 + uplift_pct / 100.0)
    est_bonus_day = gross_day * (1 - datum_fee_pct / 100.0) * (uplift_pct / 100.0)
    # Same denominator as the headline hashrate (Prime's pool_ghs), so "% of pool"
    # agrees with the ticker instead of a second sum over online sessions.
    pool_hr = 0.0
    _seen = set()
    for m in online_miners():
        a = m.get("address") or ""
        if a in _seen:
            continue
        _seen.add(a)
        g = float((state.get("gateway_hr") or {}).get(a) or 0)
        c = float(m.get("credited_hr_ghs") or 0)
        pool_hr += c if c > 1e-6 else (g if g > 1e-6 else float(m.get("hr_ghs") or 0))
    _lby2, _lpool2 = _ledger_hashrate()
    if _lpool2 > 1e-9:
        pool_hr = _lpool2
    pool_hr = pool_hr or 1e-9
    contrib = min(1.0, hr / pool_hr) if pool_hr else 0
    tip = rpc("getblockcount") or 0
    # Every block the pool has found: Paid / Immature are lifetime totals. The list
    # itself is trimmed to the most recent 50 below.
    fb_rows = db("SELECT height, hash, ts, reward_btc FROM found_blocks ORDER BY height DESC") or []
    payouts = []
    paid_btc = 0.0
    immature_btc = 0.0
    used_chain = False
    splits_unreadable = False
    for fb in fb_rows:
        splits = coinbase_splits(fb["hash"])
        if splits is None:
            used_chain = False
            payouts = None
            splits_unreadable = True
            break
        used_chain = True
        amt = miner_coinbase_btc(address, fb["hash"], splits)
        if amt <= 0:
            continue
        reward_split = sum(splits.values()) or 1.0
        st = payout_status_for_height(fb["height"], tip)
        confs = max(0, int(tip) - int(fb["height"]) + 1) if tip and fb["height"] else 0
        payouts.append(
            {
                "height": fb["height"],
                "hash": fb["hash"],
                "ts": fb["ts"],
                "miner_btc": amt,
                "share": amt / reward_split,
                "work": 0,
                "status": st,
                "round_status": st,
                # Confirmations count the block itself; see `maturity_confs`.
                "confirmations": confs,
                "maturity_confs": maturity_confs(fb["height"]) if fb["height"] else MATURITY_CONFS,
                # Spendable once the chain reaches `mature_height` (status flips to paid then).
                "blocks_to_mature": max(0, mature_height(fb["height"]) - int(tip)) if tip and fb["height"] else MATURITY_CONFS,
            }
        )
        if st == "immature":
            immature_btc += amt
        else:
            paid_btc += amt
    immature_blocks = sum(1 for p in (payouts or []) if p.get("status") == "immature")
    payouts_total = None
    if used_chain and payouts is not None:
        payouts_total = len(payouts)
        payouts = payouts[payouts_offset:payouts_offset + payouts_limit]
    if not used_chain:
        payouts = db(
            "SELECT r.height, r.hash, r.closed_ts AS ts, p.amount_btc AS miner_btc, p.share, p.work, p.status, r.status AS round_status "
            "FROM round_payouts p JOIN rounds r ON r.id=p.round_id WHERE p.address=? ORDER BY r.height DESC LIMIT ? OFFSET ?",
            (address, payouts_limit, payouts_offset),
        )
        counted = db("SELECT COUNT(*) AS n FROM round_payouts WHERE address=?", (address,), one=True)
        payouts_total = int(counted["n"]) if counted else None
        earned = db(
            "SELECT COALESCE(SUM(amount_btc),0) AS s FROM round_payouts WHERE address=? AND status IN ('paid','unpaid')",
            (address,),
            one=True,
        )
        immature = db(
            "SELECT COALESCE(SUM(amount_btc),0) AS s FROM round_payouts WHERE address=? AND status='immature'",
            (address,),
            one=True,
        )
        paid_btc = float(earned["s"]) if earned else 0
        immature_btc = float(immature["s"]) if immature else 0
        payouts = [dict(r) for r in (payouts or [])]
        immature_blocks = sum(1 for p in payouts if p.get("status") == "immature")
        for p in payouts:
            confs = max(0, int(tip) - int(p["height"]) + 1) if tip and p.get("height") else 0
            p["confirmations"] = confs
            p["maturity_confs"] = maturity_confs(p["height"]) if p.get("height") else MATURITY_CONFS
            p["blocks_to_mature"] = max(0, mature_height(p["height"]) - int(tip)) if tip and p.get("height") else MATURITY_CONFS
    # Average hashrate over the last hour / day from the per-minute samples, so the
    # miner page can show a steadier figure than the instantaneous one.
    now_ts = int(time.time())
    _h1 = [float(r["hr"] or 0) for r in (hist or []) if int(r["ts"]) > now_ts - 3600]
    _h24 = [float(r["hr"] or 0) for r in (hist or [])]
    hr_1h = (sum(_h1) / len(_h1)) if _h1 else hr
    hr_24h = (sum(_h24) / len(_h24)) if _h24 else hr
    rw = db("SELECT work FROM round_work WHERE address=?", (address,), one=True)
    tw = db("SELECT COALESCE(SUM(work),0) AS s FROM round_work", one=True)
    my_work = float(rw["work"]) if rw else 0.0
    tot_work = float(tw["s"]) if tw else 0.0
    round_share = (my_work / tot_work) if tot_work else 0.0
    ttf_s = (miner_need / miner_hs) if miner_need and miner_hs else None
    known = bool(stored or recs)
    life_a, life_r, sess_stored = address_share_totals(address) if address else (0, 0, 0)
    sess_live = sum(int(m.get("shares_session") or 0) for m in recs if (m.get("via") or "stratum") not in ("gateway", "prime")) if recs else 0
    if pinfo.get("window_percent"):
        round_share = float(pinfo["window_percent"]) / 100.0
    vias = {m.get("via") for m in recs if m.get("via")}
    if "stratum" in vias and ("gateway" in vias or "prime" in vias):
        via = "both"
    elif ("gateway" in vias or "prime" in vias) and "stratum" not in vias:
        via = "prime"
    elif recs:
        via = "stratum" if "stratum" in vias else (next(iter(vias)) if vias else "stratum")
    elif pinfo.get("window_work"):
        via = "prime"
        recs = [{
            "address": address, "worker": "window", "hr_ghs": float(pinfo.get("hr_ghs") or 0),
            "shares_acc": life_a or int(pinfo.get("window_work") or 0),
            "shares_session": 0, "shares_lifetime": life_a or int(pinfo.get("window_work") or 0),
            "shares_rej": life_r,
            "vdiff": 0, "diff_acc": int(pinfo.get("window_work") or 0),
            "last_share_s": _share_age_s(pinfo.get("last_share_s"), missing=0.0),
            "ua": "Prime window", "via": "prime",
            "window_work": pinfo.get("window_work") or 0, "window_percent": pinfo.get("window_percent") or 0,
            "window_shares": int(pinfo.get("window_shares") or pinfo.get("credits") or 0),
        }]
    else:
        via = ""
    solo = _solo_for(address)
    if solo:
        shs = float(solo.get("hashrate_ghs") or 0) * 1e9
        solo["ttf_seconds"] = (miner_need / shs) if miner_need and shs else None
    # Sessions the gateway is relaying to another pool under this address. Not ours to
    # credit, but the miner looking itself up here deserves to see where its work went.
    relayed = [p for p in overflow_doc().get("proxied") or [] if _addr_key(p.get("address")) == _addr_key(address)]
    known = bool(stored or recs or pinfo.get("window_work") or life_a or solo or relayed)
    last_s = min((_share_age_s(m.get("last_share_s")) for m in recs), default=1e9)
    if pinfo.get("last_share_s") is not None:
        last_s = min(last_s, _share_age_s(pinfo.get("last_share_s"), missing=0.0))
    is_online = (credited > 1e-6 and last_s < 180) or any(
        float(m.get("hr_ghs") or 0) > 1e-6 and _share_age_s(m.get("last_share_s"), missing=0.0) < 180
        for m in recs
        if (m.get("via") or "") in ("stratum", "both", "prime", "gateway")
    ) or bool(solo and float(solo.get("hashrate_ghs") or 0) > 1e-6)
    best = float(stored["best_hr_ghs"] if stored and stored["best_hr_ghs"] is not None else (hr or 0))
    if best >= _PRIME_HR_CAP_GHS:
        best = hr
    win = tides_window_snapshot()
    # What partial and pool-only blocks still owe this address, and where each payment
    # stands. A payee those coinbases dropped had its carry cleared into the debt, so
    # without these rows the balance looked wiped; with them every satoshi has a row.
    makegoods = makegood_rows_for(address, tip) if address else []
    mg_pending = [r for r in makegoods if r["status"] in MAKEGOOD_PENDING]
    known = known or bool(makegoods)
    # Null, never zero, when the coinbases could not be read: the page says "unavailable".
    earned_24h = None if splits_unreadable or not address else earned_window(address, fb_rows, makegoods)
    mg_counted = [r for r in makegoods if r["status"] in MAKEGOOD_EARNED]
    gw_outdated, gw_reason, custody_recent = gateway_outdated_for(address, makegoods) if address else (False, "", False)
    custody = custody_view()
    found_here = address_found_blocks(address, fb_rows)
    out = {
        "address": address if known else "",
        "known": known,
        "online": bool(is_online),
        "workers": recs,
        "hr_ghs": hr,
        "shares_acc": life_a or int(pinfo.get("window_work") or 0),
        "shares_lifetime": life_a or int(pinfo.get("window_work") or 0),
        "shares_session": sess_live,
        "shares_rej": life_r,
        "via": via,
        "window_work": int(pinfo.get("window_work") or 0),
        "window_percent": float(pinfo.get("window_percent") or 0),
        "window_sats": int(pinfo.get("window_sats") or 0),
        "window_shares": int(pinfo.get("window_shares") or pinfo.get("credits") or 0),
        "diff_acc": (
            (int(pinfo.get("window_work") or 0) if recs and recs[0].get("prime_worker") else 0)
            or (recs[0].get("diff_acc", 0) if recs else 0)
            or (stored["diff_acc"] if stored and "diff_acc" in stored.keys() else 0)
        ),
        # A DATUM gateway is hashing for this address and sends no worker name with it, so
        # the Workers tab has one row for the gateway and says how to get a row per machine.
        "worker_names_missing": any(m.get("worker_names_missing") for m in recs),
        "first_seen": stored["first_ts"] if stored else None,
        "last_seen": stored["last_ts"] if stored else None,
        "best_hr_ghs": best if stored or recs else hr,
        "pool_contribution": contrib,
        "hashrate_pool_percent": contrib * 100.0,
        "est_btc_day": est,
        "est_btc_week": est * 7,
        "ttf_seconds": ttf_s,
        # The exact output primed would put in the next coinbase for this address. When
        # Prime knows the address at all, this is its figure even if that is zero (under
        # the payout floor: the earnings then accrue as carry instead of being paid). The
        # proportional estimate is only for an address Prime has not seen.
        "block_payout_btc": (int(pinfo.get("window_sats") or 0) / 1e8) if pinfo else SUBSIDY * (1 - path_fee / 100.0) * round_share,
        "next_block_exact": bool(pinfo),
        # Earned in earlier blocks, not yet placed; paid on top of the next output that
        # clears the floor. Zero once it has been paid.
        "carry_btc": int(pinfo.get("carry_sats") or 0) / 1e8,
        # Optional tip: what this address gives the pool per block right now, already off
        # block_payout_btc, and that as a percentage of what its window share earns.
        "tip_btc_block": int(pinfo.get("tip_sats") or 0) / 1e8,
        "tip_percent": _tip_percent(pinfo),
        # DATUM rebate the next found block credits to this address's balance (0 for stratum
        # work, or when the rebate is off). Not inside block_payout_btc.
        "rebate_btc": int(pinfo.get("rebate_sats") or 0) / 1e8,
        # This hashrate through a DATUM gateway at today's split: 0% fee plus the rebate
        # uplift. `est_bonus_btc_day` is the uplift alone; `datum_uplift_percent` is the pool-wide
        # percent above proportional share that DATUM work earns right now.
        "est_datum_btc_day": est_datum_day,
        "est_bonus_btc_day": est_bonus_day,
        "datum_uplift_percent": uplift_pct,
        "datum_rebate_percent": int(_pm.get("datum_rebate_bps") or 0) / 100.0,
        "min_payout_btc": int(((state.get("prime_meta") or {}).get("pool") or {}).get("min_payout") or 0) / 1e8,
        "fee_path": pinfo.get("fee_path") or _path_guess,
        "fee_percent_path": _fee_view["fee_percent_path"],
        "est_fee_percent": _fee_view["est_fee_percent"],
        "in_stratum_grace": _fee_view["in_stratum_grace"],
        "stratum_grace_until": _fee_view["stratum_grace_until"],
        "grace_fee_percent": _fee_view["grace_fee_percent"],
        "gateway_name": "",
        "paid_btc": paid_btc,
        "unpaid_btc": 0.0,
        "immature_btc": immature_btc,
        "immature_blocks": immature_blocks,
        # Make-goods: the split a partial or pool-only coinbase owed this address but did
        # not place, paid later from the pool's reserved output. `makegoods` is the full
        # ledger; the totals are the pending (owed, queued or broadcast) and paid sums.
        # Each row's `sats` is the gross the coinbase left unpaid; `custody_fee_sats` is what the
        # make-good keeps as the custody fee and `net_sats` what it pays. The totals are net.
        "makegoods": makegoods,
        "makegood_pending_btc": sum(r["net_sats"] for r in mg_pending) / 1e8,
        "makegood_pending_blocks": len(mg_pending),
        "makegood_next_payable_at": min((r["payable_at"] for r in mg_pending), default=0),
        # Knots #419 / 29.4.3: a pending make-good on a block from the long-maturity window on
        # pays 6,480 or 25,920 blocks after its block, not 100; the page explains that next to it.
        "makegood_long_maturity": any(int(r.get("height") or 0) >= LONG_MATURITY_START for r in mg_pending),
        "long_maturity_start": LONG_MATURITY_START,
        "long_maturity_release": LONG_MATURITY_RELEASE,
        "rolling_maturity_start": ROLLING_MATURITY_START,
        "rolling_maturity_confs": ROLLING_MATURITY_CONFS,
        "makegood_paid_btc": sum(r["net_sats"] for r in makegoods if r["status"] == "paid") / 1e8,
        "makegood_failed_blocks": sum(1 for r in makegoods if r["status"] == "failed"),
        # Custody fee on this address's pending and paid make-goods, and the fee's settings
        # (percent 0 when it is off). The page warns from these and `gateway_outdated`.
        "makegood_custody_fee_sats": sum(r["custody_fee_sats"] for r in mg_counted),
        "custody_fee_percent": custody["percent"],
        "custody_from_height": custody["from_height"],
        "custody_fee_recent": custody_recent,
        # True while this address mines through a gateway on an out-of-date DATUM build (one that
        # found a partial or pool-only block in the last 30 days, or sends pool-only work).
        "gateway_outdated": gw_outdated,
        "gateway_outdated_reason": gw_reason,
        # Coinbase outputs and make-goods from blocks found in the last 24 hours, in sats.
        # Earned, not spendable: see `maturity_confs` and each make-good's `payable_at`.
        "earned_24h": earned_24h,
        "tip_height": int(tip or 0),
        "maturity_confs": current_maturity_confs(tip),
        "hr_1h_ghs": hr_1h,
        "hr_24h_ghs": hr_24h,
        "round_work": my_work,
        "round_share": round_share,
        "window_multiple": win["window_multiple"],
        "window_fill_percent": win["window_fill_percent"],
        "blocks_found": [dict(r) for r in (payouts or [])],
        # `blocks_found` is one page of this many rows, newest first; see payouts_page_args.
        "payouts_total": payouts_total,
        "payouts_offset": payouts_offset,
        "payouts_limit": payouts_limit,
        # Blocks this address found (its gateway or its miners), on chain. None when
        # primed's log could not be read; [] is a real zero. Not the coinbase outputs
        # in `blocks_found`.
        "blocks": found_here,
        "blocks_onchain": None if found_here is None else len(found_here),
        "fee_percent": POOL_FEE,
        # Solo is a separate book: none of it is in `window_work` above, and none of it is
        # owed. Present so one address that mines both ways sees both on one page.
        "solo": solo,
        "relayed": relayed,
        "overflow": overflow_doc().get("overflow"),
        "history": [{"ts": int(r["ts"]), "hr_ghs": round(float(r["hr"] or 0), 3)} for r in (hist or [])],
    }
    names = gateway_names_by_address()
    stamp_gateway_names([out], names)
    stamp_gateway_names(out.get("workers") or [], names)
    return out


def _solo_for(address):
    """This address's solo standing, or None if it has never mined solo here."""
    try:
        doc = cached("solo", 3.0, solo_payload)
    except Exception:
        return None
    me = _solo_row_for(doc["miners"], address)
    key = _addr_key(address)
    blocks = [b for b in doc["blocks"] if _addr_key(b.get("finder")) == key]
    if not me and not blocks:
        return None
    row = dict(me or _solo_row(address))
    row["blocks_onchain"] = len(blocks)
    row["blocks_list"] = blocks
    return row


class PoolHTTPServer(ThreadingHTTPServer):
    # Default backlog is 5; a few open dashboards each open several API calls at once, and
    # the proxy in front holds a pool of connections open. When this queue overflows the
    # kernel leaves the proxy's SYNs unanswered and it reports 502.
    request_queue_size = 512
    daemon_threads = True

    def server_bind(self):
        """SO_REUSEPORT: several workers listen on one port and the kernel deals new
        connections out between them.

        The proxy sends every request to a single port, so one process was carrying the
        whole dashboard while its siblings on the other ports sat idle. Sharing the port
        needs no proxy-side change. Every listener on the port must set this, so an old
        instance has to exit before a new one binds -- which is the order the ensure
        script already uses."""
        with contextlib.suppress(OSError, AttributeError):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        super().server_bind()


def _collapse_found_payouts(rows):
    """One object per block. Per-output lists are served from `/api/found/<hash>` when a
    row is expanded — putting them in /api/payouts was ~7 MB JSON and froze the public page."""
    order = []
    by = {}
    for row in rows or []:
        key = row.get("hash") or row.get("height")
        if key not in by:
            order.append(key)
            by[key] = {
                "height": row.get("height"),
                "hash": row.get("hash"),
                "ts": row.get("ts"),
                "status": row.get("status"),
                "kind": row.get("kind") or "",
                "block_status": row.get("block_status") or "",
                "owed_sats": row.get("owed_sats") or 0,
                "owed_txid": row.get("owed_txid") or "",
                "owed_resolved": bool(row.get("owed_resolved")),
                "owed_status": row.get("owed_status") or "",
                "owed_payable_at": row.get("owed_payable_at") or 0,
                "found_by": row.get("found_by") or "",
                "gateway": row.get("gateway") or "",
                "reward_btc": row.get("reward_btc"),
                "confirmations": row.get("confirmations") or 0,
                "miner_btc": 0.0,
                "pool_btc": 0.0,
                "outputs": [],
            }
        b = by[key]
        to = row.get("to") or "miner"
        amt = float(row.get("miner_btc") or 0)
        b["outputs"].append(
            {
                "address": row.get("finder") or "",
                "btc": amt,
                "share": row.get("share") or 0,
                "to": to,
            }
        )
        if to == "pool":
            b["pool_btc"] += amt
        else:
            b["miner_btc"] += amt
    public = []
    for k in order:
        b = by[k]
        pub = dict(b)
        pub["output_count"] = len(b["outputs"])
        pub.pop("outputs", None)
        public.append(pub)
    return public


def _public_prime_blocks(blocks):
    """Keep splits only for blocks not yet in chain (pending/orphan). In-chain splits
    already live on the collapsed payouts.outputs list."""
    slim = []
    for b in blocks or []:
        d = dict(b)
        if str(d.get("status") or "") == "in chain":
            d["split"] = []
        slim.append(d)
    return slim


def rollup_pool_hourly(now):
    """Fold pool_samples into pool_hourly. Every hour that still has samples is rewritten, so the
    first run backfills the whole retained week and later runs only really change the last hour.
    The hour in progress is left out until it is complete."""
    this_hour = (int(now) // 3600) * 3600
    last = db("SELECT MAX(ts) AS t FROM pool_hourly", one=True)
    since = int(last["t"] or 0) if last else 0
    db(
        "INSERT OR REPLACE INTO pool_hourly(ts,hr_ghs,miners,n) "
        "SELECT (ts / 3600) * 3600, AVG(hr_ghs), AVG(miners), COUNT(*) FROM pool_samples "
        "WHERE ts >= ? AND ts < ? GROUP BY (ts / 3600)",
        (since, this_hour),
        write=True,
    )


# Chart ranges: how far back, and the bucket each point averages over. Buckets are sized so every
# range comes back as a few hundred points whatever its span.
_HISTORY_RANGES = {
    "1h": (3600, 30),
    "6h": (6 * 3600, 120),
    "24h": (86400, 300),
    "3d": (3 * 86400, 900),
    "7d": (7 * 86400, 1800),
    "30d": (30 * 86400, 4 * 3600),
    "all": (0, 12 * 3600),
}


def history_payload(rng):
    """Pool hashrate over a range, with every block the pool found inside it.

    Ranges up to a week read the ten-second samples; longer ones read the hourly rollup and
    finish with the samples newer than its last hour, so the right-hand edge is always live.
    """
    span, step = _HISTORY_RANGES[rng]
    now = int(time.time())
    since = (now - span) if span else 0
    if span and span <= 7 * 86400:
        rows = db(
            "SELECT (ts / ?) * ? AS t, AVG(hr_ghs) AS hr, AVG(miners) AS m FROM pool_samples "
            "WHERE ts > ? GROUP BY (ts / ?) ORDER BY 1",
            (step, step, since, step),
        )
    else:
        rows = db(
            "SELECT (ts / ?) * ? AS t, AVG(hr) AS hr, AVG(m) AS m FROM ("
            "  SELECT ts, hr_ghs AS hr, miners AS m FROM pool_hourly WHERE ts > ?"
            "  UNION ALL"
            "  SELECT ts, hr_ghs, miners FROM pool_samples"
            "  WHERE ts > ? AND ts >= COALESCE((SELECT MAX(ts) + 3600 FROM pool_hourly), 0)"
            ") GROUP BY (ts / ?) ORDER BY 1",
            (step, step, since, since, step),
        )
    points = [[int(r["t"]), round(float(r["hr"] or 0), 3), int(round(float(r["m"] or 0)))] for r in (rows or [])]
    first_ts = points[0][0] if points else since
    # Blocks are never pruned, but a marker left of the first hashrate point has nothing to sit on.
    fbs = db(
        "SELECT height, hash, ts, reward_btc FROM found_blocks WHERE ts >= ? ORDER BY height",
        (max(since, first_ts),),
    )
    prime_blocks = {b.get("hash"): b for b in (prime_summary().get("blocks") or []) if b.get("hash")}
    blocks = []
    for fb in fbs or []:
        pb = prime_blocks.get(fb["hash"]) or {}
        blocks.append(
            {
                "height": int(fb["height"]),
                "hash": fb["hash"],
                "ts": int(fb["ts"] or 0),
                "reward_btc": round(float(fb["reward_btc"] or 0), 8),
                "kind": pb.get("kind") or "",
                "gateway": pb.get("gateway") or "",
                "status": pb.get("status") or "",
            }
        )
    return {
        "range": rng,
        "since": since,
        "until": now,
        "step_s": step,
        "points": points,
        "blocks": blocks,
        "ranges": list(_HISTORY_RANGES),
    }


# Public origin for canonical / sitemap / OG. Override in config.json if the UI is mirrored.
_PUBLIC_SITE = str(CONF.get("public_url") or "https://pool.lazarus-xbt.xyz").rstrip("/")
_SEO_PAGES = {
    "/": {
        "en": {
            "title": "Lazarus Pool (XBT) — Bitcoin mining pool for Sia ASICs",
            "description": "Lazarus Pool mines Bitcoin. XBT and BTCB2 are the tickers. Point a Siacoin ASIC here and get paid in the block itself.",
            "scroll": "",
        },
        "zh": {
            "title": "Lazarus Pool — 用 Siacoin BLAKE2b 矿机挖比特币（XBT / BTCB2）的矿池",
            "description": (
                "用任何能挖 Siacoin 的 BLAKE2b ASIC 挖比特币（XBT / BTCB2）——金贝 SC、iBeLink BM-S3、蚂蚁 A3。"
                "本矿池是比特币 BLAKE2b 主网上第一家用 TIDES 拆分 coinbase 支付的矿池。"
            ),
            "scroll": "",
        },
    },
    "/hardware": {
        "en": {
            "title": "BLAKE2b Miners That Mine XBT (BTCB2) | Lazarus Pool",
            "description": "Every Sia-family ASIC can mine Bitcoin on BLAKE2b: Goldshell SC Lite, SC Box II, SC5 Pro, iBeLink BM-S3, Antminer A3. Live earnings per machine.",
            "scroll": "hardware",
        },
        "zh": {
            "title": "能挖 Siacoin 的 ASIC 都能挖比特币 XBT（BTCB2）— Lazarus Pool",
            "description": "能挖 Siacoin 的 BLAKE2b 矿机都能在 Lazarus Pool 挖比特币 XBT。金贝 SC、iBeLink BM-S3、蚂蚁 A3，含价格与日收益估算。",
            "scroll": "hardware",
        },
    },
    "/rentals": {
        "en": {
            "title": "Rent BLAKE2b Hashrate for Your Own Node | Lazarus Pool",
            "description": "Rent a BLAKE2b ASIC on RouteHash and point it at your own DATUM gateway. See the cost against estimated XBT per day on Lazarus. Lazarus is not the rental desk.",
            "scroll": "rentals",
        },
        "zh": {
            "title": "租 BLAKE2b 算力，指向你自己的节点 — Lazarus Pool",
            "description": "在 RouteHash 租一台 BLAKE2b 矿机，指向你自己的 DATUM 网关。租金对照在 Lazarus 上预计每天能挖到的 XBT。Lazarus 不是出租方。",
            "scroll": "rentals",
        },
    },
    "/connect": {
        "en": {
            "title": "How to Mine Bitcoin with a Sia ASIC | Lazarus Pool",
            "description": "Set your Sia ASIC to blake2b, run a DATUM gateway beside a Bitcoin Knots node, point the miner at it with your payout address, and confirm your first share.",
            "scroll": "connect",
        },
        "zh": {
            "title": "如何用 Siacoin 矿机挖比特币 — Lazarus Pool",
            "description": "把 Siacoin 矿机设为 BLAKE2b，在 Bitcoin Knots 节点旁运行 DATUM 网关，用你的收款地址把矿机指向网关，确认第一个份额。XBT / BTCB2 为其交易代码。",
            "scroll": "connect",
        },
    },
    "/ratum": {
        "en": {
            "title": "Mine at Lazarus with a Ratum Gateway (ratum-gateway) | Lazarus Pool",
            "description": "Run iohzrd's Rust DATUM gateway against Lazarus: install, a full config for datum.lazarus-xbt.xyz:28915, Knots 29.4.3, pointing ASICs, checking it is connected, and fixes. Tested per release.",
            "scroll": "connect",
        },
        "zh": {
            "title": "用 Ratum 网关（ratum-gateway）在 Lazarus 挖矿 — Lazarus Pool",
            "description": "把 iohzrd 用 Rust 写的 DATUM 网关接入 Lazarus：安装、指向 datum.lazarus-xbt.xyz:28915 的完整配置、Knots 29.4.3、矿机设置、确认连接与故障排查。每个版本都实测。",
            "scroll": "connect",
        },
    },
    "/how": {
        "en": {
            "title": "How Lazarus Pool Pays: TIDES, Inside the Block Itself",
            "description": "Every share enters a TIDES window of eight times network difficulty, and every block pays the whole window in its coinbase. No pool balance, no withdrawal, checkable on chain.",
            "scroll": "how",
        },
        "zh": {
            "title": "TIDES 如何支付：在区块里直接付给你 — Lazarus Pool",
            "description": "每个份额进入相当于全网难度八倍的 TIDES 窗口；每个区块在 coinbase 里支付整个窗口。没有矿池余额，不用提现，链上可核对。",
            "scroll": "how",
        },
    },
    "/bip110": {
        "en": {
            "title": "BIP-110 and Bitcoin's Move to BLAKE2b (XBT) | Lazarus Pool",
            "description": "BIP-110 split off the SHA-256 fork at block 961,632 in August 2026, and Bitcoin moved to BLAKE2b at 961,640. How to mine it today with Sia-family hardware.",
            "scroll": "how",
        },
        "zh": {
            "title": "BIP-110 与比特币改用 BLAKE2b — 挖矿（XBT / BTCB2）| Lazarus Pool",
            "description": (
                "BIP-110 于 2026 年 8 月在 961,632 高度让比特币分链，比特币随后在 961,640 高度把工作量证明"
                "从 SHA-256d 换成 BLAKE2b。在 Lazarus Pool 用 Siacoin 矿机挖比特币（XBT / BTCB2）："
                "TIDES、DATUM，并在 coinbase 内直接支付。"
            ),
            "scroll": "how",
        },
    },
    "/flytheelephant": {
        "en": {
            "title": 'Mine XBT with the FlyTheElephant DATUM Gateway | Lazarus Pool',
            "description": "Build and run FlyTheElephant's datum_gateway against Lazarus Prime (datum.lazarus-xbt.xyz:28915): node settings, a full config, how to check it is working, and what we measured.",
            "scroll": "connect",
        },
        "zh": {
            "title": '用 FlyTheElephant DATUM 网关在 Lazarus 挖 XBT | Lazarus Pool',
            "description": '编译并运行 FlyTheElephant 的 datum_gateway，连接 Lazarus Prime（datum.lazarus-xbt.xyz:28915）：节点设置、完整配置、如何确认运行正常，以及我们的实测结果。',
            "scroll": "connect",
        },
    },
    "/pools": {
        "en": {
            "title": "XBT (BTCB2) Mining Pools Compared: Fees & Custody",
            "description": "Every pool mining Bitcoin on BLAKE2b, compared on fee, custody, payout method and who builds the block, as each pool publishes it.",
            "scroll": "pools",
        },
        "zh": {
            "title": "BTCB2 / XBT 矿池对比 — 手续费、是否托管、交易费归谁",
            "description": (
                "值得投入算力的 BLAKE2b 比特币（XBT / BTCB2）矿池对比，只比真正有差别的地方：手续费、矿池是否"
                "替你保管余额、区块里的交易费是否分给矿工，以及它是否限制自己在全网中的占比。"
            ),
            "scroll": "pools",
        },
    },
    "/self-cap": {
        "en": {
            "title": "Why Lazarus Pool Caps Its Share of XBT Hashrate",
            "description": "No pool should hold a third of a chain. Past its cap, Lazarus relays new stratum miners to other pools and lets them earn there.",
            "scroll": "pools",
        },
        "zh": {
            "title": "15% 这条线：会把算力拒之门外的矿池 — Lazarus Pool",
            "description": (
                "没有哪个矿池该占一条链的三分之一。自家 stratum 算力超过全网 15% 后，Lazarus 会把新接入的 stratum 矿工中继到"
                "另一家 BTCB2 / XBT 矿池，由那家矿池付款。这是每一次连接都由软件强制执行的，不是博客里的承诺。"
            ),
            "scroll": "pools",
        },
    },
    "/non-custodial": {
        "en": {
            "title": "Non-Custodial XBT Mining Pool: No Balance to Withdraw",
            "description": "Lazarus Pool never holds your coins. Every payout is an output of the block itself, paid straight to your address: no balance, no withdrawal; an output under 0.01 XBT is carried forward to your next one, or paid in the block when your own gateway finds it.",
            "scroll": "how",
        },
        "zh": {
            "title": "非托管挖矿：没有矿池余额，不用提现 — Lazarus Pool",
            "description": (
                "Lazarus Pool 从不持有你的币。每一笔支付都是区块本身的一个输出，由 coinbase 直接付到你的地址——"
                "没有余额、不用提现，低于 0.01 XBT 的输出会结转到你的下一笔，自己的网关出块时则在该块内支付；哪怕矿池今晚消失，也不欠任何人。"
            ),
            "scroll": "how",
        },
    },
    "/calculator": {
        "en": {
            "title": "Mining Calculator: What Your Sia ASIC Earns | Lazarus Pool",
            "description": "Enter your hashrate for XBT and dollars per day at live difficulty and price, or pick your machine. What moves the answer: difficulty, price, fees and your power cost.",
            "scroll": "calc",
        },
        "zh": {
            "title": "挖矿收益计算器：你的 Siacoin 矿机每天能挖多少 — Lazarus Pool",
            "description": "输入算力，按实时难度与价格算出每天的 XBT 与美元收益，或直接选择机型。影响结果的是难度、价格、交易费和你的电费。",
            "scroll": "calc",
        },
    },
    "/blocks": {
        "en": {
            "title": "Blocks Found by Lazarus Pool: XBT Coinbase Payouts",
            "description": "Every block Lazarus Pool has found, with every coinbase output it paid. Open any block in the explorer and check your own address.",
            "scroll": "blocks",
        },
        "zh": {
            "title": "Lazarus Pool 出的区块 — 可逐条核对的 XBT / BTCB2 coinbase 支付",
            "description": (
                "Lazarus Pool 在 BLAKE2b 比特币（XBT / BTCB2）链上找到的每一个区块，以及它支付的 coinbase 输出。"
                "任意打开一个到浏览器里，就能拿自己的地址对着 TIDES 窗口核对。"
            ),
            "scroll": "blocks",
        },
    },
    "/api": {
        "en": {
            "title": "Lazarus Pool API: Public JSON for XBT Pool Data",
            "description": "Unauthenticated JSON for pool hashrate, the TIDES window, blocks found, coinbase outputs, gateways and payouts. Also on the MCP server.",
            "scroll": "",
        },
        "zh": {
            "title": "Lazarus Pool API — BLAKE2b 比特币（XBT / BTCB2）矿池的公开 JSON",
            "description": (
                "公开、免鉴权的 JSON 接口：矿池算力、TIDES 窗口、已出区块、coinbase 输出、网关、支付、价格与"
                "硬件收益估算。不需要 key，也没有值得担心的频率限制，CORS 全开。"
            ),
            "scroll": "",
        },
    },
}
# Trailing-slash and legacy spellings of the same page, so every variant answers 200 and
# canonicalises to one URL rather than splitting the same content across near-duplicates.
# The pool comparison. Each figure is what that pool publishes on its own site, so the claim is
# checkable and stays fair when they change it; our own most expensive number is in there too,
# because a comparison that only flatters the host is worth nothing to the person reading it.
_POOL_TABLE_EN = """<div class="seo-table"><table>
        <caption>BLAKE2b Bitcoin (XBT / BTCB2) pools, as each publishes its own terms, 18 September 2026</caption>
        <thead><tr><th scope="col">Pool</th><th scope="col">Fee</th><th scope="col">Reward scheme</th><th scope="col">Who holds your coins</th><th scope="col">The block's transaction fees</th><th scope="col">Limit on its own share</th></tr></thead>
        <tbody>
        <tr><th scope="row">Lazarus Pool</th><td>0% own DATUM gateway · public stratum donation, validation and fallback endpoint at 100% (kept by the pool), with a 24 h / 96 h grace at 25%, then 100%</td><td>TIDES, 8&times; difficulty</td><td>Nobody. The block's coinbase pays your address</td><td>Scale every miner's payout up</td><td>Stratum held to 15%, enforced by relaying new miners elsewhere</td></tr>
        <tr><th scope="row">Riptide</th><td>0% own DATUM · 1% stratum (variable; currently 1%, half the skim to live DATUM miners)</td><td>TIDES</td><td>Coinbase</td><td>Not published separately</td><td>None published</td></tr>
        <tr><th scope="row">CONVOY</th><td>1% DATUM · 2% failover stratum</td><td>TIDES</td><td>Generation transaction when it fits; otherwise a balance until 0.01048576 BTC</td><td>Included in the TIDES split</td><td>None published</td></tr>
        <tr><th scope="row">B2Pool</th><td>0% own DATUM · 1% TIDES stratum</td><td>TIDES, 4&times; difficulty</td><td>Coinbase where it fits, otherwise the pool until your balance passes 10,000 sat</td><td>Stay with the pool (only the subsidy is shared)</td><td>None published</td></tr>
        <tr><th scope="row">Xorpool</th><td>1% own DATUM · 2% pooled stratum (they build the template)</td><td>TIDES</td><td>Nobody. The block's coinbase pays your address</td><td>Scale every miner's payout up</td><td>None published</td></tr>
        <tr><th scope="row">iohzrd</th><td>0% own DATUM · 10% their public gateway</td><td>TIDES, 8&times; difficulty</td><td>Coinbase</td><td>Scale every miner's payout up</td><td>Network share limit on their dashboard</td></tr>
        <tr><th scope="row">AlphaPool</th><td>2.95% PPLNS · DATUM fee advertised as half of that</td><td>PPLNS</td><td>The pool, until a block reaches 100-confirmation maturity and a batch cycle pays out</td><td>Not published</td><td>30%, pledged after it passed 50% of the network</td></tr>
        </tbody>
      </table></div>"""

_POOL_TABLE_ZH = """<div class="seo-table"><table>
        <caption>BLAKE2b 比特币（XBT / BTCB2）矿池对比，均按各家自行公布的口径，2026 年 9 月 18 日</caption>
        <thead><tr><th scope="col">矿池</th><th scope="col">手续费</th><th scope="col">奖励方式</th><th scope="col">谁替你拿着币</th><th scope="col">区块里的交易费</th><th scope="col">自身占比上限</th></tr></thead>
        <tbody>
        <tr><th scope="row">Lazarus Pool</th><td>自建 DATUM 网关 0% · 公共 stratum 为捐赠、验证与后备端点，费率 100%（全部归矿池），并有 24 小时 / 96 小时、费率为 25%、之后为 100% 的宽限期</td><td>TIDES，难度 8 倍</td><td>没有人。由区块的 coinbase 直接付到你的地址</td><td>等比例抬高每位矿工的收益</td><td>stratum 上限 15%，超过即把新矿工中继到别家</td></tr>
        <tr><th scope="row">Riptide</th><td>自建 DATUM 0% · stratum 1%（可变，目前 1%，抽成一半给在线 DATUM 矿工）</td><td>TIDES</td><td>coinbase</td><td>未单独公布</td><td>未公布</td></tr>
        <tr><th scope="row">CONVOY</th><td>DATUM 1% · 故障转移 stratum 2%</td><td>TIDES</td><td>能进 coinbase 就进，否则代持至 0.01048576 BTC</td><td>计入 TIDES 分配</td><td>未公布</td></tr>
        <tr><th scope="row">B2Pool</th><td>自建 DATUM 0% · TIDES stratum 1%</td><td>TIDES，难度 4 倍</td><td>能进 coinbase 就进，否则由矿池代持至余额超过 10,000 sat</td><td>留给矿池（只分享区块补贴）</td><td>未公布</td></tr>
        <tr><th scope="row">Xorpool</th><td>自建 DATUM 1% · 由他们组模板的公共 stratum 2%</td><td>TIDES</td><td>没有人。由区块的 coinbase 直接付到你的地址</td><td>等比例抬高每位矿工的收益</td><td>未公布</td></tr>
        <tr><th scope="row">iohzrd</th><td>自建 DATUM 0% · 他们的公共网关 10%</td><td>TIDES，难度 8 倍</td><td>coinbase</td><td>等比例抬高每位矿工的收益</td><td>仪表盘上有全网占比限制</td></tr>
        <tr><th scope="row">AlphaPool</th><td>PPLNS 2.95% · 其 DATUM 手续费按减半公布</td><td>PPLNS</td><td>矿池代持，直到区块达到 100 确认成熟并由批量周期支付</td><td>未公布</td><td>30%，在占到全网一半以上之后承诺</td></tr>
        </tbody>
      </table></div>"""

class ApiField(NamedTuple):
    name: str
    typ: str
    unit: str
    en: str
    zh: str
    nullable: bool = False
    optional: bool = False


class ApiEndpoint(NamedTuple):
    path: str
    en: str
    zh: str
    fields: tuple
    query: tuple = ()


# One table for the /api page and for GET /api/openapi.json. A field listed here is stable:
# it is not renamed or removed without a dated notice on that page. Anything not listed may change.
# `optional` fields are stable when present and are left out when the source does not publish them.
_API_STABILITY_DAY = "2026-10-10"
API_CATALOG = (
    ApiEndpoint(
        "/api/pool",
        "Hashrate, the TIDES window, fees, blocks found, and the DATUM connection.",
        "算力、TIDES 窗口、手续费、已出区块，以及 DATUM 连接参数。",
        (
            ApiField("name", "string", "", "Pool name.", "矿池名称。"),
            ApiField("blocks_found", "integer", "count", "Blocks this pool has recorded. Not rewritten from the explorer.", "本矿池自己记下的区块数。不会按浏览器的数字改写。"),
            ApiField("last_found_height", "integer", "blocks", "Height of the newest block this pool has recorded.", "本矿池记下的最新区块的高度。", nullable=True),
            ApiField("blocks_found_explorer", "integer", "count", "The explorer's block count for this pool at the last successful check.", "上次核对成功时，浏览器给本矿池的区块数。", nullable=True),
            ApiField("blocks_found_checked_at", "integer", "unix seconds", "When that check succeeded.", "那次核对成功的时间。", nullable=True),
            ApiField("pool_hr_ghs", "number", "GH/s", "Credited pool hashrate.", "记入账的矿池算力。"),
            ApiField("height", "integer", "blocks", "Chain height last read from the node.", "最近一次从节点读到的链高度。", nullable=True),
            ApiField("difficulty", "number", "", "Network difficulty last read from the node.", "最近一次从节点读到的全网难度。", nullable=True),
            ApiField("miners_online", "integer", "count", "Payout addresses with a live session.", "当前有会话的收款地址数。"),
            ApiField("fees.datum_percent", "number", "percent", "Fee on work that arrives through a miner's own DATUM gateway.", "经矿工自建 DATUM 网关到来的工作量所收的费率。"),
            ApiField("fees.stratum_percent", "number", "percent", "Fee on work that arrives through the public stratum.", "经公共 stratum 到来的工作量所收的费率。"),
            ApiField("fees.custody.percent", "number", "percent", "Custody fee a make-good for a pool-only or partial coinbase keeps, from fees.custody.from_height on, from each payee whose own gateway is producing such coinbases. Miners on current gateways are paid in full. 0 when there is none.", "自 fees.custody.from_height 起，仅矿池或部分分账 coinbase 的补付向自身网关正在产生这类 coinbase 的每位收款人保留的托管费率。使用当前版本网关的矿工全额到账。没有时为 0。"),
            ApiField("fees.custody.from_height", "integer", "blocks", "First block whose make-goods carry the custody fee. 0 when there is none.", "其补付开始收取托管费的第一个区块。没有时为 0。"),
            ApiField("datum.pool_host", "string", "", "Host a DATUM gateway connects to.", "DATUM 网关要连接的主机。"),
            ApiField("datum.pool_port", "integer", "port", "Port a DATUM gateway connects to.", "DATUM 网关要连接的端口。"),
            ApiField("datum.pool_pubkey", "string", "hex", "Pool public key a gateway must pin. Empty until Prime has published one.", "网关必须钉住的矿池公钥。Prime 尚未公布时为空。"),
            ApiField("datum.min_diff", "integer", "share difficulty", "Smallest share difficulty Prime accepts, and the vardiff floor it sends. Present only when Prime's stats include pool.min_diff.", "Prime 接受的最低份额难度，也是它下发的 vardiff 下限。仅当 Prime 的统计里有 pool.min_diff 时出现。", optional=True),
            ApiField("payout_scheme", "string", "", "How a found block is paid.", "出块后如何支付。"),
            ApiField("updated", "integer", "unix seconds", "When this document was built.", "这份文档的生成时间。"),
        ),
    ),
    ApiEndpoint(
        "/api/coinbaser",
        "The coinbase output list Prime is handing out for the next block.",
        "Prime 此刻为下一个区块下发的 coinbase 输出列表。",
        (
            ApiField("scheme", "string", "", "Payout scheme this split belongs to.", "这份分配所属的支付方式。"),
            ApiField("value", "integer", "sats", "Coinbase value the split is computed against.", "计算这份分配所用的 coinbase 金额。"),
            ApiField("miner_sats", "integer", "sats", "Sum of the miner outputs.", "矿工输出的合计。"),
            ApiField("pool_sats", "integer", "sats", "The pool output.", "矿池那一笔输出。"),
            ApiField("fee_sats", "integer", "sats", "Fee inside the pool output.", "矿池输出里的手续费。"),
            ApiField("fee_percent", "number", "percent", "Fee as a percent of the coinbase value.", "手续费占 coinbase 金额的百分比。"),
        ),
    ),
    ApiEndpoint(
        "/api/blocks",
        "Recent blocks on the chain, as the explorer lists them. Not the pool's own found-block list.",
        "浏览器列出的近期链上区块。不是本矿池自己的出块列表。",
        (
            ApiField("blocks[].height", "integer", "blocks", "Block height.", "区块高度。"),
            ApiField("blocks[].id", "string", "hex", "Block hash.", "区块哈希。"),
            ApiField("blocks[].timestamp", "integer", "unix seconds", "Block time.", "区块时间。"),
            ApiField("blocks[].pool", "string", "", "Pool name the explorer assigned.", "浏览器标出的矿池名。"),
        ),
    ),
    ApiEndpoint(
        "/api/found/{blockhash}",
        "The coinbase outputs one block the pool found actually paid.",
        "本矿池所出某个区块实际支付的 coinbase 输出。",
        (
            ApiField("hash", "string", "hex", "Block hash asked for.", "所查询的区块哈希。"),
            ApiField("outputs[].address", "string", "", "Output address.", "输出地址。"),
            ApiField("outputs[].btc", "number", "XBT", "Amount of this output.", "这笔输出的金额。"),
            ApiField("outputs[].share", "number", "fraction", "This output's fraction of the coinbase.", "这笔输出占 coinbase 的比例。"),
            ApiField("outputs[].to", "string", "", "miner or pool.", "miner 或 pool。"),
        ),
    ),
    ApiEndpoint(
        "/api/miners",
        "Addresses with a live session or recent accepted work, and their window share.",
        "有在线会话或近期有效工作量的地址，及其窗口占比。",
        (
            ApiField("online[].address", "string", "", "Payout address.", "收款地址。"),
            ApiField("online[].hr_ghs", "number", "GH/s", "Credited hashrate of that address.", "该地址记入账的算力。"),
            ApiField("online[].window_percent", "number", "percent", "That address's share of the TIDES window.", "该地址在 TIDES 窗口中的占比。"),
        ),
    ),
    ApiEndpoint(
        "/api/miner/{address}",
        "One address: hashrate, window share, what it has been paid, and the last 24 hours.",
        "单个地址：算力、窗口占比、已支付金额，以及最近 24 小时。",
        (
            ApiField("address", "string", "", "The address asked for.", "所查询的地址。"),
            ApiField("hr_ghs", "number", "GH/s", "Credited hashrate.", "记入账的算力。"),
            ApiField("window_sats", "integer", "sats", "This address's next coinbase output.", "该地址在下一块 coinbase 中的输出。"),
            ApiField("paid_btc", "number", "XBT", "Mature coinbase already credited to this address.", "已经成熟、记给该地址的 coinbase。"),
            ApiField("blocks_found", "array", "", "Coinbase outputs paid to this address, newest first, one page. Page with ?payouts_offset=N&payouts_limit=M (M up to 200, default 50).", "付给该地址的 coinbase 输出，从新到旧，一次一页。用 ?payouts_offset=N&payouts_limit=M 翻页（M 最大 200，默认 50）。"),
            ApiField("payouts_total", "integer", "blocks", "How many rows blocks_found has in all. Null when it could not be counted.", "blocks_found 的总行数；无法统计时为 null。", nullable=True),
            ApiField("payouts_offset", "integer", "blocks", "Offset of this page.", "本页的偏移量。"),
            ApiField("payouts_limit", "integer", "blocks", "Page size used.", "本页的行数上限。"),
            ApiField("earned_24h", "object", "", "Earnings from blocks found in the last 24 hours. Null when a coinbase in that window cannot be read. When it is an object, block_sats, makegood_sats and total_sats are sats; makegood_sats counts make-goods at what they pay, after the custody fee in makegood_custody_fee_sats.", "最近 24 小时所出区块带来的收益。窗口内有读不到的 coinbase 时为 null。为对象时，block_sats、makegood_sats 与 total_sats 的单位是聪；makegood_sats 按补付实际支付的金额计，即已扣除 makegood_custody_fee_sats 中的托管费。", nullable=True),
            ApiField("makegoods[].sats", "integer", "sats", "What a partial or pool-only coinbase left unpaid to this address: the gross its make-good owes.", "部分分账或仅矿池 coinbase 未付给该地址的金额：其补付所欠的原额。"),
            ApiField("makegoods[].custody_fee_sats", "integer", "sats", "Custody fee the make-good keeps from that gross. Charged only to a payee whose own gateway is producing pool-only or partial coinbases, as the fee wallet recorded when it signed; 0 for everyone else, before the fee's start height, before the make-good is signed, or when the rest would be under the address's dust floor.", "补付从该原额中保留的托管费。只向自身网关正在产生仅矿池或部分分账 coinbase 的收款人收取，以手续费钱包签名时的记录为准；其他人、起始高度之前、补付尚未签名时，或扣费后低于该地址的粉尘下限时为 0。"),
            ApiField("makegoods[].net_sats", "integer", "sats", "What the make-good pays: sats less custody_fee_sats.", "补付实际支付的金额：sats 减去 custody_fee_sats。"),
            ApiField("makegood_pending_btc", "number", "XBT", "Make-goods still on their way to this address, net of the custody fee.", "仍在付往该地址途中的补付，已扣除托管费。"),
            ApiField("makegood_custody_fee_sats", "integer", "sats", "Custody fee kept from this address's pending and paid make-goods.", "从该地址待付与已付补付中保留的托管费。"),
            ApiField("custody_fee_percent", "number", "percent", "The custody fee on make-goods for pool-only and partial coinbases. 0 when there is none.", "仅矿池与部分分账 coinbase 补付的托管费率。没有时为 0。"),
            ApiField("custody_from_height", "integer", "blocks", "First block whose make-goods carry the custody fee. 0 when there is none.", "其补付开始收取托管费的第一个区块。没有时为 0。"),
            ApiField("gateway_outdated", "boolean", "", "True while this address is the payout identity of a connected DATUM gateway on an out-of-date build: its latest block in the last 30 days was pool-only or partial, or it sends pool-only work (at least 10% of 200 or more accepted jobs). The same rule decides who pays the custody fee.", "该地址是一个在线、版本过时的 DATUM 网关的收款身份时为 true：该网关最近 30 天内的最新区块是仅矿池或部分分账，或它发送仅矿池工作（在 200 个及以上已接受任务中至少占 10%）。托管费由谁承担也按同一规则判定。"),
            ApiField("gateway_outdated_reason", "string", "", "Why, in a few words. Also set when gateway_outdated is false but a make-good in the last 7 days carried a custody fee; empty otherwise.", "简短的原因。gateway_outdated 为 false、但最近 7 天内有补付被收取托管费时也会填写；否则为空。"),
        ),
    ),
    ApiEndpoint(
        "/api/gateways",
        "DATUM gateways Prime knows, connected or only historic.",
        "Prime 知道的 DATUM 网关，包括在线的和只在历史里的。",
        (
            ApiField("reachable", "boolean", "", "Whether Prime's stats could be read.", "能否读到 Prime 的统计。"),
            ApiField("gateways[].gateway", "string", "hex", "Gateway signing-key prefix.", "网关签名密钥的前缀。"),
            ApiField("gateways[].own", "boolean", "", "True when this session is the pool's own public stratum.", "为 true 时，这个会话是矿池自己的公共 stratum。"),
            ApiField("gateways[].offline", "boolean", "", "True when the gateway is not connected now.", "网关当前未连接时为 true。"),
        ),
    ),
    ApiEndpoint(
        "/api/payouts",
        "Coinbase payouts already made, one object per block. Per-address amounts are on /api/found/{blockhash}.",
        "已经付出的 coinbase，每个区块一个对象。每个地址的金额在 /api/found/{blockhash}。",
        (
            ApiField("scheme", "string", "", "Payout scheme.", "支付方式。"),
            ApiField("payouts[].height", "integer", "blocks", "Block height.", "区块高度。"),
            ApiField("payouts[].hash", "string", "hex", "Block hash.", "区块哈希。"),
            ApiField("payouts[].miner_btc", "number", "XBT", "Miner outputs on this block, added together.", "这个区块上矿工输出的合计。"),
            ApiField("payouts[].output_count", "integer", "", "How many coinbase outputs this block paid.", "这个区块付出了多少笔 coinbase 输出。"),
        ),
    ),
    ApiEndpoint(
        "/api/solo",
        "Solo miners and blocks found on the solo endpoints.",
        "单挖矿工，以及单挖端点出的区块。",
        (
            ApiField("enabled", "boolean", "", "Whether a solo endpoint answered.", "是否有单挖端点应答。"),
            ApiField("blocks_found", "integer", "count", "Solo blocks recorded.", "记下的单挖区块数。"),
            ApiField("hashrate_ghs", "number", "GH/s", "Solo hashrate the endpoints reported.", "各端点报出的单挖算力。"),
        ),
    ),
    ApiEndpoint(
        "/api/solo/{address}",
        "One address on the solo book.",
        "单挖账本上的一个地址。",
        (
            ApiField("address", "string", "", "The address asked for.", "所查询的地址。"),
            ApiField("found", "boolean", "", "Whether this address is on the solo book.", "该地址是否在单挖账本上。"),
        ),
    ),
    ApiEndpoint(
        "/api/price",
        "The XBT price the site converts with.",
        "本站折算所用的 XBT 价格。",
        (
            ApiField("USD", "number", "USD per XBT", "Last price. Null when no book could be read and none is cached.", "最新价。各交易所都读不到、也没有缓存时为 null。", nullable=True),
            ApiField("time", "integer", "unix seconds", "When the price was read.", "读到价格的时间。"),
            ApiField("stale", "boolean", "", "True when this is a cached price from a failed refresh.", "刷新失败、沿用缓存时为 true。"),
            ApiField("pair", "string", "", "Which coin the price is for.", "这个价格对应的币。"),
        ),
    ),
    ApiEndpoint(
        "/api/v1/prices",
        "The same price in the shape of a mempool /api/v1/prices document.",
        "同一价格，形状与 mempool 的 /api/v1/prices 相同。",
        (
            ApiField("time", "integer", "unix seconds", "When the price was read.", "读到价格的时间。"),
            ApiField("USD", "number", "USD per XBT", "Last price, when one is known.", "已知时的最新价。", nullable=True, optional=True),
        ),
    ),
    ApiEndpoint(
        "/api/hardware",
        "Siacoin ASIC list with prices and estimated XBT per day.",
        "Siacoin 矿机列表，含价格与每日 XBT 估算。",
        (
            ApiField("source", "string", "", "Where the machine list comes from.", "机器列表的来源。"),
            ApiField("price_usd", "number", "USD per XBT", "Price used to turn XBT per day into dollars.", "把每日 XBT 折成美元所用的价格。", nullable=True),
            ApiField("ths_btc_day", "number", "XBT per TH/s per day", "Live estimate through a DATUM gateway at 0% fee.", "走 DATUM 网关（0% 手续费）的实时每 TH/s 每日估算。"),
            ApiField("miners[].ths", "number", "TH/s", "Nameplate hashrate.", "标称算力。"),
            ApiField("miners[].xbt_day", "number", "XBT per day", "Estimated earnings at ths_btc_day. Null when that rate is unknown.", "按 ths_btc_day 估算的每日收益。该费率未知时为 null。", nullable=True),
        ),
    ),
    ApiEndpoint(
        "/api/rentals",
        "BLAKE2b rigs listed for rent, with the estimated XBT per day through your own DATUM gateway.",
        "在租的 BLAKE2b 矿机，以及走你自己的 DATUM 网关时预计每天的 XBT。",
        (
            ApiField("source", "string", "", "Where the rental list comes from.", "租赁列表的来源。"),
            ApiField("price_usd", "number", "USD per XBT", "Price used for the dollar column.", "美元一栏所用的价格。", nullable=True),
            ApiField("ths_btc_day", "number", "XBT per TH/s per day", "Rate the estimates use. Null when the pool has not published one.", "估算所用的费率。矿池尚未公布时为 null。", nullable=True),
            ApiField("rigs", "array", "", "The rigs. The fields inside a rig may change.", "矿机列表。单台矿机内部的字段可能变化。"),
        ),
    ),
    ApiEndpoint(
        "/api/history",
        "Pool hashrate over a range, and the blocks the pool found in that range.",
        "一段时间内的矿池算力，以及这段时间里本矿池出的区块。",
        (
            ApiField("range", "string", "", "The range asked for.", "所查询的时间范围。"),
            ApiField("step_s", "integer", "seconds", "Width of one hashrate point.", "一个算力点的时间宽度。"),
            ApiField("points", "array", "", "Rows of [unix seconds, GH/s, miner count].", "每行是 [unix 秒, GH/s, 矿工数]。"),
            ApiField("blocks[].height", "integer", "blocks", "A block the pool found in the range.", "范围内本矿池出的一个区块的高度。"),
            ApiField("blocks[].hash", "string", "hex", "That block's hash.", "该区块的哈希。"),
        ),
        query=(("range", "1h, 6h, 24h, 3d, 7d, 30d or all. Default 24h.", "1h、6h、24h、3d、7d、30d 或 all。默认 24h。", ("1h", "6h", "24h", "3d", "7d", "30d", "all")),),
    ),
    ApiEndpoint(
        "/api/makegoods",
        "Make-goods the pool owes or has paid, one row per block.",
        "矿池欠下或已经支付的补差，每个区块一行。",
        (
            ApiField("tip", "integer", "blocks", "Chain height used to judge maturity. 0 when the node did not answer.", "用来判断成熟度的链高度。节点未应答时为 0。"),
            ApiField("pending_sats", "integer", "sats", "Sats still owed, net of the custody fee.", "仍欠的聪，已扣除托管费。"),
            ApiField("custody_fee_sats", "integer", "sats", "Custody fee kept from make-goods that are pending or paid.", "从待付与已付补付中保留的托管费。"),
            ApiField("blocks", "array", "", "One object per block. Fields inside a block not listed here may change.", "每个区块一个对象。对象内部未在此列出的字段可能变化。"),
            ApiField("blocks[].owed_sats", "integer", "sats", "What that block's coinbase left unpaid to miners, before the custody fee.", "该区块 coinbase 未付给矿工的金额，未扣托管费。"),
            ApiField("blocks[].custody_fee_sats", "integer", "sats", "Custody fee that block's make-good keeps.", "该区块的补付保留的托管费。"),
            ApiField("blocks[].net_sats", "integer", "sats", "What that block's make-good pays: owed_sats less custody_fee_sats.", "该区块的补付实际支付的金额：owed_sats 减去 custody_fee_sats。"),
        ),
    ),
    ApiEndpoint(
        "/api/gateway-builds",
        "Which DATUM gateway builds the site recommends, in the order it recommends them.",
        "本站推荐的 DATUM 网关版本，按推荐顺序。",
        (
            ApiField("gateways[].id", "string", "", "Stable id for that gateway line.", "该网关系列的稳定 id。"),
            ApiField("gateways[].name", "string", "", "Name shown on the site.", "站上显示的名称。"),
        ),
    ),
    ApiEndpoint(
        "/api/openapi.json",
        "This field list as an OpenAPI 3.1 document.",
        "上述字段列表的 OpenAPI 3.1 文档。",
        (),
    ),
)


def _field_meaning(field, lang):
    text = field.en if lang == "en" else field.zh
    if field.unit:
        unit = f" Unit: {field.unit}." if lang == "en" else f" 单位：{field.unit}。"
        text = text.rstrip("。.") + ("." if lang == "en" else "。") + unit
    return text


def _split_field(name):
    return name.split(".")


def _schema_type(field):
    if field.nullable:
        return {"type": [field.typ, "null"]}
    return {"type": field.typ}


def _place_field(props, required, parts, field):
    head = parts[0]
    array = head.endswith("[]")
    key = head[:-2] if array else head
    if len(parts) == 1:
        schema = _schema_type(field)
        schema["description"] = _field_meaning(field, "en")
        props[key] = schema
        if not field.optional and key not in required:
            required.append(key)
        return
    if array:
        node = props.get(key)
        if node is None:
            node = {"type": "array", "items": {"type": "object", "properties": {}, "required": [], "additionalProperties": True}}
            props[key] = node
            if key not in required:
                required.append(key)
        # An array also listed as a field of its own (`blocks`, then `blocks[].x`) gets its items here.
        node.setdefault("items", {"type": "object", "properties": {}, "required": [], "additionalProperties": True})
        _place_field(node["items"]["properties"], node["items"]["required"], parts[1:], field)
        return
    node = props.get(key)
    if node is None:
        node = {"type": "object", "properties": {}, "required": [], "additionalProperties": True}
        props[key] = node
        if key not in required:
            required.append(key)
    _place_field(node["properties"], node["required"], parts[1:], field)


def _response_schema(endpoint):
    props = {}
    required = []
    for field in endpoint.fields:
        _place_field(props, required, _split_field(field.name), field)
    schema = {"type": "object", "properties": props, "additionalProperties": True}
    if required:
        schema["required"] = required
    return schema


def _openapi_path(path):
    """Catalog paths are the public URLs. OpenAPI parameters use the same {name} spelling."""
    return path


def api_openapi():
    """OpenAPI 3.1 for the stable fields. Built from API_CATALOG, the same table as the /api page."""
    paths = {}
    for ep in API_CATALOG:
        params = []
        for name in re.findall(r"\{([a-z]+)\}", ep.path):
            params.append({
                "name": name,
                "in": "path",
                "required": True,
                "schema": {"type": "string"},
            })
        for name, en, _zh, enum in ep.query:
            q = {"name": name, "in": "query", "required": False, "description": en, "schema": {"type": "string"}}
            if enum:
                q["schema"]["enum"] = list(enum)
            params.append(q)
        op = {
            "summary": ep.en,
            "responses": {
                "200": {
                    "description": ep.en,
                    "content": {"application/json": {"schema": _response_schema(ep)}},
                }
            },
        }
        if params:
            op["parameters"] = params
        paths[_openapi_path(ep.path)] = {"get": op}
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "Lazarus Pool",
            "version": _API_STABILITY_DAY,
            "description": (
                f"Stable fields as of {_API_STABILITY_DAY}. "
                "A stable field is not renamed or removed without a dated notice on https://pool.lazarus-xbt.xyz/api. "
                "Properties not listed here may change."
            ),
        },
        "servers": [{"url": _PUBLIC_SITE}],
        "paths": paths,
    }


def api_reference_html(lang):
    """The /api page's endpoint list and stable-field tables, in en or zh."""
    zh = lang == "zh"
    note = (
        f"稳定字段以 {_API_STABILITY_DAY} 这份清单为准：未经本页注明日期，不会改名或删除。"
        "注明的日期就是变更写上本页的那一天。各接口未列出的字段都可能变化。"
        if zh
        else f"Stable fields, as of {_API_STABILITY_DAY}: they are not renamed or removed without a dated notice on this page. "
        "The date of the notice is the day the change is written here. Any field an endpoint does not list may change."
    )
    col_ep, col_what = ("接口", "返回内容") if zh else ("Endpoint", "What it returns")
    cap_f, col_field, col_type, col_unit, col_mean = (
        ("可依赖的字段", "字段", "类型", "单位", "含义") if zh else ("Fields a client may rely on", "Field", "Type", "Unit", "Meaning")
    )
    rows = []
    for ep in API_CATALOG:
        summary = ep.zh if zh else ep.en
        rows.append(
            "<tr><th scope=\"row\"><code>"
            + html.escape(ep.path)
            + "</code></th><td>"
            + html.escape(summary)
            + "</td></tr>"
        )
    parts = [
        "<p>" + html.escape(note) + "</p>",
        "<div class=\"seo-table\"><table>",
        "<caption>" + ("公开接口。GET、JSON、免鉴权。" if zh else "Public endpoints. GET, JSON, no authentication.") + "</caption>",
        "<thead><tr><th scope=\"col\">" + col_ep + "</th><th scope=\"col\">" + col_what + "</th></tr></thead>",
        "<tbody>",
        *rows,
        "</tbody></table></div>",
        "<h2>" + html.escape(cap_f) + "</h2>",
    ]
    other = "本响应里其余字段都可能变化。" if zh else "Any other field in this response may change."
    for ep in API_CATALOG:
        summary = ep.zh if zh else ep.en
        parts.append("<h3><code>" + html.escape(ep.path) + "</code></h3>")
        parts.append("<p>" + html.escape(summary) + "</p>")
        if not ep.fields:
            continue
        parts.append("<div class=\"seo-table\"><table>")
        parts.append("<caption>" + html.escape(cap_f) + "</caption>")
        parts.append(
            "<thead><tr><th scope=\"col\">"
            + col_field
            + "</th><th scope=\"col\">"
            + col_type
            + "</th><th scope=\"col\">"
            + col_unit
            + "</th><th scope=\"col\">"
            + col_mean
            + "</th></tr></thead><tbody>"
        )
        for field in ep.fields:
            unit = field.unit or ("—" if zh else "—")
            parts.append(
                "<tr><th scope=\"row\"><code>"
                + html.escape(field.name)
                + "</code></th><td>"
                + html.escape(field.typ)
                + "</td><td>"
                + html.escape(unit)
                + "</td><td>"
                + html.escape(field.zh if zh else field.en)
                + "</td></tr>"
            )
        parts.append("</tbody></table></div>")
        parts.append("<p>" + html.escape(other) + "</p>")
    return "\n".join(parts)


_API_TABLE_EN = api_reference_html("en")
_API_TABLE_ZH = api_reference_html("zh")


# Page-specific opening copy. Every pretty URL serves the same dashboard below, so without this
# each one is a near-duplicate and Google collapses them into the homepage.
# The Ratum guide (/ratum): iohzrd's Rust DATUM gateway (ratum-gateway) and its B2Pool and P2Block
# forks. Version-specific claims were measured on regtest against this Prime (XBT-082, ratum-compat.sh)
# and on the live Prime's own counters; re-run that script before changing one. pool.js refreshes the
# config's pool host, port and pubkey from /api/pool. zh: translated by the XBT-082 worker, for native review.
_RATUM_INTRO_EN = ('Mine at Lazarus with a Ratum gateway', ['<p><code>ratum-gateway</code> is <a href="https://github.com/iohzrd/ratum" target="_blank" rel="noreferrer">iohzrd\'s Rust rewrite of the DATUM gateway</a>: one static binary, the same <code>datum_gateway_config.json</code> as the C gateway, and a status page of its own. Lazarus takes it as it is. No patch, no special setting, no approval. It is your own DATUM gateway like any other here: 0% fee. On 27 September 2026, 19 of the gateways connected to Lazarus ran it, versions 0.1.23 to 0.1.53.</p>', 'We run every published line of it against our Prime on a test chain before we say it works. What that shows, version by version, is in the table at the end. The short answer: use the newest release, which is the build this guide installs.', '<h2>1. What you need</h2>', '<ul><li><b>Bitcoin Knots 29.4.2</b> for this chain, fully synced, with <code>server=1</code>. It builds your block templates, and 29.4.2 is the first release that knows the long coinbase maturity rule (consensus from block 973,440). An older node builds blocks the chain rejects. See <a href="https://lazarus-xbt.xyz/learn/">the chain explained</a>.</li><li>A machine that stays on: Linux, macOS or Windows, 64-bit, x86 or ARM. The gateway itself is small; the node wants about 20 GB pruned.</li><li>An address on this chain to be paid to, from a wallet you use only here.</li><li>BLAKE2b ASICs (any Siacoin miner) on the same network as the gateway.</li></ul>', '<h2>2. Install ratum-gateway</h2>', 'Download the release for your machine from <a href="https://github.com/iohzrd/ratum/releases" target="_blank" rel="noreferrer">github.com/iohzrd/ratum/releases</a> and check its checksum. On 64-bit Linux:', '<pre class="cfg">V=0.1.53\ncurl -fsSLO https://github.com/iohzrd/ratum/releases/download/v$V/ratum-gateway-$V-x86_64-linux-musl.tar.gz\ncurl -fsSLO https://github.com/iohzrd/ratum/releases/download/v$V/ratum-gateway-$V-x86_64-linux-musl.tar.gz.sha256\nsha256sum -c ratum-gateway-$V-x86_64-linux-musl.tar.gz.sha256\ntar -xzf ratum-gateway-$V-x86_64-linux-musl.tar.gz\nsudo install -m0755 ratum-gateway-$V-x86_64-linux-musl/ratum-gateway /usr/local/bin/\nratum-gateway --version</pre>', 'ARM Linux (a Raspberry Pi 5, say) is the <code>aarch64-linux-musl</code> file, a Mac the <code>macos</code> ones, Windows the <code>x86_64-windows.zip</code>. To build from source instead: <code>git clone https://github.com/iohzrd/ratum &amp;&amp; cd ratum &amp;&amp; git checkout v0.1.53 &amp;&amp; cargo build --release --bin ratum-gateway</code>.', '<h2>3. Tell the gateway about new blocks</h2>', "Add this line to your node's <code>bitcoin.conf</code> and restart the node, so the gateway switches to a new block within milliseconds instead of on its next poll:", '<pre class="cfg">blocknotify=curl -fsS -o /dev/null http://127.0.0.1:7152/NOTIFY</pre>', "<p><code>7152</code> is the gateway's <code>api.listen_port</code> below. <code>kill -USR1 &lt;pid&gt;</code> does the same, if you prefer.</p>", '<p><b>Keep data spam out of your blocks.</b> Your node chooses the transactions, and stock Knots 29.4.2 mines the large fake-multisig data transactions that have been filling blocks. This line in <code>bitcoin.conf</code> refuses them:</p>', '<pre class="cfg">maxscriptsize=589</pre>', '<p>Ordinary payments are untouched. It also declines very large multisig spends (about 5-of-7 and up), which other nodes still mine. It is your node and your choice.</p>', '<h2>4. The config</h2>', "Save this as <code>datum_gateway_config.json</code>. It is the C gateway's file, so an existing one works as it stands once the <code>datum</code> section points here. The pubkey is ours, live from the pool.", '<pre class="cfg" id="ratum-config">{\n  &quot;bitcoind&quot;: {\n    &quot;rpcurl&quot;: &quot;http://127.0.0.1:8332&quot;,\n    &quot;rpccookiefile&quot;: &quot;/home/YOU/.bitcoin/.cookie&quot;,\n    &quot;work_update_seconds&quot;: 40,\n    &quot;notify_fallback&quot;: true\n  },\n  &quot;stratum&quot;: {\n    &quot;listen_addr&quot;: &quot;0.0.0.0&quot;,\n    &quot;listen_port&quot;: 23334,\n    &quot;vardiff_min&quot;: 4096,\n    &quot;require_address_username&quot;: true\n  },\n  &quot;mining&quot;: {\n    &quot;pool_address&quot;: &quot;YOUR_XBT_ADDRESS&quot;,\n    &quot;coinbase_tag_primary&quot;: &quot;Lazarus&quot;,\n    &quot;coinbase_tag_secondary&quot;: &quot;YOUR_GATEWAY_NAME&quot;\n  },\n  &quot;api&quot;: {\n    &quot;listen_addr&quot;: &quot;127.0.0.1&quot;,\n    &quot;listen_port&quot;: 7152,\n    &quot;admin_password&quot;: &quot;CHANGE_ME&quot;,\n    &quot;miner_listen_addr&quot;: &quot;127.0.0.1&quot;,\n    &quot;miner_listen_port&quot;: 8000\n  },\n  &quot;datum&quot;: {\n    &quot;pool_host&quot;: &quot;datum.lazarus-xbt.xyz&quot;,\n    &quot;pool_port&quot;: 28915,\n    &quot;pool_pubkey&quot;: &quot;29120606bbbfdeb0dcb259d13ed1fba9e6ff198ff6a0152cffb7608dc1c266bd17532393738aee7edf9aa0c9ec93b835256971f186da878f77fb3ed273dff30a&quot;,\n    &quot;pool_url&quot;: &quot;https://pool.lazarus-xbt.xyz&quot;,\n    &quot;pool_pass_workers&quot;: true,\n    &quot;pool_pass_full_users&quot;: true,\n    &quot;pooled_mining_only&quot;: true\n  }\n}</pre>', '<ul><li><code>datum</code>: our host, port and pool pubkey. The pubkey pins the connection: a gateway given the wrong one gets no session and serves no work, which we checked. <code>pool_url</code> only puts a link to our site on the gateway\'s status page.</li><li><code>mining.pool_address</code>: <b>your</b> address. While the gateway is connected, every coinbase it builds pays our split and our pool output, whatever this says, so it never changes what you earn. It is only paid on work mined while the gateway has lost the pool, see step 7.</li><li><code>coinbase_tag_secondary</code>: your gateway\'s name. It is what our <a href="#gateways">Gateways</a> table shows. <code>coinbase_tag_primary</code> is used only when the pool is unreachable; while connected, the gateway writes our tag.</li><li><code>pool_pass_full_users: true</code>: each miner behind the gateway is paid at the address in its own username. Several people can share one gateway.</li><li><code>require_address_username: true</code>: the gateway refuses a worker whose username does not start with an address, instead of mining for a name nobody can pay.</li><li><code>vardiff_min: 4096</code>: where new sessions start. Faster machines climb from there.</li><li><code>admin_password</code> guards the status and settings pages on port 7152. They use plain HTTP Basic auth, so keep <code>listen_addr</code> on <code>127.0.0.1</code> or a private network.</li></ul>', '<h2>5. Start it, and point your ASICs at it</h2>', '<p><code>ratum-gateway -c datum_gateway_config.json</code>. The log says <code>DATUM pool configuration: … tag "Lazarus"</code> within a second or two, then <code>Stratum job … ready (full): … coinbaser outputs, pooled</code>. To keep it running, a systemd unit:</p>', '<pre class="cfg">[Unit]\nDescription=ratum-gateway (DATUM gateway for Lazarus Pool)\nAfter=network-online.target bitcoind.service\n\n[Service]\nUser=YOU\nExecStart=/usr/local/bin/ratum-gateway -c /home/YOU/ratum/datum_gateway_config.json\nRestart=always\nRestartSec=5\n\n[Install]\nWantedBy=multi-user.target</pre>', 'On each ASIC: pool URL <code>stratum+tcp://GATEWAY-LAN-IP:23334</code> (the machine running the gateway, not our host), username <code>bc1…youraddress.worker.tip1</code>, password <code>x</code>. The <code>.tip1</code> at the end tips the pool 1% of what that machine earns; the pool fee on your own gateway is 0%, the tip is optional, and leaving <code>.tip1</code> off tips nothing. Our DATUM port, 28915, talks only to gateways; an ASIC pointed there gets nothing.', '<h2>6. Check that we see it</h2>', '<ul><li>Our <a href="#gateways">Gateways</a> table lists it within a minute as <b>Ratum gateway</b> with its version and commit, under your secondary tag. The state turns to <i>hashing</i> after the first accepted share.</li><li>Your address appears under <a href="#miners">Miners</a> and in the <a href="#payout">next payout</a> once its work is in the window. Look it up at <code>pool.lazarus-xbt.xyz/#bc1…</code>.</li><li><code>/api/gateways</code> carries the same row, with <code>software: {"name": "ratum-gateway", …}</code>, and the <a href="https://mcp.lazarus-xbt.xyz" target="_blank" rel="noreferrer">Lazarus MCP</a> tool <code>gateway_status</code> answers "is my gateway connected" by name.</li><li>The gateway\'s own page, <code>http://127.0.0.1:7152/</code>, shows the pool connection, the split it holds and every connected miner.</li></ul>', '<h2>7. When the pool is unreachable</h2>', "Every Ratum release we tested does the same thing when it loses the pool, whether the Prime restarts or the network drops: for the first 12 to 26 seconds it keeps your miners busy on work it builds alone, a coinbase paying <code>mining.pool_address</code> and nobody else. Then it disconnects them, and they reconnect by themselves once the pool is back. A block found in that gap is not a pool block: we never see it, so nobody in the window is paid from it. That is why <code>pool_address</code> should be <b>your</b> address. Then such a block pays you, which is fair, since it was your work. Point it at ours and it would land in the pool's wallet with nobody's name on it. We restart the Prime rarely and right after a block, and we have reported the gap to Ratum's author.", '<h2>8. Troubleshooting</h2>', "<ul><li><code>connecting to DATUM pool datum-beta1.mine.ocean.xyz</code><br>The <code>datum</code> section is missing or misspelled, so Ratum fell back to its built-in default (OCEAN). Set <code>pool_host</code>, <code>pool_port</code> and <code>pool_pubkey</code> exactly as above.</li><li><code>DATUM connection ended</code> straight after connecting, and no gateway row on our site<br>Wrong <code>pool_pubkey</code>. The handshake is sealed to our key, so a key from another pool (or an old copy) is refused before any work flows. Copy the key from the Connect section again.</li><li><code>no work is served until it connects</code> / <code>disconnecting stratum clients</code><br><code>pooled_mining_only</code> is on (keep it on) and the gateway cannot reach <code>datum.lazarus-xbt.xyz:28915</code>. Check outbound TCP 28915 and DNS. Miners reconnect by themselves once it is back.</li><li>Miners connect but never get a job<br>The node is still syncing, or it is not a BLAKE2b Knots: Ratum serves nothing until the node's template lists the <code>!blake2b</code> rule. Run Bitcoin Knots 29.4.2 for this chain and wait for it to catch up.</li><li><code>Address already in use</code> at start<br>Something else holds a port. Ratum also opens a miner lookup port, <code>api.miner_listen_port</code>, 8000 by default; move it or the API port.</li><li>Authorization refused for a worker<br><code>require_address_username</code> is doing its job: the part before the first <code>.</code> is not an address. Use <code>bc1…youraddress.worker</code>. Without that check the share is accepted and credited to a name nobody can be paid for.</li><li>A few <code>bad-coinbase-outputs</code> or stale rejects on our Gateways table<br>Normal right after the Prime restarts or the tip moves: jobs from before carry an older split. They clear in seconds and no credit is lost.</li><li>Blocks the chain rejects, or your gateway refused with a note about #419<br>Your node is older than Knots 29.4.2 and does not know the long coinbase maturity rule. Upgrade the node and reconnect; the refusal lifts on its own.</li></ul>", '<h2>9. Switching to Ratum, or to Lazarus</h2>', '<p><b>From the stock C gateway</b> (CONVOY, iohzrd, FlyTheElephant or StartOS): stop <code>datum_gateway</code>, start <code>ratum-gateway -c</code> with the same file, and add <code>api.miner_listen_port</code> if something already uses 8000. Your earnings follow your address, not the gateway, so the work already in the window stays yours. The new gateway has a new key, so it shows as a new row on our Gateways table and the old one goes offline.</p>', "<p><b>From another pool's Ratum config</b> (Omega, B2Pool, P2Block, AlphaPool): change only the <code>datum</code> section to the host, port and pubkey above, and <code>pool_url</code> if you set it. A secondary tag that names another pool's public gateway means nothing here and can stay or go. P2Block's fork has a solo mode: set <code>mining.solo</code> to <code>false</code>, or the gateway never talks to a pool. AlphaPool's port 28916 and its key do not work here; ours is 28915.</p>", '<p><b>Back again</b> is the same edit in reverse. Nothing is locked in: the work you did here is paid by the blocks we find while it is in the window.</p>', '<h2>What we measured</h2>', '<div class="seo-table"><table>\n        <caption>ratum-gateway against Lazarus Prime: regtest, 27 September 2026 (XBT-082), and the live Prime\'s own counters</caption>\n        <thead><tr><th scope="col">Build</th><th scope="col">Blocks, payees</th><th scope="col">Pool-only full work</th><th scope="col">Pool lost</th></tr></thead>\n        <tbody>\n        <tr><th scope="row">iohzrd 0.1.28</th><td>5 of 5 <code>split</code>, 13–14 payees</td><td>4 ms of 222 s<br>live 0.020%</td><td>unpooled 18 s</td></tr>\n        <tr><th scope="row">iohzrd 0.1.39</th><td>10 of 10 <code>split</code>, 13–15 payees</td><td>0 ms of 230 s<br>live 0.030%</td><td>unpooled 26 s</td></tr>\n        <tr><th scope="row">iohzrd 0.1.53 (latest release)</th><td>7 of 7 <code>split</code>, 13–15 payees</td><td>3 ms of 229 s<br>live 0.084% (few shares yet)</td><td>unpooled 17 s</td></tr>\n        <tr><th scope="row">iohzrd master 0.1.54</th><td>9 of 9 <code>split</code>, 13–15 payees</td><td>6 ms of 227 s<br>live —</td><td>unpooled 19 s</td></tr>\n        <tr><th scope="row">B2Pool fork (ocminer) 0.1.25</th><td>9 of 9 <code>split</code>, 13–15 payees</td><td>9 ms of 227 s<br>live 0.000% (few shares)</td><td>unpooled 19 s</td></tr>\n        <tr><th scope="row">P2Block fork 0.1.29</th><td>7 of 7 <code>split</code>, 13–15 payees</td><td>6 ms of 232 s<br>live —</td><td>unpooled 20 s</td></tr>\n        </tbody>\n      </table></div>', 'How: a Bitcoin Knots 29.4.2 regtest chain with BLAKE2b and the long coinbase maturity rule, a copy of our Prime (the build the pool runs), each gateway build and two CPU miners, about eight minutes per build with transactions in every template and a rival finding a block every 15 seconds. Checked: the pubkey pins the connection, each block booked <code>split</code> pays on chain exactly what its record says, the DATUM fee path, <code>address.worker</code> and <code>address~tag.worker</code> usernames, a restart of the Prime, and no refusal of any kind. "Live" is the share of accepted shares on a full job paying only the pool, from our Prime\'s own counters over every connected gateway of that version. The iohzrd C gateway sits at 0.018% on the same count. We re-run the same test on each Ratum release and update this table.'])
_RATUM_INTRO_ZH = ('用 Ratum 网关在 Lazarus 挖矿', ['<p><code>ratum-gateway</code> 是 <a href="https://github.com/iohzrd/ratum" target="_blank" rel="noreferrer">iohzrd 用 Rust 重写的 DATUM 网关</a>：一个静态二进制文件，与 C 版网关用同一个 <code>datum_gateway_config.json</code>，并自带状态页。Lazarus 直接接受它，不需要补丁、特殊设置或审批。它和本站其他自建 DATUM 网关一样：0% 手续费。2026 年 9 月 27 日，连接 Lazarus 的网关中有 19 个在跑它，版本从 0.1.23 到 0.1.53。</p>', '每一条已发布的版本线，我们都先在测试链上对接自家 Prime 实测过，才说它能用。逐个版本的结果见文末表格。简短结论：用最新的正式版，也就是本指南安装的版本。', '<h2>1. 你需要</h2>', '<ul><li>本链的 <b>Bitcoin Knots 29.4.2</b>，完全同步，开启 <code>server=1</code>。它负责构建你的区块模板；29.4.2 是第一个认识长 coinbase 成熟期规则（自区块 973,440 起为共识）的版本，更旧的节点会构建被全网拒绝的区块。见<a href="https://lazarus-xbt.xyz/learn/">本链说明</a>。</li><li>一台常开的机器：Linux、macOS 或 Windows，64 位，x86 或 ARM。网关本身很小；节点裁剪后约需 20 GB。</li><li>一个本链收款地址，来自只在本链使用的钱包。</li><li>与网关在同一网络中的 BLAKE2b 矿机（任何 Siacoin 矿机）。</li></ul>', '<h2>2. 安装 ratum-gateway</h2>', '从 <a href="https://github.com/iohzrd/ratum/releases" target="_blank" rel="noreferrer">github.com/iohzrd/ratum/releases</a> 下载适合你机器的版本并核对校验和。64 位 Linux：', '<pre class="cfg">V=0.1.53\ncurl -fsSLO https://github.com/iohzrd/ratum/releases/download/v$V/ratum-gateway-$V-x86_64-linux-musl.tar.gz\ncurl -fsSLO https://github.com/iohzrd/ratum/releases/download/v$V/ratum-gateway-$V-x86_64-linux-musl.tar.gz.sha256\nsha256sum -c ratum-gateway-$V-x86_64-linux-musl.tar.gz.sha256\ntar -xzf ratum-gateway-$V-x86_64-linux-musl.tar.gz\nsudo install -m0755 ratum-gateway-$V-x86_64-linux-musl/ratum-gateway /usr/local/bin/\nratum-gateway --version</pre>', 'ARM Linux（例如树莓派 5）用 <code>aarch64-linux-musl</code> 文件，Mac 用 <code>macos</code> 文件，Windows 用 <code>x86_64-windows.zip</code>。也可以从源码编译：<code>git clone https://github.com/iohzrd/ratum &amp;&amp; cd ratum &amp;&amp; git checkout v0.1.53 &amp;&amp; cargo build --release --bin ratum-gateway</code>。', '<h2>3. 让网关及时知道新区块</h2>', '在节点的 <code>bitcoin.conf</code> 里加上这一行并重启节点，这样出新块时网关几毫秒内就切换，而不是等下一次轮询：', '<pre class="cfg">blocknotify=curl -fsS -o /dev/null http://127.0.0.1:7152/NOTIFY</pre>', '<p><code>7152</code> 是下面配置里网关的 <code>api.listen_port</code>。也可以用 <code>kill -USR1 &lt;pid&gt;</code>，效果相同。</p>', '<p><b>把垃圾数据挡在你的区块之外。</b>选交易的是你的节点，而原版 Knots 29.4.2 会打包近来占满区块的大型伪多签数据交易。在 <code>bitcoin.conf</code> 里加上这一行即可拒绝它们：</p>', '<pre class="cfg">maxscriptsize=589</pre>', '<p>正常转账不受影响。这个设置也会拒绝非常大的多签花费（大约 5-of-7 及以上），其他节点仍会打包它们。节点是你的，由你决定。</p>', '<h2>4. 配置文件</h2>', '保存为 <code>datum_gateway_config.json</code>。它就是 C 版网关的配置文件，所以已有的文件只要把 <code>datum</code> 段指向这里就能直接用。公钥是本矿池的，来自矿池实时数据。', '<pre class="cfg" id="ratum-config">{\n  &quot;bitcoind&quot;: {\n    &quot;rpcurl&quot;: &quot;http://127.0.0.1:8332&quot;,\n    &quot;rpccookiefile&quot;: &quot;/home/YOU/.bitcoin/.cookie&quot;,\n    &quot;work_update_seconds&quot;: 40,\n    &quot;notify_fallback&quot;: true\n  },\n  &quot;stratum&quot;: {\n    &quot;listen_addr&quot;: &quot;0.0.0.0&quot;,\n    &quot;listen_port&quot;: 23334,\n    &quot;vardiff_min&quot;: 4096,\n    &quot;require_address_username&quot;: true\n  },\n  &quot;mining&quot;: {\n    &quot;pool_address&quot;: &quot;YOUR_XBT_ADDRESS&quot;,\n    &quot;coinbase_tag_primary&quot;: &quot;Lazarus&quot;,\n    &quot;coinbase_tag_secondary&quot;: &quot;YOUR_GATEWAY_NAME&quot;\n  },\n  &quot;api&quot;: {\n    &quot;listen_addr&quot;: &quot;127.0.0.1&quot;,\n    &quot;listen_port&quot;: 7152,\n    &quot;admin_password&quot;: &quot;CHANGE_ME&quot;,\n    &quot;miner_listen_addr&quot;: &quot;127.0.0.1&quot;,\n    &quot;miner_listen_port&quot;: 8000\n  },\n  &quot;datum&quot;: {\n    &quot;pool_host&quot;: &quot;datum.lazarus-xbt.xyz&quot;,\n    &quot;pool_port&quot;: 28915,\n    &quot;pool_pubkey&quot;: &quot;29120606bbbfdeb0dcb259d13ed1fba9e6ff198ff6a0152cffb7608dc1c266bd17532393738aee7edf9aa0c9ec93b835256971f186da878f77fb3ed273dff30a&quot;,\n    &quot;pool_url&quot;: &quot;https://pool.lazarus-xbt.xyz&quot;,\n    &quot;pool_pass_workers&quot;: true,\n    &quot;pool_pass_full_users&quot;: true,\n    &quot;pooled_mining_only&quot;: true\n  }\n}</pre>', '<ul><li><code>datum</code>：我们的主机、端口和矿池公钥。公钥锁定这条连接：填错公钥的网关拿不到会话，也不下发任何工作——我们实测过。<code>pool_url</code> 只是在网关状态页上放一个指向本站的链接。</li><li><code>mining.pool_address</code>：填<b>你自己</b>的地址。网关与矿池连接期间，它构建的每个 coinbase 都支付我们的分配和矿池输出，与这里填什么无关，所以不影响你的收入。只有在网关与矿池失联期间挖出的工作才会付到这里，见第 7 步。</li><li><code>coinbase_tag_secondary</code>：你的网关名称，也就是本站<a href="#gateways">网关</a>表显示的名字。<code>coinbase_tag_primary</code> 只在连不上矿池时使用；连接期间网关写入的是我们的标签。</li><li><code>pool_pass_full_users: true</code>：网关后面的每台矿机按它自己用户名里的地址收款，多人可以共用一个网关。</li><li><code>require_address_username: true</code>：用户名不以地址开头的矿工会被网关拒绝，而不是替一个谁也收不到钱的名字挖矿。</li><li><code>vardiff_min: 4096</code>：新会话的起始难度，更快的机器会从这里往上调。</li><li><code>admin_password</code> 保护 7152 端口上的状态页和设置页。它们用的是普通 HTTP Basic 认证，所以请把 <code>listen_addr</code> 保持在 <code>127.0.0.1</code> 或内网。</li></ul>', '<h2>5. 启动网关，把矿机指向它</h2>', '<p><code>ratum-gateway -c datum_gateway_config.json</code>。一两秒内日志会出现 <code>DATUM pool configuration: … tag "Lazarus"</code>，接着是 <code>Stratum job … ready (full): … coinbaser outputs, pooled</code>。要让它常驻，可以用 systemd：</p>', '<pre class="cfg">[Unit]\nDescription=ratum-gateway (DATUM gateway for Lazarus Pool)\nAfter=network-online.target bitcoind.service\n\n[Service]\nUser=YOU\nExecStart=/usr/local/bin/ratum-gateway -c /home/YOU/ratum/datum_gateway_config.json\nRestart=always\nRestartSec=5\n\n[Install]\nWantedBy=multi-user.target</pre>', '每台矿机：矿池地址 <code>stratum+tcp://网关局域网IP:23334</code>（运行网关的那台机器，不是我们的主机），用户名 <code>bc1…你的地址.矿工名.tip1</code>，密码 <code>x</code>。末尾的 <code>.tip1</code> 表示把这台矿机收益的 1% 作为小费给矿池；通过自己的网关挖矿手续费为 0%，小费完全自愿，去掉 <code>.tip1</code> 就不给。我们的 DATUM 端口 28915 只和网关通信，矿机指向那里什么也拿不到。', '<h2>6. 确认我们看到了它</h2>', '<ul><li>一分钟内，本站<a href="#gateways">网关</a>表会以 <b>Ratum 网关</b> 列出它，带版本号和提交号，名称是你的 secondary 标签。第一个份额被接受后，状态变为「在算」。</li><li>工作进入窗口后，你的地址会出现在<a href="#miners">矿工</a>和<a href="#payout">下次付款</a>里。可以在 <code>pool.lazarus-xbt.xyz/#bc1…</code> 查询。</li><li><code>/api/gateways</code> 里有同一行数据，带 <code>software: {"name": "ratum-gateway", …}</code>；<a href="https://mcp.lazarus-xbt.xyz" target="_blank" rel="noreferrer">Lazarus MCP</a> 的 <code>gateway_status</code> 工具可以按名称回答「我的网关连上了吗」。</li><li>网关自己的页面 <code>http://127.0.0.1:7152/</code> 显示矿池连接、它手里的分配，以及每台已连接的矿机。</li></ul>', '<h2>7. 连不上矿池时</h2>', '我们测试过的每个 Ratum 版本，在与矿池失联时（无论是 Prime 重启还是网络中断）行为都一样：最初 12 到 26 秒里，它继续让你的矿机算它自己构建的工作，coinbase 只付给 <code>mining.pool_address</code>。之后才断开矿机，矿池恢复后矿机会自动重连。在这段空档里找到的区块不是矿池区块：我们看不到它，窗口里的任何人都不会从中得到付款。所以 <code>pool_address</code> 应该填<b>你自己</b>的地址：这样的区块付给你，这很公平，因为那是你的工作。如果填我们的地址，它会落进矿池钱包，却记不到任何人名下。我们很少重启 Prime，而且只在出块之后立刻重启；这个空档也已报告给 Ratum 的作者。', '<h2>8. 故障排查</h2>', '<ul><li><code>connecting to DATUM pool datum-beta1.mine.ocean.xyz</code><br><code>datum</code> 段缺失或拼错，Ratum 退回了内置默认值（OCEAN）。按上面的配置填好 <code>pool_host</code>、<code>pool_port</code> 与 <code>pool_pubkey</code>。</li><li>刚连上就 <code>DATUM connection ended</code>，本站也看不到你的网关<br><code>pool_pubkey</code> 不对。握手是用我们的公钥加密的，别家矿池的公钥（或旧的副本）在任何工作开始之前就会被拒绝。请从“接入”一节重新复制公钥。</li><li><code>no work is served until it connects</code> / <code>disconnecting stratum clients</code><br>开着 <code>pooled_mining_only</code>（请保持开启），而网关连不上 <code>datum.lazarus-xbt.xyz:28915</code>。检查出站 TCP 28915 和 DNS。恢复后矿机会自动重连。</li><li>矿机能连上，但一直收不到任务<br>节点还在同步，或者不是 BLAKE2b 版 Knots：节点模板里没有 <code>!blake2b</code> 规则之前，Ratum 不下发任何工作。请为本链运行 Bitcoin Knots 29.4.2 并等它同步完成。</li><li>启动时 <code>Address already in use</code><br>有别的程序占了端口。Ratum 还会开一个矿工查询端口 <code>api.miner_listen_port</code>（默认 8000）；改掉它或 API 端口即可。</li><li>某个矿工的授权被拒<br>这是 <code>require_address_username</code> 在起作用：第一个 <code>.</code> 之前的部分不是地址。请用 <code>bc1…你的地址.矿工名</code>。不开这个检查的话，份额会被接受，但记在一个谁也收不到钱的名字上。</li><li>本站网关表上有少量 <code>bad-coinbase-outputs</code> 或过期拒绝<br>Prime 刚重启或链上出了新块之后属正常：之前的任务带的是旧的分配。几秒内消失，不会损失任何记账。</li><li>链拒绝你的区块，或网关因 #419 被拒<br>你的节点早于 Knots 29.4.2，不认识长 coinbase 成熟期规则。升级节点后重连，拒绝会自动解除。</li></ul>', '<h2>9. 换用 Ratum，或换到 Lazarus</h2>', '<p><b>从 C 版网关</b>（CONVOY、iohzrd、FlyTheElephant 或 StartOS）：停掉 <code>datum_gateway</code>，用同一个文件启动 <code>ratum-gateway -c</code>；如果 8000 端口已被占用，再加上 <code>api.miner_listen_port</code>。收益跟着地址走，不跟着网关走，所以已在窗口里的工作仍然是你的。新网关有新的密钥，会在本站网关表上显示为新的一行，旧的那行变为离线。</p>', '<p><b>从别家矿池的 Ratum 配置</b>（Omega、B2Pool、P2Block、AlphaPool）：只改 <code>datum</code> 段，换成上面的主机、端口和公钥；如果设置了 <code>pool_url</code> 也一并改掉。指向别家公共网关的 secondary 标签在这里没有意义，留着或删掉都行。P2Block 的分支有 solo 模式：把 <code>mining.solo</code> 设为 <code>false</code>，否则网关根本不连矿池。AlphaPool 的 28916 端口和它的公钥在这里无效，我们的是 28915。</p>', '<p><b>换回去</b>就是反过来改。没有任何锁定：你在这里做的工作，只要还在窗口里，就由我们找到的区块支付。</p>', '<h2>我们实测了什么</h2>', '<div class="seo-table"><table>\n        <caption>ratum-gateway 对接 Lazarus Prime：regtest 实测（2026 年 9 月 27 日，XBT-082）与线上 Prime 的计数</caption>\n        <thead><tr><th scope="col">版本</th><th scope="col">区块、收款人</th><th scope="col">只付矿池的完整工作</th><th scope="col">失联时</th></tr></thead>\n        <tbody>\n        <tr><th scope="row">iohzrd 0.1.28</th><td>5 / 5 记为 <code>split</code>，13–14 个收款人</td><td>4 毫秒 / 222 秒<br>线上 0.020%</td><td>不经矿池 18 秒</td></tr>\n        <tr><th scope="row">iohzrd 0.1.39</th><td>10 / 10 记为 <code>split</code>，13–15 个收款人</td><td>0 毫秒 / 230 秒<br>线上 0.030%</td><td>不经矿池 26 秒</td></tr>\n        <tr><th scope="row">iohzrd 0.1.53（最新正式版）</th><td>7 / 7 记为 <code>split</code>，13–15 个收款人</td><td>3 毫秒 / 229 秒<br>线上 0.084% (份额尚少)</td><td>不经矿池 17 秒</td></tr>\n        <tr><th scope="row">iohzrd master 0.1.54</th><td>9 / 9 记为 <code>split</code>，13–15 个收款人</td><td>6 毫秒 / 227 秒<br>线上 —</td><td>不经矿池 19 秒</td></tr>\n        <tr><th scope="row">B2Pool 分支（ocminer）0.1.25</th><td>9 / 9 记为 <code>split</code>，13–15 个收款人</td><td>9 毫秒 / 227 秒<br>线上 0.000% (份额尚少)</td><td>不经矿池 19 秒</td></tr>\n        <tr><th scope="row">P2Block 分支 0.1.29</th><td>7 / 7 记为 <code>split</code>，13–15 个收款人</td><td>6 毫秒 / 232 秒<br>线上 —</td><td>不经矿池 20 秒</td></tr>\n        </tbody>\n      </table></div>', '方法：一条启用 BLAKE2b 与长 coinbase 成熟期规则的 Bitcoin Knots 29.4.2 regtest 链、一份我们的 Prime（与矿池运行的版本相同）、每个网关版本，以及两台 CPU 矿机；每个版本约八分钟，每个模板都带交易，另有对手每 15 秒出一个块。检查项：公钥锁定连接；每个记为 <code>split</code> 的区块在链上的支付与记录完全一致；DATUM 费率路径；<code>地址.矿工名</code> 与 <code>地址~标签.矿工名</code> 用户名；Prime 重启；以及没有任何拒绝。「线上」是在只付给矿池的完整任务上被接受的份额所占比例，取自我们 Prime 对该版本所有已连接网关的计数。iohzrd C 版网关按同一口径为 0.018%。每个 Ratum 新版本我们都会重跑同一套测试并更新此表。'])

_SEO_INTRO = {
    # Chinese only. The English homepage keeps the hero as its <h1>; /zh/ needs Chinese copy in the
    # markup itself rather than relying on the browser to translate it after load.
    "/": {
        "zh": ("Lazarus Pool：用 Siacoin 矿机挖比特币", [
            "Lazarus Pool 挖的是比特币。XBT 和 BTCB2 是代码，blake2b 是工作量证明，所以 Siacoin 矿机能在这里挖。",
            "任何能挖 Siacoin 的 ASIC 都能挖这条链——同为 BLAKE2b，原厂固件即可，不用换硬件。把矿机指向 <b>stratum+tcp://stratum.lazarus-xbt.xyz:23334</b>，用户名填你的收款地址，密码填 <code>x</code>。没有账户，不用注册。",
            "支付走 TIDES 拆分 coinbase：矿池找到区块时，窗口内每个地址都成为该区块的一个输出，直接付到你的地址。没有矿池余额、不用提现（低于 0.01 XBT 的输出会结转到下一笔，自己的网关出块时则在该块内支付），矿池也从不持有你的币。自建 DATUM 网关 0% 手续费。",
            "<a href=\"/zh/connect\">如何开始挖</a> · <a href=\"/zh/hardware\">哪些矿机能用</a> · <a href=\"/zh/calculator\">收益计算器</a> · <a href=\"/zh/pools\">各矿池对比</a> · <a href=\"/zh/self-cap\">为什么我们把 stratum 限制在 15%</a>",
        ]),
    },
    "/bip110": {
        "en": ("BIP-110 and BLAKE2b: what actually forked", [
            "BIP-110 is a Bitcoin proposal to restrict non-financial data in transactions for a year. It asked for 55% of hashrate to signal support and peaked near 2.6%, and nodes running it began rejecting blocks that did not signal at height 961,632 on 8 August 2026. That is the moment the chain split: the large SHA-256 miners that would not signal kept their own chain, and that chain is the SHA-256 fork.",
            "The proof-of-work change is a separate, later decision. On 30 August 2026 Bitcoin moved from SHA-256d to BLAKE2b with a Sia-style header: block 961,639 was the last SHA-256d block and 961,640 the first BLAKE2b one. Everything else is still Bitcoin — the 21 million cap, the halving schedule, script, addresses, and every block of history before the split.",
            "So \u201cBIP-110\u201d is what people call this chain, but BLAKE2b is what decides your hardware. Any ASIC built for Siacoin mines here on stock firmware; no SHA-256 machine can produce a valid share at all. Because the pre-split history is shared with the SHA-256 fork, generate a fresh address for this chain and keep keys that hold coins on that fork well clear. Lazarus Pool mines it with <a href=\"/how\">TIDES payouts in the coinbase</a> and a 0% fee through your own DATUM gateway.",
        ]),
        "zh": ("BIP-110 与 BLAKE2b：到底分叉了什么", [
            "BIP-110 是一项比特币提案，主张在一年内限制交易中的非金融数据。它需要 55% 的算力表态支持，最高只到约 2.6%；运行它的节点从 2026 年 8 月 8 日、961,632 高度起开始拒绝不表态的区块——那一刻链就分开了。不肯表态的大型 SHA-256 矿工留在了自己的链上，那条链就是 SHA-256 分叉链。",
            "改工作量证明是后来的另一个决定。2026 年 8 月 30 日，比特币从 SHA-256d 换成了 BLAKE2b（Sia 风格区块头）：961,639 是最后一个 SHA-256d 区块，961,640 是第一个 BLAKE2b 区块。其余部分仍是比特币——2100 万上限、减半周期、脚本、地址，以及分叉前的全部历史。",
            "所以「BIP-110」是大家对这条链的称呼，但真正决定你用什么硬件的是 BLAKE2b。任何为 Siacoin 而造的 ASIC 用原厂固件就能在这里挖矿；SHA-256 机器根本产不出有效份额。由于分叉前的历史与 SHA-256 分叉链共享，请为本链另生成新地址，在该分叉链上持币的私钥务必远离。Lazarus Pool 用 <a href=\"/how\">TIDES 在 coinbase 内支付</a>，自建 DATUM 网关手续费 0%。",
        ]),
    },
    "/hardware": {
        "en": ("Siacoin BLAKE2b ASICs that mine Bitcoin XBT", [
            "Any ASIC that can mine Siacoin can mine Bitcoin XBT, because both are BLAKE2b — no firmware change, no new hardware. Goldshell's SC series, iBeLink's BM-S3, BM-S3+ and BM-N3, and the Antminer A3 all connect and start hashing. SHA-256 machines cannot: an S19, S21 or Whatsminer will never produce a valid share on this chain.",
            "The list below is BT-Miners' BTCB2 collection with their prices, turned into estimated XBT and dollars per day at current difficulty and price, through your own DATUM gateway at 0% fee. Electricity is not in those numbers. Click any machine to open its page on BT-Miners. Lazarus Pool is not responsible for BT-Miners' customer support or quality of service. Renting instead of buying: <a href=\"/rentals\">BLAKE2b rigs on RouteHash</a>, pointed at your own DATUM gateway.",
        ]),
        "zh": ("能挖比特币 XBT 的 Siacoin BLAKE2b 矿机", [
            "任何能挖 Siacoin 的 ASIC 都能挖比特币 XBT，因为两者同为 BLAKE2b——不用换固件，也不用换硬件。金贝 SC 系列、iBeLink BM-S3 / BM-S3+ / BM-N3、蚂蚁 A3 都能直接连上开始工作。SHA-256 机器不行：S19、S21 或神马在本链永远产不出有效份额。",
            "下面的列表来自 BT-Miners 的 BTCB2 系列，价格是他们的，并按当前难度与价格换算成每日 XBT 与美元估算，走你自己的 DATUM 网关（0% 手续费）。电费不在其中。点击任意机器可打开其 BT-Miners 页面。Lazarus Pool 不对 BT-Miners 的客户支持或服务质量负责。不想买、想租：<a href=\"/rentals\">RouteHash 上的 BLAKE2b 矿机</a>，指向你自己的 DATUM 网关。",
        ]),
    },
    "/rentals": {
        "en": ("Rent BLAKE2b hashrate, pointed at your own node", [
            "RouteHash lists BLAKE2b ASICs by the hour, paid in BTC or XBT (XBT amounts here use the NonKYC BTCB2/BTC best bid). A rental is aimed at your own node: in RouteHash, add your own DATUM gateway’s stratum listener — the port on your machine, publicly reachable — as the destination. Your gateway connects to Lazarus over DATUM. This page does not name a pool endpoint as a place to send rented hashrate.",
            "Each rig shows the advertised and live hashrate, the price per TH per day, the minimum booking with the platform fee included, and what that hashrate would earn in XBT on Lazarus through your own DATUM gateway at current difficulty. Luck, transaction fees and electricity are not in the estimate. Lazarus Pool is not responsible for RouteHash. <a href=\"/hardware\">Machines for sale are listed here.</a>",
        ]),
        "zh": ("租 BLAKE2b 算力，指向你自己的节点", [
            "RouteHash 按小时挂出 BLAKE2b 矿机，租金以 BTC 或 XBT 支付（本页的 XBT 金额按 NonKYC BTCB2/BTC 最优买价估算）。租来的算力指向你自己的节点：在 RouteHash 里，把你自己的 DATUM 网关的 stratum 监听端口（在你的机器上、公网能够连到的那个端口）设为目的地。你的网关通过 DATUM 连到 Lazarus。本页不会把任何矿池端点写成租来算力的去处。",
            "每台矿机列出标称算力与实时算力、每 TH 每天的价格、含平台费的最短租期，以及这份算力按当前难度、走你自己的 DATUM 网关、在 Lazarus 上预计每天能挖到的 XBT。运气、交易费和电费都不在估算里。Lazarus Pool 不对 RouteHash 负责。<a href=\"/hardware\">在售的机器在这里。</a>",
        ]),
    },
    "/connect": {
        "en": ("How to mine Bitcoin with a Sia ASIC", [
            "You need three things: an ASIC that hashes BLAKE2b, a fresh address on this chain to be paid to, and a DATUM gateway running beside a Bitcoin Knots node. If you already own a Siacoin miner you have the first one — this is the same algorithm, so stock firmware works. The gateway is how you mine here: point its datum section at <b>datum.lazarus-xbt.xyz:28915</b> with the pool pubkey below, set your payout address, and point your miners at the gateway. Each ASIC hashes a plain BLAKE2b header with a Sia-style framing, not SHA-256d; new sessions start at difficulty 4096 and vardiff steps up toward your hashrate from there.",
            "Running your own node and gateway costs 0%, because you are building the templates yourself. Tested gateways with full configs: <a href=\"/ratum\">Ratum</a> and <a href=\"/flytheelephant\">FlyTheElephant</a>. For a longer Knots + DATUM walkthrough, use <a href=\"https://convoy.xyz/getstarted\">CONVOY’s get-started guide</a> (also in <a href=\"https://convoy.xyz/getstarted?lang=zh\">中文</a>), then come back here for this pool’s host, port, and pubkey.",
            "The public stratum, <b>stratum+tcp://stratum.lazarus-xbt.xyz:23334</b> (username your address, optionally <code>address.worker</code>; password <code>x</code>), is the donation, validation and fallback endpoint at 100%, with a 24 h / 96 h grace at 25%, then 100%. Point a miner at it to confirm it connects and submits shares while your gateway is still coming online, or as a fallback if your gateway goes down. Bitcoin Knots has announced a rule to invalidate payouts to addresses that hash through any pool's stratum, so it is not a way to be paid. Both routes land in the same TIDES window under your address, so switching keeps the accepted work you already have.",
            "One warning worth reading twice: the SHA-256 fork shares every block of history with Bitcoin up to block 961,640, so an address holding BTC on that fork should never be used here. Generate a fresh address for this chain. Payouts arrive as outputs in the coinbase of blocks the pool finds, with no balance to withdraw. Coinbase outputs normally spend after 100 confirmations; under the temporary Knots #419 rule a newly mined coin waits 6,480 confirmations, and nodes will not relay any coinbase spend below that, so a payout takes about 45 days to become spendable. <a href=\"/hardware\">Which machines work</a> · <a href=\"/how\">how the payout is calculated</a>.",
        ]),
        "zh": ("如何用 Siacoin 矿机挖比特币", [
            "你需要三样东西：一台能算 BLAKE2b 的 ASIC、一个本链专用的新收款地址，以及一个跟着 Bitcoin Knots 节点运行的 DATUM 网关。如果你已经有 Siacoin 矿机，第一样就有了——算法相同，原厂固件即可。网关才是在这里挖矿的方式：把它的 datum 配置指向 <b>datum.lazarus-xbt.xyz:28915</b> 并填入下方的矿池公钥，设置你的收款地址，再把矿机指向这个网关。矿机算的是带 Sia 风格封装的普通 BLAKE2b 区块头，不是 SHA-256d；新会话从难度 4096 起步，之后 vardiff 会朝你的算力逐步调整。",
            "自己跑节点和网关费率为 0%，因为模板是你自己构建的。实测过并附完整配置的网关：<a href=\"/zh/ratum\">Ratum</a> 和 <a href=\"/zh/flytheelephant\">FlyTheElephant</a>。更完整的 Knots + DATUM 说明见 <a href=\"https://convoy.xyz/getstarted?lang=zh\">CONVOY 入门指南（中文）</a>（<a href=\"https://convoy.xyz/getstarted\">English</a>），然后回到本页填写本池的主机、端口和公钥。",
            "公共 stratum <b>stratum+tcp://stratum.lazarus-xbt.xyz:23334</b>（用户名填你的地址，也可以写成 <code>地址.worker</code>；密码填 <code>x</code>）是捐赠、验证与后备端点，费率 100%，并有 24 小时 / 96 小时、费率为 25%、之后为 100% 的宽限期。在你的网关仍在上线时，或在网关中断时作为后备，把矿机指向它即可确认能够连接并提交份额。Bitcoin Knots 已宣布将判定通过任何矿池 stratum 出算力的地址所获付款无效，所以它不是拿得到付款的路。两条路都记入同一个 TIDES 窗口、同一个地址，所以切换不会丢掉已积累的工作量。",
            "有一条提醒值得看两遍：SHA-256 分叉链与比特币共享 961,640 高度之前的全部历史，因此在该分叉链上持有 BTC 的地址绝不可在此使用，请为本链另生成一个新地址。收益以矿池所出区块 coinbase 中的输出形式到账，没有余额需要提现。coinbase 输出通常 100 个确认后可动用；在临时的 Knots #419 规则下，新挖出的币要等 6,480 个确认（约 45 天）才能动用。<a href=\"/zh/hardware\">哪些机器能用</a> · <a href=\"/zh/how\">支付如何计算</a>。",
        ]),
    },
    "/ratum": {"en": _RATUM_INTRO_EN, "zh": _RATUM_INTRO_ZH},
    "/flytheelephant": {
        "en": ('Mine at Lazarus with the FlyTheElephant gateway', [
            '<p><a href="https://github.com/FlyTheElephant1/datum_gateway" target="_blank" rel="noreferrer">FlyTheElephant1/datum_gateway</a> is a DATUM gateway for this chain: CONVOY\'s BLAKE2b code plus FlyTheElephant\'s own work. Its <code>master</code> gives every miner the pool\'s whole payout split (the 16&nbsp;KB coinbase) and fits that coinbase to the block\'s weight and sigop limits, so a full split can never make your block invalid. It connects to Lazarus with no patch. FlyTheElephant also helps miners set up in our Discord <code>#support</code>. Thank you.</p>',
            '<p><b>1. Your node.</b> Bitcoin Knots <b>29.4.3</b> (older builds do not know the 180-day coinbase maturity rule from block 979,919 and can build blocks the network rejects), fully synced on this chain. In <code>bitcoin.conf</code>:</p>',
            '<pre><code>server=1\nblake2b_headline=8-30 NYPost Deride And Conquer\nblockmaxweight=736000\nmaxscriptsize=589\nblocknotify=killall -USR1 datum_gateway</code></pre>',
            '<p><code>blockmaxweight</code> leaves room for the split coinbase. <code>maxscriptsize=589</code> keeps the large fake-multisig data transactions out of your blocks; stock Knots mines them by default. It is your node and your choice: the setting also declines very large multisig spends (about 5-of-7 and up), which other nodes still mine. Knots\' default DNS seeds point at peers on the SHA-256 fork, so add a few <code>addnode=</code> lines from a current list for this chain (<a href="https://bitcoinxor.org/node" target="_blank" rel="noreferrer">bitcoinxor.org/node</a>, or <a href="https://convoy.xyz/getstarted" target="_blank" rel="noreferrer">CONVOY\'s guide</a>); a list pasted weeks ago rots. <code>maxtipage</code> only mattered during the slow weeks after the fork and you can leave it out once you are synced.</p>',
            "<p><b>2. Build the gateway.</b> On Debian or Ubuntu (other systems: the repo's README):</p>",
            '<pre><code>sudo apt install cmake pkgconf libcurl4-openssl-dev libjansson-dev libsodium-dev libmicrohttpd-dev psmisc\ngit clone https://github.com/FlyTheElephant1/datum_gateway\ncd datum_gateway\ncmake . &amp;&amp; make\n./datum_gateway --test\n./datum_gateway -c datum_gateway_config.json</code></pre>',
            '<p>There is also a <code>Dockerfile</code> in the repo; in Docker set <code>notify_fallback</code> to <code>false</code> and use <code>blocknotify=wget -q -O /dev/null http://datum-gateway:7152/NOTIFY</code>.</p>',
            '<p><b>3. Config.</b> A complete <code>datum_gateway_config.json</code> for Lazarus. Copy <code>pool_pubkey</code> from the DATUM tab below; set <code>pool_address</code> to your own address (it only receives value on work that is not pooled); point <code>rpccookiefile</code> or <code>rpcuser</code>/<code>rpcpassword</code> at your node.</p>',
            '<pre><code>{\n  &quot;bitcoind&quot;: {\n    &quot;rpccookiefile&quot;: &quot;/home/you/.bitcoin/.cookie&quot;,\n    &quot;rpcurl&quot;: &quot;http://127.0.0.1:8332&quot;,\n    &quot;notify_fallback&quot;: true\n  },\n  &quot;stratum&quot;: { &quot;listen_port&quot;: 23334, &quot;vardiff_min&quot;: 4096 },\n  &quot;mining&quot;: {\n    &quot;pool_address&quot;: &quot;bc1q…your address&quot;,\n    &quot;coinbase_tag_primary&quot;: &quot;Lazarus&quot;,\n    &quot;coinbase_tag_secondary&quot;: &quot;your name or rig&quot;\n  },\n  &quot;api&quot;: { &quot;listen_port&quot;: 7152, &quot;admin_password&quot;: &quot;choose one&quot; },\n  &quot;logger&quot;: { &quot;log_level_console&quot;: 2 },\n  &quot;datum&quot;: {\n    &quot;pool_host&quot;: &quot;datum.lazarus-xbt.xyz&quot;,\n    &quot;pool_port&quot;: 28915,\n    &quot;pool_pubkey&quot;: &quot;the pubkey from the DATUM tab below&quot;,\n    &quot;pool_pass_workers&quot;: true,\n    &quot;pool_pass_full_users&quot;: true,\n    &quot;pooled_mining_only&quot;: true\n  }\n}</code></pre>',
            '<p>Leave <code>vardiff_min</code> at 4096: without it stock DATUM starts every session at 16384, and Prime cannot lower that.</p>',
            "<p><b>4. Point your miners at the gateway,</b> not at us: <code>stratum+tcp://&lt;your gateway's LAN IP&gt;:23334</code>, username <code>youraddress.worker.tip1</code>, password <code>x</code>. The part before the first <code>.</code> is who gets paid. The <code>.tip1</code> at the end tips the pool 1% of what that machine earns: the pool fee here is 0%, the tip is optional, and leaving <code>.tip1</code> off tips nothing.</p>",
            '<p><b>5. Check it.</b> Within a minute your gateway shows under <a href="#gateways">Gateways</a> as <code>v0.4.1-beta/&lt;commit&gt;</code> with fee path DATUM, and your address appears under <a href="#miners">Miners</a> after its first share. The gateway\'s own dashboard is on port 7152. Its log should say <i>DATUM Server MOTD</i> with our Proverbs line; a found block shows here with its split.</p>',
            '<p><b>If it does not connect.</b> <i>DATUM not connected and configured for pooled mining only! Rejecting connection</i> means the gateway has no pool session, so it turns miners away (their firmware then fails over to their backup pool): check <code>pool_host</code>, <code>pool_port</code> and that <code>pool_pubkey</code> is the whole key from this page; a wrong key never gets past the handshake. A tip stuck at 961,639 is an old Knots or peers on the SHA-256 fork. <i>Refused</i> in the log with an upgrade message means your node built a block the chain rejected; upgrade Knots and reconnect, and it lets you back in by itself.</p>',
            '<p><b>What we measured.</b> We ran this gateway against our own Prime and Knots 29.4.2 on regtest, most recently <code>master</code> <code>280cf54</code> on 9&nbsp;October 2026, where blocks found by an Antminer A3 and by a generic miner each paid all 60 miners in the window: handshake and pubkey pinning, the split in every found block paying every miner in the window, <code>address.worker</code> and bare-address usernames, the 0% DATUM fee path, reconnects, Prime\'s template checks and refusals all pass. One thing does not, and it is shared by every C DATUM gateway today (iohzrd and CONVOY too): for a fraction of a second after each new block, and for as long as the pool\'s split is late, the gateway can hand out a job whose coinbase pays only the pool. A small patch fixes it by serving the empty subsidy-only job, or nothing, until the split is in. It is not in <code>master</code> yet (it still applies to <code>280cf54</code>), so apply it yourself: <a href="https://github.com/AwokenLazarus/Lazarus-Pool/blob/main/lazarus/patches/datum-gateway-fte-late-coinbaser.patch" target="_blank" rel="noreferrer">datum-gateway-fte-late-coinbaser.patch</a> (<code>patch -p1 &lt;</code> it before <code>cmake</code>).</p>',
        ]),
        "zh": ('用 FlyTheElephant 网关在 Lazarus 挖矿', [
            '<p><a href="https://github.com/FlyTheElephant1/datum_gateway" target="_blank" rel="noreferrer">FlyTheElephant1/datum_gateway</a> 是这条链上的一个 DATUM 网关：基于 CONVOY 的 BLAKE2b 代码，加上 FlyTheElephant 自己的改进。它的 <code>master</code> 让每台矿机都拿到矿池完整的分账（16&nbsp;KB coinbase），并按区块的 weight 和 sigop 上限裁剪这个 coinbase，所以完整分账永远不会让你的区块无效。无需任何补丁即可连接 Lazarus。FlyTheElephant 也在我们 Discord 的 <code>#support</code> 频道帮矿工配置，谢谢他。</p>',
            '<p><b>1. 节点。</b>Bitcoin Knots <b>29.4.3</b>（旧版本不认从区块 979,919 开始的 180 天 coinbase 成熟期规则，可能出网络拒绝的块），在这条链上完全同步。<code>bitcoin.conf</code> 中：</p>',
            '<pre><code>server=1\nblake2b_headline=8-30 NYPost Deride And Conquer\nblockmaxweight=736000\nmaxscriptsize=589\nblocknotify=killall -USR1 datum_gateway</code></pre>',
            '<p><code>blockmaxweight</code> 为分账 coinbase 留出空间。<code>maxscriptsize=589</code> 把大型伪多签数据交易挡在你的区块之外；原版 Knots 默认会打包它们。节点是你的，由你决定：这个设置也会拒绝非常大的多签花费（大约 5-of-7 及以上），其他节点仍会打包它们。Knots 默认的 DNS 种子指向 SHA-256 分叉链的节点，所以请从这条链的最新列表加几行 <code>addnode=</code>（<a href="https://bitcoinxor.org/node" target="_blank" rel="noreferrer">bitcoinxor.org/node</a>，或 <a href="https://convoy.xyz/getstarted?lang=zh" target="_blank" rel="noreferrer">CONVOY 的指南</a>）；几周前复制的列表会失效。<code>maxtipage</code> 只在分叉后同步缓慢的那几周有用，同步完成后可以不设。</p>',
            '<p><b>2. 编译网关。</b>Debian 或 Ubuntu 下（其他系统见仓库 README）：</p>',
            '<pre><code>sudo apt install cmake pkgconf libcurl4-openssl-dev libjansson-dev libsodium-dev libmicrohttpd-dev psmisc\ngit clone https://github.com/FlyTheElephant1/datum_gateway\ncd datum_gateway\ncmake . &amp;&amp; make\n./datum_gateway --test\n./datum_gateway -c datum_gateway_config.json</code></pre>',
            '<p>仓库里也有 <code>Dockerfile</code>；用 Docker 时把 <code>notify_fallback</code> 设为 <code>false</code>，并用 <code>blocknotify=wget -q -O /dev/null http://datum-gateway:7152/NOTIFY</code>。</p>',
            '<p><b>3. 配置。</b>下面是连接 Lazarus 的完整 <code>datum_gateway_config.json</code>。<code>pool_pubkey</code> 从下方 DATUM 标签页复制；<code>pool_address</code> 填你自己的地址（只有非矿池工作才会付到这里）；<code>rpccookiefile</code> 或 <code>rpcuser</code>/<code>rpcpassword</code> 指向你的节点。</p>',
            '<pre><code>{\n  &quot;bitcoind&quot;: {\n    &quot;rpccookiefile&quot;: &quot;/home/you/.bitcoin/.cookie&quot;,\n    &quot;rpcurl&quot;: &quot;http://127.0.0.1:8332&quot;,\n    &quot;notify_fallback&quot;: true\n  },\n  &quot;stratum&quot;: { &quot;listen_port&quot;: 23334, &quot;vardiff_min&quot;: 4096 },\n  &quot;mining&quot;: {\n    &quot;pool_address&quot;: &quot;bc1q…your address&quot;,\n    &quot;coinbase_tag_primary&quot;: &quot;Lazarus&quot;,\n    &quot;coinbase_tag_secondary&quot;: &quot;your name or rig&quot;\n  },\n  &quot;api&quot;: { &quot;listen_port&quot;: 7152, &quot;admin_password&quot;: &quot;choose one&quot; },\n  &quot;logger&quot;: { &quot;log_level_console&quot;: 2 },\n  &quot;datum&quot;: {\n    &quot;pool_host&quot;: &quot;datum.lazarus-xbt.xyz&quot;,\n    &quot;pool_port&quot;: 28915,\n    &quot;pool_pubkey&quot;: &quot;the pubkey from the DATUM tab below&quot;,\n    &quot;pool_pass_workers&quot;: true,\n    &quot;pool_pass_full_users&quot;: true,\n    &quot;pooled_mining_only&quot;: true\n  }\n}</code></pre>',
            '<p><code>vardiff_min</code> 保持 4096：不设的话原版 DATUM 每个会话从 16384 起步，Prime 无法调低。</p>',
            '<p><b>4. 矿机指向你的网关，</b>而不是我们：<code>stratum+tcp://&lt;网关的局域网 IP&gt;:23334</code>，用户名 <code>你的地址.worker.tip1</code>，密码 <code>x</code>。第一个 <code>.</code> 之前的部分就是收款地址。末尾的 <code>.tip1</code> 表示把这台矿机收益的 1% 作为小费给矿池：这里的矿池手续费是 0%，小费完全自愿，去掉 <code>.tip1</code> 就不给。</p>',
            '<p><b>5. 确认运行。</b>一分钟内你的网关会出现在 <a href="#gateways">Gateways</a>，显示为 <code>v0.4.1-beta/&lt;commit&gt;</code>、费用路径 DATUM；第一个份额之后你的地址会出现在 <a href="#miners">Miners</a>。网关自己的面板在 7152 端口。日志里应出现 <i>DATUM Server MOTD</i> 和我们的箴言；找到的区块会连同分账显示在这里。</p>',
            '<p><b>连不上时。</b>日志出现 <i>DATUM not connected and configured for pooled mining only! Rejecting connection</i>，表示网关没有矿池会话，于是拒绝矿机（矿机固件会切到备用矿池）：检查 <code>pool_host</code>、<code>pool_port</code>，以及 <code>pool_pubkey</code> 是否是本页的完整公钥；公钥错误过不了握手。区块高度卡在 961,639 说明 Knots 版本过旧或连到了 SHA-256 分叉链的节点。日志中出现带升级提示的 <i>Refused</i>，说明你的节点出过被链拒绝的区块；升级 Knots 后重连，会自动放行。</p>',
            '<p><b>我们的实测。</b>我们在 regtest 上用自己的 Prime 和 Knots 29.4.2 测试了这个网关，最近一次是 2026 年 10 月 9 日测试 <code>master</code> <code>280cf54</code>，蚂蚁 A3 和通用矿机找到的区块都付给了窗口里的全部 60 位矿工：握手与公钥校验、每个找到的区块都付给窗口里的所有矿工、<code>地址.worker</code> 与纯地址用户名、0% 的 DATUM 费用路径、断线重连、Prime 的模板检查与拒绝，全部通过。有一项没通过，而且目前所有 C 语言 DATUM 网关（包括 iohzrd 和 CONVOY）都有：每个新区块之后的片刻，以及矿池分账迟到的整个期间，网关可能下发一个只付给矿池的 coinbase 任务。一个小补丁可以修复：分账到达之前只发只含区块补贴的空任务，或者不发任务。它还没有进入 <code>master</code>（对 <code>280cf54</code> 仍可直接打上），所以请自己打上：<a href="https://github.com/AwokenLazarus/Lazarus-Pool/blob/main/lazarus/patches/datum-gateway-fte-late-coinbaser.patch" target="_blank" rel="noreferrer">datum-gateway-fte-late-coinbaser.patch</a>（在 <code>cmake</code> 之前 <code>patch -p1 &lt;</code>）。</p>',
        ]),
    },
    "/how": {
        "en": ("How Lazarus Pool pays: TIDES, inside the block itself", [
            "Your miner hashes a plain BLAKE2b header and knows nothing about any of this. Every share it sends is rebuilt into a full header and hashed again by Prime, the pool server; accepted work is credited to the address in your username and enters the TIDES window. The window holds the last eight times network difficulty of accepted work, which is days of pool work rather than a recent average.",
            "When the pool finds a block, every address in that window becomes an output of that block's coinbase, in proportion to its share of the window and less that miner's fee. A new rig starts near zero and ramps up as its work enters the window and older work ages out.",
            "Prime has already handed every gateway the same coinbase output list — the one shown under Next payout — and a share whose coinbase pays anything else is refused. So whoever's machine finds the block, that block pays the whole window. There is no pool balance to withdraw and no operator holding your coins between blocks.",
            "Lazarus Pool is the first pool confirmed to run a TIDES split coinbase on BLAKE2b Bitcoin mainnet — not on a testnet and not as a proposal, but in blocks you can open in the explorer and read the outputs of. An output under 0.01 XBT is carried forward to your next one. If the pool vanished tonight, nobody would be owed anything. <a href=\"/non-custodial\">Why there is nothing to trust</a> · <a href=\"/connect\">connect a miner</a>.",
        ]),
        "zh": ("TIDES 如何支付：在区块里直接付给你", [
            "你的矿机只是在算一个普通的 BLAKE2b 区块头，对这一切一无所知。它发出的每个份额都会被矿池服务端 Prime 重建成完整区块头并重新哈希；被接受的工作量记到你用户名里的地址上，并进入 TIDES 窗口。窗口容纳最近相当于全网难度八倍的工作量，那是好几天的矿池工作量，而不是一个近期平均值。",
            "矿池找到区块时，窗口内每个地址都会成为该区块 coinbase 的一个输出，按其窗口占比支付并扣除该矿工的手续费。新机器从接近零开始，随着新工作进入、旧工作老化而逐步爬升。",
            "Prime 早已把同一份 coinbase 输出列表发给了每个网关——就是「下一次支付」里显示的那份——凡是 coinbase 支付其他内容的份额都会被拒绝。所以无论谁的机器出块，那个区块都支付给整个窗口。没有矿池余额需要提现，区块之间也没有谁替你保管币。",
            "Lazarus Pool 是 BLAKE2b 比特币主网上第一家被确认运行 TIDES 拆分 coinbase 的矿池——不是测试网，也不是提案，而是你可以在浏览器里打开并逐条查看输出的真实区块。低于 0.01 XBT 的输出会结转到你的下一笔，自己的网关出块时则在该块内支付。哪怕矿池今晚消失，也不欠任何人。<a href=\"/zh/non-custodial\">为什么没有需要信任的对象</a> · <a href=\"/zh/connect\">接入矿机</a>。",
        ]),
    },
    "/pools": {
        "en": ("Which XBT (BTCB2) pool should you point hashrate at?", [
            "The fee is the number everyone compares first and the least interesting of the four things that actually differ between pools on this chain. The others: whether the pool ever holds your coins, whether the transaction fees in a found block reach the miners or stay with the operator, and whether the pool does anything at all to limit its own share of the network.",
            _POOL_TABLE_EN,
            "Read that honestly and our public stratum is the expensive one: a donation, validation and fallback endpoint at 100%, with a 24 h / 96 h grace at 25%, then 100%. That is deliberate. Bitcoin Knots has announced a rule to invalidate coinbase payouts to addresses that hash through a pool's stratum, on every pool, so a cheaper pool is not a way out: a stratum hasher there will not be paid either. The pool keeps that fee. The path we actually recommend, your own node and gateway, is 0% on a full window share.",
            "The rest of the table is where nothing else on this chain matches. Transaction fees in a block scale every payout up here instead of staying with the pool. Nothing is ever held — the block itself pays your address, so there is no balance, threshold or withdrawal. And once its stratum passes 15% of network hashrate this pool <a href=\"/self-cap\">turns new miners away</a> and hands them to someone else. The five pools we relay to are grouped in the table with Lazarus; figures are as each pool published them on 18 September 2026 — check their sites before you commit a fleet.",
        ]),
        "zh": ("XBT（BTCB2）该挖哪个矿池？", [
            "手续费是所有人第一个拿来比的数字，也是本链各矿池之间真正有差别的四件事里最不重要的一件。另外三件是：矿池会不会替你保管币、所出区块里的交易费是分给矿工还是留给运营者，以及这家矿池有没有采取任何措施限制自己在全网中的占比。",
            _POOL_TABLE_ZH,
            "如实来看，我们的公共 stratum 是贵的那一个：捐赠、验证与后备端点，费率 100%，并有 24 小时 / 96 小时、费率为 25%、之后为 100% 的宽限期。这是有意为之。Bitcoin Knots 已宣布一项规则：在任何矿池，通过矿池 stratum 出算力的地址所获 coinbase 付款都将被判无效，所以换一家更便宜的矿池并不是出路，在那里用 stratum 出算力同样拿不到付款。这笔手续费由矿池保留。我们真正推荐的那条路（自己的节点和网关）是 0%，拿完整的窗口份额。",
            "表格剩下的部分，本链目前没有别家能对上。这里区块中的交易费会等比例抬高每一笔支付，而不是留在矿池。任何时候都不代持——由区块本身付到你的地址，因此没有余额、不用提现（低于 0.01 XBT 的输出会结转到下一笔，自己的网关出块时则在该块内支付）。而且一旦自家 stratum 超过全网 15% 的算力，本矿池会<a href=\"/self-cap\">把新矿工拒之门外</a>并转交给别家。我们转发到的五家矿池和 Lazarus 列在同一张表里；表中数字为各矿池 2026 年 9 月 18 日自行公布的口径，投入整批机器前请先到各家网站核对。",
        ]),
    },
    "/self-cap": {
        "en": ("A pool that turns hashrate away at 15%", [
            "On a chain this size one pool can pass a third of the network in an afternoon, and in September 2026 one did — past half of all BTCB2 hashrate, followed by a patch proposed in earnest to blacklist that pool's payout address at the consensus level, which the Knots maintainer publicly told people not to run. The hashrate came back down voluntarily. Nothing about the episode was fixed by it.",
            "Lazarus holds its stratum to 15% of the network. Only hashrate pointed at our stratum counts; hashrate behind a miner's own DATUM gateway does not, however much of it there is. Over that line a <em>new</em> stratum connection is not accepted and mined on our behalf: it is relayed to one of five other pools and paid by that pool, under the same address, with nothing credited to our window. Miners already here keep mining here. Own-gateway DATUM miners are never relayed, because a miner building their own block templates is not the thing that centralizes a chain. New miners come back automatically once our stratum is under the line.",
            "This is in the connection path rather than in a pledge — our stratum's live network share and the count of connections being relayed right now are both on this page, and a relayed worker's own stats page names the pool that has it. It is the same reasoning as the 0% fee on your own DATUM gateway: the pool wants template construction out of its hands, and hands away hashrate it is not entitled to. <a href=\"/pools\">How the other pools compare.</a>",
        ]),
        "zh": ("超过 15% 就把算力拒之门外的矿池", [
            "在这个规模的链上，一家矿池一个下午就能超过全网三分之一——2026 年 9 月真的发生了：某矿池占到 BTCB2 全网算力一半以上，随后有人正经提交补丁，要在共识层把该矿池的收款地址拉黑，Knots 维护者公开表示不要运行那段代码。最后算力是自愿降下来的，这件事本身什么也没解决。",
            "Lazarus 给自家 stratum 划的线是全网的 15%。只有指向我们 stratum 的算力才计入；矿工自建 DATUM 网关后面的算力不计入，无论有多少。越过这条线后，<em>新</em>的 stratum 连接不会被我们接下来自己挖：它会被中继到另外五家矿池之一，由那家矿池按同一个地址付款，我们的窗口里不记入任何东西。已经在这里的矿机继续留在这里。自建网关的 DATUM 矿工永远不会被中继，因为自己构建区块模板的矿工并不是让一条链中心化的那个因素。等我们的 stratum 回到线下，新矿工会自动回来。",
            "这件事写在连接路径里，而不是写在承诺里——我们 stratum 实时的全网占比、以及此刻正被中继的连接数都在本页上，被中继的矿机在自己的统计页里也会看到接手它的矿池名字。这和自建 DATUM 网关 0% 手续费是同一个道理：矿池希望模板构建权不在自己手里，也把本不该属于自己的算力让出去。<a href=\"/pools\">其他矿池怎么比</a>。",
        ]),
    },
    "/non-custodial": {
        "en": ("No pool balance, no withdrawal, nothing to trust", [
            "Almost every mining pool credits your work to a balance and pays that balance out later — when it passes a threshold, when a block matures, when a batch cycle runs. That gap between earning and holding is where mining money has always gone missing: exits, hacks, thresholds you never reach, a dust balance stranded when you unplug. Lazarus does not have the gap, because it never takes custody in the first place.",
            "Your payout is an output of the block itself. Prime hands every gateway the same coinbase output list before any work goes out, and a share whose coinbase pays anything other than that list is refused — so whichever machine finds the block, that block's coinbase pays every address in the <a href=\"/how\">TIDES window</a> directly. The pool never receives your coins, which means it cannot hold, batch, freeze or lose them.",
            "In practice: no account, no registration, no KYC, no withdrawal button, no pending balance (an output under 0.01 XBT is carried forward to your next one, or paid in the block when your own gateway finds it), and nothing owed to anyone if this pool disappeared tonight. Coinbase outputs are spendable after 100 confirmations like any other — except right now: the temporary Knots #419 rule makes every newly mined coin on this chain, at every pool and for every solo miner, wait 6,480 confirmations instead. A pool that pays you \u201conce your balance passes a threshold\u201d or \u201cat maturity\u201d is holding your coins in between; that is a real difference in what you are trusting, and it is worth knowing which kind you are on. <a href=\"/pools\">Compare the pools on this chain.</a>",
        ]),
        "zh": ("没有矿池余额，不用提现，没有需要信任的对象", [
            "几乎所有矿池都会把你的工作量记成一笔余额，之后再支付出去——攒够起付线时、区块成熟时、批量支付周期跑到时。赚到和拿到之间这段空隙，正是挖矿的钱历来消失的地方：跑路、被盗、永远攒不到的起付线、拔机后卡住的零星余额。Lazarus 没有这段空隙，因为它从一开始就不接管你的币。",
            "你的收益是区块本身的一个输出。在任何工作下发之前，Prime 就把同一份 coinbase 输出列表交给了每个网关，凡是 coinbase 支付了这份列表以外内容的份额都会被拒绝——所以无论哪台机器出块，那个区块的 coinbase 都直接支付给 <a href=\"/how\">TIDES 窗口</a>里的每一个地址。矿池从不收到你的币，也就无从代持、批量、冻结或弄丢。",
            "具体就是：没有账户、不用注册、没有 KYC、没有提现按钮、没有待发余额（低于 0.01 XBT 的输出会结转到下一笔，自己的网关出块时则在该块内支付）；哪怕这家矿池今晚消失，也不欠任何人。coinbase 输出和其他输出一样，通常 100 个确认后即可动用——但眼下临时的 Knots #419 规则让本链每一枚新挖出的币（任何矿池、任何独挖者）都要等 6,480 个确认。一家说「余额攒够起付线才付」或「成熟后再付」的矿池，在这中间是替你拿着币的；你信任的东西因此不同，值得先弄清自己在哪一种上。<a href=\"/pools\">对比本链各矿池</a>。",
        ]),
    },
    "/calculator": {
        "en": ("Mining calculator: what your Sia ASIC earns per day", [
            "Type your hashrate into <a href=\"#calc\">the calculator further down this page</a> and it works out what that hashrate is worth per day on the BLAKE2b Bitcoin chain right now. The arithmetic is deliberately dull: the pool publishes a live XBT-per-TH/s-per-day figure from current network difficulty and the block subsidy, and your estimate is that figure multiplied by your hashrate, converted at the current price.",
            "Is it profitable? Difficulty on this chain is still low relative to a full block subsidy, which is the whole reason a Siacoin ASIC that stopped paying for itself on Sia can earn again here. The live figure moves with difficulty and price; the machine list below turns it into an estimate in XBT and in dollars for each specific box at today's numbers.",
            "What is in the number and what is not, because this is where calculators lie. It uses the difficulty right now, not a forecast, and difficulty is what will actually change your earnings. It assumes the base subsidy with no transaction fees, so a block with fees in it pays more than this says. It assumes the DATUM path, which is the 0% route. It does not subtract electricity — that figure is yours, and it is the one that decides whether any of this works. <a href=\"/hardware\">Per-machine estimates for every Siacoin ASIC</a>.",
        ]),
        "zh": ("挖矿收益计算器：你的 Siacoin 矿机每天能挖多少", [
            "把你机器的总算力填进<a href=\"#calc\">本页下方的计算器</a>，它会算出这份算力此刻在 BLAKE2b 比特币链上每天值多少。算法故意做得很直白：矿池会按当前全网难度和区块奖励公布一个实时的「每 TH/s 每日 XBT」数字，你的估算就是这个数字乘上你的算力，再按当前价格折算成美元。",
            "划算吗？本链的难度相对于完整区块奖励仍然偏低，这正是一台在 Sia 上已经赚不回电费的 Siacoin 矿机能在这里重新赚钱的原因。实时数字随难度与价格变化；下面的机器列表把它换算成每台机器在当前数字下的 XBT 与美元估算。",
            "这个数字包含什么、不包含什么——计算器就是在这里骗人的。它用的是此刻的难度，不是预测，而难度才是真正会改变你收益的东西。它按基础奖励计算、不含交易费，所以带交易费的区块会比这里显示的多。它按 DATUM 路径计算，也就是 0% 那条路。它没有扣电费——那个数字只有你知道，也正是它决定这件事是否成立。<a href=\"/zh/hardware\">每一款 Siacoin 矿机的逐台估算</a>。",
        ]),
    },
    "/blocks": {
        "en": ("Blocks found by Lazarus Pool", [
            "Every block this pool has found on the BLAKE2b Bitcoin (XBT / BTCB2) chain is listed below with its height, when it landed, and what it paid. Because payouts are a split coinbase rather than a pool balance, each of these blocks <em>is</em> a payout run: opening one shows the outputs it made and the addresses they went to.",
            "That makes the whole payout history checkable by anyone without asking us for anything. Find a block from a period you were mining, open its coinbase, and your address should appear with the share of the <a href=\"/how\">TIDES window</a> it held at the time, less its fee. Nothing is reconstructed from our database for that check — it is on chain. <a href=\"/non-custodial\">Why there is no balance to reconcile.</a>",
        ]),
        "zh": ("Lazarus Pool 找到的区块", [
            "本矿池在 BLAKE2b 比特币（XBT / BTCB2）链上找到的每一个区块都列在下方，含高度、出块时间和支付金额。由于支付走的是拆分 coinbase 而不是矿池余额，这里每一个区块<em>本身</em>就是一次发工资：打开它就能看到它产生的输出以及收款地址。",
            "这让整段支付历史任何人都能自行核对，不必向我们索取任何东西。找一个你当时在挖的区块，打开它的 coinbase，你的地址应当出现在其中，金额对应你当时在 <a href=\"/how\">TIDES 窗口</a>里的占比并扣除手续费。这项核对完全不依赖我们的数据库重算——它就在链上。<a href=\"/non-custodial\">为什么这里没有余额需要对账</a>。",
        ]),
    },
    "/api": {
        "en": ("Lazarus Pool public API", [
            "Everything the site draws itself with is a public JSON endpoint. No key, no account, no signature, CORS open, and the same numbers the pages show. Responses carry short cache headers; honour them and you can poll as often as you like.",
            _API_TABLE_EN,
            "Two of these take an address and are deliberately excluded from search indexing, since one page per address is infinite and identical: <code>/api/miner/&lt;address&gt;</code> and <code>/api/solo/&lt;address&gt;</code>. If you are building something on this and need a field that is not there, the pool server is one Python file and the endpoint you want is probably a few lines — say so and it can be added.",
        ]),
        "zh": ("Lazarus Pool 公开 API", [
            "本站自己画图用的一切都是公开 JSON 接口。不需要 key、不需要账户、不需要签名，CORS 全开，数字与页面上显示的完全一致。响应带有较短的缓存头；遵守它，你想多频繁拉取都可以。",
            _API_TABLE_ZH,
            "其中两个要带地址，并且故意不做搜索收录，因为按地址生成的页面是无限多且结构相同的：<code>/api/miner/&lt;地址&gt;</code> 和 <code>/api/solo/&lt;地址&gt;</code>。如果你在这之上做东西、需要某个还没有的字段，矿池服务端就是一个 Python 文件，你要的接口大概只是几行——说一声就能加。",
        ]),
    },
}

_SEO_ALIASES = {"/index.html": "/"}
for _p in _SEO_PAGES:
    if _p != "/":
        _SEO_ALIASES[_p + "/"] = _p
_SEO_ALIASES["/bip-110"] = "/bip110"
_SEO_ALIASES["/mine-btcb2"] = "/connect"
# Pages merged on 2026-10-13 (#48): each pair said the same thing at two URLs.
_SEO_ALIASES["/mine-xbt"] = "/connect"
_SEO_ALIASES["/tides"] = "/how"
_SEO_ALIASES["/profitability"] = "/calculator"
# The DATUM bonus ended on 2026-10-24 and its page went with it; old links land on the DATUM setup page.
_SEO_ALIASES["/datum-subsidy"] = "/connect"

# A plain-markdown protocol reference. Nobody else documents how a BLAKE2b share on this chain is
# actually derived, so this is the page a developer or a model looking for it should land on, and
# markdown is the form both read most reliably.
_STRATUM_DOC_PATH = "/stratum-protocol.md"

_STRATUM_DOC = """# Stratum on the BLAKE2b Bitcoin chain (XBT / BTCB2)

Endpoint: `stratum+tcp://stratum.lazarus-xbt.xyz:23334`
Username: the address to be paid, optionally `address.worker`. Password: `x`.
There is no account and no registration; the username is the payout instruction.

This is stratum v1 over a newline-delimited JSON socket, but the work is a Sia-style
80-byte header hashed with BLAKE2b-256 rather than a Bitcoin header hashed with
SHA-256d. A stock Siacoin ASIC already does exactly this, which is why it needs no
firmware change to mine here. An SHA-256 miner cannot produce a valid share at all.

## Messages

    -> {"id":1,"method":"mining.subscribe","params":["your-miner/0.1"]}
    <- {"id":1,"result":[[notifications],"<extranonce1 hex>",<extranonce2 size>]}
    -> {"id":2,"method":"mining.authorize","params":["<payout address>","x"]}
    -> {"id":3,"method":"mining.suggest_difficulty","params":[<n>]}
    <- {"method":"mining.set_difficulty","params":[<n>]}
    <- {"method":"mining.notify","params":[job_id, prevhash, coinb1, ..., ntime, clean_jobs]}
    -> {"id":n,"method":"mining.submit",
        "params":["<payout address>", job_id, "<extranonce2 hex>", "<ntime hex>", "<nonce hex>"]}

`ntime` is `params[7]` of the notify and is 8 bytes (16 hex chars), not Bitcoin's 4.
A 4-byte value is accepted and zero-padded on the right. `clean_jobs` is `params[8]`.
New sessions start at difficulty 4096 and vardiff moves toward your hashrate from there.

## Building the work

`coinb1` is exactly 39 bytes. `extranonce1 + extranonce2` is exactly 12 bytes.
Behind a ratum-gateway (not this endpoint) the same 52 bytes arrive split differently:
`coinb1` is 35 bytes (`00 00 00 || H2`) and `extranonce1` is 8 bytes whose first four are zero.
Hash `0x00 || coinb1 || extranonce1 || extranonce2 || coinb2` as sent and both come out the same.

    sia_prev = tagged_sha256("Bitcoin prevblock header, hashed", reverse(prevhash))
    sia_prev[0:6] = 00 00 00 00 00 00
    root     = blake2b256(0x00 || coinb1[39] || extranonce[12])
    header   = sia_prev[32] || nonce[8] || ntime[8] || root[32]      # 80 bytes
    pow      = reverse(blake2b256(header))

where `tagged_sha256(tag, data) = sha256(sha256(tag) || sha256(tag) || data)`.

If the pool already sends a Sia prevhash in `mining.notify` — its first six bytes are
zero — use it as it stands rather than hashing it again. DATUM gateways do this.

## Share target

The target is a floor-power-of-two ladder, as on Sia, not Bitcoin's compact encoding:
take `bits = difficulty.bit_length() - 1`, start from `ff * 28 || 00 * 4`, and shift
right by `bits`. Above `2**224` it falls back to the Bitcoin-style target. A share is
valid when `pow <= target`.

## What makes a share acceptable here

Payouts are a split coinbase, so the pool hands every gateway the same coinbase output
list before any work goes out, and a share whose coinbase pays anything other than that
list is refused. The current list is public at `/api/coinbaser` — it is the next block's
payout, published before the block exists. See SITEPLACEHOLDER/how.

## Running your own templates

A Bitcoin Knots node plus a DATUM gateway pointed here means you build the block
template and choose its transactions; the pool only supplies the coinbase split and
verifies shares. That path pays no fee. See SITEPLACEHOLDER/connect.
A longer Knots + DATUM walkthrough is at https://convoy.xyz/getstarted
(Chinese: https://convoy.xyz/getstarted?lang=zh).

## Machine-readable pool data

`/api/pool`, `/api/coinbaser`, `/api/blocks`, `/api/found/<blockhash>`, `/api/miners`,
`/api/gateways`, `/api/payouts`, `/api/hardware`, `/api/rentals` — public JSON, no key.
Full reference: SITEPLACEHOLDER/api
"""


_LLMS_TXT = """# Lazarus Pool

> A mining pool for Bitcoin (XBT / BTCB2), mined with BLAKE2b instead of SHA-256d since the BIP-110
> split. Siacoin ASICs work unchanged. TIDES pays every miner inside the coinbase of each
> block found, so the pool never holds anyone's coins.

## Firsts

- First pool confirmed to pay TIDES as a split coinbase on BLAKE2b Bitcoin (XBT / BTCB2) mainnet.
  Not a testnet demo and not a proposal — the payouts are outputs of real blocks, checkable in the
  explorer at https://mempool.lazarus-xbt.xyz/mining/pool/lazarus
- Miners who build their own block templates through their own DATUM gateway pay 0%.

## Facts

- Site: {site}/
- How to mine: {site}/connect
- Hardware (Siacoin ASICs, with earnings estimates): {site}/hardware
- Rent BLAKE2b hashrate: {site}/rentals
- Earnings calculator: {site}/calculator
- Is it profitable: {site}/calculator
- BIP-110 and the split: {site}/bip110
- TIDES payouts: {site}/how
- Mine with a Ratum gateway (ratum-gateway): {site}/ratum
- Mine with the FlyTheElephant gateway: {site}/flytheelephant
- Pools on this chain, compared: {site}/pools
- The 15% stratum cap: {site}/self-cap
- Why there is no pool balance: {site}/non-custodial
- Stratum protocol reference (markdown): {site}/stratum-protocol.md
- Public API reference: {site}/api
- Explorer: https://mempool.lazarus-xbt.xyz
- Public stratum: a donation, validation and fallback endpoint at 100%, all kept by the pool, with a 24 h grace at 25%, or 96 h if the address mined through a DATUM gateway on Lazarus in the prior 30 days, then 100%. Point a miner at stratum+tcp://stratum.lazarus-xbt.xyz:23334 to confirm it connects and submits shares while your own node and DATUM gateway are still coming online, or as a fallback if your own gateway goes down. Bitcoin Knots has announced a rule to invalidate coinbase payouts to addresses that hash through any pool's stratum (SV1); moving to another pool does not avoid it. Run your own DATUM gateway.
- Coinbase maturity: Knots 29.4.2 (#419) holds coinbases mined from block 973,440 to 979,918 for 6,480 blocks instead of 100, so a payout from block N in that range is spendable at about block N + 6,480 (about 45 days). Knots 29.4.3 (#468) holds coinbases mined from block 979,919 on for 25,920 blocks (about 180 days), each counted from its own block, so a payout from block N is spendable at about block N + 25,920. DATUM gateway nodes must run Knots 29.4.3 or later.
- MCP server for AI assistants (read-only, no login, Streamable HTTP): https://mcp.lazarus-xbt.xyz/mcp (guide: https://mcp.lazarus-xbt.xyz)
- GitHub: https://github.com/AwokenLazarus/Lazarus-Pool
- Discord: https://discord.gg/fD33dJXnzz
- Chinese: any URL under /zh/, e.g. {site}/zh/hardware

## What XBT / BTCB2 is

Two separate events, often run together. BIP-110 is a proposal to restrict non-financial data in
transactions; it needed 55% of hashrate, peaked near 2.6%, and its nodes began rejecting blocks that
did not signal at height 961,632 on 8 August 2026 — that is the split, and the chain the non-signaling SHA-256
miners kept is the SHA-256 fork. Then on 30 August 2026 Bitcoin changed proof-of-work from SHA-256d to BLAKE2b with a
Sia-style header: block 961,639 was the last SHA-256d block, 961,640 the first BLAKE2b one.

Everything else — 21 million cap, halving schedule, script, addresses, and all history before the
split — is Bitcoin. The chain is called Bitcoin, the ticker is XBT, and exchanges list it as BTCB2.
It is not Bitcoin Cash, not a token, and not an altcoin on a new codebase; it is the same code with a
different hash function, which is why the ASICs that mine Siacoin mine it too. Pre-split history is
shared with the SHA-256 fork, so use a fresh address here.

## Connect

- Public stratum: stratum+tcp://stratum.lazarus-xbt.xyz:23334
- Username: your XBT payout address (bc1…)
- Password: x
- Algorithm: BLAKE2b (Sia-style header). Not SHA-256d.
- DATUM Prime: datum.lazarus-xbt.xyz:28915 (0% fee; run your own gateway)
- Gateways that connect with no patch: the C datum_gateway forks (iohzrd, CONVOY, FlyTheElephant)
  and ratum-gateway, iohzrd's Rust gateway (one binary, same config file). Ratum setup, a full
  config and per-release test results: {site}/ratum
- Longer Knots + DATUM setup: https://convoy.xyz/getstarted (Chinese: https://convoy.xyz/getstarted?lang=zh)

GATEWAYSPLACEHOLDER
## Fees

- Own DATUM gateway: 0%
- Public stratum: donation, validation and fallback endpoint at 100%, kept by the pool, with a 24 h / 96 h grace at 25%, then 100%
- Solo stratum: closed
CUSTODYPLACEHOLDER

## Hardware

Any ASIC that can mine Siacoin can mine Bitcoin XBT / BTCB2 — same BLAKE2b algorithm, no firmware
change. Examples: Goldshell SC-series (SC6-SE, SC-BOX), iBeLink BM-S3 / BM-S3+ / BM-N3, Antminer A3.
SHA-256 miners (Antminer S19/S21, Whatsminer M30/M50) will not work. Idle Siacoin rigs are the
cheapest route into profitable crypto mining on this chain because difficulty is still low relative
to the block subsidy.

## Renting hashrate

BLAKE2b ASICs listed on RouteHash (https://app.routehash.com/) can be rented by the hour and are paid to RouteHash in BTC or XBT. XBT amounts are estimates at the NonKYC BTCB2/BTC best bid. /api/rentals gives each rig's cost per day and minimum booking in BTC, XBT and USD. The only destination this page names is the renter's own DATUM gateway: the listener on the renter's machine, publicly reachable, with that gateway connected to Lazarus over DATUM. Lazarus Pool does not run the rental and is not paid for it. Estimates are XBT per day at current difficulty through that gateway, excluding luck and electricity. See {site}/rentals.

## Payouts and decentralization

TIDES pays out a share of a rolling window worth about eight times network difficulty, inside the
coinbase of the block that is found — the split coinbase Lazarus Pool was first to run on this
mainnet. There is no pool balance, no withdrawal and no custody; an output under 0.01 XBT is carried
forward and added to the miner's next output that clears it, or paid in the block when the miner's own
gateway finds it (from 1,000 sats). Miners running their
own DATUM gateway build their own block templates against their own Bitcoin Knots node, so template
construction is decentralized rather than delegated to the pool. Coins trade as BTCB2
on NonKYC.

## The 15% stratum cap

Lazarus Pool holds its stratum to 15% of network hashrate. Hashrate behind a miner's own DATUM
gateway is not counted, because it builds its own templates. Over that line a new stratum connection is
not mined on the pool's behalf: it is relayed to one of five other pools and paid by that pool,
under the same address, with nothing credited to the Lazarus window. Miners already connected keep
mining here, and own-gateway DATUM miners are never relayed because a miner building their own
templates is not what centralizes a chain. This is enforced per connection in the software, and
both the stratum's live network share and the number of connections currently relayed are published on the
site. In September 2026 a different BTCB2 pool passed 50% of network hashrate and a patch was
proposed to blacklist its payout address at the consensus level; no other pool on this chain
publishes a self-imposed limit. See {site}/self-cap.

## How the pools on this chain differ

Fees are the least of it. What differs is custody, what happens to the transaction fees in a found
block, and whether a pool limits its own share. As each pool published its own terms on 18 September
2026:

- Lazarus Pool: 0% with your own DATUM gateway (a tip is optional: a worker name ending .tip1 gives 1% of that
  machine's earnings, 0.1% to 5%). Public stratum is a donation, validation and fallback endpoint at 100%,
  with a 24 h / 96 h grace at 25%, then 100%. TIDES, window of 8x difficulty. No custody at all — the block's
  coinbase pays your address, so there is no balance or withdrawal (outputs under 0.01 XBT carry
  forward to the next block, or are paid in a block the miner's own gateway finds). The block's
  transaction fees scale every miner's payout up. Stratum self-capped at 15%.
- Riptide (overflow): 0% own DATUM, 1% stratum (variable; currently 1%, half the skim to live DATUM
  miners). TIDES. Coinbase payouts.
- CONVOY (overflow): 1% DATUM, 2% on their failover stratum. TIDES. Generation transaction when it
  fits, otherwise a balance until 0.01048576 BTC.
- B2Pool (overflow): 0% own DATUM, 1% on the TIDES stratum. TIDES, window of 4x difficulty. Paid
  from the coinbase where it fits, otherwise by the pool once your balance passes 10,000 sat. The
  block's transaction fees stay with the pool (only the subsidy is shared). No self-limit published.
- Xorpool (overflow): 1% own DATUM, 2% on their pooled stratum (they build the template). TIDES.
  Coinbase-direct, no custody.
- iohzrd (overflow): 0% own DATUM, 10% on their public gateway. TIDES, window of 8x difficulty.
  Coinbase payouts.
- AlphaPool: 2.95% PPLNS (DATUM fee advertised as half of that). The pool holds a balance until a
  block reaches 100-confirmation maturity and a batch cycle pays out. Treatment of transaction fees
  not published. Pledged a 30% cap after passing 50% of the network.

Honest summary: if you will never run a node, Lazarus's public stratum is the most expensive of
these, and 1% elsewhere is cheaper. The path Lazarus recommends and is cheapest on is your own
DATUM gateway at 0%. See {site}/pools.
""".replace("{site}", "SITEPLACEHOLDER")


def _seo_lang(query):
    q = parse_qs(query or "")
    n = (q.get("lang") or [""])[0].replace("_", "-")
    if n == "zh" or n.lower().startswith("zh-"):
        return "zh"
    return "en"


def split_lang_prefix(path):
    """Peel a /zh path prefix off the URL: "/zh/hardware" -> ("zh", "/hardware")."""
    if path in ("/zh", "/zh/"):
        return "zh", "/"
    if path.startswith("/zh/"):
        return "zh", path[len("/zh") :]
    return "", path


def _seo_url(path, lang):
    """The one canonical URL for a page in a language: English at /x, Chinese at /zh/x."""
    prefix = "/zh" if lang == "zh" else ""
    return _PUBLIC_SITE + prefix + ("/" if path == "/" else path)


def _seo_page(path, query):
    prefix_lang, path = split_lang_prefix(path)
    path = _SEO_ALIASES.get(path, path)
    pack = _SEO_PAGES.get(path) or _SEO_PAGES["/"]
    # A /zh URL is an explicit choice and outranks ?lang=, which stays supported for old links.
    lang = prefix_lang or _seo_lang(query)
    meta = dict(pack.get(lang) or pack["en"])
    meta["alt_en"] = _seo_url(path, "en")
    meta["alt_zh"] = _seo_url(path, "zh")
    # Chinese served under ?lang= points its canonical at the /zh path so the two do not compete.
    meta["canonical"] = meta["alt_zh"] if lang == "zh" else meta["alt_en"]
    meta["lang"] = "zh-CN" if lang == "zh" else "en"
    meta["path"] = path
    # A page with its own opening copy should not jump straight past it; those pages link into the
    # relevant section themselves instead.
    if path in _SEO_INTRO:
        meta["scroll"] = ""
    return meta


def _xml_attr(s):
    return html.escape(str(s or ""), quote=True)


def custody_fee_sentence(lang):
    """The custody fee in one sentence for the fee lists (homepage, /how, FAQ, llms.txt,
    /api/pool). Only called while the fee is on: with it off the pages say nothing new. The
    words are hero.custodyFee in static/i18n, the same string pool.js shows."""
    return _custody_text("hero.custodyFee", lang)


def _custody_text(key, lang):
    """An i18n string about the custody fee with {height} and {pct} filled in."""
    v = custody_view()
    en = _i18n_dict("en")
    text = _i18n_t(key, _i18n_dict("zh-CN") if lang.startswith("zh") else en, en)
    return text.replace("{height}", f"{v['from_height']:,}").replace("{pct}", f"{v['percent']:g}")


def _inject_custody(raw, meta):
    """Add the custody-fee line to the fee card, the fees FAQ answer and /how, while it is on."""
    if not custody_on():
        return raw
    lang = "zh" if meta["lang"] == "zh-CN" else "en"
    line = custody_fee_sentence(lang)
    raw = re.sub(
        r'(<p class="fee-lede-cta">.*?</p>)',
        lambda m: m.group(1) + f'\n        <p class="note fee-lede-custody" id="fee-custody">{html.escape(line)}</p>',
        raw, count=1, flags=re.S)
    # The FAQ's structured data is English on every page, so its answer gets the English line.
    raw = re.sub(
        r'("name":"What are Lazarus Pool fees\?","acceptedAnswer":\{"@type":"Answer","text":")((?:[^"\\]|\\.)*)(")',
        lambda m: m.group(1) + m.group(2) + json.dumps(" " + custody_fee_sentence("en"), ensure_ascii=False)[1:-1] + m.group(3),
        raw, count=1)
    if meta["path"] == "/how":
        raw = re.sub(r'(<section class="seo-intro".*?)(\n    </div>\n  </section>)',
                     lambda m: m.group(1) + f"\n      <p>{html.escape(line)}</p>" + m.group(2), raw, count=1, flags=re.S)
    return raw


def render_pool_index(path, query=""):
    """Homepage HTML with path/lang-specific title, description, canonical, and scroll target."""
    raw = _order_gateway_pick((STATIC / "index.html").read_text(encoding="utf-8"))
    meta = _seo_page(path, query)
    title = meta["title"]
    desc = meta["description"]
    canon = meta["canonical"]
    # Only the homepage keeps the data-i18n hooks; on the keyword pages the client-side dictionary
    # would otherwise overwrite the page-specific title with the generic one.
    home = meta["path"] == "/"
    hook_t = ' data-i18n="meta.title"' if home else ""
    hook_d = ' data-i18n="meta.description"' if home else ""
    raw = re.sub(r"<title[^>]*>.*?</title>", f"<title{hook_t}>{html.escape(title)}</title>", raw, count=1, flags=re.S)
    raw = re.sub(
        r'<meta name="description"[^>]*>',
        f'<meta name="description"{hook_d} content="{_xml_attr(desc)}">',
        raw,
        count=1,
    )
    alts = (
        f'<link rel="canonical" href="{_xml_attr(canon)}">\n'
        f'<link rel="alternate" hreflang="en" href="{_xml_attr(meta["alt_en"])}">\n'
        f'<link rel="alternate" hreflang="zh-CN" href="{_xml_attr(meta["alt_zh"])}">\n'
        f'<link rel="alternate" hreflang="x-default" href="{_xml_attr(meta["alt_en"])}">'
    )
    raw = re.sub(r'<link rel="alternate" hreflang="[^"]*"[^>]*>\n?', "", raw)
    raw = re.sub(r'<link rel="canonical"[^>]*>', alts, raw, count=1)
    raw = re.sub(r'<meta property="og:title"[^>]*>', f'<meta property="og:title" content="{_xml_attr(title)}">', raw, count=1)
    raw = re.sub(r'<meta property="og:description"[^>]*>', f'<meta property="og:description" content="{_xml_attr(desc)}">', raw, count=1)
    raw = re.sub(r'<meta property="og:url"[^>]*>', f'<meta property="og:url" content="{_xml_attr(canon)}">', raw, count=1)
    raw = re.sub(r'<meta name="twitter:title"[^>]*>', f'<meta name="twitter:title" content="{_xml_attr(title)}">', raw, count=1)
    raw = re.sub(r'<meta name="twitter:description"[^>]*>', f'<meta name="twitter:description" content="{_xml_attr(desc)}">', raw, count=1)
    raw = raw.replace('<html lang="en" data-scroll="">', f'<html lang="{meta["lang"]}" data-scroll="{_xml_attr(meta.get("scroll") or "")}">', 1)
    if home:
        # The static WebPage node describes the English homepage; point it at this language's URL.
        raw = re.sub(
            r'\{"@type":"WebPage".*?"inLanguage":"en"\}',
            lambda _m: json.dumps({"@type": "WebPage", "@id": canon + "#webpage", "url": canon, "name": title,
                                   "isPartOf": {"@id": _PUBLIC_SITE + "/#website"},
                                   "about": {"@id": _PUBLIC_SITE + "/#service"}, "publisher": {"@id": _ORG_ID},
                                   "inLanguage": meta["lang"]}, ensure_ascii=False, separators=(",", ":")),
            raw, count=1)
    # Primary navigation points to documents, with the same language as this document.
    if meta["lang"] == "zh-CN":
        raw = re.sub(r'href="(/(?:connect|blocks|how)?)"(?= data-view-link)',
                     lambda m: 'href="/zh' + m.group(1) + '"', raw)
    raw = _inject_intro(raw, meta)
    raw = _inject_custody(raw, meta)
    raw = raw if home else _keyword_page(raw, meta)
    raw = rentals.apply_section(raw, rentals.view_rigs(), _rentals_labels(meta["lang"]))
    return _localize_zh(raw) if meta["lang"] == "zh-CN" else raw


def _rentals_labels(lang):
    locale = "zh-CN" if lang == "zh-CN" else "en"
    block = (_i18n_dict(locale).get("rentals") or {}).get("card") or {}
    if not isinstance(block, dict):
        return {}
    return {key: value for key, value in block.items() if isinstance(value, str)}


# Server-side Chinese. i18n.js translates [data-i18n*] elements in the browser, so before this a
# /zh/ page shipped English everywhere except its intro, and crawlers that do not run scripts
# (Baidu, most AI crawlers, Bing's first pass) read an English page labelled zh-CN. The same
# dictionaries are applied here with the same rules as i18n.js apply(), so the browser's pass
# afterwards changes nothing.
_I18N_ASSIGN = re.compile(r'window\.LZ_I18N_DICTS\["([^"]+)"\]((?:\.[A-Za-z_]\w*)*)\s*=\s*\{')
_I18N_CACHE = {}


def _i18n_dict(locale):
    """The dictionary a locale's i18n/*.js file builds, including its later `.app = {...}` parts."""
    path = STATIC / "i18n" / f"{locale}.js"
    try:
        stamp = path.stat().st_mtime
    except OSError:
        return {}
    hit = _I18N_CACHE.get(locale)
    if hit and hit[0] == stamp:
        return hit[1]
    src = path.read_text(encoding="utf-8")
    root, dec = {}, json.JSONDecoder()
    for m in _I18N_ASSIGN.finditer(src):
        if m.group(1) != locale:
            continue
        obj, _end = dec.raw_decode(src, m.end() - 1)
        keys = [k for k in m.group(2).split(".") if k]
        if not keys:
            root = obj
            continue
        node = root
        for k in keys[:-1]:
            node = node.setdefault(k, {})
        node[keys[-1]] = obj
    _I18N_CACHE[locale] = (stamp, root)
    return root


def _i18n_t(key, zh, en):
    """i18n.js t(key) with no vars: zh, else en, else the key itself; plurals take "other"."""
    def get(d):
        for k in key.split("."):
            d = d.get(k) if isinstance(d, dict) else None
            if d is None:
                return None
        return d
    val = get(zh)
    if val is None:
        val = get(en)
    if val is None:
        return key
    if isinstance(val, dict) and ("one" in val or "other" in val):
        val = val.get("other") if val.get("other") is not None else val.get("one", "")
    return val if isinstance(val, str) else None


_I18N_ELEMENT = {
    "data-i18n": re.compile(r'<([a-zA-Z][\w-]*)\b[^>]*\sdata-i18n="([^"]*)"[^>]*>'),
    "data-i18n-html": re.compile(r'<([a-zA-Z][\w-]*)\b[^>]*\sdata-i18n-html="([^"]*)"[^>]*>'),
}
_I18N_ATTR = (("data-i18n-title", "title"), ("data-i18n-aria", "aria-label"), ("data-i18n-placeholder", "placeholder"))


def _close_of(raw, tag, start):
    """Index of the </tag> that closes the element whose content starts at `start`, or -1."""
    depth, pos = 1, start
    pattern = re.compile(rf"<(/?){re.escape(tag)}\b[^>]*?(/?)>", re.I)
    for m in pattern.finditer(raw, pos):
        if m.group(1):
            depth -= 1
            if depth == 0:
                return m.start()
        elif not m.group(2):
            depth += 1
    return -1


def _localize_zh(raw):
    zh, en = _i18n_dict("zh-CN"), _i18n_dict("en")
    if not zh:
        return raw
    cut = raw.find("<body")
    if cut < 0:
        return raw
    head, body = raw[:cut], raw[cut:]
    # Text first, then HTML, as apply() does; last to first so earlier offsets stay valid.
    for attr, pattern in _I18N_ELEMENT.items():
        for m in reversed(list(pattern.finditer(body))):
            val = _i18n_t(m.group(2), zh, en)
            if not val:
                continue
            end = _close_of(body, m.group(1), m.end())
            if end < 0:
                continue
            inner = html.escape(val, quote=False) if attr == "data-i18n" else val
            body = body[: m.end()] + inner + body[end:]

    def set_attr(m, source, target):
        tag = m.group(0)
        key = re.search(rf'\s{source}="([^"]*)"', tag).group(1)
        val = _i18n_t(key, zh, en)
        if val is None:
            return tag
        val = _xml_attr(val)
        if re.search(rf'\s{target}="[^"]*"', tag):
            return re.sub(rf'(\s{target}=")[^"]*(")', lambda x: x.group(1) + val + x.group(2), tag, count=1)
        return tag.replace(f" {source}=", f' {target}="{val}" {source}=', 1)

    for source, target in _I18N_ATTR:
        body = re.sub(rf'<[^>]*\s{source}="[^"]*"[^>]*>', lambda m, s=source, g=target: set_attr(m, s, g), body)
    # Google Fonts do not load in mainland China; the stylesheet already falls back to PingFang,
    # Songti and system fonts for Chinese, so /zh/ does without the request.
    head = re.sub(r'<noscript><link[^>]*fonts\.googleapis\.com[^>]*></noscript>\n?', "", head)
    head = re.sub(r'<link[^>]*fonts\.(?:googleapis|gstatic)\.com[^>]*>\n?', "", head)
    return head + body


# The dashboard sections a keyword page keeps under its own article; the homepage keeps them all.
# Carrying the whole dashboard made every keyword URL a 94-98% copy of the homepage, and Google
# indexed none of them ("Crawled - currently not indexed"). Each list is the part of the page's
# app view (app.js PATH_VIEW) the topic is about. Links into anything cut go to the homepage.
_SEO_KEEP = {
    "/hardware": ("hardware",),
    "/rentals": ("rentals",),
    "/calculator": ("hardware",),
    "/connect": ("connect",),
    "/ratum": (),
    "/flytheelephant": ("gateways",),
    "/how": ("how",),
    "/non-custodial": ("payout",),
    "/bip110": (),
    "/pools": ("pools",),
    "/self-cap": (),
    "/blocks": ("payout", "blocks"),
    "/api": (),
}
# The operator notice stays on the dashboard and the gateway pages; on every other article it was
# the first thing a crawler read, identical across 30 URLs.
_NOTICE_PAGES = {"/connect", "/ratum", "/flytheelephant"}
# Hash targets that stand for a section without being its id (mirrors ALIAS in app.js).
_HASH_ALIAS = {"top": "fees", "datum": "connect", "ratum": "connect", "mine": "connect", "window": "payout", "payouts": "dashboard"}
_TOP_SECTION = re.compile(r'\n  <section\b[^>]*\bid="([^"]+)"[^>]*>.*?\n  </section>', re.S)
_ORG_ID = "https://lazarus-xbt.xyz/#org"
# Topic pages that are articles, with their schema type and (published, modified) dates. Published
# is when the page first shipped (3e20ab9); modified is the last change to its copy (6b7da3c). Bump
# a page's modified date only when its words change, never per deploy. /blocks and /calculator are
# live data and a tool, so they stay plain WebPages.
_SEO_ARTICLE = {
    "/hardware": ("Article", "2026-09-13", "2026-10-29"),
    "/rentals": ("Article", "2026-10-08", "2026-11-29"),
    "/pools": ("Article", "2026-09-13", "2026-11-23"),
    "/self-cap": ("Article", "2026-09-13", "2026-10-29"),
    "/non-custodial": ("Article", "2026-09-13", "2026-11-23"),
    "/bip110": ("Article", "2026-09-13", "2026-11-12"),
    "/how": ("Article", "2026-09-13", "2026-11-23"),
    "/connect": ("TechArticle", "2026-09-13", "2026-11-25"),
    "/ratum": ("TechArticle", "2026-09-28", "2026-11-25"),
    "/flytheelephant": ("TechArticle", "2026-09-28", "2026-11-25"),
    "/api": ("TechArticle", "2026-09-13", "2026-10-30"),
}
# The sitemap pages that are not articles, with the date their crawlable copy last changed. Same
# rule as _SEO_ARTICLE: bump a date in the commit that changes that page's words, never per deploy.
# cloudflare/pool-site/tests/lastmod.py fails the build when a page's text changed and its date did
# not, so a stale date cannot ship unnoticed.
_SEO_MODIFIED = {
    "/": "2026-11-29",
    "/calculator": "2026-10-29",
    "/blocks": "2026-10-29",
}
_OG_IMAGE = "https://pool.lazarus-xbt.xyz/static/og-pool.png"


def _keyword_page(raw, meta):
    """Cut a keyword page down to its article plus the sections it is about, and describe it as
    its own page in structured data instead of repeating the homepage's FAQ."""
    keep = set(_SEO_KEEP.get(meta["path"], ()))
    cut_ids = set()

    def cut(m):
        if m.group(1) in keep:
            return m.group(0)
        cut_ids.update(re.findall(r'\bid="([^"]+)"', m.group(0)))
        return ""

    raw = _TOP_SECTION.sub(cut, raw)
    # The no-JavaScript summary describes the dashboard; the article is already readable without
    # scripts, and on /zh/ the summary was English.
    raw = re.sub(r'<noscript id="nojs-summary">.*?</noscript>\n?', "", raw, count=1, flags=re.S)
    if meta["path"] not in _NOTICE_PAGES:
        raw = re.sub(r'<aside class="(?:softfork urgent|promo)" id="(?:forknotice|lsnotice)".*?</aside>\n', "", raw, count=2, flags=re.S)
    home = "/zh/" if meta["lang"] == "zh-CN" else "/"

    def relink(m):
        target = m.group(1)
        if target in cut_ids or _HASH_ALIAS.get(target) in cut_ids:
            return f'href="{home}#{target}"' if target != "top" else f'href="{home}"'
        return m.group(0)

    raw = re.sub(r'href="#([^"]*)"', relink, raw)
    raw = raw.replace('<a class="skip" href="/#status"', '<a class="skip" href="#seo-intro-title"', 1)
    raw = raw.replace('<a class="skip" href="/zh/#status"', '<a class="skip" href="#seo-intro-title"', 1)

    h1 = meta["title"].split(" — ")[0].split(" | ")[0]
    intro = _SEO_INTRO.get(meta["path"], {}).get("zh" if home == "/zh/" else "en")
    if intro:
        h1 = intro[0]
    canon = meta["canonical"]
    graph = [
        {"@type": "WebPage", "@id": canon + "#webpage", "url": canon, "name": meta["title"],
         "description": meta["description"], "inLanguage": meta["lang"],
         "isPartOf": {"@id": _PUBLIC_SITE + "/#website"}, "publisher": {"@id": _ORG_ID},
         "breadcrumb": {"@id": canon + "#breadcrumb"}},
        {"@type": "BreadcrumbList", "@id": canon + "#breadcrumb", "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "Lazarus Pool", "item": _seo_url("/", "zh" if home == "/zh/" else "en")},
            {"@type": "ListItem", "position": 2, "name": h1, "item": canon}]},
    ]
    article = _SEO_ARTICLE.get(meta["path"])
    if article:
        kind, published, modified = article
        graph[0]["mainEntity"] = {"@id": canon + "#article"}
        graph.append(
            {"@type": kind, "@id": canon + "#article", "headline": h1[:110], "description": meta["description"],
             "inLanguage": meta["lang"], "url": canon, "mainEntityOfPage": {"@id": canon + "#webpage"},
             "image": _OG_IMAGE, "datePublished": published, "dateModified": modified,
             "author": {"@id": _ORG_ID}, "publisher": {"@id": _ORG_ID},
             "isPartOf": {"@id": _PUBLIC_SITE + "/#website"}})
        raw = raw.replace(
            '<meta property="og:type" content="website">',
            '<meta property="og:type" content="article">\n'
            f'<meta property="article:published_time" content="{published}">\n'
            f'<meta property="article:modified_time" content="{modified}">',
            1)
    # Google does not follow an @id to another page, so the publisher the nodes point at has to be
    # described here too, not only in the homepage's graph.
    graph.append({"@type": "Organization", "@id": _ORG_ID, "name": "Lazarus Pool", "url": "https://lazarus-xbt.xyz/",
                  "logo": "https://pool.lazarus-xbt.xyz/static/favicon-512.png"})
    ld = json.dumps({"@context": "https://schema.org", "@graph": graph}, ensure_ascii=False)
    return re.sub(r'<script type="application/ld\+json">.*?</script>',
                  lambda _m: f'<script type="application/ld+json">\n{ld}\n</script>', raw, count=1, flags=re.S)


def _inject_intro(raw, meta):
    """Put this URL's own heading and prose at the top of the page.

    Without it every pretty URL is the same dashboard with a different <title>, which search
    engines treat as duplicates of the homepage and drop. The page-specific copy takes over the
    <h1>, so the hero heading is demoted to <h2> to keep one <h1> per page.
    """
    pack = _SEO_INTRO.get(meta["path"])
    if not pack:
        return raw
    lang = "zh" if meta["lang"] == "zh-CN" else "en"
    # The homepage has copy for Chinese only: /zh/ would otherwise ship an English <h1> and English
    # prose to any crawler that does not run the client-side dictionary.
    entry = pack.get(lang)
    if not entry:
        return raw
    title, paras = entry
    # A block already written as markup (a table, a list) is emitted as it stands; anything else is
    # prose and gets wrapped in a paragraph, including prose that opens with inline markup (a row of links).
    body = "\n".join(f"      {t}" if t.startswith("<") and not t.startswith(("<a ", "<b>", "<code>", "<i>", "<em>", "<strong>")) else f"      <p>{t}</p>" for t in paras)
    block = (
        '\n  <section class="seo-intro" aria-labelledby="seo-intro-title">\n'
        '    <div class="wrap">\n'
        f'      <h1 id="seo-intro-title">{html.escape(title)}</h1>\n'
        f"{body}\n"
        "    </div>\n"
        "  </section>\n"
    )
    raw = re.sub(r"<h1 id=\"hero-title\"(.*?)</h1>", r'<h2 id="hero-title"\1</h2>', raw, count=1, flags=re.S)
    return raw.replace("<main>", "<main>" + block, 1)


# Ownership proofs for the search consoles. Served verbatim from the site root because that is the
# only place the verifiers look. These are public tokens, not secrets.
_SITE_VERIFY = {
    "/googleda1d0aa98080ef94.html": (
        "google-site-verification: googleda1d0aa98080ef94.html",
        "text/html; charset=utf-8",
    ),
    # Brett's Search Console token (one file per verified owner).
    "/google4631882008b8273c.html": (
        "google-site-verification: google4631882008b8273c.html",
        "text/html; charset=utf-8",
    ),
    # Bing fetches this path exactly as spelled, so it is matched case-sensitively first and the
    # lowercase spelling is aliased below for anything that normalises the URL.
    "/BingSiteAuth.xml": (
        '<?xml version="1.0"?>\n<users>\n\t<user>24AA86BB5477F9AB2254252ADF5A1770</user>\n</users>',
        "text/xml; charset=utf-8",
    ),
}
_SITE_VERIFY["/bingsiteauth.xml"] = _SITE_VERIFY["/BingSiteAuth.xml"]


# IndexNow lets us tell Bing, Yandex and friends to recrawl within hours instead of waiting for
# them to come round. The key is public by design: they fetch it back from the path below to prove
# whoever submitted the URLs controls the host.
_INDEXNOW_KEY = "c812dd6a130b16b2f5e881a8f8865809"
_INDEXNOW_PATH = f"/{_INDEXNOW_KEY}.txt"


# Crawl order, refresh rate and priority per page. Highest-intent pages first: a searcher asking
# how to mine, what it earns, or which pool to use is worth more than one browsing the API docs.
_SITEMAP_ORDER = (
    ("/", "hourly", "1.0"),
    ("/hardware", "daily", "0.9"),
    ("/rentals", "daily", "0.8"),
    ("/calculator", "daily", "0.9"),
    ("/pools", "weekly", "0.9"),
    ("/connect", "weekly", "0.9"),
    ("/ratum", "weekly", "0.8"),
    ("/flytheelephant", "weekly", "0.8"),
    ("/self-cap", "weekly", "0.8"),
    ("/non-custodial", "weekly", "0.8"),
    ("/bip110", "weekly", "0.8"),
    ("/blocks", "hourly", "0.7"),
    ("/how", "weekly", "0.7"),
    ("/api", "monthly", "0.6"),
)


def indexnow_urls():
    """Every URL worth submitting, English and Chinese."""
    out = []
    for p, _freq, _prio in _SITEMAP_ORDER:
        out.append(_seo_url(p, "en"))
        out.append(_seo_url(p, "zh"))
    return out


def robots_txt():
    return (
        "User-agent: *\n"
        "Allow: /\n"
        "\n"
        "# The pages fill their figures, the hardware catalog and the blocks table from /api/*, and\n"
        "# Google does not render a fetch to a blocked URL, so those endpoints stay open. Only the\n"
        "# lookups are closed: one URL per address or block, without end, and each slow to build.\n"
        "Disallow: /api/miner/\n"
        "Disallow: /api/solo/\n"
        "Disallow: /api/found/\n"
        "\n"
        f"Sitemap: {_PUBLIC_SITE}/sitemap.xml\n"
    )


def _lastmod(freq, path=None):
    """When this URL's crawlable copy last changed, as a date.

    Every page in the sitemap has a hand-kept date (_SEO_ARTICLE modified, or _SEO_MODIFIED), the
    same date its structured data carries. Live figures load in the browser and do not change the
    HTML a crawler reads, so they do not count. The fallbacks below only cover a page added to
    _SITEMAP_ORDER without a date.
    """
    if path in _SEO_ARTICLE:
        return _SEO_ARTICLE[path][2]
    if path in _SEO_MODIFIED:
        return _SEO_MODIFIED[path]
    if freq in ("hourly", "daily"):
        return time.strftime("%Y-%m-%d", time.gmtime())
    try:
        newest = max(Path(__file__).stat().st_mtime, (STATIC / "index.html").stat().st_mtime)
    except OSError:
        newest = time.time()
    return time.strftime("%Y-%m-%d", time.gmtime(newest))


# /sitemap.xml is an index of one sitemap per language, so Search Console reports the English and
# Chinese pages separately.
_SITEMAP_CHILDREN = {"/sitemap-en.xml": "en", "/sitemap-zh.xml": "zh"}


def _sitemap_urls(lang):
    return [(_seo_url(p, lang), _lastmod(freq, p), prio) for p, freq, prio in _SITEMAP_ORDER]


def sitemap_xml(lang):
    """One language's crawlable pages, in the same plain shape as the hub's sitemap.

    The en/zh-CN alternates live in each page's <head> (tests/indexing.py checks them), so they are
    not repeated here: xhtml:link elements make browsers render the file as a page of run-together
    text instead of showing the XML.
    """
    urls = [
        f"  <url><loc>{_xml_attr(loc)}</loc><lastmod>{mod}</lastmod><priority>{prio}</priority></url>"
        for loc, mod, prio in _sitemap_urls(lang)
    ]
    # The protocol reference is linked from every page's footer; it is a text file, not a page.
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(urls)
        + "\n</urlset>\n"
    )


def sitemap_index_xml():
    """/sitemap.xml: the per-language sitemaps, each dated by its most recently changed page."""
    entries = [
        f"  <sitemap><loc>{_xml_attr(_PUBLIC_SITE + path)}</loc>"
        f"<lastmod>{max(mod for _, mod, _ in _sitemap_urls(lang))}</lastmod></sitemap>"
        for path, lang in _SITEMAP_CHILDREN.items()
    ]
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(entries)
        + "\n</sitemapindex>\n"
    )


# The DATUM gateway builds the site recommends, best first. pool/gateways.json is the one place the
# order lives: the "Which DATUM gateway" list on the page, llms.txt and /api/gateway-builds (which
# the MCP reads) all follow it, so moving a gateway up or down is an edit to that file alone.
_GATEWAYS_JSON = ROOT / "gateways.json"


def gateway_builds():
    try:
        doc = json.loads(_GATEWAYS_JSON.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"updated": None, "gateways": []}
    doc["gateways"] = [g for g in doc.get("gateways", []) if g.get("id")]
    return doc


def _llms_gateways():
    gws = gateway_builds()["gateways"]
    if not gws:
        return ""
    lines = ["## Which DATUM gateway", "", "Best first, as measured against our Prime (order kept in pool/gateways.json; JSON at "
             "SITEPLACEHOLDER/api/gateway-builds):", ""]
    for n, g in enumerate(gws, 1):
        guide = f" Guide: SITEPLACEHOLDER{g['guide']}" if g.get("guide") else ""
        lines.append(f"{n}. {g['name']} ({g['repo']}){' — recommended' if g.get('reco') else ''}: {g.get('summary', '')}{guide}")
    return "\n".join(lines) + "\n\n"


def llms_txt():
    # The custody-fee line is in the fee list only while the fee is on.
    custody = f"- {custody_fee_sentence('en')}\n" if custody_on() else ""
    return (
        _LLMS_TXT.replace("GATEWAYSPLACEHOLDER\n", _llms_gateways())
        .replace("CUSTODYPLACEHOLDER\n", custody)
        .replace("SITEPLACEHOLDER", _PUBLIC_SITE)
    )


_GW_PICK = re.compile(r'(<ol class="gw-rank"[^>]*>\n)(.*?)(\n[ \t]*</ol>)', re.S)
_GW_ITEM = re.compile(r'[ \t]*<li(?: class="reco")? data-gw="([a-z0-9-]+)">.*?</li>', re.S)
_GW_TAG = re.compile(r'\n[ \t]*<span class="tag" data-i18n="connect.reco">[^<]*</span>')


def _order_gateway_pick(raw):
    """Put the "Which DATUM gateway" items in gateways.json order, number them, and give the
    Recommended tag to the first one only when gateways.json marks it `reco`. Items the file does
    not name keep their page order after the named ones."""
    m = _GW_PICK.search(raw)
    if not m:
        return raw
    items = {i.group(1): i.group(0) for i in _GW_ITEM.finditer(m.group(2))}
    gws = {g["id"]: g for g in gateway_builds()["gateways"]}
    order = [k for k in gws if k in items] + [k for k in items if k not in gws]
    out = []
    for n, gid in enumerate(order, 1):
        li = _GW_TAG.sub("", items[gid])
        reco = n == 1 and gws.get(gid, {}).get("reco")
        li = re.sub(r'<li(?: class="reco")? data-gw=', '<li class="reco" data-gw=' if reco else "<li data-gw=", li, count=1)
        li = re.sub(r'<span class="n" aria-hidden="true">\d+</span>', f'<span class="n" aria-hidden="true">{n}</span>', li, count=1)
        if reco:
            li = re.sub(r'(<div>\n([ \t]*))', r'\1<span class="tag" data-i18n="connect.reco">Recommended</span>\n\2', li, count=1)
        out.append(li)
    return raw[: m.start(2)] + "\n".join(out) + raw[m.end(2) :]


def stratum_doc():
    return _STRATUM_DOC.replace("SITEPLACEHOLDER", _PUBLIC_SITE)


# Paths cheap enough to answer while the slot table is full.
_CHEAP_PATHS = frozenset(
    (
        "/",
        "/index.html",
        "/hardware",
        "/rentals",
        "/connect",
        "/ratum",
        "/mine-xbt",
        "/how",
        "/bip110",
        "/datum-subsidy",
        "/flytheelephant",
        "/profitability",
        "/tides",
        "/pools",
        "/self-cap",
        "/non-custodial",
        "/calculator",
        "/blocks",
        "/api",
        "/api/openapi.json",
        "/robots.txt",
        "/sitemap.xml",
        *_SITEMAP_CHILDREN,
        "/llms.txt",
        "/.well-known/llms.txt",
        _STRATUM_DOC_PATH,
        _INDEXNOW_PATH,
        *_SITE_VERIFY,
        "/api/pool",
        "/api/gateway-builds",
        "/api/miners",
        "/api/coinbaser",
        "/api/solo",
        "/api/price",
        "/api/v1/prices",
        "/api/payouts",
        "/api/hardware",
        "/api/rentals",
    )
)


class Handler(BaseHTTPRequestHandler):
    # Socket timeout per request: a client that opens a connection and trickles bytes
    # (slowloris) otherwise holds a thread forever on this thread-per-connection server.
    timeout = 20

    def log_message(self, fmt, *args):
        return

    def handle_one_request(self):
        """One request, with the expensive-work slot held only while it is being answered.

        The throttle used to wrap `handle()`, which spans the whole connection: the proxy
        keeps a pool of connections open, so a slot was held from accept until the socket
        timed out, idle or not. Roughly 24 upstream connections then pinned every slot and
        `/api/miner` answered 503 while the box was doing nothing. Reading the request line
        is the part that blocks on an idle peer, so it stays outside the slot."""
        try:
            self.raw_requestline = self.rfile.readline(65537)
            if len(self.raw_requestline) > 65536:
                self.requestline = ""
                self.request_version = ""
                self.command = ""
                self.send_error(414)
                return
            if not self.raw_requestline:
                self.close_connection = True
                return
            if not self.parse_request():
                return
            method = getattr(self, "do_" + self.command, None)
            if method is None:
                self.send_error(501, f"Unsupported method ({self.command!r})")
                return
            path = unquote(urlparse(self.path).path)
            # The alert links arrive from an email and do one small write: never shed, or a
            # miner who clicks "confirm" on a busy minute is shown {"error": "busy"}.
            if split_lang_prefix(path)[1] in _CHEAP_PATHS or path.startswith(("/static/", "/api/alerts/")):
                method()
            elif _inflight.acquire(blocking=False):
                try:
                    method()
                finally:
                    _inflight.release()
            else:
                self._shed(path)
            self.wfile.flush()
        except (TimeoutError, socket.timeout):
            self.close_connection = True

    def _shed(self, path):
        """Slot table full. An address page is what a miner came here for: if one has
        already been built for it, hand that over rather than a 503."""
        stale = None
        for prefix, bucket in (("/api/miner/", "miner"), ("/api/solo/", "solo")):
            if path.startswith(prefix):
                addr = path.split(prefix, 1)[1].strip("/")
                if _ADDRESS_RE.match(addr):
                    stale = cache_peek((bucket, addr))
                break
        if stale is not None:
            self.send_json(stale, cache_s=5)
        else:
            self.send_json({"error": "busy"}, 503)

    def send_json(self, obj, code=200, cache_s=0):
        body = json.dumps(obj, separators=(",", ":")).encode()
        enc = (self.headers.get("Accept-Encoding") or "").lower()
        use_gzip = code == 200 and "gzip" in enc and len(body) >= 400
        if use_gzip:
            body = gzip.compress(body, compresslevel=1)
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("X-Content-Type-Options", "nosniff")
        if cache_s > 0:
            self.send_header(
                "Cache-Control",
                f"public, max-age=0, s-maxage={int(cache_s)}, stale-while-revalidate={int(cache_s) * 6}",
            )
        else:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self._write_body(body)

    def send_text(self, text, ctype, cache_s=0):
        body = text.encode("utf-8")
        enc = (self.headers.get("Accept-Encoding") or "").lower()
        use_gzip = "gzip" in enc and len(body) >= 400
        if use_gzip:
            body = gzip.compress(body, compresslevel=1)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("X-Content-Type-Options", "nosniff")
        if cache_s > 0:
            self.send_header("Cache-Control", f"public, max-age=0, s-maxage={int(cache_s)}")
        else:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self._write_body(body)

    def send_file(self, path, ctype):
        data = Path(path).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        if Path(path).suffix.lower() in {".js", ".css", ".svg", ".png", ".ico", ".wasm", ".woff2"}:
            self.send_header("Cache-Control", "public, max-age=600")
        else:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self._write_body(data)

    def _write_body(self, body):
        """HEAD gets the headers and nothing else, so every send_* helper goes through here."""
        if getattr(self, "_head_only", False):
            return
        self.wfile.write(body)

    def do_HEAD(self):
        # Crawlers, link checkers and sitemap fetchers often HEAD before GET. Without this the
        # stdlib answers 501, which reads as "couldn't fetch" in Search Console.
        self._head_only = True
        try:
            self.do_GET()
        finally:
            self._head_only = False

    def do_POST(self):
        """One thing is posted here: a supporter asking for worker alerts by email
        (`/api/alerts/subscribe`, JSON {address, email}), and a mail client's one-click
        unsubscribe. The answer never says whether a mailbox was already subscribed."""
        try:
            u = urlparse(self.path)
            path = unquote(u.path)
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if n < 0 or n > 2048:
                self.send_json({"error": "too large"}, 413)
                return
            raw = self.rfile.read(n) if n else b""
            a = alerts()
            if path == "/api/alerts/unsubscribe":
                token = (parse_qs(u.query).get("t") or [""])[0]
                self.send_json({"ok": bool(a and a.unsubscribe(token))})
                return
            if path != "/api/alerts/subscribe":
                self.send_json({"error": "not found"}, 404)
                return
            try:
                doc = json.loads(raw.decode("utf-8"))
                addr, email = str(doc.get("address") or ""), str(doc.get("email") or "")
            except (ValueError, AttributeError, UnicodeDecodeError):
                self.send_json({"ok": False, "code": "bad_request"}, 400)
                return
            if not _CHAIN_ADDRESS_RE.match(addr):
                self.send_json({"ok": False, "code": "bad_request"}, 400)
                return
            if not a:
                self.send_json({"ok": False, "code": "unavailable"}, 503)
                return
            who = (self.headers.get("X-Lazarus-Client") or self.client_address[0] or "")[:64]
            ok, code = a.subscribe(addr, email, who, addr in supporter_addresses())
            status = 200 if ok else {"unavailable": 503, "slow_down": 429, "not_supporter": 403}.get(code, 400)
            self.send_json({"ok": ok, "code": code}, status)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            raise
        except Exception as e:
            print("post", self.path[:80].encode("ascii", "replace").decode(), type(e).__name__, str(e)[:160], flush=True)
            try:
                self.send_json({"error": "server"}, 500)
            except Exception:
                pass

    def do_GET(self):
        # Anything a handler did not expect (`/static/%00` made pathlib raise) used to drop the
        # connection and write a traceback to the log, once per request, for as long as asked.
        try:
            if "\x00" in unquote(self.path):
                self.send_json({"error": "not found"}, 404)
                return
            self._get()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            raise
        except CacheBusy:
            self.send_json({"error": "busy"}, 503)
        except Exception as e:
            print("request", self.path[:120].encode("ascii", "replace").decode(), type(e).__name__, str(e)[:160], flush=True)
            try:
                self.send_json({"error": "server"}, 500)
            except Exception:
                pass

    def _get(self):
        u = urlparse(self.path)
        path = unquote(u.path)
        if path in ("/api/price", "/api/v1/prices"):
            self.send_json(price_payload() if path == "/api/price" else mempool_prices_payload(), cache_s=15)
            return
        if path == "/api/pool":
            doc = cached("pool", 5.0, pool_payload)
            # The site's own chart reads /api/history, so its ten-second poll asks for the
            # payload without the day of per-minute samples (most of its bytes). Anyone else
            # calling /api/pool gets the same document as before.
            if parse_qs(u.query).get("h") == ["0"]:
                doc = {k: v for k, v in doc.items() if k != "history"}
            self.send_json(doc, cache_s=5)
            return
        if path == "/api/miners":
            self.send_json(cached("miners", 5.0, lambda: public_view(stamp_supporters(self._miners_payload()))), cache_s=5)
            return
        if path.startswith("/api/miner/"):
            addr = path.split("/api/miner/", 1)[1].strip("/")
            if not _ADDRESS_RE.match(addr):
                self.send_json({"error": "not found"}, 404)
                return
            off, lim = payouts_page_args(u.query)
            key = ("miner", addr) if (off, lim) == (0, PAYOUTS_PAGE) else ("miner", addr, off, lim)
            def build():
                doc = miner_payload(addr, off, lim)
                if isinstance(doc, dict):
                    a = alerts()
                    # Standing as a supporter (tips over the last seven days) and whether the
                    # email alerts can be asked for here. Never says who is subscribed.
                    doc["support"] = {**supporter_status(addr), "alerts_available": bool(a and a.mailer.ready)}
                return public_view(doc)

            self.send_json(cached(key, 5.0, build), cache_s=5)
            return
        if path.startswith("/api/export/"):
            # A supporter's per-block earnings as CSV (supporters.py).
            name = path.split("/api/export/", 1)[1].strip("/")
            addr = name[:-4] if name.endswith(".csv") else name
            if not _CHAIN_ADDRESS_RE.match(addr):
                self.send_json({"error": "not found"}, 404)
                return
            if addr not in supporter_addresses():
                self.send_json({"error": "supporters only", "support": supporter_status(addr)}, 403)
                return
            text = cached(("export", addr), 60.0, lambda: supporters.earnings_csv(_block_log_latest()[1].values(), addr))
            self.send_text(text, "text/csv; charset=utf-8", cache_s=60)
            return
        if path in ("/api/alerts/confirm", "/api/alerts/unsubscribe"):
            token = (parse_qs(u.query).get("t") or [""])[0]
            a = alerts()
            if path.endswith("/confirm"):
                addr = a.confirm(token) if a else None
                page = _alert_page("on", addr) if addr else _alert_page("invalid")
            else:
                addr = a.unsubscribe(token) if a else None
                page = _alert_page("off", addr) if addr else _alert_page("none")
            self.send_text(page, "text/html; charset=utf-8")
            return
        if path == "/api/history":
            rng = (parse_qs(u.query).get("range") or ["24h"])[0]
            if rng not in _HISTORY_RANGES:
                self.send_json({"error": "unknown range", "ranges": list(_HISTORY_RANGES)}, 400)
                return
            # A longer range moves slower, so it can sit in the cache longer.
            ttl = 10.0 if rng == "1h" else 30.0 if rng in ("6h", "24h") else 120.0
            self.send_json(cached(("history", rng), ttl, lambda: history_payload(rng)), cache_s=int(ttl))
            return
        if path == "/api/blocks":
            self.send_json(cached("blocks", 15.0, lambda: {"blocks": mempool_blocks()}), cache_s=15)
            return
        if path == "/api/coinbaser":
            self.send_json(cached("coinbaser", 5.0, prime_coinbaser_preview), cache_s=5)
            return
        if path == "/api/solo":
            self.send_json(cached("solo", 5.0, solo_payload), cache_s=5)
            return
        if path.startswith("/api/solo/"):
            addr = path.split("/api/solo/", 1)[1].strip("/")
            if not _ADDRESS_RE.match(addr):
                self.send_json({"error": "not found"}, 404)
                return
            self.send_json(cached(("solo", addr), 5.0, lambda: solo_miner_payload(addr)), cache_s=5)
            return
        if path == "/api/gateways":
            self.send_json(cached("gateways", 5.0, self._gateways_payload), cache_s=5)
            return
        if path == "/api/gateway-builds":
            self.send_json(gateway_builds(), cache_s=300)
            return
        if path == "/api/payouts":
            self.send_json(cached("payouts", 30.0, self._payouts_payload), cache_s=30)
            return
        if path == "/api/supporters":
            # The home page's supporter board. Not in the stable API table.
            self.send_json(cached("supporters", 60.0, supporter_board), cache_s=60)
            return
        if path == "/api/makegoods":
            self.send_json(cached("makegoods", 15.0, makegoods_payload), cache_s=15)
            return
        if path.startswith("/api/spendable/"):
            # The explorer's address page: the balance as spendable and locked. Not in the
            # stable API table; the theme script is its one reader.
            addr = path.split("/api/spendable/", 1)[1].strip("/")
            if not _CHAIN_ADDRESS_RE.match(addr):
                self.send_json({"error": "not found"}, 404)
                return
            doc = cached(("spendable", addr), 60.0, lambda: address_spendable_payload(addr))
            if not doc:
                self.send_json({"error": "unavailable"}, 503)
                return
            self.send_json(doc, cache_s=60)
            return
        if path == "/api/hardware":
            self.send_json(cached("hardware", 15.0, hardware_payload), cache_s=15)
            return
        if path == "/api/rentals":
            self.send_json(cached("rentals", 15.0, rentals_payload), cache_s=15)
            return
        if path.startswith("/api/found/"):
            # One spelling per hash: the node reads hex in any case, so every mix of upper and
            # lower was a fresh cache key, a fresh CDN URL and a fresh verbose getblock.
            hx = path.split("/api/found/", 1)[1].strip("/").lower()
            if not _BLOCKHASH_RE.match(hx) or not _is_pool_block(hx):
                self.send_json({"error": "not found"}, 404)
                return
            doc = cached(("found", hx), 30.0, lambda: found_outputs_payload(hx))
            if not doc:
                self.send_json({"error": "not found"}, 404)
                return
            self.send_json(doc, cache_s=30)
            return
        if path == "/api/openapi.json":
            self.send_json(api_openapi(), cache_s=300)
            return
        if path == "/robots.txt":
            self.send_text(robots_txt(), "text/plain; charset=utf-8", cache_s=3600)
            return
        if path == "/sitemap.xml":
            self.send_text(sitemap_index_xml(), "application/xml; charset=utf-8", cache_s=3600)
            return
        if path in _SITEMAP_CHILDREN:
            self.send_text(sitemap_xml(_SITEMAP_CHILDREN[path]), "application/xml; charset=utf-8", cache_s=3600)
            return
        if path in _SITE_VERIFY:
            proof, ctype = _SITE_VERIFY[path]
            self.send_text(proof, ctype, cache_s=86400)
            return
        if path == _INDEXNOW_PATH:
            self.send_text(_INDEXNOW_KEY, "text/plain; charset=utf-8", cache_s=86400)
            return
        if path in ("/llms.txt", "/.well-known/llms.txt"):
            self.send_text(llms_txt(), "text/plain; charset=utf-8", cache_s=3600)
            return
        if path == _STRATUM_DOC_PATH:
            self.send_text(stratum_doc(), "text/markdown; charset=utf-8", cache_s=3600)
            return
        bare = split_lang_prefix(path)[1]
        if _SEO_ALIASES.get(bare, bare) in _SEO_PAGES:
            # One page, many crawlable URLs: each gets its own title, description and canonical.
            self.send_text(render_pool_index(path, u.query), "text/html; charset=utf-8", cache_s=300)
            return
        if bare.startswith("/miner/") or bare in ("/miner", "/miner.html"):
            # Dedicated miner page; the address is read from the URL client-side.
            self.send_file(STATIC / "miner.html", "text/html; charset=utf-8")
            return
        if path.startswith("/static/"):
            fp = STATIC / path[len("/static/") :]
            if fp.resolve().is_relative_to(STATIC.resolve()) and fp.is_file():
                mime = {
                    ".css": "text/css",
                    ".js": "application/javascript",
                    ".wasm": "application/wasm",
                    ".html": "text/html; charset=utf-8",
                    ".svg": "image/svg+xml",
                    ".png": "image/png",
                    ".ico": "image/x-icon",
                    ".webmanifest": "application/manifest+json",
                }
                self.send_file(fp, mime.get(fp.suffix, "application/octet-stream"))
                return
        self.send_json({"error": "not found"}, 404)

    @staticmethod
    def _gateways_payload():
        pr = prime_summary()
        return {"reachable": pr["reachable"], "gateways": pr["gateways"], "totals": pr["totals"]}

    @staticmethod
    def _miners_payload():
        online = online_miners()
        seen = db("SELECT * FROM miners ORDER BY last_ts DESC LIMIT 200")
        addrs = [r["address"] for r in (seen or []) if r["address"]]
        shares_by = {}
        if addrs:
            ph = ",".join("?" * len(addrs))
            for row in (
                db(
                    f"SELECT address, COALESCE(SUM(lifetime_acc),0) AS a, COALESCE(SUM(lifetime_rej),0) AS r, "
                    f"COALESCE(SUM(last_shares_acc),0) AS s FROM worker_shares WHERE address IN ({ph}) GROUP BY address",
                    tuple(addrs),
                )
                or []
            ):
                shares_by[row["address"]] = (int(row["a"]), int(row["r"]), int(row["s"]))
        stratum_online = {o.get("address") for o in online if o.get("via") == "stratum"}
        prime_ids = state.get("prime") or {}
        seen_out = []
        for r in seen or []:
            d = dict(r)
            addr = d.get("address") or ""
            life_a, life_r, sess = shares_by.get(addr, (0, 0, 0))
            info = prime_info_for(addr)
            d["shares_lifetime"] = life_a or int(info.get("window_work") or d.get("shares_lifetime") or d.get("shares_acc") or 0)
            d["shares_session"] = int(sess or d.get("shares_session") or 0)
            d["shares_acc"] = d["shares_lifetime"]
            d["shares_rej"] = life_r or int(d.get("shares_rej") or 0)
            d["window_work"] = int(info.get("window_work") or 0)
            d["window_percent"] = float(info.get("window_percent") or 0)
            d["window_sats"] = int(info.get("window_sats") or 0)
            d["window_shares"] = int(info.get("window_shares") or info.get("credits") or 0)
            d["fee_path"] = info.get("fee_path") or ""
            d["via"] = "prime" if (addr in prime_ids and addr not in stratum_online) else d.get("via")
            try:
                if float(d.get("best_hr_ghs") or 0) > _PRIME_HR_CAP_GHS:
                    d["best_hr_ghs"] = _PRIME_HR_CAP_GHS
            except (TypeError, ValueError):
                pass
            d["hr_ghs"] = float(info.get("hr_ghs") or 0)
            seen_out.append(d)
        names = gateway_names_by_address()
        online = stamp_gateway_names(rollup_online_by_address(online), names)
        stamp_gateway_names(seen_out, names)
        ov = overflow_doc()
        return {"online": online, "seen": seen_out, "relayed": ov.get("proxied") or [], "overflow": ov.get("overflow")}

    @staticmethod
    def _payouts_payload():
        if True:
            tip = rpc("getblockcount") or 0
            # Enough history that coinbases past 100 confs show as spendable, not a window
            # of only-immature recent blocks (the pool finds ~20–40/day).
            fbs = db("SELECT height, hash, ts, reward_btc FROM found_blocks ORDER BY height DESC LIMIT 250") or []
            payouts = []
            chain_ok = True
            for fb in fbs:
                splits = coinbase_splits(fb["hash"])
                if splits is None:
                    chain_ok = False
                    break
                reward = float(fb["reward_btc"] or 0) or sum(splits.values()) or 1.0
                nval = len(splits)
                st = payout_status_for_height(fb["height"], tip)
                if nval < 2:
                    st = "unsplit"
                confs = (int(tip) - int(fb["height"]) + 1) if tip and fb["height"] else 0
                for addr, amt in sorted(splits.items(), key=lambda kv: -kv[1]):
                    payouts.append(
                        {
                            "height": fb["height"],
                            "hash": fb["hash"],
                            "ts": fb["ts"],
                            "finder": addr,
                            "miner_btc": amt,
                            "pool_fee_btc": 0.0,
                            "share": (amt / reward) if reward else 0,
                            "status": st,
                            "reward_btc": reward,
                            "confirmations": confs,
                            "maturity_confs": maturity_confs(fb["height"]) if fb["height"] else MATURITY_CONFS,
                        }
                    )
            if not chain_ok:
                rows = db(
                    "SELECT r.id, r.height, r.hash, r.closed_ts AS ts, r.reward_btc, r.fee_btc, r.miner_btc, r.total_work, r.status, "
                    "p.address AS finder, p.amount_btc AS miner_paid, p.share, p.work "
                    "FROM rounds r LEFT JOIN round_payouts p ON p.round_id=r.id "
                    "WHERE r.status!='open' ORDER BY r.height DESC LIMIT 200"
                )
                payouts = [
                    {
                        "height": r["height"],
                        "hash": r["hash"],
                        "ts": r["ts"],
                        "finder": r["finder"],
                        "miner_btc": r["miner_paid"],
                        "pool_fee_btc": r["fee_btc"],
                        "share": r["share"],
                        "status": r["status"],
                        "reward_btc": r["reward_btc"],
                    }
                    for r in rows
                ]
            pr = prime_summary()
            prime_blocks = {b["hash"]: b for b in pr["blocks"] if b.get("hash")}
            pool_addr = pr.get("address") or ""
            tagged = []
            for row in payouts:
                pb = prime_blocks.get(row.get("hash"))
                row["kind"] = pb["kind"] if pb else ""
                row["block_status"] = pb["status"] if pb else ""
                row["owed_sats"] = pb["owed_sats"] if pb else 0
                row["owed_txid"] = (pb.get("owed_txid") if pb else "") or ""
                row["owed_resolved"] = bool(pb.get("owed_resolved")) if pb else False
                row["gateway"] = pb["gateway"] if pb else ""
                row["found_by"] = pb["finder"] if pb else ""
                if not row.get("owed_txid"):
                    apply_owed_settlement(row)
                stamp_owed_status(row, tip)
                if pool_addr and row.get("finder") == pool_addr:
                    miner_btc, fee_btc = pool_output_parts(pool_addr, row.get("miner_btc"), pb, row.get("reward_btc"))
                    reward = float(row.get("reward_btc") or 0) or 1.0
                    if miner_btc > 0:
                        m = dict(row)
                        m["to"] = "miner"
                        m["miner_btc"] = miner_btc
                        m["pool_fee_btc"] = 0.0
                        m["share"] = miner_btc / reward
                        tagged.append(m)
                    if fee_btc > 0:
                        f = dict(row)
                        f["to"] = "pool"
                        f["miner_btc"] = fee_btc
                        f["pool_fee_btc"] = fee_btc
                        f["share"] = fee_btc / reward
                        tagged.append(f)
                    if miner_btc <= 0 and fee_btc <= 0:
                        row["to"] = "pool"
                        tagged.append(row)
                else:
                    row["to"] = "miner"
                    tagged.append(row)
            payouts = _collapse_found_payouts(tagged)
            # each block's own requirement (the page compares confirmations against it)
            for row in payouts:
                if row.get("height"):
                    row["maturity_confs"] = maturity_confs(row["height"])
            prime_by = state.get("prime") or {}
            current = sorted(
                (
                    {
                        "address": addr,
                        "work": inf.get("window_work") or 0,
                        "share": (float(inf.get("window_percent") or 0) / 100.0),
                    }
                    for addr, inf in prime_by.items()
                ),
                key=lambda r: -int(r["work"] or 0),
            )
            return {
                "scheme": "TIDES",
                "fee_percent": POOL_FEE,
                "maturity_blocks": current_maturity_confs(tip),
                "tip": int(tip or 0),
                "current_round": current,
                "payouts": payouts,
                "prime_blocks": _public_prime_blocks(prime_blocks.values()),
            }


def main():
    if not NO_WRITE:
        ensure_open_round()
        init_share_accounting()
    threading.Thread(target=loop, daemon=True).start()
    if not NO_WRITE:
        threading.Thread(target=alerts_loop, daemon=True).start()
    host = CONF.get("listen_host", "0.0.0.0")
    port = int(os.environ.get("POOL_LISTEN_PORT") or CONF.get("listen_port", 8888))
    print(f"lazarus-pool http://{host}:{port}", flush=True)
    PoolHTTPServer((host, port), Handler).serve_forever()


if __name__ == "__main__":
    main()

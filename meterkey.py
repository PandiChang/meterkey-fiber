#!/usr/bin/env python3
"""MeterKey — pay-per-call API metering, prepaid over Fiber.

Two settlement modes, always labelled in every response (``mode`` field +
``X-MeterKey-Mode`` header):
- ``fiber_testnet``: top-ups settle over a real Fiber testnet payment
  channel — seller fnn node issues an invoice, buyer fnn node pays it, and
  the MeterKey balance is credited only after payment Success AND seller
  invoice Paid. Per-call charges draw down that prepaid balance in a local
  hash-chained ledger (channel funding is on-chain; payments are off-chain,
  hence ``on_chain: false`` on metering entries).
- ``simulated`` (default, no nodes wired): balances/top-ups/invoices are a
  local ledger only; nothing settles anywhere. Never presented as real.
Weather/FX payloads are mock data, labelled as such in both modes.

Run:  python3 meterkey.py [--port 8765]   then open http://127.0.0.1:8765/
Stdlib only. Money is integer shannon (1 CKB = 100_000_000 shannon); floats
are rejected for money so billing can never drift on binary rounding.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import threading
import time
from collections import deque
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

SHANNON_PER_CKB = 100_000_000
MAX_PRICE_SHANNON = 100 * SHANNON_PER_CKB          # 100 CKB per call ceiling
MAX_TOPUP_SHANNON = 1_000 * SHANNON_PER_CKB        # 1,000 CKB per simulated top-up
LOW_BALANCE_CALLS = 5                              # warn when < 5 paid calls left
KNOWN_ENDPOINTS = ("weather", "fx")
MOCK_FX = {"USD/CNY": "7.1800", "CKB/USD": "0.0042", "USD/EUR": "0.9200"}


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, **extra):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra


def parse_ckb_to_shannon(value, field: str) -> int:
    """Parse a CKB amount (int or decimal string, <=8 dp) into shannon.

    Floats and bools are rejected outright: a float price is a billing bug
    waiting to happen, and bool is an int subclass that must not slip in.
    """
    if isinstance(value, bool) or isinstance(value, float) or value is None:
        raise ApiError(400, "invalid_amount", f"{field} must be a decimal string or integer CKB amount")
    # Strict plain-decimal only: no exponent ("1e100" would build a giant int),
    # no underscores/signs that Decimal would otherwise quietly accept.
    if isinstance(value, str) and not re.fullmatch(r"[0-9]+(\.[0-9]+)?", value.strip()):
        raise ApiError(400, "invalid_amount", f"{field} must be a plain decimal like \"0.01\"")
    if isinstance(value, str) and len(value.strip()) > 24:
        # Bound digit count before Decimal/int conversion: a 60k-digit string
        # (still inside the 64 KiB body cap) raises an uncaught ValueError
        # from the int-string digit limit and drops the connection.
        raise ApiError(400, "invalid_amount", f"{field} has too many digits")
    if isinstance(value, int) and not (0 <= value <= 1_000_000):
        raise ApiError(400, "invalid_amount", f"{field} is out of range")
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise ApiError(400, "invalid_amount", f"{field} is not a valid decimal amount")
    if not dec.is_finite() or dec > 1_000_000:
        # Same ceiling for string and int forms: a 24-digit string must
        # not sail past the int range check above.
        raise ApiError(400, "invalid_amount", f"{field} is out of range")
    scaled = dec * SHANNON_PER_CKB
    if scaled != scaled.to_integral_value():
        raise ApiError(400, "invalid_amount", f"{field} has more than 8 decimal places (below 1 shannon)")
    return int(scaled)


def shannon_to_ckb(shannon: int) -> str:
    if isinstance(shannon, bool) or not isinstance(shannon, int):
        raise TypeError("shannon must be an int")
    sign = "-" if shannon < 0 else ""
    whole, frac = divmod(abs(shannon), SHANNON_PER_CKB)
    return f"{sign}{whole}.{frac:08d}".rstrip("0").rstrip(".") or "0"


def _clean_text(value, field: str, max_len: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ApiError(400, "invalid_field", f"{field} must be a non-empty string")
    text = value.strip()
    if len(text) > max_len:
        raise ApiError(400, "invalid_field", f"{field} must be at most {max_len} characters")
    if any(0xD800 <= ord(c) <= 0xDFFF for c in text):
        # Lone surrogates from JSON \udXXX escapes crash UTF-8 encoding of
        # the response (after side effects like key issuance).
        raise ApiError(400, "invalid_field", f"{field} must not contain lone surrogates")
    if any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise ApiError(400, "invalid_field", f"{field} must not contain control characters")
    # Bidi/zero-width controls let a buyer label visually spoof another name
    # on the seller dashboard even though it is rendered via textContent.
    # (ZWJ/ZWNJ U+200C/U+200D stay allowed: legitimate in emoji sequences
    # and Arabic-script text; only direction-spoofing controls are banned.)
    if any(ord(c) in (0x061C, 0x200E, 0x200F, 0xFEFF)
           or 0x202A <= ord(c) <= 0x202E or 0x2060 <= ord(c) <= 0x2069
           or ord(c) == 0x00AD or 0xE0000 <= ord(c) <= 0xE007F
           or ord(c) in (0x115F, 0x1160, 0x3164, 0xFFA0)  # invisible fillers
           for c in text):
        raise ApiError(400, "invalid_field", f"{field} must not contain bidirectional or zero-width controls")
    return text


class MeterKeyStore:
    """Thread-safe in-memory store. One lock guards every money movement so
    concurrent calls can never double-spend the same balance."""

    def __init__(self, fiber_settlement=None, seller_token=None,
                 state_file=None, rate_limit_per_min=600, fiber_timeout_s=120.0):
        self.lock = threading.RLock()
        # Serializes Fiber RPC creation (new_invoice/send/keysend) WITHOUT
        # holding the store lock: a slow node (15s RPC timeout) must not
        # freeze dashboard/calls. Concurrent same-key settlements queue
        # here, then re-check pending state under the store lock.
        self._settlement_lock = threading.Lock()
        self.products: dict[str, dict] = {}
        self.keys: dict[str, dict] = {}          # key_id -> record (hash only)
        self._key_hash_index: dict[str, str] = {}  # sha256(raw) -> key_id
        self.ledger: list[dict] = []
        self.invoices: dict[str, dict] = {}
        self._idempotency: dict[tuple[str, str], dict] = {}
        self._topup_idempotency: dict[tuple[str, str], dict] = {}
        # Uncertain Fiber settlements awaiting reconciliation, keyed by
        # (key_id, idempotency_key) for top-ups and key_id for refunds.
        # Persisted so a retry after timeout/restart re-checks the SAME
        # payment instead of paying twice.
        self._pending_topups: dict[tuple[str, str], dict] = {}
        self._pending_refunds: dict[str, dict] = {}
        self._seq = 0
        self.fiber = fiber_settlement  # (buyer_node, seller_node) or None=simulated
        self.seller_token = seller_token or None
        self.state_file = state_file
        self.rate_limit_per_min = rate_limit_per_min
        self.fiber_timeout_s = fiber_timeout_s
        self._call_times: dict[str, deque] = {}
        self._chain_cache: tuple[int, str] | None = None  # (verified_len, head_hash)

    @property
    def mode(self) -> str:
        return "fiber_testnet" if self.fiber else "simulated"

    def _save_locked(self):
        if not self.state_file:
            return
        state = {"products": self.products, "keys": self.keys,
                 "key_hash_index": self._key_hash_index, "ledger": self.ledger,
                 "invoices": self.invoices, "seq": self._seq,
                 "idempotency": {f"{k[0]}\n{k[1]}": v for k, v in self._idempotency.items()},
                 "topup_idempotency": {f"{k[0]}\n{k[1]}": v for k, v in self._topup_idempotency.items()},
                 "pending_topups": {f"{k[0]}\n{k[1]}": v for k, v in self._pending_topups.items()},
                 "pending_refunds": self._pending_refunds}
        tmp = self.state_file + ".tmp"
        # State holds key hashes/balances/pending invoices: owner-only.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False); f.flush(); os.fsync(f.fileno())
        os.replace(tmp, self.state_file)
        # fsync the directory so the rename itself survives a crash.
        dir_fd = os.open(os.path.dirname(os.path.abspath(self.state_file)),
                         os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def load_state(self) -> bool:
        if not self.state_file or not os.path.exists(self.state_file):
            return False
        try:
            with open(self.state_file, encoding="utf-8") as f:
                state = json.load(f)
        except (ValueError, UnicodeDecodeError) as e:
            raise RuntimeError(f"state file is corrupt JSON: {e}") from e
        if not isinstance(state, dict) or not all(
                k in state for k in ("products", "keys", "key_hash_index",
                                     "ledger", "invoices", "seq")):
            raise RuntimeError("state file missing required fields; refusing to start")
        with self.lock:
            self.products, self.keys = state["products"], state["keys"]
            self._key_hash_index = state["key_hash_index"]
            self.ledger, self.invoices, self._seq = state["ledger"], state["invoices"], state["seq"]
            self._idempotency = {tuple(k.split("\n", 1)): v for k, v in state.get("idempotency", {}).items()}
            self._topup_idempotency = {tuple(k.split("\n", 1)): v for k, v in state.get("topup_idempotency", {}).items()}
            self._pending_topups = {tuple(k.split("\n", 1)): v for k, v in state.get("pending_topups", {}).items()}
            self._pending_refunds = state.get("pending_refunds", {})
            # EVERY persisted amount field must be a present integer in
            # range: a missing/typed amount must refuse startup, never
            # reconcile as 0 or crash later (negative price_shannon
            # would CREDIT the buyer per call; bool/float free quota
            # reconciles by == and bills drift). Round 36 audit.
            def _is_int(v):
                return isinstance(v, int) and not isinstance(v, bool)
            def _bad(what):
                raise RuntimeError(f"persisted {what} missing/invalid "
                                   "amount field; refusing to start")
            if not _is_int(self._seq) or self._seq < 0:
                _bad("seq")
            for name, coll in (("products", self.products),
                               ("keys", self.keys),
                               ("key_hash_index", self._key_hash_index),
                               ("invoices", self.invoices),
                               ("idempotency", self._idempotency),
                               ("topup_idempotency", self._topup_idempotency),
                               ("pending_topups", self._pending_topups),
                               ("pending_refunds", self._pending_refunds)):
                if not isinstance(coll, dict):
                    _bad(name)
            if not isinstance(self.ledger, list):
                _bad("ledger")
            for p in self.products.values():
                if not isinstance(p, dict) \
                        or not _is_int(p.get("price_shannon")) \
                        or not (1 <= p["price_shannon"] <= MAX_PRICE_SHANNON) \
                        or not _is_int(p.get("free_quota")) \
                        or not (0 <= p["free_quota"] <= 10_000):
                    _bad("product price_shannon/free_quota")
            for e in self.ledger:
                if not isinstance(e, dict) \
                        or not _is_int(e.get("amount_shannon")) \
                        or not _is_int(e.get("seq")) \
                        or ("balance_after_shannon" in e and (
                            not _is_int(e["balance_after_shannon"])
                            or e["balance_after_shannon"] < 0)) \
                        or ("charged_shannon" in e and (
                            not _is_int(e["charged_shannon"])
                            or e["charged_shannon"] < 0)) \
                        or ("free_remaining_after" in e and (
                            not _is_int(e["free_remaining_after"])
                            or e["free_remaining_after"] < 0)) \
                        or (e.get("type") == "api_call" and (
                            not _is_int(e.get("charged_shannon"))
                            or e["amount_shannon"] != -e["charged_shannon"])):
                    _bad("ledger entry amount/charged/balance_after")
            for r in self.keys.values():
                if not isinstance(r, dict) \
                        or not _is_int(r.get("balance_shannon")) \
                        or r["balance_shannon"] < 0 \
                        or not _is_int(r.get("free_remaining")) \
                        or r["free_remaining"] < 0:
                    _bad("key balance_shannon/free_remaining")
            for inv in self.invoices.values():
                if not isinstance(inv, dict) \
                        or not _is_int(inv.get("amount_shannon")) \
                        or inv["amount_shannon"] < 0:
                    _bad("invoice amount_shannon")
            for pend in self._pending_topups.values():
                if not isinstance(pend, dict) \
                        or not _is_int(pend.get("amount_shannon")) \
                        or not (1 <= pend["amount_shannon"]
                                <= MAX_TOPUP_SHANNON):
                    _bad("pending topup amount_shannon")
            for pend in self._pending_refunds.values():
                if not isinstance(pend, dict) \
                        or not _is_int(pend.get("amount_shannon")) \
                        or pend["amount_shannon"] <= 0:
                    _bad("pending refund amount_shannon")
            for prior in self._topup_idempotency.values():
                if not isinstance(prior, dict) \
                        or not _is_int(prior.get("amount_shannon")) \
                        or not (1 <= prior["amount_shannon"]
                                <= MAX_TOPUP_SHANNON) \
                        or not isinstance(prior.get("response"), dict):
                    _bad("topup idempotency amount_shannon")
            for prior in self._idempotency.values():
                resp = prior.get("response") if isinstance(prior, dict) \
                    else None
                if not isinstance(resp, dict) or any(
                        not _is_int(resp.get(f)) or resp[f] < 0
                        for f in ("charged_shannon", "balance_shannon",
                                  "free_remaining")):
                    _bad("call idempotency charged/balance")
            for pid, p in self.products.items():
                if not isinstance(pid, str) or not isinstance(p.get("name"), str) \
                        or not p["name"] \
                        or not isinstance(p.get("endpoints"), list) \
                        or not p["endpoints"] \
                        or any(e not in KNOWN_ENDPOINTS for e in p["endpoints"]) \
                        or len(set(p["endpoints"])) != len(p["endpoints"]):
                    _bad("product name/endpoints")
            for kid, r in self.keys.items():
                if not isinstance(kid, str) \
                        or r.get("status") not in ("active", "revoked") \
                        or not isinstance(r.get("product_id"), str) \
                        or not isinstance(r.get("buyer_label"), str) \
                        or not isinstance(r.get("key_prefix"), str):
                    _bad("key status/product_id/labels")
            for digest, kid in self._key_hash_index.items():
                if not isinstance(digest, str) or not isinstance(kid, str):
                    _bad("key hash index types")
            for pend in self._pending_topups.values():
                if not isinstance(pend.get("invoice"), str) \
                        or not pend["invoice"] \
                        or not (pend.get("payment_hash") is None
                                or (isinstance(pend.get("payment_hash"), str)
                                    and pend["payment_hash"])):
                    _bad("pending topup invoice/payment_hash")
            for pend in self._pending_refunds.values():
                if not (pend.get("payment_hash") is None
                        or (isinstance(pend.get("payment_hash"), str)
                            and pend["payment_hash"])):
                    _bad("pending refund payment_hash")
            for coll in (self._idempotency, self._topup_idempotency,
                         self._pending_topups):
                for comp in coll:
                    if not (isinstance(comp, tuple) and len(comp) == 2
                            and all(isinstance(x, str) and x for x in comp)):
                        _bad("idempotency composite key")
            for inv in self.invoices.values():
                if not isinstance(inv.get("invoice_id"), str):
                    _bad("invoice_id")
            check = self.verify_chain()
            if not check["valid"]:
                raise RuntimeError(f"persisted ledger chain broken at seq {check.get('broken_at_seq')}")
            # Reconcile: seq must be contiguous 1..N (tail truncation),
            # every key balance must equal its ledger sum, free quota must
            # match free-call count. (Hash chain has no secret: this catches
            # partial edits, not a full rewrite by someone with file write
            # access — protect the state file like a database.)
            seqs = [e["seq"] for e in self.ledger]
            if seqs != list(range(1, len(seqs) + 1)) or self._seq != len(seqs):
                raise RuntimeError("persisted ledger seq not contiguous; refusing to start")
            for kid, rec in self.keys.items():
                expect = sum(e["amount_shannon"] for e in self.ledger
                             if e.get("key_id") == kid)
                if rec["balance_shannon"] != expect:
                    raise RuntimeError(f"key {kid} balance does not reconcile with ledger")
                product = self.products.get(rec["product_id"])
                if product is None:
                    raise RuntimeError(f"key {kid} references missing product")
                free_used = sum(1 for e in self.ledger if e.get("key_id") == kid
                                and e.get("billing") == "free_quota")
                if rec["free_remaining"] != product["free_quota"] - free_used:
                    raise RuntimeError(f"key {kid} free quota does not reconcile")
            for digest, kid in self._key_hash_index.items():
                if kid not in self.keys:
                    raise RuntimeError("key hash index references missing key")
        return True

    def check_seller(self, presented):
        if self.seller_token and not (presented and hmac.compare_digest(
                str(presented).encode("utf-8", "surrogatepass"),
                self.seller_token.encode("utf-8"))):
            raise ApiError(401, "seller_auth_required", "seller endpoint requires X-Seller-Token header")

    # -- ledger ----------------------------------------------------------
    def _append_ledger(self, entry: dict) -> dict:
        self._seq += 1
        prev_hash = self.ledger[-1]["hash"] if self.ledger else "0" * 64
        entry = {"seq": self._seq, "ts": int(time.time()), "prev_hash": prev_hash,
                 "mode": self.mode, "on_chain": False, **entry}
        canonical = json.dumps({k: entry[k] for k in sorted(entry) if k != "hash"},
                               sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        entry["hash"] = hashlib.sha256(canonical.encode()).hexdigest()
        self.ledger.append(entry)
        # Appends extend a verified prefix by construction: advance the
        # incremental cache so dashboard/ledger reads stay O(1)/O(new)
        # instead of re-hashing the whole chain on every refresh.
        if self._chain_cache and self._chain_cache[0] == len(self.ledger) - 1 \
                and self._chain_cache[1] == prev_hash:
            self._chain_cache = (len(self.ledger), entry["hash"])
        self._save_locked()
        return entry

    def verify_chain(self, full=True) -> dict:
        # full=True (default, /api/verify, state load): O(n) re-verification
        # of every entry; detects edits/deletions of non-tail entries.
        # full=False (dashboard/ledger hot paths): verify only entries
        # appended since the last verified prefix (cache), O(new).
        # Tail truncation is only detectable against an externally
        # anchored head_hash, which this returns for that purpose.
        with self.lock:
            return self._verify_chain_locked(full=full)

    def _verify_chain_locked(self, full=True) -> dict:
        start, prev = 0, "0" * 64
        if not full and self._chain_cache:
            cached_len, cached_head = self._chain_cache
            if 0 < cached_len <= len(self.ledger) \
                    and self.ledger[cached_len - 1]["hash"] == cached_head:
                start, prev = cached_len, cached_head
            elif cached_len == 0:
                start, prev = 0, "0" * 64
        for entry in self.ledger[start:]:
            if entry["prev_hash"] != prev:
                self._chain_cache = None
                return {"valid": False, "entries": len(self.ledger), "broken_at_seq": entry["seq"]}
            canonical = json.dumps({k: entry[k] for k in sorted(entry) if k != "hash"},
                                   sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            if hashlib.sha256(canonical.encode()).hexdigest() != entry["hash"]:
                self._chain_cache = None
                return {"valid": False, "entries": len(self.ledger), "broken_at_seq": entry["seq"]}
            prev = entry["hash"]
        self._chain_cache = (len(self.ledger), prev)
        return {"valid": True, "entries": len(self.ledger), "head_hash": prev}

    # -- products & keys ---------------------------------------------------
    def create_product(self, name, price_ckb, free_quota, endpoints) -> dict:
        name = _clean_text(name, "name", 80)
        price = parse_ckb_to_shannon(price_ckb, "price_ckb")
        if price <= 0 or price > MAX_PRICE_SHANNON:
            raise ApiError(400, "invalid_price", "price_ckb must be > 0 and <= 100 CKB per call")
        if isinstance(free_quota, bool) or not isinstance(free_quota, int) or not (0 <= free_quota <= 10_000):
            raise ApiError(400, "invalid_field", "free_quota must be an integer between 0 and 10000")
        if (not isinstance(endpoints, list) or not endpoints
                or any(e not in KNOWN_ENDPOINTS for e in endpoints)
                or len(set(endpoints)) != len(endpoints)):
            raise ApiError(400, "invalid_field", f"endpoints must be a non-empty subset of {list(KNOWN_ENDPOINTS)}")
        with self.lock:
            if len(self.products) >= 100:
                raise ApiError(429, "demo_capacity", "demo product capacity reached; restart to reset")
            pid = "prod_" + secrets.token_hex(6)
            while pid in self.products:
                pid = "prod_" + secrets.token_hex(6)
            product = {"product_id": pid, "name": name, "price_shannon": price,
                       "price_ckb": shannon_to_ckb(price), "free_quota": free_quota,
                       "endpoints": list(endpoints), "created_at": int(time.time())}
            self.products[pid] = product
            self._save_locked()
            return dict(product)

    def issue_key(self, product_id, buyer_label) -> dict:
        buyer_label = _clean_text(buyer_label, "buyer_label", 60)
        if not isinstance(product_id, str):
            # A list/dict product_id is unhashable: dict.get would raise an
            # uncaught TypeError and drop the HTTP connection with no error.
            raise ApiError(400, "invalid_field", "product_id must be a string")
        with self.lock:
            if len(self.keys) >= 1_000:
                raise ApiError(429, "demo_capacity", "demo key capacity reached; restart to reset")
            product = self.products.get(product_id)
            if product is None:
                raise ApiError(404, "product_not_found", "unknown product_id")
            raw = "mk_test_" + secrets.token_urlsafe(24)
            key_id = "key_" + secrets.token_hex(6)
            while key_id in self.keys:
                key_id = "key_" + secrets.token_hex(6)
            record = {"key_id": key_id, "product_id": product_id, "buyer_label": buyer_label,
                      "key_prefix": raw[:12] + "…", "balance_shannon": 0,
                      "free_remaining": product["free_quota"], "status": "active",
                      "created_at": int(time.time())}
            self.keys[key_id] = record
            self._key_hash_index[hashlib.sha256(raw.encode()).hexdigest()] = key_id
            self._save_locked()
            # Raw key is returned exactly once; only its hash is stored.
            return {**record, "meter_key": raw, "balance_ckb": "0",
                    "warning": "Store this key now: it is shown once and only its hash is kept server-side."}

    def _auth(self, raw_key) -> dict:
        if not isinstance(raw_key, str) or not raw_key:
            raise ApiError(401, "missing_key", "provide your MeterKey via 'Authorization: Bearer <key>' or 'X-MeterKey' header")
        digest = hashlib.sha256(raw_key.encode()).hexdigest()
        key_id = self._key_hash_index.get(digest)
        if key_id is None:
            raise ApiError(401, "invalid_key", "MeterKey not recognised")
        record = self.keys[key_id]
        if record["status"] != "active":
            raise ApiError(403, "key_inactive", "this MeterKey is not active")
        return record

    def key_status(self, raw_key) -> dict:
        with self.lock:
            r = self._auth(raw_key)
            product = self.products[r["product_id"]]
            return {"key_id": r["key_id"], "key_prefix": r["key_prefix"],
                    "product_id": r["product_id"], "buyer_label": r["buyer_label"],
                    "balance_shannon": r["balance_shannon"],
                    "balance_ckb": shannon_to_ckb(r["balance_shannon"]),
                    "free_remaining": r["free_remaining"],
                    "price_shannon": product["price_shannon"],
                    "paid_calls_affordable": r["balance_shannon"] // product["price_shannon"]}

    def revoke_key(self, key_id) -> dict:
        """Revoke a key: further calls and top-ups get 403 key_inactive.

        Unspent balance stays on the record (visible in the dashboard's
        outstanding total); refunding it is a settlement-layer concern and
        is not simulated here. Revoking twice is idempotent and writes only
        one ledger entry."""
        if not isinstance(key_id, str):
            raise ApiError(400, "invalid_field", "key_id must be a string")
        with self.lock:
            record = self.keys.get(key_id)
            if record is None:
                raise ApiError(404, "key_not_found", "unknown key_id")
            if record["status"] != "active":
                return {"key_id": key_id, "status": record["status"],
                        "already_revoked": True,
                        "balance_shannon": record["balance_shannon"]}
            record["status"] = "revoked"
            entry = self._append_ledger({
                "type": "key_revoked", "key_id": key_id,
                "product_id": record["product_id"], "amount_shannon": 0,
                "balance_after_shannon": record["balance_shannon"],
                "note": "Key revoked by seller; unspent simulated balance retained on record."})
            return {"key_id": key_id, "status": "revoked", "already_revoked": False,
                    "balance_shannon": record["balance_shannon"],
                    "ledger_seq": entry["seq"]}

    def rotate_key(self, key_id) -> dict:
        """Issue a fresh raw key for the same record; old key dies instantly.
        Balance/free quota carry over. New raw key shown once, hash stored."""
        if not isinstance(key_id, str):
            raise ApiError(400, "invalid_field", "key_id must be a string")
        with self.lock:
            record = self.keys.get(key_id)
            if record is None:
                raise ApiError(404, "key_not_found", "unknown key_id")
            if record["status"] != "active":
                raise ApiError(403, "key_inactive", "cannot rotate a revoked key")
            for digest, kid in list(self._key_hash_index.items()):
                if kid == key_id:
                    del self._key_hash_index[digest]
            raw = "mk_test_" + secrets.token_urlsafe(24)
            record["key_prefix"] = raw[:12] + "…"
            self._key_hash_index[hashlib.sha256(raw.encode()).hexdigest()] = key_id
            entry = self._append_ledger({
                "type": "key_rotated", "key_id": key_id,
                "product_id": record["product_id"], "amount_shannon": 0,
                "balance_after_shannon": record["balance_shannon"],
                "note": "Key rotated by seller; previous key invalidated."})
            return {"key_id": key_id, "meter_key": raw,
                    "key_prefix": record["key_prefix"],
                    "balance_shannon": record["balance_shannon"],
                    "ledger_seq": entry["seq"],
                    "warning": "Store this key now: shown once, old key no longer works."}

    def refund_unspent(self, key_id) -> dict:
        """Refund the key's whole unspent balance and zero it.

        Fiber mode: keysend from seller node back to buyer node, credited
        only on payment Success. Simulated: ledger entry only, labelled.
        The (up to fiber_timeout_s) payment poll runs OUTSIDE the store
        lock so one slow settlement cannot freeze every other call for
        120s; while a refund is pending the key is frozen for calls and
        top-ups, so the refunded amount cannot be spent meanwhile."""
        if not isinstance(key_id, str):
            raise ApiError(400, "invalid_field", "key_id must be a string")
        with self.lock:
            record = self.keys.get(key_id)
            if record is None:
                raise ApiError(404, "key_not_found", "unknown key_id")
            amount = record["balance_shannon"]
            if amount <= 0:
                return {"key_id": key_id, "refunded_shannon": 0,
                        "balance_shannon": 0, "settlement": self.mode}
            if not self.fiber:
                record["balance_shannon"] = 0
                entry = self._append_ledger({
                    "type": "refund_simulated", "key_id": key_id,
                    "product_id": record["product_id"],
                    "amount_shannon": -amount, "balance_after_shannon": 0,
                    "payment_hash": None,
                    "note": "Simulated refund: ledger only, no funds moved."})
                return {"key_id": key_id, "refunded_shannon": amount,
                        "refunded_ckb": shannon_to_ckb(amount),
                        "balance_shannon": 0, "payment_hash": None,
                        "settlement": "simulated", "ledger_seq": entry["seq"]}
            buyer_node, seller_node = self.fiber
            pending = self._pending_refunds.get(key_id)
            ph = pending.get("payment_hash") if pending else None
            if pending and pending["amount_shannon"] != amount:
                raise ApiError(502, "fiber_refund_failed",
                               "a refund intent for a different amount is "
                               "already pending; refusing to send another")
            if pending and not ph:
                # Intent persisted before a previous send whose outcome
                # is unknown: re-sending could double-refund.
                raise ApiError(502, "fiber_refund_failed",
                               "refund intent pending with unknown outcome; "
                               "refusing to re-send (check seller node "
                               "payments before clearing the intent)")
        if ph is None:
            # node_info + keysend RPCs outside the store lock (same
            # settlement-lock discipline as top-up creation).
            from fiber_client import FiberError
            with self._settlement_lock:
                with self.lock:
                    pending = self._pending_refunds.get(key_id)
                    if pending:
                        ph = pending.get("payment_hash")
                        if pending["amount_shannon"] != amount or not ph:
                            raise ApiError(
                                502, "fiber_refund_failed",
                                "refund intent pending; refusing to re-send")
                    elif self.keys[key_id]["balance_shannon"] != amount:
                        raise ApiError(
                            409, "refund_amount_changed",
                            "balance changed before refund send; retry")
                if ph is None:
                    try:
                        buyer_pubkey = buyer_node.node_info().get("pubkey")
                        if not buyer_pubkey:
                            raise FiberError(
                                "buyer node_info returned no pubkey")
                        with self.lock:
                            if self.keys[key_id]["balance_shannon"] != amount:
                                raise ApiError(
                                    409, "refund_amount_changed",
                                    "balance changed before refund send; "
                                    "retry")
                            # Persist intent BEFORE sending; key frozen
                            # from here via _pending_refunds checks.
                            self._pending_refunds[key_id] = {
                                "payment_hash": None,
                                "amount_shannon": amount, "state": "intent"}
                            self._save_locked()
                        sent = seller_node.send_keysend(buyer_pubkey, amount)
                        ph = sent.get("payment_hash")
                        if not ph:
                            raise FiberError(
                                "refund keysend returned no payment_hash; "
                                "outcome unknown, intent kept, will not "
                                "re-send")
                        with self.lock:
                            self._pending_refunds[key_id] = {
                                "payment_hash": ph,
                                "amount_shannon": amount, "state": "sent"}
                            self._save_locked()
                    except FiberError as e:
                        raise ApiError(502, "fiber_refund_failed", str(e))
        # Poll outside the lock (bounded by fiber_timeout_s).
        from fiber_client import FiberError, _amount_of, _status_of
        try:
            deadline = time.time() + self.fiber_timeout_s
            payment = seller_node.get_payment(ph)
            status = _status_of(payment)
            while status not in ("Success", "Failed"):
                if time.time() >= deadline:
                    raise FiberError(
                        f"refund payment {ph} still {status}; balance "
                        "unchanged, retry refund to reconcile same payment")
                time.sleep(min(2.0, max(0.05, deadline - time.time())))
                payment = seller_node.get_payment(ph)
                status = _status_of(payment)
            if status == "Success" and _amount_of(payment) != amount:
                # Success with missing/mismatched amount is unverifiable:
                # keep pending + balance, never book the refund.
                raise FiberError(
                    f"refund payment amount {_amount_of(payment)} != "
                    f"expected {amount}; balance unchanged")
            if status != "Success":
                with self.lock:
                    self._pending_refunds.pop(key_id, None)
                    self._save_locked()
                raise FiberError(f"refund payment {ph} Failed; balance unchanged",
                                 definitive=True)
        except FiberError as e:
            raise ApiError(502, "fiber_refund_failed", str(e))
        with self.lock:
            record = self.keys[key_id]
            if key_id not in self._pending_refunds and any(
                    e.get("payment_hash") == ph
                    and e["type"] == "refund_fiber_testnet"
                    for e in self.ledger):
                # A concurrent reconciler already booked this refund.
                return {"key_id": key_id, "refunded_shannon": amount,
                        "refunded_ckb": shannon_to_ckb(amount),
                        "balance_shannon": record["balance_shannon"],
                        "payment_hash": ph,
                        "settlement": "fiber_testnet_channel",
                        "ledger_seq": self.ledger[-1]["seq"],
                        "idempotent_replay": True}
            self._pending_refunds.pop(key_id, None)
            record["balance_shannon"] -= amount
            entry = self._append_ledger({
                "type": "refund_fiber_testnet", "key_id": key_id,
                "product_id": record["product_id"],
                "amount_shannon": -amount,
                "balance_after_shannon": record["balance_shannon"],
                "payment_hash": ph,
                "note": "Unspent balance refunded over Fiber testnet "
                        "channel (keysend Success)."})
            return {"key_id": key_id, "refunded_shannon": amount,
                    "refunded_ckb": shannon_to_ckb(amount),
                    "balance_shannon": record["balance_shannon"],
                    "payment_hash": ph,
                    "settlement": "fiber_testnet_channel",
                    "ledger_seq": entry["seq"]}

    # -- top-up (simulated, or real Fiber testnet when wired) ----------------
    def topup(self, key_id, amount_ckb, idempotency_key=None) -> dict:
        amount = parse_ckb_to_shannon(amount_ckb, "amount_ckb")
        if amount <= 0 or amount > MAX_TOPUP_SHANNON:
            raise ApiError(400, "invalid_amount", "amount_ckb must be > 0 and <= 1000 CKB per top-up")
        if idempotency_key is not None:
            idempotency_key = _clean_text(idempotency_key, "Idempotency-Key", 128)
        fiber_proof = None
        with self.lock:
            record = self.keys.get(key_id) if isinstance(key_id, str) else None
            if record is None:
                raise ApiError(404, "key_not_found", "unknown key_id")
            if idempotency_key:
                prior = self._topup_idempotency.get((key_id, idempotency_key))
                if prior is not None:
                    if prior["amount_shannon"] != amount:
                        raise ApiError(409, "idempotency_conflict",
                                       "Idempotency-Key was already used with a different amount")
                    replay = json.loads(json.dumps(prior["response"]))
                    replay["idempotent_replay"] = True
                    return replay
            if record["status"] != "active":
                # Crediting a revoked key would trap the funds.
                raise ApiError(403, "key_inactive",
                               "this MeterKey is revoked; top-up refused so funds are not trapped")
            if key_id in self._pending_refunds:
                raise ApiError(409, "refund_pending",
                               "a refund is pending for this key; retry after it settles")
            if not self.fiber:
                return self._credit_topup_locked(record, amount, None,
                                                  idempotency_key)
            # Real settlement: seller invoice -> buyer pays over Fiber
            # testnet channel -> credit ONLY on Success + invoice Paid.
            # Pending is persisted BEFORE sending; the confirm poll (up
            # to fiber_timeout_s) runs OUTSIDE the lock so a slow
            # settlement cannot freeze all other calls for 120s. A
            # concurrent retry reconciles the SAME payment_hash and the
            # credit phase re-checks idempotency + ledger, so it can
            # never double-pay or double-credit.
            if not idempotency_key:
                raise ApiError(400, "idempotency_key_required",
                               "fiber_testnet top-up requires an "
                               "Idempotency-Key header so uncertain "
                               "settlements can be reconciled safely")
            buyer_node, seller_node = self.fiber
            pending_key = (key_id, idempotency_key)
            pending = self._pending_topups.get(pending_key)
            if pending is not None:
                if pending["amount_shannon"] != amount:
                    raise ApiError(409, "idempotency_conflict",
                                   "pending settlement for this "
                                   "Idempotency-Key has a different amount")
                invoice_addr = pending["invoice"]
                payment_hash = pending.get("payment_hash")
            else:
                invoice_addr = payment_hash = None
        if payment_hash is None and invoice_addr is None:
            # Create invoice + send WITHOUT the store lock (RPC timeout
            # is 15s each; holding the global lock froze every call).
            # _settlement_lock serializes creators; pending is re-checked
            # under the store lock after acquiring it, and persisted
            # BEFORE send_payment, so a concurrent retry reconciles the
            # same payment_hash instead of paying twice.
            from fiber_client import FiberError
            with self._settlement_lock:
                with self.lock:
                    pending = self._pending_topups.get(pending_key)
                    if pending is not None:
                        if pending["amount_shannon"] != amount:
                            raise ApiError(
                                409, "idempotency_conflict",
                                "pending settlement for this "
                                "Idempotency-Key has a different amount")
                        invoice_addr = pending["invoice"]
                        payment_hash = pending.get("payment_hash")
                if invoice_addr is None:
                    try:
                        inv = seller_node.new_invoice(
                            amount, f"MeterKey topup {key_id}")
                        invoice_addr = (inv.get("invoice_address")
                                        or inv.get("invoice"))
                        payment_hash = inv.get("payment_hash")
                        if not payment_hash:
                            raise FiberError(
                                "new_invoice returned no payment_hash; "
                                "refusing to pay an unreconcilable invoice")
                        with self.lock:
                            self._pending_topups[pending_key] = {
                                "invoice": invoice_addr,
                                "payment_hash": payment_hash,
                                "amount_shannon": amount}
                            self._save_locked()
                        sent = buyer_node.send_payment_invoice(invoice_addr)
                        sent_hash = sent.get("payment_hash")
                        if not sent_hash:
                            raise FiberError("send_payment returned no "
                                             "payment_hash; outcome unknown")
                        if sent_hash != payment_hash:
                            raise FiberError("send_payment payment_hash "
                                             "mismatch; outcome unknown")
                        with self.lock:
                            self._pending_topups[pending_key][
                                "payment_hash"] = sent_hash
                            self._save_locked()
                    except FiberError as e:
                        raise ApiError(502, "fiber_settlement_failed", str(e))
        if not payment_hash:
            raise ApiError(502, "fiber_settlement_failed",
                           "pending settlement has no payment_hash; "
                           "outcome unknown, refusing to re-pay")
        # Confirm outside the lock.
        from fiber_client import FiberError, confirm_payment
        try:
            fiber_proof = confirm_payment(
                buyer_node, seller_node, payment_hash, invoice_addr,
                expected_amount=amount,
                timeout_s=self.fiber_timeout_s, poll_s=0.5)
        except FiberError as e:
            if e.definitive:
                # Known-dead payment/invoice: clear pending so a fresh
                # attempt with the same key may proceed. Branch on the
                # structured flag, never on message substrings (a
                # timeout message mentioning "Failed" must not clear).
                with self.lock:
                    self._pending_topups.pop(pending_key, None)
                    self._save_locked()
            raise ApiError(502, "fiber_settlement_failed", str(e))
        with self.lock:
            self._pending_topups.pop(pending_key, None)
            record = self.keys[key_id]
            prior = self._topup_idempotency.get((key_id, idempotency_key))
            if prior is not None:
                replay = json.loads(json.dumps(prior["response"]))
                replay["idempotent_replay"] = True
                self._save_locked()
                return replay
            # Crash-window guard: a previous attempt may have booked
            # this payment_hash before dying; never credit twice.
            if any(e.get("payment_hash") == fiber_proof["payment_hash"]
                   and e["type"] == "topup_fiber_testnet"
                   for e in self.ledger):
                self._save_locked()
                return {"key_id": key_id, "topped_up_shannon": amount,
                        "topped_up_ckb": shannon_to_ckb(amount),
                        "balance_shannon": record["balance_shannon"],
                        "balance_ckb": shannon_to_ckb(record["balance_shannon"]),
                        "ledger_seq": self.ledger[-1]["seq"], "tx_hash": None,
                        "payment_hash": fiber_proof["payment_hash"],
                        "settlement": "fiber_testnet_channel",
                        "idempotent_replay": True}
            return self._credit_topup_locked(record, amount, fiber_proof,
                                              idempotency_key)

    def _credit_topup_locked(self, record, amount, fiber_proof,
                              idempotency_key) -> dict:
        key_id = record["key_id"]
        record["balance_shannon"] += amount
        entry = self._append_ledger({
            "type": "topup_fiber_testnet" if fiber_proof else "topup_simulated",
            "key_id": key_id, "product_id": record["product_id"],
            "amount_shannon": amount,
            "balance_after_shannon": record["balance_shannon"],
            "channel": "fiber_testnet_channel" if fiber_proof else "simulated_fiber_channel",
            "tx_hash": None,
            "payment_hash": fiber_proof["payment_hash"] if fiber_proof else None,
            "fiber_invoice": fiber_proof["invoice"] if fiber_proof else None,
            "note": ("Settled over Fiber testnet channel (invoice Paid); "
                     "channel funding is on-chain, this payment is off-chain."
                     if fiber_proof else
                     "Simulated top-up: no Fiber node, no on-chain transaction.")})
        response = {"key_id": key_id, "topped_up_shannon": amount,
                    "topped_up_ckb": shannon_to_ckb(amount),
                    "balance_shannon": record["balance_shannon"],
                    "balance_ckb": shannon_to_ckb(record["balance_shannon"]),
                    "ledger_seq": entry["seq"], "tx_hash": None,
                    "payment_hash": fiber_proof["payment_hash"] if fiber_proof else None,
                    "settlement": "fiber_testnet_channel" if fiber_proof else "simulated",
                    "idempotent_replay": False}
        if idempotency_key:
            if len(self._topup_idempotency) >= 10_000:  # bounded, FIFO evict
                self._topup_idempotency.pop(next(iter(self._topup_idempotency)))
            self._topup_idempotency[(key_id, idempotency_key)] = {
                "amount_shannon": amount,
                "response": json.loads(json.dumps(response))}
            self._save_locked()  # idempotency + pending-clear must persist
        elif self.fiber:
            self._save_locked()
        return response

    # -- metered call --------------------------------------------------------
    @staticmethod
    def _mock_payload(endpoint: str, params: dict) -> dict:
        if endpoint == "weather":
            city = _clean_text(params.get("city", "Jining"), "city", 60)
            digest = int(hashlib.sha256(city.lower().encode()).hexdigest()[:8], 16)
            return {"city": city, "temperature_c": 5 + digest % 25,
                    "condition": ["sunny", "cloudy", "rain", "windy"][digest % 4],
                    "data_source": "mock", "note": "Mock weather data for demo metering only."}
        pair = _clean_text(params.get("pair", "USD/CNY"), "pair", 12).upper()
        if pair not in MOCK_FX:
            raise ApiError(400, "unknown_pair", f"mock FX supports {sorted(MOCK_FX)}")
        return {"pair": pair, "rate": MOCK_FX[pair], "data_source": "mock",
                "note": "Mock FX rate for demo metering only; not a market price."}

    def call_api(self, raw_key, endpoint, params: dict, idempotency_key=None) -> dict:
        if endpoint not in KNOWN_ENDPOINTS:
            raise ApiError(404, "endpoint_not_found", f"unknown endpoint; supported: {list(KNOWN_ENDPOINTS)}")
        if not isinstance(params, dict):
            raise ApiError(400, "invalid_field", "params must be an object")
        if idempotency_key is not None:
            idempotency_key = _clean_text(idempotency_key, "Idempotency-Key", 128)
        with self.lock:
            record = self._auth(raw_key)
            if record["key_id"] in self._pending_refunds:
                # Frozen while a refund of the whole balance is settling
                # outside the lock: spending now would double-spend it.
                raise ApiError(409, "refund_pending",
                               "a refund is pending for this key; retry after it settles")
            product = self.products[record["product_id"]]
            if endpoint not in product["endpoints"]:
                raise ApiError(403, "endpoint_not_in_product",
                               f"this product does not include the '{endpoint}' endpoint")
            # Validate payload before charging: a bad request must never bill.
            payload = self._mock_payload(endpoint, params)
            # Fingerprint the NORMALISED request (defaults filled, pair
            # upper-cased, unknown junk params dropped) so equivalent
            # retries replay instead of 409ing into a double charge.
            normalised = ({"city": payload["city"].lower()} if endpoint == "weather"
                          else {"pair": payload["pair"]})
            fingerprint = hashlib.sha256(json.dumps(
                {"endpoint": endpoint, "params": normalised}, sort_keys=True,
                ensure_ascii=False).encode()).hexdigest()
            if idempotency_key:
                prior = self._idempotency.get((record["key_id"], idempotency_key))
                if prior is not None:
                    if prior["fingerprint"] != fingerprint:
                        raise ApiError(409, "idempotency_conflict",
                                       "Idempotency-Key was already used with different parameters")
                    replay = json.loads(json.dumps(prior["response"]))
                    replay["idempotent_replay"] = True
                    return replay
                # Crash window: ledger append (atomic save) landed but the
                # idempotency record save did not. The ledger entry carries
                # the idempotency key, so replay from it — never re-charge.
                for e in self.ledger:
                    if (e.get("type") == "api_call"
                            and e.get("key_id") == record["key_id"]
                            and e.get("idempotency_key") == idempotency_key):
                        if e.get("fingerprint") != fingerprint:
                            raise ApiError(409, "idempotency_conflict",
                                           "Idempotency-Key was already used with different parameters")
                        return {"data": payload,
                                "invoice": self.invoices.get(e["invoice_id"], {}),
                                "billing": e["billing"],
                                "charged_shannon": e["charged_shannon"],
                                "charged_ckb": shannon_to_ckb(e["charged_shannon"]),
                                "balance_shannon": e.get("balance_after_shannon", record["balance_shannon"]),
                                "balance_ckb": shannon_to_ckb(e.get("balance_after_shannon", record["balance_shannon"])),
                                "free_remaining": e.get("free_remaining_after", record["free_remaining"]),
                                "low_balance": (e.get("free_remaining_after", 1) == 0
                                                and e.get("balance_after_shannon", 0) < product["price_shannon"] * LOW_BALANCE_CALLS),
                                "ledger_seq": e["seq"],
                                "idempotent_replay": True}
            now = time.time()
            times = self._call_times.setdefault(record["key_id"], deque())
            while times and times[0] <= now - 60:
                times.popleft()
            if len(times) >= self.rate_limit_per_min:
                raise ApiError(429, "rate_limited",
                               f"rate limit {self.rate_limit_per_min} calls/min per key; retry later",
                               retry_after_seconds=60)
            price = product["price_shannon"]
            if record["free_remaining"] > 0:
                record["free_remaining"] -= 1
                charged, kind = 0, "free_quota"
            elif record["balance_shannon"] >= price:
                record["balance_shannon"] -= price
                charged, kind = price, "paid"
            else:
                raise ApiError(
                    402, "insufficient_balance",
                    "Balance too low for this call. Top up and retry; the key "
                    "reactivates automatically after top-up. "
                    "余额不足：充值后重试，钥匙自动恢复。",
                    balance_shannon=record["balance_shannon"],
                    balance_ckb=shannon_to_ckb(record["balance_shannon"]),
                    price_shannon=price, price_ckb=shannon_to_ckb(price),
                    shortfall_shannon=price - record["balance_shannon"],
                    free_remaining=0, topup_endpoint="POST /api/topup",
                    topup_example={"key_id": record["key_id"], "amount_ckb": "1"})
            times.append(now)  # only successful metered calls consume quota
            invoice_id = "sim_inv_" + secrets.token_hex(8)
            invoice = {"invoice_id": invoice_id,
                       "kind": ("meterkey_metering_record" if self.fiber
                                else "simulated_fiber_invoice"),
                       "status": (("drawn_from_prepaid_balance" if self.fiber
                                   else "settled_simulated") if charged
                                  else "free_quota_no_invoice_due"),
                       "amount_shannon": charged, "amount_ckb": shannon_to_ckb(charged),
                       "endpoint": endpoint, "key_id": record["key_id"],
                       "product_id": product["product_id"], "on_chain": False,
                       "note": ("Per-call metering record against prepaid Fiber "
                                "balance; settlement happened at top-up."
                                if self.fiber else
                                "Simulated invoice: not issued or settled by a Fiber node.")}
            self.invoices[invoice_id] = invoice
            entry = self._append_ledger({
                "type": "api_call", "billing": kind, "endpoint": endpoint,
                "key_id": record["key_id"], "product_id": product["product_id"],
                "amount_shannon": -charged, "charged_shannon": charged,
                "balance_after_shannon": record["balance_shannon"],
                "free_remaining_after": record["free_remaining"],
                "idempotency_key": idempotency_key,
                "fingerprint": fingerprint if idempotency_key else None,
                "invoice_id": invoice_id})
            response = {
                "data": payload, "invoice": invoice, "billing": kind,
                "charged_shannon": charged, "charged_ckb": shannon_to_ckb(charged),
                "balance_shannon": record["balance_shannon"],
                "balance_ckb": shannon_to_ckb(record["balance_shannon"]),
                "free_remaining": record["free_remaining"],
                "low_balance": (record["free_remaining"] == 0
                                and record["balance_shannon"] < price * LOW_BALANCE_CALLS),
                "ledger_seq": entry["seq"], "idempotent_replay": False}
            if idempotency_key:
                if len(self._idempotency) >= 10_000:  # bounded demo memory, FIFO evict
                    self._idempotency.pop(next(iter(self._idempotency)))
                self._idempotency[(record["key_id"], idempotency_key)] = {
                    "fingerprint": fingerprint,
                    "response": json.loads(json.dumps(response))}
                # Persist AFTER recording idempotency: the ledger append
                # already saved once, but without this a restart+replay
                # would charge again.
                self._save_locked()
            return response

    # -- dashboard / ledger --------------------------------------------------
    def list_products(self) -> list:
        with self.lock:
            return [dict(p) for p in self.products.values()]

    def dashboard(self) -> dict:
        with self.lock:
            calls = [e for e in self.ledger if e["type"] == "api_call"]
            topups = [e for e in self.ledger if e["type"] in ("topup_simulated", "topup_fiber_testnet")]
            refunds = [e for e in self.ledger if e["type"] in ("refund_simulated", "refund_fiber_testnet")]
            per_endpoint: dict[str, dict] = {}
            for e in calls:
                slot = per_endpoint.setdefault(e["endpoint"], {"calls": 0, "revenue_shannon": 0})
                slot["calls"] += 1
                slot["revenue_shannon"] += e["charged_shannon"]
            for slot in per_endpoint.values():
                slot["revenue_ckb"] = shannon_to_ckb(slot["revenue_shannon"])
            per_product: dict[str, dict] = {}
            for pid in self.products:
                per_product[pid] = {"calls": 0, "paid_calls": 0, "free_calls": 0,
                                    "revenue_shannon": 0, "topups_shannon": 0,
                                    "refunded_shannon": 0,
                                    "outstanding_balance_shannon": 0, "keys_issued": 0}
            for e in calls:
                slot = per_product.setdefault(e["product_id"], {
                    "calls": 0, "paid_calls": 0, "free_calls": 0,
                    "revenue_shannon": 0, "topups_shannon": 0,
                    "refunded_shannon": 0, "outstanding_balance_shannon": 0,
                    "keys_issued": 0})
                slot["calls"] += 1
                slot["paid_calls" if e["billing"] == "paid" else "free_calls"] += 1
                slot["revenue_shannon"] += e["charged_shannon"]
            for e in topups:
                if e["product_id"] in per_product:
                    per_product[e["product_id"]]["topups_shannon"] += e["amount_shannon"]
            for e in refunds:
                if e["product_id"] in per_product:
                    per_product[e["product_id"]]["refunded_shannon"] += -e["amount_shannon"]
            for k in self.keys.values():
                slot = per_product[k["product_id"]]
                slot["keys_issued"] += 1
                slot["outstanding_balance_shannon"] += k["balance_shannon"]
            for slot in per_product.values():
                slot["revenue_ckb"] = shannon_to_ckb(slot["revenue_shannon"])
            revenue = sum(e["charged_shannon"] for e in calls)
            return {
                "mode": self.mode, "on_chain": False,
                "products": [dict(p) for p in self.products.values()],
                "keys_issued": len(self.keys),
                "keys_active": sum(1 for k in self.keys.values() if k["status"] == "active"),
                "keys_revoked": sum(1 for k in self.keys.values() if k["status"] != "active"),
                "per_product": per_product,
                "total_calls": len(calls),
                "paid_calls": sum(1 for e in calls if e["billing"] == "paid"),
                "free_calls": sum(1 for e in calls if e["billing"] == "free_quota"),
                "revenue_shannon": revenue, "revenue_ckb": shannon_to_ckb(revenue),
                "topups_shannon": sum(e["amount_shannon"] for e in topups),
                "refunded_shannon": sum(-e["amount_shannon"] for e in refunds),
                # Conservation: topups == revenue + outstanding + refunded
                "pending_settlements": len(self._pending_topups) + len(self._pending_refunds),
                "outstanding_balance_shannon": sum(k["balance_shannon"] for k in self.keys.values()),
                "per_endpoint": per_endpoint,
                "ledger_entries": len(self.ledger),
                "chain": self.verify_chain(full=False),
                "recent_ledger": [dict(e) for e in self.ledger[-20:]][::-1]}

    def ledger_page(self, limit: int, offset: int) -> dict:
        if isinstance(limit, bool) or not (1 <= limit <= 200):
            raise ApiError(400, "invalid_field", "limit must be between 1 and 200")
        if isinstance(offset, bool) or offset < 0:
            raise ApiError(400, "invalid_field", "offset must be >= 0")
        with self.lock:
            page = self.ledger[offset:offset + limit]
            return {"entries": [dict(e) for e in page], "total": len(self.ledger),
                    "limit": limit, "offset": offset, "chain": self.verify_chain(full=False)}


def seeded_store(**kwargs) -> MeterKeyStore:
    """One demo product, zero fake revenue: stats only grow from real calls
    made against this running demo (in-memory; restart resets everything)."""
    store = MeterKeyStore(**kwargs)
    if store.load_state() and store.products:
        return store
    store.create_product("Demo Weather + FX API", "0.01", 3, ["weather", "fx"])
    return store


DASHBOARD_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MeterKey — pay-per-call API metering on Fiber</title>
<style>
body{font-family:system-ui,sans-serif;margin:2rem auto;max-width:960px;padding:0 1rem;line-height:1.5}
.banner{background:#fff3cd;border:1px solid #d9a400;padding:.8rem 1rem;border-radius:.5rem}
.cards{display:flex;gap:1rem;flex-wrap:wrap}.card{border:1px solid #ccc;border-radius:.5rem;padding:.8rem 1rem;min-width:150px}
.card b{font-size:1.4rem;display:block}button{padding:.45rem .9rem;margin:.2rem;cursor:pointer}
pre{background:#111;color:#eee;padding:1rem;border-radius:.5rem;overflow:auto;max-height:320px}
table{border-collapse:collapse;width:100%}td,th{border:1px solid #ddd;padding:.35rem .5rem;text-align:left;font-size:.9rem}
.tablewrap{overflow-x:auto}button:disabled{opacity:.55;cursor:wait}
button:focus-visible{outline:3px solid #005fcc;outline-offset:2px}
</style></head><body>
<h1>MeterKey</h1>
<p>Pay-per-call API metering for API sellers: buyers pre-fund a channel, every
call auto-charges a micro-amount, low balance returns HTTP 402, and the seller
watches revenue and a per-entry ledger in real time.</p>
<p class="banner" id="mode-banner" aria-live="polite"><strong>Checking settlement mode…</strong></p>

<p><label>Seller token (only if server sets one):
<input id="seller-token" type="password" autocomplete="off" size="24"></label>
<button id="b-token">Apply</button></p>
<h2>Seller dashboard</h2>
<div class="cards">
 <div class="card">Total calls<b id="m-calls">–</b></div>
 <div class="card">Paid / free<b id="m-paidfree">–</b></div>
 <div class="card">Revenue (CKB)<b id="m-revenue">–</b></div>
 <div class="card">Keys issued<b id="m-keys">–</b></div>
 <div class="card">Ledger chain<b id="m-chain">–</b></div>
</div>
<p id="m-endpoints"></p>

<h2>Try the buyer flow</h2>
<ol>
<li><button id="b-key">1. Get a MeterKey</button> (demo product: 0.01 CKB/call, 3 free calls)</li>
<li><button id="b-call">2. Call weather API</button> <button id="b-fx">Call FX API</button></li>
<li><button id="b-topup">3. Top up 0.05 CKB</button> — needed once free quota and balance run out (402)</li>
<li><button id="b-status">4. Check my balance</button></li>
</ol>
<pre id="log" aria-live="polite">Responses will appear here.</pre>

<h2>Ledger (latest first)</h2>
<div class="tablewrap"><table><thead><tr><th scope="col">seq</th><th scope="col">type</th><th scope="col">endpoint</th><th scope="col">charged (shannon)</th>
<th scope="col">balance after</th><th scope="col">invoice</th><th scope="col">hash</th></tr></thead><tbody id="ledger"></tbody></table></div>

<script>
let meterKey = null, keyId = null, sellerToken = '';
const log = (label, obj) => {
  document.getElementById('log').textContent =
    label + "\\n" + JSON.stringify(obj, null, 2);
};
async function req(method, path, body, headers) {
  const res = await fetch(path, {method, headers: {'Content-Type': 'application/json',
    ...(sellerToken ? {'X-Seller-Token': sellerToken} : {}), ...(headers || {})},
    body: body ? JSON.stringify(body) : undefined});
  const data = await res.json().catch(() => ({}));
  return {status: res.status, data,
          balance: res.headers.get('X-MeterKey-Balance-Shannon'),
          charged: res.headers.get('X-MeterKey-Charged-Shannon')};
}
async function refresh() {
  const {status, data} = await req('GET', '/api/dashboard');
  if (status !== 200 || !data.chain) {
    document.getElementById('mode-banner').textContent =
      'Dashboard locked: enter the seller token above and Apply.';
    return;
  }
  const set = (id, v) => document.getElementById(id).textContent = v;
  const banner = document.getElementById('mode-banner');
  banner.textContent = data.mode === 'fiber_testnet'
    ? 'FIBER TESTNET MODE: top-ups settle over a real Fiber testnet payment '
      + 'channel (seller invoice paid by buyer node, credited only when Paid). '
      + 'Per-call metering is a local ledger against that prepaid balance; '
      + 'weather/FX payloads are mock data. Testnet CKB has no real value.'
    : 'SIMULATED MODE: no Fiber node is connected and nothing settles '
      + 'on-chain. Balances, top-ups and invoices are a local ledger for '
      + 'demonstration; weather/FX payloads are mock data.';
  set('m-calls', data.total_calls);
  set('m-paidfree', data.paid_calls + ' / ' + data.free_calls);
  set('m-revenue', data.revenue_ckb);
  set('m-keys', data.keys_issued);
  set('m-chain', data.chain.valid ? 'valid ✓' : 'BROKEN');
  const eps = Object.entries(data.per_endpoint)
    .map(([k, v]) => k + ': ' + v.calls + ' calls, ' + v.revenue_ckb + ' CKB').join(' · ');
  set('m-endpoints', eps || 'No calls yet.');
  const tbody = document.getElementById('ledger');
  tbody.replaceChildren(...data.recent_ledger.map(e => {
    const tr = document.createElement('tr');
    [e.seq, e.type + (e.billing ? '/' + e.billing : ''), e.endpoint || '—',
     e.charged_shannon ?? ('+' + e.amount_shannon), e.balance_after_shannon,
     e.invoice_id || '—', e.hash.slice(0, 12) + '…']
     .forEach(v => { const td = document.createElement('td'); td.textContent = v; tr.append(td); });
    return tr;
  }));
}
async function guarded(id, fn) {
  const btn = document.getElementById(id);
  if (btn.disabled) return;
  btn.disabled = true;
  try { await fn(); } finally { btn.disabled = false; }
}
document.getElementById('b-key').onclick = () => guarded('b-key', async () => {
  const dash = (await req('GET', '/api/dashboard')).data;
  if (!dash.products || !dash.products[0]) {
    log('Dashboard locked: enter the seller token above and Apply first.', {}); return;
  }
  const r = await req('POST', '/api/keys',
    {product_id: dash.products[0].product_id, buyer_label: 'demo-buyer'});
  meterKey = r.data.meter_key; keyId = r.data.key_id;
  log('MeterKey issued (shown once):', r.data); refresh();
});
async function callApi(endpoint, params) {
  if (!meterKey) { log('Get a MeterKey first.', {}); return; }
  const r = await req('POST', '/api/call/' + endpoint, params,
    {Authorization: 'Bearer ' + meterKey,
     'Idempotency-Key': 'ui-' + Date.now() + '-' + Math.random()});
  log('HTTP ' + r.status + ' · charged=' + r.charged + ' shannon · balance=' + r.balance, r.data);
  refresh();
}
document.getElementById('b-call').onclick = () => guarded('b-call', () => callApi('weather', {city: 'Jining'}));
document.getElementById('b-fx').onclick = () => guarded('b-fx', () => callApi('fx', {pair: 'USD/CNY'}));
document.getElementById('b-topup').onclick = () => guarded('b-topup', async () => {
  if (!keyId) { log('Get a MeterKey first.', {}); return; }
  const r = await req('POST', '/api/topup', {key_id: keyId, amount_ckb: '0.05'},
    {Authorization: 'Bearer ' + meterKey,
     'Idempotency-Key': 'ui-topup-' + Date.now() + '-' + Math.random()});
  log('Top-up HTTP ' + r.status + ':', r.data); refresh();
});
document.getElementById('b-status').onclick = async () => {
  if (!meterKey) { log('Get a MeterKey first.', {}); return; }
  const r = await req('GET', '/api/me', null, {Authorization: 'Bearer ' + meterKey});
  log('Balance HTTP ' + r.status + ':', r.data);
};
document.getElementById('b-token').onclick = () => {
  sellerToken = document.getElementById('seller-token').value; refresh();
};
refresh();
</script></body></html>
"""


def make_handler(store: MeterKeyStore, allowed_hosts=None):
    # DNS-rebinding guard: binding loopback is not enough — a hostile
    # site whose name re-resolves to 127.0.0.1 reaches this server with
    # its own Host/Origin pair, which the same-origin check alone would
    # accept. Only loopback Host names (plus an explicitly configured
    # bind host) are served.
    allowed = {h.lower() for h in (allowed_hosts or
                                    ("127.0.0.1", "localhost", "::1"))}
    class Handler(BaseHTTPRequestHandler):
        sys_version = ""
        timeout = 15  # slowloris: drop half-open requests
        server_version = "MeterKeyDemo/0.1"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # keep demo/test output clean
            pass

        # -- helpers ------------------------------------------------------
        def _send(self, status: int, body: bytes, content_type: str, extra=None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            # Close per response: an error path may not have consumed the
            # request body, and keep-alive would desync the next request.
            self.send_header("Connection", "close")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-MeterKey-Mode", store.mode)
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; script-src 'unsafe-inline'; "
                             "style-src 'unsafe-inline'")
            for k, v in (extra or {}).items():
                self.send_header(k, str(v))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, obj: dict, extra=None):
            payload = {"mode": store.mode, "on_chain": False, **obj}
            self._send(status, json.dumps(payload, ensure_ascii=False).encode(),
                       "application/json; charset=utf-8", extra)

        def _error(self, err: ApiError, headers=None):
            self._json(err.status, {"error": {"code": err.code, "message": err.message, **err.extra}},
                       headers)

        def _reject_transfer_encoding(self):
            # Chunked bodies are not decoded here; without this guard a
            # chunked metered call would ignore its (possibly invalid) body
            # and still charge for a default-parameter call.
            if self.headers.get("Transfer-Encoding"):
                raise ApiError(400, "unsupported_transfer_encoding",
                               "chunked transfer encoding is not supported; send Content-Length")

        def _check_host(self):
            host = (self.headers.get("Host") or "").strip().lower()
            if host.startswith("["):  # [::1]:8765
                name, _, port = host[1:].partition("]")
                port = port[1:] if port.startswith(":") else port
                if port and not (port.isascii() and port.isdigit()
                                 and 1 <= int(port) <= 65535):
                    raise ApiError(403, "invalid_host", "bad Host port")
            else:
                name, sep, port = host.rpartition(":")
                if not sep:
                    name, port = host, ""
                elif not (port.isascii() and port.isdigit()
                          and 1 <= int(port) <= 65535):
                    raise ApiError(403, "invalid_host", "bad Host port")
            if name not in allowed:
                raise ApiError(403, "invalid_host",
                               "Host header is not a loopback name")

        def _check_origin(self):
            # CSRF guard: a cross-origin browser POST carries Origin; our
            # own dashboard is same-origin. Non-browser clients send none.
            origin = self.headers.get("Origin")
            if origin:
                host = self.headers.get("Host", "")
                if urlparse(origin).netloc != host:
                    raise ApiError(403, "cross_origin_forbidden",
                                   "cross-origin requests are not accepted")

        def _body_json(self) -> dict:
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                # Also kills form/text-plain CSRF simple requests.
                raise ApiError(415, "unsupported_media_type",
                               "Content-Type must be application/json")
            raw_len = (self.headers.get("Content-Length") or "0").strip()
            if not re.fullmatch(r"[0-9]+", raw_len):
                # int() would swallow "3_7"/"+37"/unicode digits.
                raise ApiError(400, "invalid_header", "Content-Length must be a plain integer")
            length = int(raw_len)
            if length > 65_536:
                raise ApiError(413, "body_too_large", "request body exceeds 64 KiB")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                data = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError, RecursionError):
                raise ApiError(400, "invalid_json", "request body must be valid JSON")
            # Depth cap on the parsed value (brackets inside strings are
            # data, not nesting; parser recursion is caught above).
            stack, max_depth = [(data, 0)], 0
            while stack:
                node, depth = stack.pop()
                max_depth = max(max_depth, depth)
                if depth > 32:
                    raise ApiError(400, "invalid_json", "JSON nesting too deep")
                if isinstance(node, dict):
                    stack.extend((v, depth + 1) for v in node.values())
                elif isinstance(node, list):
                    stack.extend((v, depth + 1) for v in node)
            if not isinstance(data, dict):
                raise ApiError(400, "invalid_json", "request body must be a JSON object")
            return data

        def _raw_key(self):
            auth = self.headers.get("Authorization", "")
            if auth.lower().startswith("bearer ") and auth[7:].strip():
                return auth[7:].strip()
            return self.headers.get("X-MeterKey")

        # -- routing --------------------------------------------------------
        def do_GET(self):
            try:
                self._check_host()
                self._reject_transfer_encoding()
                parsed = urlparse(self.path)
                path, query = parsed.path.rstrip("/") or "/", parse_qs(parsed.query)
                if path == "/":
                    self._send(200, DASHBOARD_HTML.encode(), "text/html; charset=utf-8")
                elif path == "/health":
                    self._json(200, {"status": "ok", "service": "meterkey-demo"})
                elif path == "/api/dashboard":
                    store.check_seller(self.headers.get("X-Seller-Token"))
                    self._json(200, store.dashboard())
                elif path == "/api/products":
                    self._json(200, {"products": store.list_products()})
                elif path == "/api/me":
                    self._json(200, store.key_status(self._raw_key()))
                elif path == "/api/ledger":
                    store.check_seller(self.headers.get("X-Seller-Token"))
                    limit = self._int_query(query, "limit", 50)
                    offset = self._int_query(query, "offset", 0)
                    self._json(200, store.ledger_page(limit, offset))
                elif path == "/api/verify":
                    # Full O(n) re-hash: seller-gated like dashboard/ledger
                    # so an unauthenticated caller cannot force repeated
                    # full-chain verification (open only in tokenless
                    # loopback demo mode, same as other seller routes).
                    store.check_seller(self.headers.get("X-Seller-Token"))
                    self._json(200, {"chain": store.verify_chain()})
                elif path.startswith("/api/call/"):
                    params = {k: v[0] for k, v in query.items()}
                    self._metered(path.rsplit("/", 1)[1], params)
                else:
                    raise ApiError(404, "not_found", f"no route for GET {html.escape(path)}")
            except ApiError as err:
                self._error(err)
            except Exception:
                self._error(ApiError(500, "internal_error", "internal error"))

        def do_POST(self):
            try:
                self._reject_transfer_encoding()
                self._check_host()
                self._check_origin()
                path = urlparse(self.path).path.rstrip("/") or "/"
                if path == "/api/products":
                    store.check_seller(self.headers.get("X-Seller-Token"))
                    b = self._body_json()
                    self._json(201, {"product": store.create_product(
                        b.get("name"), b.get("price_ckb"), b.get("free_quota", 0),
                        b.get("endpoints"))})
                elif path == "/api/keys":
                    # Issuing keys mints free quota: seller-only whenever a
                    # seller token is configured (open only in tokenless
                    # local demo mode, where the banner says simulated).
                    store.check_seller(self.headers.get("X-Seller-Token"))
                    b = self._body_json()
                    self._json(201, store.issue_key(b.get("product_id"), b.get("buyer_label")))
                elif path == "/api/topup":
                    b = self._body_json()
                    if store.seller_token:
                        # Top-up moves real (testnet) funds in fiber mode:
                        # require seller token OR the buyer's own MeterKey
                        # matching key_id. Knowing a key_id alone is not
                        # enough to trigger a payment.
                        try:
                            store.check_seller(self.headers.get("X-Seller-Token"))
                        except ApiError:
                            status = store.key_status(self._raw_key())
                            if status["key_id"] != b.get("key_id"):
                                raise ApiError(403, "topup_forbidden",
                                               "MeterKey does not match key_id")
                    self._json(200, store.topup(b.get("key_id"), b.get("amount_ckb"),
                                                self.headers.get("Idempotency-Key")))
                elif path == "/api/keys/revoke":
                    store.check_seller(self.headers.get("X-Seller-Token"))
                    b = self._body_json()
                    self._json(200, store.revoke_key(b.get("key_id")))
                elif path == "/api/keys/rotate":
                    store.check_seller(self.headers.get("X-Seller-Token"))
                    b = self._body_json()
                    self._json(200, store.rotate_key(b.get("key_id")))
                elif path == "/api/refund":
                    store.check_seller(self.headers.get("X-Seller-Token"))
                    b = self._body_json()
                    self._json(200, store.refund_unspent(b.get("key_id")))
                elif path.startswith("/api/call/"):
                    self._metered(path.rsplit("/", 1)[1], self._body_json())
                else:
                    raise ApiError(404, "not_found", f"no route for POST {html.escape(path)}")
            except ApiError as err:
                extra = ({"Retry-After": str(err.extra["retry_after_seconds"])}
                         if err.status == 429 and "retry_after_seconds" in err.extra
                         else None)
                self._error(err, extra)
            except Exception:
                self._error(ApiError(500, "internal_error", "internal error"))

        def _int_query(self, query, name, default):
            raw = query.get(name, [None])[0]
            if raw is None:
                return default
            if not re.fullmatch(r"-?[0-9]+", raw.strip()):
                raise ApiError(400, "invalid_field", f"{name} must be an integer")
            return int(raw)

        def _metered(self, endpoint, params):
            result = store.call_api(self._raw_key(), endpoint, params,
                                    self.headers.get("Idempotency-Key"))
            headers = {
                "X-MeterKey-Charged-Shannon": result["charged_shannon"],
                "X-MeterKey-Balance-Shannon": result["balance_shannon"],
                "X-MeterKey-Free-Remaining": result["free_remaining"],
                "X-MeterKey-Invoice": result["invoice"]["invoice_id"],
                "X-MeterKey-Low-Balance": str(result["low_balance"]).lower(),
            }
            self._json(200, result, headers)

        def do_HEAD(self):
            try:
                self._check_host()
            except ApiError:
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            # Mirror GET route existence (no side effects, never a body):
            # unknown paths must not report 200.
            path = urlparse(self.path).path.rstrip("/") or "/"
            known = path in ("/", "/health", "/api/dashboard", "/api/products",
                             "/api/ledger", "/api/verify")
            # /api/me requires a key on GET (401 without one); HEAD must not
            # claim 200 for it, and must not authenticate-and-charge either.
            status = 200 if known else (401 if path == "/api/me" else 404)
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8" if path == "/"
                             else "application/json; charset=utf-8")
            self.send_header("Content-Length", "0")
            self.send_header("X-MeterKey-Mode", store.mode)
            self.send_header("Connection", "close")
            self.end_headers()  # HEAD: headers only, never a body

        def _method_not_allowed(self):
            self._error(ApiError(405, "method_not_allowed", "method not allowed"),
                        {"Allow": "GET, POST, HEAD"})

        def do_OPTIONS(self): self._method_not_allowed()
        def do_PUT(self): self._method_not_allowed()
        def do_DELETE(self): self._method_not_allowed()
        def do_PATCH(self): self._method_not_allowed()

    return Handler


def _port(value):
    port = int(value)
    if not (0 <= port <= 65535):
        raise argparse.ArgumentTypeError("port must be 0-65535")
    return port


def main():
    parser = argparse.ArgumentParser(description="MeterKey pay-per-call demo")
    parser.add_argument("--port", type=lambda v: _port(v), default=8765)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--state-file", default=os.environ.get("METERKEY_STATE_FILE"))
    args = parser.parse_args()
    seller_token = os.environ.get("METERKEY_SELLER_TOKEN")
    if args.host not in ("127.0.0.1", "localhost", "::1") and not seller_token:
        # Fail closed: tokenless seller endpoints (mint keys, refund,
        # ledger) must never be reachable beyond loopback.
        raise SystemExit("refusing to bind beyond loopback without "
                         "METERKEY_SELLER_TOKEN")
    fiber = None
    buyer_rpc = os.environ.get("METERKEY_FIBER_BUYER_RPC")
    seller_rpc = os.environ.get("METERKEY_FIBER_SELLER_RPC")
    if bool(buyer_rpc) != bool(seller_rpc):
        print("WARNING: only one of METERKEY_FIBER_BUYER_RPC / "
              "METERKEY_FIBER_SELLER_RPC set; staying in SIMULATED mode.")
    if buyer_rpc and seller_rpc:
        # Fail closed: real settlement requires a seller token (refund /
        # mint endpoints move real testnet funds) and a state file
        # (pending intents must survive a crash, else double-pay).
        if not seller_token:
            raise SystemExit("refusing fiber_testnet settlement without "
                             "METERKEY_SELLER_TOKEN")
        if not args.state_file:
            raise SystemExit("refusing fiber_testnet settlement without a "
                             "state file (--state-file / "
                             "METERKEY_STATE_FILE): pending intents must "
                             "persist across crashes")
        from fiber_client import FiberNode
        fiber = (FiberNode(buyer_rpc), FiberNode(seller_rpc))
        print(f"Fiber testnet settlement ON: buyer={buyer_rpc} seller={seller_rpc}")
    store = seeded_store(fiber_settlement=fiber, seller_token=seller_token,
                         state_file=args.state_file)
    hosts = {"127.0.0.1", "localhost", "::1", args.host.lower()}
    server = ThreadingHTTPServer((args.host, args.port),
                                 make_handler(store, allowed_hosts=hosts))
    print(f"MeterKey demo mode={store.mode} at http://{args.host}:{args.port}/"
          "  — Ctrl+C to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()

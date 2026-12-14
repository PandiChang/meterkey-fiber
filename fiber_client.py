#!/usr/bin/env python3
"""Minimal Fiber Network Node (fnn) JSON-RPC client for MeterKey.

Talks to two local fnn nodes: the seller node creates invoices, the buyer
node pays them over a real Fiber testnet payment channel. Amounts cross the
RPC boundary as hex strings of shannons (1 CKB = 10^8 shannons), per the
fnn RPC convention. No third-party dependencies.

Honesty rule: every failure raises FiberError; callers must never credit a
balance on a failed or unconfirmed payment.
"""
from __future__ import annotations

import json
import math
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse


class FiberError(Exception):
    """definitive=True means the payment/invoice is known dead (Failed /
    Cancelled / Expired), so a pending record may be cleared and a fresh
    attempt allowed. Anything else is outcome-unknown: pending must be
    kept and reconciled, never blindly re-sent. Callers must branch on
    this flag, never on substrings of the message."""

    def __init__(self, message, definitive=False):
        super().__init__(message)
        self.definitive = definitive


def _hex(n: int) -> str:
    if isinstance(n, bool) or not isinstance(n, int) or n < 0:
        raise FiberError(f"amount must be a non-negative int, got {n!r}")
    return hex(n)


class FiberNode:
    def __init__(self, rpc_url: str, timeout: float = 15.0):
        if not isinstance(rpc_url, str):
            raise FiberError("fiber RPC URL must be a string")
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 0 < timeout <= 300):
            raise FiberError("fiber RPC timeout must be in (0, 300] seconds")
        parsed = urlparse(rpc_url)
        try:
            port = parsed.port
        except ValueError:
            raise FiberError("fiber RPC URL has an invalid port")
        if (parsed.username or parsed.password or parsed.query
                or parsed.fragment or parsed.path not in ("", "/")
                or (port is not None and not (1 <= port <= 65535))):
            raise FiberError("fiber RPC URL must be plain http://loopback:port")
        if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
            # fnn RPC can move funds; never point this demo client at a
            # remote unauthenticated endpoint by accident. hostname is
            # parsed properly: 127.0.0.1.evil.example and userinfo tricks
            # (127.0.0.1@evil.example) do not pass.
            raise FiberError("fiber RPC URL must be loopback (127.0.0.1/localhost)")
        self.rpc_url = rpc_url.rstrip("/") + "/"
        self.timeout = timeout
        self._id = 0

    def call(self, method: str, params: dict | None = None):
        self._id += 1
        body = json.dumps({"id": self._id, "jsonrpc": "2.0",
                           "method": method, "params": [params or {}]}).encode()
        req = urllib.request.Request(self.rpc_url, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read(1_048_577)  # cap: a buggy/hostile node
                if len(raw) > 1_048_576:    # must not OOM the demo
                    raise FiberError(f"fiber RPC {method}: response too large")
                payload = json.loads(raw.decode())
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as e:
            raise FiberError(f"fiber RPC {method} unreachable: {type(e).__name__}") from e
        # Validate shape BEFORE indexing: a non-dict payload (list/str/int
        # from a confused or hostile endpoint) must be a FiberError, not
        # an uncaught TypeError escaping the settlement path.
        if not isinstance(payload, dict):
            raise FiberError(f"fiber RPC {method}: malformed response (not an object)")
        if payload.get("id") != self._id:
            # A mismatched id means this is not the answer to our request
            # (confused/hostile endpoint); never settle on it.
            raise FiberError(f"fiber RPC {method}: response id mismatch")
        if payload.get("error"):
            err = payload["error"]
            msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            raise FiberError(f"fiber RPC {method} error: {msg}")
        if "result" not in payload:
            raise FiberError(f"fiber RPC {method}: malformed response (no result)")
        return payload["result"]

    def _dict_call(self, method, params=None) -> dict:
        result = self.call(method, params)
        if not isinstance(result, dict):
            raise FiberError(f"fiber RPC {method}: expected object result")
        return result

    def node_info(self) -> dict:
        return self._dict_call("node_info")

    def list_channels(self) -> list:
        result = self.call("list_channels")
        if isinstance(result, dict):
            channels = result.get("channels", [])
            return channels if isinstance(channels, list) else []
        return result if isinstance(result, list) else []

    def new_invoice(self, amount_shannon: int, description: str,
                    expiry_seconds: int = 3600) -> dict:
        result = self._dict_call("new_invoice", {
            "amount": _hex(amount_shannon), "currency": "Fibt",
            "description": (description if isinstance(description, str) else "")[:200],
            "expiry": _hex(expiry_seconds)})
        invoice = result.get("invoice_address") or result.get("invoice")
        if not invoice or not str(invoice).startswith("fibt"):
            raise FiberError("fiber new_invoice returned no fibt invoice_address")
        return result

    def send_payment_invoice(self, invoice: str) -> dict:
        return self._dict_call("send_payment", {"invoice": invoice})

    def send_keysend(self, target_pubkey: str, amount_shannon: int) -> dict:
        return self._dict_call("send_payment", {
            "target_pubkey": target_pubkey, "amount": _hex(amount_shannon),
            "keysend": True})

    def get_payment(self, payment_hash: str) -> dict:
        return self._dict_call("get_payment", {"payment_hash": payment_hash})

    def get_invoice(self, payment_hash: str) -> dict:
        return self._dict_call("get_invoice", {"payment_hash": payment_hash})


def _status_of(obj) -> str:
    if not isinstance(obj, dict):
        return ""
    for key in ("status", "state"):
        val = obj.get(key)
        if isinstance(val, str):
            return val
        if isinstance(val, dict):
            name = val.get("state_name") or val.get("status")
            if name:
                return str(name)
    return ""


def _amount_of(obj) -> int | None:
    """Strict amount extraction: non-negative int, plain decimal string,
    or 0x hex string (fnn convention). Anything else (bool, float,
    negative, signed/underscored/spaced string, garbage) is None, and
    callers expecting an amount must treat None as unverifiable —
    never as a match."""
    if not isinstance(obj, dict):
        return None
    for key in ("amount", "amount_shannon"):
        val = obj.get(key)
        if isinstance(val, bool):
            continue
        if isinstance(val, int):
            return val if 0 <= val <= 10**15 else None
        if isinstance(val, str):
            if len(val) > 40:  # int() digit limit must never escape
                continue
            if val.startswith("0x") and len(val) > 2 and all(
                    c in "0123456789abcdefABCDEF" for c in val[2:]):
                return int(val, 16)
            if val.isascii() and val.isdigit():
                return int(val)
    inner = obj.get("invoice")
    if isinstance(inner, dict):
        return _amount_of(inner)
    return None


def confirm_payment(buyer: FiberNode, seller: FiberNode, payment_hash: str,
                    invoice: str, expected_amount: int | None = None,
                    timeout_s: float = 120.0, poll_s: float = 2.0) -> dict:
    """Poll an existing payment to Success + seller invoice Paid.

    Used both after sending and when reconciling a pending settlement on
    retry, so an uncertain first attempt is never blindly re-paid."""
    poll_s = max(0.01, poll_s)
    deadline = time.time() + max(0.0, timeout_s)
    while True:
        payment = buyer.get_payment(payment_hash)
        status = _status_of(payment)
        if status == "Failed":
            raise FiberError(f"fiber payment {payment_hash} Failed; not crediting",
                             definitive=True)
        if status == "Success":
            paid_amount = _amount_of(payment)
            if expected_amount is not None and paid_amount != expected_amount:
                # Missing/malformed amount (None) is unverifiable, not a
                # match: never credit on Success alone.
                raise FiberError(
                    f"fiber payment amount {paid_amount} != expected "
                    f"{expected_amount}; not crediting")
            inv = seller.get_invoice(payment_hash)
            inv_status = _status_of(inv)
            if inv_status == "Paid":
                inv_amount = _amount_of(inv)
                if (expected_amount is not None
                        and inv_amount != expected_amount):
                    raise FiberError(
                        f"seller invoice amount {inv_amount} != expected "
                        f"{expected_amount}; not crediting")
                return {"payment_hash": payment_hash,
                        "payment_status": "Success",
                        "invoice_status": "Paid", "invoice": invoice}
            if inv_status in ("Cancelled", "Expired"):
                raise FiberError(
                    f"seller invoice {inv_status}; not crediting",
                    definitive=True)
        if time.time() >= deadline:
            raise FiberError(
                f"fiber payment {payment_hash} still {status or 'unknown'} "
                f"after {timeout_s:.0f}s; outcome uncertain, not crediting "
                "(retry with same Idempotency-Key to reconcile)")
        time.sleep(poll_s)


def pay_invoice_and_confirm(buyer: FiberNode, seller: FiberNode,
                            invoice: str, timeout_s: float = 120.0,
                            poll_s: float = 2.0,
                            expected_amount: int | None = None) -> dict:
    """Pay `invoice` from buyer node; return only on confirmed Success+Paid.

    Raises FiberError on Failed, timeout, or any unverifiable state, so the
    caller can refuse to credit the buyer's MeterKey balance.
    """
    sent = buyer.send_payment_invoice(invoice)
    payment_hash = sent.get("payment_hash")
    if not payment_hash:
        raise FiberError("send_payment returned no payment_hash; outcome unknown, not crediting")
    return confirm_payment(buyer, seller, payment_hash, invoice,
                           expected_amount=expected_amount,
                           timeout_s=timeout_s, poll_s=poll_s)

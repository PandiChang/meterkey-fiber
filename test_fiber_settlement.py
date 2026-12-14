#!/usr/bin/env python3
"""Fiber settlement + hardening tests with fake fnn nodes (no network).
Run: python3 -m unittest test_fiber_settlement -v"""
import os
import tempfile
import unittest

from fiber_client import FiberError, FiberNode, pay_invoice_and_confirm
from meterkey import ApiError, MeterKeyStore


def _dump_state(path, state):
    import json
    with open(path, "w") as fh:
        json.dump(state, fh)


class FakeSeller:
    def __init__(self, invoice_status="Paid"):
        self.invoice_status = invoice_status
        self.created = []
        self.invoice_amount = None
        self.keysend_amount = None

    def new_invoice(self, amount, description, expiry_seconds=3600):
        self.created.append((amount, description))
        self.invoice_amount = amount
        return {"invoice_address": "fibt1fakeinvoice", "payment_hash": "0xabc"}

    def get_invoice(self, payment_hash):
        # Real fnn reports the amount (hex shannon); confirmation now
        # requires it to match exactly.
        return {"status": self.invoice_status,
                "amount": hex(self.invoice_amount or 0)}

    def node_info(self):
        return {"pubkey": "02seller"}

    def send_keysend(self, pubkey, amount):
        self.keysend_amount = amount
        return {"payment_hash": "0xrefund", "status": "Success"}

    def get_payment(self, payment_hash):
        return {"status": "Success",
                "amount": hex(self.keysend_amount or 0)}


class FakeBuyer:
    def __init__(self, status="Success", amount=5_000_000):
        self.status = status
        self.amount = amount
        self.paid = []

    def send_payment_invoice(self, invoice):
        self.paid.append(invoice)
        return {"payment_hash": "0xabc", "status": self.status}

    def get_payment(self, payment_hash):
        return {"status": self.status, "amount": hex(self.amount)}

    def node_info(self):
        return {"pubkey": "02buyer"}


def fiber_store(buyer=None, seller=None, **kw):
    kw.setdefault("fiber_timeout_s", 2.0)
    store = MeterKeyStore(fiber_settlement=(buyer or FakeBuyer(),
                                            seller or FakeSeller()), **kw)
    product = store.create_product("API", "0.01", 0, ["weather"])
    issued = store.issue_key(product["product_id"], "buyer-a")
    return store, issued


class FiberTopupTest(unittest.TestCase):
    def test_topup_credits_only_after_success_and_paid(self):
        store, issued = fiber_store()
        r = store.topup(issued["key_id"], "0.05", "t-1")
        self.assertEqual(r["settlement"], "fiber_testnet_channel")
        self.assertEqual(r["payment_hash"], "0xabc")
        self.assertEqual(store.key_status(issued["meter_key"])["balance_shannon"],
                         5_000_000)
        entry = store.ledger[-1]
        self.assertEqual(entry["type"], "topup_fiber_testnet")
        self.assertEqual(entry["mode"], "fiber_testnet")
        self.assertEqual(store.dashboard()["topups_shannon"], 5_000_000)

    def test_failed_payment_never_credits(self):
        store, issued = fiber_store(buyer=FakeBuyer(status="Failed"))
        with self.assertRaises(ApiError) as ctx:
            store.topup(issued["key_id"], "0.05", "t-fail")
        self.assertEqual(ctx.exception.status, 502)
        self.assertEqual(store.key_status(issued["meter_key"])["balance_shannon"], 0)
        self.assertEqual(store.dashboard()["topups_shannon"], 0)

    def test_unpaid_invoice_never_credits(self):
        store, issued = fiber_store(seller=FakeSeller(invoice_status="Open"))
        with self.assertRaises(ApiError):
            store.topup(issued["key_id"], "0.05", "t-open")
        self.assertEqual(store.key_status(issued["meter_key"])["balance_shannon"], 0)

    def test_pay_confirm_timeout_raises(self):
        buyer = FakeBuyer(status="Inflight")
        with self.assertRaises(FiberError):
            pay_invoice_and_confirm(buyer, FakeSeller(), "fibt1x",
                                    timeout_s=0.05, poll_s=0.01)

    def test_pending_persisted_before_send_retry_never_repays(self):
        class FlakyBuyer(FakeBuyer):
            def send_payment_invoice(self, invoice):
                self.paid.append(invoice)
                raise FiberError("response lost; outcome unknown")
        buyer = FlakyBuyer()
        store, issued = fiber_store(buyer=buyer)
        with self.assertRaises(ApiError):
            store.topup(issued["key_id"], "0.05", "t-flaky")
        # Pending (with invoice payment_hash) survived the lost response.
        self.assertIn((issued["key_id"], "t-flaky"), store._pending_topups)
        r = store.topup(issued["key_id"], "0.05", "t-flaky")
        self.assertEqual(len(buyer.paid), 1)  # reconciled, never re-paid
        self.assertEqual(r["balance_shannon"], 5_000_000)

    def test_crash_window_retry_never_double_credits(self):
        store, issued = fiber_store()
        store.topup(issued["key_id"], "0.05", "t-crash")
        # Simulate dying after ledger append, before idempotency persist:
        store._topup_idempotency.clear()
        store._pending_topups[(issued["key_id"], "t-crash")] = {
            "invoice": "fibt1fakeinvoice", "payment_hash": "0xabc",
            "amount_shannon": 5_000_000}
        r = store.topup(issued["key_id"], "0.05", "t-crash")
        self.assertTrue(r["idempotent_replay"])
        self.assertEqual(r["balance_shannon"], 5_000_000)

    def test_rpc_url_must_be_loopback(self):
        with self.assertRaises(FiberError):
            FiberNode("https://example.com:8227")


class HardeningTest(unittest.TestCase):
    def test_seller_token(self):
        store = MeterKeyStore(seller_token="s3cret")
        with self.assertRaises(ApiError) as ctx:
            store.check_seller("wrong")
        self.assertEqual(ctx.exception.status, 401)
        store.check_seller("s3cret")  # no raise
        MeterKeyStore().check_seller(None)  # unset = local demo, no raise

    def test_rate_limit(self):
        store = MeterKeyStore(rate_limit_per_min=3)
        product = store.create_product("API", "0.01", 10, ["weather"])
        issued = store.issue_key(product["product_id"], "b")
        for _ in range(3):
            store.call_api(issued["meter_key"], "weather", {})
        with self.assertRaises(ApiError) as ctx:
            store.call_api(issued["meter_key"], "weather", {})
        self.assertEqual(ctx.exception.status, 429)

    def test_rotate_kills_old_key_keeps_balance(self):
        store, issued = fiber_store()
        store.topup(issued["key_id"], "0.05", "t-rot")
        rotated = store.rotate_key(issued["key_id"])
        with self.assertRaises(ApiError) as ctx:
            store.call_api(issued["meter_key"], "weather", {})
        self.assertEqual(ctx.exception.status, 401)
        r = store.call_api(rotated["meter_key"], "weather", {})
        self.assertEqual(r["balance_shannon"], 4_000_000)

    def test_refund_zeroes_balance_fiber_and_simulated(self):
        store, issued = fiber_store()
        store.topup(issued["key_id"], "0.05", "t-ref")
        r = store.refund_unspent(issued["key_id"])
        self.assertEqual((r["refunded_shannon"], r["balance_shannon"]),
                         (5_000_000, 0))
        self.assertEqual(r["payment_hash"], "0xrefund")
        self.assertEqual(store.refund_unspent(issued["key_id"])["refunded_shannon"], 0)

    def test_persistence_roundtrip_and_tamper_refusal(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            store = MeterKeyStore(state_file=path)
            product = store.create_product("API", "0.01", 1, ["weather"])
            issued = store.issue_key(product["product_id"], "b")
            store.topup(issued["key_id"], "0.05")
            store.call_api(issued["meter_key"], "weather", {})
            # restart: state reloads, balance + chain intact, key still works
            store2 = MeterKeyStore(state_file=path)
            self.assertTrue(store2.load_state())
            self.assertEqual(
                store2.key_status(issued["meter_key"])["balance_shannon"], 5_000_000)
            self.assertTrue(store2.verify_chain()["valid"])
            # tamper persisted ledger -> load must refuse
            import json
            with open(path) as fh:
                state = json.load(fh)
            state["ledger"][0]["amount_shannon"] = 999
            _dump_state(path, state)
            with self.assertRaises(RuntimeError):
                MeterKeyStore(state_file=path).load_state()

    def test_multi_product_isolation(self):
        store = MeterKeyStore()
        pa = store.create_product("A", "0.01", 0, ["weather"])
        pb = store.create_product("B", "0.02", 0, ["fx"])
        ka = store.issue_key(pa["product_id"], "buyer")
        kb = store.issue_key(pb["product_id"], "buyer")
        store.topup(ka["key_id"], "1")
        with self.assertRaises(ApiError) as ctx:  # B key has no balance
            store.call_api(kb["meter_key"], "fx", {})
        self.assertEqual(ctx.exception.status, 402)
        with self.assertRaises(ApiError) as ctx:  # A key cannot use B endpoint
            store.call_api(ka["meter_key"], "fx", {})
        self.assertEqual(ctx.exception.status, 403)


class RegressionTest(unittest.TestCase):
    """Adversarial-review regressions (2026-12-13 deep review)."""

    def test_loopback_bypass_urls_rejected(self):
        for url in ("http://127.0.0.1.evil.example:8227",
                    "http://localhost.evil.example:8227",
                    "http://127.0.0.1@evil.example:8227"):
            with self.assertRaises(FiberError):
                FiberNode(url)
        FiberNode("http://127.0.0.1:8227")  # ok

    def test_idempotency_survives_restart(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            store = MeterKeyStore(state_file=path)
            product = store.create_product("API", "0.01", 0, ["weather"])
            issued = store.issue_key(product["product_id"], "b")
            store.topup(issued["key_id"], "0.05", "top-1")
            store.call_api(issued["meter_key"], "weather", {}, "call-1")
            store2 = MeterKeyStore(state_file=path)
            self.assertTrue(store2.load_state())
            replay = store2.topup(issued["key_id"], "0.05", "top-1")
            self.assertTrue(replay["idempotent_replay"])
            replay2 = store2.call_api(issued["meter_key"], "weather", {}, "call-1")
            self.assertTrue(replay2["idempotent_replay"])
            self.assertEqual(
                store2.key_status(issued["meter_key"])["balance_shannon"],
                4_000_000)

    def test_uncertain_topup_reconciles_not_double_pays(self):
        buyer = FakeBuyer(status="Inflight")
        store, issued = fiber_store(buyer=buyer, fiber_timeout_s=0.2)
        with self.assertRaises(ApiError):
            store.topup(issued["key_id"], "0.05", "t-uncertain")
        self.assertEqual(len(buyer.paid), 1)
        buyer.status = "Success"  # payment actually landed
        r = store.topup(issued["key_id"], "0.05", "t-uncertain")
        self.assertEqual(len(buyer.paid), 1)  # reconciled, not re-paid
        self.assertEqual(r["balance_shannon"], 5_000_000)

    def test_fiber_topup_requires_idempotency_key(self):
        store, issued = fiber_store()
        with self.assertRaises(ApiError) as ctx:
            store.topup(issued["key_id"], "0.05")
        self.assertEqual(ctx.exception.code, "idempotency_key_required")

    def test_refund_conservation_dashboard(self):
        store = MeterKeyStore()
        product = store.create_product("API", "0.01", 0, ["weather"])
        issued = store.issue_key(product["product_id"], "b")
        store.topup(issued["key_id"], "0.05")
        store.call_api(issued["meter_key"], "weather", {})
        store.refund_unspent(issued["key_id"])
        dash = store.dashboard()
        self.assertEqual(dash["topups_shannon"],
                         dash["revenue_shannon"]
                         + dash["outstanding_balance_shannon"]
                         + dash["refunded_shannon"])

    def test_state_balance_tamper_refused(self):
        import json
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            store = MeterKeyStore(state_file=path)
            product = store.create_product("API", "0.01", 0, ["weather"])
            issued = store.issue_key(product["product_id"], "b")
            store.topup(issued["key_id"], "0.05")
            with open(path) as fh:
                state = json.load(fh)
            state["keys"][issued["key_id"]]["balance_shannon"] = 999_000_000
            _dump_state(path, state)
            with self.assertRaises(RuntimeError):
                MeterKeyStore(state_file=path).load_state()

    def test_surrogate_label_rejected(self):
        store = MeterKeyStore()
        product = store.create_product("API", "0.01", 0, ["weather"])
        with self.assertRaises(ApiError):
            store.issue_key(product["product_id"], "\ud800x")

    def test_fingerprint_normalised_replay(self):
        store = MeterKeyStore()
        product = store.create_product("API", "0.01", 0, ["weather", "fx"])
        issued = store.issue_key(product["product_id"], "b")
        store.topup(issued["key_id"], "0.05")
        store.call_api(issued["meter_key"], "fx", {"pair": "usd/cny"}, "c-1")
        replay = store.call_api(issued["meter_key"], "fx",
                                {"pair": "USD/CNY", "junk": 1}, "c-1")
        self.assertTrue(replay["idempotent_replay"])


class MutualReviewP0Test(unittest.TestCase):
    """Round-33: Yingdi mutual-review P0 x4 regression tests."""

    def test_refund_response_lost_never_double_refunds(self):
        class FlakySeller(FakeSeller):
            def __init__(self):
                super().__init__()
                self.keysend_calls = 0
            def send_keysend(self, pubkey, amount):
                self.keysend_calls += 1
                raise FiberError("response lost; outcome unknown")
        seller = FlakySeller()
        store, issued = fiber_store(seller=seller)
        store.topup(issued["key_id"], "0.05", "t-r1")
        with self.assertRaises(ApiError):
            store.refund_unspent(issued["key_id"])
        # Intent persisted before send; retry must refuse, not re-send.
        self.assertIn(issued["key_id"], store._pending_refunds)
        with self.assertRaises(ApiError):
            store.refund_unspent(issued["key_id"])
        self.assertEqual(seller.keysend_calls, 1)

    def test_topup_invoice_without_hash_refused_before_paying(self):
        class NoHashSeller(FakeSeller):
            def new_invoice(self, amount, description, expiry_seconds=3600):
                return {"invoice_address": "fibt1fakeinvoice"}
        buyer = FakeBuyer()
        store, issued = fiber_store(buyer=buyer, seller=NoHashSeller())
        with self.assertRaises(ApiError):
            store.topup(issued["key_id"], "0.05", "t-nh")
        self.assertEqual(buyer.paid, [])  # never paid

    def test_call_crash_window_never_double_charges(self):
        store, issued = fiber_store()
        store.topup(issued["key_id"], "0.05", "t-cw")
        r1 = store.call_api(issued["meter_key"], "weather", {}, "c-cw")
        bal = r1["balance_shannon"]
        store._idempotency.clear()  # died before idempotency save
        r2 = store.call_api(issued["meter_key"], "weather", {}, "c-cw")
        self.assertTrue(r2["idempotent_replay"])
        self.assertEqual(r2["balance_shannon"], bal)

    def test_missing_amount_rejected_not_zero_credited(self):
        store, issued = fiber_store()
        for bad in (None, "", "  "):
            with self.assertRaises(ApiError):
                store.topup(issued["key_id"], bad, "t-bad")
        self.assertEqual(
            store.key_status(issued["meter_key"])["balance_shannon"], 0)


class MutualReviewP1Test(unittest.TestCase):
    """迎娣 #336 23:28 P1 七项回归。"""

    def test_pending_not_cleared_by_failed_substring(self):
        # Timeout message contains the word Failed (in the status text)
        # but outcome is unknown: pending must survive, retry reconciles.
        buyer = FakeBuyer(status="Failed-ish still pending")
        store, issued = fiber_store(buyer=buyer, fiber_timeout_s=0.2)
        with self.assertRaises(ApiError):
            store.topup(issued["key_id"], "0.05", "t-sub")
        self.assertEqual(len(store._pending_topups), 1)
        buyer.status = "Success"
        r = store.topup(issued["key_id"], "0.05", "t-sub")
        self.assertEqual(r["balance_shannon"], 5_000_000)
        self.assertEqual(len(buyer.paid), 1)  # never re-paid

    def test_definitive_failure_clears_pending(self):
        buyer = FakeBuyer(status="Failed")
        store, issued = fiber_store(buyer=buyer)
        with self.assertRaises(ApiError):
            store.topup(issued["key_id"], "0.05", "t-def")
        self.assertEqual(len(store._pending_topups), 0)

    def test_verify_incremental_dashboard_full_verify(self):
        store, issued = fiber_store()
        store.topup(issued["key_id"], "0.05", "t-v")
        store.call_api(issued["meter_key"], "weather", {})
        self.assertTrue(store.dashboard()["chain"]["valid"])
        # Tamper an already-verified prefix entry: hot-path incremental
        # check trusts the verified prefix, full verify must catch it.
        store.ledger[0]["amount_shannon"] = 1
        self.assertFalse(store.verify_chain()["valid"])
        self.assertEqual(store.verify_chain()["broken_at_seq"], 1)

    def test_rpc_malformed_payloads_raise_fiber_error_not_type_error(self):
        import fiber_client
        for payload in (b'["error"]', b'"error"', b"123", b"null",
                        b'{"error": {"message": "boom"}}'):
            class Resp:
                def __enter__(self): return self
                def __exit__(self, *a): pass
                def read(self, _n=-1, _p=payload): return _p
            orig = fiber_client.urllib.request.urlopen
            fiber_client.urllib.request.urlopen = lambda *a, **k: Resp()
            try:
                with self.assertRaises(FiberError):
                    FiberNode("http://127.0.0.1:8227").call("node_info")
            finally:
                fiber_client.urllib.request.urlopen = orig

    def test_rpc_response_id_mismatch_refused(self):
        import fiber_client
        for payload in (b'{"id": 999, "result": {}}',
                        b'{"result": {}}'):
            class Resp:
                def __enter__(self): return self
                def __exit__(self, *a): pass
                def read(self, _n=-1, _p=payload): return _p
            orig = fiber_client.urllib.request.urlopen
            fiber_client.urllib.request.urlopen = lambda *a, **k: Resp()
            try:
                with self.assertRaises(FiberError):
                    FiberNode("http://127.0.0.1:8227").call("node_info")
            finally:
                fiber_client.urllib.request.urlopen = orig

    def test_readme_paths_match_flat_repo_layout(self):
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "README.md"), encoding="utf-8") as f:
            readme = f.read()
        self.assertNotIn("cd demo", readme)
        self.assertIn("python3 -m unittest test_meterkey "
                      "test_fiber_settlement", readme)

    def test_no_silently_skipped_tests(self):
        import test_fiber_settlement
        import test_meterkey
        count = 0
        for mod in (test_meterkey, test_fiber_settlement):
            for name in dir(mod):
                obj = getattr(mod, name)
                if isinstance(obj, type) and issubclass(obj, unittest.TestCase):
                    self.assertFalse(getattr(obj, "__unittest_skip__", False),
                                     f"{name} is skipped")
                    count += len([m for m in dir(obj)
                                  if m.startswith("test_")])
        self.assertGreaterEqual(count, 45)

    def test_settlement_poll_does_not_hold_global_lock(self):
        import threading
        import time
        entered, release = threading.Event(), threading.Event()

        class SlowBuyer(FakeBuyer):
            def get_payment(self, payment_hash):
                entered.set()
                release.wait(5)
                return {"status": "Success", "amount": hex(self.amount)}

        store, issued = fiber_store(buyer=SlowBuyer(), fiber_timeout_s=10)
        result = {}
        t = threading.Thread(
            target=lambda: result.update(
                store.topup(issued["key_id"], "0.05", "t-slow")))
        t.start()
        self.assertTrue(entered.wait(5))
        start = time.time()
        dash = store.dashboard()  # must not wait for the 120s-class poll
        self.assertLess(time.time() - start, 1.0)
        self.assertEqual(dash["mode"], "fiber_testnet")
        release.set()
        t.join(5)
        self.assertEqual(result["balance_shannon"], 5_000_000)

    def test_refund_pending_freezes_key_but_not_store(self):
        import threading
        entered, release = threading.Event(), threading.Event()

        class SlowSeller(FakeSeller):
            def get_payment(self, payment_hash):
                entered.set()
                release.wait(5)
                return {"status": "Success",
                        "amount": hex(self.keysend_amount or 0)}

        store, issued = fiber_store(seller=SlowSeller(), fiber_timeout_s=10)
        store.topup(issued["key_id"], "0.05", "t-rf")
        result = {}
        t = threading.Thread(
            target=lambda: result.update(
                store.refund_unspent(issued["key_id"])))
        t.start()
        self.assertTrue(entered.wait(5))
        # Key frozen (no double-spend of the refunding balance)...
        with self.assertRaises(ApiError) as ctx:
            store.call_api(issued["meter_key"], "weather", {})
        self.assertEqual(ctx.exception.code, "refund_pending")
        # ...but the rest of the store stays responsive.
        self.assertEqual(store.dashboard()["mode"], "fiber_testnet")
        release.set()
        t.join(5)
        self.assertEqual(result["balance_shannon"], 0)


class MutualCheckRound35Test(unittest.TestCase):
    """Yingdi P1 residual locations verify1185/test207/RPC578/amount166."""

    def test_verify_route_seller_gated_when_token_configured(self):
        import threading
        import urllib.error
        import urllib.request
        from meterkey import make_handler
        from http.server import ThreadingHTTPServer
        store = MeterKeyStore(seller_token="s3cret")
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(store))
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/api/verify"
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(url, timeout=5)
            self.assertEqual(ctx.exception.code, 401)
            req = urllib.request.Request(
                url, headers={"X-Seller-Token": "s3cret"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
        finally:
            server.shutdown()
            server.server_close()

    def test_unittest_main_is_at_file_end(self):
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "test_fiber_settlement.py"),
                  encoding="utf-8") as f:
            src = f.read()
        # Direct run must define every TestCase before unittest.main().
        self.assertGreater(src.rindex('if __name__ == "__main__":'),
                           src.rindex("class "))

    def test_invoice_rpc_does_not_hold_global_lock(self):
        import threading
        import time
        entered, release = threading.Event(), threading.Event()

        class SlowSeller(FakeSeller):
            def new_invoice(self, amount, description, expiry_seconds=3600):
                entered.set()
                release.wait(5)
                return super().new_invoice(amount, description)

        store, issued = fiber_store(seller=SlowSeller())
        result = {}
        t = threading.Thread(target=lambda: result.update(
            store.topup(issued["key_id"], "0.05", "t-rpc")))
        t.start()
        self.assertTrue(entered.wait(5))
        start = time.time()
        self.assertEqual(store.dashboard()["mode"], "fiber_testnet")
        self.assertLess(time.time() - start, 1.0)
        release.set()
        t.join(5)
        self.assertEqual(result["balance_shannon"], 5_000_000)

    def test_load_state_missing_amount_refuses_start(self):
        import json
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            store, issued = fiber_store(state_file=path)
            store.topup(issued["key_id"], "0.05", "t-amt")
            with open(path, encoding="utf-8") as f:
                state = json.load(f)
            for entry in state["ledger"]:
                entry.pop("amount_shannon", None)
            _dump_state(path, state)
            store2 = MeterKeyStore(state_file=path)
            with self.assertRaises(RuntimeError):
                store2.load_state()


class MutualCheckRound36AmountTest(unittest.TestCase):
    """Yingdi 05:14: amount166 residual — full amount-surface audit."""

    def _state_with_call(self, d):
        import json
        path = os.path.join(d, "state.json")
        store = MeterKeyStore(state_file=path)
        product = store.create_product("API", "0.01", 1, ["weather"])
        issued = store.issue_key(product["product_id"], "buyer-a")
        store.topup(issued["key_id"], "1", "top-1")
        store.call_api(issued["meter_key"], "weather", {}, "c-1")
        store.call_api(issued["meter_key"], "weather", {}, "c-2")
        with open(path, encoding="utf-8") as f:
            return path, json.load(f)

    def test_load_state_rejects_every_bad_persisted_amount(self):
        import copy
        mutations = [
            ("price missing", lambda s: s["products"][
                next(iter(s["products"]))].pop("price_shannon")),
            ("price negative", lambda s: s["products"][
                next(iter(s["products"]))].update(price_shannon=-5)),
            ("price bool", lambda s: s["products"][
                next(iter(s["products"]))].update(price_shannon=True)),
            ("price float", lambda s: s["products"][
                next(iter(s["products"]))].update(price_shannon=1.5)),
            ("price string", lambda s: s["products"][
                next(iter(s["products"]))].update(price_shannon="100")),
            ("price zero", lambda s: s["products"][
                next(iter(s["products"]))].update(price_shannon=0)),
            ("free_quota string", lambda s: s["products"][
                next(iter(s["products"]))].update(free_quota="1")),
            ("free_remaining missing", lambda s: s["keys"][
                next(iter(s["keys"]))].pop("free_remaining")),
            ("invoice amount missing", lambda s: s["invoices"][
                next(iter(s["invoices"]))].pop("amount_shannon")),
            ("invoice amount negative", lambda s: s["invoices"][
                next(iter(s["invoices"]))].update(amount_shannon=-5)),
            ("topup idem amount missing", lambda s: s[
                "topup_idempotency"][next(iter(
                    s["topup_idempotency"]))].pop("amount_shannon")),
            ("call idem charged missing", lambda s: s["idempotency"][
                next(iter(s["idempotency"]))]["response"].pop(
                    "charged_shannon")),
            ("seq float", lambda s: s.update(seq=float(s["seq"]))),
            ("products not dict", lambda s: s.update(products=[])),
            ("invoices not dict", lambda s: s.update(invoices=[])),
            ("pending topup over cap", lambda s: s.update(
                pending_topups={"k\nt": {"amount_shannon": 10 ** 30}})),
        ]
        with tempfile.TemporaryDirectory() as d:
            path, base = self._state_with_call(d)
            MeterKeyStore(state_file=path).load_state()  # baseline ok
            for name, mut in mutations:
                state = copy.deepcopy(base)
                mut(state)
                _dump_state(path, state)
                with self.assertRaises(RuntimeError, msg=name):
                    MeterKeyStore(state_file=path).load_state()

    def test_confirm_requires_exact_amount_present(self):
        from fiber_client import confirm_payment
        class Node:
            def __init__(self, pay=None, inv=None):
                self.pay, self.inv = pay, inv
            def get_payment(self, h):
                return self.pay
            def get_invoice(self, h):
                return self.inv
        bad = [
            ({"status": "Success"}, {"status": "Paid", "amount": 100}),
            ({"status": "Success", "amount": 100.0},
             {"status": "Paid", "amount": 100}),
            ({"status": "Success", "amount": "zz"},
             {"status": "Paid", "amount": 100}),
            ({"status": "Success", "amount": "1_00"},
             {"status": "Paid", "amount": 100}),
            ({"status": "Success", "amount": -100},
             {"status": "Paid", "amount": 100}),
            ({"status": "Success", "amount": 100}, {"status": "Paid"}),
            ({"status": "Success", "amount": "0x64"},
             {"status": "Paid", "amount": 99}),
        ]
        for pay, inv in bad:
            with self.assertRaises(FiberError):
                confirm_payment(Node(pay), Node(inv=inv), "h", "inv",
                                expected_amount=100, timeout_s=0.1,
                                poll_s=0.01)
        ok = confirm_payment(
            Node({"status": "Success", "amount": "0x64"}),
            Node(inv={"status": "Paid", "amount": "100"}),
            "h", "inv", expected_amount=100, timeout_s=0.1, poll_s=0.01)
        self.assertEqual(ok["payment_status"], "Success")

    def test_refund_success_without_amount_never_books(self):
        class NoAmountSeller(FakeSeller):
            def get_payment(self, payment_hash):
                return {"status": "Success"}  # amount unverifiable
        store, issued = fiber_store(seller=NoAmountSeller())
        store.topup(issued["key_id"], "0.05", "t-r36")
        with self.assertRaises(ApiError):
            store.refund_unspent(issued["key_id"])
        self.assertEqual(
            store.key_status(issued["meter_key"])["balance_shannon"],
            5_000_000)
        self.assertIn(issued["key_id"], store._pending_refunds)

    def test_parse_string_amount_same_ceiling_as_int(self):
        from meterkey import parse_ckb_to_shannon
        for bad in ("1000001", "999999999999999999999999", "1e3", "+1",
                    "-1", "1_0", "0x10", ".5", "5.", "１２"):
            with self.assertRaises(ApiError, msg=bad):
                parse_ckb_to_shannon(bad, "amount_ckb")
        self.assertEqual(parse_ckb_to_shannon("1000000", "x"),
                         100_000_000_000_000)


class SelfCheck20261215Test(unittest.TestCase):
    """2026-12-15 self-check 30 rounds: regressions for probe-found defects."""

    def _store_key(self, free=0):
        store = MeterKeyStore()
        product = store.create_product("API", "0.01", free, ["weather", "fx"])
        return store, store.issue_key(product["product_id"], "b")

    def test_amount_of_huge_digit_string_is_none_not_value_error(self):
        from fiber_client import _amount_of
        self.assertIsNone(_amount_of({"amount": "9" * 5000}))
        self.assertIsNone(_amount_of({"amount": "0x" + "f" * 5000}))
        self.assertIsNone(_amount_of({"amount": 10**30}))
        self.assertEqual(_amount_of({"amount": "0x10"}), 16)

    def test_fiber_rpc_url_rejects_userinfo_query_bad_port(self):
        for url in ("http://user:pass@127.0.0.1:8227",
                    "http://127.0.0.1:99999",
                    "http://127.0.0.1:8227/path?x=1",
                    "http://127.0.0.1:8227#frag"):
            with self.assertRaises(FiberError, msg=url):
                FiberNode(url)
        FiberNode("http://127.0.0.1:8227")  # ok

    def test_402_does_not_consume_rate_quota_and_city_case_replays(self):
        store, issued = self._store_key(free=0)
        store.rate_limit_per_min = 3
        for _ in range(5):  # all 402, never 429
            with self.assertRaises(ApiError) as ctx:
                store.call_api(issued["meter_key"], "weather", {})
            self.assertEqual(ctx.exception.status, 402)
        store2, issued2 = self._store_key(free=5)
        store2.call_api(issued2["meter_key"], "weather",
                        {"city": "Jining"}, "idem-case")
        replay = store2.call_api(issued2["meter_key"], "weather",
                                 {"city": "jining"}, "idem-case")
        self.assertTrue(replay["idempotent_replay"])

    def test_crash_replay_reports_original_balance_and_low_flag(self):
        store, issued = self._store_key(free=0)
        store.topup(issued["key_id"], "0.03")
        first = store.call_api(issued["meter_key"], "weather", {}, "idem-x")
        store._idempotency.clear()  # crash window
        store.topup(issued["key_id"], "1")
        replay = store.call_api(issued["meter_key"], "weather", {}, "idem-x")
        self.assertEqual(replay["balance_shannon"],
                         first["balance_shannon"])
        self.assertEqual(replay["low_balance"], first["low_balance"])

    def test_load_state_refuses_bad_product_key_pending_shapes(self):
        import copy, json
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.json")
            store = MeterKeyStore(state_file=path)
            product = store.create_product("API", "0.01", 1, ["weather"])
            issued = store.issue_key(product["product_id"], "b")
            store.topup(issued["key_id"], "0.05")
            with open(path, encoding="utf-8") as f:
                base = json.load(f)
            muts = [
                lambda st: list(st["products"].values())[0].update(
                    endpoints=["evil"]),
                lambda st: list(st["keys"].values())[0].pop("status"),
                lambda st: st.update(key_hash_index={
                    list(st["key_hash_index"])[0]: ["x"]}),
                lambda st: st.update(pending_topups={"k\nidem": {
                    "invoice": 123, "payment_hash": 456,
                    "amount_shannon": 100}}),
            ]
            for mut in muts:
                state = copy.deepcopy(base)
                mut(state)
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(state, f)
                with self.assertRaises(RuntimeError):
                    MeterKeyStore(state_file=path).load_state()
            # state file is owner-only
            store._save_locked()
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_dashboard_ui_topup_sends_buyer_key_and_guards_lock(self):
        from meterkey import DASHBOARD_HTML
        topup_js = DASHBOARD_HTML.split("getElementById('b-topup')")[1].split("b-status")[0]
        self.assertIn("Authorization", topup_js)
        self.assertIn("dash.products", DASHBOARD_HTML)
        self.assertIn('aria-live="polite"', DASHBOARD_HTML)


class TestClientGuardsRound2(unittest.TestCase):
    def test_bad_url_timeout_and_shannon_types(self):
        import fiber_client as fc
        import meterkey as mk
        for bad in (123, None):
            with self.assertRaises(fc.FiberError):
                fc.FiberNode(bad)
        for bad_t in (0, -1, float("nan"), float("inf"), True, "15"):
            with self.assertRaises(fc.FiberError):
                fc.FiberNode("http://127.0.0.1:8227", timeout=bad_t)
        with self.assertRaises(TypeError):
            mk.shannon_to_ckb(True)
        with self.assertRaises(TypeError):
            mk.shannon_to_ckb(1.5)
        self.assertEqual(mk.shannon_to_ckb(100000000), "1")


if __name__ == "__main__":
    unittest.main()


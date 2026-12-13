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

    def new_invoice(self, amount, description, expiry_seconds=3600):
        self.created.append((amount, description))
        return {"invoice_address": "fibt1fakeinvoice", "payment_hash": "0xabc"}

    def get_invoice(self, payment_hash):
        return {"status": self.invoice_status}

    def node_info(self):
        return {"pubkey": "02seller"}

    def send_keysend(self, pubkey, amount):
        return {"payment_hash": "0xrefund", "status": "Success"}

    def get_payment(self, payment_hash):
        return {"status": "Success"}


class FakeBuyer:
    def __init__(self, status="Success"):
        self.status = status
        self.paid = []

    def send_payment_invoice(self, invoice):
        self.paid.append(invoice)
        return {"payment_hash": "0xabc", "status": self.status}

    def get_payment(self, payment_hash):
        return {"status": self.status}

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


if __name__ == "__main__":
    unittest.main()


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

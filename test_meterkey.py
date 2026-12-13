#!/usr/bin/env python3
"""MeterKey demo tests. Run: python3 -m unittest test_meterkey -v"""
import json
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer

from meterkey import (ApiError, MeterKeyStore, make_handler, parse_ckb_to_shannon,
                      seeded_store, shannon_to_ckb)

PRICE = 1_000_000  # 0.01 CKB in shannon


def fresh_key(store, free=3, price="0.01", endpoints=("weather", "fx")):
    product = store.create_product("Test API", price, free, list(endpoints))
    issued = store.issue_key(product["product_id"], "buyer-a")
    return product, issued


class MoneyParsingTest(unittest.TestCase):
    def test_exact_conversions(self):
        self.assertEqual(parse_ckb_to_shannon("0.01", "p"), PRICE)
        self.assertEqual(parse_ckb_to_shannon(1, "p"), 100_000_000)
        self.assertEqual(parse_ckb_to_shannon("0.00000001", "p"), 1)
        self.assertEqual(shannon_to_ckb(PRICE), "0.01")
        self.assertEqual(shannon_to_ckb(0), "0")
        self.assertEqual(shannon_to_ckb(150_000_000), "1.5")

    def test_rejects_float_bool_and_sub_shannon(self):
        for bad in (0.01, True, "0.000000001", "abc", None, "NaN", "inf",
                    "1e-2", "1e100", "1_000", "+0.01", "-0.01", "", ".01", "01."):
            with self.assertRaises(ApiError, msg=repr(bad)):
                parse_ckb_to_shannon(bad, "p")
        for bad in (10**9, -5):
            with self.assertRaises(ApiError, msg=repr(bad)):
                parse_ckb_to_shannon(bad, "p")


class BillingFlowTest(unittest.TestCase):
    def test_free_then_paid_then_402_then_topup_restores(self):
        store = MeterKeyStore()
        _, issued = fresh_key(store, free=2)
        key = issued["meter_key"]
        r1 = store.call_api(key, "weather", {"city": "Jining"})
        self.assertEqual((r1["billing"], r1["charged_shannon"], r1["free_remaining"]),
                         ("free_quota", 0, 1))
        store.call_api(key, "fx", {"pair": "USD/CNY"})
        with self.assertRaises(ApiError) as ctx:  # free gone, balance 0
            store.call_api(key, "weather", {})
        err = ctx.exception
        self.assertEqual(err.status, 402)
        self.assertEqual(err.extra["shortfall_shannon"], PRICE)
        self.assertEqual(err.extra["topup_example"]["key_id"], issued["key_id"])
        store.topup(issued["key_id"], "0.03")
        r = store.call_api(key, "weather", {})
        self.assertEqual((r["billing"], r["charged_shannon"], r["balance_shannon"]),
                         ("paid", PRICE, 2 * PRICE))
        self.assertEqual(r["invoice"]["status"], "settled_simulated")
        self.assertFalse(r["invoice"]["on_chain"])

    def test_bad_request_never_bills(self):
        store = MeterKeyStore()
        _, issued = fresh_key(store, free=0)
        store.topup(issued["key_id"], "1")
        with self.assertRaises(ApiError):
            store.call_api(issued["meter_key"], "fx", {"pair": "XXX/YYY"})
        self.assertEqual(store.key_status(issued["meter_key"])["balance_shannon"], 100_000_000)
        self.assertEqual(store.dashboard()["total_calls"], 0)

    def test_idempotent_replay_and_conflict(self):
        store = MeterKeyStore()
        _, issued = fresh_key(store, free=0)
        store.topup(issued["key_id"], "1")
        a = store.call_api(issued["meter_key"], "weather", {"city": "A"}, "idem-1")
        b = store.call_api(issued["meter_key"], "weather", {"city": "A"}, "idem-1")
        self.assertTrue(b["idempotent_replay"])
        self.assertEqual(a["invoice"]["invoice_id"], b["invoice"]["invoice_id"])
        self.assertEqual(store.dashboard()["total_calls"], 1)  # charged once
        with self.assertRaises(ApiError) as ctx:
            store.call_api(issued["meter_key"], "weather", {"city": "B"}, "idem-1")
        self.assertEqual(ctx.exception.status, 409)

    def test_concurrent_calls_cannot_double_spend(self):
        store = MeterKeyStore()
        _, issued = fresh_key(store, free=0)
        store.topup(issued["key_id"], "0.01")  # exactly one paid call
        def attempt(i):
            try:
                store.call_api(issued["meter_key"], "weather", {}, f"c-{i}")
                return "ok"
            except ApiError as e:
                return e.status
        with ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(attempt, range(10)))
        self.assertEqual(results.count("ok"), 1)
        self.assertEqual(results.count(402), 9)
        self.assertEqual(store.key_status(issued["meter_key"])["balance_shannon"], 0)

    def test_auth_and_endpoint_restriction(self):
        store = MeterKeyStore()
        _, issued = fresh_key(store, free=1, endpoints=("weather",))
        with self.assertRaises(ApiError) as ctx:
            store.call_api("mk_test_wrong", "weather", {})
        self.assertEqual(ctx.exception.status, 401)
        with self.assertRaises(ApiError) as ctx:
            store.call_api(None, "weather", {})
        self.assertEqual(ctx.exception.status, 401)
        with self.assertRaises(ApiError) as ctx:
            store.call_api(issued["meter_key"], "fx", {})
        self.assertEqual(ctx.exception.status, 403)
        with self.assertRaises(ApiError) as ctx:
            store.call_api(issued["meter_key"], "nope", {})
        self.assertEqual(ctx.exception.status, 404)

    def test_raw_key_never_stored(self):
        store = MeterKeyStore()
        _, issued = fresh_key(store)
        self.assertNotIn(issued["meter_key"], repr(store.keys))
        self.assertNotIn(issued["meter_key"], json.dumps(store.dashboard()))

    def test_validation_bounds(self):
        store = MeterKeyStore()
        for args in [("", "0.01", 0, ["weather"]), ("x", "0", 0, ["weather"]),
                     ("x", "101", 0, ["weather"]), ("x", "0.01", -1, ["weather"]),
                     ("x", "0.01", 0, []), ("x", "0.01", 0, ["weather", "weather"]),
                     ("x", "0.01", 0, ["evil"]), ("x" * 81, "0.01", 0, ["weather"])]:
            with self.assertRaises(ApiError, msg=repr(args)):
                store.create_product(*args)
        _, issued = fresh_key(store)
        for bad in ("0", "-1", "1001", 0.5):
            with self.assertRaises(ApiError, msg=repr(bad)):
                store.topup(issued["key_id"], bad)
        with self.assertRaises(ApiError):
            store.topup("key_missing", "1")
        with self.assertRaises(ApiError):
            store.issue_key("prod_missing", "b")

    def test_ledger_chain_and_tamper_detection(self):
        store = MeterKeyStore()
        _, issued = fresh_key(store, free=1)
        store.topup(issued["key_id"], "0.05")
        store.call_api(issued["meter_key"], "weather", {})
        store.call_api(issued["meter_key"], "weather", {})
        self.assertTrue(store.verify_chain()["valid"])
        # ledger: seq1 topup, seq2 free call (charged 0), seq3 paid call.
        store.ledger[2]["charged_shannon"] = 0  # tamper: erase a real charge
        result = store.verify_chain()
        self.assertFalse(result["valid"])
        self.assertEqual(result["broken_at_seq"], 3)

    def test_dashboard_arithmetic_and_pagination(self):
        store = MeterKeyStore()
        _, issued = fresh_key(store, free=1)
        store.topup(issued["key_id"], "0.05")
        store.call_api(issued["meter_key"], "weather", {})
        store.call_api(issued["meter_key"], "weather", {})
        store.call_api(issued["meter_key"], "fx", {})
        d = store.dashboard()
        self.assertEqual((d["total_calls"], d["paid_calls"], d["free_calls"]), (3, 2, 1))
        self.assertEqual(d["revenue_shannon"], 2 * PRICE)
        self.assertEqual(d["per_endpoint"]["weather"]["calls"], 2)
        self.assertEqual(d["outstanding_balance_shannon"], 3 * PRICE)
        # money conservation: topups = revenue + outstanding
        self.assertEqual(d["topups_shannon"],
                         d["revenue_shannon"] + d["outstanding_balance_shannon"])
        page = store.ledger_page(2, 0)
        self.assertEqual((len(page["entries"]), page["total"]), (2, 4))
        for bad in [(0, 0), (201, 0), (10, -1)]:
            with self.assertRaises(ApiError):
                store.ledger_page(*bad)

    def test_seeded_store_has_no_fake_revenue(self):
        d = seeded_store().dashboard()
        self.assertEqual((d["total_calls"], d["revenue_shannon"], len(d["products"])), (0, 0, 1))


class RecheckRound13PlusTest(unittest.TestCase):
    """Adversarial probes added 2026-12-13 evening recheck batch."""

    def test_unhashable_and_huge_inputs_are_400_not_crashes(self):
        store = MeterKeyStore()
        for bad_pid in ([], {}, 123, None):
            with self.assertRaises(ApiError, msg=repr(bad_pid)) as ctx:
                store.issue_key(bad_pid, "buyer")
            self.assertIn(ctx.exception.status, (400, 404))
        with self.assertRaises(ApiError):  # 5000-digit amount: bounded, no ValueError
            parse_ckb_to_shannon("9" * 5000, "p")
        product, _ = fresh_key(store)
        with self.assertRaises(ApiError):  # bidi spoofing label
            store.issue_key(product["product_id"], "evil\u202egnp")
        with self.assertRaises(ApiError):  # DEL control
            store.issue_key(product["product_id"], "a\x7fb")
        # ZWJ stays legal (emoji sequences / Arabic-script labels)
        ok = store.issue_key(product["product_id"], "buyer \U0001F468\u200d\U0001F4BB")
        self.assertIn("buyer", ok["buyer_label"])

    def test_topup_idempotency_and_revoked_key_refuses_topup(self):
        store = MeterKeyStore()
        _, issued = fresh_key(store, free=0)
        a = store.topup(issued["key_id"], "0.05", "top-1")
        b = store.topup(issued["key_id"], "0.05", "top-1")
        self.assertTrue(b["idempotent_replay"])
        self.assertEqual(a["ledger_seq"], b["ledger_seq"])
        self.assertEqual(store.key_status(issued["meter_key"])["balance_shannon"], 5 * PRICE)
        with self.assertRaises(ApiError) as ctx:
            store.topup(issued["key_id"], "0.06", "top-1")
        self.assertEqual(ctx.exception.status, 409)

        revoked = store.revoke_key(issued["key_id"])
        self.assertEqual(revoked["status"], "revoked")
        self.assertTrue(store.revoke_key(issued["key_id"])["already_revoked"])
        with self.assertRaises(ApiError) as ctx:  # call after revoke: 403, not 402
            store.call_api(issued["meter_key"], "weather", {})
        self.assertEqual((ctx.exception.status, ctx.exception.code), (403, "key_inactive"))
        with self.assertRaises(ApiError) as ctx:  # top-up must not trap funds
            store.topup(issued["key_id"], "0.01")
        self.assertEqual(ctx.exception.status, 403)
        d = store.dashboard()
        self.assertEqual((d["keys_active"], d["keys_revoked"]), (0, 1))
        self.assertTrue(d["chain"]["valid"])  # revocation is in the hash chain
        # money conservation still holds with a revoked key's retained balance
        self.assertEqual(d["topups_shannon"],
                         d["revenue_shannon"] + d["outstanding_balance_shannon"])

    def test_multi_product_isolation_and_per_product_totals(self):
        store = MeterKeyStore()
        pa = store.create_product("A", "0.01", 1, ["weather"])
        pb = store.create_product("B", "0.05", 0, ["fx"])
        ka = store.issue_key(pa["product_id"], "alice")
        kb = store.issue_key(pb["product_id"], "bob")
        store.topup(ka["key_id"], "0.10")
        store.topup(kb["key_id"], "0.10")
        store.call_api(ka["meter_key"], "weather", {})   # free
        store.call_api(ka["meter_key"], "weather", {})   # paid 0.01
        with self.assertRaises(ApiError):                # A key cannot use B endpoint
            store.call_api(ka["meter_key"], "fx", {})
        store.call_api(kb["meter_key"], "fx", {})        # paid 0.05
        self.assertEqual(store.key_status(ka["meter_key"])["balance_shannon"], 9 * PRICE)
        self.assertEqual(store.key_status(kb["meter_key"])["balance_shannon"], 5 * PRICE)
        d = store.dashboard()
        self.assertEqual(d["per_product"][pa["product_id"]]["revenue_shannon"], PRICE)
        self.assertEqual(d["per_product"][pb["product_id"]]["revenue_shannon"], 5 * PRICE)
        self.assertEqual(sum(s["revenue_shannon"] for s in d["per_product"].values()),
                         d["revenue_shannon"])
        self.assertEqual(sum(s["outstanding_balance_shannon"]
                             for s in d["per_product"].values()),
                         d["outstanding_balance_shannon"])

    def test_failed_calls_do_not_burn_idempotency_key(self):
        store = MeterKeyStore()
        _, issued = fresh_key(store, free=0)
        with self.assertRaises(ApiError) as ctx:  # 402 first
            store.call_api(issued["meter_key"], "weather", {}, "retry-1")
        self.assertEqual(ctx.exception.status, 402)
        store.topup(issued["key_id"], "0.01")
        r = store.call_api(issued["meter_key"], "weather", {}, "retry-1")
        self.assertEqual(r["billing"], "paid")  # same key now succeeds fresh
        with self.assertRaises(ApiError):       # bad params first
            store.call_api(issued["meter_key"], "fx", {"pair": "XXX/YYY"}, "retry-2")
        store.topup(issued["key_id"], "0.01")
        r = store.call_api(issued["meter_key"], "fx", {"pair": "USD/CNY"}, "retry-2")
        self.assertEqual(r["billing"], "paid")

    def test_concurrent_same_idempotency_key_charges_once(self):
        store = MeterKeyStore()
        _, issued = fresh_key(store, free=0)
        store.topup(issued["key_id"], "1")
        def attempt(_):
            return store.call_api(issued["meter_key"], "weather", {}, "same")["idempotent_replay"]
        with ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(attempt, range(10)))
        self.assertEqual(results.count(False), 1)
        self.assertEqual(results.count(True), 9)
        self.assertEqual(store.dashboard()["total_calls"], 1)


class HttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(seeded_store()))
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def req(self, method, path, body=None, headers=None):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(request, timeout=5) as resp:
                return resp.status, dict(resp.headers), resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read().decode()

    def test_full_http_flow_headers_and_simulated_labels(self):
        status, headers, body = self.req("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("SIMULATED MODE", body)
        self.assertIn("SIMULATED MODE: no Fiber node is connected", body)
        self.assertEqual(headers.get("X-MeterKey-Mode"), "simulated")
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")

        _, _, body = self.req("GET", "/api/dashboard")
        dash = json.loads(body)
        self.assertEqual((dash["mode"], dash["on_chain"]), ("simulated", False))
        pid = dash["products"][0]["product_id"]

        status, _, body = self.req("POST", "/api/keys",
                                   {"product_id": pid, "buyer_label": "<script>x</script>"})
        self.assertEqual(status, 201)
        issued = json.loads(body)
        auth = {"Authorization": f"Bearer {issued['meter_key']}"}

        for expected_free in (2, 1, 0):  # burn 3 free calls
            status, headers, body = self.req("POST", "/api/call/weather",
                                             {"city": "Jining"}, auth)
            self.assertEqual(status, 200)
            self.assertEqual(headers["X-MeterKey-Charged-Shannon"], "0")
            self.assertEqual(headers["X-MeterKey-Free-Remaining"], str(expected_free))
            data = json.loads(body)
            self.assertEqual(data["data"]["data_source"], "mock")
            self.assertTrue(headers["X-MeterKey-Invoice"].startswith("sim_inv_"))

        status, _, body = self.req("POST", "/api/call/weather", {}, auth)
        self.assertEqual(status, 402)
        self.assertEqual(json.loads(body)["error"]["code"], "insufficient_balance")

        status, _, body = self.req("POST", "/api/topup",
                                   {"key_id": issued["key_id"], "amount_ckb": "0.02"})
        self.assertEqual(status, 200)
        self.assertIsNone(json.loads(body)["tx_hash"])  # never fakes a tx hash

        status, headers, _ = self.req("GET", "/api/call/fx?pair=USD/CNY", headers=auth)
        self.assertEqual(status, 200)
        self.assertEqual(headers["X-MeterKey-Charged-Shannon"], str(PRICE))
        self.assertEqual(headers["X-MeterKey-Balance-Shannon"], str(PRICE))

        status, _, body = self.req("GET", "/api/verify")
        self.assertTrue(json.loads(body)["chain"]["valid"])

    def test_http_errors(self):
        status, headers, body = self.req("HEAD", "/")
        self.assertEqual((status, body), (200, ""))
        self.assertEqual(self.req("GET", "/nope")[0], 404)
        self.assertEqual(self.req("PUT", "/api/dashboard")[0], 405)
        self.assertEqual(self.req("POST", "/api/call/weather", {})[0], 401)
        self.assertEqual(self.req("GET", "/api/ledger?limit=abc")[0], 400)
        # malformed JSON
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/keys", method="POST",
            data=b"{not json", headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(request, timeout=5)
            self.fail("expected 400")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 400)

    def test_http_recheck_batch(self):
        import socket
        # HEAD mirrors route existence and never returns a body
        self.assertEqual(self.req("HEAD", "/api/dashboard")[0], 200)
        status, _, body = self.req("HEAD", "/nope")
        self.assertEqual((status, body), (404, ""))
        # 405 carries Allow
        status, headers, _ = self.req("PUT", "/api/dashboard")
        self.assertEqual(status, 405)
        self.assertIn("GET", headers.get("Allow", ""))
        # unhashable product_id is a JSON 400, not a dropped connection
        status, _, body = self.req("POST", "/api/keys",
                                   {"product_id": [], "buyer_label": "x"})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error"]["code"], "invalid_field")
        # chunked body must be rejected, never silently ignored-and-charged
        _, _, body = self.req("GET", "/api/dashboard")
        before = json.loads(body)["total_calls"]
        raw = (b"POST /api/call/weather HTTP/1.1\r\nHost: x\r\n"
               b"Content-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n"
               b"11\r\n{\"city\": 12345}\r\n0\r\n\r\n")
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(raw)
            chunks = []
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
            response = b"".join(chunks).decode(errors="replace")
        self.assertIn("400", response.split("\r\n")[0])
        self.assertIn("unsupported_transfer_encoding", response)
        _, _, body = self.req("GET", "/api/dashboard")
        self.assertEqual(json.loads(body)["total_calls"], before)


    def test_dns_rebinding_host_rejected(self):
        # Hostile Host (rebound name) must be refused even though the
        # socket itself is loopback; loopback names still work.
        status, _, body = self.req("GET", "/api/dashboard",
                                   headers={"Host": "evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)["error"]["code"], "invalid_host")
        status, _, _ = self.req("POST", "/api/keys",
                                {"product_id": "x", "buyer_label": "y"},
                                {"Host": "evil.example",
                                 "Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        status, _, _ = self.req("GET", "/health",
                                headers={"Host": f"localhost:{self.port}"})
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()

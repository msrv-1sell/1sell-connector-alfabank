import os
from contextlib import contextmanager
from importlib.metadata import entry_points
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

PORT = 8414
SERVER = Path(__file__).resolve().parents[1] / "tools" / "serve.py"
CONTEXT = {"tenant_id": "store-one", "profile_id": "profile-a", "profile_version": 1,
           "country": "RU", "currency": "RUB", "settings": {},
           "secrets": {"api-login": "fixture-one-api", "api-password": "offline-only-one"}}
ALT_CONTEXT = {**CONTEXT, "tenant_id": "store-two", "profile_id": "profile-b",
               "secrets": {"api-login": "fixture-two-api", "api-password": "offline-only-two"}}


def adapter():
    fixtures = entry_points(group="onesell.checkout.payment.v1", name="alfabank")
    (entry,) = fixtures
    assert entry.dist.version == "0.1.0"
    return entry.load()()


def payment():
    return {"operation_id": str(uuid4()), "order_id": "order-" + uuid4().hex, "method_id": "card",
            "return_url": "https://shop.example.test/payment", "money": {"currency": "RUB", "minor_units": 159_600}}


def refund_bound(request, external_id, value, **extra):
    return {"operation_id": str(uuid4()), "payment_operation_id": request["operation_id"],
            "order_id": request["order_id"], "payment_external_id": external_id, "payment_amount": "1596.00",
            "money": {"currency": "RUB", "minor_units": value}, **extra}


@contextmanager
def authority(path):
    command = [sys.executable, "-I", str(SERVER), "--db", str(path)]
    with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as process:
        try:
            for _ in range(50):
                if process.poll() is not None:
                    raise RuntimeError("fixture server failed to start")
                try:
                    with socket.create_connection(("127.0.0.1", PORT), timeout=0.1):
                        break
                except OSError:
                    time.sleep(0.02)
            else:
                raise RuntimeError("fixture server did not start")
            yield
        finally:
            process.terminate()
            process.wait(timeout=5)


def mutate(path, statement, params=()):
    with sqlite3.connect(path) as database:
        database.execute(statement, params)


def counts(path):
    with sqlite3.connect(path) as database:
        return dict(database.execute("SELECT kind, calls FROM counts"))


def capture(path, identity):
    mutate(path, "UPDATE orders SET status = 2, action = 0 WHERE provider_id = ?", (identity,))


def records(path, table):
    with sqlite3.connect(path) as database:
        return database.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


class AlfaBankAdapterTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "provider.sqlite"
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {"ONESELL_ALFABANK_REHEARSAL": "1"}).start()

    def test_profile_and_fixed_provider_link(self):
        wrapper = adapter()
        manifest = wrapper.manifest()
        self.assertEqual(manifest["mode"], "test")
        self.assertEqual(manifest["methods"], [{"id": "card", "title": "Банковская карта"}])
        self.assertEqual(wrapper.check(CONTEXT), "format_only")
        self.assertNotIn("payment.cancel", manifest["capabilities"])
        self.assertNotIn("payment.fiscal-documents", manifest["capabilities"])
        with patch.dict(os.environ, {"ONESELL_ALFABANK_REHEARSAL": "0"}):
            with self.assertRaisesRegex(ValueError, "payment_rehearsal_required"):
                wrapper.check(CONTEXT)
        with authority(self.path):
            first = payment()
            initial = wrapper.start_payment(CONTEXT, first)
            self.assertEqual(initial["status"], "pending")
            self.assertTrue(initial["redirect_url"].startswith("https://alfa.rbsuat.com/payment/merchants/"))
            self.assertTrue(initial["redirect_url"].endswith(initial["external_id"]))
            self.assertEqual(wrapper.lookup_payment(CONTEXT, first)["external_id"], initial["external_id"])
            self.assertNotIn("redirect_url", wrapper.lookup_payment(CONTEXT, first))
            with self.assertRaisesRegex(ValueError, "payment_method_unsupported"):
                wrapper.start_payment(CONTEXT, {**payment(), "method_id": "sbp"})
            mutate(self.path, "INSERT INTO faults VALUES ('foreign-form')")
            self.assertEqual(wrapper.start_payment(CONTEXT, payment())["status"], "unknown")
            self.assertEqual(counts(self.path)["register"], 2)

    def test_start_reconciles_after_disconnect_and_enforces_scope(self):
        original = payment()
        with authority(self.path):
            mutate(self.path, "INSERT INTO faults VALUES ('lose-register')")
            self.assertEqual(adapter().start_payment(CONTEXT, original)["status"], "unknown")
            self.assertEqual(records(self.path, "orders"), 1)
        with authority(self.path):
            current = adapter().lookup_payment(CONTEXT, original)
            self.assertEqual(current["status"], "pending")
            external = current["external_id"]
            self.assertEqual(adapter().lookup_payment(ALT_CONTEXT, {**original, "external_id": external})["status"], "unknown")
            invalid = {**original, "external_id": external, "money": {"currency": "RUB", "minor_units": 159_599}}
            self.assertEqual(adapter().lookup_payment(CONTEXT, invalid)["status"], "unknown")
            capture(self.path, external)
            self.assertEqual(adapter().lookup_payment(CONTEXT, {**original, "external_id": external})["status"], "succeeded")
            self.assertEqual(counts(self.path)["register"], 1)

    def test_authorization_and_documented_terminal_failures(self):
        with authority(self.path):
            request = payment()
            started = adapter().start_payment(CONTEXT, request)
            for code, action, desired in ((1, 0, "pending"), (5, 0, "pending"), (3, 0, "cancelled"),
                                          (6, -2007, "cancelled"), (6, 100, "failed")):
                with self.subTest(state=code, action=action):
                    mutate(self.path, "UPDATE orders SET status=?, action=? WHERE provider_id=?",
                           (code, action, started["external_id"]))
                    self.assertEqual(adapter().lookup_payment(CONTEXT, request)["status"], desired)

    def test_partial_refunds_with_loss_then_recovery_and_remainder(self):
        request = payment()
        with authority(self.path):
            initial = adapter().start_payment(CONTEXT, request)
            external = initial["external_id"]
            capture(self.path, external)
            first = refund_bound(request, external, 40_000)
            second = refund_bound(request, external, 45_050)
            remaining = refund_bound(request, external, 74_550)
            self.assertEqual(adapter().start_refund(CONTEXT, first)["status"], "succeeded")
            mutate(self.path, "INSERT INTO faults VALUES ('lose-refund')")
            self.assertEqual(adapter().start_refund(CONTEXT, second)["status"], "unknown")
            self.assertEqual(records(self.path, "refunds"), 2)
        with authority(self.path):
            observed = adapter().lookup_refund(CONTEXT, second)
            self.assertEqual(observed["status"], "succeeded")
            self.assertEqual(observed["money"], second["money"])
            self.assertEqual(len(observed["external_id"]), 30)
            self.assertNotIn("receipt_status", observed)
            self.assertEqual(adapter().lookup_refund(ALT_CONTEXT, second)["status"], "unknown")
            self.assertEqual(counts(self.path)["refund"], 2)
            self.assertEqual(adapter().start_refund(CONTEXT, remaining)["status"], "succeeded")
            self.assertEqual(adapter().lookup_payment(CONTEXT, request)["status"], "unknown")
            self.assertEqual(records(self.path, "refunds"), 3)
            self.assertEqual(counts(self.path)["refund"], 3)

    def test_a_past_refund_for_the_same_amount_cannot_prove_another(self):
        request = payment()
        with authority(self.path):
            initial = adapter().start_payment(CONTEXT, request)
            capture(self.path, initial["external_id"])
            first = refund_bound(request, initial["external_id"], 40_000)
            second = refund_bound(request, initial["external_id"], 40_000)
            confirmed = adapter().start_refund(CONTEXT, first)
            self.assertEqual(confirmed["status"], "succeeded")
            self.assertEqual(adapter().lookup_refund(CONTEXT, second)["status"], "unknown")
            mutate(self.path, "UPDATE refunds SET intent = ''")
            self.assertEqual(adapter().lookup_refund(CONTEXT, first)["status"], "unknown")
            self.assertEqual(adapter().start_refund(CONTEXT, second)["status"], "unknown")
            self.assertEqual(counts(self.path)["refund"], 1)

    def test_full_refund_of_a_separate_order(self):
        request = payment()
        with authority(self.path):
            initial = adapter().start_payment(ALT_CONTEXT, request)
            capture(self.path, initial["external_id"])
            complete = refund_bound(request, initial["external_id"], 159_600)
            result = adapter().start_refund(ALT_CONTEXT, complete)
            self.assertEqual(result["status"], "succeeded")
            self.assertEqual(result, adapter().lookup_refund(ALT_CONTEXT, {**complete, "external_id": result["external_id"]}))
            self.assertEqual(counts(self.path)["refund"], 1)
            self.assertEqual(records(self.path, "refunds"), 1)


if __name__ == "__main__":
    unittest.main()

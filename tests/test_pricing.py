"""Customer price card, margins on orders, and emailing an order to a manufacturer (no network)."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from make_it_real.__main__ import main
from make_it_real.pricing import card_rows, customer_total, order_email, render_html

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TSHIRT = os.path.join(HERE, "examples", "tshirt.json")
SMTP_ENV = {"SMTP_HOST": "smtp.example.com", "SMTP_FROM": "shop@acme.example", "SMTP_USER": "shop@acme.example"}


class FakeSMTP:
    sent = []  # noqa: RUF012

    def __init__(self, host, port, timeout):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self):
        pass

    def login(self, u, p):
        pass

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)


class PricingTests(unittest.TestCase):
    def test_markup_method_override_and_floor(self):
        card = {"markup": 40, "method_markup": {"screen_print": 60}, "min_margin": 25}
        self.assertEqual(customer_total(card, "dtg", 100), 140)
        self.assertEqual(customer_total(card, "screen_print", 100), 160)
        self.assertEqual(customer_total(card, "dtg", 10), 35)  # 40% of $10 is under the $25 floor
        self.assertEqual(customer_total(None, "dtg", 10), 10)

    def test_card_respects_minimums_and_page_escapes(self):
        rows = card_rows({"markup": 40})
        self.assertEqual(min(r["qty"] for r in rows if r["method"] == "screen_print"), 24)
        self.assertEqual(min(r["qty"] for r in rows if r["method"] == "offset"), 250)
        self.assertTrue(all(r["per"] == "cm3" for r in rows if r["product"] == "enclosure"))
        page = render_html({"markup": 40, "business": "<script>x</script>"})
        self.assertIn("&lt;script&gt;", page)
        self.assertNotIn("<script>", page)

    def test_email_never_shows_customer_price(self):
        o = {
            "product": "tshirt",
            "method": "dtg",
            "quantity": 60,
            "ship_to": "1 Main St",
            "spec": {"colors": 3},
            "total": 403.0,
            "unit_price": 6.3,
            "setup": 25,
            "lead_days": 10,
            "price": 644.8,
            "margin": 241.8,
        }
        subject, body = order_email("PO-00001", o, "Acme Merch")
        self.assertIn("PO-00001", subject)
        self.assertIn("$403.00", body)
        self.assertNotIn("644", body)
        self.assertNotIn("241", body)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = os.path.join(self.tmp.name, "orders.json")
        FakeSMTP.sent = []
        self.net = mock.patch("smtplib.SMTP", side_effect=AssertionError("no network"))
        self.net.start()

    def tearDown(self):
        self.net.stop()
        self.tmp.cleanup()

    def cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = main([*argv, "--store", self.store])
        return code, out.getvalue()

    def doc(self):
        with open(self.store, encoding="utf-8") as fh:
            return json.load(fh)

    def test_card_order_margin_and_send(self):
        card_page = os.path.join(self.tmp.name, "card.html")
        code, out = self.cli("price-card", "--markup", "40", "--business", "Acme Merch", "--out", card_page)
        self.assertEqual(code, 0, out)
        self.assertTrue(os.path.exists(card_page))
        code, out = self.cli("order-place", "Ana", TSHIRT, "--ship-to", "1 Main St, Lyon")
        self.assertIn("customer pays $564.20; your margin $161.20", out)
        self.assertEqual(self.cli("maker-add", "Lyon Print", "--email", "o@lyon.example", "--methods", "dtg")[0], 0)
        code, out = self.cli("order-send", "PO-00001", "--maker", "Lyon Print")
        self.assertIn("does not make screen_print", out)
        self.cli("maker-add", "Lyon Print", "--email", "o@lyon.example", "--methods", "dtg,screen_print")
        with mock.patch.dict(os.environ, SMTP_ENV), mock.patch("make_it_real.pricing.smtplib.SMTP", FakeSMTP):
            code, out = self.cli("order-send", "PO-00001", "--maker", "Lyon Print")
            self.assertEqual(code, 0, out)
            self.assertIn("already sent", self.cli("order-send", "PO-00001", "--maker", "Lyon Print")[1])
        msg = FakeSMTP.sent[0]
        self.assertEqual(msg["To"], "o@lyon.example")
        self.assertIn("for Acme Merch", msg.get_content())
        self.assertNotIn("564", msg.get_content())
        self.assertEqual(self.doc()["orders"]["PO-00001"]["sent"]["maker"], "Lyon Print")
        self.assertIn("sent to Lyon Print", self.cli("orders")[1])

    def test_refusals(self):
        self.assertIn("between 0 and 1000", self.cli("price-card", "--markup", "-5")[1])
        self.assertIn("dtg=35", self.cli("price-card", "--method-markup", "laser=10")[1])
        self.assertIn("not an email", self.cli("maker-add", "X", "--email", "nope", "--methods", "dtg")[1])
        self.assertIn("unknown", self.cli("maker-add", "X", "--email", "a@b.example", "--methods", "dtg,laser")[1])
        self.cli("order-place", "Ana", TSHIRT, "--ship-to", "1 Main St")
        self.cli("maker-add", "M", "--email", "m@x.example", "--methods", "screen_print")
        with mock.patch.dict(os.environ, {"SMTP_HOST": ""}):
            code, _ = self.cli("order-send", "PO-00001", "--maker", "M")
        self.assertEqual(code, 1)
        self.assertNotIn("sent", self.doc()["orders"]["PO-00001"])


if __name__ == "__main__":
    unittest.main()

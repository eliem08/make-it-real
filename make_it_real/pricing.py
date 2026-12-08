"""The customer price card, and handing an order to a manufacturer by email.

Price card: the quote is your cost from the manufacturer. `price-card --markup 40` sets what customers pay:
cost plus the markup (per method with `--method-markup dtg=35`), never less than `--min-margin` dollars on an order.
`price-card` prints the card for every product and quantity break; `--out card.html` writes a page to share.
Orders placed after that record both the cost and the customer price, so `orders` shows the margin.

Manufacturers: `maker-add Printful --email orders@maker.example --methods dtg,screen_print`, then
`order-send PO-00001 --maker Printful` emails them the job: product, method, quantity, spec, ship-to and the cost
you expect to pay. The customer's price and your margin are never in that email. Mail goes through your account
(SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, SMTP_FROM); replies come back to SMTP_FROM.
"""

from __future__ import annotations

import html
import json
import os
import re
import smtplib
from email.message import EmailMessage
from email.utils import make_msgid

from .core import METHODS, TEMPLATES

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def card_markup(card: dict, method: str) -> float:
    return float(card.get("method_markup", {}).get(method, card.get("markup", 0)))


def customer_total(card: dict | None, method: str, cost_total: float) -> float:
    if not card:
        return round(cost_total, 2)
    price = cost_total * (1 + card_markup(card, method) / 100)
    return round(max(price, cost_total + float(card.get("min_margin", 0))), 2)


def tiers(method: str) -> list[int]:
    m = METHODS[method]
    return sorted({max(m.min_qty, q) for q in (1, 50, 250, 1000)})


def card_rows(card: dict) -> list[dict]:
    """One row per product, method and quantity break: the customer's unit price and order total."""
    rows = []
    for t in TEMPLATES.values():
        for key in t.methods:
            m = METHODS[key]
            for qty in tiers(key):
                if t.kind == "3d":
                    unit_cost = m.unit_price(qty)  # per cm3 of material
                    rows.append(
                        {
                            "product": t.key,
                            "method": key,
                            "qty": qty,
                            "per": "cm3",
                            "unit": round(unit_cost * (1 + card_markup(card, key) / 100), 3),
                            "setup": round(m.setup * (1 + card_markup(card, key) / 100), 2),
                            "lead_days": m.lead_days,
                        }
                    )
                    continue
                cost = m.setup + (t.base_cost + m.unit_price(qty)) * qty
                total = customer_total(card, key, cost)
                rows.append(
                    {
                        "product": t.key,
                        "method": key,
                        "qty": qty,
                        "per": "item",
                        "unit": round(total / qty, 2),
                        "total": total,
                        "lead_days": m.lead_days,
                    }
                )
    return rows


def render_html(card: dict, business: str = "") -> str:
    name = html.escape(business or card.get("business") or "Price list")
    body = []
    for t in TEMPLATES.values():
        rows = [r for r in card_rows(card) if r["product"] == t.key]
        trs = "".join(
            f"<tr><td>{html.escape(r['method'].replace('_', ' '))}</td><td>{r['qty']:,}</td>"
            + (
                f"<td>${r['unit']:,.3f} per cm³ + ${r['setup']:,.0f} setup</td>"
                if r["per"] == "cm3"
                else f"<td>${r['unit']:,.2f} each</td><td>${r['total']:,.2f}</td>"
            )
            + f"<td>{r['lead_days']} days</td></tr>"
            for r in rows
        )
        head = "<th>Method</th><th>From qty</th><th>Price</th>" + ("" if t.kind == "3d" else "<th>Order</th>")
        body.append(
            f"<h2>{html.escape(t.key.replace('_', ' ').title())}</h2>"
            f"<table><tr>{head}<th>Lead time</th></tr>{trs}</table>"
        )
    return (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>' + name + "</title><style>"
        "body{font:15px/1.5 system-ui,sans-serif;max-width:760px;margin:24px auto;padding:0 16px;color:#1d232a}"
        "table{border-collapse:collapse;width:100%;margin-bottom:18px}th,td{text-align:left;padding:6px 8px;"
        "border-bottom:1px solid #d6dbe0;font-variant-numeric:tabular-nums}h2{font-size:17px;margin:22px 0 6px}"
        "</style></head><body><h1>"
        + name
        + "</h1><p>Prices include setup, per order, before shipping and tax.</p>"
        + "".join(body)
        + "</body></html>"
    )


def check_maker(name: str, email: str, methods: list[str]) -> dict:
    if not re.fullmatch(r"[\w .&'-]{1,60}", name or ""):
        raise ValueError("maker name must be 1 to 60 letters, digits, spaces or . & ' -")
    if not EMAIL_RE.match(email or ""):
        raise ValueError(f"{email!r} is not an email address")
    bad = sorted(set(methods) - set(METHODS))
    if bad or not methods:
        raise ValueError(f"--methods must list some of {sorted(METHODS)}" + (f"; unknown: {bad}" if bad else ""))
    return {"email": email, "methods": sorted(set(methods))}


def order_email(oid: str, o: dict, business: str = "") -> tuple[str, str]:
    """(subject, body) for the manufacturer: the job and our expected cost, never the customer's price."""
    spec = json.dumps(o.get("spec"), indent=2)
    subject = f"Production order {oid}: {o['quantity']} x {o['product']} ({o['method'].replace('_', ' ')})"
    body = (
        f"Hello,\n\nPlease make the following order{' for ' + business if business else ''}.\n\n"
        f"Order:     {oid}\nProduct:   {o['product']}\nMethod:    {o['method']}\nQuantity:  {o['quantity']}\n"
        f"Ship to:   {o['ship_to']}\n\nSpecification:\n{spec}\n\n"
        f"Our expected cost: ${o['total']:,.2f} (${o['unit_price']:.2f} per unit + ${o['setup']:.0f} setup), "
        f"about {o['lead_days']} days.\n\nPlease reply to confirm the price and ship date, or with any problem "
        f"with the files. Quote {oid} in your reply.\n\nThank you.\n"
    )
    return subject, body


def send(to: str, subject: str, body: str, env=None, smtp=None) -> str:
    env = os.environ if env is None else env
    host = env.get("SMTP_HOST", "")
    if not host:
        raise ValueError("set SMTP_HOST (and SMTP_USER, SMTP_PASSWORD, SMTP_FROM) to email manufacturers")
    msg = EmailMessage()
    msg["From"] = env.get("SMTP_FROM") or env.get("SMTP_USER", "")
    msg["To"], msg["Subject"] = to, subject
    msg["Message-ID"] = make_msgid(domain=(msg["From"].split("@")[-1] or "localhost"))
    msg.set_content(body)
    try:
        with (smtp or smtplib.SMTP)(host, int(env.get("SMTP_PORT", "587")), timeout=30) as s:
            s.starttls()
            if env.get("SMTP_USER"):
                s.login(env["SMTP_USER"], env.get("SMTP_PASSWORD", ""))
            s.send_message(msg)
    except (OSError, smtplib.SMTPException) as e:
        raise ValueError(f"the email was NOT sent ({e}); nothing was recorded") from None
    return msg["Message-ID"]

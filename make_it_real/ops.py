"""Operating commands: turn a validated design into a tracked production order (also served by the web app).

An order freezes the price, method and spec at the moment it is placed. With a price card set (see
pricing.py) it also records what the customer pays. `order-send` emails the job to a manufacturer you added with
`maker-add`; charging the customer happens outside this tool. `order-update` records where the job is.
"""

import itertools
import json
import os
import time

from .core import METHODS, production_order, quote
from .pricing import card_rows, check_maker, customer_total, order_email, render_html, send

OPS = ("order-place", "order-update", "order-show", "orders", "price-card", "maker-add", "makers", "order-send")
FLOW = {
    "placed": ("in_production", "cancelled"),
    "in_production": ("shipped", "cancelled"),
    "shipped": ("delivered",),
    "delivered": (),
    "cancelled": (),
}


class OrderError(ValueError):
    pass


def load(path: str) -> dict:
    try:
        with open(path, encoding="utf-8-sig") as fh:
            doc = json.load(fh)
    except FileNotFoundError:
        return {"orders": {}, "next_id": 1}
    if not isinstance(doc, dict) or not isinstance(doc.get("orders"), dict):
        raise OrderError(f"{path}: not a make-it-real store")
    return doc


def save(doc: dict, path: str):
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
    os.replace(tmp, path)


def add_ops(sub):
    store = os.environ.get("MAKE_IT_REAL_STORE", "orders.json")
    p = sub.add_parser("order-place", help="place a production order for a design that passes its checks")
    p.add_argument("customer")
    p.add_argument("design", help="the design JSON file")
    p.add_argument("--method", choices=sorted(METHODS), help="default: the cheapest valid method")
    p.add_argument("--ship-to", required=True)
    p = sub.add_parser("order-update", help="move an order forward")
    p.add_argument("order_id")
    p.add_argument("status", choices=sorted({s for nxt in FLOW.values() for s in nxt}))
    p.add_argument("--tracking", default="", help="carrier tracking reference, when shipped")
    sub.add_parser("order-show", help="one order in full").add_argument("order_id")
    sub.add_parser("orders", help="every order and where it is")
    p = sub.add_parser("price-card", help="show or set what customers pay: your cost plus a markup")
    p.add_argument("--markup", type=float, help="percent over cost, e.g. 40")
    p.add_argument("--method-markup", action="append", default=[], help="METHOD=PERCENT, repeatable")
    p.add_argument("--min-margin", type=float, help="least you make on any order, in dollars")
    p.add_argument("--business", help="name printed on the card")
    p.add_argument("--out", help="also write the card as a page to share, e.g. card.html")
    p = sub.add_parser("maker-add", help="add a manufacturer you send orders to by email")
    p.add_argument("name")
    p.add_argument("--email", required=True)
    p.add_argument("--methods", required=True, help="comma-separated methods they make, e.g. dtg,screen_print")
    sub.add_parser("makers", help="your manufacturers")
    p = sub.add_parser("order-send", help="email a placed order to a manufacturer")
    p.add_argument("order_id")
    p.add_argument("--maker", required=True)
    for name in OPS:
        sub.choices[name].add_argument("--store", default=store)


def run_ops(a) -> int:
    try:
        doc = load(a.store)
        _run(doc, a)
        save(doc, a.store)
        return 0
    except (ValueError, KeyError) as e:
        print(f"refused: {e.args[0] if e.args else e}")
        return 1


def _order(doc: dict, oid: str) -> dict:
    if oid not in doc["orders"]:
        raise OrderError(f"no order {oid!r}")
    return doc["orders"][oid]


def _run(doc: dict, a):
    c = a.cmd
    if c == "order-place":
        with open(a.design, encoding="utf-8-sig") as fh:
            design = json.load(fh)
        method = a.method or quote(design)["cheapest"]
        if not method:
            raise OrderError("no manufacturing method can make this design as specified; run quote to see why")
        if not a.ship_to.strip():
            raise OrderError("a shipping address is required")
        po = production_order(design, method, a.ship_to.strip())
        ids = itertools.count(int(doc.get("next_id", 1)))
        oid = f"PO-{next(ids):05d}"
        doc["next_id"] = next(ids)
        card = doc.get("price_card")
        price = customer_total(card, method, po["total"])
        doc["orders"][oid] = {
            **po,
            "customer": a.customer,
            "status": "placed",
            "tracking": "",
            "placed": int(time.time()),
            **({"price": price, "margin": round(price - po["total"], 2)} if card else {}),
        }
        print(f"{oid}: {po['quantity']} x {po['product']} by {method} for {a.customer}")
        print(
            f"  cost ${po['total']:,.2f} (${po['unit_price']:.2f}/unit + ${po['setup']:.0f} setup), about {po['lead_days']} days"
        )
        if card:
            print(f"  customer pays ${price:,.2f}; your margin ${price - po['total']:,.2f}")
    elif c == "order-update":
        o = _order(doc, a.order_id)
        if a.status not in FLOW[o["status"]]:
            allowed = ", ".join(FLOW[o["status"]]) or "nothing: it is final"
            raise OrderError(f"{a.order_id} is {o['status']}; it can only move to {allowed}")
        if a.status == "shipped" and not a.tracking.strip():
            raise OrderError("--tracking is required when an order ships")
        o["status"] = a.status
        if a.tracking.strip():
            o["tracking"] = a.tracking.strip()
        print(f"{a.order_id} is now {a.status}" + (f" (tracking {o['tracking']})" if o["tracking"] else ""))
    elif c == "price-card":
        _price_card(doc, a)
    elif c == "maker-add":
        makers = doc.setdefault("makers", {})
        makers[a.name.strip()] = check_maker(a.name.strip(), a.email.strip(), [m.strip() for m in a.methods.split(",")])
        print(f"{a.name.strip()}: {a.email.strip()}, makes {', '.join(makers[a.name.strip()]['methods'])}")
    elif c == "makers":
        for name, m in doc.get("makers", {}).items():
            print(f"{name:<20}{m['email']:<32}{', '.join(m['methods'])}")
        if not doc.get("makers"):
            print("no manufacturers yet: add one with maker-add")
    elif c == "order-send":
        o = _order(doc, a.order_id)
        maker = doc.get("makers", {}).get(a.maker)
        if not maker:
            raise OrderError(f"no manufacturer {a.maker!r}; see makers")
        if o["method"] not in maker["methods"]:
            raise OrderError(f"{a.maker} does not make {o['method']} (they make {', '.join(maker['methods'])})")
        if o["status"] != "placed":
            raise OrderError(f"{a.order_id} is {o['status']}; only a placed order is sent")
        if o.get("sent"):
            raise OrderError(f"{a.order_id} was already sent to {o['sent']['maker']}")
        business = (doc.get("price_card") or {}).get("business", "")
        subject, body = order_email(a.order_id, o, business)
        mid = send(maker["email"], subject, body)
        o["sent"] = {"maker": a.maker, "email": maker["email"], "at": int(time.time()), "message_id": mid}
        print(f"{a.order_id} emailed to {a.maker} <{maker['email']}>; mark it in_production when they confirm")
    elif c == "order-show":
        print(json.dumps(_order(doc, a.order_id), indent=2))
    else:
        for oid, o in doc["orders"].items():
            money = f"cost ${o['total']:>9,.2f}" + (f"  price ${o['price']:>9,.2f}" if "price" in o else "")
            sent = f"  sent to {o['sent']['maker']}" if o.get("sent") else ""
            print(f"{oid}  {o['status']:<14}{o['customer']:<18}{o['quantity']:>5} x {o['product']:<11}{money}{sent}")
        if not doc["orders"]:
            print("no orders yet")


def _price_card(doc: dict, a):
    card = dict(doc.get("price_card") or {"markup": 0.0, "method_markup": {}, "min_margin": 0.0})
    changed = False
    if a.markup is not None:
        if not 0 <= a.markup <= 1000:
            raise OrderError("--markup must be between 0 and 1000 percent")
        card["markup"], changed = a.markup, True
    for item in a.method_markup:
        key, sep, pct = item.partition("=")
        try:
            value = float(pct)
        except ValueError:
            value = -1.0
        if not sep or key.strip() not in METHODS or not 0 <= value <= 1000:
            raise OrderError(f"--method-markup must look like dtg=35 with a known method, got {item!r}")
        card.setdefault("method_markup", {})[key.strip()] = value
        changed = True
    if a.min_margin is not None:
        if not 0 <= a.min_margin <= 1_000_000:
            raise OrderError("--min-margin must be between 0 and 1000000")
        card["min_margin"], changed = a.min_margin, True
    if a.business is not None:
        card["business"], changed = a.business.strip(), True
    if changed:
        doc["price_card"] = card
    elif not doc.get("price_card"):
        print("no price card yet: customers pay your cost. Set one with --markup 40")
    last = None
    for r in card_rows(card):
        if r["product"] != last:
            print(f"{r['product']}")
            last = r["product"]
        if r["per"] == "cm3":
            print(
                f"  {r['method']:<15}from {r['qty']:>5,}  ${r['unit']:,.3f}/cm3 + ${r['setup']:,.0f} setup  {r['lead_days']}d"
            )
        else:
            print(
                f"  {r['method']:<15}from {r['qty']:>5,}  ${r['unit']:>8,.2f} each  ${r['total']:>10,.2f}  {r['lead_days']}d"
            )
    if a.out:
        with open(a.out, "w", encoding="utf-8") as fh:
            fh.write(render_html(card))
        print(f"wrote {a.out}")

"""Public Alfa-Bank RBS wire with synthetic merchants and durable fixture state."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import socket
import sqlite3
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

PORT = 8414
ROOT = "/payment/rest/"
PATHS = {ROOT + "register.do", ROOT + "getOrderStatusExtended.do", ROOT + "refund.do"}
MERCHANTS = {"fixture-one-api": "offline-only-one", "fixture-two-api": "offline-only-two"}


def database(path):
    session = sqlite3.connect(path)
    session.row_factory = sqlite3.Row
    return session


def initialize(path):
    with database(path) as session:
        session.executescript("""
            CREATE TABLE IF NOT EXISTS orders (
                merchant TEXT NOT NULL, provider_id TEXT PRIMARY KEY, number TEXT NOT NULL,
                amount INTEGER NOT NULL, status INTEGER NOT NULL, action INTEGER NOT NULL,
                refunded INTEGER NOT NULL DEFAULT 0, UNIQUE(merchant, number)
            );
            CREATE TABLE IF NOT EXISTS refunds (
                order_id TEXT NOT NULL, intent TEXT NOT NULL, amount INTEGER NOT NULL,
                reference TEXT NOT NULL, PRIMARY KEY(order_id, intent)
            );
            CREATE TABLE IF NOT EXISTS faults (kind TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS counts (kind TEXT PRIMARY KEY, calls INTEGER NOT NULL);
        """)


def _number(value):
    if not re.fullmatch(r"[0-9]{1,12}", value):
        raise ValueError("invalid number")
    return int(value)


def register(session, merchant, form):
    if set(form) != {"orderNumber", "amount", "currency", "returnUrl"}:
        raise ValueError("invalid registration fields")
    if (form["currency"] != "643" or not re.fullmatch(r"[a-z0-9]{32}", form["orderNumber"])
            or urlsplit(form["returnUrl"]).scheme != "https" or not _number(form["amount"])):
        raise ValueError("invalid registration terms")
    identity = str(uuid4())
    created = session.execute("""
        INSERT OR IGNORE INTO orders (merchant, provider_id, number, amount, status, action)
        VALUES (?, ?, ?, ?, 0, -100)
    """, (merchant, identity, form["orderNumber"], _number(form["amount"]))).rowcount
    if not created:
        return {"errorCode": "1", "errorMessage": "duplicate fixture order"}
    return {"orderId": identity,
            "formUrl": f"https://alfa.rbsuat.com/payment/merchants/ecom2/payment_ru.html?mdOrder={identity}"}


def status(session, merchant, form):
    if set(form) == {"orderNumber"}:
        column, requested = "number", form["orderNumber"]
    elif set(form) == {"orderId"}:
        column, requested = "provider_id", form["orderId"]
    else:
        raise ValueError("invalid status fields")
    order = session.execute(f"SELECT * FROM orders WHERE merchant = ? AND {column} = ?",
                            (merchant, requested)).fetchone()
    if order is None:
        return {"errorCode": "6"}
    paid = order["status"] in {2, 4}
    balance = order["amount"] - order["refunded"] if paid else 0
    response = {
        "errorCode": "0", "orderNumber": order["number"], "orderStatus": order["status"],
        "actionCode": order["action"], "amount": order["amount"], "currency": "810",
        "attributes": [{"name": "mdOrder", "value": order["provider_id"]}],
    }
    if paid:
        response["paymentWay"] = "CARD"
        response["paymentAmountInfo"] = {
            "paymentState": "DEPOSITED" if balance else "REFUNDED", "depositedAmount": balance,
            "refundedAmount": order["refunded"],
        }
    if order["refunded"]:
        items = session.execute("SELECT * FROM refunds WHERE order_id = ? ORDER BY rowid",
                                (order["provider_id"],)).fetchall()
        response["refunds"] = [{"externalRefundId": row["intent"], "amount": row["amount"],
                                "referenceNumber": row["reference"], "actionCode": 0} for row in items]
    return response


def refund(session, merchant, form):
    if set(form) != {"orderId", "amount", "expectedDepositedAmount", "externalRefundId"}:
        raise ValueError("invalid refund fields")
    key = form["externalRefundId"]
    if not re.fullmatch(r"[a-z0-9]{30}", key):
        raise ValueError("invalid intent")
    order = session.execute("SELECT * FROM orders WHERE merchant = ? AND provider_id = ?",
                            (merchant, form["orderId"])).fetchone()
    if order is None:
        return {"errorCode": "6"}
    charge = _number(form["amount"])
    prior = session.execute("SELECT * FROM refunds WHERE order_id = ? AND intent = ?",
                            (order["provider_id"], key)).fetchone()
    if prior is not None:
        return {"errorCode": "0" if prior["amount"] == charge else "7"}
    available = order["amount"] - order["refunded"]
    if (order["status"] not in {2, 4} or not 1 <= charge <= available
            or available != _number(form["expectedDepositedAmount"])):
        return {"errorCode": "7"}
    next_ref = session.execute("SELECT count(*) + 1 FROM refunds").fetchone()[0]
    session.execute("INSERT INTO refunds VALUES (?, ?, ?, ?)", (order["provider_id"], key, charge, f"{next_ref:012}"))
    session.execute("UPDATE orders SET status = 4, refunded = refunded + ? WHERE provider_id = ?",
                    (charge, order["provider_id"]))
    return {"errorCode": "0"}


class Gateway(BaseHTTPRequestHandler):
    def log_message(self, _format, *args):
        return

    def _send(self, value, status=200):
        encoded = json.dumps(value, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_POST(self):
        if self.path not in PATHS:
            self._send({"errorCode": "7"}, 404)
            return
        try:
            if self.headers.get_content_type() != "application/x-www-form-urlencoded":
                raise ValueError("invalid content type")
            content_length = int(self.headers["Content-Length"])
            if not 1 <= content_length <= 4096:
                raise ValueError("invalid form size")
            decoded = parse_qs(self.rfile.read(content_length).decode("ascii"),
                               keep_blank_values=True, strict_parsing=True, max_num_fields=16)
            if any(len(values) != 1 for values in decoded.values()):
                raise ValueError("duplicate form value")
            form = {key: values[0] for key, values in decoded.items()}
            merchant = form.pop("userName")
            if MERCHANTS.get(merchant) != form.pop("password"):
                self._send({"errorCode": "5"})
                return
            entry = {ROOT + "register.do": ("register", register),
                     ROOT + "getOrderStatusExtended.do": ("status", status),
                     ROOT + "refund.do": ("refund", refund)}[self.path]
            name, impl = entry
            with database(self.server.db_path) as session:
                session.execute("BEGIN IMMEDIATE")
                session.execute("INSERT INTO counts (kind, calls) VALUES (?, 1) ON CONFLICT(kind) "
                                "DO UPDATE SET calls = calls + 1", (name,))
                reply = impl(session, merchant, form)
                fault = session.execute("DELETE FROM faults WHERE kind = ?", ("lose-" + name,)).rowcount
                if name == "register" and session.execute(
                    "DELETE FROM faults WHERE kind = 'foreign-form'"
                ).rowcount and "formUrl" in reply:
                    reply["formUrl"] = reply["formUrl"].replace("alfa.rbsuat.com", "outside.invalid")
            if fault:
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            self._send(reply)
        except (ValueError, KeyError):
            self._send({"errorCode": "7"}, 400)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    args = parser.parse_args()
    if not args.db.is_absolute():
        parser.error("--db must be an absolute path")
    initialize(args.db)
    with ThreadingHTTPServer(("127.0.0.1", PORT), Gateway) as server:
        server.db_path = args.db
        server.serve_forever()


if __name__ == "__main__":
    main()

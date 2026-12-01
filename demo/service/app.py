"""Shop API used by the Release Sheriff demo (standard library only).

Run: python app.py 8080
"""
import json
import os
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PRODUCTS = [{"id": i, "name": f"Item {i}", "price_cents": 500 + 37 * i} for i in range(1, 41)]
COUPONS = {"WELCOME10": 10, "WINTER25": 25}


def price_of(product_id):
    for p in PRODUCTS:
        if p["id"] == product_id:
            return p["price_cents"]
    raise LookupError(f"unknown product {product_id}")


def checkout(body):
    if os.environ.get("PAYMENTS_DOWN") == "1":
        raise ConnectionError("payment provider timed out")
    total = sum(price_of(int(line["id"])) * int(line.get("qty", 1)) for line in body.get("items", []))
    coupon = (body.get("coupon") or "").upper()
    discount = COUPONS.get(coupon, 0)
    total = total * (100 - discount) // 100
    return {"total_cents": total, "discount_percent": discount}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_json(self, status, data):
        raw = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def handle_route(self, method):
        url = urlparse(self.path)
        try:
            if method == "GET" and url.path == "/health":
                return self.send_json(200, {"ok": True})
            if method == "GET" and url.path == "/products":
                page = int(parse_qs(url.query).get("page", ["1"])[0])
                return self.send_json(200, {"page": page, "items": PRODUCTS[(page - 1) * 10: page * 10]})
            if method == "POST" and url.path == "/checkout":
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                return self.send_json(200, checkout(body))
            return self.send_json(404, {"error": "not found"})
        except LookupError as exc:
            return self.send_json(400, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001 - a demo server reports every crash as a 500
            print(f"ERROR {method} {url.path}: {type(exc).__name__}: {exc}", file=sys.stderr)
            traceback.print_exc(limit=-2, file=sys.stderr)
            sys.stderr.flush()
            return self.send_json(500, {"error": "internal"})

    def do_GET(self):
        self.handle_route("GET")

    def do_POST(self):
        self.handle_route("POST")


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("PORT", "8080"))
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()

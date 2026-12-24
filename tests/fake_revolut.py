"""Una Merchant API di Revolut FINTA: ordini e webhook in memoria, mai la rete."""
import hashlib
import hmac
import json
import time

import httpx

KEY = "sk_prova_mai_vera_1234567890"
SECRET = "wsk_prova"


class FakeRevolut:
    def __init__(self):
        self.orders, self.webhooks, self.requests = {}, [], []
        self.down = self.forbidden = False
        self.late_fees = []                 # ciò che dice il dettaglio del pagamento

    def transport(self):
        return httpx.MockTransport(self._handle)

    def _handle(self, request):
        body = json.loads(request.content or b"{}")
        self.requests.append((request.method, request.url.path, body))
        if self.down:
            return httpx.Response(503)
        if request.headers.get("authorization") != f"Bearer {KEY}":
            return httpx.Response(401, json={"message": "Authentication failed"})
        if self.forbidden:
            return httpx.Response(403, json={"message": "Insufficient permissions"})
        assert request.headers.get("revolut-api-version")
        assert "revolut-api-signature" not in request.headers    # una chiave «Merchant» non si firma
        parts = request.url.path.strip("/").split("/")
        if parts[1] == "webhooks":
            return self._webhooks(request.method, parts, body)
        if request.method == "POST" and len(parts) == 2:
            order_id, token = f"6516e61c-d279-a454-a837-{len(self.orders):012d}", f"0adc0e3c-ab44-4f33-bcc0-{len(self.orders):012d}"
            self.orders[order_id] = {**body, "id": order_id, "token": token, "state": "pending", "payments": [],
                                     "checkout_url": f"https://checkout.revolut.com/payment-link/{token}"}
            return httpx.Response(201, json=self.orders[order_id])
        if parts[1] == "payments":
            return httpx.Response(200, json={"id": parts[2], "state": "completed", "fees": self.late_fees})
        order = self.orders.get(parts[2])
        if order is None:
            return httpx.Response(404, json={"message": "Order not found"})
        if parts[-1] == "cancel":
            if order["state"] != "pending":
                return httpx.Response(422, json={"message": "Order cannot be cancelled"})
            order["state"] = "cancelled"
        return httpx.Response(200, json=order)

    def _webhooks(self, method, parts, body):
        if method == "POST":
            self.webhooks.append({"id": f"wh{len(self.webhooks) + 1}", "signing_secret": SECRET, **body})
            return httpx.Response(200, json=self.webhooks[-1])
        if method == "DELETE":
            self.webhooks = [w for w in self.webhooks if w["id"] != parts[2]]
            return httpx.Response(204)
        if len(parts) == 3:
            return httpx.Response(200, json=next(w for w in self.webhooks if w["id"] == parts[2]))
        return httpx.Response(200, json=[{k: v for k, v in w.items() if k != "signing_secret"} for w in self.webhooks])

    # ── Il cliente sulla pagina di Revolut ────────────────────────────

    def last(self):
        return list(self.orders.values())[-1]

    def pay(self, order=None, kind="pay_by_bank", at="2026-12-28T10:00:00.123456Z", fee=150):
        order = order or self.last()
        order.update(state="completed", updated_at=at, payments=[
            {"state": "declined", "payment_method": {"type": "card"}},
            {"id": f"pay-{order['id'][-3:]}", "state": "captured", "payment_method": {"type": kind},
             **({"fees": [{"type": "acquiring", "amount": fee, "currency": "EUR"}]} if fee else {})},
        ])
        return order

    def notice(self, order, secret=SECRET, age=0):
        """(corpo, intestazioni) di un avviso firmato."""
        body = json.dumps({"event": "ORDER_COMPLETED", "order_id": order["id"]}).encode()
        stamp = str(int((time.time() - age) * 1000))
        sign = hmac.new(secret.encode(), b"v1." + stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        return body, {"Revolut-Request-Timestamp": stamp, "Revolut-Signature": f"v1=vecchia,v1={sign}"}

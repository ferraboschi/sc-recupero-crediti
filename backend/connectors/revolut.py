"""Revolut Merchant API: ordini di pagamento e webhook.

Solo ciò che serve ai link di pagamento: creare un ordine, rileggerlo,
annullarlo, registrare il nostro webhook. Nessun rimborso, nessun movimento
di denaro. La chiave API non finisce mai nei log né nei messaggi d'errore.
"""
import hashlib
import hmac
import logging
import time
from typing import Any, Dict, List, Optional

import httpx

from backend.config import config

logger = logging.getLogger(__name__)

WEBHOOK_EVENTS = ["ORDER_COMPLETED", "ORDER_AUTHORISED", "ORDER_CANCELLED", "ORDER_FAILED"]
SIGNATURE_MAX_AGE = 300        # secondi: oltre, un avviso ripetuto non vale


class RevolutError(Exception):
    """``kind``: chiave (rifiutata), richiesta (4xx), rete (5xx, tempo scaduto)."""

    def __init__(self, message: str, kind: str = "rete"):
        super().__init__(message)
        self.kind = kind


class RevolutClient:
    def __init__(self, api_key: str, timeout: float = 15.0, transport: Optional[httpx.BaseTransport] = None):
        self._client = httpx.Client(
            base_url=config.REVOLUT_API_URL, timeout=timeout, transport=transport,
            headers={"Authorization": f"Bearer {api_key}", "Revolut-Api-Version": config.REVOLUT_API_VERSION,
                     "Accept": "application/json"},
        )

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._client.close()

    def _call(self, method: str, path: str, body: Optional[dict] = None) -> Any:
        try:
            res = self._client.request(method, path, json=body)
        except httpx.HTTPError as e:
            raise RevolutError(f"Revolut non risponde ({type(e).__name__}).") from None
        if res.status_code == 401:
            raise RevolutError("Revolut non accetta la chiave API.", "chiave")
        if res.status_code == 403:
            raise RevolutError("Alla chiave API manca un permesso: in «Merchant» servono Orders e Webhooks su «Write».", "chiave")
        if res.status_code >= 500 or res.status_code == 429:
            raise RevolutError(f"Revolut non è disponibile ({res.status_code}).")
        if res.status_code >= 400:
            try:
                said = str(res.json().get("message") or "")[:200]
            except Exception:
                said = ""
            raise RevolutError(f"Revolut ha rifiutato la richiesta ({res.status_code}{': ' + said if said else ''}).", "richiesta")
        if not res.content:
            return None
        try:
            return res.json()
        except ValueError:
            raise RevolutError("Risposta di Revolut non leggibile.") from None

    # ── Ordini ────────────────────────────────────────────────────────

    def create_order(self, *, cents: int, description: str, reference: str, redirect_url: Optional[str]) -> Dict[str, Any]:
        # 10 giorni: un pagamento dalla banca può restare in corso per tutto un
        # ponte festivo, e un ordine scaduto risulterebbe «non pagato».
        body = {"amount": cents, "currency": "EUR", "description": description, "capture_mode": "automatic",
                "merchant_order_data": {"reference": reference}, "expire_pending_after": "PT240H"}
        if redirect_url:
            body["redirect_url"] = redirect_url
        return self._call("POST", "/api/orders", body)

    def get_order(self, order_id: str) -> Dict[str, Any]:
        return self._call("GET", f"/api/orders/{order_id}")

    def late_fee(self, order: Dict[str, Any]) -> Optional[int]:
        """La commissione, che Revolut scrive a incasso regolato: nell'ordine
        o nel dettaglio del pagamento. None finché non c'è."""
        found = fee_of(order)
        paid = [p for p in order.get("payments") or [] if p.get("id") and p.get("state") in ("completed", "captured")]
        if found is None and paid:
            try:
                found = fee_of({"payments": [self._call("GET", f"/api/payments/{p['id']}") for p in paid]})
            except RevolutError as e:
                logger.info("Commissione non letta: %s", e)
        return found

    def cancel_order(self, order_id: str) -> Any:
        return self._call("POST", f"/api/orders/{order_id}/cancel")

    # ── Webhook ───────────────────────────────────────────────────────

    def ensure_webhook(self, url: str) -> Dict[str, Any]:
        """Il webhook verso ``url``, creato se manca: {"id", "signing_secret"}."""
        listed = self._call("GET", "/api/webhooks") or []
        rows: List[dict] = listed if isinstance(listed, list) else (listed.get("webhooks") or [])
        hook = next((w for w in rows if w.get("url") == url), None)
        if hook is None:
            hook = self._call("POST", "/api/webhooks", {"url": url, "events": WEBHOOK_EVENTS})
        if not hook.get("signing_secret"):
            hook = self._call("GET", f"/api/webhooks/{hook['id']}")
        if not hook.get("signing_secret"):
            raise RevolutError("Revolut non ha dato il segreto degli avvisi.", "richiesta")
        return hook

    def delete_webhook(self, webhook_id: str) -> None:
        self._call("DELETE", f"/api/webhooks/{webhook_id}")


def signature_ok(secret: str, timestamp: str, signatures: str, body: bytes, now: Optional[float] = None) -> bool:
    """Firma di un avviso: v1=<HMAC-SHA256 di «v1.<timestamp>.<corpo>»>. Il
    timestamp è in millisecondi; più firme separate da virgola (rotazione)."""
    try:
        age = abs((now if now is not None else time.time()) - int(timestamp) / 1000)
    except (TypeError, ValueError):
        return False
    if age > SIGNATURE_MAX_AGE:
        return False
    expected = "v1=" + hmac.new(secret.encode(), b"v1." + timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected.encode(), s.strip().encode("utf-8", "replace")) for s in (signatures or "").split(","))


def method_of(order: Dict[str, Any]) -> Optional[str]:
    """«banca» o «carta», dal pagamento riuscito."""
    for p in order.get("payments") or []:
        if p.get("state") not in ("completed", "captured", "authorised"):
            continue
        kind = str((p.get("payment_method") or {}).get("type") or "").lower()
        if kind:
            return "carta" if any(k in kind for k in ("card", "apple", "google")) else "banca"
    return None


def fee_of(order: Dict[str, Any]) -> Optional[int]:
    fees = [f.get("amount") for p in order.get("payments") or [] for f in p.get("fees") or []
            if str(f.get("currency") or "EUR") == "EUR"]
    fees = [int(f) for f in fees if isinstance(f, (int, float))]
    return sum(fees) if fees else None

"""Lettura (sola lettura) delle transazioni Flatpay per i corrispettivi.

Flatpay non ha un'API pubblica: si usa quella del suo portale
(portal.flatpay.it), osservata il 18/12/2026:
- accesso: `POST core-api.flatpay.dk/open/user/v1/auth` con utente e password
  → `accessToken`; se il portale chiede un codice di verifica via email
  (`2FA_REQUIRED_MAIL_SENT`) l'accesso automatico non è possibile e lo si dice;
- transazioni: `GET /portal/transactions` con `customerId`, `fromDate`,
  `toDate`, `cursor`; importi in centesimi, orari in UTC.
È un accesso NON ufficiale: può cambiare senza preavviso. Ogni risposta
inattesa è un errore dichiarato, mai un numero.

Nei log e negli errori solo codici: mai la password, il token o la risposta.
"""
import logging
from datetime import datetime, timezone
from typing import Callable, List, Optional

import httpx

logger = logging.getLogger(__name__)
BASE = "https://core-api.flatpay.dk"
USER_AGENT = "sc-recupero-corrispettivi"
MAX_PAGES = 200
TIMEOUT = 20


class FlatpayReadError(RuntimeError):
    pass


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class FlatpayPortalReader:
    def __init__(self, username: str, password: str, customer_id: str, base_url: str = BASE,
                 post: Optional[Callable] = None, get: Optional[Callable] = None):
        self._user, self._password, self._customer = username, password, str(customer_id)
        self._base = base_url.rstrip("/")
        self._post, self._get = post or httpx.post, get or httpx.get

    def _login(self) -> str:
        try:
            resp = self._post(f"{self._base}/open/user/v1/auth", params={"userAgent": USER_AGENT},
                              json={"username": self._user, "password": self._password}, timeout=TIMEOUT)
        except Exception as e:
            logger.warning("Flatpay: accesso non riuscito (%s)", type(e).__name__)
            raise FlatpayReadError(f"Flatpay non raggiungibile ({type(e).__name__})") from None
        try:
            data = resp.json()
        except Exception:
            data = None
        data = data if isinstance(data, dict) else {}
        if data.get("message") == "2FA_REQUIRED_MAIL_SENT" or data.get("mfaToken"):
            raise FlatpayReadError("Flatpay chiede un codice di verifica via email: accesso automatico non possibile")
        if resp.status_code != 200:
            logger.warning("Flatpay: accesso rifiutato (HTTP %s)", resp.status_code)
            raise FlatpayReadError(f"accesso a Flatpay rifiutato (HTTP {resp.status_code})")
        token = data.get("accessToken")
        if not isinstance(token, str) or not token:
            raise FlatpayReadError("risposta di Flatpay all'accesso non leggibile")
        return token

    def fetch(self, start: datetime, end: datetime) -> List[dict]:
        """Tutte le transazioni in [start, end], di ogni stato: chi le conta
        decide. Senza doppioni (per id)."""
        token = self._login()
        out: List[dict] = []
        seen = set()
        cursor = None
        for _ in range(MAX_PAGES):
            params = {"customerId": self._customer, "fromDate": _stamp(start), "toDate": _stamp(end)}
            if cursor:
                params["cursor"] = cursor
            try:
                resp = self._get(f"{self._base}/portal/transactions", params=params,
                                 headers={"Authorization": f"Bearer {token}"}, timeout=TIMEOUT)
            except Exception as e:
                logger.warning("Flatpay: lettura non riuscita (%s)", type(e).__name__)
                raise FlatpayReadError(f"Flatpay non raggiungibile ({type(e).__name__})") from None
            if resp.status_code != 200:
                logger.warning("Flatpay: transazioni, risposta HTTP %s", resp.status_code)
                raise FlatpayReadError(f"errore di Flatpay (HTTP {resp.status_code})")
            try:
                data = resp.json()
            except Exception:
                data = None
            items = data.get("data") if isinstance(data, dict) else None
            meta = data.get("meta") if isinstance(data, dict) else None
            if not isinstance(items, list) or not isinstance(meta, dict) or not isinstance(meta.get("hasMore"), bool):
                raise FlatpayReadError("elenco delle transazioni Flatpay non leggibile")
            added = 0
            for item in items:
                key = item.get("id") if isinstance(item, dict) else None
                if not key:
                    raise FlatpayReadError("transazione Flatpay non leggibile")
                if key not in seen:
                    seen.add(key)
                    out.append(item)
                    added += 1
            if not meta["hasMore"]:
                return out
            cursor = meta.get("nextCursor")
            if not cursor or not added:
                raise FlatpayReadError("paginazione di Flatpay non leggibile")
        raise FlatpayReadError("troppe transazioni Flatpay nel mese: lettura interrotta")

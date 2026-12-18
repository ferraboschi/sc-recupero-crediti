"""Lettura (sola lettura) delle transazioni SumUp per i corrispettivi.

API SumUp (documentazione letta il 18/12/2026):
- `GET /v2.1/merchants/{codice}/transactions/history` con `oldest_time`
  (da, compreso) e `newest_time` (fino a, escluso); la pagina successiva è
  la stringa di query in `links[rel=next].href`;
- il codice esercente, se non è impostato, si chiede a `GET /v0.1/memberships`
  (le voci di tipo «merchant»): con più di un conto non si sceglie a caso.

Nei log e negli errori solo codici: mai la chiave né il testo della risposta.
"""
import logging
from datetime import datetime
from typing import Callable, List, Optional
from urllib.parse import parse_qsl

import httpx

logger = logging.getLogger(__name__)
PAGE_SIZE = 100
MAX_PAGES = 200          # 20.000 transazioni in un mese: oltre, ci si ferma e lo si dice
TIMEOUT = 20


class SumupReadError(RuntimeError):
    pass


class SumupReader:
    def __init__(self, api_key: str, merchant_code: str = "", base_url: str = "https://api.sumup.com",
                 get: Optional[Callable] = None):
        self._key = api_key
        self._code = (merchant_code or "").strip()
        self._base = base_url.rstrip("/")
        self._get = get or httpx.get

    def _call(self, path: str, params) -> dict:
        try:
            resp = self._get(f"{self._base}{path}", params=params,
                             headers={"Authorization": f"Bearer {self._key}"}, timeout=TIMEOUT)
        except Exception as e:
            logger.warning("SumUp: richiesta non riuscita (%s)", type(e).__name__)
            raise SumupReadError(f"SumUp non raggiungibile ({type(e).__name__})") from None
        if resp.status_code in (401, 403):
            raise SumupReadError(f"chiave SumUp rifiutata (HTTP {resp.status_code})")
        if resp.status_code != 200:
            logger.warning("SumUp: risposta HTTP %s", resp.status_code)
            raise SumupReadError(f"errore di SumUp (HTTP {resp.status_code})")
        try:
            data = resp.json()
        except Exception:
            raise SumupReadError("risposta di SumUp non leggibile") from None
        if not isinstance(data, dict):
            raise SumupReadError("risposta di SumUp non leggibile")
        return data

    def merchant_code(self) -> str:
        if self._code:
            return self._code
        data = self._call("/v0.1/memberships", [("limit", "25")])
        items = data.get("items")
        if not isinstance(items, list):
            raise SumupReadError("elenco dei conti SumUp non leggibile")
        codes = []
        for item in items:
            if not isinstance(item, dict) or item.get("type") != "merchant":
                continue
            code = item.get("resource_id") or (item.get("resource") or {}).get("id")
            if isinstance(code, str) and code and code not in codes:
                codes.append(code)
        if len(codes) != 1 or (data.get("total_count") or 0) > len(items):
            raise SumupReadError("la chiave SumUp vede più conti o nessuno: serve SUMUP_MERCHANT_CODE"
                                 if codes else "nessun conto esercente per questa chiave SumUp")
        self._code = codes[0]
        return self._code

    def fetch(self, start: datetime, end: datetime) -> List[dict]:
        """Tutte le transazioni create in [start, end), di ogni stato e tipo:
        chi le conta decide. Senza doppioni (per id)."""
        path = f"/v2.1/merchants/{self.merchant_code()}/transactions/history"
        params = [("oldest_time", start.isoformat()), ("newest_time", end.isoformat()),
                  ("limit", str(PAGE_SIZE)), ("order", "ascending")]
        out: List[dict] = []
        seen = set()
        for _ in range(MAX_PAGES):
            data = self._call(path, params)
            items = data.get("items")
            if not isinstance(items, list):
                raise SumupReadError("elenco delle transazioni SumUp non leggibile")
            for item in items:
                if not isinstance(item, dict):
                    raise SumupReadError("transazione SumUp non leggibile")
                key = item.get("id") or item.get("transaction_code")
                if key in seen:
                    continue
                if key:
                    seen.add(key)
                out.append(item)
            nxt = next((link.get("href") for link in (data.get("links") or [])
                        if isinstance(link, dict) and link.get("rel") == "next"), None)
            if not nxt or not items:
                return out
            query = str(nxt).split("?", 1)[-1]
            following = parse_qsl(query, keep_blank_values=True)
            if not following or following == params:
                raise SumupReadError("paginazione di SumUp non leggibile")
            # La pagina dopo porta il suo riferimento; il «fino a» del mese resta.
            if not any(k == "newest_time" or k == "newest_ref" for k, _ in following):
                following.append(("newest_time", end.isoformat()))
            params = following
        raise SumupReadError("troppe transazioni SumUp nel mese: lettura interrotta")

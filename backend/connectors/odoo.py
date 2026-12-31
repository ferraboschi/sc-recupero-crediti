"""Odoo — collegamento in SOLA LETTURA (API JSON-2 di Odoo 19).

Dal 1° gennaio 2027 le fatture B2B nuove nascono in Odoo (decisione owner
31/12/2026); quelle vecchie restano su FatturaPro finché non si esauriscono.
Questo connettore legge soltanto: ``POST /json/2/<modello>/<metodo>`` con
``Authorization: bearer <chiave>``, argomenti tutti per nome. I metodi ammessi
sono un elenco chiuso di letture: una scrittura non può partire da qui nemmeno
per errore.

La chiave non finisce mai in un log né in un messaggio d'errore: un errore
porta solo lo stato HTTP e il NOME dell'eccezione di Odoo (mai il testo, che
può citare dati di una scheda).

Variabili: ODOO_URL (https://…odoo.com), ODOO_DB (facoltativa, inviata come
X-Odoo-Database), ODOO_API_KEY.
"""
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

from backend.config import config

logger = logging.getLogger(__name__)

READ_METHODS = frozenset({"search_read", "search_count"})
_MODEL_RE = re.compile(r"^[a-z0-9_.]+$")
PAGE_SIZE = 500
# Tetto di righe per una lettura: oltre, la lettura è dichiarata INCOMPLETA
# (mai troncata in silenzio).
MAX_ROWS = 20000


class OdooError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"Odoo {status}: {message}")
        self.status = status


def odoo_configured(cfg=None) -> bool:
    cfg = cfg or config
    url = str(getattr(cfg, "ODOO_URL", "") or "").strip()
    return bool(url.startswith("https://") and str(getattr(cfg, "ODOO_API_KEY", "") or "").strip())


class OdooConnector:
    def __init__(self, timeout: int = 20, cfg=None, client: Optional[httpx.Client] = None):
        cfg = cfg or config
        self.url = str(getattr(cfg, "ODOO_URL", "") or "").strip().rstrip("/")
        self.db = str(getattr(cfg, "ODOO_DB", "") or "").strip()
        self._key = str(getattr(cfg, "ODOO_API_KEY", "") or "").strip()
        self.client = client or httpx.Client(timeout=timeout)

    def _call(self, model: str, method: str, args: Dict[str, Any]) -> Any:
        if method not in READ_METHODS:
            raise OdooError(0, f"metodo {method} non ammesso: il collegamento è in sola lettura")
        if not _MODEL_RE.fullmatch(model or ""):
            raise OdooError(0, "modello non valido")
        if not (self.url.startswith("https://") and self._key):
            raise OdooError(0, "non configurato (ODOO_URL / ODOO_API_KEY)")
        headers = {
            "Authorization": f"bearer {self._key}",
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "User-Agent": "sc-recupero",
        }
        if self.db:
            headers["X-Odoo-Database"] = self.db
        last: Optional[OdooError] = None
        for attempt in (1, 2):
            try:
                response = self.client.post(f"{self.url}/json/2/{model}/{method}", headers=headers, json=args)
            except httpx.HTTPError as exc:
                # Solo il tipo dell'errore di rete: mai l'URL con parametri né header.
                last = OdooError(0, f"rete non raggiungibile ({type(exc).__name__})")
            else:
                if response.status_code < 400:
                    try:
                        return response.json()
                    except ValueError:
                        raise OdooError(response.status_code, "risposta non leggibile")
                name = None
                try:
                    body = response.json()
                    name = body.get("name") if isinstance(body, dict) else None
                except ValueError:
                    pass
                last = OdooError(response.status_code, str(name or "richiesta rifiutata")[:80])
                if response.status_code != 429 and response.status_code < 500:
                    raise last
            if attempt == 1:
                time.sleep(1.5)
        raise last or OdooError(0, "nessuna risposta")

    def search_count(self, model: str, domain: list) -> int:
        value = self._call(model, "search_count", {"domain": domain})
        if not isinstance(value, int) or isinstance(value, bool):
            raise OdooError(0, "conteggio non leggibile")
        return value

    def search_all(self, model: str, domain: list, fields: List[str],
                   context: Optional[dict] = None) -> Tuple[List[dict], bool]:
        """Tutte le righe del dominio, a pagine, in ordine di id. Il secondo
        valore dice se la lettura è COMPLETA: il conteggio di Odoo, chiesto
        dopo l'ultima pagina, deve coincidere con le righe lette (una riga
        nata o sparita a metà lettura la rende incompleta: si ritenta al giro
        dopo, non si deduce nulla)."""
        rows: List[dict] = []
        seen = set()
        offset = 0
        while True:
            args: Dict[str, Any] = {
                "domain": domain, "fields": fields, "order": "id asc",
                "limit": PAGE_SIZE, "offset": offset,
            }
            if context:
                args["context"] = context
            page = self._call(model, "search_read", args)
            if not isinstance(page, list):
                raise OdooError(0, "elenco non leggibile")
            for row in page:
                if isinstance(row, dict) and row.get("id") not in seen:
                    seen.add(row.get("id"))
                    rows.append(row)
            if len(page) < PAGE_SIZE:
                break
            offset += PAGE_SIZE
            if offset >= MAX_ROWS:
                return rows, False
        count_args_domain = domain
        if context:
            total = self._call(model, "search_count", {"domain": count_args_domain, "context": context})
        else:
            total = self._call(model, "search_count", {"domain": count_args_domain})
        return rows, isinstance(total, int) and not isinstance(total, bool) and total == len(rows)

    def close(self):
        try:
            self.client.close()
        except Exception:  # pragma: no cover - chiusura best effort
            pass

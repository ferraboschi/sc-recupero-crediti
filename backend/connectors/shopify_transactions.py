"""Lettura degli INCASSI di un negozio Shopify: ordini con le loro
transazioni (circuito, tipo, esito, data, importo), via Admin GraphQL.

Sola lettura. Serve ai corrispettivi (backend/engine/corrispettivi.py):
lì stanno le regole; qui solo il trasporto. Il token non si scrive mai nei
log."""
import logging
import time
from datetime import date
from typing import Any, Callable, Dict, List, Optional

from backend.connectors.base import BaseConnector

logger = logging.getLogger(__name__)

# 25 ordini × 30 transazioni: sotto il tetto di costo di una singola query di
# Shopify (1.000 punti).
PAGE_SIZE = 25
MAX_PAGES = 1600         # 40.000 ordini: oltre, qualcosa non va e lo si dice
MAX_TRANSACTIONS = 30    # per ordine; un ordine che ne ha di più viene segnalato

QUERY = """
query Incassi($q: String!, $first: Int!, $after: String) {
  orders(first: $first, after: $after, query: $q, sortKey: UPDATED_AT) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id
      name
      test
      tags
      createdAt
      cancelledAt
      displayFinancialStatus
      totalOutstandingSet { shopMoney { amount currencyCode } }
      transactions(first: %d) {
        gateway kind status test processedAt
        amountSet { shopMoney { amount currencyCode } }
      }
    }
  }
}
""" % MAX_TRANSACTIONS


class ShopifyReadError(Exception):
    """Il negozio non ha risposto in modo utilizzabile: il chiamante NON deve
    trattare la lettura come «nessun incasso»."""


class ShopifyTransactionsReader(BaseConnector):
    def __init__(self, store_url: str, token: Callable[[], str], api_version: str):
        if not store_url:
            raise ShopifyReadError("negozio non configurato")
        super().__init__(base_url=f"{store_url.rstrip('/')}/admin/api/{api_version}", timeout=30, max_retries=3)
        self._token = token

    def fetch_orders_updated_since(self, since: date) -> List[Dict[str, Any]]:
        """Tutti gli ordini aggiornati da `since` in poi, con le transazioni.
        Lettura intera o errore: mai un elenco a metà."""
        # Per id: un ordine aggiornato MENTRE si legge torna in una pagina
        # successiva (l'elenco è ordinato per data di aggiornamento). Vale
        # l'ultima copia: contarlo due volte raddoppierebbe l'incasso.
        orders: Dict[str, Dict[str, Any]] = {}
        cursor: Optional[str] = None
        for _page in range(MAX_PAGES):
            data = self._query({"q": f"updated_at:>={since.isoformat()}", "first": PAGE_SIZE, "after": cursor})
            block = ((data.get("data") or {}).get("orders")) or None
            if block is None:
                raise ShopifyReadError("risposta senza ordini")
            for node in block.get("nodes") or []:
                key = node.get("id")
                if not key:
                    raise ShopifyReadError("ordine senza identificativo")
                orders[key] = node
            info = block.get("pageInfo") or {}
            if not info.get("hasNextPage"):
                return list(orders.values())
            cursor = info.get("endCursor")
            if not cursor:
                raise ShopifyReadError("paginazione interrotta")
        raise ShopifyReadError("troppi ordini da leggere")

    def _query(self, variables: dict) -> dict:
        for attempt in range(1, 5):
            try:
                data = self.post(
                    "graphql.json",
                    headers={"X-Shopify-Access-Token": self._token(), "Content-Type": "application/json"},
                    json_data={"query": QUERY, "variables": variables},
                )
            except Exception as e:
                raise ShopifyReadError(f"richiesta non riuscita ({type(e).__name__})") from None
            errors = data.get("errors") if isinstance(data, dict) else None
            if not errors:
                if not isinstance(data, dict):
                    raise ShopifyReadError("risposta non leggibile")
                return data
            codes = {((e.get("extensions") or {}).get("code") or "") for e in errors if isinstance(e, dict)}
            if "THROTTLED" in codes and attempt < 4:
                time.sleep(2 * attempt)
                continue
            # Solo i codici: il testo dell'errore può citare dati del negozio.
            raise ShopifyReadError("errore del negozio: " + (", ".join(sorted(c for c in codes if c)) or "sconosciuto"))
        raise ShopifyReadError("negozio occupato")

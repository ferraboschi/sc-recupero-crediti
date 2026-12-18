"""Token di accesso per un'app Shopify creata nel Dev Dashboard: si ottiene
scambiando client id e segreto (client_credentials) e dura circa 24 ore.
Serve al negozio SSA dei corrispettivi; il negozio Sake Company usa da sempre
backend/shopify_token.py, che non si tocca.

Nei log e negli errori solo codici: mai il segreto, il token o la risposta.
"""
import logging
import threading
import time
from typing import Callable, Dict, Tuple

import httpx

logger = logging.getLogger(__name__)
_lock = threading.Lock()
_cache: Dict[Tuple[str, str], Tuple[str, float]] = {}
MARGIN = 300          # si rinnova 5 minuti prima della scadenza


class AppTokenError(RuntimeError):
    pass


def invalidate(store_url: str, client_id: str) -> None:
    """Dimentica il token in memoria: al prossimo uso se ne chiede uno nuovo
    (serve quando il negozio lo rifiuta: app reinstallata, segreto cambiato)."""
    with _lock:
        _cache.pop((store_url.rstrip("/"), client_id), None)


def app_token(store_url: str, client_id: str, client_secret: str, *, post=None, now: Callable[[], float] = time.time) -> str:
    key = (store_url.rstrip("/"), client_id)
    with _lock:
        cached = _cache.get(key)
        if cached and now() < cached[1] - MARGIN:
            return cached[0]
        try:
            resp = (post or httpx.post)(
                f"{key[0]}/admin/oauth/access_token",
                json={"client_id": client_id, "client_secret": client_secret, "grant_type": "client_credentials"},
                timeout=15,
            )
        except Exception as e:
            logger.warning("Token Shopify del negozio dei corsi: richiesta non riuscita (%s)", type(e).__name__)
            raise AppTokenError(f"accesso al negozio non riuscito ({type(e).__name__})") from None
        if resp.status_code != 200:
            logger.warning("Token Shopify del negozio dei corsi: rifiutato (HTTP %s)", resp.status_code)
            raise AppTokenError(f"accesso al negozio rifiutato (HTTP {resp.status_code})")
        try:
            data = resp.json()
            token = data["access_token"]
            expires_in = float(data.get("expires_in", 86400))
        except Exception:
            raise AppTokenError("risposta del negozio non leggibile") from None
        if not isinstance(token, str) or not token:
            raise AppTokenError("risposta del negozio senza token")
        _cache[key] = (token, now() + expires_in)
        logger.info("Token Shopify rinnovato per il negozio dei corsi (scade tra %ds)", int(expires_in))
        return token

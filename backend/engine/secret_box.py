"""Segreti nel database, cifrati con una chiave derivata da JWT_SECRET: chi
legge il database non può usarli. ``purpose`` separa gli usi: un testo cifrato per uno non si apre con l'altro."""
import base64
import hashlib
import logging
import os
from typing import Optional

logger = logging.getLogger(__name__)


def _cipher(purpose: str):
    from cryptography.fernet import Fernet
    key = hashlib.sha256(f"{purpose}:".encode() + os.environ["JWT_SECRET"].encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def seal(purpose: str, text: str) -> str:
    return _cipher(purpose).encrypt(text.encode()).decode()


def unseal(purpose: str, token: Optional[str]) -> Optional[str]:
    """None se manca o se la chiave del server è cambiata: si reinserisce."""
    if not token:
        return None
    try:
        return _cipher(purpose).decrypt(token.encode()).decode()
    except Exception:
        logger.warning("Dati cifrati (%s) non leggibili: vanno reinseriti", purpose)
        return None

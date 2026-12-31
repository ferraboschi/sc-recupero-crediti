"""«Non pagata» per una fattura di Odoo vale solo se Odoo è stato riletto.

Un'email automatica afferma che la fattura è aperta. Per FatturaPro lo
garantisce il controllo sull'ultimo sync (``followup_email.sync_gate``) e il
segno «forse pagata». Per una fattura di Odoo la garanzia è questa: l'ULTIMA
lettura di Odoo dev'essere riuscita, completa e recente (le stesse ore del
secondo avviso, ``REMINDER_FOLLOWUP_MAX_SYNC_AGE_HOURS``). Altrimenti la
fattura resta fuori dall'email di oggi, col suo motivo, e rientra da sola al
primo giro buono. Nel dubbio non si scrive al cliente.
"""
import time
from datetime import datetime, timezone
from typing import Optional

from backend.config import config
from backend.database import Invoice, SyncState

STATE_KEY = "invoices_odoo"
_MEMO_KEY = "odoo_read_ok"
_MEMO_SECONDS = 5


def _max_hours(cfg=None) -> int:
    try:
        return min(48, max(1, int(str(getattr(cfg or config, "REMINDER_FOLLOWUP_MAX_SYNC_AGE_HOURS", "3")).strip())))
    except (TypeError, ValueError):
        return 3


def odoo_read_status(session, now_utc: Optional[datetime] = None, cfg=None) -> dict:
    """Lo stato dell'ultima lettura di Odoo: ``ok`` solo se riuscita, completa
    e recente."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is not None:
        now = now.astimezone(timezone.utc).replace(tzinfo=None)
    out = {"ok": False, "last_sync": None, "age_minutes": None, "detail": None, "max_age_hours": _max_hours(cfg)}
    row = session.query(SyncState).filter(SyncState.key == STATE_KEY).first()
    if row is None or row.last_sync is None:
        out["detail"] = "nessuna lettura di Odoo registrata"
        return out
    result = row.result if isinstance(row.result, dict) else {}
    age = int((now - row.last_sync).total_seconds() // 60)
    out["last_sync"], out["age_minutes"] = row.last_sync.isoformat(), age
    if not result.get("success"):
        out["detail"] = "l'ultima lettura di Odoo non è riuscita"
    elif result.get("partial"):
        out["detail"] = "l'ultima lettura di Odoo è incompleta"
    elif age > out["max_age_hours"] * 60:
        out["detail"] = f"l'ultima lettura di Odoo riuscita è di {age // 60} ore fa (massimo {out['max_age_hours']})"
    elif age < -5:
        out["detail"] = "l'orario dell'ultima lettura di Odoo non è plausibile"
    else:
        out["ok"] = True
    return out


def odoo_unverified(invoice, now_utc: Optional[datetime] = None, cfg=None) -> bool:
    """Vero per una fattura di Odoo il cui stato non è stato riletto da poco.
    Sempre falso per le altre fonti. Senza sessione non si può sapere: vero."""
    if (getattr(invoice, "source_platform", None) or "") != "odoo":
        return False
    from sqlalchemy.orm import object_session
    session = object_session(invoice) if isinstance(invoice, Invoice) else None
    if session is None:
        return True
    if now_utc is not None or cfg is not None:
        return not odoo_read_status(session, now_utc, cfg)["ok"]
    # Una lettura al più ogni pochi secondi per sessione: gli elenchi chiamano
    # questa funzione per ogni fattura.
    memo = session.info.get(_MEMO_KEY)
    tick = time.monotonic()
    if memo is None or tick - memo[0] > _MEMO_SECONDS:
        memo = (tick, odoo_read_status(session)["ok"])
        session.info[_MEMO_KEY] = memo
    return not memo[1]


def odoo_unconfirmed(invoice) -> bool:
    """Fattura di Odoo che all'ultima lettura NON era più confermata (bozza,
    annullata o non più esistente) e aspetta la seconda lettura: non è un
    credito certo, non si chiede e non si somma. Per FatturaPro lo stesso
    contatore significa altro («forse pagata») e resta alle sue regole."""
    return ((getattr(invoice, "source_platform", None) or "") == "odoo"
            and (getattr(invoice, "missing_streak", None) or 0) > 0)

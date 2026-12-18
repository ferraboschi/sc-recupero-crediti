"""API dei corrispettivi mensili: prospetto a video, file Excel, invio.
Le regole stanno in backend/engine/corrispettivi.py; qui solo trasporto."""
import logging
from io import BytesIO

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from backend.config import config
from backend.database import SyncState, get_session
from backend.engine import corrispettivi as corr
from backend.engine.format import italian_today

logger = logging.getLogger(__name__)
router = APIRouter()
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _report(month: str) -> dict:
    try:
        return corr.generate(month)
    except corr.BadMonth as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error("Corrispettivi: prospetto non riuscito (%s)", type(e).__name__, exc_info=True)
        raise HTTPException(status_code=502, detail="Prospetto non riuscito, riprova.")


@router.get("/status")
def status(session: Session = Depends(get_session)):
    """Cosa è collegato e come è impostato l'invio automatico."""
    row = session.query(SyncState).filter(SyncState.key == corr.SENT_KEY).first()
    sent = list((row.result or {}).get("months") or []) if row is not None and isinstance(row.result, dict) else []
    stores = corr._store_settings(config)
    return {
        "default_month": corr.previous_month(italian_today()),
        "stores": {name: bool(settings) for name, settings in stores.items()},
        "email": {
            "enabled": bool(config.CORRISPETTIVI_EMAIL_ENABLED and config.RESEND_API_KEY),
            "day": config.CORRISPETTIVI_EMAIL_DAY,
            "to": corr.recipients(config),
            "sent_months": sent[-12:],
        },
    }


@router.get("")
def get_report(month: str = Query(..., description="AAAA-MM")):
    return _report(month)


@router.get("/export")
def export(month: str = Query(..., description="AAAA-MM")):
    report = _report(month)
    name = corr.filename(report)
    return StreamingResponse(BytesIO(corr.to_xlsx(report)), media_type=XLSX,
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})

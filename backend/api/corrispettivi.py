"""API dei corrispettivi mensili: prospetto a video, file Excel, invio.
Le regole stanno in backend/engine/corrispettivi.py; qui solo trasporto."""
import logging
from io import BytesIO

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from backend.config import config
from backend.database import SyncState, get_session
from backend.engine import corrispettivi as corr
from backend.engine import corrispettivi_flatpay as flatpay
from backend.engine.format import italian_today

logger = logging.getLogger(__name__)
router = APIRouter()
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _report(month: str, session: Session) -> dict:
    try:
        return corr.generate(month, uploads=corr.load_uploads(session, month))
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
        "sumup": bool(config.SUMUP_API_KEY),
        "flatpay_auto": bool(config.FLATPAY_USERNAME and config.FLATPAY_PASSWORD),
        "email": {
            "enabled": bool(config.CORRISPETTIVI_EMAIL_ENABLED and config.RESEND_API_KEY),
            "day": config.CORRISPETTIVI_EMAIL_DAY,
            "to": corr.recipients(config),
            "sent_months": sent[-12:],
        },
    }


@router.get("")
def get_report(month: str = Query(..., description="AAAA-MM"), session: Session = Depends(get_session)):
    return _report(month, session)


@router.get("/export")
def export(month: str = Query(..., description="AAAA-MM"), session: Session = Depends(get_session)):
    report = _report(month, session)
    name = corr.filename(report)
    return StreamingResponse(BytesIO(corr.to_xlsx(report)), media_type=XLSX,
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.post("/flatpay")
def upload_flatpay(month: str = Query(..., description="AAAA-MM"), file: UploadFile = File(...),
                   session: Session = Depends(get_session)):
    """Carica il «Report transazioni» di Flatpay del mese: compila la colonna
    Flatpay. Ricaricare lo stesso mese sostituisce il file precedente."""
    try:
        year, month_n = corr.parse_month(month)
    except corr.BadMonth as e:
        raise HTTPException(status_code=400, detail=str(e))
    data = file.file.read(flatpay.MAX_BYTES + 1)
    try:
        parsed = flatpay.parse_report(data, year, month_n, terminals=config.FLATPAY_TERMINALS,
                                      filename=file.filename or "")
    except flatpay.FlatpayFileError as e:
        raise HTTPException(status_code=422, detail=str(e))
    try:
        stored = flatpay.save_upload(session, f"{year:04d}-{month_n:02d}", parsed, filename=file.filename or "")
    except Exception as e:
        session.rollback()
        logger.error("Corrispettivi: file Flatpay non salvato (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Salvataggio non riuscito, riprova.")
    out = {k: stored[k] for k in ("counted", "refused", "total", "notes", "uploaded_at")}
    out["review"] = len(stored["review"])
    return out

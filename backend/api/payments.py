"""Pagamenti online, lato operatori: conto Revolut, link per i testi copiati,
pagamenti arrivati e incassi da registrare su FatturaPro (engine/online_payments.py)."""
import logging
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.api.auth import verify_token
from backend.config import config
from backend.connectors.revolut import RevolutError
from backend.database import Customer, OnlineReceipt, PaymentOrder, get_session
from backend.engine import online_payments as pay
from backend.engine.format import invoice_label

logger = logging.getLogger(__name__)
router = APIRouter()


class KeyBody(BaseModel):
    api_key: str = Field(..., min_length=10, max_length=400)


class SettingsBody(BaseModel):
    links_on: Optional[bool] = None
    emails_on: Optional[bool] = None
    public_key: Optional[str] = Field(None, max_length=400)      # "" la toglie


class LinkBody(BaseModel):
    customer_id: int
    invoice_ids: List[int] = Field(..., min_length=1, max_length=200)
    channel: str = "whatsapp"


class ResolveBody(BaseModel):
    how: str


def _iso(moment) -> Optional[str]:
    return moment.isoformat() + "Z" if moment else None


def _trial(acc) -> Optional[dict]:
    t = acc.trial if acc else None
    return t and {
        "url": pay.page_url(t["code"]) if t["state"] == "pending" and t.get("code") else None, "state": t["state"], "by": t.get("by"), "started_at": t.get("started_at"),
        "completed_at": t.get("completed_at"), "method": t.get("method"), "noticed": bool(t.get("noticed")),
        "amount": pay.euros(pay.TRIAL_CENTS), "fee": pay.euros(t["fee_cents"]) if t.get("fee_cents") else None,
    }


def _status(session: Session) -> dict:
    acc = pay.account(session)
    return {
        "configured": bool(acc and acc.api_key_enc),
        "ready": pay.ready(session),
        "links_on": pay.links_enabled(session),
        "emails_on": pay.emails_enabled(session),
        "bank_first": bool(pay.bank_key(session)),
        "status": acc.status if acc else None,
        "message": acc.message if acc else None,
        "connected_by": acc.connected_by if acc else None,
        "connected_at": _iso(acc.connected_at) if acc else None,
        "last_ok_at": _iso(acc.last_ok_at) if acc else None,
        "address": config.PAYMENT_LINK_URL or None,
        "trial": _trial(acc),
        "registrations": pay.summary(session),
    }


def _problem(e: Exception):
    status = e.status if isinstance(e, pay.PaymentProblem) else 400 if getattr(e, "kind", "") == "chiave" else 502
    raise HTTPException(status_code=status, detail=str(e))


@router.get("/status")
def status(session: Session = Depends(get_session)):
    return _status(session)


@router.post("/connect")
def connect(body: KeyBody, user: str = Depends(verify_token), session: Session = Depends(get_session)):
    try:
        pay.connect(session, body.api_key.strip(), user)
    except (RevolutError, pay.PaymentProblem) as e:
        session.rollback()
        _problem(e)
    return _status(session)


@router.post("/disconnect")
def disconnect(user: str = Depends(verify_token), session: Session = Depends(get_session)):
    try:
        pay.disconnect(session, user)
    except pay.PaymentProblem as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    return _status(session)


@router.put("/settings")
def settings(body: SettingsBody, user: str = Depends(verify_token), session: Session = Depends(get_session)):
    acc = pay.account(session)
    if acc is None:
        raise HTTPException(status_code=409, detail="Collega prima Revolut")
    if body.public_key is not None:
        try:
            pay.set_bank_key(session, body.public_key.strip(), user)
        except pay.PaymentProblem as e:
            _problem(e)
    pay.change_settings(session, acc, body.links_on, body.emails_on, user)
    return _status(session)


def _run_trial(session: Session, step) -> dict:
    try:
        step()
    except (pay.PaymentProblem, RevolutError) as e:
        session.rollback()
        if isinstance(e, RevolutError):
            pay.note_health(session, e)
            session.commit()
        _problem(e)
    return _status(session)


@router.post("/trial")
def trial(user: str = Depends(verify_token), session: Session = Depends(get_session)):
    """La prova da 1 €: la paga l'operatore, nessun cliente e nessuna fattura."""
    return _run_trial(session, lambda: pay.start_trial(session, user))


@router.post("/trial/check")
def trial_check(user: str = Depends(verify_token), session: Session = Depends(get_session)):
    return _run_trial(session, lambda: pay.check_trial(session))


@router.post("/links")
def make_link(body: LinkBody, user: str = Depends(verify_token), session: Session = Depends(get_session)):
    """Il link per il testo che si sta per copiare. Spento o niente da pagare:
    il testo resta con il solo IBAN."""
    if body.channel not in ("whatsapp", "email"):
        raise HTTPException(status_code=400, detail="Canale non valido")
    if not pay.links_enabled(session):
        return {"enabled": False, "url": None, "code": None}
    customer = session.query(Customer).filter(Customer.id == body.customer_id).with_for_update().first()
    if customer is None:
        raise HTTPException(status_code=404, detail="Cliente non trovato")
    try:
        link = pay.link_for(session, customer, body.invoice_ids, body.channel, user)
    except pay.PaymentProblem as e:
        _problem(e)
    session.commit()
    return {"enabled": True, "url": pay.link_url(link), "code": link.code}


def _order_payload(session: Session, order: PaymentOrder, name: Optional[str]) -> dict:
    rows = session.query(OnlineReceipt).filter_by(order_id=order.id).order_by(OnlineReceipt.id).all()
    return {
        "id": order.id, "customer_id": order.customer_id, "customer": name,
        "amount": pay.euros(order.amount_cents), "fee": pay.euros(order.fee_cents) if order.fee_cents else None,
        "state": order.state, "method": order.method,
        "created_at": _iso(order.created_at), "completed_at": _iso(order.completed_at),
        "invoices": [{"id": e["id"], "number": invoice_label(e["number"]), "amount": pay.euros(e["cents"])} for e in order.invoices],
        "registrations": [{
            "id": r.id, "invoice_id": r.invoice_id, "invoice_number": invoice_label(r.invoice_number), "amount": pay.euros(r.amount_cents),
            "status": r.status, "message": r.message, "done_at": _iso(r.done_at),
            "already_covered": r.status in (pay.TO_REGISTER, pay.TO_CHECK) and pay.already_covered(session, r),
        } for r in rows],
    }


@router.get("/orders")
def orders(customer_id: Optional[int] = None, limit: int = 50, session: Session = Depends(get_session)):
    """Pagamenti arrivati o in corso di conferma, dal più recente. Per un
    cliente anche i suoi ultimi link, con le aperture."""
    q = session.query(PaymentOrder, Customer.ragione_sociale).join(Customer, Customer.id == PaymentOrder.customer_id).filter(
        PaymentOrder.state.in_(pay.IN_PROGRESS + ("completed",)))
    if customer_id is not None:
        q = q.filter(PaymentOrder.customer_id == customer_id)
    rows = q.order_by(PaymentOrder.id.desc()).limit(max(1, min(limit, 200))).all()
    out = {"orders": [_order_payload(session, o, name) for o, name in rows], "summary": pay.summary(session)}
    if customer_id is not None:
        out["links"] = [{
            "created_at": _iso(ln.created_at), "channel": ln.channel, "invoices": len(ln.invoice_ids or []),
            "opens": ln.opens or 0, "last_opened_at": _iso(ln.last_opened_at),
        } for ln in pay.last_links(session, customer_id)]
    return out


@router.post("/registrations/{registration_id}/resolve")
def resolve(registration_id: int, body: ResolveBody, user: str = Depends(verify_token), session: Session = Depends(get_session)):
    """«L'ho registrata io» (a_mano) o «Ho rimborsato» (rilascia)."""
    try:
        r = pay.resolve(session, registration_id, body.how, user)
    except pay.PaymentProblem as e:
        _problem(e)
    return {"status": r.status, "message": r.message}

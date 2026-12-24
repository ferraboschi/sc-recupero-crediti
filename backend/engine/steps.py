"""Il PROSSIMO PASSO sulle fatture scelte.

Il caso più frequente: si sollecitano 2-4 fatture (di solito le più vecchie)
e nello stesso momento si decide cosa fare dopo e in che giorno, SOLO su
quelle. Il passo è un todo della pratica (RecoveryAction non completata) che
porta con sé le sue fatture in `invoice_ids`: così un cliente può avere più
passi insieme, uno per gruppo di fatture, e il calendario sa dire cosa è
stato fatto e cosa ci si aspetta.

Un todo senza fatture (`invoice_ids` nullo) è storico: valeva per tutto il
cliente e continua a valere così.
"""
import re
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from backend.config import config
from backend.database import (
    ActivityLog, Customer, Invoice, RecoveryAction, RecoveryActionInvoice, RecoveryCase, SyncState,
)
from backend.engine.cases import CHANNEL_LABELS, CONTACT_TYPES, is_overdue_unpaid
from backend.engine.online_payments import paid_online
from backend.engine.overdue import is_in_incasso

logger = logging.getLogger(__name__)

# Cosa può essere il passo successivo, con le parole dell'operatore.
STEP_KINDS = ("sollecito", "telefonata", "avvocato")
STEP_TYPES = CONTACT_TYPES + ("lawyer",)
MAX_DAYS_AHEAD = 365
SETTLED = ("paid", "void")

ORDINALS = {1: "Primo", 2: "Secondo", 3: "Terzo", 4: "Quarto", 5: "Quinto"}
TITLES = {
    "lawyer": "Passaggio all'avvocato", "wait": "Attesa: verificare", "archive": "Pratica archiviata",
    "note": "Nota", "reminder": "Promemoria prima della scadenza",
}
AUTO_PREFIX = "Auto-pianificata dopo il"
LAWYER_FOLLOWUP = "Auto-pianificata: follow-up avvocato"
CHOSEN_NOTE = "Passo scelto dall'operatore"
_MENTIONED_RE = re.compile(r"\. Segnalate anche ([^.|]+)")
_FREE_NOTE_RE = re.compile(r"(?:^|\. )Nota: (.+)$", re.S)


class StepError(Exception):
    """Passo non pianificabile: il messaggio è già in parole per l'operatore."""


def italian_day(dt: Optional[datetime]) -> Optional[date]:
    """Giorno di calendario italiano di un timestamp salvato in UTC naive."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(config.TIMEZONE)).date()


def today_italy() -> date:
    return datetime.now(ZoneInfo(config.TIMEZONE)).date()


def parse_step(kind: str, day: str):
    """(tipo, data) validati; StepError con il motivo se non vanno bene."""
    if kind not in STEP_KINDS:
        raise StepError(f"Passo successivo non valido: {kind}")
    try:
        when = date.fromisoformat(day)
    except (TypeError, ValueError):
        raise StepError("Scegli il giorno del passo successivo")
    today = today_italy()
    if when <= today:
        raise StepError("Il passo successivo va in un giorno dopo oggi")
    if when > today + timedelta(days=MAX_DAYS_AHEAD):
        raise StepError("Il passo successivo è oltre un anno: scegli un giorno più vicino")
    return kind, when


def mentioned_text(overdue: int, upcoming: int) -> str:
    parts = []
    if overdue:
        parts.append(f"{overdue} {'scaduta' if overdue == 1 else 'scadute'}")
    if upcoming:
        parts.append(f"{upcoming} in scadenza")
    return " e ".join(parts)


def _pending(session: Session, case_id: int, types: Iterable[str]) -> List[RecoveryAction]:
    return session.query(RecoveryAction).filter(
        RecoveryAction.case_id == case_id,
        RecoveryAction.action_type.in_(tuple(types)),
        RecoveryAction.completed_at.is_(None),
        RecoveryAction.cancelled.isnot(True),
    ).order_by(RecoveryAction.id.asc()).all()


def release_invoices(session: Session, customer: Customer, case: RecoveryCase, invoice_ids: Iterable[int],
                     reason: str, types: Iterable[str] = STEP_TYPES,
                     whole_types: Iterable[str] = CONTACT_TYPES, keep_id: Optional[int] = None) -> Dict[str, Any]:
    """Toglie `invoice_ids` dai passi pendenti: quelle fatture ora seguono un
    altro passo. Un passo che resta senza fatture da lavorare si annulla, gli
    altri continuano sulle loro. I todo storici «tutto il cliente» dei tipi
    `whole_types` si annullano; quello legale solo se le fatture lo coprono
    per intero. Ritorna cosa è cambiato, per poterlo annullare.
    """
    wanted = set(invoice_ids)
    settled = {inv.id for inv in customer.invoices if is_settled(inv)}
    overdue = {inv.id for inv in customer.invoices if is_overdue_unpaid(inv)}
    out: Dict[str, Any] = {"cancelled": [], "trimmed": {}}
    for todo in _pending(session, case.id, types):
        if todo.id == keep_id:
            continue
        ids = list(todo.invoice_ids or [])
        if not ids:
            if todo.action_type not in whole_types and not (overdue and overdue <= wanted):
                continue
            rest: List[int] = []
        else:
            if not wanted.intersection(ids):
                continue
            rest = [i for i in ids if i not in wanted and i not in settled]
        if rest:
            out["trimmed"][str(todo.id)] = [i for i in ids if i in wanted]
            todo.invoice_ids = [i for i in ids if i not in wanted]
        else:
            todo.cancelled = True
            todo.cancelled_reason = reason
            out["cancelled"].append(todo.id)
    return out


def restore_released(session: Session, logs: List[Dict[str, Any]], reason: str, skip: Iterable[int] = ()) -> int:
    """Annulla `release_invoices`: i passi tornano com'erano. `skip`: i passi
    nati dall'azione che si sta annullando, che non devono tornare."""
    skip = set(skip)
    restored = set()
    for todo in session.query(RecoveryAction).filter(RecoveryAction.cancelled_reason == reason).all():
        if todo.id not in skip:
            todo.cancelled = False
            todo.cancelled_reason = None
            restored.add(todo.id)
    for log in logs:
        for todo_id, ids in ((log.get("released") or {}).get("trimmed") or {}).items():
            todo = session.get(RecoveryAction, int(todo_id))
            if todo is None or todo.id in skip or todo.completed_at is not None or todo.cancelled:
                continue
            todo.invoice_ids = sorted(set(todo.invoice_ids or []) | set(ids))
            restored.add(todo.id)
    return len(restored)


def plan_step(session: Session, customer: Customer, case: RecoveryCase, invoice_ids: Iterable[int],
              kind: str, when: date, note: Optional[str] = None) -> RecoveryAction:
    """Mette in calendario il passo `kind` del giorno `when` su queste fatture."""
    from backend.engine.action_invoices import per_invoice_sollecito_stats
    ids = sorted(set(invoice_ids))
    if kind == "avvocato":
        action_type = "lawyer"
    else:
        stats = per_invoice_sollecito_stats(session, ids)
        done = min((stats.get(i, {}).get("count", 0) for i in ids), default=0) + (case.inherited_contacts or 0)
        action_type = "second_contact" if done else "first_contact"
    text = (note or "").strip()[:1000]
    todo = RecoveryAction(
        customer_id=customer.id, case_id=case.id, action_type=action_type, scheduled_date=when,
        channel="phone" if kind == "telefonata" else None, invoice_ids=ids,
        notes=f"{CHOSEN_NOTE}. Nota: {text}" if text else CHOSEN_NOTE,
    )
    session.add(todo)
    session.flush()
    return todo


def refresh_next_action(session: Session, customer: Customer, case_id: Optional[int]) -> None:
    """La prossima azione del cliente è il primo passo pendente della pratica."""
    if case_id is None:
        return
    first = session.query(RecoveryAction).filter(
        RecoveryAction.case_id == case_id,
        RecoveryAction.completed_at.is_(None),
        RecoveryAction.cancelled.isnot(True),
        RecoveryAction.scheduled_date.isnot(None),
    ).order_by(RecoveryAction.scheduled_date.asc(), RecoveryAction.id.asc()).first()
    customer.next_action_date = first.scheduled_date if first else None
    customer.next_action_type = first.action_type if first else None


def is_settled(inv: Invoice) -> bool:
    """Non c'è più nulla da chiedere: saldata, o pagata dal link (i soldi sono
    già arrivati, manca solo la registrazione su FatturaPro)."""
    return inv.status in SETTLED or (is_in_incasso(inv) and paid_online(inv))


def settle_steps(session: Session, customer: Customer) -> int:
    """Chiude da soli i passi le cui fatture sono state TUTTE saldate. Se ne
    è stata pagata una parte il passo resta, solo per le altre."""
    todos = session.query(RecoveryAction).filter(
        RecoveryAction.customer_id == customer.id,
        RecoveryAction.action_type.in_(STEP_TYPES),
        RecoveryAction.completed_at.is_(None),
        RecoveryAction.cancelled.isnot(True),
    ).all()
    if not todos:
        return 0
    settled = {inv.id for inv in customer.invoices if is_settled(inv)}
    closed = 0
    for todo in todos:
        ids = list(todo.invoice_ids or [])
        if ids and all(i in settled for i in ids):
            todo.cancelled = True
            todo.cancelled_reason = "invoices_paid"
            extra = "chiuso da solo: fatture saldate"
            todo.notes = f"{todo.notes} | {extra}" if todo.notes else extra
            session.flush()
            refresh_next_action(session, customer, todo.case_id)
            closed += 1
    return closed


# ── Lettura per scheda cliente e calendario ─────────────────────────

def _free_note(notes: Optional[str]) -> Optional[str]:
    """La parte scritta dall'operatore, senza le frasi automatiche."""
    if not notes:
        return None
    m = _FREE_NOTE_RE.search(notes)
    if m:
        return m.group(1).strip() or None
    if notes.startswith((AUTO_PREFIX, "Auto-pianificata:", CHOSEN_NOTE, "Sollecito n. ")):
        return None
    return notes


def _done_title(a: RecoveryAction) -> str:
    if a.action_type in CONTACT_TYPES:
        label = CHANNEL_LABELS.get(a.channel or "")
        if label == "Telefono":
            return "Telefonata"
        return label or ("Primo contatto" if a.action_type == "first_contact" else "Contatto")
    if a.action_type == "lawyer":
        return "Consegna all'avvocato"
    return TITLES.get(a.action_type, a.action_type)


def _contact_info(a: RecoveryAction) -> Dict[str, Any]:
    m = _MENTIONED_RE.search(a.notes or "")
    day = italian_day(a.completed_at)
    return {
        "id": a.id, "date": day.isoformat() if day else None, "title": _done_title(a), "channel": a.channel,
        "mentioned": m.group(1).strip() if m else None, "note": _free_note(a.notes),
    }


def describe_actions(session: Session, actions: List[RecoveryAction]) -> Dict[int, Dict[str, Any]]:
    """{id azione: cosa è, su quali fatture, cosa era stato fatto prima}.

    Numero di query costante, qualunque sia il numero di azioni.
    """
    from backend.engine.action_invoices import per_invoice_sollecito_stats
    if not actions:
        return {}
    todos = [a for a in actions if a.completed_at is None and a.action_type in STEP_TYPES]
    all_ids = sorted({i for a in actions for i in (a.invoice_ids or [])})
    invoices = {
        inv.id: inv for inv in session.query(Invoice).filter(Invoice.id.in_(all_ids)).all()
    } if all_ids else {}
    todo_ids = sorted({i for a in todos for i in (a.invoice_ids or [])})
    stats = per_invoice_sollecito_stats(session, todo_ids) if todo_ids else {}
    case_ids = sorted({a.case_id for a in todos if a.case_id})
    inherited = dict(session.query(RecoveryCase.id, RecoveryCase.inherited_contacts)
                     .filter(RecoveryCase.id.in_(case_ids)).all()) if case_ids else {}
    last_on: Dict[int, RecoveryAction] = {}
    if todo_ids:
        rows = (
            session.query(RecoveryActionInvoice.invoice_id, RecoveryAction)
            .join(RecoveryAction, RecoveryAction.id == RecoveryActionInvoice.action_id)
            .filter(
                RecoveryActionInvoice.invoice_id.in_(todo_ids),
                RecoveryAction.action_type.in_(STEP_TYPES),
                RecoveryAction.completed_at.isnot(None),
                RecoveryAction.cancelled.isnot(True),
            ).order_by(RecoveryAction.completed_at.asc(), RecoveryAction.id.asc()).all()
        )
        for inv_id, a in rows:
            last_on[inv_id] = a
    last_of_case: Dict[int, RecoveryAction] = {}
    if any(not a.invoice_ids for a in todos) and case_ids:
        for a in session.query(RecoveryAction).filter(
            RecoveryAction.case_id.in_(case_ids),
            RecoveryAction.action_type.in_(STEP_TYPES),
            RecoveryAction.completed_at.isnot(None),
            RecoveryAction.cancelled.isnot(True),
        ).order_by(RecoveryAction.completed_at.asc(), RecoveryAction.id.asc()).all():
            last_of_case[a.case_id] = a

    out: Dict[int, Dict[str, Any]] = {}
    for a in actions:
        ids = list(a.invoice_ids or [])
        cited = [invoices[i] for i in ids if i in invoices]
        done = a.completed_at is not None
        info: Dict[str, Any] = {
            "kind": "done" if done else "todo",
            "whole_customer": a.action_type in STEP_TYPES and not ids,
            "invoices": [{
                "id": inv.id, "invoice_number": inv.invoice_number, "amount_due": float(inv.amount_due or 0),
                "due_date": inv.due_date.isoformat() if inv.due_date else None, "status": inv.status,
            } for inv in sorted(cited, key=lambda i: (i.due_date or date.max, i.id))
                if done or a.action_type == "reminder" or not is_settled(inv)],
            "paid_count": 0 if done else sum(1 for inv in cited if inv.status != "void" and is_settled(inv)),
            "mentioned": None, "origin": None, "note": _free_note(a.notes),
        }
        if done:
            info["title"] = _done_title(a)
            info["mentioned"] = _contact_info(a)["mentioned"]
        elif a.action_type in CONTACT_TYPES:
            if a.channel == "phone":
                info["title"] = "Telefonata"
            else:
                live = [i for i in ids if i in invoices and not is_settled(invoices[i])] or ids
                n = (min(stats.get(i, {}).get("count", 0) for i in live) + (inherited.get(a.case_id) or 0) + 1
                     if live else (1 if a.action_type == "first_contact" else 2))
                info["title"] = f"{ORDINALS.get(n, 'Nuovo')} sollecito"
        elif a.action_type == "lawyer" and (a.notes or "").startswith(LAWYER_FOLLOWUP):
            info["title"] = "Sentire l'avvocato"
        else:
            info["title"] = TITLES.get(a.action_type, a.action_type)
        if not done and a.action_type in STEP_TYPES:
            before = [last_on[i] for i in ids if i in last_on]
            origin = max(before, key=lambda x: (x.completed_at, x.id)) if before else (
                None if ids else last_of_case.get(a.case_id))
            info["origin"] = _contact_info(origin) if origin is not None else None
        out[a.id] = info
    return out


def customer_steps(session: Session, customer: Customer) -> List[Dict[str, Any]]:
    """I passi pendenti di un cliente, dal più vicino: la scheda li mostra come
    «Fatto → Da fare»."""
    todos = session.query(RecoveryAction).filter(
        RecoveryAction.customer_id == customer.id,
        RecoveryAction.action_type.in_(STEP_TYPES),
        RecoveryAction.completed_at.is_(None),
        RecoveryAction.cancelled.isnot(True),
        RecoveryAction.scheduled_date.isnot(None),
    ).order_by(RecoveryAction.scheduled_date.asc(), RecoveryAction.id.asc()).all()
    info = describe_actions(session, todos)
    return [{
        "id": a.id, "action_type": a.action_type, "channel": a.channel,
        "date": a.scheduled_date.isoformat(), **info[a.id],
    } for a in todos]


def open_balances(session: Session, customer_ids: Iterable[int]) -> Dict[int, List[Invoice]]:
    """Fatture aperte dei clienti indicati (una query): servono a dire, accanto
    al passo, quante altre sono scadute e quante stanno per scadere."""
    ids = sorted(set(customer_ids))
    out: Dict[int, List[Invoice]] = {i: [] for i in ids}
    if ids:
        for inv in session.query(Invoice).filter(
                Invoice.customer_id.in_(ids), Invoice.status.notin_(SETTLED)).all():
            if not is_settled(inv):
                out[inv.customer_id].append(inv)
    return out


def beside(invoices: List[Invoice], step_ids: Iterable[int]) -> Dict[str, Any]:
    """Le ALTRE fatture del cliente, a margine di quelle del passo."""
    mine = set(step_ids)
    today = today_italy()
    others = [i for i in invoices if i.id not in mine and is_overdue_unpaid(i)]
    upcoming: Dict[date, List[Invoice]] = {}
    for inv in invoices:
        if inv.id not in mine and inv.due_date and inv.due_date >= today and inv.status != "disputed":
            upcoming.setdefault(inv.due_date, []).append(inv)
    return {
        "other_overdue": {"count": len(others), "total": round(float(sum(i.amount_due or 0 for i in others)), 2)},
        "upcoming": [{
            "due_date": d.isoformat(), "days": (d - today).days, "count": len(rows),
            "total": round(float(sum(i.amount_due or 0 for i in rows)), 2),
        } for d, rows in sorted(upcoming.items())],
    }


# ── Una tantum: i promemoria già in agenda prendono le loro fatture ─

def link_pending_steps(session: Session) -> Dict[str, Any]:
    """I todo «Auto-pianificata dopo il N° contatto» nati prima dei passi per
    fattura non dicevano su quali fatture: sono quelle dell'ultimo contatto
    della pratica. Idempotente (marker in sync_state)."""
    marker = session.query(SyncState).filter_by(key="steps_invoice_link").first()
    if marker and (marker.result or {}).get("done"):
        return {"skipped": True}
    linked = 0
    todos = session.query(RecoveryAction).filter(
        RecoveryAction.action_type.in_(STEP_TYPES),
        RecoveryAction.completed_at.is_(None),
        RecoveryAction.cancelled.isnot(True),
        RecoveryAction.case_id.isnot(None),
        RecoveryAction.notes.like(f"{AUTO_PREFIX}%"),
    ).all()
    for todo in todos:
        if todo.invoice_ids:
            continue
        contacts = session.query(RecoveryAction).filter(
            RecoveryAction.case_id == todo.case_id,
            RecoveryAction.action_type.in_(CONTACT_TYPES),
            RecoveryAction.completed_at.isnot(None),
            RecoveryAction.cancelled.isnot(True),
        ).order_by(RecoveryAction.completed_at.desc(), RecoveryAction.id.desc()).all()
        last = contacts[0] if contacts else None
        cited = list((last.invoice_ids if last else None) or [])
        if not cited:
            continue
        live = [r[0] for r in session.query(Invoice.id).filter(
            Invoice.id.in_(cited), Invoice.customer_id == todo.customer_id,
            Invoice.status.notin_(SETTLED)).order_by(Invoice.id.asc()).all()]
        if live:
            todo.invoice_ids = live
            linked += 1
    now = datetime.utcnow()
    if not marker:
        marker = SyncState(key="steps_invoice_link")
        session.add(marker)
    marker.last_sync = now
    marker.result = {"done": True, "linked": linked, "seen": len(todos)}
    marker.updated_at = now
    session.commit()
    logger.info(f"Passi in agenda collegati alle fatture: {linked} su {len(todos)}")
    return {"linked": linked, "seen": len(todos)}


def link_pending_steps_if_needed() -> Optional[Dict[str, Any]]:
    from backend.database import get_session_direct
    session = get_session_direct()
    try:
        return link_pending_steps(session)
    except Exception as e:
        session.rollback()
        logger.error(f"Collegamento dei passi in agenda non riuscito (riprova al prossimo avvio): {e}", exc_info=True)
        return None
    finally:
        session.close()


def step_logs(session: Session, action_id: int, *names: str) -> List[Dict[str, Any]]:
    """Dettagli delle righe di registro di un'azione, dalla più vecchia: dicono
    quale passo ha messo in calendario e quali ha sostituito."""
    return [row.details or {} for row in session.query(ActivityLog).filter(
        ActivityLog.action.in_(names), ActivityLog.entity_type == "recovery_action",
        ActivityLog.entity_id == action_id,
    ).order_by(ActivityLog.id.asc()).all()]

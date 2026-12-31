"""Pagamenti online: link nei solleciti, ordini Revolut, incasso confermato.

Stesso motore della piattaforma Wagyu, con la differenza di FatturaPro: la
piattaforma lo sa solo leggere, quindi l'incasso lo registra una persona.

- ``link_for``: il link di un sollecito. Punta alla NOSTRA pagina (/p/<codice>),
  che a ogni apertura ricontrolla le fatture: ciò che nel frattempo è stato
  pagato, annullato o messo in incasso non si chiede più.
- ``start_payment``: il cliente preme «Paga» → ordine su Revolut con gli
  importi di adesso. Un solo ordine aperto per volta sulle stesse fatture.
- ``refresh_order``: rilegge l'ordine da Revolut (dal webhook, dalla pagina o
  dal controllo periodico). Solo ``completed`` conta come pagato: allora le
  fatture vanno «in incasso» (``payment_pending = "revolut"``), escono da
  solleciti ed email, e nasce una riga «da registrare su FatturaPro».
- Quando il sync vede la fattura chiusa la riga diventa «fatta» da sola.

``paid_at`` su Sake è il giorno in cui il sync si accorge dell'incasso, non
la data vera: per riconoscere un doppio pagamento si guarda ``missing_streak``
(sparita da «Da incassare» = quasi certamente già pagata).

Nel dubbio (importo cambiato, fattura già pagata, annullata) non si chiude
nulla: la riga resta «da verificare» e parte un avviso interno.
"""
import hashlib
import logging
import re
import secrets
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from backend.config import config
from backend.connectors.revolut import RevolutClient, RevolutError, fee_of, method_of
from backend.database import (
    ActivityLog, Customer, Invoice, InvoiceFollowupEmail, InvoiceReminderEmail, OnlineReceipt, PaymentLink,
    PaymentOrder, RevolutAccount,
)
from backend.engine import secret_box
from backend.engine.format import fmt_date, fmt_eur, invoice_label, italian_today
from backend.engine.overdue import is_in_incasso

logger = logging.getLogger(__name__)

PENDING = "revolut"                     # Invoice.payment_pending
SECRET_PURPOSE = "revolut"
CONNECTED, NEEDS_KEY = "collegato", "serve_chiave"
CHANNELS = ("whatsapp", "email", "automatica")
EXAMPLE_CODE = "esempio"         # anteprime e email di prova: mai le fatture di un cliente
OPEN_STATES = ("pending", "processing", "authorised")
IN_PROGRESS = ("processing", "authorised")
FINAL_STATES = ("completed", "cancelled", "failed")
MAX_CENTS = 5_000_000                   # oltre 50.000 € Revolut non accetta un solo pagamento
PUBLIC_KEY = re.compile(r"^pk_[A-Za-z0-9_-]{10,200}$")
FEE_WAIT, FEE_EVERY = timedelta(days=5), timedelta(hours=6)   # la commissione arriva a incasso regolato
TRIAL_CENTS = 100                       # la prova in Sistema: 1 €
MAX_ORDERS_PER_DAY = 20                 # per link: oltre, qualcosa non va
CLOSE_GRACE_DAYS = 7                    # incassata ma ancora aperta su FatturaPro: Sistema lo segnala
REOPEN_NOTE = "Riaperta su FatturaPro dopo un pagamento online: verificare su FatturaPro"

TO_REGISTER, DONE, TO_CHECK, REFUNDED = "da_registrare", "fatta", "da_verificare", "rimborsata"


class PaymentProblem(Exception):
    """Messaggio adatto a chi legge (operatore o cliente)."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def cents(value) -> int:
    return int(round(float(value or 0) * 100))


def euros(n: int) -> float:
    return round((n or 0) / 100, 2)


# ── Conto Revolut ─────────────────────────────────────────────────────

def account(session) -> Optional[RevolutAccount]:
    return session.get(RevolutAccount, 1)


def ready(session) -> bool:
    """Si può incassare: c'è una chiave che Revolut accetta."""
    acc = account(session)
    return bool(acc and acc.api_key_enc and acc.status != NEEDS_KEY)


def has_key(session) -> bool:
    """C'è una chiave salvata, anche se Revolut l'ha appena rifiutata: per
    RILEGGERE gli ordini già aperti basta questo. Un rifiuto passeggero non
    deve mai far perdere di vista un pagamento in arrivo."""
    acc = account(session)
    return bool(acc and acc.api_key_enc)


def links_enabled(session) -> bool:
    """Senza l'indirizzo dei link (PAYMENT_LINK_URL) restano spenti: il cliente
    non deve mai leggere l'indirizzo del server."""
    return bool(config.PAYMENT_LINK_URL) and ready(session) and bool(account(session).links_on)


def emails_enabled(session) -> bool:
    return links_enabled(session) and bool(account(session).emails_on)


def client_for(session) -> RevolutClient:
    acc = account(session)
    key = secret_box.unseal(SECRET_PURPOSE, acc.api_key_enc) if acc else None
    if not key:
        raise RevolutError("La chiave API di Revolut va reinserita.", "chiave")
    return RevolutClient(key)


def webhook_url() -> str:
    base = config.PUBLIC_API_URL or config.PAYMENT_LINK_URL
    if not base.startswith("https://"):
        raise PaymentProblem("Manca l'indirizzo pubblico del server (PUBLIC_API_URL): Revolut non saprebbe dove mandare gli avvisi.")
    return f"{base}/api/revolut/webhook"


def connect(session, api_key: str, by: str) -> RevolutAccount:
    """Prova la chiave creando (o ritrovando) il nostro webhook, poi la salva cifrata."""
    url = webhook_url()
    with RevolutClient(api_key) as client:
        hook = client.ensure_webhook(url)
    acc = account(session)
    if acc is None:
        # I link ai clienti li accende l'owner, dopo la prova da 1 €.
        acc = RevolutAccount(id=1, links_on=False, emails_on=False)
        session.add(acc)
    now = datetime.utcnow()
    acc.api_key_enc = secret_box.seal(SECRET_PURPOSE, api_key)
    acc.webhook_id = str(hook["id"])
    acc.webhook_secret_enc = secret_box.seal(SECRET_PURPOSE, hook["signing_secret"])
    acc.status, acc.message, acc.connected_by, acc.connected_at, acc.last_ok_at = CONNECTED, None, by, now, now
    session.add(ActivityLog(action="revolut_collegato", entity_type="system", entity_id=1, details={"by": by}))
    session.commit()
    return acc


def bank_key(session) -> Optional[str]:
    """La chiave pubblica: con quella la pagina mette la banca per prima."""
    acc = account(session)
    return acc.public_key if acc else None


def set_bank_key(session, key: str, by: str) -> None:
    """Vuota: si torna al pulsante unico. La chiave pubblica finisce nella
    pagina del cliente: quella segreta non deve poterci arrivare."""
    acc = account(session)
    if key and not PUBLIC_KEY.match(key):
        secret = key.startswith("sk_") or key == secret_box.unseal(SECRET_PURPOSE, acc.api_key_enc or "")
        raise PaymentProblem("Questa è la chiave segreta: qui serve quella pubblica, che comincia con pk_." if secret
                             else "Non è la chiave pubblica: quella giusta comincia con pk_.", 400)
    if (acc.public_key or "") == key:
        return
    acc.public_key = key or None
    session.add(ActivityLog(action="revolut_impostazioni", entity_type="system", entity_id=1, details={"by": by, "bank_first": bool(key)}))
    session.commit()


def change_settings(session, acc: RevolutAccount, links_on: Optional[bool], emails_on: Optional[bool], by: str) -> None:
    changed = {}
    for name, value in (("links_on", links_on), ("emails_on", emails_on)):
        if value is not None and bool(getattr(acc, name)) != value:
            setattr(acc, name, value)
            changed[name] = value
    if changed:
        session.add(ActivityLog(action="revolut_impostazioni", entity_type="system", entity_id=1, details={"by": by, **changed}))
        session.commit()


# ── Prova da 1 € ──────────────────────────────────────────────────────
# Un pagamento vero verso Sake Company, senza cliente né fatture: dice se i
# soldi arrivano, con che metodo, quanto trattiene Revolut e se il suo avviso
# ci raggiunge. Non passa da payment_orders: nessuna fattura viene toccata.

def start_trial(session, by: str) -> dict:
    """Apre la prova, o ritrova quella non ancora pagata."""
    if not ready(session):
        raise PaymentProblem("Collega prima Revolut")
    if not config.PAYMENT_LINK_URL:
        raise PaymentProblem("Manca l'indirizzo dei link di pagamento (PAYMENT_LINK_URL): la prova si fa quando c'è.")
    try:
        trial = check_trial(session)
    except RevolutError as e:
        if e.kind != "richiesta":        # «ordine inesistente»: è di un'altra chiave, se ne apre uno nuovo
            raise
        trial = None
    if trial and trial["state"] in OPEN_STATES:
        return trial
    code = secrets.token_urlsafe(12)
    with client_for(session) as client:
        data = client.create_order(cents=TRIAL_CENTS, description=f"{config.COMPANY_NAME} - Prova del pagamento online",
                                   reference=f"sake-prova-{secrets.token_hex(3)}", redirect_url=f"{page_url(code)}?esito=ok")
    url = str(data.get("checkout_url") or "")
    if not data.get("id") or not url.startswith("https://"):
        raise RevolutError("Revolut non ha dato la pagina di pagamento.", "richiesta")
    acc = account(session)
    acc.trial = {"order_id": str(data["id"]), "code": code, "url": url, "state": str(data.get("state") or "pending").lower(), "by": by,
                 "started_at": datetime.utcnow().isoformat() + "Z"}
    note_health(session)
    session.commit()
    return acc.trial


def trial_for(session, code: str) -> Optional[dict]:
    acc = account(session)
    return acc.trial if acc and acc.trial and acc.trial.get("code") == code else None


def _fee_due(completed_at: Optional[datetime], checked_at: Optional[datetime], now: datetime) -> bool:
    return bool(completed_at) and now - completed_at < FEE_WAIT and (checked_at is None or now - checked_at > FEE_EVERY)


def _moment(iso: Optional[str]) -> Optional[datetime]:
    return datetime.fromisoformat(iso.rstrip("Z")) if iso else None


def check_trial(session, now: Optional[datetime] = None) -> Optional[dict]:
    """Rilegge la prova da Revolut finché non è finita, commissione compresa."""
    now = now or datetime.utcnow()
    acc = account(session)
    trial = acc.trial if acc else None
    if not trial or not acc.api_key_enc:
        return trial
    if trial["state"] in FINAL_STATES and (trial.get("fee_cents") is not None or not _fee_due(
            _moment(trial.get("completed_at")), _moment(trial.get("fee_checked_at")), now)):
        return trial
    with client_for(session) as client:
        data = client.get_order(trial["order_id"])
        fee = client.late_fee(data)
    session.refresh(acc, with_for_update=True)       # nel frattempo può essere arrivato l'avviso
    if not acc.trial or acc.trial["order_id"] != trial["order_id"]:
        return acc.trial
    trial = {**acc.trial, "state": str(data.get("state") or trial["state"]).lower()}
    if trial["state"] == "completed":
        trial.update(method=method_of(data) or trial.get("method"), fee_cents=fee, fee_checked_at=now.isoformat() + "Z",
                     completed_at=trial.get("completed_at") or _completed_at(data).isoformat() + "Z")
    acc.trial = trial
    note_health(session)
    session.commit()
    return trial


def trial_notice(session, revolut_id: str) -> bool:
    """L'avviso di Revolut riguarda la prova: è arrivato, e lo si segna."""
    acc = session.query(RevolutAccount).filter_by(id=1).with_for_update().populate_existing().first()
    if acc is None or not acc.trial or acc.trial["order_id"] != revolut_id:
        return False
    acc.trial = {**acc.trial, "noticed": True}
    session.commit()
    check_trial(session)
    return True


def disconnect(session, by: str) -> None:
    """Dimentica la chiave: i link già mandati mostrano l'IBAN, non «Paga»."""
    acc = account(session)
    if acc is None:
        return
    _close_open_orders(session)
    try:
        with client_for(session) as client:
            client.delete_webhook(acc.webhook_id)
    except RevolutError as e:
        logger.info("Webhook Revolut non tolto: %s", e)
    acc.api_key_enc = acc.webhook_secret_enc = acc.webhook_id = acc.trial = acc.public_key = None
    acc.status, acc.message = NEEDS_KEY, "Scollegato"
    session.add(ActivityLog(action="revolut_scollegato", entity_type="system", entity_id=1, details={"by": by}))
    session.commit()


def _close_open_orders(session) -> None:
    """Prima di dimenticare la chiave: nessuna pagina di Revolut deve restare
    pagabile senza che qualcuno ascolti. Gli ordini aperti si annullano; se
    uno è già partito dalla banca (o Revolut non risponde) non ci si scollega."""
    orders = session.query(PaymentOrder).filter(PaymentOrder.state.in_(OPEN_STATES)).all()
    if not orders or not has_key(session):
        return
    try:
        with client_for(session) as client:
            for order in orders:
                refresh_order(session, order, client)
                if order.state == "pending":
                    _cancel(session, client, order)
    except RevolutError as e:
        session.rollback()
        if e.kind == "chiave":
            return               # con questa chiave Revolut non fa leggere né annullare nulla
        raise PaymentProblem("Revolut non risponde: non posso chiudere i pagamenti aperti. Riprova fra poco.", 502)
    if any(o.state in OPEN_STATES for o in orders):
        raise PaymentProblem("C'è un pagamento in corso di conferma dalla banca: scollega quando è concluso.")


def note_health(session, error: Optional[RevolutError] = None) -> None:
    acc = account(session)
    if acc is None:
        return
    if error is None:
        acc.last_ok_at, acc.message = datetime.utcnow(), None
        if acc.api_key_enc and acc.status == NEEDS_KEY:
            acc.status = CONNECTED       # il rifiuto era passeggero: Revolut ha appena risposto con questa chiave
    else:
        acc.message = str(error)
        if error.kind == "chiave":
            acc.status = NEEDS_KEY


# ── Link ──────────────────────────────────────────────────────────────

def page_url(code: str) -> str:
    return f"{config.PAYMENT_LINK_URL}/p/{code}"


def link_url(link: PaymentLink) -> str:
    return page_url(link.code)


def link_for(session, customer: Customer, invoice_ids: Iterable[int], channel: str, by: str,
             origin: Optional[str] = None) -> Optional[PaymentLink]:
    """Il link per queste fatture. Finché il testo non parte si riusa lo
    stesso; dopo, il prossimo sollecito ne ha uno nuovo. None: niente da pagare."""
    ids = sorted({int(i) for i in invoice_ids})
    own = {i.id for i in session.query(Invoice).filter(Invoice.id.in_(ids or [0]), Invoice.customer_id == customer.id)}
    if not ids or own != set(ids):
        raise PaymentProblem("Fatture non di questo cliente", 400)
    if origin:
        found = session.query(PaymentLink).filter(PaymentLink.origin == origin).first()
        if found is not None and found.customer_id == customer.id and found.invoice_ids == ids:
            return found
    else:
        drafts = session.query(PaymentLink).filter(
            PaymentLink.customer_id == customer.id, PaymentLink.shared_at.is_(None), PaymentLink.origin.is_(None),
            PaymentLink.created_at >= datetime.utcnow() - timedelta(days=1)).all()
        found = next((d for d in drafts if d.invoice_ids == ids), None)
        if found is not None:
            found.channel = channel
            return found
    link = PaymentLink(code=secrets.token_urlsafe(12), customer_id=customer.id, invoice_ids=ids,
                       channel=channel, created_by=by, origin=origin)
    session.add(link)
    session.flush()
    return link


def example_link(session) -> Optional[str]:
    """Per anteprime e prove: come sarà la riga, senza creare nulla."""
    return f"{config.PAYMENT_LINK_URL}/p/{EXAMPLE_CODE}" if emails_enabled(session) else None


def email_link(session, customer: Customer, invoices: List[Invoice], key: str) -> Optional[str]:
    """Il link di un'email automatica. ``key`` è la chiave del tentativo: un
    ritento con la stessa chiave deve avere lo stesso identico testo. Un
    guasto qui non ferma l'email, che parte con il solo IBAN. Niente commit:
    il link si salva con la riserva delle fatture, e chi spedisce continua a
    vedere le sue righe com'erano quando le ha lette (è ciò che impedisce a
    due giri di mandare la stessa email)."""
    try:
        with session.begin_nested():
            if not emails_enabled(session):
                return None
            link = link_for(session, customer, [i.id for i in invoices], "automatica", "piattaforma", origin=f"email:{key}")
        return link_url(link)
    except Exception as e:
        logger.error("Link di pagamento non creato per un'email automatica: %s", type(e).__name__)
        return None


def last_links(session, customer_id: int, limit: int = 5) -> List[PaymentLink]:
    """I link arrivati davvero al cliente: testo copiato e registrato, email
    automatica partita (o data per persa, ma aperta)."""
    keys = [k for model in (InvoiceReminderEmail, InvoiceFollowupEmail) for (k,) in session.query(model.idempotency_key).filter(
        model.customer_id == customer_id, model.status == "sent", model.idempotency_key.isnot(None))]
    return session.query(PaymentLink).filter(
        PaymentLink.customer_id == customer_id,
        PaymentLink.shared_at.isnot(None) | PaymentLink.origin.in_([f"email:{k}" for k in keys])
        | (PaymentLink.origin.isnot(None) & (PaymentLink.opens > 0)),
    ).order_by(PaymentLink.id.desc()).limit(limit).all()


def mark_shared(session, code: str, customer_id: int) -> None:
    link = session.query(PaymentLink).filter_by(code=code, customer_id=customer_id).first()
    if link is not None and link.shared_at is None:
        link.shared_at = datetime.utcnow()
        link.opens, link.first_opened_at, link.last_opened_at = 0, None, None


def note_opened(session, link: PaymentLink) -> None:
    """Le aperture del cliente. Finché il testo non è partito il link lo ha
    visto solo chi lo sta preparando: non conta."""
    if link.shared_at is None and link.origin is None:
        return
    link.last_opened_at = datetime.utcnow()
    link.first_opened_at = link.first_opened_at or link.last_opened_at
    link.opens = (link.opens or 0) + 1
    session.commit()


def expired(link: PaymentLink, now: Optional[datetime] = None) -> bool:
    return (now or datetime.utcnow()) > link.created_at + timedelta(days=config.PAYMENT_LINK_DAYS)


def invoices_in_progress(session, customer_id: Optional[int] = None) -> Set[int]:
    """Fatture con un pagamento partito e non ancora confermato (dalla banca
    può servire un giorno lavorativo): non si sollecitano né si richiedono."""
    q = session.query(PaymentOrder).filter(PaymentOrder.state.in_(IN_PROGRESS))
    if customer_id is not None:
        q = q.filter(PaymentOrder.customer_id == customer_id)
    return {e["id"] for o in q.all() for e in o.invoices}


def in_progress_now(session) -> Set[int]:
    """Come sopra, per chi guarda molte fatture di seguito (giro delle email,
    elenco clienti): una lettura sola per transazione. Dopo ogni commit, e
    quindi prima di ogni email, si rilegge."""
    known = session.info.get("online_in_progress")
    if known and known[0] is session.get_transaction():
        return known[1]
    ids = invoices_in_progress(session)
    session.info["online_in_progress"] = (session.get_transaction(), ids)
    return ids


def maybe_paid(inv) -> bool:
    """Sparita da «Da incassare» di FatturaPro ma non ancora confermata pagata
    (servono due letture): quasi certamente saldata, non si chiede."""
    return (getattr(inv, "missing_streak", None) or 0) > 0


def situation(session, link: PaymentLink) -> Dict[str, List[Invoice]]:
    """Le fatture del link, adesso: da pagare, in corso di conferma, a posto."""
    rows = session.query(Invoice).filter(Invoice.id.in_(link.invoice_ids or [0])).all()
    rows.sort(key=lambda i: (i.due_date or date.max, i.id))
    moving = invoices_in_progress(session, link.customer_id)
    out: Dict[str, List[Invoice]] = {"due": [], "moving": [], "settled": []}
    for inv in rows:
        if inv.customer_id != link.customer_id or inv.status == "void":
            continue                     # riabbinata a un altro cliente o annullata: non si mostra
        if inv.status == "paid" or is_in_incasso(inv) or cents(inv.amount_due) <= 0 or maybe_paid(inv):
            out["settled"].append(inv)
        elif inv.id in moving:
            out["moving"].append(inv)
        elif inv.status != "disputed":
            out["due"].append(inv)
    return out


# ── Il cliente preme «Paga» ───────────────────────────────────────────

def _describe(invoices: List[Invoice]) -> str:
    numbers = [invoice_label(i.invoice_number) for i in invoices]
    shown = ", ".join(numbers[:4]) + (f" e altre {len(numbers) - 4}" if len(numbers) > 4 else "")
    return f"{config.COMPANY_NAME} - {'Fattura' if len(numbers) == 1 else 'Fatture'} {shown}"


def checkout_token(url: str) -> str:
    """Il codice pubblico dell'ordine, che il riquadro della banca vuole: è
    l'ultima parte dell'indirizzo della pagina di pagamento."""
    return url.split("?")[0].rstrip("/").rsplit("/", 1)[1]


def start_payment(session, link: PaymentLink) -> str:
    """Ordine Revolut per ciò che resta da pagare ORA. Ritorna l'indirizzo
    della pagina di pagamento. PaymentProblem se non c'è nulla da pagare."""
    _one_at_a_time(session, link)
    if expired(link) or not links_enabled(session):
        raise PaymentProblem("Il pagamento online non è disponibile.")
    with client_for(session) as client:
        for _ in range(3):
            due = _clear_the_way(session, client, link)
            if isinstance(due, PaymentOrder):
                return due.checkout_url
            # I commit fatti fin qui hanno lasciato il turno: lo si riprende e
            # si riguarda, prima di chiedere un ordine nuovo.
            _one_at_a_time(session, link)
            due = situation(session, link)["due"]
            if not _pending_orders(session, link):
                break
        else:
            raise RevolutError("Un altro pagamento si sta aprendo sulle stesse fatture.", "rete")
        if not due:
            raise PaymentProblem("Non c'è più nulla da pagare.")
        total = sum(cents(i.amount_due) for i in due)
        if total > MAX_CENTS:
            raise PaymentProblem("Importo troppo alto per il pagamento online.")
        since = datetime.utcnow() - timedelta(days=1)
        if session.query(PaymentOrder).filter(PaymentOrder.link_id == link.id, PaymentOrder.created_at >= since).count() >= MAX_ORDERS_PER_DAY:
            raise PaymentProblem("Il pagamento online non è disponibile.")
        data = client.create_order(cents=total, description=_describe(due), reference=f"sake-{link.id}-{secrets.token_hex(3)}",
                                   redirect_url=f"{link_url(link)}?esito=ok")
    url = str(data.get("checkout_url") or "")
    if not data.get("id") or not url.startswith("https://"):
        raise RevolutError("Revolut non ha dato la pagina di pagamento.", "richiesta")
    session.add(PaymentOrder(
        link_id=link.id, customer_id=link.customer_id, revolut_id=str(data["id"]), checkout_url=url,
        amount_cents=total, state=str(data.get("state") or "pending").lower(), checked_at=datetime.utcnow(),
        invoices=[{"id": i.id, "number": i.invoice_number, "cents": cents(i.amount_due)} for i in due],
    ))
    note_health(session)
    session.commit()
    return url


def _one_at_a_time(session, link: PaymentLink) -> None:
    """Due link diversi possono chiedere la stessa fattura: i pagamenti di un
    cliente si aprono uno per volta, fino al prossimo commit."""
    session.expire_all()
    session.query(PaymentLink.id).filter(PaymentLink.customer_id == link.customer_id).order_by(
        PaymentLink.id).with_for_update().all()


def _pending_orders(session, link: PaymentLink) -> List[PaymentOrder]:
    ids = set(link.invoice_ids)
    return [o for o in session.query(PaymentOrder).filter(
        PaymentOrder.customer_id == link.customer_id, PaymentOrder.state == "pending") if ids & {e["id"] for e in o.invoices}]


def _clear_the_way(session, client: RevolutClient, link: PaymentLink):
    """Un solo ordine aperto per fattura: quello già pronto si riusa se chiede
    le stesse cifre, gli altri si annullano. Ritorna l'ordine o le fatture."""
    ids = set(link.invoice_ids)
    for order in session.query(PaymentOrder).filter(
            PaymentOrder.customer_id == link.customer_id, PaymentOrder.state.in_(OPEN_STATES)).all():
        if not ids & {e["id"] for e in order.invoices}:
            continue
        refresh_order(session, order, client)
        if order.state != "pending":
            continue                     # pagato o in corso: `situation` ne tiene conto
        want = [{"id": i.id, "number": i.invoice_number, "cents": cents(i.amount_due)} for i in situation(session, link)["due"]]
        if order.link_id == link.id and order.invoices == want and order.checkout_url:
            return order                 # stesse cifre: si riapre la stessa pagina
        _cancel(session, client, order)
        if order.state == "pending":     # ancora pagabile: un secondo ordine farebbe pagare due volte
            raise RevolutError("L'ordine precedente non si è potuto annullare.", "rete")
    return situation(session, link)["due"]


def _cancel(session, client: RevolutClient, order: PaymentOrder) -> None:
    try:
        client.cancel_order(order.revolut_id)
        order.state = "cancelled"
        session.commit()
    except RevolutError as e:
        # Può essere partito proprio ora: si rilegge, e se è in corso resta.
        logger.info("Ordine Revolut %s non annullato: %s", order.id, e)
        refresh_order(session, order, client)


# ── Che cosa dice Revolut ─────────────────────────────────────────────

def refresh_order(session, order: PaymentOrder, client: Optional[RevolutClient] = None) -> PaymentOrder:
    """Rilegge l'ordine e, se è pagato, mette le fatture in incasso (una volta sola)."""
    if client is None:
        with client_for(session) as own:
            return refresh_order(session, order, own)
    data = client.get_order(order.revolut_id)
    order.checked_at = datetime.utcnow()
    state = str(data.get("state") or order.state).lower()
    if state != order.state:
        logger.info("Ordine Revolut %s: %s → %s", order.id, order.state, state)
        order.state = state
    if state == "completed" and order.applied_at is None:
        _apply_payment(session, order, data)
    note_health(session)
    session.commit()
    return order


def _completed_at(data: Dict[str, Any]) -> datetime:
    raw = data.get("completed_at") or data.get("updated_at")
    try:
        return min(datetime.strptime(str(raw)[:19], "%Y-%m-%dT%H:%M:%S"), datetime.utcnow())
    except ValueError:
        return datetime.utcnow()


def _apply_payment(session, order: PaymentOrder, data: Dict[str, Any]) -> None:
    from backend.engine.cases import refresh_customer_lifecycle
    session.flush()
    locked = session.query(PaymentOrder).filter(PaymentOrder.id == order.id).with_for_update().populate_existing().first()
    if locked.applied_at is not None:
        return
    now = datetime.utcnow()
    order.state, order.method, order.fee_cents = "completed", method_of(data), fee_of(data)
    order.completed_at, order.applied_at = _completed_at(data), now
    paid_on = italian_today(order.completed_at)
    wrong = (int(data.get("amount") or 0), str(data.get("currency") or "")) != (order.amount_cents, order.currency)
    how = {"carta": "con carta", "banca": "dalla banca"}.get(order.method or "", "online")
    touched = []
    for entry in order.invoices:
        inv = session.query(Invoice).filter(Invoice.id == entry["id"]).with_for_update().first()
        problem = None
        if inv is None or inv.status in ("paid", "void") or is_in_incasso(inv):
            problem = ("Quando il pagamento è arrivato la fattura risultava già pagata o in incasso: "
                       "controlla se il cliente ha pagato due volte.")
        elif maybe_paid(inv) and (inv.source_platform or "") == "odoo":
            problem = ("Quando il pagamento è arrivato la fattura in Odoo non risultava più confermata "
                       "(riportata in bozza o annullata): controlla in Odoo a che cosa attribuire l'incasso.")
        elif maybe_paid(inv):
            problem = ("Quando il pagamento è arrivato la fattura era appena sparita da «Da incassare» di FatturaPro: "
                       "controlla se il cliente ha pagato due volte.")
        elif wrong:
            problem = "L'importo confermato da Revolut non è quello richiesto."
        elif cents(inv.amount_due) != entry["cents"]:
            problem = (f"Il cliente ha pagato {fmt_eur(euros(entry['cents']))}, ma adesso la fattura "
                       f"chiede {fmt_eur(inv.amount_due)}.")
        if inv is not None and inv.status not in ("paid", "void") and not is_in_incasso(inv):
            inv.payment_pending = PENDING
            inv.payment_pending_at = now
            inv.payment_pending_amount = euros(entry["cents"])
            inv.payment_pending_expected = paid_on + timedelta(days=CLOSE_GRACE_DAYS)
            inv.payment_pending_note = f"Pagata {how} il {fmt_date(paid_on)} dal link di pagamento (Revolut)"
            inv.bounced_at = inv.bounced_note = None
            touched.append(inv)
        if inv is not None:
            session.add(OnlineReceipt(
                order_id=order.id, invoice_id=inv.id, invoice_number=entry["number"], amount_cents=entry["cents"],
                paid_on=paid_on, message=problem, status=TO_CHECK if problem else TO_REGISTER))
    session.flush()
    session.add(ActivityLog(action="pagamento_online", entity_type="customer", entity_id=order.customer_id, details={
        "customer_id": order.customer_id, "amount": euros(order.amount_cents), "method": order.method,
        "invoices": [e["number"] for e in order.invoices], "order_id": order.id}))
    for customer in session.query(Customer).filter(Customer.id.in_({i.customer_id for i in touched} or {0})):
        refresh_customer_lifecycle(session, customer)


def find_order(session, revolut_id: str) -> Optional[PaymentOrder]:
    return session.query(PaymentOrder).filter(PaymentOrder.revolut_id == str(revolut_id)).first()


def _still_asked(session, order: PaymentOrder) -> bool:
    for e in order.invoices:
        inv = session.get(Invoice, e["id"])
        if (inv is None or inv.status in ("paid", "void") or is_in_incasso(inv) or maybe_paid(inv)
                or cents(inv.amount_due) != e["cents"]):
            return False
    return True


def poll(session, now: Optional[datetime] = None) -> Dict[str, int]:
    """Rete di sicurezza se un avviso di Revolut si perde: ordini recenti a
    ogni giro, quelli più vecchi una volta l'ora."""
    now = now or datetime.utcnow()
    out = {"checked": 0, "completed": 0}
    if not has_key(session):
        return out
    _late_fees(session, now)
    orders = [o for o in session.query(PaymentOrder).filter(PaymentOrder.state.in_(OPEN_STATES)).all()
              if o.checked_at is None or now - o.created_at < timedelta(hours=2) or now - o.checked_at > timedelta(hours=1)]
    if not orders:
        return out
    with client_for(session) as client:
        for order in orders:
            try:
                refresh_order(session, order, client)
            except RevolutError as e:
                session.rollback()
                logger.warning("Ordine Revolut %s non riletto: %s", order.id, e)
                note_health(session, e)
                session.commit()
                if e.kind == "chiave":
                    break
                continue
            except Exception as e:           # un ordine che non si lascia leggere non ferma gli altri
                session.rollback()
                logger.error("Ordine Revolut %s: errore imprevisto %s", order.id, type(e).__name__)
                continue
            if order.state == "pending" and not _still_asked(session, order):
                _cancel(session, client, order)      # saldata per altra via: la pagina aperta non deve incassare ancora
            out["checked"] += 1
            out["completed"] += order.state == "completed"
    return out


def _late_fees(session, now: datetime) -> None:
    """Solo per saperla: l'incasso registrato è comunque quello intero."""
    check = [o for o in session.query(PaymentOrder).filter(
        PaymentOrder.state == "completed", PaymentOrder.fee_cents.is_(None), PaymentOrder.completed_at >= now - FEE_WAIT).all()
        if _fee_due(o.completed_at, o.checked_at, now)]
    if not check and (account(session).trial or {}).get("state") != "completed":
        return
    try:
        with client_for(session) as client:
            for order in check:
                order.fee_cents = client.late_fee(client.get_order(order.revolut_id))
                order.checked_at = now
                session.commit()
        if (account(session).trial or {}).get("state") == "completed":
            check_trial(session, now)
    except RevolutError as e:
        session.rollback()
        logger.info("Commissioni non rilette: %s", e)


# ── Registrazione su FatturaPro: la fa una persona ────────────────────

def settle_from_scadenzario(session) -> int:
    """Il sync ha visto la fattura chiusa su FatturaPro: l'incasso è registrato."""
    rows = session.query(OnlineReceipt, Invoice).join(Invoice, Invoice.id == OnlineReceipt.invoice_id).filter(
        OnlineReceipt.status == TO_REGISTER, Invoice.status == "paid").all()
    for r, _ in rows:
        r.status, r.done_at, r.message = DONE, datetime.utcnow(), None
        session.add(ActivityLog(action="incasso_online_registrato", entity_type="invoice", entity_id=r.invoice_id, details={
            "invoice_number": r.invoice_number, "amount": euros(r.amount_cents)}))
    if rows:
        session.commit()
    return len(rows)


def on_voided(session, inv: Invoice) -> None:
    """La fattura viene annullata e ha un incasso online ancora da registrare:
    i soldi sono arrivati per un documento che non esiste più. Decide una
    persona. Niente commit: lo fa chi annulla."""
    rows = session.query(OnlineReceipt).filter(OnlineReceipt.invoice_id == inv.id, OnlineReceipt.status == TO_REGISTER).all()
    for r in rows:
        r.status = TO_CHECK
        r.message = ("La fattura è stata annullata dopo il pagamento online: i soldi sono sul conto Revolut, "
                     "decidi se rimborsare o a che cosa attribuirli.")
        order = session.get(PaymentOrder, r.order_id)
        if order is not None:
            order.notified_at = None     # se l'avviso era già partito, ne serve un altro


def resolve(session, receipt_id: int, how: str, by: str) -> OnlineReceipt:
    """Una riga da registrare o da verificare: «a_mano» (l'ha registrata una
    persona su FatturaPro) o «rilascia» (rimborsato: la fattura torna da pagare)."""
    r = session.get(OnlineReceipt, receipt_id)
    if r is None:
        raise PaymentProblem("Incasso non trovato", 404)
    if r.status in (DONE, REFUNDED):
        raise PaymentProblem("Incasso già sistemato")
    if how == "a_mano":
        r.status, r.message, r.done_at = DONE, f"Registrata a mano su FatturaPro, segnata da {by}", datetime.utcnow()
    elif how == "rilascia":
        r.status, r.done_at = REFUNDED, datetime.utcnow()
        r.message = f"Pagamento rimborsato, segnato da {by}"
        inv = session.get(Invoice, r.invoice_id)
        # Pagata anche con un altro pagamento: resta pagata con quello.
        if inv is not None and inv.payment_pending == PENDING and not other_payment(session, r):
            from backend.engine.cases import refresh_customer_lifecycle
            inv.payment_pending = inv.payment_pending_at = inv.payment_pending_amount = None
            inv.payment_pending_expected = inv.payment_pending_note = None
            session.flush()
            customer = session.get(Customer, inv.customer_id) if inv.customer_id else None
            if customer is not None:
                refresh_customer_lifecycle(session, customer)
    else:
        raise PaymentProblem("Scelta non valida", 400)
    r.decided_by, r.decided_at = by, datetime.utcnow()
    session.add(ActivityLog(action="incasso_online_risolto", entity_type="invoice", entity_id=r.invoice_id,
                            details={"how": how, "by": by, "invoice_number": r.invoice_number}))
    session.commit()
    return r


def other_payment(session, r: OnlineReceipt) -> bool:
    """La stessa fattura ha un altro pagamento online, non rimborsato."""
    return session.query(OnlineReceipt.id).filter(
        OnlineReceipt.invoice_id == r.invoice_id, OnlineReceipt.id != r.id,
        OnlineReceipt.status != REFUNDED).first() is not None


def already_covered(session, r: OnlineReceipt) -> bool:
    """La fattura è già pagata per un'altra strada: se si rimborsa questo
    incasso, resta pagata con l'altro."""
    inv = session.get(Invoice, r.invoice_id)
    return other_payment(session, r) or (
        inv is not None and (inv.status == "paid" or (is_in_incasso(inv) and inv.payment_pending != PENDING)))


def has_online_payment(session, invoice_id: int) -> bool:
    return session.query(OnlineReceipt.id).filter(
        OnlineReceipt.invoice_id == invoice_id, OnlineReceipt.status != REFUNDED).first() is not None


def paid_online(inv) -> bool:
    """In incasso per un pagamento online, o riaperta dopo uno."""
    return getattr(inv, "payment_pending", None) == PENDING or (
        getattr(inv, "payment_pending", None) is None and (getattr(inv, "bounced_note", None) or "") == REOPEN_NOTE)


def summary(session) -> Dict[str, int]:
    def count(status: str) -> int:
        return session.query(OnlineReceipt).filter(OnlineReceipt.status == status).count()
    return {"to_register": count(TO_REGISTER), "to_check": count(TO_CHECK)}


# ── Avviso interno ────────────────────────────────────────────────────

def orders_to_announce(session) -> List[Tuple[PaymentOrder, Customer, List[OnlineReceipt]]]:
    out = []
    for order in session.query(PaymentOrder).filter(
            PaymentOrder.applied_at.isnot(None), PaymentOrder.notified_at.is_(None)).order_by(PaymentOrder.id).all():
        rows = session.query(OnlineReceipt).filter_by(order_id=order.id).order_by(OnlineReceipt.id).all()
        out.append((order, session.get(Customer, order.customer_id), rows))
    return out


STATUS_TEXT = {
    TO_REGISTER: "da registrare su FatturaPro",
    DONE: "registrata su FatturaPro",
    TO_CHECK: "DA VERIFICARE",
    REFUNDED: "rimborsata",
}


def compose_notice(order: PaymentOrder, customer: Optional[Customer], rows: List[OnlineReceipt]) -> Dict[str, str]:
    name = customer.ragione_sociale if customer else "Cliente"
    lines = [f"- n. {invoice_label(r.invoice_number)}, {fmt_eur(euros(r.amount_cents))}: {STATUS_TEXT.get(r.status, r.status)}"
             + (f". {r.message}" if r.message else "") for r in rows]
    how = {"carta": " con carta", "banca": " dalla sua banca"}.get(order.method or "", "")
    tail = (" (da verificare)" if any(r.status == TO_CHECK for r in rows)
            else " (da registrare)" if any(r.status == TO_REGISTER for r in rows) else "")
    return {
        "subject": f"Pagamento online da {name}: {fmt_eur(euros(order.amount_cents))}{tail}",
        "text": "\n\n".join([
            f"{name} ha pagato {fmt_eur(euros(order.amount_cents))}{how} dal link di pagamento. I soldi sono sul conto Revolut.",
            "\n".join(lines),
            f"I solleciti su queste fatture sono fermi. Scheda del cliente: {config.APP_URL}/customers/{order.customer_id}",
            "Avviso automatico della piattaforma.",
        ]),
    }


def announce(session, mailer=None) -> int:
    """Un'email interna per ogni pagamento arrivato. Mai un'eccezione."""
    from backend.engine.reminder_email import MODE_REALE, resolve_mode
    from backend.engine.stuck_alert import recipients
    sent = 0
    try:
        waiting = orders_to_announce(session)
        to = recipients()
        if not waiting or not to or resolve_mode(config)[0] != MODE_REALE:
            return 0
        own = mailer is None
        if own:
            from backend.connectors.resend_mail import ResendMailer
            mailer = ResendMailer(config.RESEND_API_KEY, config.RESEND_API_URL)
        try:
            for order, customer, rows in waiting:
                order_id = order.id
                try:
                    msg = compose_notice(order, customer, rows)
                    digest = hashlib.sha256((msg["subject"] + msg["text"]).encode()).hexdigest()[:16]
                    mailer.send(sender=config.REMINDER_EMAIL_FROM, to=to, subject=msg["subject"], text=msg["text"],
                                idempotency_key=f"online-payment-{order_id}-{digest}")
                    order.notified_at = datetime.utcnow()
                    session.commit()
                    sent += 1
                except Exception as e:   # un avviso rifiutato non ferma gli altri
                    logger.error("Avviso del pagamento online %s non inviato: %s", order_id, type(e).__name__)
                    session.rollback()
        finally:
            if own:
                mailer.close()
    except Exception as e:
        logger.error("Avviso di pagamento online non inviato: %s", type(e).__name__, exc_info=True)
        session.rollback()
    return sent


def after_payments(session) -> None:
    """Dopo ogni pagamento confermato e a ogni giro: le righe che il sync ha
    chiuso, poi gli avvisi. Mai un'eccezione."""
    try:
        settle_from_scadenzario(session)
    except Exception as e:
        logger.error("Incassi online non riallineati: %s", type(e).__name__, exc_info=True)
        session.rollback()
    announce(session)


def run_job() -> Dict[str, Any]:
    """Ogni 5 minuti (scheduler)."""
    from backend.database import get_session_direct
    session = get_session_direct()
    try:
        if account(session) is None:
            return {"skipped": "non collegato"}
        out = poll(session)
        after_payments(session)
        return out
    except RevolutError as e:
        session.rollback()
        note_health(session, e)
        session.commit()
        return {"error": str(e)}
    finally:
        session.close()

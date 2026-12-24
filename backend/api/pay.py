"""La pagina di pagamento del cliente (/p/<codice>) e gli avvisi di Revolut.

Senza login: chi ha il link vede solo numeri, scadenze e importi delle
fatture di quel sollecito. Pagina completa dal server. L'anteprima di
WhatsApp o della posta non crea ordini: per quello serve il pulsante «Paga».

«Paga dalla banca» apre il riquadro di Revolut sopra la pagina (serve la
chiave pubblica, in Sistema): è l'unico script ammesso. Se non si carica il
pulsante resta un modulo normale e porta alla pagina di Revolut, come la carta.
"""
import html
import json
import logging
import re
import secrets
from typing import List, Optional

from fastapi.concurrency import run_in_threadpool
from fastapi import APIRouter, BackgroundTasks, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from backend.config import config
from backend.connectors.revolut import RevolutError, signature_ok
from backend.database import Customer, Invoice, PaymentLink, PaymentOrder, get_session, get_session_direct
from backend.engine import online_payments as pay
from backend.engine import secret_box
from backend.engine.format import fmt_date, fmt_eur, invoice_label

logger = logging.getLogger(__name__)

router = APIRouter()

CODE = re.compile(r"^[A-Za-z0-9_-]{16}$")
PREVIEW_BOTS = re.compile(r"bot|preview|whatsapp|facebookexternalhit|telegram|slack|skype|crawler|spider", re.I)
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex, nofollow",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self' https://*.revolut.com; "
                               "frame-ancestors 'none'; base-uri 'none'",
}

REVOLUT_JS = "https://merchant.revolut.com/embed.js"


def _bank_headers(nonce: str) -> dict:
    """Come HEADERS, ma il riquadro di Revolut può caricarsi e sapere da che
    sito è aperto (il sito, mai l'indirizzo con il codice)."""
    return {**HEADERS, "Referrer-Policy": "strict-origin", "Content-Security-Policy": (
        f"default-src 'none'; script-src 'nonce-{nonce}' https://merchant.revolut.com; frame-src https://*.revolut.com; "
        "connect-src 'self' https://*.revolut.com; img-src data: https://*.revolut.com; style-src 'unsafe-inline'; "
        "form-action 'self' https://*.revolut.com; frame-ancestors 'none'; base-uri 'none'")}


# Se una banca viene rifiutata, il riquadro di Revolut lo scrive ma non ce lo
# dice (sul telefono non mostra nemmeno la X): l'aiuto resta in vista sotto al
# riquadro, e chi chiude senza pagare trova la spiegazione nella pagina.
BANK_JS = """
(function () {
  var form = document.getElementById('banca'), help = document.getElementById('aiuto-banca'), page = form.dataset.page
  var open = null, box = null
  if (!window.RevolutCheckout) return
  // La guida la dice asincrona, lo script risponde subito: vanno bene entrambe.
  Promise.resolve().then(function () { return RevolutCheckout.payments({ publicToken: form.dataset.key, mode: 'prod', locale: 'it' }) })
    .then(function (m) { open = m.payByBank }).catch(function () {})
  function close() { if (box) box.destroy(); box = null; help.hidden = true }
  function notPaid() { location.href = page + '?esito=banca' }
  form.addEventListener('submit', function (e) {
    if (!open) return
    e.preventDefault()
    close()
    box = open({
      createOrder: function () {
        return fetch(page + '/paga', { method: 'POST', headers: { Accept: 'application/json' } })
          .then(function (r) { if (!r.ok) throw new Error('ordine'); return r.json() })
          .then(function (d) {
            if (d.token) return { publicId: d.token }
            location.href = page
            throw new Error('niente da pagare')
          })
      },
      onSuccess: function () { location.href = page + '?esito=ok' },
      onError: notPaid,
      onCancel: notPaid
    })
    box.show()
    help.hidden = false
    document.documentElement.style.setProperty('--aiuto', help.offsetHeight + 'px')
  })
  document.getElementById('usa-carta').addEventListener('click', function () { close(); document.getElementById('carta').submit() })
  document.getElementById('chiudi-banca').addEventListener('click', function () { close(); notPaid() })
})()
"""

STYLE = """
:root{color-scheme:light}*{box-sizing:border-box}
body{margin:0;background:#eef0f2;color:#17191c;font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif}
main{max-width:30rem;margin:0 auto;padding:2rem 1rem 3rem}
.brand{font-size:.95rem;font-weight:650;margin:0 0 1rem .25rem}
.sheet{background:#fff;border-radius:14px;padding:1.5rem 1.25rem;box-shadow:0 1px 2px rgba(20,25,30,.08)}
h1{font-size:1.05rem;font-weight:600;margin:0;line-height:1.35}
.total{font-size:2.5rem;font-weight:700;letter-spacing:-.02em;line-height:1.15;margin:.35rem 0 1.1rem;font-variant-numeric:tabular-nums}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
td{padding:.6rem 0;border-top:1px solid #e3e6e9;vertical-align:baseline}
td:last-child{text-align:right;font-weight:600;white-space:nowrap}
.when{display:block;color:#5b636b;font-size:.875rem;font-weight:400}
button{width:100%;margin-top:1.1rem;min-height:3.25rem;border:0;border-radius:10px;background:#12324a;color:#fff;font:inherit;font-size:1.0625rem;font-weight:650;cursor:pointer}
button:hover{background:#0c2436}button:focus-visible{outline:3px solid #17191c;outline-offset:3px}
button.second{margin-top:.75rem;background:#fff;color:#17191c;border:1px solid #b9c0c6}button.second:hover{background:#f3f5f6}
.hint{color:#5b636b;font-size:.9rem;margin:.75rem 0 0}
.other{margin:1.5rem .25rem 0;font-size:.95rem}
.other h2{font-size:.95rem;font-weight:650;margin:0 0 .25rem}.other p{margin:0 0 1rem;color:#3c434a}
.iban{user-select:all;-webkit-user-select:all;font-weight:600;color:#17191c;overflow-wrap:anywhere}
.note{border-radius:10px;padding:.85rem 1rem;margin:0 0 1rem;background:#fff4d6;color:#4d3a00}
.good{background:#e2f3e6;color:#123f20}a{color:inherit}[hidden]{display:none}
iframe{height:calc(100% - var(--aiuto,0px))!important}
.help{position:fixed;left:0;right:0;bottom:0;background:#fff;border-top:1px solid #b9c0c6;padding:.75rem 1rem}
.help div{max-width:28rem;margin:0 auto}.help p{margin:0;font-size:.95rem;line-height:1.4}
.help .pair{display:flex;gap:.5rem;margin-top:.6rem}.help button{margin:0;min-height:2.75rem;font-size:1rem}.help .second{flex:0 0 32%}
"""


def _page(title: str, body: str, status: int = 200, bank: bool = False) -> HTMLResponse:
    company = html.escape(config.COMPANY_NAME)
    nonce = secrets.token_urlsafe(16)
    script = f'<script src="{REVOLUT_JS}"></script><script nonce="{nonce}">{BANK_JS}</script>' if bank else ""
    return HTMLResponse(status_code=status, headers=_bank_headers(nonce) if bank else HEADERS, content=(
        '<!doctype html><html lang="it"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{html.escape(title)}</title>"
        f'<meta property="og:title" content="{company}"><meta property="og:description" content="Pagamento fatture">'
        f"<style>{STYLE}</style></head><body><main><p class=\"brand\">{company}</p>{body}</main>{script}</body></html>"))


def _buttons(code: str, amount: str, key: Optional[str], bank_failed: bool = False) -> str:
    """Con la chiave pubblica: prima la banca, che costa meno, poi la carta.
    Chi torna dalla banca senza aver pagato trova la carta per prima."""
    if not key:
        return (f'<form method="post" action="/p/{code}/paga"><button type="submit">Paga {amount}</button></form>'
                '<p class="hint">Si apre la pagina sicura di Revolut: pagate dalla vostra banca o con carta.</p>')

    def bank(label: str, look: str = "") -> str:
        return (f'<form id="banca" method="post" action="/p/{code}/paga" data-page="/p/{code}" data-key="{html.escape(key)}">'
                f'<button type="submit"{look}>{label}</button></form>')

    def card(label: str, look: str = "") -> str:
        return f'<form id="carta" method="post" action="/p/{code}/paga"><button type="submit"{look}>{label}</button></form>'

    second = ' class="second"'
    pair = (card(f"Paga {amount} con carta") + bank("Riprova dalla banca", second) if bank_failed
            else bank(f"Paga {amount} dalla banca") + card("Paga con carta", second))
    return (
        f'{pair}<p class="hint">Dalla banca: scegliete la vostra e confermate nella sua app. Il pagamento è gestito da Revolut.</p>'
        '<section class="help" id="aiuto-banca" aria-label="Aiuto per il pagamento dalla banca" hidden><div>'
        "<p><strong>La vostra banca non c\u2019è o dà errore?</strong> Probabilmente non supporta il collegamento diretto. Potete pagare con carta.</p>"
        '<div class="pair"><button type="button" id="usa-carta">Paga con carta</button>'
        '<button type="button" class="second" id="chiudi-banca">Chiudi</button></div></div></section>')


BANK_FAILED = ('<p class="note" role="status"><strong>Il pagamento dalla banca non è andato a buon fine?</strong> '
               "Alcune banche non supportano il collegamento diretto. Potete pagare con carta{other}.</p>")


def _contact() -> str:
    address = html.escape(config.REMINDER_EMAIL_REPLY_TO)
    return f'<a href="mailto:{address}">{address}</a>'


def _other_ways(invoices: List[Invoice]) -> str:
    numbers = ", ".join(html.escape(invoice_label(i.invoice_number)) for i in invoices)
    return (
        '<section class="other"><h2>Con bonifico</h2>'
        f'<p>IBAN <span class="iban">{html.escape(config.COMPANY_IBAN)}</span>, intestato a {html.escape(config.COMPANY_NAME.rstrip("."))}. '
        f"Causale: {'fattura' if len(invoices) == 1 else 'fatture'} {numbers}.</p>"
        "<h2>Avete già pagato?</h2>"
        f"<p>Non pagate di nuovo: scriveteci a {_contact()}.</p></section>")


def _rows(invoices: List[Invoice]) -> str:
    return "<table>" + "".join(
        f"<tr><td>Fattura {html.escape(invoice_label(i.invoice_number))}<span class=\"when\">"
        + (f"scadenza {fmt_date(i.due_date)}" if i.due_date and (i.due_date_source or "real") == "real" else f"del {fmt_date(i.issue_date)}")
        + f"</span></td><td>{fmt_eur(i.amount_due)}</td></tr>" for i in invoices) + "</table>"


def _gone() -> HTMLResponse:
    return _page("Link non attivo", (
        '<div class="sheet"><h1>Questo link non è più attivo</h1>'
        f'<p class="hint">Per il pagamento scriveteci a {_contact()}.</p></div>'), 404)


def _example() -> HTMLResponse:
    return _page("Link di esempio", (
        '<div class="sheet"><h1>Link di esempio</h1>'
        '<p class="hint">Qui il cliente trova le sue fatture, il totale e il pulsante per pagare.</p></div>'))


def _link(session: Session, code: str) -> Optional[PaymentLink]:
    if not CODE.match(code or ""):
        return None
    link = session.query(PaymentLink).filter(PaymentLink.code == code).first()
    return link if link is not None and not pay.expired(link) else None


def _refresh_open_orders(session: Session, link: PaymentLink) -> bool:
    """Chi torna dalla pagina di Revolut deve leggere com'è andata, adesso.
    True se un pagamento è appena stato confermato."""
    orders = session.query(PaymentOrder).filter(
        PaymentOrder.link_id == link.id, PaymentOrder.state.in_(pay.OPEN_STATES)).all()
    if not orders or not pay.has_key(session):
        return False
    try:
        with pay.client_for(session) as client:
            for order in orders:
                pay.refresh_order(session, order, client)
    except RevolutError as e:
        session.rollback()
        logger.warning("Pagina di pagamento, ordine non riletto: %s", e)
        return False
    return any(o.state == "completed" for o in orders)


def _render(session: Session, link: PaymentLink, trouble: str = "", bank_failed: bool = False) -> HTMLResponse:
    customer = session.get(Customer, link.customer_id)
    name = html.escape(customer.ragione_sociale if customer else "")
    now = pay.situation(session, link)
    due, moving, settled = now["due"], now["moving"], now["settled"]
    note = f'<p class="note" role="alert">{html.escape(trouble)}</p>' if trouble else ""
    paid_here = session.query(PaymentOrder).filter(
        PaymentOrder.link_id == link.id, PaymentOrder.state == "completed").first() is not None
    if paid_here:
        note += '<p class="note good" role="status">Pagamento ricevuto, grazie.</p>'
    if moving:
        note += ('<p class="note" role="status">Pagamento in corso: la vostra banca lo sta confermando. '
                 "Può servire un giorno lavorativo, non pagate di nuovo.</p>")
    if not due:
        head = "Pagamento in attesa di conferma" if moving else "Non risulta nulla da pagare"
        return _page("Pagamento", f'{note}<div class="sheet"><h1>{head}</h1><p class="hint">{name}</p>'
                                  f"{_rows(moving) if moving else ''}</div>"
                                  f'<section class="other"><p>Per chiarimenti scriveteci a {_contact()}.</p></section>')
    total = sum(pay.cents(i.amount_due) for i in due)
    online = pay.links_enabled(session) and total <= pay.MAX_CENTS
    key = pay.bank_key(session) if online else None
    bank_failed = bank_failed and bool(key)
    if bank_failed:
        note += BANK_FAILED.format(other=", oppure con il bonifico qui sotto")
    action = _buttons(link.code, fmt_eur(pay.euros(total)), key, bank_failed) if online else ""
    done = (f'<p class="hint">Già a posto: {", ".join(html.escape(invoice_label(i.invoice_number)) for i in settled)}.</p>') if settled else ""
    count = "1 fattura da pagare" if len(due) == 1 else f"{len(due)} fatture da pagare"
    return _page("Pagamento fatture", (
        f'{note}<div class="sheet"><h1>{name}<br>{count}</h1><div class="total">{fmt_eur(pay.euros(total))}</div>'
        f"{_rows(due)}{done}{action}</div>{_other_ways(due)}"), bank=bool(key))


def _trial_page(session: Session, trial: dict, bank_failed: bool = False) -> HTMLResponse:
    """La prova da 1 € aperta da Sistema: gli stessi pulsanti di un cliente."""
    try:
        trial = pay.check_trial(session) or trial
    except RevolutError as e:
        session.rollback()
        logger.warning("Prova non riletta: %s", e)
    amount = fmt_eur(pay.euros(pay.TRIAL_CENTS))
    if trial["state"] != "pending":
        said = {"completed": "Pagamento ricevuto, grazie.", "processing": "Pagamento in corso: la banca lo sta confermando.",
                "authorised": "Pagamento in corso: la banca lo sta confermando."}.get(trial["state"], "Questa prova non è più attiva.")
        return _page("Prova", f'<p class="note good" role="status">{said}</p><div class="sheet"><h1>Prova del pagamento online</h1>'
                              f'<div class="total">{amount}</div><p class="hint">Tornate alla pagina Sistema per l\u2019esito.</p></div>')
    key = pay.bank_key(session)
    bank_failed = bank_failed and bool(key)
    return _page("Prova", (BANK_FAILED.format(other="") if bank_failed else "")
                 + f'<div class="sheet"><h1>Prova del pagamento online</h1><div class="total">{amount}</div>'
                   f"{_buttons(trial['code'], amount, key, bank_failed)}</div>", bank=bool(key))


@router.get("/p/{code}", response_class=HTMLResponse, include_in_schema=False)
def show(code: str, request: Request, background_tasks: BackgroundTasks, session: Session = Depends(get_session)):
    if code == pay.EXAMPLE_CODE:
        return _example()
    bank_failed = request.query_params.get("esito") == "banca"
    trial = pay.trial_for(session, code)
    if trial:
        return _trial_page(session, trial, bank_failed)
    link = _link(session, code)
    if link is None:
        return _gone()
    if _refresh_open_orders(session, link):
        background_tasks.add_task(_after_payments)
    if not PREVIEW_BOTS.search(request.headers.get("user-agent") or ""):
        pay.note_opened(session, link)
    page = _render(session, link, bank_failed=bank_failed)
    page.background = background_tasks
    return page


@router.post("/p/{code}/paga", include_in_schema=False)
def go_to_payment(code: str, request: Request, session: Session = Depends(get_session)):
    """Il modulo porta alla pagina di Revolut; il riquadro della banca chiede
    JSON e riceve il codice dell'ordine (null: non c'è più nulla da pagare)."""
    widget = "application/json" in (request.headers.get("accept") or "")
    trial = pay.trial_for(session, code)
    link = None if trial else _link(session, code)
    if link is None and not trial:
        return _gone()
    try:
        url = trial["url"] if trial else pay.start_payment(session, link)
        if trial and trial["state"] != "pending":
            raise pay.PaymentProblem("Prova già conclusa")
    except pay.PaymentProblem:
        session.rollback()
        return JSONResponse({"token": None}, headers=HEADERS) if widget else RedirectResponse(
            f"/p/{code}", status_code=303, headers=HEADERS)   # la pagina dice com'è adesso
    except RevolutError as e:
        session.rollback()
        logger.error("Ordine Revolut non creato: %s", e)
        pay.note_health(session, e)
        session.commit()
        if widget:
            return JSONResponse({"token": None}, status_code=502, headers=HEADERS)
        return _render(session, link, "Il pagamento online non risponde in questo momento. Riprovate tra poco o usate il bonifico.")
    if widget:
        return JSONResponse({"token": pay.checkout_token(url)}, headers=HEADERS)
    return RedirectResponse(url, status_code=303, headers=HEADERS)


# ── Avvisi di Revolut ─────────────────────────────────────────────────

def _after_payments() -> None:
    session = get_session_direct()
    try:
        pay.after_payments(session)
    finally:
        session.close()


def _on_order_event(revolut_id: str) -> None:
    session = get_session_direct()
    try:
        order = pay.find_order(session, revolut_id)
        if order is None:                # la prova da 1 €; gli altri pagamenti dell'azienda non ci riguardano
            pay.trial_notice(session, revolut_id)
        else:
            pay.refresh_order(session, order)
            pay.after_payments(session)
    except Exception as e:
        session.rollback()
        logger.error("Avviso Revolut non elaborato (%s): lo riprende il controllo periodico", type(e).__name__)
    finally:
        session.close()


def _webhook_secret() -> Optional[str]:
    session = get_session_direct()
    try:
        acc = pay.account(session)
        return secret_box.unseal(pay.SECRET_PURPOSE, acc.webhook_secret_enc) if acc else None
    except Exception as e:
        logger.error("Segreto degli avvisi Revolut non leggibile (%s)", type(e).__name__)
        return None
    finally:
        session.close()


@router.post("/api/revolut/webhook", include_in_schema=False)
async def webhook(request: Request, background_tasks: BackgroundTasks):
    """Solo un campanello: firma valida → si rilegge l'ordine da Revolut."""
    body = await request.body()
    if len(body) > 20_000:
        return Response(status_code=401)
    # La lettura dal database non deve fermare il resto del server (la
    # pagina è pubblica): va in un thread a parte.
    secret = await run_in_threadpool(_webhook_secret)
    if not secret or not signature_ok(
            secret, request.headers.get("revolut-request-timestamp", ""), request.headers.get("revolut-signature", ""), body):
        return Response(status_code=401)
    try:
        order_id = str(json.loads(body).get("order_id") or "")
    except (ValueError, AttributeError):
        order_id = ""
    if order_id:
        background_tasks.add_task(_on_order_event, order_id)
    return Response(status_code=204)

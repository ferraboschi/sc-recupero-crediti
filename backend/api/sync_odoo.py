"""Fatture da Odoo — la seconda fonte, accanto a FatturaPro.

Decisione owner 31/12/2026: dal 1° gennaio 2027 ordini B2B, fatture e incassi
vivono in Odoo; le fatture VECCHIE ancora aperte restano su FatturaPro (lì si
continuano a registrare gli incassi finché si esauriscono). Recupero legge
quindi DUE fonti che non si toccano mai: ogni riga porta la sua
(``source_platform``: «fatturapro» o «odoo») e ogni regola di chiusura guarda
solo le righe della propria fonte.

LE REGOLE, per una fattura di Odoo:

- QUALI. Fatture cliente (``out_invoice``) CONFERMATE, dei registri di vendita
  elencati in ``ODOO_INVOICE_JOURNALS``, con data fattura da
  ``ODOO_INVOICES_FROM`` in poi (quelle di prima vivono su FatturaPro: mai la
  stessa fattura da due fonti), in euro, con un residuo aperto. Le note di
  credito non entrano come righe: riducono il residuo della fattura solo
  quando in Odoo sono RICONCILIATE con lei; lo stesso vale per un incasso
  registrato ma non ancora abbinato alla fattura (il residuo resta pieno).
- SDI. Stessa regola di FatturaPro (owner): entra solo una fattura che lo SDI
  ha consegnato o di cui ha dichiarato la mancata consegna. Non trasmessa, in
  elaborazione o scartata resta fuori — CONTATA, mai in silenzio — e rientra
  da sola quando lo stato cambia.
- IMPORTO E SCADENZA. Il residuo è quello di Odoo (un incasso parziale lo
  abbassa). La scadenza è la più vecchia rata ancora aperta: è un dato vero.
- PAGATA. Non si deduce da un'assenza: si RILEGGE la fattura in Odoo. Residuo
  zero = pagata (subito: è un fatto). Stornata per intero da una nota di
  credito = annullata, non incassata. Tornata in bozza, annullata o non più
  esistente = annullata, ma solo alla SECONDA lettura consecutiva (una
  fattura riaperta per una correzione torna confermata dopo pochi minuti);
  nel frattempo nessuna email la cita. Una fattura che Odoo non restituisce
  PIÙ DEL TUTTO non si annulla mai da sola: da qui non si distingue una
  fattura cancellata da una chiave che ha perso i permessi o punta al
  database sbagliato. Resta «in verifica», fuori dalle email, e Sistema lo
  segnala finché una persona non guarda (e, se serve, la chiude a mano).
- CONTATTI. Telefono ed email dei clienti NON si prendono da Odoo: restano
  quelli che Recupero ha già (decisione da prendere con l'owner).
- NEL DUBBIO NIENTE. Con una lettura incompleta o fallita non si chiude e non
  si annulla nulla; ciò che è stato letto si aggiorna. Lo stato dell'ultima
  lettura è in ``sync_state`` (chiave ``invoices_odoo``): le email automatiche
  non scrivono per una fattura di Odoo se quella lettura non è riuscita,
  completa e recente (``engine/odoo_gate.py``).

Qui non si scrive MAI su Odoo.
"""
import logging
import re
from datetime import date, datetime
from typing import Any, Dict, Iterable, List, Optional

from backend.config import config
from backend.connectors.odoo import OdooConnector, OdooError, odoo_configured
from backend.database import Invoice
from backend.engine.sdi import SDI_FINAL_OK

logger = logging.getLogger(__name__)

SOURCE = "odoo"
STATE_KEY = "invoices_odoo"
# Letture consecutive complete prima di annullare una fattura che in Odoo non
# è più confermata (bozza, annullata, cancellata).
GONE_STREAK = 2
# Un riferimento d'ordine si mostra solo se è UNO e semplice («S00042»).
_ORDER_RE = re.compile(r"^[A-Za-z0-9/_\-]{1,24}$")
# Prefisso dell'ordine di Odoo nel campo d'aggancio ordini: la riga è già
# agganciata, l'abbinamento per importo con gli ordini Shopify la salta.
ORDER_ID_PREFIX = "odoo:"

_SDI_FROM_ODOO = {
    "forwarded": "consegnata",
    "accepted_by_pa_partner": "consegnata",
    "accepted_by_pa_partner_after_expiry": "consegnata",
    "forward_failed": "mancata_consegna",
    "rejected": "scartata",
    "rejected_by_pa_partner": "scartata",
    "being_sent": "sent",
    "requires_user_signature": "sent",
    "processing": "sent",
    "forward_attempt": "sent",
}
NOT_SENT = "not_sent"

_MOVE_FIELDS = [
    "name", "state", "move_type", "invoice_date", "invoice_date_due", "amount_total",
    "amount_residual", "payment_state", "invoice_origin", "l10n_it_edi_state",
    "commercial_partner_id", "currency_id",
]


def invoices_from(cfg=None) -> Optional[date]:
    """Il primo giorno di fattura che si legge da Odoo; None = valore non
    leggibile (il passo si ferma: meglio niente che anche le fatture vecchie)."""
    raw = str(getattr(cfg or config, "ODOO_INVOICES_FROM", "") or "").strip()
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def journal_codes(cfg=None) -> List[str]:
    raw = str(getattr(cfg or config, "ODOO_INVOICE_JOURNALS", "") or "")
    return [c.strip() for c in raw.split(",") if c.strip()]


def sdi_state_from_odoo(value) -> str:
    """Lo stato SDI di Odoo nelle parole di Recupero. Vuoto = mai trasmessa;
    un valore che non conosciamo vale «in elaborazione» (non entra, si conta)."""
    if not value:
        return NOT_SENT
    return _SDI_FROM_ODOO.get(str(value), "sent")


def _m2o_id(value) -> Optional[int]:
    if isinstance(value, (list, tuple)) and value and isinstance(value[0], int):
        return value[0]
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _m2o_name(value) -> str:
    return str(value[1]) if isinstance(value, (list, tuple)) and len(value) > 1 and value[1] else ""


def _to_date(value) -> Optional[date]:
    if not value or not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _money(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value), 2)


def _chunks(items: List[int], size: int = 200) -> Iterable[List[int]]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


# ── Lettura ───────────────────────────────────────────────────────────

def _oldest_due(lines: List[dict], due_by_move: Dict[int, date]) -> None:
    """La rata ancora aperta più vecchia di ogni fattura."""
    for line in lines:
        mid, due = _m2o_id(line.get("move_id")), _to_date(line.get("date_maturity"))
        residual = _money(line.get("amount_residual"))
        if mid is None or due is None or residual is None or residual <= 0:
            continue
        if mid not in due_by_move or due < due_by_move[mid]:
            due_by_move[mid] = due


def fetch_snapshot(connector, codes: List[str], known_ids: Iterable[int], since: Optional[date] = None) -> Dict[str, Any]:
    """Ciò che serve di Odoo, in una fotografia: le fatture aperte, la rata
    aperta più vecchia di ciascuna, le schede dei clienti e lo stato ATTUALE
    delle fatture che conosciamo come aperte ma non sono più nell'elenco."""
    complete = True
    domain = [
        ["move_type", "=", "out_invoice"], ["state", "=", "posted"],
        ["journal_id.code", "in", codes], ["amount_residual", ">", 0],
    ]
    if since is not None:
        domain.append(["invoice_date", ">=", since.isoformat()])
    open_moves, ok = connector.search_all("account.move", domain, _MOVE_FIELDS)
    complete = complete and ok
    open_ids = [m["id"] for m in open_moves if isinstance(m.get("id"), int)]

    due_by_move: Dict[int, date] = {}
    for chunk in _chunks(open_ids):
        lines, ok = connector.search_all("account.move.line", [
            ["move_id", "in", chunk], ["account_type", "=", "asset_receivable"],
            ["reconciled", "=", False],
        ], ["move_id", "date_maturity", "amount_residual"])
        complete = complete and ok
        _oldest_due(lines, due_by_move)

    partner_ids = sorted({pid for pid in (_m2o_id(m.get("commercial_partner_id")) for m in open_moves) if pid})
    partners: Dict[int, dict] = {}
    for chunk in _chunks(partner_ids):
        # Una scheda archiviata resta l'intestataria della sua fattura.
        rows, ok = connector.search_all(
            "res.partner", [["id", "in", chunk]], ["name", "vat", "phone", "email"],
            context={"active_test": False},
        )
        complete = complete and ok
        for row in rows:
            partners[row["id"]] = row

    others: Dict[int, dict] = {}
    missing = sorted({int(i) for i in known_ids} - set(open_ids))
    for chunk in _chunks(missing):
        rows, ok = connector.search_all("account.move", [["id", "in", chunk]], _MOVE_FIELDS)
        complete = complete and ok
        for row in rows:
            others[row["id"]] = row

    still_open = [mid for mid, row in others.items()
                  if row.get("state") == "posted" and (_money(row.get("amount_residual")) or 0) > 0]
    for chunk in _chunks(sorted(still_open)):
        lines, ok = connector.search_all("account.move.line", [
            ["move_id", "in", chunk], ["account_type", "=", "asset_receivable"],
            ["reconciled", "=", False],
        ], ["move_id", "date_maturity", "amount_residual"])
        complete = complete and ok
        _oldest_due(lines, due_by_move)

    # Fatture aperte dello stesso registro con data PRIMA dell'inizio: non
    # entrano (vivono su FatturaPro) ma si contano, mai in silenzio.
    before_cutoff = None
    if since is not None:
        before_cutoff = connector.search_count("account.move", domain[:4] + [["invoice_date", "<", since.isoformat()]])

    return {"open": open_moves, "due_by_move": due_by_move, "partners": partners,
            "others": others, "complete": complete, "before_cutoff": before_cutoff}


# ── Applicazione (nessuna rete: solo la fotografia e il database) ─────

def _mark_paid(inv: Invoice, now: datetime) -> None:
    # Il residuo va fotografato PRIMA di azzerarlo: è l'importo rientrato.
    inv.amount_due_at_paid = inv.amount_due
    inv.paid_at = now
    inv.status = "paid"
    inv.payment_pending = None
    inv.bounced_at = None
    inv.bounced_note = None
    inv.amount_due = 0
    inv.days_overdue = 0
    inv.missing_streak = 0
    inv.updated_at = now


def _fill_from_move(inv: Invoice, move: dict, snap: Dict[str, Any]) -> None:
    """I dati di Odoo sulla riga. La scadenza è la rata aperta più vecchia;
    la «scadenza della fattura» di Odoo (che con più rate non è la prima) vale
    solo per una riga che non ne ha ancora una."""
    total, residual = _money(move.get("amount_total")), _money(move.get("amount_residual"))
    if total is not None:
        inv.amount = total
    if residual is not None:
        inv.amount_due = residual
    if move.get("name"):
        inv.invoice_number = str(move["name"])
    issue = _to_date(move.get("invoice_date"))
    if issue:
        inv.issue_date = issue
    due = (snap.get("due_by_move") or {}).get(move["id"])
    if due is None and (inv.due_date is None or (inv.due_date_source or "assumed") != "real"):
        due = _to_date(move.get("invoice_date_due"))
        issue_day = _to_date(move.get("invoice_date")) or inv.issue_date
        if due and issue_day and due < issue_day:
            due = None      # una scadenza prima dell'emissione non è un dato: resta stimata
    if due:
        inv.due_date = due
        inv.due_date_source = "real"
    partner = (snap.get("partners") or {}).get(_m2o_id(move.get("commercial_partner_id")) or 0) or {}
    name = str(partner.get("name") or "").strip() or _m2o_name(move.get("commercial_partner_id")).strip()
    if name:
        # Mai sovrascrivere il nome con un valore vuoto: è l'evidenza dell'audit.
        inv.customer_name_raw = name
    if partner.get("vat"):
        inv.customer_piva_raw = str(partner["vat"]).strip()
    origin = str(move.get("invoice_origin") or "").strip()
    if _ORDER_RE.fullmatch(origin) and not inv.shopify_order_id:
        inv.shopify_order_id = f"{ORDER_ID_PREFIX}{origin}"
        inv.shopify_order_number = origin


def apply_snapshot(session, snap: Dict[str, Any], now: Optional[datetime] = None) -> Dict[str, Any]:
    """Porta la fotografia nel database. Non fa commit (lo fa chi chiama)."""
    from backend.api.sync import _flag_reopened_after_payment, _reactivate_invoice, _void_invoice

    now = now or datetime.utcnow()
    complete = bool(snap.get("complete"))
    out = {
        "created": 0, "updated": 0, "paid_detected": 0, "voided": 0, "reactivated": 0,
        "reopened": 0, "skipped_not_sent": 0, "skipped_pending": 0, "skipped_scartata": 0,
        "skipped_currency": 0, "skipped_unreadable": 0, "awaiting_confirmation": 0,
        "open_in_odoo": len(snap.get("open") or []),
    }
    out["duplicates_voided"] = 0
    out["gone_unconfirmed"] = 0
    out["before_cutoff"] = snap.get("before_cutoff")
    by_source: Dict[str, Invoice] = {}
    for row in session.query(Invoice).filter(Invoice.source_platform == SOURCE).order_by(Invoice.id.asc()).all():
        if not row.source_id:
            continue
        first = by_source.setdefault(str(row.source_id), row)
        if first is not row and first.status == "void" and row.status != "void":
            by_source[str(row.source_id)] = row      # vale la prima riga NON annullata
            continue
        if first is not row and row.status not in ("paid", "void"):
            # La stessa fattura di Odoo due volte: vale la prima riga, l'altra
            # non deve restare un credito aperto che nessuno aggiorna.
            if _void_invoice(session, row, "riga doppia della stessa fattura di Odoo"):
                out["duplicates_voided"] += 1

    seen = set()
    for move in snap.get("open") or []:
        mid = move.get("id")
        residual = _money(move.get("amount_residual"))
        if isinstance(mid, int) and not isinstance(mid, bool):
            # Vista nell'elenco: comunque vada, non è «sparita».
            seen.add(str(mid))
        if not isinstance(mid, int) or not move.get("name") or residual is None or residual <= 0:
            out["skipped_unreadable"] += 1
            continue
        if _m2o_name(move.get("currency_id")).upper() not in ("EUR", ""):
            out["skipped_currency"] += 1
            continue
        sdi = sdi_state_from_odoo(move.get("l10n_it_edi_state"))
        existing = by_source.get(str(mid))
        if existing is None:
            if sdi not in SDI_FINAL_OK:
                key = {"scartata": "skipped_scartata", NOT_SENT: "skipped_not_sent"}.get(sdi, "skipped_pending")
                out[key] += 1
                continue
            inv = Invoice(
                invoice_number=str(move["name"]), amount=_money(move.get("amount_total")) or residual,
                amount_due=residual, source_platform=SOURCE, source_id=str(mid), status="open",
                sdi_state=sdi, sdi_checked_at=now, doc_id_verified=True, missing_streak=0,
            )
            _fill_from_move(inv, move, snap)
            session.add(inv)
            by_source[str(mid)] = inv
            out["created"] += 1
            continue

        if sdi == "scartata":
            if existing.status not in ("void", "paid"):
                if _void_invoice(session, existing, "scartata dallo SDI (Odoo)", "scartata"):
                    out["voided"] += 1
            existing.missing_streak = 0
            continue
        if existing.status == "void":
            if sdi not in SDI_FINAL_OK:
                continue
            _reactivate_invoice(existing, sdi)
            out["reactivated"] += 1
        elif existing.status == "paid":
            # Odoo la mostra di nuovo aperta (incasso tolto o riconciliazione
            # disfatta): non era pagata, e non deve restare nel recuperato.
            existing.status = "open"
            existing.paid_at = None
            existing.amount_due_at_paid = None
            _flag_reopened_after_payment(session, existing)
            out["reopened"] += 1
        if sdi in SDI_FINAL_OK:
            existing.sdi_state = sdi
            existing.sdi_checked_at = now
        _fill_from_move(existing, move, snap)
        existing.missing_streak = 0
        existing.updated_at = now
        out["updated"] += 1

    # Le fatture che conosciamo aperte e che non sono più nell'elenco: si
    # decide sullo stato che Odoo ne dà ADESSO, mai sull'assenza.
    if complete:
        others = snap.get("others") or {}
        pending = [(key, inv) for key, inv in by_source.items() if key not in seen and inv.status not in ("paid", "void")]
        for key, inv in pending:
            move = others.get(int(key)) if key.isdigit() else None
            if move is None:
                # Odoo non la restituisce più del tutto. Da qui non si può
                # distinguere una fattura cancellata da una chiave che ha perso
                # i permessi: resta «in verifica» (fuori dalle email), MAI
                # annullata da sola. Decide una persona; Sistema lo segnala.
                inv.missing_streak = max(inv.missing_streak or 0, 1)
                out["gone_unconfirmed"] += 1
                continue
            else:
                state = move.get("state")
                residual = _money(move.get("amount_residual"))
                if state == "posted" and move.get("move_type") == "out_invoice":
                    if residual is None:
                        out["skipped_unreadable"] += 1      # non leggibile: nessuna decisione
                        continue
                    if residual > 0 and sdi_state_from_odoo(move.get("l10n_it_edi_state")) == "scartata":
                        if _void_invoice(session, inv, "scartata dallo SDI (Odoo)", "scartata"):
                            out["voided"] += 1
                        continue
                    if residual > 0:
                        # Confermata e ancora aperta ma fuori dall'elenco (registro
                        # cambiato, nata fra una lettura e l'altra): resta aperta,
                        # con i dati di ADESSO.
                        _fill_from_move(inv, move, snap)
                        inv.missing_streak = 0
                        inv.updated_at = now
                        out["updated"] += 1
                        continue
                    if move.get("payment_state") == "reversed":
                        if _void_invoice(session, inv, "stornata per intero da una nota di credito (Odoo): non incassata"):
                            out["voided"] += 1
                        continue
                    _mark_paid(inv, now)
                    out["paid_detected"] += 1
                    logger.info("Odoo: fattura %s pagata (residuo zero in Odoo)", inv.invoice_number)
                    continue
            streak = (inv.missing_streak or 0) + 1
            if streak >= GONE_STREAK:
                if _void_invoice(session, inv, "non più confermata in Odoo (riportata in bozza o annullata)"):
                    out["voided"] += 1
            else:
                inv.missing_streak = streak
                out["awaiting_confirmation"] += 1
    return out


# ── Il passo del sync ─────────────────────────────────────────────────

def sync_odoo_invoices_task(connector=None, cfg=None) -> Dict[str, Any]:
    """Un giro: legge, applica, registra l'esito. Mai un'eccezione verso il
    sync: un errore di Odoo non deve fermare FatturaPro né il resto."""
    from backend.api.sync import _persist_sync_status
    from backend.database import get_session_direct

    cfg = cfg or config
    result: Dict[str, Any] = {"configured": odoo_configured(cfg), "success": False, "partial": False, "error": None}
    if not result["configured"]:
        result["error"] = "non configurato (ODOO_URL / ODOO_API_KEY)"
        _persist_sync_status(STATE_KEY, result)
        return result
    codes = journal_codes(cfg)
    result["journals"] = codes
    if not codes:
        result["error"] = "nessun registro di vendita indicato (ODOO_INVOICE_JOURNALS)"
        _persist_sync_status(STATE_KEY, result)
        return result

    since = invoices_from(cfg)
    result["invoices_from"] = since.isoformat() if since else None
    if since is None:
        result["error"] = "data d'inizio non leggibile (ODOO_INVOICES_FROM, formato AAAA-MM-GG)"
        _persist_sync_status(STATE_KEY, result)
        return result

    session = get_session_direct()
    own = connector is None
    try:
        connector = connector or OdooConnector(cfg=cfg)
        known = [
            int(sid) for (sid,) in session.query(Invoice.source_id).filter(
                Invoice.source_platform == SOURCE, Invoice.status.notin_(("paid", "void")),
            ).all() if sid and str(sid).isdigit()
        ]
        snap = fetch_snapshot(connector, codes, known, since)
        result.update(apply_snapshot(session, snap))
        session.commit()
        # Giorni di ritardo subito giusti anche per le righe appena entrate
        # (il ricalcolo generale è già passato col giro di FatturaPro).
        from backend.api.sync import _recalculate_days_overdue
        _recalculate_days_overdue(session)
        result["partial"] = not snap["complete"]
        result["success"] = True
    except OdooError as e:
        session.rollback()
        result["error"] = str(e)
        logger.error("Odoo: lettura fatture non riuscita (%s)", e)
    except Exception as e:  # il sync prosegue comunque
        session.rollback()
        result["error"] = f"errore inatteso ({type(e).__name__})"
        logger.error("Odoo: giro fatture interrotto (%s)", type(e).__name__)
    finally:
        session.close()
        if own and connector is not None:
            connector.close()
    _persist_sync_status(STATE_KEY, result)
    return result

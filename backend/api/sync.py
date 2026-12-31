"""Sync API endpoints for manual trigger of data synchronization.

Pipeline (ordine vincolante — vedi design luglio 2026):
1. invoices    — fetch FatturaPro (+ enrichment P.IVA/scadenze), payment
                 detection SOLO se il fetch è completo (mai su fetch parziale)
2. customers   — sync clienti da Shopify
3. matching    — abbinamenti sicuri + suggerimenti in quarantena
4. auto-create — crea clienti SOLO per fatture senza alcun candidato
                 (dopo il matching, mai prima: altrimenti la quarantena
                 non vede mai le fatture e nascono clienti duplicati)
5. order matching — aggancio ordini Shopify
6. cases       — lifecycle pratiche (apertura/aggancio/chiusura; chiusure
                 saltate se il fetch fatture era parziale)
"""

import logging
import csv
import threading
from collections import defaultdict, Counter
from io import StringIO
from fastapi import APIRouter, BackgroundTasks, UploadFile, File
from datetime import datetime, date, timedelta

from backend.database import (
    get_session_direct, ActivityLog,
    Invoice, Customer, SyncState,
)
from backend.connectors.fatturapro import FatturaProConnector
from backend.engine.sdi import SDI_FINAL_OK, sdi_state_from_notifications
from backend.database import RecoveryActionInvoice
from backend.connectors.shopify import ShopifyConnector
from backend.engine.matching import run_matching
from backend.engine.cases import update_case_lifecycle
from backend.engine.piva import validate_piva
from backend.engine.merge import names_correspond
from backend.scheduler import get_scheduler_status
from backend.config import config
from backend.engine.normalizer import normalize_ragione_sociale, name_similarity_score

logger = logging.getLogger(__name__)

# Payment detection per assenza: quante volte consecutive una fattura deve
# mancare da un fetch COMPLETO prima di essere marcata pagata. Con 1 sola
# assenza, una riga persa silenziosamente dal fetch diventava una falsa
# "pagata" e spariva da tutti i conteggi scadute.
PAID_ABSENCE_STREAK = 2

# Finestra massima |data fattura − data ordine| per l'aggancio
# ordine→fattura. I 30 giorni originali erano troppo stretti: qui si
# lavora su crediti VECCHI e sui pre-order sake la fattura arriva anche
# mesi dopo l'ordine.
ORDER_MATCH_MAX_DAYS = 90

# Cap dei near-miss riportati nel result dell'order matching: il result
# viene persistito in sync_state, non deve gonfiarsi senza limite.
ORDER_MATCH_MAX_NEAR_MISSES = 50
router = APIRouter()

# Sync mutex to prevent concurrent syncs — used by ALL sync operations
# (full sync, individual invoice/customer/matching syncs)
_sync_lock = threading.Lock()

# Track last sync results
_sync_status = {
    "invoices": {"last_sync": None, "result": None},
    "invoices_odoo": {"last_sync": None, "result": None},
    "customers": {"last_sync": None, "result": None},
    "matching": {"last_sync": None, "result": None},
    "auto_create": {"last_sync": None, "result": None},
    "order_matching": {"last_sync": None, "result": None},
    "cases": {"last_sync": None, "result": None},
}

_sync_loaded = False

# Tracker di PROGRESSO live del full sync (solo in memoria: una sola istanza
# Render). Lo legge GET /sync/status → la Dashboard mostra il passo corrente
# sotto il pulsante Sincronizza, così l'operatore non resta minuti davanti a
# un messaggio statico che sembra rotto. Non viene persistito: a un riavvio si
# riparte da running=False e va benissimo (nessun sync è in corso).
_sync_progress = {
    "running": False,
    "step_key": None,
    "step_label": None,
    "step_index": 0,
    "total_steps": 0,
    "started_at": None,
    "updated_at": None,
    "manual": False,
    "include_order_matching": True,
}


def _set_progress(step_key: str, label: str, index: int, total: int):
    """Segna il passo CORRENTE del full sync (prima di eseguirlo)."""
    _sync_progress["step_key"] = step_key
    _sync_progress["step_label"] = label
    _sync_progress["step_index"] = index
    _sync_progress["total_steps"] = total
    _sync_progress["updated_at"] = datetime.utcnow().isoformat()


def _clear_progress():
    """Chiude il progresso: running=False. Chiamato SEMPRE nel finally del
    full sync — anche se un passo esplode a metà — così la Dashboard smette
    di attendere e mostra l'esito invece di restare bloccata."""
    _sync_progress["running"] = False
    _sync_progress["step_key"] = None
    _sync_progress["step_label"] = None
    _sync_progress["updated_at"] = datetime.utcnow().isoformat()


def _load_sync_state():
    """Load persisted sync state from DB on first access."""
    global _sync_loaded
    if _sync_loaded:
        return
    try:
        session = get_session_direct()
        rows = session.query(SyncState).all()
        for row in rows:
            if row.key in _sync_status:
                _sync_status[row.key]["last_sync"] = row.last_sync.isoformat() if row.last_sync else None
                _sync_status[row.key]["result"] = row.result
        session.close()
        _sync_loaded = True
        logger.info("Loaded persisted sync state from DB")
    except Exception as e:
        logger.warning(f"Could not load sync state from DB: {e}")
        _sync_loaded = True  # Don't retry on every call


def _persist_sync_status(key: str, result: dict):
    """Update in-memory sync status AND persist to DB."""
    now = datetime.utcnow()
    if key in _sync_status:
        _sync_status[key]["last_sync"] = now.isoformat()
        _sync_status[key]["result"] = result
    try:
        session = get_session_direct()
        existing = session.query(SyncState).filter_by(key=key).first()
        if existing:
            existing.last_sync = now
            existing.result = result
            existing.updated_at = now
        else:
            session.add(SyncState(key=key, last_sync=now, result=result, updated_at=now))
        session.commit()
        session.close()
    except Exception as e:
        logger.warning(f"Could not persist sync state for {key}: {e}")


# Notifiche SDI interrogate per ciclo di sync (una chiamata per documento):
# le fatture NUOVE hanno la precedenza, poi lo storico non ancora classificato.
SDI_CHECKS_PER_RUN = 150
# Guardia anti-disastro: se in un ciclo le righe lette come BOZZA superano
# questa soglia (assoluta e in quota della lista), quasi certamente è cambiato
# il markup di FatturaPro, non la realtà → in quel ciclo la firma 'draft' non
# vale (nessun annullamento), si conta e si logga.
DRAFT_GUARD_ABS = 20
DRAFT_GUARD_SHARE = 0.05
# Stessa guardia per i numeri riassegnati (doc_id diverso): oltre soglia in
# un ciclo = markup/ordine dei link cambiato, non 20 riassegnazioni vere.
REASSIGN_GUARD_ABS = 20
# Rinumerazioni che cambiano anche il DESTINATARIO: un caso vero ne cambia
# uno o due (Cecconi/Billiken); uno sfasamento del parser (doc_id della riga
# accanto) li cambia quasi tutti → sopra soglia nessuna rinumerazione.
RENUMBER_NAME_GUARD_ABS = 5


def _void_invoice(session, inv, reason: str, sdi_state: str = None) -> bool:
    """Annulla una fattura che su FatturaPro NON esiste (più) come documento
    valido: bozza mai trasmessa, scartata dallo SDI, numero riassegnato,
    eliminata prima della trasmissione. Mai cancellata (audit): status void,
    residuo e giorni a zero → fuori da scaduto, lavorabile, dovuto e
    recuperato. Mai 'pagata': non era un credito."""
    if inv.status == "void":
        if sdi_state:
            inv.sdi_state = sdi_state
        return False
    session.add(ActivityLog(
        action="invoice_voided", entity_type="invoice", entity_id=inv.id,
        details={
            "invoice_number": inv.invoice_number, "customer_id": inv.customer_id,
            "status_was": inv.status, "amount_due_was": float(inv.amount_due or 0),
            "sdi_state": sdi_state or inv.sdi_state, "reason": reason,
        },
    ))
    if inv.payment_pending == "revolut":
        # Soldi arrivati dal link per un documento che non esiste più: la
        # riga «da registrare» passa a «da verificare», decide una persona.
        from backend.engine import online_payments
        online_payments.on_voided(session, inv)
    inv.status = "void"
    inv.amount_due = 0
    inv.days_overdue = 0
    inv.payment_pending = None
    inv.bounced_at = None
    inv.missing_streak = 0
    inv.voided_at = datetime.utcnow()
    inv.void_reason = reason
    if sdi_state:
        inv.sdi_state = sdi_state
    inv.updated_at = datetime.utcnow()
    return True


def _find_existing(session, invoice_number: str, doc_id=None):
    """Riga della piattaforma per un numero FatturaPro. Con lo stesso numero
    possono convivere una riga ANNULLATA (documento vecchio) e una attiva:
    vince l'attiva; fra le annullate quella con lo stesso doc_id (riattivabile).
    Mai una scelta casuale (.first() senza ordine)."""
    rows = session.query(Invoice).filter_by(
        invoice_number=invoice_number, source_platform="fatturapro",
    ).order_by(Invoice.id.asc()).all()
    if not rows:
        return None
    active = [r for r in rows if r.status != "void"]
    if active:
        same = [r for r in active if doc_id and r.source_id and str(r.source_id) == str(doc_id)]
        if same:
            return same[0]
        # Senza doc_id coincidente: prima una NON pagata (una pagata con lo
        # stesso numero è il fantasma da segnalare, non da aggiornare).
        unpaid = [r for r in active if r.status != "paid"]
        return (unpaid or active)[0]
    same = [r for r in rows if doc_id and r.source_id and str(r.source_id) == str(doc_id)]
    return (same or rows)[0]


def _fp_number_phrase_sync(number: str) -> str:
    """Frase di ricerca per numero su FatturaPro: il progressivo a 6+ cifre
    ('2026/00001609/SAK - Fattura' → '00001609'), altrimenti il numero grezzo."""
    import re as _re
    m = _re.search(r"\d{6,}", number or "")
    return m.group(0) if m else (number or "").strip()


def _flag_reopened_after_payment(session, inv) -> None:
    """Una fattura già data per pagata che FatturaPro RIAPRE, dopo un assegno
    o un pagamento online registrati qui: il sync non decide nulla (regola
    owner) ma lo SEGNALA con nota sulla riga, log e allerta.

    - assegno: nei fatti è un sospetto insoluto, l'operatore conferma con «Insoluto»;
    - pagamento online: i soldi sono su Revolut, è FatturaPro da guardare."""
    if inv.payment_pending_at is None or inv.payment_pending:
        return
    from backend.engine import online_payments
    online = online_payments.has_online_payment(session, inv.id)
    inv.bounced_note = online_payments.REOPEN_NOTE if online else (
        "Riaperta su FatturaPro dopo pagamento con assegno: verificare insoluto"
    )
    session.add(ActivityLog(
        action="online_riaperta" if online else "assegno_sospetto_insoluto", entity_type="invoice",
        entity_id=inv.id,
        details={"invoice_number": inv.invoice_number, "customer_id": inv.customer_id},
    ))


def _reactivate_invoice(inv, sdi_state: str) -> None:
    """Una annullata che FatturaPro ora presenta trasmessa e consegnata (la
    bozza è stata inviata): torna un credito aperto."""
    inv.status = "open"
    inv.voided_at = None
    inv.void_reason = None
    inv.sdi_state = sdi_state
    inv.updated_at = datetime.utcnow()


def _login_failure_error(connector) -> str:
    """Messaggio per result['fatturapro']['error'] (pannello Sistema) quando il
    login fallisce: include ciò che FatturaPro ha risposto, se c'è, così
    «password sbagliata» e «login rifiutato con credenziali giuste» (blocco
    IP, verifica dispositivo) non si confondono."""
    rejection = getattr(connector, "last_login_error", None)
    if rejection:
        # Il motivo lo dice FatturaPro: non suggerire «password» a caso.
        return f"Login rifiutato da FatturaPro: {rejection}"
    return "Login failed — check FATTURAPRO_USERNAME/PASSWORD env vars"


def _sync_invoices_task() -> dict:
    """Background task to sync invoices from FatturaPro.

    Key behaviors:
    - Fetches currently-overdue invoices (with partial-fetch flag)
    - Enriches new/incomplete invoices with P.IVA + REAL due date from
      the detail pages (single fetch per invoice, capped per run)
    - Updates existing invoices with fresh amount_due values
    - Payment detection (invoice known but no longer in the overdue list →
      paid) runs ONLY on a COMPLETE fetch: a missing invoice in a partial
      list is not evidence of payment.
    - Recalculates days_overdue dynamically for ALL unpaid invoices
    """
    session = get_session_direct()
    result = {
        "fatturapro": {
            "success": False, "created": 0, "updated": 0, "paid_detected": 0,
            "piva_enriched": 0, "due_date_enriched": 0, "partial": False, "error": None,
            # Filtro per stato SDI (regola owner): quante righe della lista
            # NON sono state importate e perché, e quante annullate.
            "skipped_draft": 0, "skipped_pending": 0, "skipped_scartata": 0,
            "voided": 0, "reactivated": 0, "sdi_checked": 0, "signature_unknown": 0,
        },
    }

    try:
        fatturapro = None
        try:
            logger.info("Syncing invoices from FatturaPro...")
            fatturapro = FatturaProConnector()
            if fatturapro.login():
                raw_invoices, partial = fatturapro.fetch_overdue_invoices()
                result["fatturapro"]["partial"] = partial
                created, updated = 0, 0
                piva_enriched = 0
                due_enriched = 0

                # ── ENRICHMENT via scadenzario + anagrafica ──
                # La scadenza reale viene dallo scadenzario (join per numero
                # fattura), la P.IVA/telefono/email dall'anagrafica (join per
                # nome destinatario). Sostituisce lo scraping del form di
                # dettaglio (nomi campo Base64, richiesta xcrud stateful non
                # replicabile). Soft-fail: se una lista non arriva, si procede
                # senza — le scadenze restano 'assumed' fino al prossimo giro.
                from backend.connectors.fatturapro import doc_key as _doc_key
                scad_ok = cli_ok = False
                # Solo le scadenze delle fatture attualmente da incassare:
                # permette allo scadenzario di fermarsi appena coperte tutte
                # invece di scorrere decine di migliaia di rate saldate.
                target_keys = {_doc_key(inv["invoice_number"]) for inv in raw_invoices}
                try:
                    scadenze_map, scad_ok = fatturapro.fetch_scadenze_map(target_keys=target_keys)
                except Exception as e:
                    logger.error(f"Scadenzario fetch failed: {e}")
                    scadenze_map = {}
                try:
                    clienti_map, cli_ok = fatturapro.fetch_clienti_map()
                except Exception as e:
                    logger.error(f"Anagrafica fetch failed: {e}")
                    clienti_map = {}
                result["fatturapro"]["scadenzario_ok"] = bool(scad_ok)
                result["fatturapro"]["anagrafica_ok"] = bool(cli_ok)

                # Aggancia scadenza + P.IVA/contatti a ogni fattura grezza.
                # La scadenza si applica SOLO da uno scadenzario COMPLETO: da
                # un fetch parziale la rata più vecchia potrebbe mancare e si
                # congelerebbe una scadenza troppo tardi (source 'real' non
                # più correggibile). 'due_from_ledger' marca le fatture con
                # scadenza autorevole di QUESTO ciclo, così una proroga
                # aggiorna anche una due_date già 'real' (real→real).
                for inv in raw_invoices:
                    if scad_ok:
                        due = scadenze_map.get(_doc_key(inv["invoice_number"]))
                        if due:
                            inv["due_date"] = due
                            inv["due_from_ledger"] = True
                    # SOLO su anagrafica COMPLETA. Il guard degli omonimi vive
                    # in fetch_clienti_map: quando due righe condividono il
                    # nome e le P.IVA divergono, l'entry viene RIMOSSA dalla
                    # mappa (fatturapro.py:818-823), così .get() non serve più
                    # nulla per quel nome. Ma quel confronto vede solo le righe
                    # SCARICATE: con un fetch parziale l'omonimo mai letto non
                    # innesca la rimozione, la mappa sembra univoca e la P.IVA
                    # finisce sull'azienda sbagliata — dove il matching per
                    # P.IVA la aggancia in AUTOMATICO, non in quarantena.
                    # Stessa disciplina di scad_ok (sopra) e del repair, che
                    # salta il ciclo quando anagrafica_ok è False.
                    if cli_ok:
                        cust = clienti_map.get((inv.get("customer_name") or "").strip().lower())
                        if cust:
                            if cust.get("piva"):
                                inv["customer_piva"] = cust["piva"]
                            inv["customer_phone"] = cust.get("phone")
                            inv["customer_email"] = cust.get("email")

                # GUARDIA DATA UNIVERSALE: nessuna scadenza — dallo scadenzario
                # O dalla colonna della lista — può precedere l'emissione. È il
                # segno di un match sbagliato (omonima di un altro anno) o di un
                # dato storto: si scarta, mai assegnare una data più vecchia
                # dell'emissione. Copre anche le fatture NUOVE (che non passano
                # dal self-heal del ramo 'existing').
                for inv in raw_invoices:
                    due = inv.get("due_date")
                    issue = inv.get("date")
                    if due and issue and due < issue:
                        logger.warning(
                            "Scadenza %s precede l'emissione %s per %s: "
                            "scartata (match errato)",
                            due, issue, inv.get("invoice_number"),
                        )
                        inv["due_date"] = None
                        inv["due_from_ledger"] = False

                # Build set of invoice numbers currently overdue in FatturaPro
                fetched_invoice_numbers = set()

                # ── STATO SDI (regola owner) ──
                # Si registra SOLO ciò che FatturaPro ha trasmesso e lo SDI ha
                # consegnato (o non consegnato): una bozza può ancora essere
                # modificata o eliminata e il suo numero riassegnato — importarla
                # produce dati sfalsati (caso Cecconi 1609→1600). La firma di
                # riga è gratis; le notifiche costano una chiamata a documento
                # e sono limitate per ciclo (le nuove prima).
                fp = result["fatturapro"]
                notif_fn = getattr(fatturapro, "fetch_sdi_notifications", None)
                state_fn = sdi_state_from_notifications
                for inv in raw_invoices:
                    if inv.get("fp_signature") is None:
                        fp["signature_unknown"] += 1

                # Le fatture NUOVE prima: il cap delle notifiche non deve
                # consumarsi sullo storico lasciando fuori una fattura vera.
                known_numbers = {
                    n for (n,) in session.query(Invoice.invoice_number)
                    .filter(Invoice.source_platform == "fatturapro").all()
                }
                raw_invoices = sorted(raw_invoices, key=lambda r: r.get("invoice_number") in known_numbers)
                # IDENTITÀ = doc_id di FatturaPro, non il numero. FatturaPro
                # RINUMERA i documenti non ancora trasmessi quando se ne
                # elimina uno precedente (i numeri scalano, gli id restano):
                # verificato dal vivo il 2026-09-14 (Cecconi: doc 4607157 era
                # la "1609", oggi è la "1600"). Abbinare per numero mescolava
                # documenti diversi. Quindi: prima per doc_id (e si aggiorna
                # il numero), poi per numero (righe storiche senza doc_id).
                fp_doc_ids = {str(r["doc_id"]) for r in raw_invoices if r.get("doc_id")}
                by_doc = {}
                if fp_doc_ids:
                    for row_ in session.query(Invoice).filter(
                        Invoice.source_platform == "fatturapro",
                        Invoice.source_id.in_(list(fp_doc_ids)),
                    ).order_by(Invoice.id.asc()).all():
                        cur = by_doc.get(str(row_.source_id))
                        rank = lambda x: (x.status == "void", x.status == "paid", x.id)  # noqa: E731
                        if cur is None or rank(row_) < rank(cur):
                            by_doc[str(row_.source_id)] = row_

                def _is_absent(known, fetched_numbers, doc_ids):
                    """Presenza per IDENTITÀ solo per le righe col doc_id
                    verificato (il numero può appartenere a un altro documento);
                    per le righe storiche (doc_id fossile) l'identità è numero +
                    destinatario: se il numero in lista è di un altro
                    destinatario, la riga è assente."""
                    if known.source_id and known.doc_id_verified:
                        return str(known.source_id) not in doc_ids
                    if known.invoice_number not in fetched_numbers:
                        return True
                    fp_name = name_by_number.get(known.invoice_number)  # definito più sotto, usato a ciclo avviato
                    return bool(fp_name) and not _same_recipient(known, fp_name)

                # ── RISOLUZIONE come PIANO (nessuna scrittura qui: si applica
                # dopo il pre-pass notifiche, così le chiamate HTTP non tengono
                # lock sulle righe). Le decisioni usano una "vista" locale di
                # source_id/verificato per restare coerenti riga dopo riga. ──
                view_src = {}      # inv.id -> source_id pianificato (None = rilasciato)
                view_ver = set()   # id pianificati come verificati
                plan = {"adopt": [], "confirm": [], "release": [], "dupvoid": [], "orphan": [], "conflict": []}
                planned_void = set()
                planned_ids = set()

                # Prefetch (niente query per riga): righe attive per numero e
                # righe con storia.
                fetched_numbers_all = [r["invoice_number"] for r in raw_invoices]
                rows_by_number = {}
                if fetched_numbers_all:
                    for x in session.query(Invoice).filter(
                        Invoice.invoice_number.in_(fetched_numbers_all), Invoice.source_platform == "fatturapro",
                        Invoice.status != "void",
                    ).order_by(Invoice.id.asc()).all():
                        rows_by_number.setdefault(x.invoice_number, []).append(x)
                all_ids = {x.id for xs in rows_by_number.values() for x in xs} | {x.id for x in by_doc.values()}
                acted_ids = set()
                if all_ids:
                    acted_ids = {r_[0] for r_ in session.query(RecoveryActionInvoice.invoice_id).filter(
                        RecoveryActionInvoice.invoice_id.in_(list(all_ids))).distinct().all()}
                name_by_number = {r["invoice_number"]: (r.get("customer_name") or "") for r in raw_invoices}
                fetched_numbers_set = set(name_by_number)
                total_by_doc = {str(r["doc_id"]): float(r.get("total") or 0) for r in raw_invoices if r.get("doc_id")}
                name_by_doc = {str(r["doc_id"]): (r.get("customer_name") or "") for r in raw_invoices if r.get("doc_id")}

                def _same_document(inv, doc):
                    """Un fossile VIVO è "lo stesso documento" della riga storica
                    solo se anche l'IMPORTO coincide (Cecconi 1609: 459,42 =
                    459,42). Con importi diversi la riga è un'altra fattura (il
                    vecchio sync le ha solo riscritto il numero): segue il numero."""
                    tot = total_by_doc.get(str(doc or ""))
                    return tot is not None and abs(float(inv.amount or 0) - tot) < 0.005

                def _src_of(inv):
                    return view_src.get(inv.id, inv.source_id)

                def _verified(inv):
                    return inv.id in view_ver or bool(inv.doc_id_verified)

                def _name_key(name):
                    """Confronto del destinatario: maiuscole, spazi e punteggiatura
                    ignorati ('S.R.L.' = 'SRL'), ma NON le forme giuridiche
                    ('ROSSI SPA' ≠ 'ROSSI SRL')."""
                    return "".join(ch for ch in (name or "").lower() if ch.isalnum())

                def _same_recipient(inv, r):
                    """Senza nome da una delle due parti non si può contraddire: vale."""
                    a_ = _name_key(inv.customer_name_raw)
                    b_ = _name_key(r.get("customer_name") if isinstance(r, dict) else r)
                    if not a_ or not b_:
                        return True
                    return a_ == b_

                def _has_history(inv):
                    """Solleciti, assegno in mano, insoluto o note dell'operatore:
                    una riga così non è mai un "doppione" da annullare."""
                    return (inv.id in acted_ids or bool(inv.payment_pending) or inv.bounced_at is not None
                            or bool((inv.recovery_note or "").strip()) or bool((inv.payment_pending_note or "").strip()))

                def _number_rows(num):
                    return [x for x in rows_by_number.get(num, []) if x.id not in planned_void]

                def _resolve(r):
                    """Riga della piattaforma per la riga FatturaPro (N, D).
                    - doc VERIFICATO e coincidente: identità = documento;
                    - riga storica col numero N e STESSO destinatario: adotta D
                      (l'eventuale altra storica che portava D come fossile lo
                      rilascia, se non ha storia);
                    - riga storica col numero N ma destinatario DIVERSO: per lei
                      il numero non è più il suo (identità storica = numero +
                      destinatario) → assente, regola storica; qui si crea il
                      documento nuovo;
                    - numero libero + owner storico di D con lo stesso
                      destinatario: stesso documento rinumerato."""
                    doc = str(r.get("doc_id") or "")
                    num = r["invoice_number"]
                    owner = by_doc.get(doc) if doc else None
                    if owner is not None and owner.id in planned_void:
                        owner = None
                    rows_n = _number_rows(num)
                    # Candidati holder: attive col numero, dello stesso destinatario
                    # (una pagata di un altro destinatario non è mai holder né rivale).
                    cands = [x for x in rows_n if _same_recipient(x, r) and x.id not in planned_ids]
                    # Una PAGATA è holder solo se non c'è un'aperta col numero
                    # (mai annullata come doppione, mai riaperta sopra un'aperta).
                    unpaid_c = [x for x in cands if x.status != "paid"]
                    if unpaid_c:
                        cands = unpaid_c
                    if owner is not None and _verified(owner) and str(_src_of(owner)) == doc:
                        rivals = [x for x in cands if x.id != owner.id and _has_history(x) and x.status != "paid"]
                        if rivals and not _has_history(owner):
                            # Owner verificato senza storia accanto a una riga
                            # col numero che la storia la porta: doppione.
                            plan["dupvoid"].append((owner, num, doc))
                            planned_void.add(owner.id)
                            by_doc.pop(doc, None)
                            cands = [x for x in cands if x.id != owner.id]
                            owner = None
                        else:
                            if rivals:
                                # Anche l'owner ha storia: nessuna scrittura
                                # automatica, decide l'operatore.
                                plan["conflict"].append((num, [owner.id] + [x.id for x in rivals]))
                            planned_ids.add(owner.id)
                            return owner
                    if not cands:
                        # Storiche col numero ma di ALTRO destinatario: orfane
                        # (assenti per regola storica; si logga una volta).
                        for x in rows_n:
                            if not _verified(x) and x.status != "paid" and (x.missing_streak or 0) == 0:
                                plan["orphan"].append((x, num, r.get("customer_name")))
                        if (owner is not None and not _verified(owner) and _same_recipient(owner, r)
                                and _same_document(owner, doc)
                                and owner.id not in planned_ids
                                and owner.invoice_number not in fetched_numbers_set):
                            # Storico, numero libero, e il SUO numero non è più in
                            # lista: stesso documento rinumerato (Cecconi 1609→1600).
                            # Se invece il suo numero è ancora in lista, per lui vale
                            # il numero (adotterà quel doc): qui entra una riga nuova.
                            planned_ids.add(owner.id)
                            return owner
                        return None
                    with_hist = [x for x in cands if _has_history(x)]
                    holder = (with_hist or cands)[0]
                    if len(with_hist) > 1:
                        # Due righe con storia sullo stesso numero: nessuna
                        # scrittura automatica, decide l'operatore (la verifica per
                        # cliente le mostra come doppione).
                        plan["conflict"].append((num, [x.id for x in with_hist]))
                    for other in cands:
                        if other.id != holder.id and other.id not in planned_void and not _has_history(other) and other.status != "paid":
                            plan["dupvoid"].append((other, num, doc))
                            planned_void.add(other.id)
                            if str(_src_of(other)) == doc and by_doc.get(doc) is other:
                                by_doc.pop(doc, None)
                    planned_ids.add(holder.id)
                    if doc and str(_src_of(holder)) == doc:
                        if not _verified(holder):
                            plan["confirm"].append(holder)
                            view_ver.add(holder.id)
                        return holder
                    if _verified(holder):
                        return holder  # doc diverso e verificato: mismatch/taker (regole sotto)
                    old_doc = _src_of(holder)
                    if doc:
                        plan["adopt"].append((holder, doc, old_doc))
                        view_src[holder.id] = doc
                        view_ver.add(holder.id)
                        if old_doc and by_doc.get(str(old_doc)) is holder:
                            by_doc.pop(str(old_doc), None)
                        by_doc[doc] = holder
                    return holder

                existing_of = {id(r): _resolve(r) for r in raw_invoices}

                def _compute_owned():
                    owned = {}   # doc -> (numero FatturaPro, riga holder o None se verrà creata)
                    for r_ in raw_invoices:
                        ex = existing_of[id(r_)]
                        if ex is not None and _verified(ex) and _src_of(ex) and ex.id not in planned_void:
                            owned[str(_src_of(ex))] = (r_["invoice_number"], ex)
                        elif ex is None and r_.get("doc_id"):
                            owned[str(r_["doc_id"])] = (r_["invoice_number"], None)
                    for holder in plan["confirm"]:
                        owned[str(holder.source_id)] = (holder.invoice_number, holder)
                    for holder, doc, _ in plan["adopt"]:
                        owned[doc] = (holder.invoice_number, holder)
                    return owned

                def _others_sharing(owned):
                    if not owned:
                        return []
                    return session.query(Invoice).filter(
                        Invoice.source_platform == "fatturapro", Invoice.status != "void",
                        Invoice.source_id.in_(list(owned.keys())),
                    ).all()

                # Candidati "fantasma": pagate per assenza il cui fossile è vivo con
                # STESSO importo e STESSO destinatario. Importi ricorrenti rendono
                # ambiguo il caso: prima di annullare si chiede a FatturaPro se il
                # loro NUMERO esiste ancora (incasso vero) o no (fantasma). La
                # ricerca avviene nel pre-pass (HTTP prima delle scritture).
                phantom_candidates = []
                for other in _others_sharing(_compute_owned()):
                    if (other.status == "paid" and other.paid_at is not None and not other.doc_id_verified
                            and _same_document(other, other.source_id)
                            and _same_recipient(other, name_by_doc.get(str(other.source_id)))):
                        phantom_candidates.append(other)
                if phantom_candidates:
                    manual_ids = {r_[0] for r_ in session.query(ActivityLog.entity_id).filter(
                        ActivityLog.entity_type == "invoice", ActivityLog.action == "fatturapro_fix_mark_paid",
                        ActivityLog.entity_id.in_([o.id for o in phantom_candidates])).all()}
                    phantom_candidates = [o for o in phantom_candidates if o.id not in manual_ids]
                plan["number_exists"] = {}

                def _apply_resolution_plan():
                    """Scritture pianificate dalla risoluzione (dopo il pre-pass)."""
                    n_adopt = n_rel = n_dup = n_orph = 0
                    adopted_ids = {h.id for h, _, _ in plan["adopt"]}
                    for holder in plan["confirm"]:
                        holder.doc_id_verified = True
                    for holder, doc, old_doc in plan["adopt"]:
                        holder.source_id = doc
                        holder.doc_id_verified = True
                        # Lo stato SDI memorizzato era del documento fossile: si
                        # ricontrolla sul documento adottato.
                        holder.sdi_state = None
                        holder.sdi_checked_at = None
                        session.add(ActivityLog(
                            action="doc_id_adopted", entity_type="invoice", entity_id=holder.id,
                            details={"invoice_number": holder.invoice_number, "old_doc_id": old_doc, "new_doc_id": doc},
                        ))
                        n_adopt += 1
                    # Chi altro porta un doc ora posseduto da una riga confermata /
                    # adottata? Una 'pagata per assenza' col doc VIVO non era un
                    # incasso; una storica senza storia rilascia il fossile; una
                    # riga con storia non si tocca (conflitto per l'operatore).
                    # Ogni riga verificata presente in lista "possiede" il suo doc:
                    # il controllo vale a OGNI ciclo (non solo quando si conferma o
                    # adotta), altrimenti una gemella con storia esce dal conflitto
                    # e finisce pagata per assenza al ciclo dopo.
                    owned = _compute_owned()
                    conflict_ids = set()
                    if owned:
                        others = _others_sharing(owned)
                        other_ids = [o.id for o in others]
                        if other_ids:
                            acted_ids.update(r_[0] for r_ in session.query(RecoveryActionInvoice.invoice_id).filter(
                                RecoveryActionInvoice.invoice_id.in_(other_ids)).distinct().all())
                        confirm_ids = {h.id for h in plan["confirm"]}
                        for other in others:
                            entry = owned.get(str(other.source_id))
                            if entry is None:
                                continue
                            holder_num, holder = entry
                            if (holder is not None and other.id == holder.id) or other.id in adopted_ids or other.id in planned_void:
                                continue
                            if other.doc_id_verified and other.id not in adopted_ids and other.id not in confirm_ids:
                                continue  # verificata: se ne occupa il ciclo (mismatch/taker)
                            manual = session.query(ActivityLog.id).filter(
                                ActivityLog.entity_type == "invoice", ActivityLog.entity_id == other.id,
                                ActivityLog.action == "fatturapro_fix_mark_paid").first() is not None
                            same_doc = _same_document(other, other.source_id)
                            same_rcpt = _same_recipient(other, name_by_doc.get(str(other.source_id)))
                            if other.status == "paid":
                                # Fantasma SOLO se: stesso importo, stesso destinatario e il
                                # suo numero NON esiste più su FatturaPro (verificato nel
                                # pre-pass). Numero ancora esistente = incasso vero. Esito
                                # ignoto (ricerca fallita) = nessuna scrittura, si riprova.
                                gone = plan["number_exists"].get(other.id)
                                if other.paid_at is not None and not manual and same_doc and same_rcpt and gone is None:
                                    continue  # esito ignoto: nessuna scrittura, si riprova al ciclo dopo
                                if other.paid_at is not None and not manual and same_doc and same_rcpt and gone is False:
                                    # Stesso numero-documento-importo di una riga viva:
                                    # la 'pagata per assenza' era una rinumerazione
                                    # (Cecconi 1609), non un incasso.
                                    if _void_invoice(session, other, f"rinumerata su FatturaPro (documento {other.source_id} ora è la {holder_num}): la 'pagata per assenza' non era un incasso"):
                                        fp["voided"] += 1
                                    other.paid_at = None
                                    other.amount_due_at_paid = None
                                # Incasso legittimo (importo diverso) o manuale: resta
                                # pagata, lascia solo il doc fossile.
                                other.source_id = None
                                n_rel += 1
                                continue
                            if _has_history(other) and same_doc and same_rcpt:
                                # Stesso documento ma con storia: nessuna scrittura,
                                # e finché il conflitto è aperto NON va pagata per
                                # assenza (sarebbe un incasso inventato).
                                plan["conflict"].append((holder_num, [holder.id if holder is not None else 0, other.id]))
                                conflict_ids.add(other.id)
                                continue
                            absent_by_number = _is_absent(other, fetched_numbers_set, fp_doc_ids)
                            if absent_by_number and same_doc and same_rcpt:
                                # Gemella fossile senza storia: decide la payment
                                # detection (stessa grazia della 'pagata': due assenze
                                # → annullata come rinumerata). Nessuna scrittura qui.
                                continue
                            # Importo diverso: è un'altra fattura che il vecchio sync
                            # ha solo rinominato per numero → lascia il fossile e
                            # segue la regola del numero (assenza → pagata).
                            released_doc = str(other.source_id or "")
                            other.source_id = None
                            session.add(ActivityLog(
                                action="fossil_doc_id_released", entity_type="invoice", entity_id=other.id,
                                details={"invoice_number": other.invoice_number, "doc_id": released_doc,
                                         "adopted_by_number": holder_num},
                            ))
                            n_rel += 1
                    for other, num, doc in plan["dupvoid"]:
                        if _void_invoice(session, other, f"doppione di {num} creato per errore dal sync (documento {doc})"):
                            fp["voided"] += 1
                            n_dup += 1
                    for row_, num, new_name in plan["orphan"]:
                        session.add(ActivityLog(
                            action="legacy_orphan", entity_type="invoice", entity_id=row_.id,
                            details={"invoice_number": num, "fp_recipient": new_name, "customer_name_raw": row_.customer_name_raw,
                                     "note": "il numero su FatturaPro appartiene a un altro destinatario: la riga storica segue la regola dell'assenza"},
                        ))
                        n_orph += 1
                    seen_conflicts = set()
                    for num, ids in plan["conflict"]:
                        key = (num, tuple(sorted(ids)))
                        if key in seen_conflicts:
                            continue
                        seen_conflicts.add(key)
                        anchor = max(ids)  # la riga "in più" (di solito la gemella)
                        already = session.query(ActivityLog.id).filter(
                            ActivityLog.action == "invoice_number_conflict", ActivityLog.entity_id == anchor,
                            ActivityLog.timestamp >= datetime.utcnow() - timedelta(hours=24),
                        ).first()
                        if already:
                            continue  # già segnalato nelle ultime 24h: niente rumore
                        session.add(ActivityLog(
                            action="invoice_number_conflict", entity_type="invoice", entity_id=anchor,
                            details={"invoice_number": num, "invoice_ids": ids,
                                     "note": "più righe con storia sullo stesso numero/documento: nessuna scrittura automatica, verificare dalla scheda cliente"},
                        ))
                    plan["conflict_ids"] = conflict_ids
                    fp["doc_id_adopted"] = n_adopt
                    fp["doc_id_confirmed"] = len(plan["confirm"])
                    fp["fossil_released"] = n_rel
                    fp["dup_voided"] = n_dup
                    fp["legacy_orphans"] = n_orph
                    fp["number_conflicts"] = len(seen_conflicts)

                def _doc_mismatch(ex, r):
                    """Stesso numero, documento diverso, E il documento vecchio
                    NON è più nella lista (se c'è ancora, verrà rinumerato dalla
                    sua riga: non è un conflitto). Usa la vista post-piano."""
                    src = _src_of(ex) if ex is not None else None
                    return bool(ex is not None and r.get("doc_id") and src
                                and str(src) != str(r["doc_id"])
                                and str(src) not in fp_doc_ids)

                def _number_taken_over(ex, r):
                    """Stesso numero, documento diverso, ma il documento vecchio è
                    ancora nella lista sotto un altro numero: la riga vecchia
                    verrà rinumerata; questa riga è un documento NUOVO."""
                    src = _src_of(ex) if ex is not None else None
                    return bool(ex is not None and r.get("doc_id") and src
                                and str(src) != str(r["doc_id"])
                                and str(src) in fp_doc_ids)

                # ── Guardie anti-disastro (markup cambiato ≠ realtà cambiata) ──
                # Conta le righe che VERREBBERO annullate: attive lette come
                # bozza, attive con numero riassegnato. Sopra soglia si salta
                # l'annullamento in questo ciclo (contato e loggato); le nuove
                # bozze restano comunque fuori.
                void_draft_candidates = [
                    r for r in raw_invoices
                    if r.get("fp_signature") == "draft" and existing_of[id(r)] is not None
                    and existing_of[id(r)].status not in ("void", "paid")
                ]
                draft_void_enabled = not (
                    len(void_draft_candidates) > DRAFT_GUARD_ABS
                    or (raw_invoices and len(void_draft_candidates) > len(raw_invoices) * DRAFT_GUARD_SHARE
                        and len(void_draft_candidates) >= 5)
                )
                if not draft_void_enabled:
                    fp["draft_guard_triggered"] = len(void_draft_candidates)
                    logger.error(
                        "SDI: %d fatture attive lette come BOZZA su %d righe — sospetto cambio di "
                        "layout FatturaPro: nessun annullamento in questo ciclo",
                        len(void_draft_candidates), len(raw_invoices),
                    )

                def _renumber_case(r):
                    ex = existing_of[id(r)]
                    return bool(ex is not None and r.get("doc_id") and ex.source_id
                                and str(ex.source_id) == str(r["doc_id"])
                                and ex.invoice_number != r["invoice_number"])

                def _name_changed(ex, r):
                    return not _same_recipient(ex, r)

                renumber_name_changes = [r for r in raw_invoices if _renumber_case(r) and _name_changed(existing_of[id(r)], r)]
                renumber_enabled = len(renumber_name_changes) <= RENUMBER_NAME_GUARD_ABS
                if not renumber_enabled:
                    fp["renumber_guard_triggered"] = len(renumber_name_changes)
                    logger.error(
                        "SDI: %d rinumerazioni con cambio di destinatario in un ciclo — sospetto "
                        "sfasamento del parser (doc_id): nessuna rinumerazione in questo ciclo",
                        len(renumber_name_changes),
                    )
                reassign_candidates = [
                    r for r in raw_invoices
                    if _doc_mismatch(existing_of[id(r)], r) and existing_of[id(r)].status not in ("void", "paid")
                ]
                reassign_enabled = len(reassign_candidates) <= REASSIGN_GUARD_ABS
                if not reassign_enabled:
                    fp["reassign_guard_triggered"] = len(reassign_candidates)
                    logger.error(
                        "SDI: %d numeri riassegnati in un ciclo — sospetto cambio di layout "
                        "FatturaPro (doc_id): nessun annullamento per riassegnazione in questo ciclo",
                        len(reassign_candidates),
                    )

                # ── PRE-PASS notifiche: tutte le chiamate HTTP PRIMA di toccare
                # le righe (niente lock Postgres tenuti durante lo scraping). ──
                sdi_by_doc = {}
                sdi_checks = 0
                if notif_fn:
                    refresh_key = getattr(fatturapro, "_refresh_documenti_key", None)
                    if refresh_key:
                        refresh_key()  # dopo scadenzario/anagrafica la chiave può essere stantia

                    def _check(doc_id):
                        nonlocal sdi_checks
                        key = str(doc_id) if doc_id else None
                        if not key or key in sdi_by_doc or sdi_checks >= SDI_CHECKS_PER_RUN:
                            return
                        sdi_checks += 1
                        names = notif_fn(key)
                        if names is None and refresh_key:
                            refresh_key()  # un solo ritentativo con chiave fresca
                            names = notif_fn(key)
                        if names is not None:
                            sdi_by_doc[key] = state_fn(names)

                    for r in raw_invoices:  # nuove prima
                        if r.get("fp_signature") != "notified":
                            continue
                        ex = existing_of[id(r)]
                        adopted_now = any(h.id == ex.id for h, _, _ in plan["adopt"]) if ex is not None else False
                        if (ex is None or ex.sdi_state not in SDI_FINAL_OK or adopted_now
                                or _doc_mismatch(ex, r) or _number_taken_over(ex, r)):
                            _check(r.get("doc_id"))
                    # Assenti alla soglia di "pagata": una chiamata per
                    # distinguere lo scarto (→ annullata) dal pagamento.
                    if not partial:
                        fetched_now = {r["invoice_number"] for r in raw_invoices}
                        for known in session.query(Invoice).filter(
                            Invoice.source_platform == "fatturapro",
                            Invoice.status.notin_(("paid", "void")),
                        ).all():
                            if (_is_absent(known, fetched_now, fp_doc_ids)
                                    and (known.missing_streak or 0) + 1 >= PAID_ABSENCE_STREAK
                                    and known.sdi_state not in SDI_FINAL_OK):
                                _check(known.source_id)
                fp["sdi_checked"] = sdi_checks
                # Numero dei candidati fantasma ancora su FatturaPro? (HTTP, cap 20)
                search_fn = getattr(fatturapro, "search_documents", None)
                import re as _re_num
                # CANARY: la ricerca per numero deve trovare un documento PRESENTE
                # in lista; se non lo trova (LIKE che non aggancia il formato,
                # layout cambiato) ogni esito "assente" sarebbe un falso fantasma
                # → in quel ciclo nessun esito è affidabile (nessuna scrittura).
                search_trusted = bool(search_fn) and bool(phantom_candidates)
                if search_trusted:
                    canary = next((r_ for r_ in raw_invoices if _re_num.search(r"\d{6,}", r_.get("invoice_number") or "")), None)
                    if canary is None:
                        search_trusted = False
                    else:
                        try:
                            c_found, c_ok = search_fn(_fp_number_phrase_sync(canary["invoice_number"]), column="documenti.NumeroSezionale")
                        except Exception as e:
                            logger.warning("Canary ricerca numero fallita: %s", e)
                            c_found, c_ok = [], False
                        search_trusted = c_ok and any(
                            (f.get("invoice_number") or "").strip() == canary["invoice_number"].strip() for f in c_found)
                        if not search_trusted:
                            logger.error("SDI: la ricerca per numero su FatturaPro non trova un documento presente (%s): "
                                         "nessun annullamento di fantasmi in questo ciclo", canary["invoice_number"])
                            fp["number_search_untrusted"] = 1
                for other in phantom_candidates[:20]:
                    if not search_trusted or not _re_num.search(r"\d{6,}", other.invoice_number or ""):
                        plan["number_exists"][other.id] = None  # ignoto: nessuna scrittura
                        continue
                    phrase = _fp_number_phrase_sync(other.invoice_number)
                    try:
                        found, ok = search_fn(phrase, column="documenti.NumeroSezionale")
                    except Exception as e:
                        logger.warning("Ricerca numero %s fallita: %s", other.invoice_number, e)
                        found, ok = [], False
                    exists = any((f.get("invoice_number") or "").strip() == (other.invoice_number or "").strip() for f in found)
                    plan["number_exists"][other.id] = True if exists else (False if ok else None)
                fp["phantom_checked"] = len(phantom_candidates[:20])
                _apply_resolution_plan()
                session.flush()

                def _sdi_state_for(doc_id):
                    return sdi_by_doc.get(str(doc_id)) if doc_id else None

                # Build set of invoice numbers currently overdue in FatturaPro
                fetched_invoice_numbers = set()

                for inv in raw_invoices:
                    inv_num = inv["invoice_number"]
                    fetched_invoice_numbers.add(inv_num)
                    sig = inv.get("fp_signature")
                    existing = existing_of[id(inv)]

                    # Stesso documento (doc_id) con NUMERO diverso: rinumerazione
                    # di FatturaPro → si aggiorna il numero, mai un doppione.
                    if (existing is not None and inv.get("doc_id") and existing.source_id
                            and str(existing.source_id) == str(inv["doc_id"])
                            and existing.invoice_number != inv_num):
                        if not renumber_enabled:
                            fp["renumber_skipped"] = fp.get("renumber_skipped", 0) + 1
                            continue
                        session.add(ActivityLog(
                            action="invoice_renumbered", entity_type="invoice", entity_id=existing.id,
                            details={"doc_id": existing.source_id, "from": existing.invoice_number,
                                     "to": inv_num, "customer_id": existing.customer_id},
                        ))
                        logger.info("Rinumerata da FatturaPro: %s → %s (doc %s)", existing.invoice_number, inv_num, existing.source_id)
                        existing.invoice_number = inv_num
                        existing.doc_id_verified = True
                        fp["renumbered"] = fp.get("renumbered", 0) + 1
                        # Se col numero cambia anche il destinatario, l'abbinamento
                        # al cliente fatto col vecchio nome va ricontrollato: la
                        # riga torna all'audit (mai un cliente sbagliato in silenzio).
                        new_name = (inv.get("customer_name") or "").strip()
                        if new_name and not _same_recipient(existing, inv):
                            # Destinatario diverso: l'abbinamento fatto col vecchio
                            # nome non vale più. Si SCOLLEGA (il matching riabbina
                            # per P.IVA/nome), così il credito non resta nel dovuto
                            # e nella pratica del cliente sbagliato.
                            session.add(ActivityLog(
                                action="invoice_customer_name_changed", entity_type="invoice", entity_id=existing.id,
                                details={"from": existing.customer_name_raw, "to": new_name,
                                         "customer_id_was": existing.customer_id, "invoice_number": inv_num,
                                         "unlinked": True},
                            ))
                            existing.customer_id = None
                            existing.case_id = None
                            existing.match_method = None
                            existing.match_score = None
                            existing.audit_reviewed_at = None

                    # Numero PRESO da un documento nuovo mentre il vecchio esiste
                    # ancora sotto un altro numero: la riga vecchia si rinumera
                    # dalla sua riga; qui si crea il documento nuovo.
                    if _number_taken_over(existing, inv):
                        fp["number_taken_over"] = fp.get("number_taken_over", 0) + 1
                        existing = None

                    # Numero RIASSEGNATO: stesso numero, documento diverso →
                    # il record esistente descrive un documento che non c'è
                    # più (bozza eliminata). Si annulla e la riga si tratta
                    # come nuova. Una PAGATA non si annulla mai in automatico.
                    if _doc_mismatch(existing, inv):
                        if existing.status == "paid":
                            session.add(ActivityLog(
                                action="numero_riassegnato_su_pagata", entity_type="invoice",
                                entity_id=existing.id,
                                details={"invoice_number": inv_num, "old_doc_id": existing.source_id,
                                         "new_doc_id": inv["doc_id"], "customer_id": existing.customer_id},
                            ))
                            fp["reassigned_on_paid"] = fp.get("reassigned_on_paid", 0) + 1
                            existing = None
                        elif existing.status == "void":
                            existing = None
                        elif not reassign_enabled:
                            fp["reassign_skipped"] = fp.get("reassign_skipped", 0) + 1
                            continue
                        elif existing.sdi_state == "draft" and not partial:
                            # Evidenza positiva: era una bozza e il suo documento
                            # non c'è più → eliminata, il numero è passato a un
                            # altro documento.
                            if _void_invoice(
                                session, existing,
                                f"numero riassegnato su FatturaPro (documento {existing.source_id} → {inv['doc_id']})",
                                "draft",
                            ):
                                fp["voided"] += 1
                            existing = None
                        else:
                            # Nessuna evidenza: il documento vecchio può essere
                            # stato INCASSATO (una consegnata esce dalla lista
                            # quando è pagata). La riga vecchia va alla payment
                            # detection per assenza (per doc_id); qui entra il
                            # documento nuovo.
                            fp["number_taken_over"] = fp.get("number_taken_over", 0) + 1
                            existing = None

                    if existing is not None and sig == "draft":
                        if existing.sdi_state in SDI_FINAL_OK:
                            # Una consegnata non torna bozza: è il markup che
                            # mente. Non si tocca, si conta.
                            fp["draft_on_delivered"] = fp.get("draft_on_delivered", 0) + 1
                            existing.missing_streak = 0
                            continue
                        if existing.status == "paid":
                            manual_paid = session.query(ActivityLog.id).filter(
                                ActivityLog.entity_type == "invoice", ActivityLog.entity_id == existing.id,
                                ActivityLog.action == "fatturapro_fix_mark_paid",
                            ).first() is not None
                            if (inv.get("balance") or 0) > 0 and existing.paid_at is not None and not manual_paid:
                                # "Pagata per assenza" ma è QUI, ancora bozza con
                                # residuo: non era un incasso, era una rinumerazione
                                # (la bozza era sparita sotto il vecchio numero).
                                if draft_void_enabled:
                                    if _void_invoice(session, existing, "bozza riapparsa dopo 'pagata per assenza': era una rinumerazione, non un incasso", "draft"):
                                        fp["voided"] += 1
                                    existing.paid_at = None
                                    existing.amount_due_at_paid = None
                                else:
                                    fp["draft_void_skipped"] = fp.get("draft_void_skipped", 0) + 1
                            else:
                                fp["draft_on_paid"] = fp.get("draft_on_paid", 0) + 1
                            existing.missing_streak = 0
                            continue
                        # Bozza mai trasmessa (importata prima del filtro): non
                        # è un credito. Riattivata se e quando verrà trasmessa.
                        if existing.status != "void":
                            if draft_void_enabled:
                                if _void_invoice(session, existing, "documento non ancora trasmesso allo SDI (bozza modificabile)", "draft"):
                                    fp["voided"] += 1
                            else:
                                fp["draft_void_skipped"] = fp.get("draft_void_skipped", 0) + 1
                        else:
                            existing.sdi_state = "draft"
                        existing.missing_streak = 0
                        continue

                    if existing is not None and sig in ("sent", "notified"):
                        if sig == "sent":
                            if existing.sdi_state not in SDI_FINAL_OK:
                                existing.sdi_state = "sent"
                        elif existing.sdi_state not in SDI_FINAL_OK:
                            # Anche una 'scartata' si ricontrolla: corretta e
                            # ritrasmessa (stesso doc_id) diventa consegnata.
                            st = _sdi_state_for(inv.get("doc_id") or existing.source_id)
                            if st:
                                existing.sdi_state = st
                                existing.sdi_checked_at = datetime.utcnow()
                        if existing.sdi_state == "scartata":
                            if existing.status not in ("void", "paid"):
                                if _void_invoice(session, existing, "scartata dallo SDI (NotificaScarto)", "scartata"):
                                    fp["voided"] += 1
                            existing.missing_streak = 0
                            continue
                        if existing.status == "void":
                            if existing.sdi_state in SDI_FINAL_OK:
                                _reactivate_invoice(existing, existing.sdi_state)
                                fp["reactivated"] += 1
                            else:
                                existing.missing_streak = 0
                                continue

                    if existing is not None and existing.source_id is None and inv.get("doc_id"):
                        # Riga storica senza identità: adotta il doc_id
                        existing.source_id = str(inv["doc_id"])
                        existing.doc_id_verified = True

                    if existing:
                        existing.amount = inv.get("total", 0)
                        existing.amount_due = inv.get("balance", 0)
                        # Presente nella lista: azzera il conteggio assenze
                        # della payment detection.
                        existing.missing_streak = 0
                        # Mai sovrascrivere il nome raw con un valore vuoto:
                        # è l'evidenza usata dall'audit abbinamenti.
                        if inv.get("customer_name"):
                            existing.customer_name_raw = inv.get("customer_name")
                        if inv.get("date"):
                            existing.issue_date = inv["date"]
                        # P.IVA dall'anagrafica (join per nome): fonte
                        # autorevole. Sovrascrive anche un valore vecchio
                        # sbagliato (es. P.IVA del venditore scrappata dal
                        # full-text) → il repair/matching potrà correggere
                        # l'abbinamento.
                        if inv.get("customer_piva") and existing.customer_piva_raw != inv["customer_piva"]:
                            existing.customer_piva_raw = inv["customer_piva"]
                            piva_enriched += 1
                        # Scadenza REALE dallo scadenzario: sovrascrive una
                        # 'assumed' e — se viene dallo scadenzario di questo
                        # ciclo (due_from_ledger) — aggiorna anche una 'real'
                        # già presente il cui valore è cambiato (PROROGA): lo
                        # scadenzario è la fonte autorevole e va riflesso.
                        if inv.get("due_date"):
                            from_ledger = inv.get("due_from_ledger")
                            if existing.due_date_source != "real":
                                existing.due_date = inv["due_date"]
                                existing.due_date_source = "real"
                                due_enriched += 1
                            elif from_ledger and existing.due_date != inv["due_date"]:
                                existing.due_date = inv["due_date"]
                                due_enriched += 1
                        # Auto-riparazione: una due_date memorizzata PRIMA
                        # dell'emissione è corrotta (residuo del vecchio bug
                        # omonime cross-anno). Se lo scadenzario di questo ciclo
                        # non l'ha già corretta, ricade su 'assumed'
                        # (emissione+30), mai una scadenza di un anno prima.
                        if (existing.due_date and existing.issue_date
                                and existing.due_date < existing.issue_date):
                            existing.due_date = existing.issue_date + timedelta(days=30)
                            existing.due_date_source = "assumed"
                        # Keep status as open if it was paid before but reappeared
                        if existing.status == "paid" and inv.get("balance", 0) > 0:
                            existing.status = "open"
                            # Non era pagata: la "pagata per assenza" è stata
                            # smentita dai fatti. Lasciare paid_at la farebbe
                            # contare per sempre nel recuperato.
                            existing.paid_at = None
                            existing.amount_due_at_paid = None
                            _flag_reopened_after_payment(session, existing)
                        existing.updated_at = datetime.utcnow()
                        updated += 1
                    else:
                        # NUOVA: entra solo se trasmessa e consegnata / non
                        # consegnata. Bozze e documenti in elaborazione o
                        # scartati restano fuori (torneranno al prossimo giro
                        # se lo stato cambia).
                        new_state = None
                        if sig == "draft":
                            fp["skipped_draft"] += 1
                            continue
                        if sig == "sent":
                            fp["skipped_pending"] += 1
                            continue
                        if sig == "notified":
                            new_state = _sdi_state_for(inv.get("doc_id"))
                            if new_state is None or new_state == "sent":
                                fp["skipped_pending"] += 1
                                continue
                            if new_state == "scartata":
                                fp["skipped_scartata"] += 1
                                continue
                        new_invoice = Invoice(
                            invoice_number=inv_num,
                            amount=inv.get("total", 0),
                            amount_due=inv.get("balance", 0),
                            issue_date=inv.get("date"),
                            due_date=inv.get("due_date"),
                            due_date_source="real" if inv.get("due_date") else None,
                            customer_name_raw=inv.get("customer_name"),
                            customer_piva_raw=inv.get("customer_piva"),
                            source_platform="fatturapro",
                            source_id=inv.get("doc_id"),
                            sdi_state=new_state,
                            sdi_checked_at=datetime.utcnow() if new_state else None,
                            doc_id_verified=True,
                        )
                        session.add(new_invoice)
                        created += 1
                        if inv.get("due_date"):
                            due_enriched += 1

                # PAYMENT DETECTION — solo su fetch COMPLETO.
                paid_detected = 0
                if not partial:
                    known_fp_invoices = session.query(Invoice).filter(
                        Invoice.source_platform == "fatturapro",
                        Invoice.status.notin_(("paid", "void")),
                    ).all()
                    acted_absent = set()
                    if known_fp_invoices:
                        acted_absent = {r_[0] for r_ in session.query(RecoveryActionInvoice.invoice_id).filter(
                            RecoveryActionInvoice.invoice_id.in_([k.id for k in known_fp_invoices])).distinct().all()}

                    # Ulteriore guardia: se il fetch copre meno della metà
                    # delle fatture aperte note, qualcosa non torna.
                    if known_fp_invoices and len(fetched_invoice_numbers) < len(known_fp_invoices) * 0.5:
                        logger.warning(
                            f"Fetch covers only {len(fetched_invoice_numbers)} of "
                            f"{len(known_fp_invoices)} known open invoices — "
                            f"treating as PARTIAL, skipping payment detection"
                        )
                        result["fatturapro"]["partial"] = True
                    else:
                        for known_inv in known_fp_invoices:
                            if known_inv.id in plan.get("conflict_ids", set()):
                                continue  # conflitto aperto: decide l'operatore, mai 'pagata' per assenza
                            if (_is_absent(known_inv, fetched_invoice_numbers, fp_doc_ids)
                                    and not known_inv.doc_id_verified and known_inv.source_id
                                    and str(known_inv.source_id) in fp_doc_ids
                                    and _same_document(known_inv, known_inv.source_id)
                                    and _same_recipient(known_inv, name_by_doc.get(str(known_inv.source_id)))):
                                # Storica assente il cui doc fossile è VIVO in lista con
                                # lo STESSO importo (bozza/in elaborazione/non ancora
                                # entrato): è quel documento, non un incasso. Con storia
                                # resta in conflitto per l'operatore; senza storia si
                                # annulla, con la stessa grazia della 'pagata'.
                                if known_inv.id in acted_absent or _has_history(known_inv):
                                    plan.setdefault("conflict_ids", set()).add(known_inv.id)
                                    known_inv.missing_streak = 0
                                    continue
                                streak = (known_inv.missing_streak or 0) + 1
                                if streak >= PAID_ABSENCE_STREAK:
                                    if _void_invoice(session, known_inv, "rinumerata su FatturaPro: il numero è passato ad altri e il documento originario (stesso importo e destinatario) è ancora in lista — non incassata"):
                                        fp["voided"] += 1
                                else:
                                    known_inv.missing_streak = streak
                                continue
                            if _is_absent(known_inv, fetched_invoice_numbers, fp_doc_ids):
                                # La "pagata" è un'inferenza per assenza: una
                                # riga persa silenziosamente dal fetch non
                                # deve sparire dai conteggi scadute. Si marca
                                # paid solo alla SECONDA assenza consecutiva
                                # su fetch completi.
                                streak = (known_inv.missing_streak or 0) + 1
                                absent_state = known_inv.sdi_state
                                if absent_state not in SDI_FINAL_OK and streak >= PAID_ABSENCE_STREAK:
                                    absent_state = _sdi_state_for(known_inv.source_id) or absent_state
                                if streak >= PAID_ABSENCE_STREAK and absent_state == "scartata":
                                    if _void_invoice(session, known_inv, "scartata dallo SDI e sparita dalla lista (non incassata)", "scartata"):
                                        fp["voided"] += 1
                                    continue
                                if streak >= PAID_ABSENCE_STREAK and known_inv.sdi_state == "draft":
                                    # Sparita quando era ancora una BOZZA (evidenza
                                    # positiva dalle azioni di riga): eliminata o
                                    # corretta, non incassata. 'sent' NON basta: è
                                    # assenza di notifiche, non prova di mancata
                                    # consegna → resta la regola storica (pagata).
                                    if _void_invoice(
                                        session, known_inv,
                                        "sparita da FatturaPro prima della consegna SDI (eliminata o corretta)",
                                    ):
                                        fp["voided"] += 1
                                    continue
                                if streak >= PAID_ABSENCE_STREAK:
                                    # Il residuo va fotografato PRIMA di
                                    # azzerarlo: è l'importo davvero
                                    # rientrato, e fra un istante non
                                    # esisterà più.
                                    known_inv.amount_due_at_paid = known_inv.amount_due
                                    known_inv.paid_at = datetime.utcnow()
                                    known_inv.status = "paid"
                                    # Incasso confermato: lo stato "assegno in mano" /
                                    # "insoluto" è risolto (il sync CHIUDE, mai apre).
                                    known_inv.payment_pending = None
                                    known_inv.bounced_at = None
                                    known_inv.bounced_note = None
                                    known_inv.amount_due = 0
                                    known_inv.missing_streak = 0
                                    known_inv.updated_at = datetime.utcnow()
                                    paid_detected += 1
                                    logger.info(
                                        f"Payment detected: FatturaPro invoice {known_inv.invoice_number} "
                                        f"absent from {streak} consecutive complete fetches — marked as paid"
                                    )
                                else:
                                    known_inv.missing_streak = streak
                                    logger.info(
                                        f"Invoice {known_inv.invoice_number} absent from complete "
                                        f"fetch ({streak}/{PAID_ABSENCE_STREAK}) — awaiting confirmation "
                                        f"before marking paid"
                                    )
                else:
                    logger.warning("PARTIAL fetch — payment detection skipped")

                # ── SWEEP D'INTEGRITÀ SCADENZE ──
                # Nessuna fattura — PAGATA inclusa — può avere una scadenza
                # prima dell'emissione: è impossibile e storicamente era il
                # residuo del bug omonime cross-anno. Le fatture pagate non
                # entrano nel fetch overdue, quindi l'auto-riparazione del ramo
                # 'existing' non le vede: qui si correggono TUTTE, ad 'assumed'
                # (emissione+30). Idempotente: dopo la prima correzione la
                # WHERE non trova più righe.
                corrupt_due = session.query(Invoice).filter(
                    Invoice.due_date.isnot(None),
                    Invoice.issue_date.isnot(None),
                    Invoice.due_date < Invoice.issue_date,
                ).all()
                for c_inv in corrupt_due:
                    c_inv.due_date = c_inv.issue_date + timedelta(days=30)
                    c_inv.due_date_source = "assumed"
                if corrupt_due:
                    logger.info(
                        "Integrità scadenze: corrette %d fatture con "
                        "due_date < emissione", len(corrupt_due),
                    )

                session.commit()

                # ── Contatti (telefono/email) dall'anagrafica FatturaPro ──
                # Aggancia per nome ai Customer che ne sono privi: risolve i
                # profili "muti" nati dalle fatture (senza passare da Shopify).
                contacts_enriched = 0
                # Come per la P.IVA: solo da anagrafica COMPLETA. Un fetch
                # parziale non rileva l'omonimo, e qui si scriverebbe il
                # TELEFONO dell'azienda sbagliata su un cliente — cioè il
                # numero a cui parte il sollecito WhatsApp.
                if cli_ok and clienti_map:
                    for customer in session.query(Customer).filter(
                        (Customer.phone.is_(None)) | (Customer.email.is_(None)),
                        Customer.merged_into.is_(None),
                    ).all():
                        info = clienti_map.get((customer.ragione_sociale or "").strip().lower())
                        if not info:
                            continue
                        changed = False
                        if info.get("phone") and not customer.phone:
                            customer.phone = info["phone"]
                            changed = True
                        if info.get("email") and not customer.email:
                            customer.email = info["email"]
                            changed = True
                        if changed:
                            customer.updated_at = datetime.utcnow()
                            contacts_enriched += 1
                    if contacts_enriched:
                        session.commit()

                result["fatturapro"]["success"] = True
                result["fatturapro"]["created"] = created
                result["fatturapro"]["updated"] = updated
                result["fatturapro"]["paid_detected"] = paid_detected
                result["fatturapro"]["piva_enriched"] = piva_enriched
                result["fatturapro"]["due_date_enriched"] = due_enriched
                result["fatturapro"]["contacts_enriched"] = contacts_enriched
                logger.info(
                    f"FatturaPro sync: created={created}, updated={updated}, "
                    f"paid_detected={paid_detected}, piva_enriched={piva_enriched}, "
                    f"due_dates={due_enriched}, contacts={contacts_enriched}, "
                    f"partial={result['fatturapro']['partial']}"
                )
            else:
                result["fatturapro"]["error"] = _login_failure_error(fatturapro)
                logger.error("FatturaPro login failed — cannot sync invoices")
        except Exception as e:
            result["fatturapro"]["error"] = str(e)
            result["fatturapro"]["partial"] = True
            logger.error(f"Error syncing FatturaPro: {e}", exc_info=True)
        finally:
            try:
                if fatturapro:
                    fatturapro.close()
            except Exception:
                pass

        # RECALCULATE days_overdue for ALL unpaid invoices (dynamic, not stale)
        _recalculate_days_overdue(session)

        _persist_sync_status("invoices", result)

        # Log activity
        activity = ActivityLog(
            action="sync",
            entity_type="invoice",
            details=result
        )
        session.add(activity)
        session.commit()

    except Exception as e:
        logger.error(f"Unexpected error in invoice sync: {e}", exc_info=True)
        result["error"] = str(e)
        try:
            session.rollback()
        except Exception:
            pass
    finally:
        session.close()

    return result


def _recalculate_days_overdue(session):
    """Recalculate days_overdue for all unpaid invoices based on current date.

    Positive values = days overdue (past due date).
    Negative values = days remaining until due date.

    Se manca la scadenza, ne sintetizza una a 30 giorni dall'emissione e la
    marca ESPLICITAMENTE come 'assumed': la UI la mostra come stimata e il
    messaggio WhatsApp non la spaccia per vera. Una scadenza 'real' non
    viene MAI toccata da questo ricalcolo.
    """
    today = date.today()
    unpaid_invoices = session.query(Invoice).filter(
        Invoice.status.notin_(("paid", "void"))
    ).all()

    updated = 0
    for inv in unpaid_invoices:
        if inv.due_date:
            # Actual due_date exists — calculate difference (can be negative)
            new_days = (today - inv.due_date).days
            if inv.due_date_source is None:
                # Riga storica non classificata: emissione+30 esatti è il
                # marchio del vecchio ricalcolo → stimata.
                if inv.issue_date and inv.due_date == inv.issue_date + timedelta(days=30):
                    inv.due_date_source = "assumed"
                else:
                    inv.due_date_source = "real"
        elif inv.issue_date:
            # No due_date: assume 30-day payment terms, and SAVE the assumed due_date
            assumed_due = inv.issue_date + timedelta(days=30)
            inv.due_date = assumed_due
            inv.due_date_source = "assumed"
            new_days = (today - assumed_due).days
        else:
            new_days = 0

        if inv.days_overdue != new_days:
            inv.days_overdue = new_days
            updated += 1

    # Also zero-out days_overdue for paid (and voided) invoices
    paid_invoices = session.query(Invoice).filter(
        Invoice.status.in_(("paid", "void")),
        Invoice.days_overdue > 0,
    ).all()
    for inv in paid_invoices:
        inv.days_overdue = 0

    session.commit()
    if updated > 0:
        logger.info(f"Recalculated days_overdue for {updated} invoices")


def _email_key(value) -> "str | None":
    """Email normalizzata per il confronto (minuscole, senza spazi)."""
    key = (value or "").strip().lower()
    return key if "@" in key else None


def _has_tag(tags, wanted: str) -> bool:
    return any(t.strip().lower() == wanted.lower() for t in (tags or "").split(","))


def _email_adoption_candidate(cust: dict, cust_piva, orphans_by_email: dict, batch_emails: Counter,
                              batch_pivas=frozenset(), counters: dict = None):
    """L'orfano (scheda nata dalle fatture, senza shopify_id) adottabile per
    EMAIL dal cliente Shopify `cust`, oppure None.

    Serve ai clienti Shopify SENZA P.IVA abbinabile (es. i distributori B2D
    con address2 vuoto): senza questo passo Cavo Luigi & co. restavano senza
    collegamento, quindi senza agente di vendita. Regole prudenti (una email
    non è una P.IVA):
    - email presente e UNICA sia tra gli orfani sia nel lotto Shopify
      (email condivisa = ambigua → niente);
    - P.IVA compatibili (se entrambe presenti devono coincidere);
    - i nomi devono corrispondere (names_correspond, lo stesso gate
      dell'auto-merge), salvo nome Shopify vuoto;
    - la P.IVA comanda: se l'orfano ha una P.IVA che appartiene a un ALTRO
      cliente Shopify del lotto, lo adotta quello (per P.IVA), non questo.
    Mai adozione per solo nome: regola dell'owner. Le ambiguità si contano
    (counters["email_ambiguous"]) e si loggano: nulla scartato in silenzio.
    """
    counters = counters if counters is not None else {}
    key = _email_key(cust.get("email"))
    if not key:
        return None
    candidates = orphans_by_email.get(key) or []
    if batch_emails.get(key, 0) != 1 or len(candidates) > 1:
        if candidates:
            counters["email_ambiguous"] = counters.get("email_ambiguous", 0) + 1
            logger.info(
                f"Adozione per email NON applicata (email condivisa: {batch_emails.get(key, 0)} "
                f"clienti Shopify, {len(candidates)} schede): Shopify {cust['shopify_id']}"
            )
        return None
    if not candidates:
        return None
    orphan = candidates[0]
    orphan_piva = validate_piva(orphan.partita_iva)
    if orphan_piva and not cust_piva and orphan_piva in batch_pivas:
        logger.info(
            f"Adozione per email NON applicata (la P.IVA {orphan_piva} appartiene a un altro "
            f"cliente Shopify del lotto): '{orphan.ragione_sociale}' vs Shopify {cust['shopify_id']}"
        )
        return None
    if orphan_piva and cust_piva and orphan_piva != cust_piva:
        logger.info(
            f"Adozione per email NON applicata (P.IVA diverse): "
            f"'{orphan.ragione_sociale}' vs Shopify {cust['shopify_id']}"
        )
        return None
    shop_name = (cust.get("ragione_sociale") or "").strip()
    if shop_name:
        ok, score = names_correspond(orphan.ragione_sociale, shop_name)
        if not ok:
            logger.info(
                f"Adozione per email NON applicata (nomi diversi, score {score}): "
                f"'{orphan.ragione_sociale}' vs Shopify '{shop_name}'"
            )
            return None
    orphans_by_email.pop(key, None)
    return orphan


def _sync_customers_task() -> dict:
    """Background task to sync customers from Shopify.

    L'auto-creazione di clienti dalle fatture NON avviene più qui: gira
    come step dedicato DOPO il matching (vedi _auto_create_task), così le
    fatture con un candidato fuzzy finiscono in quarantena invece di
    generare clienti duplicati.
    """
    session = get_session_direct()
    result = {"success": False, "created": 0, "updated": 0, "error": None}

    try:
        try:
            if config.SHOPIFY_ACCESS_TOKEN or (
                config.SHOPIFY_CLIENT_ID and config.SHOPIFY_CLIENT_SECRET
            ):
                logger.info("Syncing customers from Shopify...")
                shopify = ShopifyConnector()
                raw_customers = shopify.fetch_b2b_customers()
                created, updated, adopted = 0, 0, 0
                orphan_contacts = 0
                # P.IVA scartate perché non validano (checksum/formato):
                # loggate una sola volta per valore.
                discarded_pivas = set()

                # Clienti nati dalle fatture (auto-create, shopify_id NULL):
                # se su Shopify esiste lo stesso esercizio (stessa P.IVA
                # validata), va ADOTTATO — shopify_id + contatti sulla riga
                # esistente — invece di creare un duplicato. Il duplicato
                # renderebbe pure ambiguo il matching per P.IVA (quarantena).
                orphans_by_piva = {}
                for orphan in session.query(Customer).filter(
                    Customer.shopify_id.is_(None),
                    Customer.partita_iva.isnot(None),
                    Customer.merged_into.is_(None),
                ).all():
                    orphan_piva = validate_piva(orphan.partita_iva)
                    if orphan_piva and orphan_piva not in orphans_by_piva:
                        orphans_by_piva[orphan_piva] = orphan

                # Indice per EMAIL degli orfani (vedi _email_adoption_candidate)
                # e conteggio delle email nel lotto Shopify (una email su due
                # clienti Shopify = ambigua).
                # Le schede ESCLUSE dal recupero non si agganciano con una
                # chiave debole (riceverebbero contatti e aggancio ordini).
                orphans_by_email = {}
                for orphan in session.query(Customer).filter(
                    Customer.shopify_id.is_(None),
                    Customer.merged_into.is_(None),
                    Customer.email.isnot(None),
                ).all():
                    if orphan.excluded:
                        continue
                    key = _email_key(orphan.email)
                    if key:
                        orphans_by_email.setdefault(key, []).append(orphan)
                batch_emails = Counter(
                    k for k in (_email_key(c.get("email")) for c in raw_customers) if k
                )
                batch_pivas = {validate_piva(c.get("partita_iva")) for c in raw_customers}
                batch_pivas.discard(None)
                email_counters = {}
                adopted_by_email = 0
                skipped_non_b2b = 0

                for cust in raw_customers:
                    existing = session.query(Customer).filter_by(
                        shopify_id=cust["shopify_id"]
                    ).first()

                    was_adopted = False
                    adopted_via_email = False
                    cust_piva = validate_piva(cust.get("partita_iva"))
                    raw_piva = (cust.get("partita_iva") or "").strip()
                    if raw_piva and not cust_piva and raw_piva not in discarded_pivas:
                        # parse_piva_from_address2 spezza address2 su '-'
                        # senza validare: "Scala B - Interno 3" produce
                        # partita_iva="Scala B". La spazzatura si logga
                        # (una volta per valore) e non si scrive MAI.
                        discarded_pivas.add(raw_piva)
                        logger.warning(
                            f"P.IVA non valida da Shopify scartata: {raw_piva!r} "
                            f"(cliente Shopify {cust['shopify_id']})"
                        )
                    if not existing:
                        orphan = orphans_by_piva.pop(cust_piva, None) if cust_piva else None
                        if orphan is not None:
                            orphan.shopify_id = cust["shopify_id"]
                            existing = orphan
                            was_adopted = True
                            adopted += 1
                            key = _email_key(orphan.email)
                            if key and orphan in (orphans_by_email.get(key) or []):
                                orphans_by_email[key].remove(orphan)
                            logger.info(
                                f"Adopted fatturapro-born customer "
                                f"'{orphan.ragione_sociale}' (P.IVA {cust_piva}) "
                                f"→ Shopify {cust['shopify_id']}"
                            )
                        else:
                            orphan = _email_adoption_candidate(
                                cust, cust_piva, orphans_by_email, batch_emails,
                                batch_pivas, email_counters,
                            )
                            if orphan is not None:
                                orphan.shopify_id = cust["shopify_id"]
                                existing = orphan
                                was_adopted = True
                                adopted_via_email = True
                                adopted_by_email += 1
                                o_piva = validate_piva(orphan.partita_iva)
                                if o_piva and orphans_by_piva.get(o_piva) is orphan:
                                    orphans_by_piva.pop(o_piva, None)
                                logger.info(
                                    f"Adopted fatturapro-born customer "
                                    f"'{orphan.ragione_sociale}' (email) "
                                    f"→ Shopify {cust['shopify_id']} [{cust.get('tags')}]"
                                )
                    elif cust_piva and cust_piva in orphans_by_piva:
                        # Il cliente Shopify esiste già E c'è un orfano con
                        # la stessa P.IVA: duplicato che manderà le fatture
                        # in quarantena piva_ambiguous. Il merge di due
                        # anagrafiche (fatture/pratiche/azioni) è manuale:
                        # lo si segnala, non lo si improvvisa. I CONTATTI
                        # Shopify però si copiano sull'orfano DOVE MANCANO
                        # (stesso pattern dell'enrichment FatturaPro): è
                        # l'orfano a portare le fatture da recuperare e
                        # senza telefono/email resterebbe un profilo muto.
                        dup = orphans_by_piva[cust_piva]
                        dup_changed = False
                        if cust.get("phone") and not dup.phone:
                            dup.phone = cust["phone"]
                            dup_changed = True
                        if cust.get("email") and not dup.email:
                            dup.email = cust["email"]
                            dup_changed = True
                        if cust.get("phones") and not dup.phones_json:
                            dup.phones_json = cust["phones"]
                            dup_changed = True
                        if dup_changed:
                            dup.updated_at = datetime.utcnow()
                            orphan_contacts += 1
                        logger.warning(
                            f"Duplicate customers with P.IVA {cust_piva}: "
                            f"Shopify '{existing.ragione_sociale}' (id {existing.id}) "
                            f"+ fatturapro-born '{dup.ragione_sociale}' (id {dup.id}) "
                            f"— merge manuale necessario"
                        )

                    if existing:
                        # Mai sovrascrivere un nome buono con uno vuoto (un
                        # profilo Shopify senza company produce ""), e per i
                        # clienti ADOTTATI tenere il nome derivato dalle
                        # fatture: è quello su cui lavora il matching. Il
                        # nome BONIFICATO a mano (ragione_sociale_locked,
                        # via assign-name-to-customer) non si tocca MAI:
                        # senza il lock questo ramo annullerebbe la
                        # bonifica al primo sync orario.
                        parsed_name = (cust.get("ragione_sociale") or "").strip()
                        if (
                            parsed_name
                            and not (was_adopted and existing.ragione_sociale)
                            and not existing.ragione_sociale_locked
                        ):
                            existing.ragione_sociale = parsed_name
                            existing.ragione_sociale_normalized = normalize_ragione_sociale(
                                parsed_name
                            )
                        # P.IVA: si scrive SOLO se validata (checksum) —
                        # mai degradare una P.IVA valida esistente con la
                        # spazzatura di address2; una valida in arrivo
                        # corregge invece anche un valore invalido salvato.
                        if cust_piva:
                            existing.partita_iva = cust_piva
                        existing.codice_fiscale = cust.get("codice_fiscale") or existing.codice_fiscale
                        existing.codice_sdi = cust.get("codice_sdi") or existing.codice_sdi
                        if adopted_via_email:
                            # Aggancio per EMAIL (chiave debole): il telefono
                            # è il numero dei solleciti WhatsApp — quello
                            # della scheda nata dalle fatture (magari messo
                            # a mano) non si sovrascrive, si completa solo
                            # dove manca.
                            if cust.get("phone") and not existing.phone:
                                existing.phone = cust["phone"]
                            if cust.get("phones") and not existing.phones_json:
                                existing.phones_json = cust["phones"]
                        else:
                            existing.phone = cust.get("phone") or existing.phone
                            if cust.get("phones"):
                                existing.phones_json = cust["phones"]
                        existing.email = cust.get("email") or existing.email
                        existing.tags = cust.get("tags") or existing.tags
                        updated += 1
                    elif not _has_tag(cust.get("tags"), "B2B"):
                        # B2D / Wholesale senza scheda da agganciare: NESSUNA
                        # scheda nuova. Una scheda Shopify senza P.IVA
                        # diventerebbe un omonimo per il matching delle
                        # fatture (quarantena). Contato nel risultato, non
                        # perso: al prossimo giro, se intanto la scheda nata
                        # dalle fatture ha la stessa email, viene agganciata.
                        skipped_non_b2b += 1
                        logger.debug(
                            f"Cliente Shopify {cust['shopify_id']} ({cust.get('tags')}) non importato: "
                            "nessuna scheda da agganciare"
                        )
                    else:
                        new_customer = Customer(
                            shopify_id=cust["shopify_id"],
                            ragione_sociale=cust.get("ragione_sociale", ""),
                            ragione_sociale_normalized=normalize_ragione_sociale(
                                cust.get("ragione_sociale", "")
                            ),
                            # Solo P.IVA validata: la spazzatura di
                            # address2 non entra nemmeno alla creazione.
                            partita_iva=cust_piva,
                            codice_fiscale=cust.get("codice_fiscale"),
                            codice_sdi=cust.get("codice_sdi"),
                            phone=cust.get("phone"),
                            phones_json=cust.get("phones"),
                            email=cust.get("email"),
                            tags=cust.get("tags"),
                            source="shopify",
                        )
                        session.add(new_customer)
                        created += 1

                session.commit()
                result["success"] = True
                result["created"] = created
                result["updated"] = updated
                result["adopted"] = adopted
                result["adopted_by_email"] = adopted_by_email
                result["email_ambiguous"] = email_counters.get("email_ambiguous", 0)
                result["skipped_non_b2b"] = skipped_non_b2b
                result["orphan_contacts_enriched"] = orphan_contacts
                result["piva_discarded"] = len(discarded_pivas)
                logger.info(
                    f"Shopify sync: created={created}, updated={updated}, "
                    f"adopted={adopted}, adopted_by_email={adopted_by_email}, "
                    f"email_ambiguous={email_counters.get('email_ambiguous', 0)}, "
                    f"skipped_non_b2b={skipped_non_b2b}, orphan_contacts={orphan_contacts}, "
                    f"piva_discarded={len(discarded_pivas)}"
                )
            else:
                result["success"] = True  # Not an error, just unconfigured
                result["unconfigured"] = True
                logger.debug("Shopify not configured")
        except Exception as e:
            logger.error(f"Shopify sync failed: {e}", exc_info=True)
            result["shopify_error"] = str(e)
            try:
                session.rollback()
            except Exception:
                pass

        _persist_sync_status("customers", result)

        # Log activity
        activity = ActivityLog(
            action="sync",
            entity_type="customer",
            details=result
        )
        session.add(activity)
        session.commit()

    except Exception as e:
        result["error"] = str(e)
        logger.error(f"Error syncing customers: {e}", exc_info=True)
        _persist_sync_status("customers", result)
        try:
            session.rollback()
        except Exception:
            pass
    finally:
        session.close()

    return result


def _auto_create_task() -> dict:
    """Auto-create Customer records from invoices with NO candidate at all.

    Gira DOPO run_matching: a questo punto ogni fattura senza cliente
    o ha un suggerimento in quarantena (→ si salta, decide l'operatore)
    o non ha davvero nessun candidato (→ si crea il cliente).

    Regole:
    - mai toccare la P.IVA di un cliente esistente (il "poisoning" della
      P.IVA è stata la causa principale dei profili con fatture altrui);
    - P.IVA usata solo se valida (checksum);
    - fatture 'unlinked' (scollegate a mano) escluse per sempre.
    """
    session = get_session_direct()
    result = {"auto_created": 0, "matched_within_run": 0, "skipped_suggested": 0}

    try:
        candidates = session.query(Invoice).filter(
            Invoice.customer_id.is_(None),
            Invoice.status.notin_(("paid", "void")),
        ).all()

        # Lookup delle entità CREATE IN QUESTA RUN (per non duplicare un
        # cliente che compare su più fatture nello stesso sync).
        run_piva_map = {}
        run_name_map = {}

        for inv in candidates:
            try:
                if inv.suggested_customer_id is not None:
                    result["skipped_suggested"] += 1
                    continue
                if inv.match_method == "unlinked":
                    continue

                piva = validate_piva(inv.customer_piva_raw)
                name = (inv.customer_name_raw or "").strip()
                name_norm = normalize_ragione_sociale(name) if name else ""

                if not name and not piva:
                    continue

                # Già creato in questa run?
                existing_id = None
                if piva and piva in run_piva_map:
                    existing_id = run_piva_map[piva]
                elif name_norm and name_norm in run_name_map:
                    candidate_id, candidate_piva = run_name_map[name_norm]
                    if piva and candidate_piva and piva == candidate_piva:
                        # Stessa P.IVA validata: stessa entità, aggancio sicuro.
                        existing_id = candidate_id
                    elif piva and candidate_piva:
                        # P.IVA in conflitto = entità diverse: si prosegue e
                        # si crea un cliente separato.
                        pass
                    else:
                        # Merge sul SOLO nome normalizzato (una o entrambe le
                        # P.IVA mancanti): il normalizzatore è aggressivo
                        # ('Trattoria X di Mario Rossi' e 'Trattoria X di
                        # Luigi Bianchi' collassano sullo stesso nome), quindi
                        # niente aggancio automatico → suggerimento in
                        # quarantena, decide l'operatore.
                        inv.suggested_customer_id = candidate_id
                        inv.suggested_method = "name_ambiguous"
                        inv.suggested_score = 100
                        result["skipped_suggested"] += 1
                        logger.info(
                            f"Invoice {inv.invoice_number}: name-only merge with "
                            f"run-created customer {candidate_id} degraded to "
                            f"suggestion (P.IVA not verifiable on both sides)"
                        )
                        continue

                if existing_id:
                    inv.customer_id = existing_id
                    inv.match_method = "auto_created"
                    inv.match_score = 100
                    result["matched_within_run"] += 1
                    continue

                new_customer = Customer(
                    ragione_sociale=name if name else f"Cliente P.IVA {piva}",
                    ragione_sociale_normalized=name_norm,
                    partita_iva=piva,
                    source=inv.source_platform,
                )
                session.add(new_customer)
                session.flush()  # Get the ID

                inv.customer_id = new_customer.id
                inv.match_method = "auto_created"
                inv.match_score = 100
                result["auto_created"] += 1

                if piva:
                    run_piva_map[piva] = new_customer.id
                if name_norm:
                    run_name_map[name_norm] = (new_customer.id, piva)

                logger.info(
                    f"Auto-created customer '{new_customer.ragione_sociale}' "
                    f"(P.IVA: {piva or 'N/A'}) from {inv.source_platform} invoice {inv.invoice_number}"
                )
            except Exception as e:
                logger.warning(f"Error processing invoice {inv.invoice_number} for auto-create: {e}")
                continue

        session.commit()
        _persist_sync_status("auto_create", result)

        session.add(ActivityLog(
            action="auto_create",
            entity_type="customer",
            details=result,
        ))
        session.commit()

        logger.info(f"Auto-create complete: {result}")
    except Exception as e:
        result["error"] = str(e)
        logger.error(f"Error in auto-create: {e}", exc_info=True)
        try:
            session.rollback()
        except Exception:
            pass
    finally:
        session.close()

    return result


def _match_orders_task() -> dict:
    """Match invoices to Shopify orders by customer + amount + date.

    For each customer with a shopify_id, fetches their Shopify orders
    and matches unlinked invoices by amount (±1% tolerance on total OR
    subtotal) and date proximity (within ORDER_MATCH_MAX_DAYS days).
    """
    session = get_session_direct()
    result = {
        "matched": 0, "customers_processed": 0,
        "errors": [], "already_matched": 0, "near_misses": [],
    }
    try:
        # Get all customers that have a shopify_id (esclusi i fusi: un dup
        # deduplicato non deve attrarre ordini alla scheda morta).
        customers = session.query(Customer).filter(
            Customer.shopify_id.isnot(None),
            Customer.merged_into.is_(None),
        ).all()

        if not customers:
            result["message"] = "No customers with shopify_id"
            return result

        shopify = ShopifyConnector()

        # UNA sola passata su tutti gli ordini dello store, poi indice
        # locale per cliente: sostituisce le N chiamate per-cliente (una per
        # cliente con fatture scoperte, ognuna a rischio 429→2s di attesa).
        all_orders = shopify.fetch_all_orders()
        orders_by_customer = defaultdict(list)
        for o in all_orders:
            cid = o.get("customer_id")
            if cid:
                orders_by_customer[cid].append(o)
        result["orders_fetched"] = len(all_orders)

        for cust in customers:
            # Get unmatched invoices for this customer
            # Ordinamento stabile: quando due fatture contendono lo stesso
            # ordine, l'assegnazione greedy deve essere riproducibile anche
            # su Postgres (senza ORDER BY l'ordine delle righe non lo è) —
            # vince la fattura più vecchia.
            unmatched_invoices = session.query(Invoice).filter(
                Invoice.customer_id == cust.id,
                Invoice.shopify_order_id.is_(None),
                # Una fattura di Odoo nasce da un ordine di Odoo: mai
                # agganciarla per importo a un ordine Shopify.
                Invoice.source_platform != "odoo",
            ).order_by(Invoice.issue_date.asc(), Invoice.id.asc()).all()

            if not unmatched_invoices:
                continue

            result["customers_processed"] += 1

            # Ordini di questo cliente dall'indice (il shopify_id può essere
            # un gid: normalizzato all'id numerico come nell'indice).
            numeric_id = shopify._extract_id_from_gid(cust.shopify_id)
            orders = orders_by_customer.get(numeric_id, [])

            if not orders:
                continue

            # Ordini già agganciati ad altre fatture del cliente: lo
            # stesso ordine non deve saldare due fatture, né in questo
            # run né rispetto ai run precedenti.
            used_order_ids = {
                oid for (oid,) in session.query(
                    Invoice.shopify_order_id
                ).filter(
                    Invoice.customer_id == cust.id,
                    Invoice.shopify_order_id.isnot(None),
                ).all()
            }

            for inv in unmatched_invoices:
                best_match, near_miss = _find_best_order_match(
                    inv, orders, used_order_ids
                )
                if best_match:
                    inv.shopify_order_id = best_match["id"]
                    inv.shopify_order_number = (
                        best_match["name"]
                    )
                    used_order_ids.add(best_match["id"])
                    result["matched"] += 1
                    logger.info(
                        f"Matched invoice {inv.invoice_number}"
                        f" → order {best_match['name']}"
                    )
                elif near_miss and len(
                    result["near_misses"]
                ) < ORDER_MATCH_MAX_NEAR_MISSES:
                    # Miglior candidato SCARTATO: rende diagnosticabile
                    # il tuning dei criteri (perché una fattura non si è
                    # agganciata? di quanto ha mancato importo/finestra?).
                    result["near_misses"].append({
                        "invoice": inv.invoice_number,
                        **near_miss,
                    })

        session.commit()

        _persist_sync_status("order_matching", result)
        activity = ActivityLog(
            action="order_matching",
            entity_type="invoice",
            details=result,
        )
        session.add(activity)
        session.commit()

        logger.info(f"Order matching complete: {result}")
    except Exception as e:
        result["error"] = str(e)
        logger.error(
            f"Error in order matching: {e}", exc_info=True
        )
        try:
            session.rollback()
        except Exception:
            pass
    finally:
        session.close()

    return result


def _find_best_order_match(
    invoice, orders, used_order_ids=None
):
    """Find the best Shopify order match for an invoice.

    Matching criteria:
    1. Importo: fattura entro l'1% (min €0.50) del total_price O del
       subtotal_price dell'ordine — l'ordine può essere ex-IVA mentre
       la fattura è IVA inclusa (differenza sistematica ~22%: sul solo
       total_price il match non scattava mai).
    2. Data: |data fattura − data ordine| ≤ ORDER_MATCH_MAX_DAYS.

    Gli ordini in used_order_ids (già agganciati ad altre fatture)
    sono esclusi: lo stesso ordine non può saldare due fatture.

    Returns:
        (best_order, near_miss) — best_order è None se nessun match;
        near_miss descrive il miglior candidato SCARTATO (ordine, delta
        importo, distanza in giorni) per la diagnostica del tuning.
    """
    if not invoice.issue_date:
        # Senza data il match per solo importo è troppo fragile (il primo
        # ordine entro tolleranza vince e il link è sticky: mai più
        # ricontrollato). Meglio nessun match: la data arriva col sync.
        return None, None

    used_order_ids = used_order_ids or set()
    best = None
    best_score = float("inf")
    near_miss = None
    near_score = float("inf")

    for order in orders:
        if order["id"] in used_order_ids:
            continue

        # Un ordine annullato/stornato/rimborsato non può essere la pezza
        # d'appoggio di un credito aperto: citarlo al debitore sarebbe un
        # errore, e brucerebbe l'aggancio per l'ordine reale gemello
        # (ripiazzato identico dopo un pagamento fallito).
        if order.get("cancelled_at") or order.get("financial_status") in ("voided", "refunded"):
            continue

        # Delta importo: il migliore tra totale (IVA inclusa) e
        # imponibile (ex-IVA) dell'ordine.
        amounts = [order["total_price"]]
        if order.get("subtotal_price"):
            amounts.append(order["subtotal_price"])
        amt_diff = min(
            abs(a - invoice.amount) for a in amounts
        )
        tolerance = max(invoice.amount * 0.01, 0.50)

        # Date check — parse order date
        try:
            order_date_str = order["created_at"][:10]
            order_date = datetime.strptime(
                order_date_str, "%Y-%m-%d"
            ).date()
        except (ValueError, TypeError):
            continue

        day_diff = abs(
            (invoice.issue_date - order_date).days
        )

        if amt_diff > tolerance or day_diff > ORDER_MATCH_MAX_DAYS:
            # Candidato scartato: si tiene il più vicino (importo e
            # data normalizzati) come near-miss diagnostico.
            miss_score = (
                amt_diff / max(invoice.amount, 1)
                + day_diff / ORDER_MATCH_MAX_DAYS
            )
            if miss_score < near_score:
                near_score = miss_score
                near_miss = {
                    "order": order.get("name") or str(order["id"]),
                    "amount_delta": round(amt_diff, 2),
                    "days": day_diff,
                }
            continue

        # Score: lower is better (prefer closer date +
        # closer amount)
        score = day_diff + (amt_diff / max(tolerance, 1))
        if score < best_score:
            best_score = score
            best = order

    return best, near_miss


def _run_matching_task() -> dict:
    """Background task to run invoice-customer matching."""
    session = get_session_direct()
    try:
        logger.info("Running invoice-customer matching...")
        result = run_matching(session)
        logger.info(f"Matching result: {result}")

        _persist_sync_status("matching", result)

        # Log activity
        activity = ActivityLog(
            action="match",
            entity_type="invoice",
            details=result
        )
        session.add(activity)
        session.commit()

        return result
    except Exception as e:
        logger.error(f"Error running matching: {e}", exc_info=True)
        error_result = {"error": str(e)}
        _persist_sync_status("matching", error_result)
        try:
            session.rollback()
        except Exception:
            pass
        return error_result
    finally:
        session.close()


def _case_lifecycle_task(allow_close: bool = True) -> dict:
    """Background task: apre/aggancia/chiude le pratiche di recupero."""
    session = get_session_direct()
    try:
        logger.info(f"Updating case lifecycle (allow_close={allow_close})...")
        result = update_case_lifecycle(session, allow_close=allow_close)
        result["allow_close"] = allow_close
        _persist_sync_status("cases", result)

        session.add(ActivityLog(
            action="case_lifecycle",
            entity_type="case",
            details=result,
        ))
        session.commit()
        return result
    except Exception as e:
        logger.error(f"Error in case lifecycle: {e}", exc_info=True)
        error_result = {"error": str(e)}
        _persist_sync_status("cases", error_result)
        try:
            session.rollback()
        except Exception:
            pass
        return error_result
    finally:
        session.close()


def _locked_task(task_fn):
    """Wrapper: run a sync task under the global _sync_lock.

    If the lock is already held (another sync is running), the task
    is skipped and an error result is returned instead of blocking.
    """
    def wrapper():
        if not _sync_lock.acquire(blocking=False):
            logger.warning(f"Skipping {task_fn.__name__}: another sync is already running")
            return {"error": "Another sync operation is already running. Try again later."}
        try:
            return task_fn()
        finally:
            _sync_lock.release()
    wrapper.__name__ = task_fn.__name__
    return wrapper


def _reconcile_incassi_task() -> dict:
    """Riconciliazione IMMEDIATA degli incassi: esegue il passo fatture +
    rilevamento pagamenti DUE VOLTE di fila.

    Perché due volte: il rilevamento marca 'paid' solo alla SECONDA assenza
    consecutiva su fetch COMPLETI (PAID_ABSENCE_STREAK=2, che NON si tocca —
    è la rete di sicurezza contro una riga persa per un attimo dal fetch). Con
    lo scheduler orario servono ~2 ore. Qui, su richiesta dell'owner, si fanno
    i due passaggi subito: una fattura già sparita dalla lista FatturaPro
    (incasso registrato) passa da streak 0 → 2 e viene marcata pagata ADESSO.

    Sicurezza ereditata: il rilevamento è già gated su `partial` DENTRO
    _sync_invoices_task (un fetch incompleto non marca nulla). Qui non si
    reimplementa nulla — si chiama il task esistente e si legge il suo flag
    `partial`. Al primo passaggio parziale ci si ferma e si è onesti.

    Lock: usa lo STESSO _sync_lock degli altri sync. Se un sync completo è già
    in corso, degrada con grazia (niente doppio rilevamento in parallelo che
    corromperebbe missing_streak, niente deadlock). _sync_invoices_task NON
    prende il lock da sé (lo fa il wrapper _locked_task / il full sync), quindi
    chiamarlo qui mentre teniamo il lock è sicuro (nessuna rientranza).

    Ritorna: {passes, marked_paid, partial, message}.
    """
    if not _sync_lock.acquire(blocking=False):
        logger.warning("Reconcile incassi saltato: un altro sync è in corso")
        return {
            "passes": 0,
            "marked_paid": 0,
            "partial": False,
            "message": "Sincronizzazione già in corso, riprova",
        }
    try:
        passes = 0
        marked_paid = 0
        partial = False
        for _ in range(2):
            res = _sync_invoices_task()
            passes += 1
            fp = res.get("fatturapro", {}) if isinstance(res, dict) else {}
            marked_paid += fp.get("paid_detected", 0) or 0
            if fp.get("partial"):
                # Lista incompleta: il task non ha marcato nulla (gate su
                # partial). Fermarsi — un secondo passaggio sarebbe altrettanto
                # cieco. Si dice all'operatore di riprovare tra poco.
                partial = True
                break

        # Gli incassi delle fatture nuove sono in Odoo: una lettura basta (lì
        # «pagata» è un fatto, non un'assenza da confermare). Mai un'eccezione.
        odoo_problem = False
        try:
            from backend.api.sync_odoo import sync_odoo_invoices_task
            odoo = sync_odoo_invoices_task()
            if odoo.get("configured"):
                marked_paid += odoo.get("paid_detected", 0) or 0
                odoo_problem = not odoo.get("success") or bool(odoo.get("partial"))
        except Exception as e:
            logger.error("Reconcile incassi: lettura Odoo non riuscita (%s)", type(e).__name__)
            odoo_problem = True

        if marked_paid:
            message = (
                "1 incasso registrato" if marked_paid == 1
                else f"{marked_paid} incassi registrati"
            )
            if odoo_problem:
                message += " (Odoo non letto: riprova tra poco per le fatture di Odoo)"
        elif partial:
            message = "Lista FatturaPro incompleta, riprova tra poco"
        elif odoo_problem:
            message = "Nessun nuovo incasso su FatturaPro; Odoo non letto, riprova tra poco"
        else:
            message = "Nessun nuovo incasso da registrare"

        return {
            "passes": passes,
            "marked_paid": marked_paid,
            "partial": partial,
            "message": message,
        }
    finally:
        _sync_lock.release()


@router.post("/invoices")
async def sync_invoices(background_tasks: BackgroundTasks):
    """Trigger manual sync of invoices from FatturaPro."""
    def _both():
        try:
            return _sync_invoices_task()
        finally:
            # Odoo si legge comunque, anche se FatturaPro ha avuto un problema.
            from backend.api.sync_odoo import sync_odoo_invoices_task
            sync_odoo_invoices_task()

    background_tasks.add_task(_locked_task(_both))
    return {
        "status": "sync_started",
        "message": "Invoice sync started in background"
    }


@router.post("/reconcile-incassi")
def reconcile_incassi():
    """Aggiorna incassi ADESSO: due passaggi di fetch+rilevamento pagamenti in
    serie, così un incasso già registrato in FatturaPro si vede subito invece
    di attendere due sync orari.

    Endpoint SINCRONO (def → threadpool FastAPI): a differenza degli altri
    sync (fire-and-forget in background) qui l'operatore vuole l'esito SUBITO
    ({passes, marked_paid, partial, message}). Il lavoro è breve (due fetch) e
    protetto dal medesimo _sync_lock, quindi non si accavalla col full sync.
    """
    return _reconcile_incassi_task()


@router.post("/customers")
async def sync_customers(background_tasks: BackgroundTasks):
    """Trigger manual sync of customers from Shopify."""
    background_tasks.add_task(_locked_task(_sync_customers_task))
    return {
        "status": "sync_started",
        "message": "Customer sync started in background"
    }


@router.post("/matching")
async def sync_matching(background_tasks: BackgroundTasks):
    """Trigger manual matching run."""
    background_tasks.add_task(_locked_task(_run_matching_task))
    return {
        "status": "sync_started",
        "message": "Matching sync started in background"
    }


@router.post("/order-matching")
async def sync_order_matching(background_tasks: BackgroundTasks):
    """Match invoices to Shopify orders by amount + date."""
    background_tasks.add_task(_locked_task(_match_orders_task))
    return {
        "status": "sync_started",
        "message": "Order matching started in background",
    }


@router.post("/cases")
async def sync_cases(background_tasks: BackgroundTasks):
    """Trigger manual case lifecycle update."""
    background_tasks.add_task(_locked_task(_case_lifecycle_task))
    return {
        "status": "sync_started",
        "message": "Case lifecycle update started in background",
    }


def _full_sync_task(include_order_matching: bool = True, manual: bool = False) -> dict:
    """Run full sync sequentially:
    invoices → customers → [repair] → matching → auto-create → cases →
    order matching.

    L'aggancio ordini è l'ULTIMO passo e il più lento (interroga Shopify):
    non serve per vedere/lavorare gli insoluti (attacca solo il numero
    d'ordine alla fattura). Sta DOPO 'cases' apposta — il marker che la
    Dashboard attende (cases.last_sync) scatta a ~2 min, così l'operatore
    non aspetta i minuti dell'aggancio ordini. Il fetch di fatture e clienti
    NUOVI resta invariato (passi 1-4).

    include_order_matching=False → SALTA l'aggancio ordini Shopify: è la
    modalità del sync ORARIO automatico (leggera, non rate-limited). Fatture,
    clienti, abbinamenti e pratiche vengono comunque aggiornati; l'aggancio
    ordini gira solo nel sync giornaliero e allo startup (una volta al giorno).

    Il tracker _sync_progress viene popolato all'inizio di ogni passo così la
    Dashboard può mostrare l'avanzamento live (running=True fino al finally).

    Uses a mutex to prevent concurrent full syncs from corrupting data.
    """
    if not _sync_lock.acquire(blocking=False):
        logger.warning("Full sync already in progress, skipping")
        return {"error": "Sync already in progress"}

    # 8 passi col full sync, 7 senza l'aggancio ordini finale (in più: la
    # deduplica anagrafica prima delle pratiche).
    total_steps = 8 if include_order_matching else 7
    now_iso = datetime.utcnow().isoformat()
    _sync_progress["running"] = True
    _sync_progress["manual"] = manual
    _sync_progress["include_order_matching"] = include_order_matching
    _sync_progress["total_steps"] = total_steps
    _sync_progress["step_index"] = 0
    _sync_progress["step_key"] = None
    _sync_progress["step_label"] = None
    _sync_progress["started_at"] = now_iso
    _sync_progress["updated_at"] = now_iso

    try:
        logger.info(
            "Starting full sync (sequential, include_order_matching=%s)...",
            include_order_matching,
        )
        results = {}

        # Step 1: Sync invoices first (gets latest data from platforms)
        _set_progress("invoices", "Fatture (FatturaPro)", 1, total_steps)
        try:
            results["invoices"] = _sync_invoices_task()
        except Exception as e:
            logger.error(f"Invoice sync failed: {e}", exc_info=True)
            results["invoices"] = {"error": str(e)}

        # Step 1 bis: le fatture NUOVE (dal 1/1/2027) vivono in Odoo. Fonte
        # separata, righe separate (source_platform «odoo»): un errore qui non
        # tocca FatturaPro, e viceversa. Il passo non solleva mai eccezioni.
        _set_progress("invoices", "Fatture (Odoo)", 1, total_steps)
        try:
            from backend.api.sync_odoo import sync_odoo_invoices_task
            results["invoices_odoo"] = sync_odoo_invoices_task()
        except Exception as e:
            logger.error("Odoo invoice sync failed: %s", type(e).__name__)
            results["invoices_odoo"] = {"error": type(e).__name__}

        # Step 2: Sync customers from Shopify
        _set_progress("customers", "Clienti (Shopify)", 2, total_steps)
        try:
            results["customers"] = _sync_customers_task()
        except Exception as e:
            logger.error(f"Customer sync failed: {e}", exc_info=True)
            results["customers"] = {"error": str(e)}

        # Step 3: Repair RICORRENTE degli abbinamenti. Gira QUI, dopo che
        # il sync fatture ha popolato le P.IVA reali dall'anagrafica: le
        # contraddizioni P.IVA sono visibili e i casi legacy tipo
        # QOQA→Rooftop vengono separati. Il lock è già del full sync,
        # quindi si chiama repair_matches direttamente (niente doppio lock).
        # SOLO su enrichment COMPLETO: la P.IVA che il repair legge viene
        # dall'ANAGRAFICA — con fetch parziali un detach potrebbe basarsi su
        # dati incompleti; si salta il ciclo e si ritenta al successivo.
        _set_progress("repair", "Riparazione abbinamenti", 3, total_steps)
        inv_res = results.get("invoices", {})
        fp_res = inv_res.get("fatturapro", {}) if isinstance(inv_res, dict) else {}
        enrichment_complete = (
            fp_res.get("success")
            and not fp_res.get("partial")
            and fp_res.get("anagrafica_ok")
        )
        if enrichment_complete:
            try:
                from backend.engine.repair import repair_matches
                repair_session = get_session_direct()
                try:
                    results["repair"] = repair_matches(repair_session)
                finally:
                    repair_session.close()
            except Exception as e:
                logger.error(f"Match repair (in sync) failed: {e}", exc_info=True)
                results["repair"] = {"error": str(e)}
        else:
            logger.info(
                "Match repair skipped: invoice/anagrafica fetch incomplete "
                "(partial=%s, anagrafica_ok=%s) — will retry next cycle",
                fp_res.get("partial"), fp_res.get("anagrafica_ok"),
            )

        # Step 4: Matching (abbinamenti sicuri + quarantena suggerimenti)
        _set_progress("matching", "Abbinamento fatture", 4, total_steps)
        try:
            results["matching"] = _run_matching_task()
        except Exception as e:
            logger.error(f"Matching failed: {e}", exc_info=True)
            results["matching"] = {"error": str(e)}

        # Step 5: Auto-create clienti SOLO per fatture senza alcun candidato
        # (deve girare DOPO il matching, mai prima)
        _set_progress("auto_create", "Creazione clienti mancanti", 5, total_steps)
        try:
            results["auto_create"] = _auto_create_task()
        except Exception as e:
            logger.error(f"Auto-create failed: {e}", exc_info=True)
            results["auto_create"] = {"error": str(e)}

        # Step 6: Deduplica anagrafica — fonde le schede che sono la stessa
        # azienda (stessa P.IVA italiana checksum-valida + nome corrispondente).
        # Gira DOPO auto-create (tutti i clienti esistono) e PRIMA delle
        # pratiche, così il survivor riceve subito stato/pratica giusti. Le
        # fatture del duplicato sono ripuntate dal merge → matching/repair (già
        # passati) non le ri-splittano; i cluster non corrispondenti restano
        # per l'approvazione manuale. Sessione dedicata: commit per-cluster.
        _set_progress("merge", "Deduplica clienti", 6, total_steps)
        try:
            from backend.engine.merge import auto_merge_exact_piva
            merge_session = get_session_direct()
            try:
                results["merge"] = auto_merge_exact_piva(merge_session)
            finally:
                merge_session.close()
        except Exception as e:
            logger.error(f"Auto-merge failed: {e}", exc_info=True)
            results["merge"] = {"error": str(e)}

        # Step 7: Case lifecycle. Con fetch fatture PARZIALE la payment
        # detection non è affidabile → niente chiusure (solo aperture).
        # È l'ULTIMO passo "interattivo": il suo marker (cases.last_sync)
        # segnala alla Dashboard che i dati che servono sono pronti.
        _set_progress("cases", "Pratiche di recupero", 7, total_steps)
        try:
            invoices_result = results.get("invoices", {})
            fp = invoices_result.get("fatturapro", {}) if isinstance(invoices_result, dict) else {}
            fetch_ok = bool(fp.get("success")) and not fp.get("partial")
            results["cases"] = _case_lifecycle_task(allow_close=fetch_ok)
        except Exception as e:
            logger.error(f"Case lifecycle failed: {e}", exc_info=True)
            results["cases"] = {"error": str(e)}

        # Step 8 (enrichment finale): aggancio ordini Shopify. Ultimo e più
        # lento — la Dashboard ha già smesso di attendere (marker cases).
        # Attacca solo shopify_order_id/number a fatture già presenti: non
        # crea clienti né fatture, quindi ritardarlo (o saltarlo nel sync
        # orario) non perde nulla di nuovo.
        if include_order_matching:
            logger.info("Interactive sync complete; order matching (enrichment) follows")
            _set_progress("order_matching", "Aggancio ordini Shopify", 8, total_steps)
            try:
                results["order_matching"] = _match_orders_task()
            except Exception as e:
                logger.error(
                    f"Order matching failed: {e}", exc_info=True
                )
                results["order_matching"] = {"error": str(e)}
        else:
            logger.info("Full sync completed (order matching skipped: light/hourly run)")

        # Snapshot storico dello scaduto per il grafico di evoluzione. Gira in
        # coda, dopo che pratiche e pagamenti sono aggiornati. NON deve
        # rallentare né FAR FALLIRE il sync: se esplode, si logga e si
        # prosegue — il sync vale più di un punto del grafico. Un solo
        # snapshot al giorno (UPSERT), quindi il sync orario lo riaggiorna.
        try:
            from backend.engine.overdue_history import record_overdue_snapshot
            snap_session = get_session_direct()
            try:
                record_overdue_snapshot(snap_session)
            finally:
                snap_session.close()
        except Exception as e:
            logger.error(
                f"Overdue snapshot failed (non-fatal, sync continues): {e}",
                exc_info=True,
            )

        logger.info(f"Full sync completed: {results}")
        return results
    finally:
        _clear_progress()
        _sync_lock.release()


@router.post("/full")
async def sync_full(background_tasks: BackgroundTasks):
    """Trigger full sync (sequential):
    invoices → customers → matching → auto-create → cases → order matching.

    Trigger MANUALE dalla Dashboard → sync COMPLETO (con aggancio ordini) e
    manual=True nel tracker di progresso."""
    background_tasks.add_task(_full_sync_task, include_order_matching=True, manual=True)

    return {
        "status": "sync_started",
        "message": "Full sync started in background"
    }


@router.get("/status")
async def get_sync_status():
    """Get the last sync timestamps and results.

    - last_sync: esito per-step persistito (marker cases = fine pipeline)
    - progress: avanzamento LIVE del full sync in corso (running/step_index/
      total_steps/step_label) — la Dashboard lo mostra sotto il pulsante
    - scheduler: stato dello scheduler (cron giornaliero + orario)
    """
    _load_sync_state()
    return {
        "last_sync": _sync_status,
        "progress": dict(_sync_progress),
        "scheduler": get_scheduler_status(),
    }


@router.post("/cleanup-stale-f24")
def cleanup_stale_f24():
    """Mark all Fattura24 invoices as paid (cleanup for stale data when F24 API is unavailable).

    This is a one-off maintenance endpoint. Use CSV import to re-add F24 invoices if needed.
    """
    session = get_session_direct()
    try:
        stale = session.query(Invoice).filter(
            Invoice.source_platform == "fatture24",
            Invoice.status != "paid",
        ).all()

        count = 0
        for inv in stale:
            # Residuo fotografato prima dell'azzeramento (vedi paid_at).
            inv.amount_due_at_paid = inv.amount_due
            inv.paid_at = datetime.utcnow()
            inv.status = "paid"
            inv.payment_pending = None
            inv.bounced_at = None
            inv.bounced_note = None
            inv.amount_due = 0
            inv.days_overdue = 0
            count += 1

        session.commit()

        # Log activity
        activity = ActivityLog(
            action="cleanup_stale_f24",
            entity_type="invoice",
            details={"marked_paid": count}
        )
        session.add(activity)
        session.commit()

        logger.info(f"Cleanup: marked {count} stale Fattura24 invoices as paid")
        return {"marked_paid": count, "message": f"Marked {count} Fattura24 invoices as paid"}
    except Exception as e:
        logger.error(f"Error in F24 cleanup: {e}", exc_info=True)
        session.rollback()
        return {"error": str(e)}
    finally:
        session.close()


@router.post("/import-csv")
async def import_csv(file: UploadFile = File(...)):
    """
    Import invoices from a CSV file (e.g. exported from Fattura24).

    Expected CSV columns (flexible matching, case-insensitive):
    - Invoice Number: numero, invoice_number, numero_fattura, n_documento
    - Customer Name: cliente, customer, ragione_sociale, destinatario
    - P.IVA: partita_iva, piva, p_iva, vat
    - Amount: importo, amount, totale, total
    - Amount Due: saldo, amount_due, da_incassare, balance
    - Issue Date: data, issue_date, data_emissione, data_documento
    - Due Date: scadenza, due_date, data_scadenza

    Returns import statistics.
    """
    session = get_session_direct()
    result = {"created": 0, "updated": 0, "skipped": 0, "errors": [], "total_rows": 0}

    try:
        content = await file.read()
        text = content.decode("utf-8-sig")  # Handle BOM

        # Auto-detect delimiter
        first_line = text.split("\n")[0]
        if ";" in first_line and "," not in first_line:
            reader = csv.DictReader(StringIO(text), delimiter=";")
        elif "\t" in first_line:
            reader = csv.DictReader(StringIO(text), delimiter="\t")
        else:
            reader = csv.DictReader(StringIO(text), delimiter=",")

        # Column mapping - map common Italian/English column names to our fields
        COLUMN_MAP = {
            # invoice_number
            "numero": "invoice_number",
            "invoice_number": "invoice_number",
            "numero_fattura": "invoice_number",
            "n_documento": "invoice_number",
            "numero documento": "invoice_number",
            "n. documento": "invoice_number",
            "documento": "invoice_number",
            # customer_name
            "cliente": "customer_name",
            "customer": "customer_name",
            "ragione_sociale": "customer_name",
            "ragione sociale": "customer_name",
            "destinatario": "customer_name",
            "nome": "customer_name",
            # piva
            "partita_iva": "piva",
            "partita iva": "piva",
            "piva": "piva",
            "p_iva": "piva",
            "p.iva": "piva",
            "p. iva": "piva",
            "vat": "piva",
            "codice fiscale": "piva",
            # amount
            "importo": "amount",
            "amount": "amount",
            "totale": "amount",
            "total": "amount",
            # amount_due
            "saldo": "amount_due",
            "amount_due": "amount_due",
            "da_incassare": "amount_due",
            "da incassare": "amount_due",
            "balance": "amount_due",
            "residuo": "amount_due",
            # issue_date
            "data": "issue_date",
            "issue_date": "issue_date",
            "data_emissione": "issue_date",
            "data emissione": "issue_date",
            "data_documento": "issue_date",
            "data documento": "issue_date",
            # due_date
            "scadenza": "due_date",
            "due_date": "due_date",
            "data_scadenza": "due_date",
            "data scadenza": "due_date",
        }

        def map_row(row):
            """Map CSV columns to our field names."""
            mapped = {}
            for csv_col, value in row.items():
                if csv_col is None:
                    continue
                key = COLUMN_MAP.get(csv_col.strip().lower())
                if key and value and value.strip():
                    mapped[key] = value.strip()
            return mapped

        def parse_amount(s):
            """Parse Italian or English formatted currency amount."""
            if not s:
                return 0.0
            # Remove currency symbols and spaces
            s = s.replace("€", "").replace("$", "").strip()
            # Handle Italian format: 1.234,56
            if "," in s and "." in s:
                if s.index(",") > s.index("."):
                    # Italian: 1.234,56
                    s = s.replace(".", "").replace(",", ".")
                # else English: 1,234.56
                else:
                    s = s.replace(",", "")
            elif "," in s:
                # Could be Italian decimal: 123,45
                s = s.replace(",", ".")
            try:
                return float(s)
            except (ValueError, TypeError):
                return 0.0

        def parse_date(s):
            """Parse date in various formats."""
            if not s:
                return None
            # Try common formats
            for fmt in ["%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%Y/%m/%d"]:
                try:
                    return datetime.strptime(s, fmt).date()
                except ValueError:
                    continue
            return None

        for row_num, row in enumerate(reader, start=1):
            result["total_rows"] += 1
            mapped = map_row(row)

            if not mapped.get("invoice_number"):
                result["skipped"] += 1
                result["errors"].append(f"Row {row_num}: missing invoice number")
                continue

            inv_num = mapped["invoice_number"]

            # Check if already exists — MA la numerazione delle fatture
            # italiane riparte ogni anno: la "45" del 2025 (YOHO) NON è
            # la "45" del 2024 (Domò), e la chiave dell'upsert non ha né
            # anno né cliente. Aggiornare la riga sbagliata sovrascrive
            # una fattura GIÀ ABBINATA cambiandole nome e importi senza
            # ri-matcharla: si aggiorna solo la riga con lo STESSO nome
            # cliente normalizzato; altrimenti è un'altra fattura reale
            # e si crea una nuova riga.
            csv_name_norm = normalize_ragione_sociale(
                mapped.get("customer_name") or ""
            )
            issue_date = parse_date(mapped.get("issue_date"))
            existing = None
            for cand in session.query(Invoice).filter_by(
                invoice_number=inv_num,
                source_platform="fatture24"
            ).all():
                cand_name_norm = normalize_ragione_sociale(
                    cand.customer_name_raw or ""
                )
                # Nome mancante da un lato: impossibile distinguere,
                # si mantiene il comportamento di update. La chiave
                # normalizzata diverge sui nomi-persona ('MERCURI
                # CHRISTIAN' vs 'Dr. Gahe di Mercuri Christian' → chiavi
                # diverse): un re-import della STESSA fattura nell'altra
                # forma è concordante per lo scorer robusto, gatato
                # sull'anno per non riunire clienti diversi.
                nomi_concordi = (
                    not csv_name_norm or not cand_name_norm
                    or csv_name_norm == cand_name_norm
                    or (
                        name_similarity_score(
                            mapped.get("customer_name") or "",
                            cand.customer_name_raw or "",
                        ) >= 100
                        and (
                            not issue_date or not cand.issue_date
                            or issue_date.year == cand.issue_date.year
                        )
                    )
                )
                if nomi_concordi:
                    existing = cand
                    break

            amount = parse_amount(mapped.get("amount", "0"))
            amount_due = parse_amount(mapped.get("amount_due", "0"))
            if amount_due == 0 and amount > 0:
                amount_due = amount  # If no separate balance, assume full amount due

            due_date = parse_date(mapped.get("due_date"))

            days_overdue = 0
            if due_date:
                days_overdue = max(0, (date.today() - due_date).days)

            if existing:
                existing.amount = amount
                existing.amount_due = amount_due
                existing.issue_date = issue_date or existing.issue_date
                if due_date:
                    existing.due_date = due_date
                    existing.due_date_source = "real"
                existing.customer_name_raw = mapped.get("customer_name") or existing.customer_name_raw
                existing.customer_piva_raw = mapped.get("piva") or existing.customer_piva_raw
                existing.days_overdue = days_overdue
                result["updated"] += 1
            else:
                new_invoice = Invoice(
                    invoice_number=inv_num,
                    amount=amount,
                    amount_due=amount_due,
                    issue_date=issue_date,
                    due_date=due_date,
                    due_date_source="real" if due_date else None,
                    customer_name_raw=mapped.get("customer_name"),
                    customer_piva_raw=mapped.get("piva"),
                    source_platform="fatture24",
                    days_overdue=days_overdue,
                )
                session.add(new_invoice)
                result["created"] += 1

        session.commit()

        # Log activity
        activity = ActivityLog(
            action="csv_import",
            entity_type="invoice",
            details={
                "filename": file.filename,
                "source": "fatture24",
                **result
            }
        )
        session.add(activity)
        session.commit()

        logger.info(f"CSV import complete: {result}")
        return result

    except Exception as e:
        logger.error(f"Error importing CSV: {e}", exc_info=True)
        session.rollback()
        result["errors"].append(str(e))
        return result
    finally:
        session.close()

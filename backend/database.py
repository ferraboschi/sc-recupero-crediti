"""Database setup and models using SQLAlchemy (PostgreSQL/SQLite).

Nota storica: le tabelle `messages` e `conversations` (pipeline di invio
automatico Twilio, mai attivata in produzione) non sono più mappate dal
codice ma restano nel database di produzione come archivio. Possono essere
eliminate manualmente quando si è certi di non doverle più consultare.
"""

import datetime
from sqlalchemy import (
    create_engine, Column, Integer, String, Float, Boolean,
    DateTime, Date, Text, ForeignKey, JSON, Index, event, text,
    UniqueConstraint,
)
from sqlalchemy.orm import declarative_base, sessionmaker, relationship
from backend.config import config

Base = declarative_base()


class Customer(Base):
    __tablename__ = "customers"

    id = Column(Integer, primary_key=True, autoincrement=True)
    shopify_id = Column(String, unique=True, nullable=True)
    ragione_sociale = Column(String, nullable=False)
    ragione_sociale_normalized = Column(String, nullable=True, index=True)
    # Bonifica nomi (assign-name-to-customer): l'operatore ha aggiornato la
    # ragione sociale dal documento — il sync clienti Shopify NON deve più
    # sovrascriverla, altrimenti il sync orario annulla la bonifica entro
    # un'ora (quel ramo riscrive i nomi a ogni giro).
    ragione_sociale_locked = Column(Boolean, default=False)
    partita_iva = Column(String, nullable=True, index=True)
    codice_fiscale = Column(String, nullable=True)
    codice_sdi = Column(String, nullable=True)
    phone = Column(String, nullable=True)
    phone_validated = Column(Boolean, default=False)
    phones_json = Column(JSON, nullable=True)  # [{"number": "+39...", "source": "shopify_billing", "label": "Fatturazione"}]
    email = Column(String, nullable=True)
    excluded = Column(Boolean, default=False)
    source = Column(String, default="shopify")  # shopify / fatturapro / fatture24 / manual
    tags = Column(String, nullable=True)
    # Deduplica anagrafica: se valorizzato, questa scheda è stata FUSA in
    # un'altra (stessa P.IVA). Resta nel DB per audit (mai hard-delete) ma va
    # ESCLUSA da liste/conteggi/ricerca/aggregati. La sopravvissuta è merged_into.
    # Le fatture/azioni/pratiche del duplicato sono già ripuntate alla
    # sopravvissuta al momento del merge (engine/merge.py).
    merged_into = Column(Integer, ForeignKey("customers.id"), nullable=True, index=True)
    # Recovery workflow — cache dello stato della pratica aperta, per liste/filtri.
    # La fonte di verità del ciclo di recupero è RecoveryCase.
    recovery_status = Column(String, default="idle")  # idle / first_contact / second_contact / lawyer / archived / waiting
    next_action_date = Column(Date, nullable=True)
    next_action_type = Column(String, nullable=True)  # first_contact / second_contact / lawyer / archive / wait
    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)

    # Relationships
    invoices = relationship("Invoice", back_populates="customer", foreign_keys="Invoice.customer_id")
    recovery_actions = relationship("RecoveryAction", back_populates="customer", order_by="RecoveryAction.created_at.desc()")
    recovery_cases = relationship("RecoveryCase", back_populates="customer", order_by="RecoveryCase.opened_at.desc()")
    # Intestazioni accettate (bonifica durevole): grafie che l'operatore ha
    # dichiarato appartenere a questo cliente. verify_invoice_customer le
    # consulta DAL VIVO — vale per le fatture presenti e future per costruzione.
    accepted_names = relationship(
        "CustomerAcceptedName",
        back_populates="customer",
        cascade="all, delete-orphan",
        order_by="CustomerAcceptedName.created_at.desc()",
    )


class CustomerAcceptedName(Base):
    """Intestazione accettata di un cliente: un tratto d'IDENTITÀ durevole.

    Il verificatore (verify_invoice_customer) consulta questa lista DAL VIVO:
    quando l'intestazione grezza di una fattura, normalizzata, è tra le
    accettate del cliente, la fattura esce dai problemi dell'audit e il
    semaforo diventa verde — per costruzione vale anche per le fatture FUTURE
    con la stessa intestazione (nessuna scrittura per-fattura, a differenza di
    audit_reviewed_at che vive sulla singola fattura).

    Non è una garanzia checksum (guaranteed=False sul verify): è una conferma
    UMANA, onesta e distinta. Reversibile (DELETE) e idempotente sull'UNIQUE.

    Tabella NUOVA: la crea create_all (nessuna migrazione ALTER necessaria).
    RLS abilitata in _enable_rls come per ogni altra tabella (Supabase).
    """
    __tablename__ = "customer_accepted_names"
    __table_args__ = (
        # Una sola riga per (cliente, intestazione normalizzata): l'add è
        # idempotente per costruzione, no-op se la grafia è già accettata.
        Index(
            "uq_customer_accepted_name",
            "customer_id", "name_normalized",
            unique=True,
        ),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    customer_id = Column(
        Integer, ForeignKey("customers.id"), nullable=False, index=True
    )
    # La CHIAVE del confronto: normalize_ragione_sociale dell'intestazione
    # grezza accettata (stessa normalizzazione del matching/verify).
    name_normalized = Column(String, nullable=False)
    # L'originale grezzo accettato (per la UI: mostra la grafia umana).
    note = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)

    # Relationships
    customer = relationship("Customer", back_populates="accepted_names")


class Invoice(Base):
    __tablename__ = "invoices"

    id = Column(Integer, primary_key=True, autoincrement=True)
    invoice_number = Column(String, nullable=False)
    amount = Column(Float, nullable=False)
    amount_due = Column(Float, nullable=False)
    issue_date = Column(Date, nullable=True)
    due_date = Column(Date, nullable=True)
    # Provenienza della scadenza: 'real' (dal gestionale/CSV), 'assumed'
    # (sintetizzata emissione+30gg), 'manual'. NULL è trattato come 'assumed'.
    due_date_source = Column(String, nullable=True)
    days_overdue = Column(Integer, default=0)
    customer_id = Column(Integer, ForeignKey("customers.id"), nullable=True)
    case_id = Column(Integer, ForeignKey("recovery_cases.id"), nullable=True)
    source_platform = Column(String, nullable=False)  # fatturapro / fatture24
    source_id = Column(String, nullable=True)
    shopify_order_id = Column(String, nullable=True)
    shopify_order_number = Column(String, nullable=True)  # e.g. "#SAK1234"
    status = Column(String, default="open")  # open / contacted / promised / paid / disputed / escalated
    customer_name_raw = Column(String, nullable=True)  # Original name from invoice
    customer_piva_raw = Column(String, nullable=True)  # Original P.IVA from invoice
    # Provenienza dell'abbinamento cliente:
    # piva / name_exact / fuzzy_confirmed / manual / auto_created / order /
    # legacy (abbinata prima dell'introduzione della provenance) /
    # unlinked (scollegata a mano: mai più auto-abbinata, solo suggerimenti)
    match_method = Column(String, nullable=True)
    match_score = Column(Integer, nullable=True)
    # Suggerimento in quarantena (fuzzy/P.IVA ambigua): richiede conferma manuale.
    suggested_customer_id = Column(Integer, nullable=True)
    suggested_score = Column(Integer, nullable=True)
    # fuzzy / piva_ambiguous / piva_name_mismatch / name_ambiguous /
    # name_exact_piva_unverified / legal_form_conflict (stessa insegna ma
    # ditta individuale vs società: entità giuridiche diverse);
    # per fatture 'unlinked' anche piva / name_exact (il match sarebbe stato
    # automatico, ma lo scollegamento manuale lo declassa a suggerimento)
    suggested_method = Column(String, nullable=True)
    # Payment detection per assenza: numero di fetch COMPLETI consecutivi
    # in cui la fattura è mancata dalla lista "Da incassare". Si marca paid
    # solo oltre soglia (vedi sync.PAID_ABSENCE_STREAK); azzerato quando la
    # fattura ricompare.
    missing_streak = Column(Integer, default=0)
    # Ultimo tentativo di enrichment dal dettaglio FatturaPro: permette la
    # rotazione del cap (prima le mai tentate, poi le più vecchie).
    detail_attempted_at = Column(DateTime, nullable=True)
    # Audit abbinamenti: quando l'operatore ha verificato a mano un
    # abbinamento dubbio/critico e lo considera ok. Valorizzato = esce dai
    # problemi dell'audit (a meno di include_reviewed).
    audit_reviewed_at = Column(DateTime, nullable=True)
    # ── Assegno in mano (decisione owner, Fase 3) — scritto SOLO dall'operatore,
    # MAI dall'importatore. Non azzera amount_due, non scrive su FatturaPro.
    # In incasso = payment_pending valorizzato E bounced_at NULL: esce dal
    # LAVORABILE (stop solleciti) ma resta nell'UNIVERSO in un bucket dedicato.
    payment_pending = Column(String, nullable=True)          # 'assegno' / 'revolut'
    payment_pending_at = Column(DateTime, nullable=True)     # registrazione
    payment_pending_expected = Column(Date, nullable=True)   # incasso previsto
    payment_pending_note = Column(Text, nullable=True)
    payment_pending_amount = Column(Float, nullable=True)    # residuo alla registrazione
    # Insoluto (reato): l'assegno è tornato indietro → la fattura torna
    # scaduta SUBITO, con allarme. bounced_at resta valorizzato finché non si
    # registra un nuovo assegno o la fattura viene pagata.
    bounced_at = Column(DateTime, nullable=True)
    bounced_note = Column(Text, nullable=True)
    # Nota dell'operatore SULLA FATTURA (registro per fattura, Fase 5):
    # modificabile in riga, viaggia nel dossier avvocato.
    recovery_note = Column(Text, nullable=True)
    # Stato SDI del documento su FatturaPro (Fase stato): draft (non ancora
    # trasmesso: modificabile/eliminabile, il numero può essere riassegnato),
    # sent (trasmesso, nessuna notifica ancora), consegnata, mancata_consegna,
    # scartata. Si importano SOLO consegnata / mancata_consegna (regola owner).
    sdi_state = Column(String, nullable=True)
    sdi_checked_at = Column(DateTime, nullable=True)
    # status == "void": documento che NON esiste (più) come fattura valida su
    # FatturaPro (bozza, scartato, numero riassegnato, eliminato prima della
    # trasmissione). Mai cancellata: resta per audit, fuori da ogni conteggio.
    voided_at = Column(DateTime, nullable=True)
    void_reason = Column(Text, nullable=True)
    # True quando source_id (doc_id FatturaPro) è stato assegnato/confermato
    # dal regime "identità = documento" (2026-09-14). Le righe storiche hanno
    # un doc_id FOSSILE: il vecchio sync abbinava per numero e riscriveva
    # nome/importi dalla riga che aveva quel numero, quindi per loro l'identità
    # che l'operatore ha visto e sollecitato è il NUMERO: adottano il doc_id
    # attuale al primo incontro.
    doc_id_verified = Column(Boolean, default=False)
    # Data di pagamento VERA: scritta nel momento in cui il sync marca la
    # fattura 'paid', azzerata se la fattura riapre. Da non confondere con
    # updated_at (onupdate: cambia a ogni modifica di riga, non è una data
    # di pagamento). NULL sulle righe già pagate prima della migrazione:
    # per quelle una data di pagamento vera non esiste e non va inventata —
    # il KPI le tiene separate come "storico stimato".
    paid_at = Column(DateTime, nullable=True)
    # Residuo fotografato all'atto del pagamento. Serve perché i punti che
    # marcano 'paid' azzerano amount_due: senza questo scatto, sommare il
    # residuo delle pagate darebbe sempre 0. È il valore da sommare per il
    # "recuperato" (l'importo PIENO sovrastima i pagamenti parziali).
    amount_due_at_paid = Column(Float, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)

    # Relationships
    customer = relationship("Customer", back_populates="invoices", foreign_keys=[customer_id])
    case = relationship("RecoveryCase", back_populates="invoices")


class RecoveryCase(Base):
    """Pratica di recupero: un ciclo di debito di un cliente.

    Si apre quando il cliente ha fatture scadute non pagate, si chiude a
    saldo (o per archiviazione/esclusione). Numerazione e tono dei solleciti
    contano le azioni della pratica, non tutta la storia del cliente.
    """
    __tablename__ = "recovery_cases"
    __table_args__ = (
        # Una sola pratica aperta per cliente — l'invariante su cui poggiano
        # numerazione, dedup e chiusure. Definito sul modello così vale
        # anche nei DB creati da create_all (test inclusi), oltre che nella
        # migrazione raw per il DB live.
        Index(
            "uq_open_case_per_customer", "customer_id",
            unique=True,
            sqlite_where=text("status = 'open'"),
            postgresql_where=text("status = 'open'"),
        ),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    customer_id = Column(Integer, ForeignKey("customers.id"), nullable=False, index=True)
    status = Column(String, default="open", nullable=False)  # open / closed
    opened_at = Column(DateTime, default=datetime.datetime.utcnow)
    closed_at = Column(DateTime, nullable=True)
    # paid: tutte le fatture del ciclo saldate.
    # no_overdue: svuotata senza saldo (es. scadenze corrette nel futuro) — riapribile.
    # resolved: rimaste solo fatture contestate.
    # archived: archiviata dall'operatore. excluded: cliente escluso.
    closed_reason = Column(String, nullable=True)
    # Contatti ereditati dalla pratica precedente chiusa per archiviazione /
    # passata all'avvocato: il tono non riparte mai dal sollecito cordiale.
    inherited_contacts = Column(Integer, default=0)
    reopened_after_archive = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)

    # Relationships
    customer = relationship("Customer", back_populates="recovery_cases")
    invoices = relationship("Invoice", back_populates="case")
    actions = relationship("RecoveryAction", back_populates="case")


class RecoveryAction(Base):
    """Tracks recovery workflow actions per customer."""
    __tablename__ = "recovery_actions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    customer_id = Column(Integer, ForeignKey("customers.id"), nullable=False)
    case_id = Column(Integer, ForeignKey("recovery_cases.id"), nullable=True)
    action_type = Column(String, nullable=False)  # first_contact / second_contact / lawyer / archive / wait / note
    scheduled_date = Column(Date, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    outcome = Column(String, nullable=True)  # contacted / promised / partial_payment / paid / unreachable / disputed / no_answer
    notes = Column(Text, nullable=True)
    # Canale del sollecito registrato automaticamente: whatsapp_copy / whatsapp_link / phone / email
    channel = Column(String, nullable=True)
    # Fatture citate nel sollecito (lista di invoice id)
    invoice_ids = Column(JSON, nullable=True)
    # Azione annullata (non conta, nascosta da todos/calendario).
    # cancelled_reason: case_closed / superseded_by_sollecito / customer_excluded / undo
    cancelled = Column(Boolean, default=False)
    cancelled_reason = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)

    # Relationships
    customer = relationship("Customer", back_populates="recovery_actions")
    case = relationship("RecoveryCase", back_populates="actions")


class RecoveryActionInvoice(Base):
    """Normalizza RecoveryAction.invoice_ids: UNA riga per (azione, fattura).

    Rende autorevole la numerazione PER-FATTURA dei solleciti: quante volte
    una singola fattura è stata sollecitata = COUNT ... GROUP BY invoice_id su
    questa tabella (niente cache = niente drift, niente N+1). `invoice_ids`
    sull'azione resta popolato in parallelo (dual-write) finché la transizione
    non è completa — degrado grazioso se il prod è indietro di una migration.

    Tabella NUOVA: la crea create_all (nessuna ALTER necessaria). Il backfill
    dello storico è una-tantum (engine/action_invoices.py, marker in
    sync_state).
    """
    __tablename__ = "recovery_action_invoices"

    # ON DELETE CASCADE difensivo: oggi né azioni né fatture vengono mai
    # hard-deleted (si marcano cancelled/annullata), ma se un domani succedesse
    # le righe di join se ne andrebbero con loro invece di violare la FK.
    action_id = Column(
        Integer, ForeignKey("recovery_actions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    invoice_id = Column(
        Integer, ForeignKey("invoices.id", ondelete="CASCADE"),
        primary_key=True, index=True,
    )


class ActivityLog(Base):
    __tablename__ = "activity_log"

    id = Column(Integer, primary_key=True, autoincrement=True)
    timestamp = Column(DateTime, default=datetime.datetime.utcnow)
    action = Column(String, nullable=False)  # sync / match / status_change / case_opened / case_closed / sollecito ...
    details = Column(JSON, nullable=True)
    entity_type = Column(String, nullable=True)  # invoice / customer / case / recovery_action
    entity_id = Column(Integer, nullable=True)


class InvoiceReminderEmail(Base):
    """Promemoria email pre-scadenza: UNA riga per (fattura, data di scadenza).

    È il registro di cosa è stato composto/inviato/saltato dal giro quotidiano
    (backend/engine/reminder_email.py): la chiave unica rende il giro
    idempotente (può girare più volte al giorno senza doppioni; solo le righe
    `failed` vengono ritentate). Le esclusioni restano registrate con il
    motivo (`skipped`): nessun dato scartato in silenzio.

    La tabella la crea create_all; le colonne aggiunte dopo (tipo di errore,
    copie, chiavi dell'email unica) arrivano all'avvio con le ALTER di
    _run_migrations. La RLS la copre perché derivata dai modelli.
    """
    __tablename__ = "invoice_reminder_emails"
    __table_args__ = (
        UniqueConstraint("invoice_id", "due_date", name="uq_reminder_invoice_due"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    invoice_id = Column(Integer, ForeignKey("invoices.id"), nullable=False, index=True)
    customer_id = Column(Integer, ForeignKey("customers.id"), nullable=True, index=True)
    due_date = Column(Date, nullable=False)
    status = Column(String, nullable=False, default="prepared")  # prepared / sending / sent / failed / skipped
    mode = Column(String, nullable=False, default="prova")       # prova / test / reale
    skip_reason = Column(String, nullable=True)                  # senza_email / avvocato / in_incasso / ...
    to_email = Column(String, nullable=True)
    original_to = Column(String, nullable=True)                  # in modalità test: il destinatario vero
    subject = Column(String, nullable=True)
    body_text = Column(Text, nullable=True)
    attachments_json = Column(JSON, nullable=True)               # nomi dei PDF allegati
    amount_due = Column(Float, nullable=True)
    overdue_count = Column(Integer, default=0)
    overdue_total = Column(Float, default=0.0)
    provider_message_id = Column(String, nullable=True)
    error = Column(Text, nullable=True)
    cc_json = Column(JSON, nullable=True)                        # copie (commerciale, fatture@) in modalità reale
    error_kind = Column(String, nullable=True)                   # pdf / validation / provider / network / other
    attempted_at = Column(DateTime, nullable=True)               # ultimo tentativo di invio
    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    sent_at = Column(DateTime, nullable=True)
    # Una email per cliente (decisione owner 26/11/2026): le fatture della
    # stessa email hanno una riga ciascuna e lo stesso `group_key` (vuoto per
    # un'email con una fattura sola, e per le righe nate prima).
    group_key = Column(String, nullable=True, index=True)
    idempotency_key = Column(String, nullable=True)              # chiave usata verso Resend nell'ultimo tentativo


class InvoiceFollowupEmail(Base):
    """Secondo avviso email: fattura scaduta da N giorni e ancora non saldata.

    Registro del giro quotidiano di backend/engine/followup_email.py: UNA riga
    per (fattura, data di scadenza), come per il promemoria pre-scadenza, con
    le stesse colonne (riserva prima dell'invio, ritenti, esclusioni
    registrate col motivo) più `group_key`. È una tabella a sé — non una
    colonna «tipo» su invoice_reminder_emails — perché così il promemoria già
    in produzione non cambia né schema né query.

    UNA EMAIL PER CLIENTE (decisione owner 24/11/2026): più fatture dello
    stesso cliente partono in un'unica email; ognuna ha la sua riga e le
    righe della stessa email condividono `group_key`. `idempotency_key` è la
    chiave usata verso Resend: un ritento dopo un esito incerto la riusa.

    Tabella NUOVA: la crea create_all (nessuna ALTER); la RLS la copre perché
    derivata dai modelli.
    """
    __tablename__ = "invoice_followup_emails"
    __table_args__ = (
        UniqueConstraint("invoice_id", "due_date", name="uq_followup_invoice_due"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    invoice_id = Column(Integer, ForeignKey("invoices.id"), nullable=False, index=True)
    customer_id = Column(Integer, ForeignKey("customers.id"), nullable=True, index=True)
    due_date = Column(Date, nullable=False)
    status = Column(String, nullable=False, default="prepared")  # prepared / sending / sent / failed / skipped
    mode = Column(String, nullable=False, default="prova")       # prova / test / reale
    skip_reason = Column(String, nullable=True)                  # senza_promemoria / in_attesa / senza_email / ...
    to_email = Column(String, nullable=True)
    original_to = Column(String, nullable=True)                  # in modalità test: il destinatario vero
    subject = Column(String, nullable=True)
    body_text = Column(Text, nullable=True)
    attachments_json = Column(JSON, nullable=True)               # nomi dei PDF allegati
    amount_due = Column(Float, nullable=True)
    overdue_count = Column(Integer, default=0)                   # ALTRE scadute del cliente
    overdue_total = Column(Float, default=0.0)
    provider_message_id = Column(String, nullable=True)
    error = Column(Text, nullable=True)
    cc_json = Column(JSON, nullable=True)                        # copie (commerciale, fatture@) in modalità reale
    error_kind = Column(String, nullable=True)                   # pdf / validation / provider / network / other
    attempted_at = Column(DateTime, nullable=True)               # ultimo tentativo di invio
    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    sent_at = Column(DateTime, nullable=True)
    group_key = Column(String, nullable=True, index=True)        # uguale per le fatture della stessa email
    idempotency_key = Column(String, nullable=True)              # chiave usata verso Resend nell'ultimo tentativo
    key_first_used_at = Column(DateTime, nullable=True)          # primo uso di quella chiave (Resend la ricorda 24 ore da lì)


class RevolutAccount(Base):
    """Il conto Esercente di Revolut (una sola riga, id=1). Chiave API e
    segreto del webhook sono cifrati (engine/secret_box.py).

    Tabella NUOVA (create_all); la RLS la copre perché derivata dai modelli."""
    __tablename__ = "revolut_account"

    id = Column(Integer, primary_key=True, autoincrement=False)
    api_key_enc = Column(Text, nullable=True)
    webhook_id = Column(String, nullable=True)
    webhook_secret_enc = Column(Text, nullable=True)
    status = Column(String, nullable=False, default="collegato")   # collegato / serve_chiave
    message = Column(Text, nullable=True)
    links_on = Column(Boolean, nullable=False, default=False)       # link nei testi copiati
    emails_on = Column(Boolean, nullable=False, default=False)      # link nelle email automatiche
    # «pk_…», non è un segreto: accende «Paga dalla banca» nella pagina del cliente.
    public_key = Column(String, nullable=True)
    # La prova da 1 € fatta da Sistema: {"order_id", "url", "state", "method", ...}
    trial = Column(JSON(none_as_null=True), nullable=True)
    connected_by = Column(String, nullable=True)
    connected_at = Column(DateTime, nullable=True)
    last_ok_at = Column(DateTime, nullable=True)


class PaymentLink(Base):
    """Il link di pagamento di UN sollecito: porta alla nostra pagina
    (/p/<code>), che ricontrolla le fatture a ogni apertura."""
    __tablename__ = "payment_links"

    id = Column(Integer, primary_key=True, autoincrement=True)
    code = Column(String, nullable=False, unique=True)
    customer_id = Column(Integer, ForeignKey("customers.id"), nullable=False, index=True)
    invoice_ids = Column(JSON, nullable=False)
    channel = Column(String, nullable=True)           # whatsapp / email / automatica
    origin = Column(String, nullable=True, index=True)  # email automatica: la sua chiave (un ritento riusa il link)
    created_by = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    shared_at = Column(DateTime, nullable=True)       # testo copiato e sollecito registrato
    first_opened_at = Column(DateTime, nullable=True)
    last_opened_at = Column(DateTime, nullable=True)
    opens = Column(Integer, nullable=False, default=0)


class PaymentOrder(Base):
    """Un ordine su Revolut: nasce quando il cliente preme «Paga», con gli
    importi di quel momento. ``invoices``: [{"id", "number", "cents"}]."""
    __tablename__ = "payment_orders"

    id = Column(Integer, primary_key=True, autoincrement=True)
    link_id = Column(Integer, ForeignKey("payment_links.id"), nullable=False, index=True)
    customer_id = Column(Integer, ForeignKey("customers.id"), nullable=False, index=True)
    revolut_id = Column(String, nullable=False, unique=True)
    checkout_url = Column(Text, nullable=True)
    amount_cents = Column(Integer, nullable=False)
    currency = Column(String, nullable=False, default="EUR")
    invoices = Column(JSON, nullable=False)
    state = Column(String, nullable=False, default="pending")   # stati di Revolut
    method = Column(String, nullable=True)                      # banca / carta
    fee_cents = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    checked_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    applied_at = Column(DateTime, nullable=True)                # fatture messe in incasso
    notified_at = Column(DateTime, nullable=True)


class OnlineReceipt(Base):
    """Un incasso arrivato dal link di pagamento, da registrare a mano su
    FatturaPro: una riga per fattura.

    da_registrare → fatta (il sync vede la fattura chiusa, o lo dice una
    persona); da_verificare quando serve una decisione; rimborsata."""
    __tablename__ = "online_receipts"
    __table_args__ = (Index("uq_online_receipt", "order_id", "invoice_id", unique=True),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    order_id = Column(Integer, ForeignKey("payment_orders.id"), nullable=False)
    invoice_id = Column(Integer, ForeignKey("invoices.id"), nullable=False, index=True)
    invoice_number = Column(String, nullable=False)
    amount_cents = Column(Integer, nullable=False)
    paid_on = Column(Date, nullable=False)
    status = Column(String, nullable=False, default="da_registrare")
    message = Column(Text, nullable=True)
    decided_by = Column(String, nullable=True)
    decided_at = Column(DateTime, nullable=True)
    done_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)


class SyncState(Base):
    """Persists sync status across server restarts."""
    __tablename__ = "sync_state"

    key = Column(String, primary_key=True)  # invoices / customers / matching / cases / case_backfill
    last_sync = Column(DateTime, nullable=True)
    result = Column(JSON, nullable=True)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)


class OverdueSnapshot(Base):
    """Fotografia giornaliera dello scaduto: la storia che la dashboard non ha.

    La dashboard fotografa solo l'ISTANTE presente; qui si persiste la cascata
    giorno per giorno, così l'evoluzione dello scaduto (totale, lavorabile,
    recuperato) diventa una serie storica per il grafico.

    Un solo snapshot per giorno (`date` UNIQUE): il sync fa UPSERT sulla riga
    del giorno lavorativo corrente — due sync nello stesso giorno la
    aggiornano, non la duplicano. La "data di oggi" è quella del giorno
    lavorativo italiano (business_day_start), non date.today() UTC.

    Gli importi sono la cascata di /riconciliazione (definizione condivisa in
    engine/overdue.py): la serie storica non può divergere dal numero live.
    `recuperato_certo` è CUMULATO — tutto ciò che è rientrato dopo il primo
    sollecito a quella data.

    Tabella NUOVA: la crea create_all (nessuna migrazione ALTER necessaria —
    servono solo per colonne su tabelle esistenti). RLS abilitata in
    _enable_rls come per ogni altra tabella (requisito Supabase).
    """
    __tablename__ = "overdue_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    # Un solo snapshot per giorno. UNIQUE: l'UPSERT del sync aggiorna questa
    # riga; l'indice impedisce anche una duplicazione da race a livello DB.
    date = Column(Date, nullable=False, unique=True, index=True)

    # Importi (euro) della cascata dello scaduto
    scaduto_totale = Column(Float, nullable=False, default=0.0)
    non_abbinati = Column(Float, nullable=False, default=0.0)
    esclusi = Column(Float, nullable=False, default=0.0)
    contestati = Column(Float, nullable=False, default=0.0)
    lavorabile = Column(Float, nullable=False, default=0.0)
    # Bucket 'in incasso (assegni)': dentro l'universo, fuori dal lavorabile.
    in_incasso = Column(Float, nullable=False, default=0.0)
    # Recuperato certo, CUMULATO (pagato dopo il primo sollecito, a residuo)
    recuperato_certo = Column(Float, nullable=False, default=0.0)

    # Conteggi fatture per bucket (stessa cascata)
    scaduto_totale_fatture = Column(Integer, nullable=False, default=0)
    non_abbinati_fatture = Column(Integer, nullable=False, default=0)
    esclusi_fatture = Column(Integer, nullable=False, default=0)
    contestati_fatture = Column(Integer, nullable=False, default=0)
    lavorabile_fatture = Column(Integer, nullable=False, default=0)
    in_incasso_fatture = Column(Integer, nullable=False, default=0)
    # Sotto-voce recuperato 'in incasso da assegni' (Q2 owner): la serie storica
    # porta anche questa, separata dalla cassa (recuperato_certo resta cassa).
    recuperato_assegni = Column(Float, nullable=False, default=0.0)
    recuperato_assegni_fatture = Column(Integer, nullable=False, default=0)
    recuperato_certo_fatture = Column(Integer, nullable=False, default=0)

    # STIMA vs realtà: le righe ricostruite dal backfill storico (proiezione
    # dalle date fattura, engine/overdue_history.backfill_overdue_history)
    # sono marcate estimated=True e il grafico le tratteggia. Lo snapshot
    # VERO del sync sulla stessa data le promuove (estimated=False, valori
    # ricalcolati). Le righe vere non vengono MAI sovrascritte dal backfill.
    estimated = Column(Boolean, default=False)

    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)


# Database engine and session
_engine = None


def get_engine():
    """Create database engine (PostgreSQL or SQLite based on DATABASE_URL)."""
    global _engine
    if _engine is not None:
        return _engine

    db_url = config.DATABASE_URL

    if db_url.startswith("sqlite"):
        _engine = create_engine(db_url, echo=False)
    else:
        # PostgreSQL (Supabase Session Pooler) — use small QueuePool
        # to keep connections alive and avoid SSL handshake per request
        # pool 5+5=10: gli endpoint DB ora girano nel threadpool (def, non più
        # async-def sul solo event loop), quindi più richieste toccano il DB in
        # parallelo. 10 dà margine sul singolo operatore + il sync, restando
        # ben sotto il limite del pooler Supabase (tutto passa da qui, non può
        # esaurire le connessioni del DB).
        _engine = create_engine(
            db_url,
            echo=False,
            pool_size=5,
            max_overflow=5,
            pool_timeout=10,
            pool_recycle=300,
            pool_pre_ping=True,
        )

    # Register connection listeners
    event.listen(_engine, "connect", _set_sqlite_pragma)
    event.listen(_engine, "connect", _set_pg_timeouts)

    return _engine


def init_db():
    """Initialize database tables and run lightweight migrations."""
    engine = get_engine()
    Base.metadata.create_all(engine)
    _run_migrations(engine)
    return engine


def _run_migrations(engine):
    """Add missing columns/indexes to existing tables (lightweight migration).

    Uses a single raw DBAPI connection to minimise round-trips to Supabase.
    Each statement is wrapped in a try/except so that 'already exists'
    errors are silently ignored (idempotent).
    """
    import logging
    _logger = logging.getLogger(__name__)
    _alters = [
        "ALTER TABLE recovery_actions ADD COLUMN outcome VARCHAR",
        "ALTER TABLE customers ADD COLUMN phones_json JSONB",
        "ALTER TABLE invoices ADD COLUMN shopify_order_id VARCHAR",
        "ALTER TABLE invoices ADD COLUMN shopify_order_number VARCHAR",
        # Pratiche di recupero + provenance abbinamenti + provenance scadenze
        "ALTER TABLE invoices ADD COLUMN case_id INTEGER",
        "ALTER TABLE invoices ADD COLUMN due_date_source VARCHAR",
        "ALTER TABLE invoices ADD COLUMN match_method VARCHAR",
        "ALTER TABLE invoices ADD COLUMN match_score INTEGER",
        "ALTER TABLE invoices ADD COLUMN suggested_customer_id INTEGER",
        "ALTER TABLE invoices ADD COLUMN suggested_score INTEGER",
        "ALTER TABLE invoices ADD COLUMN suggested_method VARCHAR",
        "ALTER TABLE recovery_actions ADD COLUMN case_id INTEGER",
        "ALTER TABLE recovery_actions ADD COLUMN channel VARCHAR",
        "ALTER TABLE recovery_actions ADD COLUMN invoice_ids JSONB",
        "ALTER TABLE recovery_actions ADD COLUMN cancelled BOOLEAN DEFAULT FALSE",
        "ALTER TABLE recovery_actions ADD COLUMN cancelled_reason VARCHAR",
        # Una sola pratica aperta per cliente (vale anche su SQLite)
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_open_case_per_customer "
        "ON recovery_cases (customer_id) WHERE status = 'open'",
        # Normalizza i NULL del BOOLEAN aggiunto via ALTER
        "UPDATE recovery_actions SET cancelled = FALSE WHERE cancelled IS NULL",
        # Backfill provenance (idempotenti: toccano solo righe non classificate).
        # 'legacy' = abbinata prima dell'introduzione della provenance.
        "UPDATE invoices SET match_method = 'legacy' "
        "WHERE customer_id IS NOT NULL AND match_method IS NULL",
        # Scadenze: emissione+30 esatti = quasi certamente sintetizzata dal
        # ricalcolo storico (qualsiasi piattaforma) → 'assumed'; le altre con
        # una scadenza sono vere ('real').
        "UPDATE invoices SET due_date_source = 'assumed' "
        "WHERE due_date_source IS NULL AND due_date IS NOT NULL "
        "AND issue_date IS NOT NULL AND due_date = issue_date + 30",
        "UPDATE invoices SET due_date_source = 'real' "
        "WHERE due_date_source IS NULL AND due_date IS NOT NULL",
        # Payment detection a doppia assenza + rotazione enrichment dettaglio
        "ALTER TABLE invoices ADD COLUMN missing_streak INTEGER DEFAULT 0",
        "ALTER TABLE invoices ADD COLUMN detail_attempted_at TIMESTAMP",
        "UPDATE invoices SET missing_streak = 0 WHERE missing_streak IS NULL",
        # Audit abbinamenti: "Segna verificato" per le fatture già controllate
        "ALTER TABLE invoices ADD COLUMN audit_reviewed_at TIMESTAMP",
        # Promemoria email: colonne aggiunte dopo la prima stesura del modello
        # (la tabella nuova nasce già completa da create_all; qui per i DB
        # locali creati con la prima versione).
        "ALTER TABLE invoice_reminder_emails ADD COLUMN error_kind VARCHAR",
        "ALTER TABLE invoice_reminder_emails ADD COLUMN attempted_at TIMESTAMP",
        "ALTER TABLE invoice_reminder_emails ADD COLUMN cc_json JSON",
        # Promemoria: una email per cliente (26/11/2026) — le righe della
        # stessa email e la chiave usata verso Resend. SERVONO in produzione:
        # la tabella esiste già, queste colonne no.
        "ALTER TABLE invoice_reminder_emails ADD COLUMN group_key VARCHAR",
        "ALTER TABLE invoice_reminder_emails ADD COLUMN idempotency_key VARCHAR",
        "CREATE INDEX IF NOT EXISTS ix_invoice_reminder_emails_group_key "
        "ON invoice_reminder_emails (group_key)",
        # Secondo avviso: chiave dell'email unica per cliente (la tabella
        # nuova nasce già completa da create_all; qui per i DB locali creati
        # con la prima stesura).
        "ALTER TABLE invoice_followup_emails ADD COLUMN group_key VARCHAR",
        "ALTER TABLE invoice_followup_emails ADD COLUMN idempotency_key VARCHAR",
        "ALTER TABLE invoice_followup_emails ADD COLUMN key_first_used_at TIMESTAMP",
        # Riconciliazione: data di pagamento vera + residuo all'atto del
        # pagamento. NESSUN backfill: le righe già 'paid' non hanno una data
        # di pagamento vera (updated_at non lo è) né un residuo recuperabile
        # (amount_due è già stato azzerato). Restano NULL e il KPI le
        # dichiara "storico stimato" invece di spacciarle per certe.
        "ALTER TABLE invoices ADD COLUMN paid_at TIMESTAMP",
        "ALTER TABLE invoices ADD COLUMN amount_due_at_paid DOUBLE PRECISION",
        # Bonifica nomi: lock anti-sync sulla ragione sociale corretta a mano
        # (assign-name-to-customer). NULL→FALSE come gli altri BOOLEAN via ALTER.
        "ALTER TABLE customers ADD COLUMN ragione_sociale_locked BOOLEAN DEFAULT FALSE",
        "UPDATE customers SET ragione_sociale_locked = FALSE "
        "WHERE ragione_sociale_locked IS NULL",
        # Storico stimato del grafico evoluzione: colonna additiva perché
        # overdue_snapshots può già esistere in prod (creata da create_all
        # nel deploy della PR). NULL→FALSE come gli altri BOOLEAN via ALTER.
        "ALTER TABLE overdue_snapshots ADD COLUMN estimated BOOLEAN DEFAULT FALSE",
        "UPDATE overdue_snapshots SET estimated = FALSE "
        "WHERE estimated IS NULL",
        # Deduplica anagrafica: puntatore alla scheda sopravvissuta del merge
        # (stessa P.IVA). Additiva, degrado grazioso: finché il prod è indietro
        # di questa migrazione la colonna non esiste e i lettori la trattano
        # come "nessun merge" (tutti attivi).
        "ALTER TABLE customers ADD COLUMN merged_into INTEGER",
        "CREATE INDEX IF NOT EXISTS ix_customers_merged_into "
        "ON customers (merged_into)",
        # Assegno in mano (Fase 3): colonne additive per-fattura, scritte solo
        # dall'operatore. Snapshot: il nuovo bucket 'in_incasso' deve esistere
        # anche nella serie storica (identità scaduto_totale = Σ bucket).
        "ALTER TABLE invoices ADD COLUMN payment_pending VARCHAR",
        "ALTER TABLE invoices ADD COLUMN payment_pending_at TIMESTAMP",
        "ALTER TABLE invoices ADD COLUMN payment_pending_expected DATE",
        "ALTER TABLE invoices ADD COLUMN payment_pending_note TEXT",
        "ALTER TABLE invoices ADD COLUMN payment_pending_amount DOUBLE PRECISION",
        "ALTER TABLE invoices ADD COLUMN bounced_at TIMESTAMP",
        "ALTER TABLE invoices ADD COLUMN bounced_note TEXT",
        "ALTER TABLE invoices ADD COLUMN recovery_note TEXT",
        "ALTER TABLE invoices ADD COLUMN sdi_state VARCHAR",
        "ALTER TABLE invoices ADD COLUMN sdi_checked_at TIMESTAMP",
        "ALTER TABLE invoices ADD COLUMN voided_at TIMESTAMP",
        "ALTER TABLE invoices ADD COLUMN void_reason TEXT",
        "ALTER TABLE invoices ADD COLUMN doc_id_verified BOOLEAN DEFAULT FALSE",
        "ALTER TABLE overdue_snapshots ADD COLUMN in_incasso DOUBLE PRECISION DEFAULT 0",
        "ALTER TABLE overdue_snapshots ADD COLUMN in_incasso_fatture INTEGER DEFAULT 0",
        "UPDATE overdue_snapshots SET in_incasso = 0 WHERE in_incasso IS NULL",
        "UPDATE overdue_snapshots SET in_incasso_fatture = 0 WHERE in_incasso_fatture IS NULL",
        "ALTER TABLE overdue_snapshots ADD COLUMN recuperato_assegni DOUBLE PRECISION DEFAULT 0",
        "ALTER TABLE overdue_snapshots ADD COLUMN recuperato_assegni_fatture INTEGER DEFAULT 0",
        "UPDATE overdue_snapshots SET recuperato_assegni = 0 WHERE recuperato_assegni IS NULL",
        "UPDATE overdue_snapshots SET recuperato_assegni_fatture = 0 WHERE recuperato_assegni_fatture IS NULL",
    ]
    try:
        raw = engine.raw_connection()
        try:
            cur = raw.cursor()
            for stmt in _alters:
                try:
                    stmt_exec = stmt
                    if config.DATABASE_URL.startswith("sqlite"):
                        # SQLite non ha JSONB né l'aritmetica date di Postgres
                        stmt_exec = stmt.replace("JSONB", "JSON").replace(
                            "due_date = issue_date + 30",
                            "due_date = date(issue_date, '+30 days')",
                        )
                    cur.execute(stmt_exec)
                    raw.commit()
                except Exception:
                    raw.rollback()  # column/index already exists
            cur.close()
        finally:
            raw.close()
        _logger.info("Migrations checked (lightweight)")
    except Exception as e:
        _logger.warning(f"Migration warning (non-fatal): {e}")

    # Enable Row Level Security on all tables (Supabase requirement)
    _enable_rls(engine)


# Tabelle legacy ancora presenti nel DB prod ma non più mappate dal codice:
# vanno comunque protette (sono nello schema public esposto alla Data API).
_LEGACY_TABLES = ("messages", "conversations")

# Seconda cintura, a livello di schema: i ruoli della Data API Supabase
# (anon, authenticated) perdono i privilegi sulle tabelle/sequenze/funzioni
# public, presenti e FUTURE (default privileges del ruolo postgres, cioè chi
# crea le tabelle). Per le funzioni va tolto anche PUBLIC (EXECUTE di default).
# Il backend si collega come postgres e non è toccato; l'app non usa mai la
# chiave anon.
_RLS_SCHEMA_STATEMENTS = (
    "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM anon, authenticated",
    "REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM anon, authenticated",
    "REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC, anon, authenticated",
    "ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM anon, authenticated",
    "ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM anon, authenticated",
    "ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON FUNCTIONS FROM PUBLIC, anon, authenticated",
)

# Stato attuale (RLS accesa? policy presente?) per saltare le ALTER già fatte:
# a regime l'avvio non prende nessun lock sulle tabelle.
_RLS_STATE_SQL = (
    "SELECT c.relname, c.relrowsecurity, EXISTS ("
    "  SELECT 1 FROM pg_policies p WHERE p.schemaname = n.nspname"
    "  AND p.tablename = c.relname AND p.policyname = 'backend_full_access')"
    " FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
    " WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')"
)


def _rls_tables():
    """Tabelle su cui accendere la RLS: TUTTE quelle mappate dai modelli
    (così una tabella nuova è coperta al primo avvio, senza liste scritte a
    mano — l'alert Supabase del 21/10/2026 su recovery_action_invoices nasceva
    proprio da una lista manuale non aggiornata) più le legacy."""
    mapped = [t.name for t in Base.metadata.sorted_tables]
    return mapped + [t for t in _LEGACY_TABLES if t not in mapped]


def _rls_qualified(name):
    """public."nome": quotato, così un nome riservato o maiuscolo non rompe
    la DDL (e la tabella non resta scoperta)."""
    return 'public."' + name.replace('"', '""') + '"'


def _rls_statements(rls_on=(), policy_on=()):
    """DDL per proteggere le tabelle: ENABLE RLS (saltata se già accesa) e
    policy per il backend sulle tabelle mappate (saltata se già presente).
    Le legacy prendono solo ENABLE RLS IF EXISTS: nessuna policy (il ruolo
    postgres è owner e bypassa la RLS comunque) e nessun errore se sparite."""
    mapped = {t.name for t in Base.metadata.sorted_tables}
    stmts = []
    for table in _rls_tables():
        q = _rls_qualified(table)
        if table not in mapped:
            if table not in rls_on:
                stmts.append(f"ALTER TABLE IF EXISTS {q} ENABLE ROW LEVEL SECURITY")
            continue
        if table not in rls_on:
            stmts.append(f"ALTER TABLE {q} ENABLE ROW LEVEL SECURITY")
        if table not in policy_on:
            # DROP + CREATE for idempotency
            stmts.append(f"DROP POLICY IF EXISTS backend_full_access ON {q}")
            stmts.append(
                f"CREATE POLICY backend_full_access ON {q} "
                f"FOR ALL TO postgres USING (true) WITH CHECK (true)"
            )
    stmts.extend(_RLS_SCHEMA_STATEMENTS)
    return stmts


def _enable_rls(engine):
    """Enable Row Level Security on all public tables for Supabase.

    - Enables RLS on each table (idempotent — skipped if already enabled)
    - Creates a permissive policy for the 'postgres' role (our backend connection)
    - Revokes the privileges of anon/authenticated on the public schema
      (tables, sequences, functions) and on objects created in future
    - This blocks anon/authenticated Supabase client access via PostgREST
      while allowing our SQLAlchemy backend full access.

    Each statement is independent (own try/except) so that one failure
    never leaves the other tables unprotected; every failure is logged
    (ERROR summary) — a security control must never fail in silence.
    Skipped entirely for SQLite (local dev).
    """
    import logging
    _logger = logging.getLogger(__name__)

    if config.DATABASE_URL.startswith("sqlite"):
        return

    tables = _rls_tables()
    failed = 0
    try:
        raw = engine.raw_connection()
        try:
            cur = raw.cursor()
            # Lock breve: se una transazione lunga (sync) tiene la tabella,
            # meglio fallire e loggare che bloccare l'avvio e le query dietro.
            try:
                cur.execute("SET lock_timeout = '10s'")
                raw.commit()
            except Exception:
                raw.rollback()
            rls_on, policy_on = set(), set()
            try:
                cur.execute(_RLS_STATE_SQL)
                for relname, rls, has_policy in cur.fetchall():
                    if rls:
                        rls_on.add(relname)
                    if has_policy:
                        policy_on.add(relname)
                raw.rollback()
            except Exception:
                raw.rollback()  # stato ignoto → si rifà tutto (idempotente)
                rls_on, policy_on = set(), set()
            statements = _rls_statements(rls_on, policy_on)
            for stmt in statements:
                try:
                    cur.execute(stmt)
                    raw.commit()
                except Exception as e:
                    failed += 1
                    # Subito, prima del rollback: mai in silenzio
                    # (statement statici, nessun segreto nel messaggio).
                    _logger.warning(f"RLS statement failed: {stmt} — {e}")
                    try:
                        raw.rollback()
                    except Exception:
                        pass
            cur.close()
        finally:
            raw.close()
        if failed:
            _logger.error(
                f"RLS setup INCOMPLETE: {failed}/{len(statements)} statements failed "
                f"({len(tables)} tables) — check the warnings above"
            )
        else:
            _logger.info(
                f"RLS ok on {len(tables)} tables ({len(statements)} statements run)"
            )
    except Exception as e:
        _logger.error(f"RLS setup failed (non-fatal for boot): {e}")


def get_session():
    """Create a new database session as a FastAPI dependency with auto-close."""
    engine = get_engine()
    SessionLocal = sessionmaker(bind=engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def get_session_direct():
    """Create a new database session for non-FastAPI use (sync code).
    Caller MUST close the session manually."""
    engine = get_engine()
    SessionLocal = sessionmaker(bind=engine)
    return SessionLocal()


# SQLite WAL mode listener — registered lazily inside get_engine()
# to avoid creating the engine at import time.
def _set_sqlite_pragma(dbapi_conn, connection_record):
    """Set SQLite pragmas (skipped for PostgreSQL)."""
    db_url = config.DATABASE_URL
    if not db_url.startswith("sqlite"):
        return
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


def _set_pg_timeouts(dbapi_conn, connection_record):
    """Set PostgreSQL session timeouts to prevent stale connections."""
    db_url = config.DATABASE_URL
    if db_url.startswith("sqlite"):
        return
    try:
        cursor = dbapi_conn.cursor()
        # Kill idle-in-transaction sessions after 5 minutes
        cursor.execute(
            "SET idle_in_transaction_session_timeout = '300000'"
        )
        # Kill any statement running longer than 10 minutes
        cursor.execute(
            "SET statement_timeout = '600000'"
        )
        cursor.close()
    except Exception:
        pass  # Non-fatal

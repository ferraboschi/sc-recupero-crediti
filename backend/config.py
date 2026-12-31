"""Configuration module - reads from .env file."""

import os
from pathlib import Path
from dotenv import load_dotenv

# Load .env from project root
env_path = Path(__file__).parent.parent / ".env"
load_dotenv(env_path)


class Config:
    """Application configuration."""

    # Fattura24 (legacy)
    FATTURA24_API_KEY = os.getenv("FATTURA24_API_KEY", "")
    FATTURA24_API_URL = os.getenv("FATTURA24_API_URL", "https://www.app.fattura24.com/api/v0.3")

    # FatturaPro (current)
    FATTURAPRO_API_URL = os.getenv("FATTURAPRO_API_URL", "https://cloud.fatturapro.click")
    FATTURAPRO_API_KEY = os.getenv("FATTURAPRO_API_KEY", "")
    FATTURAPRO_DOMAIN = os.getenv("FATTURAPRO_DOMAIN", "sakecompany.com")
    FATTURAPRO_USERNAME = os.getenv("FATTURAPRO_USERNAME", "")
    FATTURAPRO_PASSWORD = os.getenv("FATTURAPRO_PASSWORD", "")

    # Odoo (sola lettura): le fatture B2B nuove dal 1/1/2027. Senza URL e
    # chiave il passo Odoo del sync non fa nulla e lo dice in Sistema.
    ODOO_URL = os.getenv("ODOO_URL", "").strip().rstrip("/")
    ODOO_DB = os.getenv("ODOO_DB", "").strip()
    ODOO_API_KEY = os.getenv("ODOO_API_KEY", "").strip()
    # Codici dei registri di vendita di Odoo da cui leggere le fatture.
    ODOO_INVOICE_JOURNALS = os.getenv("ODOO_INVOICE_JOURNALS", "SAK")
    # Da Odoo entrano solo le fatture con data fattura da questo giorno in
    # poi: quelle di prima vivono su FatturaPro (mai la stessa fattura due volte).
    ODOO_INVOICES_FROM = os.getenv("ODOO_INVOICES_FROM", "2027-01-01")

    # Shopify
    SHOPIFY_STORE_URL = os.getenv("SHOPIFY_STORE_URL", "")
    SHOPIFY_ACCESS_TOKEN = os.getenv("SHOPIFY_ACCESS_TOKEN", "")
    SHOPIFY_CLIENT_ID = os.getenv("SHOPIFY_CLIENT_ID", "")
    SHOPIFY_CLIENT_SECRET = os.getenv("SHOPIFY_CLIENT_SECRET", "")
    SHOPIFY_API_VERSION = os.getenv("SHOPIFY_API_VERSION", "2025-10")
    SHOPIFY_PIVA_FIELD = os.getenv("SHOPIFY_PIVA_FIELD", "address2")

    # Corrispettivi mensili (backend/engine/corrispettivi.py). Il negozio del
    # sake è quello sopra; quello dei corsi (SSA) ha un token suo, di sola
    # lettura degli ordini. L'invio automatico (giorno 5, mese precedente) si
    # accende solo con CORRISPETTIVI_EMAIL_ENABLED=true.
    SHOPIFY_SSA_STORE_URL = os.getenv("SHOPIFY_SSA_STORE_URL", "").strip().rstrip("/")
    SHOPIFY_SSA_ACCESS_TOKEN = os.getenv("SHOPIFY_SSA_ACCESS_TOKEN", "").strip()
    # App «Recupero Corrispettivi» del Dev Dashboard (sola lettura ordini).
    SHOPIFY_SSA_CLIENT_ID = os.getenv("SHOPIFY_SSA_CLIENT_ID", "").strip()
    SHOPIFY_SSA_CLIENT_SECRET = os.getenv("SHOPIFY_SSA_CLIENT_SECRET", "").strip()
    # Il collegamento al negozio SSA vede solo gli ordini degli ultimi 60
    # giorni: un mese che inizia prima non si legge per intero e va DICHIARATO,
    # non mostrato come zero. 0 = nessun limite.
    try:
        SHOPIFY_SSA_HISTORY_DAYS = max(0, int(os.getenv("SHOPIFY_SSA_HISTORY_DAYS", "60")))
    except ValueError:
        SHOPIFY_SSA_HISTORY_DAYS = 60
    CORRISPETTIVI_EMAIL_ENABLED = os.getenv("CORRISPETTIVI_EMAIL_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")
    # Terminali Flatpay di Sake Company: un file con altri terminali (lo stesso
    # accesso Flatpay vede anche un'altra azienda) viene rifiutato.
    FLATPAY_TERMINALS = ([t.strip() for t in os.getenv("FLATPAY_TERMINALS", "").split(",") if t.strip()]
                         or ["1854407205", "1854407206"])
    # SumUp (corrispettivi): chiave API creata dall'esercente; il codice
    # esercente è facoltativo, senza lo si chiede a SumUp con la chiave.
    SUMUP_API_KEY = os.getenv("SUMUP_API_KEY", "").strip()
    SUMUP_MERCHANT_CODE = os.getenv("SUMUP_MERCHANT_CODE", "").strip()
    # Flatpay (corrispettivi): un utente del portale, per leggere le vendite
    # senza il file caricato a mano. Senza, resta il caricamento del file.
    FLATPAY_USERNAME = os.getenv("FLATPAY_USERNAME", "").strip()
    FLATPAY_PASSWORD = os.getenv("FLATPAY_PASSWORD", "")
    FLATPAY_CUSTOMER_ID = os.getenv("FLATPAY_CUSTOMER_ID", "").strip() or "72617"
    # A chi va l'avviso del giorno 2 se una fonte non è leggibile (vuoto = i
    # destinatari del prospetto).
    CORRISPETTIVI_ALERT_TO = os.getenv("CORRISPETTIVI_ALERT_TO", "").strip()
    CORRISPETTIVI_EMAIL_TO = os.getenv("CORRISPETTIVI_EMAIL_TO", "fatture@sakecompany.com")
    _corr_day = os.getenv("CORRISPETTIVI_EMAIL_DAY", "5").strip()
    # Tra 1 e 28: un valore sbagliato non deve né fermare l'avvio né far saltare i mesi corti.
    CORRISPETTIVI_EMAIL_DAY = min(max(int(_corr_day), 1), 28) if _corr_day.isdigit() else 5

    # Link di pagamento Revolut (engine/online_payments.py). La chiave API si
    # incolla nella pagina Sistema e resta cifrata nel database: qui non c'è.
    # Indirizzo pubblico dei link: <indirizzo>/p/<codice>. Vuoto = link spenti:
    # il sito è su GitHub Pages e il server ha «recupero» nel nome, quindi il
    # cliente deve vedere un indirizzo suo (paga.sakecompany.com).
    PAYMENT_LINK_URL = os.getenv("PAYMENT_LINK_URL", "").strip().rstrip("/")
    try:
        PAYMENT_LINK_DAYS = max(1, int(os.getenv("PAYMENT_LINK_DAYS", "90")))
    except ValueError:
        PAYMENT_LINK_DAYS = 90
    REVOLUT_API_URL = os.getenv("REVOLUT_API_URL", "https://merchant.revolut.com").rstrip("/")
    REVOLUT_API_VERSION = os.getenv("REVOLUT_API_VERSION", "2026-08-17")
    # Dove Revolut manda gli avvisi: il server, non la pagina del cliente.
    PUBLIC_API_URL = (os.getenv("PUBLIC_API_URL", "") or os.getenv("RENDER_EXTERNAL_URL", "")).strip().rstrip("/")
    # La scheda del cliente negli avvisi interni.
    APP_URL = os.getenv("APP_URL", "https://recupero.sakecompany.com").strip().rstrip("/")

    # Database
    # Use DATABASE_URL for PostgreSQL (Supabase) or fall back to SQLite
    DATABASE_URL = os.getenv(
        "DATABASE_URL",
        f"sqlite:///{os.getenv('DATABASE_PATH', 'data/sc_recupero.db')}"
    )

    # App
    TIMEZONE = os.getenv("TIMEZONE", "Europe/Rome")
    SCHEDULER_HOUR = int(os.getenv("SCHEDULER_HOUR", "8"))
    SCHEDULER_MINUTE = int(os.getenv("SCHEDULER_MINUTE", "30"))

    # Dati aziendali stampati sui PDF (copia di cortesia, riepilogo, dossier).
    # P.IVA e indirizzo li fornisce l'owner: finché sono vuoti la riga non
    # viene stampata (meglio niente che un valore sbagliato su un documento
    # che va ai clienti). L'IBAN conserva il valore storico del progetto.
    COMPANY_NAME = os.getenv("COMPANY_NAME", "Sake Company srl")
    # COMPANY_PIVA è la variabile già presente su Render (nome storico): vale
    # come P.IVA se COMPANY_VAT non è impostata.
    COMPANY_VAT = os.getenv("COMPANY_VAT", "") or os.getenv("COMPANY_PIVA", "")
    COMPANY_ADDRESS = os.getenv("COMPANY_ADDRESS", "")
    COMPANY_IBAN = os.getenv("COMPANY_IBAN", "IT44N0200801671000105175151")
    COMPANY_BANK = os.getenv("COMPANY_BANK", "UniCredit")

    # Promemoria email il giorno prima della scadenza (backend/engine/reminder_email.py).
    # Senza REMINDER_EMAIL_ENABLED + RESEND_API_KEY la funzione resta in PROVA:
    # compone e registra, non invia. Mittente deciso dall'owner: fatture@.
    REMINDER_EMAIL_ENABLED = os.getenv("REMINDER_EMAIL_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
    RESEND_API_KEY = os.getenv("RESEND_API_KEY", "")
    RESEND_API_URL = os.getenv("RESEND_API_URL", "https://api.resend.com")
    REMINDER_EMAIL_FROM = os.getenv("REMINDER_EMAIL_FROM", "Sake Company <fatture@sakecompany.com>")
    REMINDER_EMAIL_REPLY_TO = os.getenv("REMINDER_EMAIL_REPLY_TO", "fatture@sakecompany.com")
    REMINDER_EMAIL_BCC = os.getenv("REMINDER_EMAIL_BCC", "")
    # Copia (CC) visibile su ogni promemoria REALE: la casella fatture + il
    # commerciale di riferimento del cliente (decisione owner 10/11/2026).
    REMINDER_EMAIL_CC = os.getenv("REMINDER_EMAIL_CC", "fatture@sakecompany.com")
    # Avviso INTERNO quando un'email automatica resta ferma (decisione owner
    # 28/11/2026): a chi arriva. Mai a un cliente.
    REMINDER_ALERT_TO = os.getenv("REMINDER_ALERT_TO", "lorenzo@ef-ti.com,fatture@sakecompany.com")
    # "Maggioni:mail;Izzo:mail;Scotti:mail" — senza indirizzo il commerciale non riceve copia.
    REMINDER_AGENT_EMAILS = os.getenv(
        "REMINDER_AGENT_EMAILS",
        "Maggioni:g.maggioni@sakecompany.com;Izzo:a.izzo@sakecompany.com;Scotti:g.scotti@sakecompany.com",
    )
    REMINDER_EMAIL_TEST_TO = os.getenv("REMINDER_EMAIL_TEST_TO", "")
    REMINDER_EMAIL_HOUR = int(os.getenv("REMINDER_EMAIL_HOUR", "9"))
    REMINDER_EMAIL_MINUTE = int(os.getenv("REMINDER_EMAIL_MINUTE", "15"))  # :15, fuori dal sync orario delle :00

    # Secondo avviso email (backend/engine/followup_email.py): N giorni dopo
    # la scadenza, se la fattura ricordata dal promemoria risulta ancora non
    # saldata. SPENTO finché l'owner non imposta REMINDER_FOLLOWUP_ENABLED=true:
    # da spento il pannello mostra solo l'anteprima, il giro non scrive e non
    # invia nulla. Mittente, copie e indirizzo di prova sono quelli del
    # promemoria (REMINDER_EMAIL_*). Una sola email per cliente: più fatture
    # da sollecitare, o con la scadenza a un giorno di distanza, partono
    # insieme (owner 24/11/2026).
    REMINDER_FOLLOWUP_ENABLED = os.getenv("REMINDER_FOLLOWUP_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
    # Giorni dalla scadenza (7 = «scaduta da 7 giorni»).
    REMINDER_FOLLOWUP_DAYS = os.getenv("REMINDER_FOLLOWUP_DAYS", "7")
    # Giorni di recupero oltre il 7°: weekend, giro saltato, sync fermo.
    REMINDER_FOLLOWUP_LOOKBACK_DAYS = os.getenv("REMINDER_FOLLOWUP_LOOKBACK_DAYS", "6")
    # Il secondo avviso afferma «non risulta saldata»: parte solo se l'ultimo
    # sync delle fatture è riuscito ed è più recente di queste ore.
    REMINDER_FOLLOWUP_MAX_SYNC_AGE_HOURS = os.getenv("REMINDER_FOLLOWUP_MAX_SYNC_AGE_HOURS", "3")

    # CORS - frontend origin (GitHub Pages)
    CORS_ORIGINS = os.getenv("CORS_ORIGINS", "https://recupero.sakecompany.com,http://localhost:5173").split(",")

    # Business rules
    # Soglia minima perché un fuzzy match generi un SUGGERIMENTO (mai un
    # abbinamento automatico). 75 copre i nomi corti reali tipo "F-T SRL".
    FUZZY_MATCH_THRESHOLD = 75

    @classmethod
    def shopify_api_base(cls) -> str:
        """Return the Shopify Admin API base URL."""
        return f"{cls.SHOPIFY_STORE_URL}/admin/api/{cls.SHOPIFY_API_VERSION}"

    @classmethod
    def validate(cls) -> dict:
        """Check which credentials are configured."""
        return {
            "fatturapro": bool(cls.FATTURAPRO_API_KEY),
            "fattura24": bool(cls.FATTURA24_API_KEY),
            "shopify": bool(
                cls.SHOPIFY_ACCESS_TOKEN
                or (cls.SHOPIFY_CLIENT_ID and cls.SHOPIFY_CLIENT_SECRET)
            ),
        }


config = Config()

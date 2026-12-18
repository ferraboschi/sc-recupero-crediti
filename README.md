# SC Recupero Crediti

Sistema di recupero crediti per Sake Company con integrazione FatturaPro e Shopify.
I solleciti sono MANUALI: l'operatore usa "Copia Messaggio" dal dettaglio cliente e invia su
WhatsApp; il sistema registra automaticamente il sollecito sulla pratica del cliente.

**Frontend live**: [https://recupero.sakecompany.com](https://recupero.sakecompany.com)

## Architettura

Il sistema è diviso in due componenti:

- **Frontend** (React + Vite + Tailwind) — hostato su GitHub Pages con deploy automatico
- **Backend** (FastAPI + Supabase PostgreSQL) — deployato su Render (free tier)

### Come funziona

1. Lo scheduler giornaliero (08:30 CET) sincronizza fatture da FatturaPro (con P.IVA e
   scadenze reali dalle pagine di dettaglio) e clienti da Shopify
2. Il matching abbina automaticamente solo i casi SICURI (P.IVA univoca validata con checksum,
   nome normalizzato esatto e univoco); i casi dubbi (fuzzy, P.IVA ambigue) finiscono nella coda
   "Da confermare" della pagina Fatture, dove l'operatore conferma o rifiuta
3. Le fatture scadute di un cliente aprono una PRATICA (recovery case): i solleciti manuali via
   "Copia Messaggio" vengono registrati sulla pratica (numerazione e tono per ciclo di debito);
   a saldo completo la pratica si chiude e il ciclo successivo riparte da zero
4. La dashboard web mostra todo, calendario e stato di tutti i crediti in tempo reale

### Tabelle legacy

Le tabelle `messages` e `conversations` (pipeline di invio automatico Twilio, mai attivata in
produzione e rimossa a luglio 2026) restano nel database Supabase come archivio non mappato dal
codice: possono essere eliminate manualmente quando non servono più.

## Quick Start — Sviluppo Locale

```bash
# Backend (con SQLite locale)
cp .env.example .env
# Modifica .env con le credenziali
pip install -r requirements.txt
python -m uvicorn backend.main:app --reload

# Frontend (in un altro terminale)
cd frontend && npm install && npm run dev
```

L'app sarà su http://localhost:5173 (frontend) e http://localhost:8000 (API).

Per sviluppo locale il sistema usa SQLite automaticamente (nessun setup database necessario).

## Deploy Produzione — Supabase + Render

### 1. Supabase (Database PostgreSQL)

1. Crea un progetto su [supabase.com](https://supabase.com)
2. Vai su **Settings → Database → Connection string → URI**
3. Copia la connection string (formato: `postgresql://postgres.[ref]:[password]@...pooler.supabase.com:6543/postgres`)
4. Le tabelle vengono create automaticamente al primo avvio dell'app

### 2. Render (Backend API)

1. Vai su [render.com](https://render.com) e connetti il repo GitHub
2. Render rileva `render.yaml` e configura il servizio automaticamente
3. Aggiungi le variabili d'ambiente nel dashboard Render:
   - `DATABASE_URL` → connection string Supabase
   - `FATTURAPRO_API_KEY`, `FATTURAPRO_DOMAIN`
   - `SHOPIFY_STORE_URL`, `SHOPIFY_ACCESS_TOKEN`
   - `JWT_SECRET`, `AUTH_PASSWORD`
   - `CORS_ORIGINS` → `https://recupero.sakecompany.com`
4. Il deploy è automatico ad ogni push su `main`

### 3. Frontend (GitHub Pages)

Il frontend si deploya automaticamente su push al branch `main` via GitHub Actions.
Imposta la variabile `VITE_API_BASE_URL` nei Settings → Variables del repo GitHub con l'URL del backend Render.

### Deploy alternativo con Docker

Per chi preferisce un VPS:

```bash
# Sul VPS, come root
git clone https://github.com/ferraboschi/sc-recupero-crediti.git /opt/sc-recupero-crediti
cd /opt/sc-recupero-crediti
cp .env.example .env
nano .env  # inserisci DATABASE_URL Supabase + altre credenziali
docker-compose up -d --build
```

Per setup completo con Nginx + SSL: `sudo bash deploy/setup.sh`

## Configurazione (.env)

| Variabile | Descrizione |
|-----------|-------------|
| `DATABASE_URL` | Connection string database (PostgreSQL Supabase o SQLite) |
| `FATTURAPRO_API_KEY` | Chiave API FatturaPro |
| `FATTURAPRO_DOMAIN` | Dominio FatturaPro (es. sakecompany.com) |
| `FATTURA24_API_KEY` | Chiave API Fattura24 (legacy) |
| `SHOPIFY_STORE_URL` | URL negozio Shopify |
| `SHOPIFY_ACCESS_TOKEN` | Token API Shopify |
| `JWT_SECRET` | Segreto JWT (obbligatoria) |
| `AUTH_PASSWORD` | Password di accesso (obbligatoria) |
| `CORS_ORIGINS` | Origini CORS consentite |
| `REMINDER_EMAIL_ENABLED` | `true` accende i promemoria email pre-scadenza (default: prova, nessun invio). Una sola email per cliente: le sue fatture in scadenza partono insieme, comprese quelle che scadono nei giorni subito dopo (a catena, finché le scadenze sono di fila) |
| `RESEND_API_KEY` | Chiave Resend per l'invio (dominio sakecompany.com) |
| `REMINDER_EMAIL_TEST_TO` | Se impostata, tutte le email di promemoria vanno a questo indirizzo |
| `REMINDER_EMAIL_FROM` / `REMINDER_EMAIL_REPLY_TO` / `REMINDER_EMAIL_BCC` | Mittente, risposte, copia nascosta |
| `REMINDER_EMAIL_CC` / `REMINDER_AGENT_EMAILS` | Copia visibile (default fatture@) e indirizzi dei commerciali (`Maggioni:mail;Izzo:mail;Scotti:mail`) |
| `REMINDER_ALERT_TO` | Destinatari INTERNI dell'avviso quando un'email automatica resta ferma dopo il giro (default: Lorenzo e fatture@) |
| `REMINDER_EMAIL_HOUR` / `REMINDER_EMAIL_MINUTE` | Orario del giro quotidiano (default 09:15 Europe/Rome) |
| `REMINDER_FOLLOWUP_ENABLED` | `true` accende il secondo avviso email: fattura scaduta da 7 giorni e ancora non pagata dopo il promemoria. Una sola email per cliente: più fatture da sollecitare, o con la scadenza a un giorno di distanza, partono insieme (default: spento, solo anteprima in Sistema) |
| `FLATPAY_USERNAME` + `FLATPAY_PASSWORD` (+ `FLATPAY_CUSTOMER_ID`) | Utente del portale Flatpay per leggere da soli le vendite del mese (accesso non ufficiale: se non risponde vale il file caricato a mano, altrimenti la colonna lo dichiara) |
| `CORRISPETTIVI_ALERT_TO` | A chi va l'avviso del giorno 2 se una fonte dei corrispettivi non è compilata (vuoto = destinatari del prospetto) |
| `SUMUP_API_KEY` (+ `SUMUP_MERCHANT_CODE`, facoltativo) | Chiave API SumUp per la colonna Sumup dei corrispettivi (sola lettura delle transazioni). Il codice esercente serve solo se la chiave vede più conti |
| `SHOPIFY_SSA_HISTORY_DAYS` | Giorni di storico che il collegamento al negozio SSA lascia leggere (default 60). Un mese più vecchio risulta «non letto» invece di zero. 0 = nessun limite. |
| `SHOPIFY_SSA_STORE_URL` + `SHOPIFY_SSA_CLIENT_ID` / `SHOPIFY_SSA_CLIENT_SECRET` (oppure `SHOPIFY_SSA_ACCESS_TOKEN`) | Negozio Shopify dei corsi (SSA) per i corrispettivi: token di sola lettura degli ordini. Senza, le colonne SSA restano vuote e dichiarate «non collegato» |
| `CORRISPETTIVI_EMAIL_ENABLED` | `true` accende l'invio automatico dei corrispettivi del mese precedente, dal giorno `CORRISPETTIVI_EMAIL_DAY` (default 5), a `CORRISPETTIVI_EMAIL_TO` (default `fatture@sakecompany.com`). Default: spento, il file si scarica dalla tab Corrispettivi |
| `REMINDER_FOLLOWUP_DAYS` / `REMINDER_FOLLOWUP_LOOKBACK_DAYS` | Giorni dalla scadenza (default 7) e giorni di recupero oltre il primo utile (default 6: weekend, giro saltato) |
| `REMINDER_FOLLOWUP_MAX_SYNC_AGE_HOURS` | Il secondo avviso parte solo se l'ultimo sync delle fatture è riuscito ed è più recente di queste ore (default 3) |
| `COMPANY_NAME` / `COMPANY_VAT` / `COMPANY_ADDRESS` / `COMPANY_IBAN` / `COMPANY_BANK` | Dati aziendali stampati sui PDF (vuoto = riga omessa) |

## API Endpoints

- `GET /api/health` — Health check e stato credenziali
- `GET /api/dashboard` — Statistiche dashboard
- `GET /api/positions` — Lista posizioni debitorie
- `GET /api/customers` — Lista clienti
- `GET /api/positions/suggestions` — Abbinamenti in quarantena da confermare
- `POST /api/recovery/customers/{id}/solleciti` — Registra un sollecito WhatsApp sulla pratica
- `GET /api/system/match-audit` — Audit abbinamenti fatture→clienti (warn/bad)
- `GET /api/reminders/email/customer-status` — Email automatiche (promemoria e 2° avviso) da mostrare sotto il nome di ogni cliente: solo invii reali, solo fatture ancora da saldare (sola lettura)
- `GET /api/reminders/email/sent?days=14` — Registro «Email inviate»: promemoria e secondi avvisi insieme, giorno per giorno, più le email ferme da gestire (sola lettura)
- `POST /api/sync/full` — Sincronizzazione completa (fatture → clienti → matching → auto-create → ordini → pratiche)

## Struttura Progetto

```
├── backend/
│   ├── api/            # Route FastAPI
│   ├── connectors/     # Client API (FatturaPro, Shopify)
│   ├── engine/         # Logica business
│   │   ├── normalizer.py      # Normalizzazione ragioni sociali
│   │   ├── piva.py            # Validazione P.IVA (checksum)
│   │   ├── matching.py        # Matching fatture-clienti + quarantena
│   │   ├── cases.py           # Pratiche di recupero (lifecycle + backfill)
│   │   └── email_status.py    # Stato delle email automatiche accanto al cliente + registro «Email inviate» (sola lettura)
│   ├── config.py       # Configurazione da .env
│   ├── database.py     # SQLAlchemy ORM (PostgreSQL/SQLite)
│   ├── scheduler.py    # APScheduler (job giornaliero)
│   └── main.py         # Entry point FastAPI
├── frontend/
│   ├── src/
│   │   ├── pages/      # Dashboard, Attività, Clienti, Fatture, Email inviate, Sistema
│   │   ├── api/        # Client Axios
│   │   └── config.js   # URL backend configurabile
│   └── public/
│       ├── CNAME        # Custom domain GitHub Pages
│       └── 404.html     # SPA routing
├── tests/               # 167 test (pytest)
├── deploy/
│   ├── nginx.conf       # Configurazione Nginx
│   ├── setup.sh         # Script setup server (VPS alternativo)
│   └── backup.sh        # Script backup DB
├── .github/workflows/
│   ├── ci.yml           # CI: test + lint + build
│   └── pages.yml        # Deploy frontend GitHub Pages
├── render.yaml          # Deploy backend su Render
├── Dockerfile           # Backend Docker image
├── docker-compose.yml   # Orchestrazione Docker
└── .env.example         # Template variabili ambiente
```

## Test

```bash
pip install -r requirements-dev.txt
pytest tests/ -v
```

167 test che coprono normalizer, phone_validator, matching, deduplicator e API.

## CI/CD

- **Push su main** → CI (pytest + flake8 + npm build) + deploy frontend su GitHub Pages + deploy backend su Render
- **Database** → Supabase PostgreSQL (gestito esternamente, nessun deploy necessario)

## Licenza

Proprietario — Sake Company

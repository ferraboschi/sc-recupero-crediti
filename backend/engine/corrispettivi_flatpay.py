"""Colonna Flatpay dei corrispettivi: dal file «Report transazioni» che il
portale Flatpay esporta (Transazioni → Scarica → Excel). Flatpay non offre un
accesso automatico: il file del mese si carica nella tab Corrispettivi.

LA REGOLA (verificata su marzo 2026: 964,80 €, uguale al foglio giorno per
giorno): contano le righe «Vendita» in stato «Completata», nel giorno della
transazione così come lo scrive il file (ora italiana). Le «Rifiutata» non
sono un incasso. Tutto ciò che non è una vendita completata in euro (un
rimborso, uno stato o una tipologia che non conosciamo) NON entra nel totale
e finisce in «Da verificare»: decide una persona.

Un file sbagliato si RIFIUTA per intero e si dice perché: un altro mese, un
periodo che non copre il mese, un terminale che non è di Sake Company (lo
stesso accesso Flatpay vede anche un'altra azienda), colonne diverse.
"""
import calendar
import io
import math
import re
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Dict, Iterable, List, Optional

KEY_PREFIX = "corrispettivi_flatpay:"
MAX_BYTES = 5 * 1024 * 1024
MAX_ROWS = 50000
REQUIRED = ["Data", "Tipologia", "Valuta", "Importo", "Stato", "Nome terminale"]
CENT = Decimal("0.01")
FILE_RANGE = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})-(\d{4})-(\d{2})-(\d{2})(?!\d)")


class FlatpayFileError(ValueError):
    """Il file non si può usare: il messaggio è per chi lo ha caricato."""


def state_key(month: str) -> str:
    return f"{KEY_PREFIX}{month}"


def _text(value) -> str:
    return str(value).strip() if value is not None else ""


def parse_report(data: bytes, year: int, month: int, *, terminals: Iterable[str], filename: str = "") -> dict:
    """Legge il file e restituisce i totali per giorno. Solleva
    FlatpayFileError se il file non è quello del mese chiesto."""
    from openpyxl import load_workbook
    if not data or len(data) > MAX_BYTES:
        raise FlatpayFileError("File vuoto o troppo grande.")
    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        ws = wb.worksheets[0]
        ws.reset_dimensions()      # la dimensione dichiarata nel file può essere sbagliata
        rows = list(ws.iter_rows(values_only=True, max_row=MAX_ROWS + 2))
    except Exception:
        raise FlatpayFileError("Il file non è un Excel leggibile: serve il «Report transazioni» esportato da Flatpay.")
    if not rows:
        raise FlatpayFileError("Il file è vuoto.")
    if len(rows) > MAX_ROWS + 1:
        raise FlatpayFileError("Il file ha troppe righe.")
    header = [_text(c) for c in rows[0]]
    missing = [name for name in REQUIRED if name not in header]
    if missing:
        raise FlatpayFileError("Non è il «Report transazioni» di Flatpay: mancano le colonne " + ", ".join(missing) + ".")
    col = {name: header.index(name) for name in REQUIRED}

    n_days = calendar.monthrange(year, month)[1]
    first, last = date(year, month, 1), date(year, month, n_days)
    # Il periodo sta SOLO nel nome del file: senza, un'esportazione di mezzo
    # mese sembrerebbe un mese intero. Quindi il nome non si cambia.
    m = FILE_RANGE.search(filename or "")
    try:
        start = date(int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None
        end = date(int(m.group(4)), int(m.group(5)), int(m.group(6))) if m else None
    except ValueError:
        start = end = None
    if start is None:
        raise FlatpayFileError("Il nome del file non dice il periodo: scaricalo di nuovo dal portale Flatpay senza "
                               "rinominarlo (Report_transazioni_AAAA-MM-GG-AAAA-MM-GG.xlsx).")
    if start != first or end != last:
        raise FlatpayFileError(f"Il file copre dal {start:%d/%m/%Y} al {end:%d/%m/%Y}: serve il mese intero, "
                               f"dal {first:%d/%m/%Y} al {last:%d/%m/%Y}.")
    period_checked = True

    allowed = {str(t).strip() for t in terminals if str(t).strip()}
    days: Dict[int, Decimal] = {}
    review: List[dict] = []
    counted = refused = 0
    stated_total: Optional[Decimal] = None

    def cell(row, name):
        i = col[name]
        return row[i] if i < len(row) else None

    for n, row in enumerate(rows[1:], start=2):
        if row is None or all(c is None or _text(c) == "" for c in row):
            continue
        when = cell(row, "Data")
        if _text(row[0]).lower().startswith("totale"):
            raw = cell(row, "Importo")
            if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw):
                stated_total = Decimal(str(raw))
            continue
        if not isinstance(when, datetime):
            raise FlatpayFileError(f"Riga {n}: la data non si legge.")
        if not first <= when.date() <= last:
            raise FlatpayFileError(f"Riga {n}: transazione del {when:%d/%m/%Y}, fuori dal mese chiesto. "
                                   "Il file è di un altro periodo.")
        terminal = _text(cell(row, "Nome terminale"))
        if allowed and terminal not in allowed:
            raise FlatpayFileError(f"Riga {n}: il terminale {terminal or '?'} non è tra quelli di Sake Company. "
                                   "Il file è di un'altra azienda?")
        kind, state, currency = _text(cell(row, "Tipologia")), _text(cell(row, "Stato")), _text(cell(row, "Valuta"))
        raw = cell(row, "Importo")
        amount = None
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw) and abs(raw) < 1e9:
            amount = Decimal(str(raw)).quantize(CENT, rounding=ROUND_HALF_UP)

        def to_review(why):
            review.append({"store": "Flatpay", "order": f"riga {n} · terminale {terminal or '?'}",
                           "day": when.date().isoformat(), "gateway": kind or "—",
                           "amount": float(amount) if amount is not None else None, "why": why})

        if state == "Rifiutata":
            refused += 1
        elif amount is None:
            to_review("importo non leggibile")
        elif state != "Completata":
            to_review(f"stato «{state or 'vuoto'}»: non si sa se è un incasso")
        elif kind != "Vendita":
            to_review(f"tipologia «{kind or 'vuota'}»: da contare a mano (un rimborso va in negativo)")
        elif currency != "EUR":
            to_review(f"valuta {currency or 'non indicata'}")
        elif amount <= 0:
            to_review("vendita con importo non positivo")
        else:
            days[when.day] = days.get(when.day, Decimal("0")) + amount
            counted += 1

    total = sum(days.values(), Decimal("0"))
    notes: List[str] = []
    if stated_total is None:
        # Il file di Flatpay finisce sempre con la riga «Totale»: se manca, è
        # stato tagliato o modificato.
        raise FlatpayFileError("Nel file manca la riga finale «Totale»: sembra incompleto. Scaricalo di nuovo dal portale.")
    if counted == 0 and review:
        raise FlatpayFileError("Nessuna riga del file si legge come vendita completata: il formato non è quello atteso.")
    if stated_total.quantize(CENT, rounding=ROUND_HALF_UP) != total:
        notes.append(f"il totale scritto nel file ({stated_total}) è diverso dalla somma delle vendite completate ({total})")
    return {
        "days": {str(d): float(v) for d, v in sorted(days.items())},
        "review": review, "counted": counted, "refused": refused, "total": float(total),
        "notes": notes, "period_checked": period_checked,
    }


def load_upload(session, month: str) -> Optional[dict]:
    """Ciò che è stato caricato per il mese, o None. Una riga che non ha la
    forma attesa vale come «non caricato»: la colonna resta vuota e dichiarata."""
    from backend.database import SyncState
    row = session.query(SyncState).filter(SyncState.key == state_key(month)).first()
    data = row.result if row is not None else None
    if not isinstance(data, dict) or not isinstance(data.get("days"), dict):
        return None
    return data


def save_upload(session, month: str, parsed: dict, *, filename: str, now: Optional[datetime] = None) -> dict:
    from backend.database import SyncState
    now = now or datetime.utcnow()
    row = session.query(SyncState).filter(SyncState.key == state_key(month)).first() or SyncState(key=state_key(month))
    stored = dict(parsed, filename=(filename or "")[:200], uploaded_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"))
    row.last_sync = now
    row.result = stored
    session.add(row)
    session.commit()
    return stored

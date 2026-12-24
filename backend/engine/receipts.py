"""Ultimi incassi di un cliente e regolarità di pagamento (scheda cliente).

Fonte: `Invoice.paid_at`, cioè il momento in cui il sync ha visto la fattura
uscire dalla lista «Da incassare» di FatturaPro. È il giorno in cui l'incasso
è stato REGISTRATO in FatturaPro, non la valuta in banca: FatturaPro non
espone una data d'incasso. L'importo è il residuo saldato in quel momento
(`amount_due_at_paid`): un acconto registrato prima non si vede.

Le date partono dal 19/08/2026. Il 18/08/2026 alle 13:53:06 il rilevamento è
ripartito dopo un mese di fermo e ha marcato 180 fatture nello stesso
secondo: quel timbro non è un giorno d'incasso e non si usa. Le fatture
pagate prima non hanno una data e non si inventano.

Modulo puro: riceve le fatture già lette, non tocca il database.
"""
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

from backend.config import config

RECEIPTS_FROM = date(2026, 8, 19)
LAST_SHOWN = 3
YEAR = 365
CENTS = 0.02
# «Non paga da troppo»: oltre il doppio del suo solito, e mai sotto i 45
# giorni. Chi paga di rado non ha un «solito»: vale una soglia fissa.
SILENCE_FACTOR = 2
SILENCE_MIN_DAYS = 45
SILENCE_DEFAULT_DAYS = 120


def paid_day(paid_at: Optional[datetime]) -> Optional[date]:
    """Il giorno italiano di un `paid_at` (salvato in UTC, senza fuso)."""
    if paid_at is None:
        return None
    if paid_at.tzinfo is None:
        paid_at = paid_at.replace(tzinfo=timezone.utc)
    return paid_at.astimezone(ZoneInfo(config.TIMEZONE)).date()


def receipt_rows(invoices: Iterable) -> List[dict]:
    """Le fatture che valgono come incasso datato: pagate, con una data dal
    19/08/2026 in poi e un residuo saldato maggiore di zero."""
    rows = []
    for inv in invoices:
        day = paid_day(inv.paid_at)
        amount = float(inv.amount_due_at_paid or 0)
        if inv.status != "paid" or day is None or day < RECEIPTS_FROM or amount <= CENTS:
            continue
        rows.append({"number": inv.invoice_number, "amount": amount, "due_date": inv.due_date, "paid_on": day})
    return rows


def by_day(rows: Iterable[dict]) -> List[dict]:
    """Un incasso per giorno, dal più recente. Il ritardo è la media dei
    giorni fra scadenza e incasso, pesata sugli importi."""
    days: Dict[date, List[dict]] = defaultdict(list)
    for r in rows:
        days[r["paid_on"]].append(r)
    out = []
    for day in sorted(days, reverse=True):
        group = days[day]
        out.append({
            "date": day,
            "amount": round(sum(r["amount"] for r in group), 2),
            "invoices": sorted(r["number"] for r in group),
            "delay_days": _weighted_delay(group),
        })
    return out


def _weighted_delay(rows: Iterable[dict]) -> Optional[int]:
    """Giorni medi fra scadenza e incasso, pesati sugli importi. Le fatture
    senza scadenza non pesano."""
    dated = [r for r in rows if r["due_date"]]
    weight = sum(r["amount"] for r in dated)
    return round(sum((r["paid_on"] - r["due_date"]).days * r["amount"] for r in dated) / weight) if weight else None


def customer_receipts(invoices: Iterable, today: Optional[date] = None) -> dict:
    """Ultimi incassi e regolarità per la scheda cliente."""
    invoices = list(invoices)
    today = today or datetime.now(ZoneInfo(config.TIMEZONE)).date()
    rows = receipt_rows(invoices)
    days = by_day(rows)
    year_start = today - timedelta(days=YEAR)
    year = [d for d in days if d["date"] > year_start]
    every = round((year[0]["date"] - year[-1]["date"]).days / (len(year) - 1)) if len(year) >= 3 else None
    since = (today - days[0]["date"]).days if days else None
    limit = SILENCE_DEFAULT_DAYS if every is None else max(SILENCE_MIN_DAYS, SILENCE_FACTOR * every)
    # «Non paga da troppo» ha senso solo per chi ha ancora qualcosa da pagare.
    owes = any(inv.status not in ("paid", "void") and float(inv.amount_due or 0) > CENTS for inv in invoices)
    return {
        "last": [{**d, "date": d["date"].isoformat()} for d in days[:LAST_SHOWN]],
        "since_last": since,
        "year_count": len(year),
        "year_total": round(sum(d["amount"] for d in year), 2),
        "every_days": every,
        "delay_days": _weighted_delay(r for r in rows if r["paid_on"] > year_start),
        "silent": owes and since is not None and since > limit,
        # Finché lo storico è più corto di 12 mesi il totale si dichiara
        # «dal 19/08/2026», non «negli ultimi 12 mesi».
        "history_from": RECEIPTS_FROM.isoformat() if RECEIPTS_FROM > year_start else None,
        "first_date": RECEIPTS_FROM.isoformat(),
    }

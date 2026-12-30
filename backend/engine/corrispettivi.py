"""Corrispettivi mensili: gli incassi B2C giorno per giorno, una colonna per
circuito, nella forma del foglio «corrispettivi SC» usato in amministrazione.

LE REGOLE (decise dall'owner il 18/12/2026, verificate sul foglio di marzo
2026, che torna al centesimo):
- Contano gli incassi degli ordini Shopify che NON hanno il tag B2B né B2D:
  le vendite con fattura sono escluse dai corrispettivi.
- La colonna è il CIRCUITO con cui l'ordine è stato pagato (Shopify Payments,
  PayPal, Stripe, Satispay; Scalapay sul negozio dei corsi); il giorno è quello dell'incasso, in ora italiana.
- Un rimborso è un importo negativo nel giorno del rimborso.
- Importi lordi: così come li ha pagati il cliente.
- I buoni regalo usati per pagare non sono un incasso (lo è stata la vendita
  del buono).
- Ciò che non si sa classificare (pagamento «manuale», circuito sconosciuto)
  NON entra nei totali e NON sparisce: finisce nell'elenco «Da verificare».
- Una fonte non collegata o non leggibile resta VUOTA e dichiarata tale: mai
  uno zero che sembra un dato.
- Un ordine NON ancora pagato non è un incasso e non entra nei totali. Sul
  negozio dei corsi lo si ELENCA a parte («in attesa di pagamento»), perché
  chi cerca quell'ordine nel prospetto veda subito perché non c'è. Sul negozio
  del sake no: lì gli ordini in attesa sono quasi tutti vendite con fattura,
  e l'elenco non direbbe nulla.
- «cassa» (contanti) è una colonna A MANO per natura (stato «manual»): resta
  vuota e lo dice, ma non rende «incompleto» il prospetto — altrimenti
  l'avviso scatterebbe ogni mese e non direbbe più nulla.

Colonne «corr.sake» / «corr.corsi»: la somma dei circuiti del sake e di
quelli dei corsi (SSA), come nel foglio.
"""
import calendar
import io
import logging
import re
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

# (chiave, intestazione del foglio, flusso) — nell'ORDINE del foglio di
# novembre 2026, che l'owner indica come il più completo (18/12/2026).
COLUMNS: List[Tuple[str, str, str]] = [
    ("paypal", "Paypal", "sake"),
    ("paypal_ssa", "Paypal SSA", "corsi"),
    ("stripe", "Stripe", "sake"),
    ("scalapay_ssa", "Scalapay SSA", "corsi"),
    ("satispay", "Satispay", "sake"),
    ("satispay_ssa", "Satispay SSA", "corsi"),
    ("flatpay", "Flatpay", "sake"),
    ("cassa", "cassa", "sake"),
    ("sumup", "Sumup", "sake"),
    ("shopify_ssa", "Shopify SSA", "corsi"),
    ("shopify", "Shopify", "sake"),
]
COLUMN_KEYS = [k for k, _, _ in COLUMNS]

# Circuito di Shopify → colonna, per negozio.
STORE_GATEWAYS: Dict[str, Dict[str, str]] = {
    "sake": {"shopify_payments": "shopify", "paypal": "paypal", "stripe": "stripe", "satispay": "satispay"},
    "ssa": {"shopify_payments": "shopify_ssa", "paypal": "paypal_ssa", "satispay": "satispay_ssa",
            "scalapay": "scalapay_ssa"},
}
STORE_LABELS = {"sake": "Shopify Sake Company", "ssa": "Shopify SSA"}
EXCLUDED_ORDER_TAGS = {"b2b", "b2d"}
NOT_A_TAKING = {"gift_card"}                 # buono regalo usato come pagamento
PENDING_LISTED_STORES = {"ssa"}               # dove gli ordini in attesa si elencano
PENDING_STATUSES = {"PENDING", "AUTHORIZED", "PARTIALLY_PAID"}
MONEY_IN = {"SALE", "CAPTURE"}
MONEY_OUT = {"REFUND"}
MONTHS_IT = ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio", "agosto", "settembre",
             "ottobre", "novembre", "dicembre"]
MONTHS_SHORT = ["GEN", "FEB", "MAR", "APR", "MAG", "GIU", "LUG", "AGO", "SET", "OTT", "NOV", "DIC"]
ZERO = Decimal("0")
CENT = Decimal("0.01")
MAX_TRANSACTIONS = 30    # come nel lettore (connectors/shopify_transactions.py)


class BadMonth(ValueError):
    pass


def parse_month(value: str) -> Tuple[int, int]:
    m = re.fullmatch(r"(\d{4})-(\d{2})", (value or "").strip())
    if not m or not 1 <= int(m.group(2)) <= 12 or int(m.group(1)) < 2020:
        raise BadMonth("mese non valido (atteso AAAA-MM)")
    return int(m.group(1)), int(m.group(2))


def previous_month(today: date) -> str:
    first = today.replace(day=1)
    last_prev = first - timedelta(days=1)
    return f"{last_prev.year:04d}-{last_prev.month:02d}"


def month_label(year: int, month: int) -> str:
    return f"{MONTHS_IT[month - 1]} {year}"


def _amount(value: Any) -> Optional[Decimal]:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return amount if amount.is_finite() else None


def _local_day(processed_at: Any, tz: ZoneInfo) -> Optional[date]:
    if not processed_at:
        return None
    try:
        moment = datetime.fromisoformat(str(processed_at).replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(tz).date()


SUMUP_LABEL = "SumUp"
FLATPAY_LABEL = "Flatpay"


def tally_flatpay(items: List[dict], year: int, month: int, terminals: List[str],
                  tz_name: str = "Europe/Rome") -> dict:
    """Le vendite Flatpay del mese lette dal portale, nella stessa forma di
    un file caricato: {days: {"giorno": "importo"}, review, counted, refused,
    notes, source: "api"}. Puro. Conta SOLO le vendite riuscite e regolate
    (SALE, successful, SETTLED) dei terminali noti; un pagamento rifiutato si
    conta a parte e non è un incasso; tutto il resto va in «Da verificare»."""
    tz = ZoneInfo(tz_name)
    days: Dict[int, Decimal] = {}
    review: List[dict] = []
    counted = refused = 0
    for item in items or []:
        money = item.get("transactionAmount") if isinstance(item.get("transactionAmount"), dict) else {}
        info = item.get("terminalInfo") if isinstance(item.get("terminalInfo"), dict) else {}
        terminal = str(info.get("terminalId") or "")
        day = _local_day(item.get("timestamp"), tz)
        cents = money.get("value")
        amount = (Decimal(cents) / 100) if isinstance(cents, int) and not isinstance(cents, bool) else None
        if day is not None and (day.year, day.month) != (year, month):
            continue
        kind = str(item.get("saleType") or "").upper()
        status = str(item.get("status") or "").upper()
        ok = item.get("successful")
        why = None
        if day is None or amount is None or not isinstance(ok, bool):
            why = "data, importo o esito non leggibili"
        elif terminal not in terminals:
            why = "terminale non previsto per Sake Company"
        elif kind != "SALE":
            why = "non è una vendita (rimborso o altro): da contare a mano"
        elif not ok:
            refused += 1
            continue
        elif status != "SETTLED":
            why = "vendita non ancora regolata sul portale Flatpay"
        elif money.get("currency") != "EUR":
            why = f"valuta {money.get('currency') or 'non indicata'}"
        elif amount <= ZERO:
            why = "importo non positivo"
        if why:
            review.append({"store": FLATPAY_LABEL, "order": f"terminale {terminal or '?'}",
                           "day": day.isoformat() if day else None, "gateway": kind or "—",
                           "amount": float(amount) if amount is not None else None, "why": why})
            continue
        days[day.day] = days.get(day.day, ZERO) + amount
        counted += 1
    review.sort(key=lambda r: (r["day"] or "", r["order"]))
    # Nessuna vendita contata: lo si dice sempre (un codice cliente sbagliato
    # o un portale cambiato darebbero proprio questo); se c'erano righe ma
    # nessuna è leggibile come vendita, non è una lettura riuscita.
    notes = ["nessuna vendita nel mese sul portale"] if not counted else []
    out = {"days": {str(d): str(v.quantize(CENT, rounding=ROUND_HALF_UP)) for d, v in days.items()},
           "review": review, "counted": counted, "refused": refused, "notes": notes, "source": "api"}
    if not counted and review:
        out["error"] = "nessuna riga del portale è leggibile come vendita"
    return out


def tally_sumup(items: List[dict], year: int, month: int, tz_name: str = "Europe/Rome") -> dict:
    """Gli incassi SumUp del mese: {days: {giorno: Decimal}, review: [...],
    counted: n}. Puro. Conta SOLO i pagamenti andati a buon fine e mai
    rimborsati; tutto ciò che è dubbio (rimborsi, storni, in sospeso, contanti
    registrati nell'app, altra valuta) va in «Da verificare», fuori dai totali:
    la documentazione non dice in che giorno e con che segno arriva un rimborso."""
    tz = ZoneInfo(tz_name)
    days: Dict[int, Decimal] = {}
    review: List[dict] = []
    counted = 0
    for item in items or []:
        status = str(item.get("status") or "").upper()
        kind = str(item.get("type") or "").upper()
        if status in ("FAILED", "CANCELLED"):
            continue
        day = _local_day(item.get("timestamp"), tz)
        amount = _amount(item.get("amount"))
        if day is not None and (day.year, day.month) != (year, month):
            continue
        raw_refunded = item.get("refunded_amount")
        refunded = ZERO if raw_refunded in (None, "") else _amount(raw_refunded)
        why = None
        if day is None or amount is None or refunded is None:
            why = "data o importo non leggibili"
        elif kind != "PAYMENT":
            why = "rimborso o storno su SumUp: da togliere a mano nel giorno giusto"
        elif status == "REFUNDED" or refunded != ZERO:
            why = "pagamento rimborsato (in tutto o in parte): da contare a mano"
        elif status != "SUCCESSFUL":
            why = "pagamento non concluso su SumUp"
        elif str(item.get("payment_type") or "").upper() == "CASH":
            why = "contanti registrati nell'app SumUp: da riportare a mano nella colonna «cassa»"
        elif item.get("currency") != "EUR":
            why = f"valuta {item.get('currency') or 'non indicata'}"
        elif amount <= ZERO:
            why = "importo non positivo"
        if why:
            review.append({"store": SUMUP_LABEL, "order": str(item.get("transaction_code") or item.get("id") or "?"),
                           "day": day.isoformat() if day else None, "gateway": str(item.get("payment_type") or "—"),
                           "amount": float(amount) if amount is not None else None, "why": why})
            continue
        days[day.day] = days.get(day.day, ZERO) + amount
        counted += 1
    days = {d: v.quantize(CENT, rounding=ROUND_HALF_UP) for d, v in days.items()}
    review.sort(key=lambda r: (r["day"] or "", r["order"]))
    return {"days": days, "review": review, "counted": counted}


def tally_store(orders: List[dict], store: str, year: int, month: int, tz_name: str = "Europe/Rome") -> dict:
    """Gli incassi di UN negozio nel mese: {days: {giorno: {colonna: Decimal}},
    review: [...], gift_cards: Decimal, excluded_tagged: n, pending: [...]}.
    Puro. `pending` = ordini creati nel mese e non ancora pagati (solo dove
    PENDING_LISTED_STORES lo prevede): fuori dai totali, solo elencati."""
    tz = ZoneInfo(tz_name)
    mapping = STORE_GATEWAYS[store]
    days: Dict[int, Dict[str, Decimal]] = {}
    review: List[dict] = []
    gift = ZERO
    excluded = 0
    pending: List[dict] = []

    def to_review(order, tx, day, amount, why):
        review.append({
            "store": STORE_LABELS[store], "order": order.get("name") or "?", "day": day.isoformat() if day else None,
            "gateway": tx.get("gateway") or "—", "amount": float(amount) if amount is not None else None, "why": why,
        })

    for order in orders or []:
        if order.get("test"):
            continue
        txs = order.get("transactions") or []
        if len(txs) >= MAX_TRANSACTIONS:
            # La lettura si ferma a MAX_TRANSACTIONS per ordine: non si conta
            # un ordine di cui si potrebbe aver letto solo una parte, e lo si
            # dice anche se nessuna delle transazioni lette cade nel mese.
            review.append({"store": STORE_LABELS[store], "order": order.get("name") or "?", "day": None, "gateway": "—",
                           "amount": None, "why": "ordine con troppe transazioni: da contare a mano"})
            continue
        tags = {str(t).strip().lower() for t in (order.get("tags") or [])}
        if store in PENDING_LISTED_STORES and not tags & EXCLUDED_ORDER_TAGS and not order.get("cancelledAt") \
                and str(order.get("displayFinancialStatus") or "").upper() in PENDING_STATUSES:
            created = _local_day(order.get("createdAt"), tz)
            money = ((order.get("totalOutstandingSet") or {}).get("shopMoney")) or {}
            owed = _amount(money.get("amount")) if money.get("currencyCode") == "EUR" else None
            if created is not None and (created.year, created.month) == (year, month) and owed is not None and owed > ZERO:
                pending.append({"store": STORE_LABELS[store], "order": order.get("name") or "?",
                                "day": created.isoformat(), "amount": float(owed.quantize(CENT, rounding=ROUND_HALF_UP))})
        relevant = []
        for tx in txs:
            if tx.get("test") or (tx.get("status") or "").upper() != "SUCCESS":
                continue
            kind = (tx.get("kind") or "").upper()
            if kind not in MONEY_IN and kind not in MONEY_OUT:
                continue
            day = _local_day(tx.get("processedAt"), tz)
            amount = _amount(((tx.get("amountSet") or {}).get("shopMoney") or {}).get("amount"))
            currency = ((tx.get("amountSet") or {}).get("shopMoney") or {}).get("currencyCode")
            if day is None or amount is None:
                to_review(order, tx, day, amount, "data o importo non leggibili")
                continue
            if (day.year, day.month) != (year, month):
                continue
            relevant.append((tx, kind, day, amount, currency))
        if not relevant:
            continue
        if tags & EXCLUDED_ORDER_TAGS:
            excluded += 1
            continue
        for tx, kind, day, amount, currency in relevant:
            signed = amount if kind in MONEY_IN else -amount
            gateway = (tx.get("gateway") or "").strip().lower()
            if gateway in NOT_A_TAKING:
                gift += signed
                continue
            if currency != "EUR":
                to_review(order, tx, day, signed, f"valuta {currency or 'non indicata'}")
                continue
            column = mapping.get(gateway)
            if column is None:
                why = "pagamento manuale (bonifico o altro): non è un incasso di un circuito" if gateway == "manual" \
                    else "contanti segnati su Shopify: da riportare a mano nella colonna «cassa»" if "cash" in gateway \
                    else "circuito non previsto nel foglio"
                to_review(order, tx, day, signed, why)
                continue
            cell = days.setdefault(day.day, {})
            cell[column] = cell.get(column, ZERO) + signed
    for cell in days.values():          # al centesimo: video e file dicono lo stesso numero
        for column in cell:
            cell[column] = cell[column].quantize(CENT, rounding=ROUND_HALF_UP)
    review.sort(key=lambda r: (r["day"] or "", r["order"]))
    pending.sort(key=lambda r: (r["day"], r["order"]))
    return {"days": days, "review": review, "gift_cards": gift, "excluded_tagged": excluded, "pending": pending}


def build_report(month: str, stores: Dict[str, dict], tz_name: str = "Europe/Rome",
                 generated_at: Optional[datetime] = None, uploads: Optional[Dict[str, dict]] = None,
                 sumup: Optional[dict] = None, flatpay_error: Optional[str] = None) -> dict:
    """Il prospetto del mese a partire da ciò che ogni negozio ha dato.
    `stores[negozio]` = {"orders": [...]} oppure {"error": "motivo"} oppure
    {"missing": True} (non collegato). `uploads[colonna]` = ciò che è stato
    caricato da file per quel mese (oggi: Flatpay). `sumup` = {"items": [...]}
    oppure {"error": "motivo"}; assente = non collegato. `flatpay_error` =
    il portale Flatpay è collegato ma non ha risposto e non c'è un file."""
    year, month_n = parse_month(month)
    n_days = calendar.monthrange(year, month_n)[1]
    cells: Dict[int, Dict[str, Decimal]] = {d: {} for d in range(1, n_days + 1)}
    sources: Dict[str, dict] = {}
    review: List[dict] = []
    info: List[str] = []
    pending: List[dict] = []

    for store in ("sake", "ssa"):
        state = stores.get(store) or {"missing": True}
        columns = sorted(set(STORE_GATEWAYS[store].values()), key=COLUMN_KEYS.index)
        if state.get("missing"):
            status = {"status": "missing", "detail": f"{STORE_LABELS[store]} non collegato"}
        elif state.get("error"):
            status = {"status": "error", "detail": f"{STORE_LABELS[store]} non letto: {state['error']}"}
        else:
            got = tally_store(state.get("orders") or [], store, year, month_n, tz_name)
            for day, values in got["days"].items():
                for column, amount in values.items():
                    cells[day][column] = cells[day].get(column, ZERO) + amount
            review.extend(got["review"])
            pending.extend(got["pending"])
            if got["gift_cards"]:
                info.append(f"{STORE_LABELS[store]}: {_eur(got['gift_cards'])} pagati con buoni regalo, non contati.")
            if got["excluded_tagged"]:
                info.append(f"{STORE_LABELS[store]}: {got['excluded_tagged']} ordini B2B/B2D con incassi nel mese, esclusi.")
            status = {"status": "ok", "detail": f"letto da {STORE_LABELS[store]}"}
        for column in columns:
            sources[column] = status
    if not sumup or sumup.get("missing"):
        sources["sumup"] = {"status": "missing", "detail": "non ancora collegato: colonna da compilare a mano"}
    elif sumup.get("error"):
        sources["sumup"] = {"status": "error", "detail": f"SumUp non letto: {sumup['error']}"}
    else:
        got = tally_sumup(sumup.get("items") or [], year, month_n, tz_name)
        for day, amount in got["days"].items():
            cells[day]["sumup"] = amount
        review.extend(got["review"])
        sources["sumup"] = {"status": "ok", "detail": f"letto da SumUp ({got['counted']} pagamenti)"}
    sources["cassa"] = {"status": "manual", "detail": "contanti: la piattaforma non li vede, colonna da compilare a mano"}
    flatpay = (uploads or {}).get("flatpay")
    if not flatpay and flatpay_error:
        sources["flatpay"] = {"status": "error", "detail": f"Flatpay non letto: {flatpay_error}"}
    elif not flatpay:
        sources["flatpay"] = {"status": "missing",
                              "detail": "file del mese non caricato: scaricalo dal portale Flatpay e caricalo qui"}
    else:
        for day, amount in (flatpay.get("days") or {}).items():
            value = _amount(amount)
            if str(day).isdigit() and int(day) in cells and value is not None:
                cells[int(day)]["flatpay"] = value.quantize(CENT, rounding=ROUND_HALF_UP)
        review.extend(flatpay.get("review") or [])
        when = str(flatpay.get("uploaded_at") or "")[:10]
        when = "/".join(reversed(when.split("-"))) if when else "?"
        if flatpay.get("source") == "api":
            sources["flatpay"] = {"status": "ok", "detail": "letto dal portale Flatpay "
                                  f"({int(flatpay.get('counted') or 0)} vendite completate)"}
        else:
            sources["flatpay"] = {"status": "ok", "detail": f"dal file Flatpay caricato il {when} "
                                  f"({int(flatpay.get('counted') or 0)} vendite completate)"}
            if flatpay_error:
                info.append(f"Flatpay: il portale non ha risposto ({flatpay_error}); usato il file caricato.")
        for note in flatpay.get("notes") or []:
            info.append(f"Flatpay: {note}.")

    ready = {c for c, s in sources.items() if s["status"] == "ok"}
    rows = []
    for day in range(1, n_days + 1):
        values = {c: (float(cells[day][c]) if c in cells[day] else None) for c in COLUMN_KEYS if c in ready}
        rows.append({"day": day, "values": values})
    totals = {c: float(sum((cells[d].get(c, ZERO) for d in cells), ZERO)) for c in COLUMN_KEYS if c in ready}
    sake = sum((Decimal(str(totals[c])) for c, _, flow in COLUMNS if flow == "sake" and c in totals), ZERO)
    corsi = sum((Decimal(str(totals[c])) for c, _, flow in COLUMNS if flow == "corsi" and c in totals), ZERO)
    stamp = generated_at or datetime.now(timezone.utc)
    return {
        "month": f"{year:04d}-{month_n:02d}", "label": month_label(year, month_n), "days": n_days,
        "columns": [{"key": k, "label": lab, "flow": flow, **sources[k]} for k, lab, flow in COLUMNS],
        "rows": rows, "totals": totals,
        "total": float(sake + corsi), "corr_sake": float(sake), "corr_corsi": float(corsi),
        "complete": all(s["status"] in ("ok", "manual") for s in sources.values()),
        "missing": [lab for k, lab, _ in COLUMNS if sources[k]["status"] not in ("ok", "manual")],
        "review": review, "info": info, "pending": pending,
        "generated_at": stamp.astimezone(ZoneInfo(tz_name)).strftime("%d/%m/%Y %H:%M"),
    }


def _eur(value) -> str:
    text = f"{Decimal(str(value)):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{text} €"


def _plain(text) -> str:
    """Un nome d'ordine o di circuito non deve mai diventare una formula."""
    text = str(text if text is not None else "")
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


def filename(report: dict) -> str:
    return f"corrispettivi-{report['month']}.xlsx"


def to_xlsx(report: dict) -> bytes:
    """Il foglio del mese nella forma di «corrispettivi SC»: giorni in riga,
    circuiti in colonna (B–L), totale (M), corr.sake (O), corr.corsi (P), note
    (R); riga 34 con le somme. Le somme sono FORMULE, come nel foglio."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    year, month_n = parse_month(report["month"])
    wb = Workbook()
    ws = wb.active
    ws.title = MONTHS_SHORT[month_n - 1].lower()
    bold = Font(bold=True)
    grey = PatternFill("solid", fgColor="EEEEEE")
    letters = {key: get_column_letter(i + 2) for i, key in enumerate(COLUMN_KEYS)}   # B..L
    n = len(COLUMN_KEYS)
    first_col, last_col = get_column_letter(2), get_column_letter(n + 1)
    # Come nel foglio: totale subito dopo i circuiti, una colonna vuota,
    # corr.sake e corr.corsi, una colonna vuota, le note.
    tot_col, sake_col, corsi_col, note_col = (get_column_letter(n + i) for i in (2, 4, 5, 7))
    by_key = {c["key"]: c for c in report["columns"]}

    for key, label, _flow in COLUMNS:
        cell = ws[f"{letters[key]}1"]
        cell.value = label
        cell.font = bold
        if by_key[key]["status"] != "ok":
            cell.fill = grey
    for col, text in ((tot_col, MONTHS_SHORT[month_n - 1]), (sake_col, "corr.sake"), (corsi_col, "corr.corsi"),
                      (note_col, "note")):
        ws[f"{col}1"] = text
        ws[f"{col}1"].font = bold

    sake = [letters[k] for k, _, flow in COLUMNS if flow == "sake"]
    corsi = [letters[k] for k, _, flow in COLUMNS if flow == "corsi"]
    for row in report["rows"]:
        r = row["day"] + 1
        ws[f"A{r}"] = row["day"]
        for key, value in row["values"].items():
            if value is not None and value != 0:
                ws[f"{letters[key]}{r}"] = round(value, 2)
        ws[f"{tot_col}{r}"] = f"=SUM({first_col}{r}:{last_col}{r})"
        ws[f"{sake_col}{r}"] = "=" + "+".join(f"{c}{r}" for c in sake)
        ws[f"{corsi_col}{r}"] = "=" + "+".join(f"{c}{r}" for c in corsi)
    for col in list(letters.values()) + [tot_col, sake_col, corsi_col]:
        ws[f"{col}34"] = f"=SUM({col}2:{col}32)"
        ws[f"{col}34"].font = bold
        for r in range(2, 35):
            ws[f"{col}{r}"].number_format = "#,##0.00"

    note_row = 2
    missing = [c for c in report["columns"] if c["status"] != "ok"]
    for c in missing:
        ws[f"{note_col}{note_row}"] = f"{c['label']}: {c['detail']}"
        note_row += 1
    for line in report["info"]:
        ws[f"{note_col}{note_row}"] = line
        note_row += 1
    ws["A36"] = f"Corrispettivi di {report['label']} — generato il {report['generated_at']} dalla piattaforma Recupero crediti."
    ws["A37"] = ("ATTENZIONE: prospetto INCOMPLETO, mancano: " + ", ".join(report["missing"]) + "."
                 if not report["complete"] else "Tutte le fonti collegate sono state lette.")
    ws["A37"].font = bold
    ws.column_dimensions["A"].width = 5
    for col in list(letters.values()) + [tot_col, sake_col, corsi_col]:
        ws.column_dimensions[col].width = 13
    ws.column_dimensions[note_col].width = 60
    ws.freeze_panes = "B2"

    if report["review"]:
        rv = wb.create_sheet("da verificare")
        rv.append(["Negozio", "Ordine", "Giorno", "Circuito", "Importo", "Perché non è nel prospetto"])
        for cell in rv[1]:
            cell.font = bold
        for item in report["review"]:
            day = datetime.strptime(item["day"], "%Y-%m-%d").strftime("%d/%m/%Y") if item["day"] else "—"
            rv.append([_plain(item["store"]), _plain(item["order"]), day, _plain(item["gateway"]), item["amount"], item["why"]])
        for col, width in zip("ABCDEF", (22, 12, 12, 18, 12, 70)):
            rv.column_dimensions[col].width = width
        for row in rv.iter_rows(min_row=2, min_col=5, max_col=5):
            row[0].number_format = "#,##0.00"
            row[0].alignment = Alignment(horizontal="right")
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


# ── Letture ──────────────────────────────────────────────────────────────

def _store_settings(cfg) -> Dict[str, Optional[dict]]:
    from backend.shopify_token import get_shopify_token
    sake = None
    if cfg.SHOPIFY_STORE_URL and (cfg.SHOPIFY_ACCESS_TOKEN or (cfg.SHOPIFY_CLIENT_ID and cfg.SHOPIFY_CLIENT_SECRET)):
        sake = {"url": cfg.SHOPIFY_STORE_URL, "token": get_shopify_token}
    ssa = None
    ssa_url = getattr(cfg, "SHOPIFY_SSA_STORE_URL", "")
    ssa_token = getattr(cfg, "SHOPIFY_SSA_ACCESS_TOKEN", "")
    ssa_id = getattr(cfg, "SHOPIFY_SSA_CLIENT_ID", "")
    ssa_secret = getattr(cfg, "SHOPIFY_SSA_CLIENT_SECRET", "")
    if ssa_url and ssa_id and ssa_secret:
        # App del Dev Dashboard: il token si chiede al momento e dura un giorno.
        from backend.connectors.shopify_app_token import app_token, invalidate
        ssa = {"url": ssa_url, "token": lambda: app_token(ssa_url, ssa_id, ssa_secret),
               "invalidate": lambda: invalidate(ssa_url, ssa_id)}
    elif ssa_url and ssa_token:
        ssa = {"url": ssa_url, "token": lambda: ssa_token}
    return {"sake": sake, "ssa": ssa}


def load_stores(month: str, cfg=None, reader_factory=None, today: Optional[date] = None) -> Dict[str, dict]:
    """Legge i negozi collegati. Un negozio che non risponde diventa
    {"error": ...}: il prospetto lo dichiara, non lo azzera."""
    from backend.config import config as default_cfg
    from backend.connectors.shopify_transactions import ShopifyReadError, ShopifyTransactionsReader
    cfg = cfg or default_cfg
    year, month_n = parse_month(month)
    # Un giorno di margine: il filtro di Shopify ragiona nel fuso del negozio.
    since = date(year, month_n, 1) - timedelta(days=1)
    out: Dict[str, dict] = {}
    for store, settings in _store_settings(cfg).items():
        if settings is None:
            out[store] = {"missing": True}
            continue
        history = int(getattr(cfg, "SHOPIFY_SSA_HISTORY_DAYS", 0) or 0) if store == "ssa" else 0
        if history and date(year, month_n, 1) < (today or date.today()) - timedelta(days=history):
            # Shopify restituirebbe solo una parte del mese, senza dirlo.
            out[store] = {"error": f"mese troppo vecchio, questo negozio si legge solo per gli ultimi {history} giorni"}
            continue
        # Con un token a scadenza (app del Dev Dashboard) un rifiuto può voler
        # dire «token non più valido»: lo si dimentica e si riprova UNA volta.
        attempts = 2 if settings.get("invalidate") else 1
        for attempt in range(1, attempts + 1):
            reader = None
            try:
                reader = (reader_factory or ShopifyTransactionsReader)(settings["url"], settings["token"], cfg.SHOPIFY_API_VERSION)
                out[store] = {"orders": reader.fetch_orders_updated_since(since)}
            except ShopifyReadError as e:
                logger.error("Corrispettivi: %s non letto (%s)", STORE_LABELS[store], e)
                out[store] = {"error": str(e)}
            except Exception as e:
                logger.error("Corrispettivi: %s non letto (%s)", STORE_LABELS[store], type(e).__name__)
                out[store] = {"error": "lettura non riuscita"}
            finally:
                try:
                    if reader is not None:
                        reader.close()
                except Exception:
                    pass
            if "orders" in out[store] or attempt == attempts:
                break
            try:
                settings["invalidate"]()
            except Exception:
                break
    return out


def load_sumup(month: str, cfg=None, reader_factory=None) -> Optional[dict]:
    """Le transazioni SumUp del mese (con un giorno di margine ai due capi:
    il giorno giusto lo decide chi conta, in ora italiana). None = non
    collegato; {"error": ...} = non letto, e il prospetto lo dichiara."""
    from backend.config import config as default_cfg
    from backend.connectors.sumup_transactions import SumupReadError, SumupReader
    cfg = cfg or default_cfg
    key = getattr(cfg, "SUMUP_API_KEY", "")
    if not key:
        return None
    year, month_n = parse_month(month)
    start = datetime(year, month_n, 1, tzinfo=timezone.utc) - timedelta(days=1)
    end = datetime(year + (month_n == 12), month_n % 12 + 1, 1, tzinfo=timezone.utc) + timedelta(days=1)
    try:
        reader = (reader_factory or SumupReader)(key, getattr(cfg, "SUMUP_MERCHANT_CODE", ""))
        return {"items": reader.fetch(start, end)}
    except SumupReadError as e:
        logger.error("Corrispettivi: SumUp non letto (%s)", e)
        return {"error": str(e)}
    except Exception as e:
        logger.error("Corrispettivi: SumUp non letto (%s)", type(e).__name__)
        return {"error": "lettura non riuscita"}


# Dopo un accesso rifiutato (password, codice di verifica) non si riprova a
# ogni apertura della pagina: ogni tentativo può far partire un'email di
# verifica o bloccare l'utente. Si riprova dopo qualche ora.
FLATPAY_PAUSE_SECONDS = 6 * 3600
_flatpay_pause: Dict[str, Any] = {"until": 0.0, "error": None, "user": None}


def load_flatpay(month: str, cfg=None, reader_factory=None, now=None) -> Optional[dict]:
    """Le vendite Flatpay del mese lette dal portale. None = accesso non
    impostato (resta il file caricato a mano); {"error": ...} = non letto."""
    from backend.config import config as default_cfg
    from backend.connectors.flatpay_portal import FlatpayPortalReader, FlatpayReadError
    cfg = cfg or default_cfg
    user, password = getattr(cfg, "FLATPAY_USERNAME", ""), getattr(cfg, "FLATPAY_PASSWORD", "")
    if not user or not password:
        return None
    year, month_n = parse_month(month)
    start = datetime(year, month_n, 1, tzinfo=timezone.utc) - timedelta(days=1)
    end = datetime(year + (month_n == 12), month_n % 12 + 1, 1, tzinfo=timezone.utc) + timedelta(days=1)
    import time
    clock = now or time.time
    if _flatpay_pause["user"] == user and clock() < _flatpay_pause["until"]:
        return {"error": f"{_flatpay_pause['error']} (si riprova tra qualche ora)"}
    try:
        reader = (reader_factory or FlatpayPortalReader)(user, password, getattr(cfg, "FLATPAY_CUSTOMER_ID", ""))
        items = reader.fetch(start, end)
        _flatpay_pause.update(until=0.0, error=None, user=None)
        return tally_flatpay(items, year, month_n, list(getattr(cfg, "FLATPAY_TERMINALS", []) or []),
                             getattr(cfg, "TIMEZONE", "Europe/Rome"))
    except FlatpayReadError as e:
        logger.error("Corrispettivi: Flatpay non letto (%s)", e)
        if "accesso" in str(e) or "verifica" in str(e):
            _flatpay_pause.update(until=clock() + FLATPAY_PAUSE_SECONDS, error=str(e), user=user)
        return {"error": str(e)}
    except Exception as e:
        logger.error("Corrispettivi: Flatpay non letto (%s)", type(e).__name__)
        return {"error": "lettura non riuscita"}


def load_uploads(session, month: str) -> Dict[str, dict]:
    """Le colonne che arrivano da un file caricato (non da un collegamento)."""
    from backend.engine import corrispettivi_flatpay as flatpay
    year, month_n = parse_month(month)
    got = flatpay.load_upload(session, f"{year:04d}-{month_n:02d}")
    return {"flatpay": got} if got else {}


def generate(month: str, cfg=None, reader_factory=None, uploads: Optional[Dict[str, dict]] = None,
             sumup_factory=None, flatpay_factory=None) -> dict:
    from backend.config import config as default_cfg
    cfg = cfg or default_cfg
    parse_month(month)
    # Flatpay: il portale, se l'accesso è impostato; se non risponde vale il
    # file caricato a mano, e se non c'è nemmeno quello la colonna lo dichiara.
    uploads = dict(uploads or {})
    live = load_flatpay(month, cfg, flatpay_factory)
    flatpay_error = None
    if live is not None and live.get("error"):
        flatpay_error = live["error"]
    elif live is not None:
        if uploads.get("flatpay"):
            live = {**live, "notes": list(live.get("notes") or []) + ["letto il portale; il file caricato a mano non è usato"]}
        uploads["flatpay"] = live
    return build_report(month, load_stores(month, cfg, reader_factory), getattr(cfg, "TIMEZONE", "Europe/Rome"),
                        uploads=uploads, sumup=load_sumup(month, cfg, sumup_factory), flatpay_error=flatpay_error)


# ── Invio mensile ────────────────────────────────────────────────────────

SENT_KEY = "corrispettivi_sent"


def recipients(cfg) -> List[str]:
    from backend.engine.reminder_email import normalize_email
    out: List[str] = []
    for part in (getattr(cfg, "CORRISPETTIVI_EMAIL_TO", "") or "").replace(";", ",").split(","):
        email = normalize_email(part)
        if email and email not in out:
            out.append(email)
    return out


ALERT_KEY = "corrispettivi_alerted"
ALERT_DAY = 2
# L'invio automatico vale per il giorno stabilito e, se quel giorno una fonte
# non risponde, per i giorni subito dopo: non oltre. Acceso a metà mese (o dopo
# un lungo fermo) NON recupera il mese passato: quello si scarica dalla pagina.
SEND_WINDOW_DAYS = 7


def send_window_closed(today: date, cfg) -> bool:
    return today.day > int(getattr(cfg, "CORRISPETTIVI_EMAIL_DAY", 5)) + SEND_WINDOW_DAYS


def alert_recipients(cfg) -> List[str]:
    from backend.engine.reminder_email import normalize_email
    out: List[str] = []
    # Nessun ripiego sui destinatari del prospetto: l'avviso è per chi
    # sistema le fonti, non per chi riceve il file.
    raw = getattr(cfg, "CORRISPETTIVI_ALERT_TO", "") or ""
    for part in raw.replace(";", ",").split(","):
        email = normalize_email(part)
        if email and email not in out:
            out.append(email)
    return out


def check_sources(session, *, today: Optional[date] = None, cfg=None, mailer=None, report: Optional[dict] = None) -> dict:
    """Dal giorno 2: prova a leggere il mese precedente e, se una fonte non
    è compilata dalla piattaforma, manda UN avviso (uno per mese), così c'è
    tempo di sistemarla prima dell'invio. Mai un'eccezione verso lo scheduler."""
    from backend.config import config as default_cfg
    from backend.database import SyncState
    from backend.engine.format import italian_today
    cfg = cfg or default_cfg
    out = {"alerted": False, "month": None, "skipped": None, "problems": []}
    try:
        if not getattr(cfg, "CORRISPETTIVI_EMAIL_ENABLED", False):
            out["skipped"] = "invio automatico spento (CORRISPETTIVI_EMAIL_ENABLED)"
            return out
        today = today or italian_today()
        if today.day < ALERT_DAY:
            out["skipped"] = "non è ancora il giorno del controllo"
            return out
        if send_window_closed(today, cfg):
            out["skipped"] = "finestra dell'invio chiusa"
            return out
        month = previous_month(today)
        out["month"] = month
        to = alert_recipients(cfg)
        if not to or not cfg.RESEND_API_KEY:
            out["skipped"] = "destinatario o chiave email mancanti"
            return out
        row = session.query(SyncState).filter(SyncState.key == ALERT_KEY).first()
        state = dict(row.result) if row is not None and isinstance(row.result, dict) else {}
        known = state.get("problems") if isinstance(state.get("problems"), dict) else {}
        done = list(known.get(month) or [])
        sent_row = session.query(SyncState).filter(SyncState.key == SENT_KEY).first()
        sent = list((sent_row.result or {}).get("months") or []) if sent_row is not None and isinstance(sent_row.result, dict) else []
        if month in sent:
            out["skipped"] = "mese già inviato"
            return out
        report = report or generate(month, cfg, uploads=load_uploads(session, month))
        out["report"] = report
        problems = [c for c in report["columns"] if c["status"] not in ("ok", "manual")]
        out["problems"] = [c["label"] for c in problems]
        if not problems:
            out["skipped"] = "tutte le fonti lette"
            return out
        # Un avviso per ogni causa NUOVA del mese: una fonte che si rompe dopo
        # il primo avviso non resta in silenzio.
        fresh = [c for c in problems if c["label"] not in done]
        if not fresh:
            out["skipped"] = "già avvisato"
            return out
        lines = [f"Corrispettivi di {report['label']}: queste colonne oggi NON sono compilate dalla piattaforma.", ""]
        lines += [f"  - {c['label']}: {c['detail']}" for c in problems]
        lines += ["", f"L'invio automatico del prospetto è dal giorno {getattr(cfg, 'CORRISPETTIVI_EMAIL_DAY', 5)} del mese: "
                      "una fonte che non risponde lo trattiene finché non torna, una fonte non collegata esce vuota e dichiarata.",
                  "", "Messaggio automatico della piattaforma Recupero crediti."]
        own = mailer is None
        if own:
            from backend.connectors.resend_mail import ResendMailer
            mailer = ResendMailer(cfg.RESEND_API_KEY, getattr(cfg, "RESEND_API_URL", None))
        try:
            mailer.send(sender=cfg.REMINDER_EMAIL_FROM, to=to, subject=f"Corrispettivi {report['label']}: fonti da sistemare",
                        text="\n".join(lines),
                        idempotency_key=f"corrispettivi-avviso-{month}-{'-'.join(sorted(c['key'] for c in fresh))}")
        finally:
            if own:
                mailer.close()
        row = row or SyncState(key=ALERT_KEY)
        row.last_sync = datetime.utcnow()
        known = {m: v for m, v in sorted(known.items())[-35:] if m != month}
        known[month] = sorted(set(done) | {c["label"] for c in problems})
        row.result = {"problems": known}
        session.add(row)
        session.commit()
        out["alerted"] = True
        logger.info("Corrispettivi %s: avviso fonti inviato (%d colonne)", month, len(problems))
    except Exception as e:
        logger.error("Corrispettivi: controllo delle fonti non riuscito (%s)", type(e).__name__, exc_info=True)
        out["skipped"] = "errore"
        try:
            session.rollback()
        except Exception:
            pass
    return out


def compose_email(report: dict) -> dict:
    lines = [f"In allegato i corrispettivi di {report['label']}.", ""]
    lines.append(f"Totale: {_eur(report['total'])} — corr.sake {_eur(report['corr_sake'])}, corr.corsi {_eur(report['corr_corsi'])}.")
    if not report["complete"]:
        lines += ["", "ATTENZIONE: il prospetto è INCOMPLETO. Colonne non compilate dalla piattaforma:"]
        lines += [f"  - {c['label']}: {c['detail']}" for c in report["columns"] if c["status"] not in ("ok", "manual")]
    lines += ["", *[f"{c['label']}: {c['detail']}." for c in report["columns"] if c["status"] == "manual"]]
    if report["review"]:
        lines += ["", f"{len(report['review'])} movimenti non classificati NON sono nei totali: "
                      "sono elencati nel foglio «da verificare»."]
    lines += [""] + report["info"] if report["info"] else []
    lines += ["", "Regola: incassi degli ordini Shopify senza tag B2B/B2D, per circuito di pagamento, nel giorno "
                  "dell'incasso; i rimborsi sono in negativo. Flatpay: vendite completate del report del portale. SumUp: pagamenti riusciti e mai rimborsati.", "", "Messaggio automatico della piattaforma Recupero crediti."]
    subject = f"Corrispettivi {report['label']}" + ("" if report["complete"] else " (INCOMPLETO)")
    return {"subject": subject, "text": "\n".join(lines)}


def send_monthly(session, *, today: Optional[date] = None, cfg=None, mailer=None, reader_factory=None,
                 month: Optional[str] = None, report: Optional[dict] = None) -> dict:
    """Dal giorno 5 (e per i SEND_WINDOW_DAYS giorni dopo, se una fonte non
    risponde): manda il prospetto del mese precedente, UNA volta sola
    (ricordata in sync_state). Mai un'eccezione verso lo scheduler."""
    from backend.config import config as default_cfg
    from backend.database import SyncState
    from backend.engine.format import italian_today
    cfg = cfg or default_cfg
    out = {"sent": False, "month": None, "skipped": None, "to": []}
    try:
        if not getattr(cfg, "CORRISPETTIVI_EMAIL_ENABLED", False):
            out["skipped"] = "invio automatico spento (CORRISPETTIVI_EMAIL_ENABLED)"
            return out
        today = today or italian_today()
        if month is None and today.day < int(getattr(cfg, "CORRISPETTIVI_EMAIL_DAY", 5)):
            out["skipped"] = "non è ancora il giorno dell'invio"
            return out
        if month is None and send_window_closed(today, cfg):
            out["skipped"] = "finestra dell'invio chiusa: il mese si scarica dalla pagina"
            return out
        month = month or previous_month(today)
        out["month"] = month
        row = session.query(SyncState).filter(SyncState.key == SENT_KEY).first()
        sent = list((row.result or {}).get("months") or []) if row is not None and isinstance(row.result, dict) else []
        if month in sent:
            out["skipped"] = "già inviato"
            return out
        to = recipients(cfg)
        out["to"] = to
        if not to or not cfg.RESEND_API_KEY:
            out["skipped"] = "destinatario o chiave email mancanti"
            return out
        # Il controllo delle fonti dello stesso giro ha già letto tutto: non si rilegge.
        if report is None or report.get("month") != month:
            report = generate(month, cfg, reader_factory, uploads=load_uploads(session, month))
        if any(c["status"] == "error" for c in report["columns"]):
            # Un negozio collegato che oggi non risponde: non si manda un
            # prospetto bucato, si riprova al prossimo giro.
            out["skipped"] = "una fonte collegata non ha risposto: si riprova"
            return out
        msg = compose_email(report)
        own = mailer is None
        if own:
            from backend.connectors.resend_mail import ResendMailer
            mailer = ResendMailer(cfg.RESEND_API_KEY, getattr(cfg, "RESEND_API_URL", None))
        try:
            mailer.send(sender=cfg.REMINDER_EMAIL_FROM, to=to, subject=msg["subject"], text=msg["text"],
                        attachments=[(filename(report), to_xlsx(report))], idempotency_key=f"corrispettivi-{month}")
        finally:
            if own:
                mailer.close()
        row = row or SyncState(key=SENT_KEY)
        row.last_sync = datetime.utcnow()
        row.result = {"months": (sent + [month])[-36:]}
        session.add(row)
        session.commit()
        out["sent"] = True
        logger.info("Corrispettivi %s inviati a %d destinatari", month, len(to))
    except Exception as e:
        logger.error("Corrispettivi: invio non riuscito (%s)", type(e).__name__, exc_info=True)
        out["skipped"] = "errore"
        try:
            session.rollback()
        except Exception:
            pass
    return out

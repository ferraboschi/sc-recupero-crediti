"""Scheda cliente: ultimi incassi e regolarità (backend/engine/receipts.py)."""
from datetime import date, datetime, timedelta
from types import SimpleNamespace

from backend.database import Customer, Invoice
from backend.engine.receipts import RECEIPTS_FROM, by_day, customer_receipts, paid_day, receipt_rows


def _inv(number, paid_at, residuo, due=None, status="paid", amount_due=0.0):
    return SimpleNamespace(invoice_number=number, paid_at=paid_at, amount_due_at_paid=residuo,
                           due_date=due, status=status, amount_due=amount_due)


def _open(amount_due=100.0):
    return _inv("aperta", None, None, date(2026, 12, 1), status="open", amount_due=amount_due)


def test_paid_day_is_the_italian_day_of_a_utc_timestamp():
    # 23:30 UTC del 30 settembre è già il 1° ottobre in Italia (ora legale).
    assert paid_day(datetime(2026, 9, 30, 23, 30)) == date(2026, 10, 1)
    assert paid_day(None) is None


def test_the_restart_stamp_of_18_august_is_not_a_receipt_day():
    rows = receipt_rows([
        _inv("1/2026", datetime(2026, 8, 18, 13, 53, 6), 500.0, date(2026, 7, 1)),
        _inv("2/2026", datetime(2026, 8, 19, 9, 0), 300.0, date(2026, 7, 1)),
    ])
    assert [r["number"] for r in rows] == ["2/2026"]
    assert rows[0]["paid_on"] == RECEIPTS_FROM


def test_only_paid_invoices_with_a_date_and_a_settled_amount_count():
    rows = receipt_rows([
        _inv("senza-data", None, 100.0),
        _inv("residuo-zero", datetime(2026, 10, 1, 9), 0.0),
        _inv("riaperta", datetime(2026, 10, 1, 9), 100.0, status="open"),
        _inv("annullata", datetime(2026, 10, 1, 9), 100.0, status="void"),
        _inv("buona", datetime(2026, 10, 1, 9), 100.0),
    ])
    assert [r["number"] for r in rows] == ["buona"]


def test_one_receipt_per_day_with_a_delay_weighted_by_amount():
    days = by_day(receipt_rows([
        _inv("10/2026", datetime(2026, 10, 20, 8), 300.0, date(2026, 10, 10)),   # 10 giorni dopo
        _inv("11/2026", datetime(2026, 10, 20, 9), 100.0, date(2026, 9, 10)),    # 40 giorni dopo
        _inv("12/2026", datetime(2026, 11, 5, 9), 50.0, None),                   # scadenza ignota
    ]))
    assert [d["date"] for d in days] == [date(2026, 11, 5), date(2026, 10, 20)]
    assert days[0] == {"date": date(2026, 11, 5), "amount": 50.0, "invoices": ["12/2026"], "delay_days": None}
    assert days[1]["amount"] == 400.0
    assert days[1]["invoices"] == ["10/2026", "11/2026"]
    assert days[1]["delay_days"] == round((10 * 300 + 40 * 100) / 400)   # 18


def test_summary_last_three_rhythm_and_average_delay():
    invoices = [
        _inv("1", datetime(2026, 9, 1, 9), 100.0, date(2026, 8, 2)),     # 30 dopo
        _inv("2", datetime(2026, 10, 1, 9), 100.0, date(2026, 9, 1)),    # 30 dopo
        _inv("3", datetime(2026, 10, 31, 9), 100.0, date(2026, 10, 1)),  # 30 dopo
        _inv("4", datetime(2026, 11, 30, 9), 200.0, date(2026, 11, 30)),  # puntuale
    ]
    r = customer_receipts(invoices, today=date(2026, 12, 24))
    assert [d["date"] for d in r["last"]] == ["2026-11-30", "2026-10-31", "2026-10-01"]
    assert r["year_count"] == 4 and r["year_total"] == 500.0
    assert r["every_days"] == 30                       # 90 giorni fra il primo e l'ultimo, 3 intervalli
    assert r["delay_days"] == round(30 * 300 / 500)    # 18
    assert r["since_last"] == 24 and r["silent"] is False
    assert r["history_from"] == "2026-08-19" and r["first_date"] == "2026-08-19"


def test_silent_never_below_45_days_even_for_a_frequent_payer():
    paid = [_inv(str(k), datetime(2026, 9, d, 9), 100.0, date(2026, 8, 1)) for k, d in enumerate((1, 11, 21))]
    assert customer_receipts(paid + [_open()], today=date(2026, 11, 5))["silent"] is False    # 45 giorni
    assert customer_receipts(paid + [_open()], today=date(2026, 11, 6))["silent"] is True     # 46 giorni


def test_silent_after_twice_the_usual_rhythm():
    # Incassi ogni 30 giorni: silenzio oltre i 60.
    paid = [_inv(str(k), datetime(2026, 9, 1, 9) + timedelta(days=30 * k), 100.0, date(2026, 8, 1)) for k in range(3)]
    last = date(2026, 10, 31)
    assert customer_receipts(paid + [_open()], today=last + timedelta(days=60))["silent"] is False
    assert customer_receipts(paid + [_open()], today=last + timedelta(days=61))["silent"] is True


def test_silent_after_120_days_for_who_has_no_rhythm():
    paid = [_inv("1", datetime(2026, 8, 20, 9), 100.0, date(2026, 8, 1))]
    assert customer_receipts(paid + [_open()], today=date(2026, 12, 18))["silent"] is False   # 120 giorni
    assert customer_receipts(paid + [_open()], today=date(2026, 12, 19))["silent"] is True


def test_who_owes_nothing_is_never_silent():
    paid = [_inv("1", datetime(2026, 8, 20, 9), 100.0, date(2026, 8, 1))]
    r = customer_receipts(paid + [_open(amount_due=0.0)], today=date(2026, 12, 24))
    assert r["since_last"] == 126 and r["silent"] is False


def test_the_average_delay_ignores_invoices_without_a_due_date():
    r = customer_receipts([
        _inv("1", datetime(2026, 10, 31, 9), 100.0, date(2026, 10, 1)),   # 30 giorni dopo
        _inv("2", datetime(2026, 10, 31, 9), 900.0, None),                # scadenza ignota
        _inv("3", datetime(2026, 11, 30, 9), 100.0, date(2026, 11, 30)),  # puntuale
    ], today=date(2026, 12, 24))
    assert r["delay_days"] == 15


def test_a_failure_in_the_block_does_not_break_the_customer_page(test_client, test_db_session, monkeypatch):
    c = Customer(ragione_sociale="Cliente Prova Srl")
    test_db_session.add(c)
    test_db_session.commit()

    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr("backend.engine.receipts.customer_receipts", boom)
    resp = test_client.get(f"/api/customers/{c.id}")
    assert resp.status_code == 200 and resp.json()["receipts"] is None


def test_no_dated_receipts_is_an_empty_summary_not_an_error():
    r = customer_receipts([_inv("vecchia", None, None)], today=date(2026, 12, 24))
    assert r["last"] == [] and r["since_last"] is None and r["year_count"] == 0
    assert r["every_days"] is None and r["delay_days"] is None and r["silent"] is False


def test_after_a_full_year_of_history_the_period_is_the_last_12_months():
    invoices = [
        _inv("vecchia", datetime(2026, 9, 1, 9), 100.0, date(2026, 8, 1)),
        _inv("nuova", datetime(2027, 11, 1, 9), 70.0, date(2027, 10, 1)),
    ]
    r = customer_receipts(invoices, today=date(2027, 12, 1))
    assert r["history_from"] is None
    assert r["year_count"] == 1 and r["year_total"] == 70.0
    assert len(r["last"]) == 2


def test_customer_detail_exposes_the_receipts_block(test_client, test_db_session):
    c = Customer(ragione_sociale="Cliente Prova Srl", partita_iva="01234567890")
    test_db_session.add(c)
    test_db_session.flush()
    test_db_session.add_all([
        Invoice(invoice_number="5/2026", amount=122.0, amount_due=0.0, amount_due_at_paid=122.0,
                due_date=date(2026, 10, 1), paid_at=datetime(2026, 10, 11, 9), status="paid",
                customer_id=c.id, source_platform="fatturapro"),
        Invoice(invoice_number="6/2026", amount=50.0, amount_due=50.0, due_date=date(2026, 12, 1),
                status="open", days_overdue=23, customer_id=c.id, source_platform="fatturapro"),
    ])
    test_db_session.commit()
    body = test_client.get(f"/api/customers/{c.id}").json()
    assert body["receipts"]["last"] == [
        {"date": "2026-10-11", "amount": 122.0, "invoices": ["5/2026"], "delay_days": 10}]

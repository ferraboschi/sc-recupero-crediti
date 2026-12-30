"""Corrispettivi mensili (backend/engine/corrispettivi.py)."""
import io
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook

from backend.database import SyncState
from backend.engine import corrispettivi as corr


def tx(gateway, when, amount, kind="SALE", status="SUCCESS", currency="EUR", test=False):
    return {"gateway": gateway, "kind": kind, "status": status, "test": test, "processedAt": when,
            "amountSet": {"shopMoney": {"amount": str(amount), "currencyCode": currency}}}


def order(name, *txs, tags=(), test=False):
    return {"name": name, "tags": list(tags), "test": test, "transactions": list(txs)}


SP, PP, ST, SA = "shopify_payments", "paypal", "stripe", "Satispay"

# Incassi VERI del negozio dall'11 al 18 marzo 2026 (letti da Shopify il
# 18/12/2026), con i valori che l'amministrazione aveva scritto a mano nel
# foglio «corrispettivi 2026 SC» per gli stessi giorni.
MARCH = [
    order("SC24573", tx(SA, "2026-03-11T19:28:15Z", "59.5")),
    order("SC24574", tx(PP, "2026-03-11T20:37:53Z", "66.0")),
    order("SC24575", tx(PP, "2026-03-11T22:14:22Z", "34.7")),
    order("SC24579", tx(SP, "2026-03-12T09:55:24Z", "44.0")),
    order("SC24581", tx(SP, "2026-03-12T13:58:34Z", "82.4")),
    *[order(f"SUB-ST{i}", tx(ST, "2026-03-13T04:11:30Z", "34.9"), tags=["Subscription"]) for i in range(3)],
    *[order(f"SUB-PP{i}", tx(PP, "2026-03-13T04:11:28Z", "34.9"), tags=["Subscription"]) for i in range(5)],
    *[order(f"SUB-SP{i}", tx(SP, "2026-03-13T04:11:29Z", "34.9"), tags=["Subscription"]) for i in range(8)],
    order("SC24607", tx(PP, "2026-03-13T10:51:16Z", "26.6")),
    order("SC24608", tx(PP, "2026-03-13T13:00:34Z", "32.0")),
    order("SC24609", tx(SP, "2026-03-13T15:30:36Z", "40.1")),
    order("SC24610", tags=["Prepaid", "Subscription"]),
    order("SC24662", tx(PP, "2026-03-13T19:39:45Z", "254.0")),
    order("SC24663", tx(PP, "2026-03-14T10:04:39Z", "100.0")),
    order("SC24664", tx(SP, "2026-03-14T14:27:26Z", "119.0")),
    order("SC24665", tx(SP, "2026-03-13T04:11:52Z", "34.9", status="FAILURE"), tx(SP, "2026-03-14T20:19:59Z", "34.9")),
    order("SC24666", tx(PP, "2026-03-15T14:54:28Z", "100.0")),
    order("SC24667", tx(SP, "2026-03-15T15:47:26Z", "184.0")),
    order("SC24668", tx(SP, "2026-03-15T16:46:46Z", "200.0")),
    order("SC24669", tx(SP, "2026-03-15T18:32:24Z", "48.2")),
    order("SC24673", tx(SP, "2026-03-16T06:17:25Z", "44.0")),
    order("SC24682", tx(PP, "2026-03-16T12:07:22Z", "34.9")),
    order("SC24687", tx(SP, "2026-03-16T14:49:13Z", "119.0")),
    order("SC24689", tx(SP, "2026-03-17T06:49:00Z", "175.5")),
    order("SC24696", tx(SP, "2026-03-17T13:59:11Z", "71.0")),
    order("SC24700", tx(SP, "2026-03-18T11:25:06Z", "115.0")),
    order("SC24703", tx(PP, "2026-03-18T13:47:35Z", "25.0")),
    order("SC24704", tx(PP, "2026-03-18T20:43:07Z", "35.0")),
]
SHEET = {   # giorno: valori scritti a mano nel foglio
    11: {"paypal": 100.7, "satispay": 59.5},
    12: {"shopify": 126.4},
    13: {"paypal": 487.1, "stripe": 104.7, "shopify": 319.3},
    14: {"paypal": 100.0, "shopify": 153.9},
    15: {"paypal": 100.0, "shopify": 432.2},
    16: {"paypal": 34.9, "shopify": 163.0},
    17: {"shopify": 246.5},
    18: {"paypal": 60.0, "shopify": 115.0},
}


def _days(orders, store="sake", year=2026, month=3):
    got = corr.tally_store(orders, store, year, month)
    return {d: {k: float(v) for k, v in vals.items()} for d, vals in got["days"].items()}, got


def test_real_march_days_match_the_hand_written_sheet():
    days, got = _days(MARCH)
    assert days == SHEET and got["review"] == []


def test_b2b_and_b2d_orders_are_excluded_whatever_the_case():
    days, got = _days([
        order("A", tx(SP, "2026-03-05T10:00:00Z", "100"), tags=["b2b"]),
        order("B", tx(PP, "2026-03-05T10:00:00Z", "50"), tags=["Izzo", "B2D"]),
        order("C", tx(SP, "2026-03-05T10:00:00Z", "30"), tags=["B2B-prospect"]),
    ])
    assert days == {5: {"shopify": 30.0}} and got["excluded_tagged"] == 2


def test_refund_is_negative_on_its_own_day_and_capture_counts():
    days, _ = _days([
        order("A", tx(SP, "2026-03-05T10:00:00Z", "198", kind="AUTHORIZATION"), tx(SP, "2026-03-05T10:00:05Z", "198", kind="CAPTURE"),
              tx(SP, "2026-03-07T09:00:00Z", "33.28", kind="REFUND")),
        order("B", tx(SP, "2026-03-07T15:00:00Z", "506.8")),
        order("C", tx(PP, "2026-03-09T15:00:00Z", "40", kind="VOID")),
    ])
    assert days == {5: {"shopify": 198.0}, 7: {"shopify": 473.52}}


def test_the_day_is_the_italian_day_and_other_months_are_left_out():
    days, _ = _days([
        order("A", tx(SP, "2026-02-28T23:30:00Z", "10")),     # 00:30 del 1° marzo in Italia
        order("B", tx(SP, "2026-03-31T22:30:00Z", "20")),     # 00:30 del 1° aprile (ora legale)
        order("C", tx(SP, "2026-03-31T21:30:00Z", "30")),
    ])
    assert days == {1: {"shopify": 10.0}, 31: {"shopify": 30.0}}


def test_gift_cards_are_not_takings_and_unknown_money_goes_to_review_not_to_totals():
    days, got = _days([
        order("A", tx("gift_card", "2026-03-04T19:20:00Z", "60"), tx(PP, "2026-03-04T19:20:01Z", "60")),
        order("B", tx("manual", "2026-03-05T09:36:00Z", "393.02")),
        order("C", tx("bogus_pay", "2026-03-06T09:36:00Z", "12")),
        order("D", tx(SP, "2026-03-06T09:36:00Z", "12", currency="USD")),
        order("E", tx(SP, "2026-03-06T09:36:00Z", "99", test=True)),
        order("F", tx(SP, "2026-03-06T09:36:00Z", "99"), test=True),
    ])
    assert days == {4: {"paypal": 60.0}} and float(got["gift_cards"]) == 60.0
    assert [(r["order"], r["amount"]) for r in got["review"]] == [("B", 393.02), ("C", 12.0), ("D", 12.0)]
    assert "manuale" in got["review"][0]["why"]


def test_too_many_transactions_unreadable_amounts_and_missing_currency_go_to_review():
    many = order("BIG", *[tx(SP, "2026-01-05T10:00:00Z", "1") for _ in range(corr.MAX_TRANSACTIONS)])
    days, got = _days([many, order("NAN", tx(SP, "2026-03-05T10:00:00Z", "NaN")),
                       order("CUR", tx(SP, "2026-03-05T10:00:00Z", "7", currency=None)),
                       order("THIRD", tx(SP, "2026-03-05T10:00:00Z", "0.105"), tx(SP, "2026-03-05T11:00:00Z", "0.21"))])
    assert days == {5: {"shopify": 0.32}}
    assert sorted(r["order"] for r in got["review"]) == ["BIG", "CUR", "NAN"]


def test_reader_counts_an_order_once_even_if_it_comes_back_on_a_later_page():
    from backend.connectors import shopify_transactions as st
    a = {"id": "gid://shopify/Order/1", "name": "A", "transactions": []}
    a2 = dict(a, tags=["aggiornato"])
    b = {"id": "gid://shopify/Order/2", "name": "B", "transactions": []}
    pages = [{"data": {"orders": {"nodes": [a, b], "pageInfo": {"hasNextPage": True, "endCursor": "c1"}}}},
             {"data": {"orders": {"nodes": [a2], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}]
    reader = st.ShopifyTransactionsReader("https://x.example", lambda: "t", "2025-10")
    seen = []
    reader._query = lambda variables: (seen.append(variables), pages[len(seen) - 1])[1]
    got = reader.fetch_orders_updated_since(date(2026, 2, 28))
    assert got == [a2, b] and seen[0]["q"] == "updated_at:>=2026-02-28" and seen[1]["after"] == "c1"
    reader._query = lambda variables: {"data": {"orders": None}}
    with pytest.raises(st.ShopifyReadError):
        reader.fetch_orders_updated_since(date(2026, 2, 28))
    reader.close()


def test_ssa_store_fills_the_ssa_columns_and_stripe_there_is_not_guessed():
    days, got = _days([order("S1", tx(SP, "2026-03-02T10:00:00Z", "1121"), tx(PP, "2026-03-02T11:00:00Z", "590")),
                       order("S2", tx(ST, "2026-03-02T10:00:00Z", "5"))], store="ssa")
    assert days == {2: {"shopify_ssa": 1121.0, "paypal_ssa": 590.0}} and len(got["review"]) == 1


def _report(stores, month="2026-03"):
    return corr.build_report(month, stores, generated_at=datetime(2026, 4, 5, 6, 0, tzinfo=timezone.utc))


def test_report_declares_what_is_missing_and_never_shows_a_zero_for_it():
    rep = _report({"sake": {"orders": MARCH}, "ssa": {"missing": True}})
    status = {c["key"]: c["status"] for c in rep["columns"]}
    assert [c["label"] for c in rep["columns"]] == ["Paypal", "Paypal SSA", "Stripe", "Scalapay SSA", "Satispay", "Satispay SSA",
                                                     "Flatpay", "cassa", "Sumup", "Shopify SSA", "Shopify"]
    assert status == {"paypal": "ok", "stripe": "ok", "satispay": "ok", "shopify": "ok", "paypal_ssa": "missing",
                      "satispay_ssa": "missing", "shopify_ssa": "missing", "sumup": "missing", "flatpay": "missing",
                      "scalapay_ssa": "missing", "cassa": "manual"}
    assert not rep["complete"] and rep["missing"] == ["Paypal SSA", "Scalapay SSA", "Satispay SSA", "Flatpay", "Sumup",
                                                      "Shopify SSA"]
    assert set(rep["totals"]) == {"paypal", "stripe", "satispay", "shopify"} and len(rep["rows"]) == 31
    assert all("sumup" not in r["values"] and "shopify_ssa" not in r["values"] for r in rep["rows"])
    assert rep["rows"][12]["values"] == {"paypal": 487.1, "stripe": 104.7, "satispay": None, "shopify": 319.3}
    assert rep["corr_sake"] == pytest.approx(2603.2) and rep["corr_corsi"] == 0 and rep["total"] == pytest.approx(2603.2)
    assert rep["generated_at"] == "05/04/2026 08:00" and rep["label"] == "marzo 2026"


def test_a_store_that_does_not_answer_is_an_error_not_an_empty_month():
    rep = _report({"sake": {"error": "negozio occupato"}, "ssa": {"orders": []}})
    by = {c["key"]: c for c in rep["columns"]}
    assert by["shopify"]["status"] == "error" and "non letto" in by["shopify"]["detail"]
    assert by["shopify_ssa"]["status"] == "ok" and "shopify" not in rep["totals"]


def test_bad_months_are_refused():
    for bad in ("", "2026-13", "marzo", "2026-3", "1999-01", "2026-03-01"):
        with pytest.raises(corr.BadMonth):
            corr.parse_month(bad)
    assert corr.previous_month(date(2027, 1, 5)) == "2026-12" and corr.previous_month(date(2026, 3, 31)) == "2026-02"


def test_xlsx_has_the_shape_of_the_office_sheet():
    rep = _report({"sake": {"orders": MARCH + [order("M", tx("manual", "2026-03-05T09:00:00Z", "393.02"))]},
                   "ssa": {"orders": [order("S1", tx(SP, "2026-03-02T10:00:00Z", "1121"))]}})
    wb = load_workbook(io.BytesIO(corr.to_xlsx(rep)))
    ws = wb["mar"]
    # La forma è quella del foglio di novembre 2026 dell'amministrazione.
    assert [ws.cell(1, c).value for c in range(2, 14)] == ["Paypal", "Paypal SSA", "Stripe", "Scalapay SSA", "Satispay",
                                                           "Satispay SSA", "Flatpay", "cassa", "Sumup", "Shopify SSA", "Shopify",
                                                           "MAR"]
    assert (ws["O1"].value, ws["P1"].value, ws["R1"].value) == ("corr.sake", "corr.corsi", "note")
    assert ws["N1"].value is None and ws["Q1"].value is None
    assert (ws["A14"].value, ws["B14"].value, ws["D14"].value, ws["L14"].value) == (13, 487.1, 104.7, 319.3)
    assert ws["K3"].value == 1121 and ws["J14"].value is None and ws["F14"].value is None
    assert ws["M14"].value == "=SUM(B14:L14)" and ws["O14"].value == "=B14+D14+F14+H14+I14+J14+L14"
    assert ws["P14"].value == "=C14+E14+G14+K14"
    assert ws["B34"].value == "=SUM(B2:B32)" and ws["P34"].value == "=SUM(P2:P32)" and ws["A32"].value == 31
    assert "INCOMPLETO" in ws["A37"].value and "Sumup" in ws["A37"].value and "Flatpay" in ws["R2"].value
    rv = wb["da verificare"]
    assert [c.value for c in rv[2]][:5] == ["Shopify Sake Company", "M", "05/03/2026", "manual", 393.02]
    assert corr._plain("=1+1") == "'=1+1" and corr._plain("SC24524") == "SC24524"


def test_february_has_its_own_number_of_days():
    rep = _report({"sake": {"orders": []}, "ssa": {"orders": []}}, month="2027-02")
    assert rep["days"] == 28 and len(rep["rows"]) == 28
    ws = load_workbook(io.BytesIO(corr.to_xlsx(rep)))["feb"]
    assert ws["A29"].value == 28 and ws["A30"].value is None and ws["M29"].value == "=SUM(B29:L29)"


# ── Letture e invio ──────────────────────────────────────────────────────

def _cfg(**over):
    base = dict(SHOPIFY_STORE_URL="https://sake.example", SHOPIFY_ACCESS_TOKEN="t", SHOPIFY_CLIENT_ID="", SHOPIFY_CLIENT_SECRET="",
                SHOPIFY_API_VERSION="2025-10", SHOPIFY_SSA_STORE_URL="", SHOPIFY_SSA_ACCESS_TOKEN="", TIMEZONE="Europe/Rome",
                CORRISPETTIVI_EMAIL_ENABLED=True, CORRISPETTIVI_EMAIL_TO="fatture@sakecompany.com", CORRISPETTIVI_EMAIL_DAY=5,
                RESEND_API_KEY="re_test", RESEND_API_URL=None, REMINDER_EMAIL_FROM="Sake Company <fatture@sakecompany.com>")
    base.update(over)
    return SimpleNamespace(**base)


class Reader:
    calls = []

    def __init__(self, url, token, version):
        self.url = url

    def fetch_orders_updated_since(self, since):
        Reader.calls.append((self.url, since))
        return MARCH

    def close(self):
        pass


class Mailer:
    def __init__(self, error=None):
        self.error, self.sent = error, []

    def send(self, **kw):
        if self.error:
            raise self.error
        self.sent.append(kw)
        return "msg-1"

    def close(self):
        pass


def test_load_reads_only_connected_stores_from_the_day_before_the_month():
    Reader.calls = []
    stores = corr.load_stores("2026-03", _cfg(), Reader)
    assert stores["ssa"] == {"missing": True} and stores["sake"]["orders"] is MARCH
    assert Reader.calls == [("https://sake.example", date(2026, 2, 28))]
    both = corr.load_stores("2026-03", _cfg(SHOPIFY_SSA_STORE_URL="https://ssa.example", SHOPIFY_SSA_ACCESS_TOKEN="x"), Reader)
    assert "orders" in both["ssa"]


def test_a_reader_that_fails_becomes_an_error_state():
    class Broken(Reader):
        def fetch_orders_updated_since(self, since):
            raise RuntimeError("token: segreto")
    stores = corr.load_stores("2026-03", _cfg(), Broken)
    assert stores["sake"] == {"error": "lettura non riuscita"}


def test_monthly_email_goes_once_from_day_five_with_the_file(test_db_session):
    mailer = Mailer()
    early = corr.send_monthly(test_db_session, today=date(2026, 4, 4), cfg=_cfg(), mailer=mailer, reader_factory=Reader)
    assert early["skipped"] == "non è ancora il giorno dell'invio" and mailer.sent == []
    out = corr.send_monthly(test_db_session, today=date(2026, 4, 5), cfg=_cfg(), mailer=mailer, reader_factory=Reader)
    assert out["sent"] and out["month"] == "2026-03" and out["to"] == ["fatture@sakecompany.com"]
    [sent] = mailer.sent
    assert sent["to"] == ["fatture@sakecompany.com"] and sent["subject"] == "Corrispettivi marzo 2026 (INCOMPLETO)"
    assert "INCOMPLETO" in sent["text"] and "Sumup" in sent["text"] and sent["idempotency_key"] == "corrispettivi-2026-03"
    [(name, content)] = sent["attachments"]
    assert name == "corrispettivi-2026-03.xlsx" and load_workbook(io.BytesIO(content))["mar"]["L14"].value == 319.3
    again = corr.send_monthly(test_db_session, today=date(2026, 4, 6), cfg=_cfg(), mailer=mailer, reader_factory=Reader)
    assert again["skipped"] == "già inviato" and len(mailer.sent) == 1
    assert test_db_session.query(SyncState).filter_by(key=corr.SENT_KEY).one().result == {"months": ["2026-03"]}


def test_monthly_email_is_off_by_default_and_waits_for_a_store_that_does_not_answer(test_db_session):
    mailer = Mailer()
    off = corr.send_monthly(test_db_session, today=date(2026, 4, 5), cfg=_cfg(CORRISPETTIVI_EMAIL_ENABLED=False), mailer=mailer, reader_factory=Reader)
    assert off["skipped"].startswith("invio automatico spento")

    class Broken(Reader):
        def fetch_orders_updated_since(self, since):
            raise RuntimeError("giù")
    waits = corr.send_monthly(test_db_session, today=date(2026, 4, 5), cfg=_cfg(), mailer=mailer, reader_factory=Broken)
    assert waits["skipped"].startswith("una fonte collegata non ha risposto") and mailer.sent == []
    failed = corr.send_monthly(test_db_session, today=date(2026, 4, 5), cfg=_cfg(), mailer=Mailer(RuntimeError("resend giù")), reader_factory=Reader)
    assert failed == {"sent": False, "month": "2026-03", "skipped": "errore", "to": ["fatture@sakecompany.com"]}
    assert test_db_session.query(SyncState).filter_by(key=corr.SENT_KEY).first() is None
    ok = corr.send_monthly(test_db_session, today=date(2026, 4, 6), cfg=_cfg(), mailer=mailer, reader_factory=Reader)
    assert ok["sent"] and len(mailer.sent) == 1


def test_api_report_export_and_status(test_client, monkeypatch):
    monkeypatch.setattr(corr, "load_stores", lambda month, cfg=None, reader_factory=None: {"sake": {"orders": MARCH}, "ssa": {"missing": True}})
    rep = test_client.get("/api/corrispettivi", params={"month": "2026-03"})
    assert rep.status_code == 200 and rep.json()["totals"]["stripe"] == pytest.approx(104.7)
    assert test_client.get("/api/corrispettivi", params={"month": "boh"}).status_code == 400
    xl = test_client.get("/api/corrispettivi/export", params={"month": "2026-03"})
    assert xl.status_code == 200 and 'filename="corrispettivi-2026-03.xlsx"' in xl.headers["content-disposition"]
    assert load_workbook(io.BytesIO(xl.content))["mar"]["B14"].value == 487.1
    st = test_client.get("/api/corrispettivi/status").json()
    assert set(st["stores"]) == {"sake", "ssa"} and st["email"]["day"] == 5 and len(st["default_month"]) == 7


def test_scheduler_job_never_raises(monkeypatch):
    from backend import scheduler as sched
    monkeypatch.setattr("backend.database.get_session_direct", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr("backend.engine.corrispettivi.send_monthly", lambda session, **kw: (_ for _ in ()).throw(RuntimeError("x")))
    assert sched.run_corrispettivi_job() == {"error": "RuntimeError"}


def test_ssa_store_can_use_a_dev_dashboard_app_and_never_leaks_the_secret():
    from backend.connectors import shopify_app_token as tok
    tok._cache.clear()
    calls = []

    class Resp:
        def __init__(self, status, body):
            self.status_code, self._body = status, body

        def json(self):
            return self._body

    def post(url, json, timeout):
        calls.append((url, json))
        return Resp(200, {"access_token": "tok-1", "expires_in": 1000})

    clock = [0.0]
    args = ("https://ssa.example/", "id", "segreto-xyz")
    assert tok.app_token(*args, post=post, now=lambda: clock[0]) == "tok-1"
    assert tok.app_token(*args, post=post, now=lambda: clock[0]) == "tok-1" and len(calls) == 1
    assert calls[0][0] == "https://ssa.example/admin/oauth/access_token" and calls[0][1]["grant_type"] == "client_credentials"
    clock[0] = 800.0                                   # dentro il margine: si rinnova
    tok.app_token(*args, post=post, now=lambda: clock[0])
    assert len(calls) == 2
    tok._cache.clear()
    for bad in (lambda *a, **k: Resp(401, {}), lambda *a, **k: Resp(200, {"nope": 1}),
                lambda *a, **k: (_ for _ in ()).throw(RuntimeError("segreto-xyz"))):
        with pytest.raises(tok.AppTokenError) as e:
            tok.app_token(*args, post=bad)
        assert "segreto-xyz" not in str(e.value)

    cfg = _cfg(SHOPIFY_SSA_STORE_URL="https://ssa.example", SHOPIFY_SSA_CLIENT_ID="id", SHOPIFY_SSA_CLIENT_SECRET="s")
    assert corr._store_settings(cfg)["ssa"]["url"] == "https://ssa.example"
    assert corr._store_settings(_cfg(SHOPIFY_SSA_STORE_URL="https://ssa.example", SHOPIFY_SSA_CLIENT_ID="id"))["ssa"] is None


def test_a_refused_expiring_token_is_forgotten_and_the_read_retried_once():
    from backend.connectors.shopify_transactions import ShopifyReadError
    seen = {"reads": 0, "forgot": 0}

    class Flaky:
        def __init__(self, url, token, version):
            pass

        def fetch_orders_updated_since(self, since):
            seen["reads"] += 1
            if seen["reads"] == 1:
                raise ShopifyReadError("richiesta non riuscita (HTTPStatusError)")
            return []

        def close(self):
            pass

    settings = {"sake": None, "ssa": {"url": "u", "token": lambda: "t", "invalidate": lambda: seen.__setitem__("forgot", seen["forgot"] + 1)}}
    import pytest as _p
    mp = _p.MonkeyPatch()
    mp.setattr(corr, "_store_settings", lambda cfg: settings)
    try:
        out = corr.load_stores("2026-03", _cfg(), Flaky)
    finally:
        mp.undo()
    assert out["ssa"] == {"orders": []} and seen == {"reads": 2, "forgot": 1} and out["sake"] == {"missing": True}


def test_scalapay_on_the_courses_shop_has_its_own_column_and_november_2026_adds_up():
    # Novembre 2026, negozio SSA: i quattro incassi Scalapay letti dal vivo il
    # 18/12/2026; nel foglio dell'amministrazione «Scalapay SSA» = 1.611,00
    # (490 il 5, 531 il 9, 590 il 10).
    ssa = [order("SSA3547", tx("Scalapay", "2026-11-05T10:00:00Z", "490")),
           order("SSA3550", tx("Scalapay", "2026-11-09T10:00:00Z", "531")),
           order("SSA3552", tx("Scalapay", "2026-11-10T10:00:00Z", "295")),
           order("SSA3555", tx("Scalapay", "2026-11-10T11:00:00Z", "295"))]
    rep = _report({"sake": {"orders": [order("X", tx("Scalapay", "2026-11-06T10:00:00Z", "10"))]}, "ssa": {"orders": ssa}},
                  month="2026-11")
    assert rep["totals"]["scalapay_ssa"] == 1611.0 and rep["corr_corsi"] == 1611.0 and rep["corr_sake"] == 0
    assert [(r["day"], r["values"]["scalapay_ssa"]) for r in rep["rows"] if r["values"]["scalapay_ssa"]] == [(5, 490.0), (9, 531.0), (10, 590.0)]
    # Sul negozio del sake il foglio non ha una colonna Scalapay: resta da verificare.
    assert [r["order"] for r in rep["review"]] == ["X"]


def test_cash_is_a_hand_filled_column_that_never_makes_the_sheet_incomplete():
    rep = _report({"sake": {"orders": MARCH + [order("C", tx("Cash on Delivery (COD)", "2026-03-05T09:00:00Z", "20"))]},
                   "ssa": {"orders": []}})
    cassa = next(c for c in rep["columns"] if c["key"] == "cassa")
    assert cassa["status"] == "manual" and "cassa" not in rep["missing"] and "cassa" not in rep["totals"]
    assert all("cassa" not in r["values"] for r in rep["rows"])
    assert [(r["order"], "cassa" in r["why"]) for r in rep["review"]] == [("C", True)]
    # Con tutte le altre fonti lette il prospetto è completo, e la cassa resta dichiarata.
    for c in rep["columns"]:
        if c["status"] not in ("ok", "manual"):
            c["status"] = "ok"
    rep["complete"], rep["missing"] = True, []
    mail = corr.compose_email(rep)
    assert "INCOMPLETO" not in mail["subject"] and "cassa: contanti" in mail["text"]
    ws = load_workbook(io.BytesIO(corr.to_xlsx(rep)))["mar"]
    assert "collegate" in ws["A37"].value and ws["I14"].value is None and "cassa" in ws["R2"].value


def test_the_send_does_not_catch_up_a_past_month_when_switched_on_late(test_db_session):
    """Acceso il 18: il mese prima NON parte il 19. Vale il 5 e i giorni subito dopo."""
    from backend.engine import corrispettivi as corr

    class Never:
        def __init__(self, *a, **k):
            raise AssertionError("non si deve leggere nulla")

    class M:
        sent = []

        def send(self, **kw):
            self.sent.append(kw)
            return {"id": "x"}

    cfg = SimpleNamespace(CORRISPETTIVI_EMAIL_ENABLED=True, CORRISPETTIVI_EMAIL_DAY=5, CORRISPETTIVI_EMAIL_TO="a@example.com",
                          CORRISPETTIVI_ALERT_TO="b@example.com", RESEND_API_KEY="k", REMINDER_FROM="x@example.com")
    for day in (13, 19, 28):
        out = corr.send_monthly(test_db_session, today=date(2026, 12, day), cfg=cfg, mailer=M(), reader_factory=Never)
        assert not out["sent"] and "finestra" in out["skipped"]
        chk = corr.check_sources(test_db_session, today=date(2026, 12, day), cfg=cfg, mailer=M())
        assert not chk["alerted"] and chk["skipped"] == "finestra dell'invio chiusa"
    assert not M.sent
    assert not corr.send_window_closed(date(2026, 12, 12), cfg) and not corr.send_window_closed(date(2026, 12, 5), cfg)


def test_a_month_older_than_the_ssa_window_is_declared_not_shown_as_zero():
    class Reader:
        def __init__(self, *a):
            pass

        def fetch_orders_updated_since(self, since):
            return []

        def close(self):
            pass

    cfg = _cfg(SHOPIFY_SSA_STORE_URL="https://ssa.example", SHOPIFY_SSA_ACCESS_TOKEN="x", SHOPIFY_SSA_HISTORY_DAYS=60)
    old = corr.load_stores("2026-10", cfg, Reader, today=date(2026, 12, 18))
    assert "ultimi 60 giorni" in old["ssa"]["error"] and old["sake"] == {"orders": []}
    rep = corr.build_report("2026-10", old)
    col = next(c for c in rep["columns"] if c["key"] == "shopify_ssa")
    assert col["status"] == "error" and "shopify_ssa" not in rep["totals"] and not rep["complete"]
    # Il mese precedente, al giro del 5 e fino a fine finestra, si legge sempre.
    assert corr.load_stores("2026-11", cfg, Reader, today=date(2026, 12, 18))["ssa"] == {"orders": []}
    assert corr.load_stores("2026-12", cfg, Reader, today=date(2027, 1, 12))["ssa"] == {"orders": []}


def _waiting(name, created, owed, status="PENDING", tags=(), cancelled=None):
    return {**order(name, tags=tags), "createdAt": created, "cancelledAt": cancelled, "displayFinancialStatus": status,
            "totalOutstandingSet": {"shopMoney": {"amount": str(owed), "currencyCode": "EUR"}}}


def test_unpaid_course_orders_are_listed_apart_and_never_counted():
    orders = [
        _waiting("SSA9001", "2026-12-23T09:43:50Z", "150.0"),
        _waiting("SSA9002", "2026-11-30T22:30:00Z", "150.0"),                 # creato a novembre (ora italiana)
        _waiting("SSA9003", "2026-11-30T23:30:00Z", "90.0"),                  # 1 dicembre in Italia
        _waiting("SSA9004", "2026-12-10T10:00:00Z", "300.0", tags=["B2B"]),   # vendita con fattura
        _waiting("SSA9005", "2026-12-11T10:00:00Z", "300.0", cancelled="2026-12-12T10:00:00Z"),
        _waiting("SSA9006", "2026-12-12T10:00:00Z", "0.0", status="PAID"),
        order("SSA9007", tx(PP, "2026-12-26T09:50:03Z", "590.0")),            # ordine letto senza i campi nuovi
    ]
    got = corr.tally_store(orders, "ssa", 2026, 12)
    assert [(p["order"], p["day"], p["amount"]) for p in got["pending"]] == [
        ("SSA9003", "2026-12-01", 90.0), ("SSA9001", "2026-12-23", 150.0)]
    assert got["days"] == {26: {"paypal_ssa": corr.Decimal("590.00")}}
    # Sul negozio del sake gli ordini in attesa sono vendite con fattura: non si elencano.
    assert corr.tally_store(orders, "sake", 2026, 12)["pending"] == []
    report = corr.build_report("2026-12", {"ssa": {"orders": orders}, "sake": {"orders": []}})
    assert [p["order"] for p in report["pending"]] == ["SSA9003", "SSA9001"]
    assert report["corr_corsi"] == 590.0 and report["info"] == []
    # Il file e l'email dell'amministrazione non cambiano: l'elenco è solo a video.
    assert "SSA9001" not in corr.compose_email(report)["text"]


def test_the_reader_asks_for_what_the_waiting_list_needs():
    from backend.connectors import shopify_transactions as st
    for field in ("createdAt", "cancelledAt", "displayFinancialStatus", "totalOutstandingSet"):
        assert field in st.QUERY

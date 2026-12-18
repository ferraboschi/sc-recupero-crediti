"""Colonna Flatpay letta dal portale (senza file) e avviso del giorno 2."""
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from backend.connectors.flatpay_portal import FlatpayPortalReader, FlatpayReadError
from backend.engine import corrispettivi as corr
from tests.test_corrispettivi import Mailer, _cfg

TERMINALS = ["1854407205", "1854407206"]


def sale(ident, ts, cents, terminal="1854407206", **extra):
    base = {"id": ident, "timestamp": ts, "saleType": "SALE", "status": "SETTLED", "successful": True,
            "terminalInfo": {"terminalId": terminal}, "transactionAmount": {"currency": "EUR", "value": cents}}
    base.update(extra)
    return base


# Novembre 2026 letto dal vivo il 18/12/2026: nove righe, otto vendite, 410,20 €
# (nel foglio dell'amministrazione: 25 il 6, 49 il 10, 215 l'11, 99,20 il 16, 22 il 30).
NOVEMBER = [
    sale("a", "2026-11-30T12:45:00Z", 2200), sale("b", "2026-11-16T12:25:00Z", 9920),
    sale("c", "2026-11-16T12:24:00Z", 9920, status="AUTH", successful=False),
    sale("d", "2026-11-11T15:55:00Z", 3500), sale("e", "2026-11-11T14:50:00Z", 2000), sale("f", "2026-11-11T14:49:00Z", 16000),
    sale("g", "2026-11-10T16:12:00Z", 2400, "1854407205"), sale("h", "2026-11-10T16:10:00Z", 2500, "1854407205"),
    sale("i", "2026-11-06T16:36:00Z", 2500, "1854407205"),
]


class Resp:
    def __init__(self, status_code=200, data=None):
        self.status_code, self._data = status_code, data

    def json(self):
        if self._data is None:
            raise ValueError("no json")
        return self._data


def test_november_2026_adds_up_to_the_office_sheet():
    got = corr.tally_flatpay(NOVEMBER, 2026, 11, TERMINALS)
    assert got["days"] == {"30": "22.00", "16": "99.20", "11": "215.00", "10": "49.00", "6": "25.00"}
    assert (got["counted"], got["refused"], got["review"], got["source"]) == (8, 1, [], "api")
    rep = corr.build_report("2026-11", {"sake": {"orders": []}, "ssa": {"orders": []}}, uploads={"flatpay": got},
                            generated_at=datetime(2026, 12, 5, tzinfo=timezone.utc))
    col = next(c for c in rep["columns"] if c["key"] == "flatpay")
    assert rep["totals"]["flatpay"] == 410.2 and col["status"] == "ok" and "portale" in col["detail"]


def test_anything_doubtful_stays_out_of_the_total():
    items = [
        sale("ok", "2026-11-05T10:00:00Z", 1000),
        sale("ref", "2026-11-05T10:00:00Z", 1000, saleType="REFUND"),
        sale("auth", "2026-11-05T10:00:00Z", 1000, status="AUTH"),
        sale("term", "2026-11-05T10:00:00Z", 1000, "1854407202"),             # terminale di un'altra azienda
        sale("gbp", "2026-11-05T10:00:00Z", 1000, transactionAmount={"currency": "GBP", "value": 1000}),
        sale("flt", "2026-11-05T10:00:00Z", 10.5), sale("nodate", "boh", 1000), sale("noflag", "2026-11-05T10:00:00Z", 1000, successful=None),
        sale("dec", "2026-11-30T23:30:00Z", 1000),                               # 1 dicembre in Italia
        sale("oct", "2026-10-31T23:30:00Z", 700),                                # 1 novembre in Italia
    ]
    got = corr.tally_flatpay(items, 2026, 11, TERMINALS)
    assert got["days"] == {"5": "10.00", "1": "7.00"} and got["counted"] == 2 and len(got["review"]) == 7


def test_reader_logs_in_then_follows_the_cursor():
    seen = []

    def post(url, params=None, json=None, timeout=None):
        assert url.endswith("/open/user/v1/auth") and json == {"username": "u", "password": "p"}
        return Resp(data={"accessToken": "tok"})

    def get(url, params=None, headers=None, timeout=None):
        seen.append(dict(params))
        assert headers == {"Authorization": "Bearer tok"} and url.endswith("/portal/transactions")
        if "cursor" not in params:
            return Resp(data={"data": [{"id": "a"}, {"id": "b"}], "meta": {"hasMore": True, "nextCursor": "c2"}})
        return Resp(data={"data": [{"id": "b"}, {"id": "c"}], "meta": {"hasMore": False, "nextCursor": None}})

    got = FlatpayPortalReader("u", "p", "72617", post=post, get=get).fetch(
        datetime(2026, 10, 31, tzinfo=timezone.utc), datetime(2026, 12, 2, tzinfo=timezone.utc))
    assert [i["id"] for i in got] == ["a", "b", "c"]
    assert seen[0] == {"customerId": "72617", "fromDate": "2026-10-31T00:00:00.000Z", "toDate": "2026-12-02T00:00:00.000Z"}
    assert seen[1]["cursor"] == "c2"


@pytest.mark.parametrize("login, page, text", [
    (Resp(401, {"message": "2FA_REQUIRED_MAIL_SENT", "mfaToken": "x"}), None, "codice di verifica"),
    (Resp(401, {"message": "BAD"}), None, "rifiutato (HTTP 401)"),
    (Resp(200, {}), None, "non leggibile"),
    (Resp(200, {"accessToken": "t"}), Resp(500, {}), "HTTP 500"),
    (Resp(200, {"accessToken": "t"}), Resp(200, {"data": []}), "non leggibile"),
    (Resp(200, {"accessToken": "t"}), Resp(200, {"data": [{"id": "a"}], "meta": {"hasMore": True, "nextCursor": None}}), "paginazione"),
])
def test_reader_errors_are_declared_and_never_carry_secrets(login, page, text):
    reader = FlatpayPortalReader("user@example.com", "secret-pass", "1", post=lambda *a, **k: login, get=lambda *a, **k: page)
    with pytest.raises(FlatpayReadError) as e:
        reader.fetch(datetime(2026, 11, 1, tzinfo=timezone.utc), datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert text in str(e.value) and "secret-pass" not in str(e.value)


class Fine:
    def __init__(self, user, password, customer):
        assert customer == "72617"

    def fetch(self, start, end):
        return NOVEMBER


class Broken:
    def __init__(self, *a):
        pass

    def fetch(self, start, end):
        raise FlatpayReadError("accesso a Flatpay rifiutato (HTTP 401)")


class Empty:
    def __init__(self, *a):
        pass

    def fetch_orders_updated_since(self, since):
        return []

    def close(self):
        pass


def _auto_cfg(**over):
    return _cfg(FLATPAY_USERNAME="u", FLATPAY_PASSWORD="p", FLATPAY_CUSTOMER_ID="72617", FLATPAY_TERMINALS=TERMINALS, **over)


def test_generate_prefers_the_portal_and_falls_back_to_the_uploaded_file():
    corr._flatpay_pause.update(until=0.0, error=None, user=None)
    assert corr.load_flatpay("2026-11", SimpleNamespace()) is None
    upload = {"days": {"6": "1.00"}, "counted": 1, "uploaded_at": "2026-12-02T09:00:00", "review": [], "notes": []}
    live = corr.generate("2026-11", _auto_cfg(), Empty, uploads={"flatpay": upload}, flatpay_factory=Fine)
    assert live["totals"]["flatpay"] == 410.2 and any("file caricato a mano non è usato" in i for i in live["info"])
    fallback = corr.generate("2026-11", _auto_cfg(), Empty, uploads={"flatpay": upload}, flatpay_factory=Broken)
    col = next(c for c in fallback["columns"] if c["key"] == "flatpay")
    assert fallback["totals"]["flatpay"] == 1.0 and col["status"] == "ok" and any("usato il file" in i for i in fallback["info"])
    nothing = corr.generate("2026-11", _auto_cfg(), Empty, flatpay_factory=Broken)
    col = next(c for c in nothing["columns"] if c["key"] == "flatpay")
    assert col["status"] == "error" and "flatpay" not in nothing["totals"] and "Flatpay" in nothing["missing"]


def _problem_report():
    return corr.build_report("2026-11", {"sake": {"orders": []}, "ssa": {"orders": []}}, sumup={"items": []},
                             flatpay_error="accesso a Flatpay rifiutato (HTTP 401)")


def test_alert_goes_once_per_cause_only_to_the_alert_address(test_db_session):
    mailer = Mailer()
    to = dict(CORRISPETTIVI_ALERT_TO="owner@example.com")
    early = corr.check_sources(test_db_session, today=date(2026, 12, 1), cfg=_cfg(**to), mailer=mailer, report=_problem_report())
    off = corr.check_sources(test_db_session, today=date(2026, 12, 2), cfg=_cfg(CORRISPETTIVI_EMAIL_ENABLED=False, **to),
                             mailer=mailer, report=_problem_report())
    # Senza un indirizzo per l'avviso non parte nulla: mai ai destinatari del prospetto.
    nobody = corr.check_sources(test_db_session, today=date(2026, 12, 2), cfg=_cfg(), mailer=mailer, report=_problem_report())
    assert early["skipped"] and off["skipped"] and nobody["skipped"] == "destinatario o chiave email mancanti" and not mailer.sent
    fine = corr.build_report("2026-11", {"sake": {"orders": []}, "ssa": {"orders": []}}, sumup={"items": []},
                             uploads={"flatpay": corr.tally_flatpay(NOVEMBER, 2026, 11, TERMINALS)})
    ok = corr.check_sources(test_db_session, today=date(2026, 12, 2), cfg=_cfg(**to), mailer=mailer, report=fine)
    assert ok["skipped"] == "tutte le fonti lette" and not mailer.sent and ok["report"] is fine
    out = corr.check_sources(test_db_session, today=date(2026, 12, 3), cfg=_cfg(**to), mailer=mailer, report=_problem_report())
    assert out["alerted"] and out["problems"] == ["Flatpay"] and len(mailer.sent) == 1
    mail = mailer.sent[0]
    assert mail["to"] == ["owner@example.com"] and "fonti da sistemare" in mail["subject"]
    assert "Flatpay: Flatpay non letto: accesso a Flatpay rifiutato (HTTP 401)" in mail["text"] and "cassa" not in mail["text"]
    again = corr.check_sources(test_db_session, today=date(2026, 12, 4), cfg=_cfg(**to), mailer=mailer, report=_problem_report())
    assert again["skipped"] == "già avvisato" and len(mailer.sent) == 1
    # Una causa nuova nello stesso mese (SumUp si rompe dopo) fa partire un altro avviso.
    worse = corr.build_report("2026-11", {"sake": {"orders": []}, "ssa": {"orders": []}}, sumup={"error": "chiave rifiutata"},
                              flatpay_error="accesso a Flatpay rifiutato (HTTP 401)")
    more = corr.check_sources(test_db_session, today=date(2026, 12, 6), cfg=_cfg(**to), mailer=mailer, report=worse)
    assert more["alerted"] and len(mailer.sent) == 2 and "Sumup" in mailer.sent[1]["text"]
    assert mailer.sent[0]["idempotency_key"] != mailer.sent[1]["idempotency_key"]
    broken = corr.check_sources(test_db_session, today=date(2027, 1, 2), cfg=_cfg(**to), mailer=Mailer(RuntimeError("giù")),
                                report=corr.build_report("2026-12", {"sake": {"orders": []}, "ssa": {"orders": []}}))
    assert broken["skipped"] == "errore" and not broken["alerted"]


def test_an_empty_or_unreadable_portal_read_is_never_a_silent_zero():
    empty = corr.tally_flatpay([], 2026, 11, TERMINALS)
    assert empty["notes"] == ["nessuna vendita nel mese sul portale"] and "error" not in empty
    junk = corr.tally_flatpay([sale("x", "2026-11-05T10:00:00Z", "12"), sale("y", "boh", 100)], 2026, 11, TERMINALS)
    assert junk["error"] and junk["counted"] == 0

    class Junk:
        def __init__(self, *a):
            pass

        def fetch(self, start, end):
            return [sale("x", "2026-11-05T10:00:00Z", "12")]

    corr._flatpay_pause.update(until=0.0, error=None, user=None)
    rep = corr.generate("2026-11", _auto_cfg(), Empty, flatpay_factory=Junk)
    col = next(c for c in rep["columns"] if c["key"] == "flatpay")
    assert col["status"] == "error" and "flatpay" not in rep["totals"]


def test_a_refused_login_is_not_retried_at_every_page_view():
    corr._flatpay_pause.update(until=0.0, error=None, user=None)
    tries = []

    class Refused:
        def __init__(self, *a):
            tries.append(1)

        def fetch(self, start, end):
            raise FlatpayReadError("Flatpay chiede un codice di verifica via email: accesso automatico non possibile")

    clock = [1000.0]
    first = corr.load_flatpay("2026-11", _auto_cfg(), Refused, now=lambda: clock[0])
    second = corr.load_flatpay("2026-11", _auto_cfg(), Refused, now=lambda: clock[0])
    assert "verifica" in first["error"] and "si riprova tra qualche ora" in second["error"] and len(tries) == 1
    clock[0] += corr.FLATPAY_PAUSE_SECONDS + 1
    corr.load_flatpay("2026-11", _auto_cfg(), Refused, now=lambda: clock[0])
    assert len(tries) == 2
    clock[0] += corr.FLATPAY_PAUSE_SECONDS + 1
    assert corr.load_flatpay("2026-11", _auto_cfg(), Fine, now=lambda: clock[0])["counted"] == 8
    corr._flatpay_pause.update(until=0.0, error=None, user=None)


def test_the_morning_run_reads_the_sources_once(test_db_session):
    rep = corr.build_report("2026-11", {"sake": {"orders": []}, "ssa": {"orders": []}}, sumup={"items": []},
                            uploads={"flatpay": corr.tally_flatpay(NOVEMBER, 2026, 11, TERMINALS)})

    class Never:
        def __init__(self, *a):
            raise AssertionError("non si deve rileggere")

    mailer = Mailer()
    out = corr.send_monthly(test_db_session, today=date(2026, 12, 5), cfg=_cfg(), mailer=mailer, reader_factory=Never, report=rep)
    assert out["sent"] and mailer.sent[0]["subject"] == "Corrispettivi novembre 2026"

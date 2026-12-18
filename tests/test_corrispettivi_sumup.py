"""Colonna Sumup dei corrispettivi: lettura dall'API e conteggio."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from backend.connectors.sumup_transactions import SumupReadError, SumupReader
from backend.engine import corrispettivi as corr


def item(code, ts, amount, status="SUCCESSFUL", kind="PAYMENT", **extra):
    return {"id": f"id-{code}", "transaction_code": code, "timestamp": ts, "amount": amount, "currency": "EUR",
            "status": status, "type": kind, "payment_type": "POS", **extra}


class Resp:
    def __init__(self, status_code=200, data=None):
        self.status_code, self._data = status_code, data

    def json(self):
        if self._data is None:
            raise ValueError("no json")
        return self._data


def test_counts_only_successful_never_refunded_payments_on_the_italian_day():
    items = [
        item("A", "2026-11-04T10:00:00.000Z", 114.0),
        item("B", "2026-11-30T23:30:00.000Z", 50.0),                    # 1 dicembre in Italia: fuori
        item("C", "2026-10-31T23:30:00.000Z", 20.10),                   # 1 novembre in Italia: dentro
        item("D", "2026-11-05T10:00:00Z", 30.0, status="FAILED"),
        item("E", "2026-11-06T10:00:00Z", 40.0, status="REFUNDED", refunded_amount=40.0),
        item("F", "2026-11-07T10:00:00Z", 40.0, kind="REFUND"),
        item("G", "2026-11-08T10:00:00Z", 15.0, status="PENDING"),
        item("H", "2026-11-09T10:00:00Z", 25.0, payment_type="CASH"),
        item("I", "2026-11-10T10:00:00Z", 25.0, currency="GBP"),
        item("L", "2026-11-11T10:00:00Z", 60.0, refunded_amount=10.0),
        item("M", "boh", 5.0),
    ]
    got = corr.tally_sumup(items, 2026, 11)
    assert {d: float(v) for d, v in got["days"].items()} == {4: 114.0, 1: 20.1} and got["counted"] == 2
    assert [r["order"] for r in got["review"]] == ["M", "E", "F", "G", "H", "I", "L"]
    assert all(r["store"] == "SumUp" for r in got["review"]) and "cassa" in got["review"][4]["why"]


def test_report_fills_the_sumup_column_or_says_why_not():
    when = datetime(2026, 12, 5, 6, 0, tzinfo=timezone.utc)
    ok = corr.build_report("2026-11", {"sake": {"orders": []}, "ssa": {"orders": []}}, generated_at=when,
                           sumup={"items": [item("A", "2026-11-04T10:00:00Z", 114.0)]})
    col = next(c for c in ok["columns"] if c["key"] == "sumup")
    assert col["status"] == "ok" and ok["totals"]["sumup"] == 114.0 and ok["corr_sake"] == 114.0
    assert ok["rows"][3]["values"]["sumup"] == 114.0 and "Sumup" not in ok["missing"]
    bad = corr.build_report("2026-11", {"sake": {"orders": []}, "ssa": {"orders": []}}, generated_at=when,
                            sumup={"error": "chiave SumUp rifiutata (HTTP 401)"})
    col = next(c for c in bad["columns"] if c["key"] == "sumup")
    assert col["status"] == "error" and "sumup" not in bad["totals"] and "Sumup" in bad["missing"]
    off = corr.build_report("2026-11", {"sake": {"orders": []}, "ssa": {"orders": []}}, generated_at=when)
    assert next(c for c in off["columns"] if c["key"] == "sumup")["status"] == "missing"


def test_reader_finds_the_merchant_and_follows_the_pages_without_duplicates():
    calls = []

    def get(url, params=None, headers=None, timeout=None):
        calls.append((url, list(params)))
        assert headers == {"Authorization": "Bearer k"}
        if url.endswith("/v0.1/memberships"):
            return Resp(data={"items": [{"type": "organization", "resource_id": "ORG"},
                                        {"type": "merchant", "resource_id": "MCODE1"}], "total_count": 2})
        assert url == "https://api.sumup.com/v2.1/merchants/MCODE1/transactions/history"
        if not any(k == "oldest_ref" for k, _ in params):
            return Resp(data={"items": [item("A", "2026-11-04T10:00:00Z", 1), item("B", "2026-11-05T10:00:00Z", 2)],
                              "links": [{"rel": "next", "href": "limit=100&oldest_ref=id-B&order=ascending"}]})
        return Resp(data={"items": [item("B", "2026-11-05T10:00:00Z", 2), item("C", "2026-11-06T10:00:00Z", 3)], "links": []})

    start, end = datetime(2026, 10, 31, tzinfo=timezone.utc), datetime(2026, 12, 2, tzinfo=timezone.utc)
    got = SumupReader("k", get=get).fetch(start, end)
    assert [i["transaction_code"] for i in got] == ["A", "B", "C"]
    first, second = calls[1][1], calls[2][1]
    assert ("oldest_time", start.isoformat()) in first and ("newest_time", end.isoformat()) in first
    assert ("oldest_ref", "id-B") in second and ("newest_time", end.isoformat()) in second
    # Con il codice impostato non si chiede l'elenco dei conti.
    calls.clear()
    SumupReader("k", "MCODE1", get=get).fetch(start, end)
    assert all("memberships" not in url for url, _ in calls)


@pytest.mark.parametrize("resp, text", [
    (Resp(401, {}), "rifiutata"), (Resp(500, {}), "HTTP 500"), (Resp(200, None), "non leggibile"),
    (Resp(200, {"items": "x"}), "non leggibile"),
])
def test_reader_errors_are_codes_only(resp, text):
    with pytest.raises(SumupReadError) as e:
        SumupReader("secret-key", "M1", get=lambda *a, **k: resp).fetch(datetime(2026, 11, 1, tzinfo=timezone.utc),
                                                                         datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert text in str(e.value) and "secret-key" not in str(e.value)


def test_more_than_one_merchant_is_never_guessed():
    two = Resp(data={"items": [{"type": "merchant", "resource_id": "M1"}, {"type": "merchant", "resource_id": "M2"}],
                     "total_count": 2})
    with pytest.raises(SumupReadError) as e:
        SumupReader("k", get=lambda *a, **k: two).merchant_code()
    assert "SUMUP_MERCHANT_CODE" in str(e.value)


def test_load_sumup_is_none_without_a_key_and_an_error_when_it_breaks():
    assert corr.load_sumup("2026-11", SimpleNamespace()) is None

    class Broken:
        def __init__(self, *a):
            pass

        def fetch(self, start, end):
            raise SumupReadError("chiave SumUp rifiutata (HTTP 401)")

    class Fine:
        def __init__(self, key, code):
            self.args = (key, code)

        def fetch(self, start, end):
            assert (start.isoformat(), end.isoformat()) == ("2026-11-30T00:00:00+00:00", "2027-01-02T00:00:00+00:00")
            return [item("A", "2026-12-04T10:00:00Z", 1)]

    cfg = SimpleNamespace(SUMUP_API_KEY="k", SUMUP_MERCHANT_CODE="")
    assert corr.load_sumup("2026-11", cfg, Broken) == {"error": "chiave SumUp rifiutata (HTTP 401)"}
    assert len(corr.load_sumup("2026-12", cfg, Fine)["items"]) == 1


def test_an_unreadable_refund_field_is_never_counted():
    items = [item("A", "2026-11-04T10:00:00Z", 10.0, refunded_amount="abc"),
             item("B", "2026-11-04T10:00:00Z", 10.0, refunded_amount="NaN"),
             item("C", "2026-11-04T10:00:00Z", 10.0, refunded_amount="0.0"),
             item("D", "2026-11-04T10:00:00Z", 10.0, refunded_amount=None)]
    got = corr.tally_sumup(items, 2026, 11)
    assert float(got["days"][4]) == 20.0 and [r["order"] for r in got["review"]] == ["A", "B"]


def test_a_next_link_that_brings_nothing_new_stops_at_once():
    calls = []

    def get(url, params=None, headers=None, timeout=None):
        calls.append(1)
        return Resp(data={"items": [item("A", "2026-11-04T10:00:00Z", 1)],
                          "links": [{"rel": "next", "href": "limit=100&oldest_ref=id-A&order=ascending"}]})

    with pytest.raises(SumupReadError) as e:
        SumupReader("k", "M1", get=get).fetch(datetime(2026, 11, 1, tzinfo=timezone.utc), datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert "paginazione" in str(e.value) and len(calls) == 2

    def path_only(url, params=None, headers=None, timeout=None):
        return Resp(data={"items": [item("A", "2026-11-04T10:00:00Z", 1)], "links": [{"rel": "next", "href": "/v2.1/x/history"}]})

    with pytest.raises(SumupReadError):
        SumupReader("k", "M1", get=path_only).fetch(datetime(2026, 11, 1, tzinfo=timezone.utc), datetime(2026, 12, 1, tzinfo=timezone.utc))

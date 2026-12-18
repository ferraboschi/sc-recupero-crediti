"""Colonna Flatpay dei corrispettivi (backend/engine/corrispettivi_flatpay.py)."""
import io
from datetime import datetime

import pytest
from openpyxl import Workbook

from backend.engine import corrispettivi as corr
from backend.engine import corrispettivi_flatpay as fp

HEADER = ["Data", "Tipologia", "Carta", "Numero carta", "Valuta", "Importo", "Stato", "Nome terminale",
          "Riferimento commerciante", "Dati di riferimento"]
T1, T2 = "1854407205", "1854407206"
NAME = "Report_transazioni_2026-03-01-2026-03-31.xlsx"


def row(day, amount, hour=17, kind="Vendita", state="Completata", terminal=T1, currency="EUR", month=3):
    return [datetime(2026, month, day, hour, 9), kind, "VISA", "0000", currency, amount, state, terminal, "r", "d"]


# Marzo 2026 com'è nel portale Flatpay di Sake Company (letto il 18/12/2026):
# 20 vendite, 964,80 EUR; i totali per giorno sono quelli scritti a mano nel
# foglio «corrispettivi 2026 SC».
MARCH = [row(30, 18.0, terminal=T2), row(30, 50.0), row(30, 30.0), row(30, 40.0), row(19, 34.0), row(12, 80.0),
         row(11, 95.0, terminal=T2), row(11, 14.9, terminal=T2), row(10, 24.9, terminal=T2),
         row(10, 80.0, terminal=T2), row(10, 30.0, terminal=T2), row(9, 97.0, terminal=T2),
         *[row(8, a, hour=19, terminal=T2) for a in (80.0, 35.0, 20.0, 20.0, 30.0, 100.0, 58.0, 28.0)]]
SHEET = {"8": 371.0, "9": 97.0, "10": 134.9, "11": 109.9, "12": 80.0, "19": 34.0, "30": 138.0}


def xlsx(rows, header=HEADER, total=None):
    wb = Workbook()
    ws = wb.active
    ws.append(header)
    for r in rows:
        ws.append(r)
    if total is not None:
        ws.append(["Totale", None, None, None, "EUR", total, None, None, None, None])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def parse(rows, filename=NAME, **kw):
    return fp.parse_report(xlsx(rows, **kw), 2026, 3, terminals=[T1, T2], filename=filename)


def test_march_matches_the_handwritten_sheet_to_the_cent():
    got = parse(MARCH, total=964.8)
    assert got["days"] == SHEET and got["total"] == 964.8 and got["counted"] == 20
    assert got["review"] == [] and got["notes"] == [] and got["period_checked"]


def test_refused_is_not_a_taking_and_what_is_unknown_goes_to_review():
    got = parse([row(5, 10.0), row(5, 22.0, state="Rifiutata"), row(6, 7.0, kind="Rimborso"),
                 row(6, 9.0, state="In sospeso"), row(7, 5.0, currency="USD"), row(7, "boh"), row(7, 0)], total=10.0)
    assert got["days"] == {"5": 10.0} and got["refused"] == 1 and got["counted"] == 1
    assert len(got["review"]) == 5 and all(r["store"] == "Flatpay" for r in got["review"])
    assert "rimborso" in got["review"][0]["why"]


@pytest.mark.parametrize("rows,filename,header,needle", [
    ([row(5, 10.0, month=4)], NAME, HEADER, "fuori dal mese"),
    ([row(5, 10.0)], "export.xlsx", HEADER, "non dice il periodo"),
    ([row(5, 10.0)], "Report_transazioni_2026-03-01-2026-03-15.xlsx", HEADER, "mese intero"),
    ([row(5, 10.0)], "Report_transazioni_2026-04-01-2026-04-30.xlsx", HEADER, "mese intero"),
    ([row(5, 10.0, terminal="1854407202")], NAME, HEADER, "non è tra quelli di Sake Company"),
    ([["a", "b"]], NAME, ["Data", "Importo"], "mancano le colonne"),
    ([["boh", "Vendita", "", "", "EUR", 1.0, "Completata", T1, "", ""]], NAME, HEADER, "la data non si legge"),
])
def test_a_wrong_file_is_refused_whole(rows, filename, header, needle):
    with pytest.raises(fp.FlatpayFileError) as e:
        fp.parse_report(xlsx(rows, header=header, total=10.0), 2026, 3, terminals=[T1, T2], filename=filename)
    assert needle in str(e.value)


def test_not_an_excel_empty_and_notes():
    for junk in (b"", b"ciao", b"x" * (fp.MAX_BYTES + 1)):
        with pytest.raises(fp.FlatpayFileError):
            fp.parse_report(junk, 2026, 3, terminals=[T1], filename=NAME)
    got = parse([row(5, 10.0)], filename="Report_transazioni_2026-03-01-2026-03-31 (1).xlsx", total=99.0)
    assert got["period_checked"] and len(got["notes"]) == 1 and "diverso" in got["notes"][0]
    for rows, total, needle in (([row(5, 10.0)], None, "manca la riga finale"),
                                ([row(5, "dieci"), row(6, 1e300)], 0, "Nessuna riga")):
        with pytest.raises(fp.FlatpayFileError) as e:
            parse(rows, total=total)
        assert needle in str(e.value)


def test_report_fills_the_flatpay_column_only_when_a_file_was_uploaded(test_db_session):
    stores = {"sake": {"orders": []}, "ssa": {"missing": True}}
    empty = corr.build_report("2026-03", stores, uploads=corr.load_uploads(test_db_session, "2026-03"))
    col = {c["key"]: c for c in empty["columns"]}
    assert col["flatpay"]["status"] == "missing" and "flatpay" not in empty["totals"] and "Flatpay" in empty["missing"]

    fp.save_upload(test_db_session, "2026-03", parse(MARCH, total=964.8), filename=NAME, now=datetime(2026, 4, 2, 8, 0))
    assert corr.load_uploads(test_db_session, "2026-04") == {}
    rep = corr.build_report("2026-03", stores, uploads=corr.load_uploads(test_db_session, "2026-03"))
    col = {c["key"]: c for c in rep["columns"]}
    assert col["flatpay"]["status"] == "ok" and "02/04/2026" in col["flatpay"]["detail"]
    assert rep["totals"]["flatpay"] == 964.8 and rep["corr_sake"] == 964.8 and rep["corr_corsi"] == 0
    assert rep["rows"][7]["values"]["flatpay"] == 371.0 and rep["rows"][0]["values"]["flatpay"] is None
    assert "Flatpay" not in rep["missing"] and "Sumup" in rep["missing"]


def test_api_upload_then_report_and_refusal(test_client, monkeypatch):
    monkeypatch.setattr(corr, "load_stores", lambda month, cfg=None, reader_factory=None: {"sake": {"orders": []}, "ssa": {"missing": True}})
    files = {"file": (NAME, xlsx(MARCH, total=964.8), "application/octet-stream")}
    up = test_client.post("/api/corrispettivi/flatpay", params={"month": "2026-03"}, files=files)
    assert up.status_code == 200 and up.json()["total"] == 964.8 and up.json()["counted"] == 20
    rep = test_client.get("/api/corrispettivi", params={"month": "2026-03"}).json()
    assert rep["totals"]["flatpay"] == 964.8
    wrong = test_client.post("/api/corrispettivi/flatpay", params={"month": "2026-04"}, files=files)
    assert wrong.status_code == 422 and "mese intero" in wrong.json()["detail"]
    assert test_client.post("/api/corrispettivi/flatpay", params={"month": "boh"}, files=files).status_code == 400
    assert "flatpay" not in test_client.get("/api/corrispettivi", params={"month": "2026-04"}).json()["totals"]

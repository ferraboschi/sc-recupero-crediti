"""Fatture da Odoo (seconda fonte accanto a FatturaPro). Solo dati inventati."""
from datetime import date, datetime, timedelta

import httpx
import pytest

from backend.api import sync as sync_mod
from backend.api import sync_odoo
from backend.api.sync_odoo import GONE_STREAK, apply_snapshot, fetch_snapshot, sdi_state_from_odoo
from backend.connectors.odoo import OdooConnector, OdooError
from backend.database import Customer, Invoice, SyncState
from backend.engine.odoo_gate import odoo_read_status, odoo_unconfirmed, odoo_unverified
from backend.engine.reminder_email import overdue_invoices, skip_reason

VALID_PIVA = "IT00743110157"      # checksum valido, azienda inventata


def _move(mid, name="SAK/2027/00001", total=100.0, residual=100.0, edi="forwarded", partner=7,
          state="posted", pay="not_paid", origin="S00042", due="2027-02-15", currency="EUR"):
    return {
        "id": mid, "name": name, "state": state, "move_type": "out_invoice", "invoice_date": "2027-01-16",
        "invoice_date_due": due, "amount_total": total, "amount_residual": residual, "payment_state": pay,
        "invoice_origin": origin, "l10n_it_edi_state": edi,
        "commercial_partner_id": [partner, "Izakaya Prova SRL"], "currency_id": [1, currency],
    }


def _snap(open_moves=(), others=None, due=None, partners=None, complete=True):
    return {
        "open": list(open_moves), "others": others or {}, "due_by_move": due or {},
        "partners": partners if partners is not None else {
            7: {"id": 7, "name": "Izakaya Prova SRL", "vat": VALID_PIVA, "phone": "+39 02 000000", "email": "conti@izakaya.example"}},
        "complete": complete,
    }


def _odoo_rows(session):
    return session.query(Invoice).filter(Invoice.source_platform == "odoo").order_by(Invoice.id).all()


def test_sdi_states_in_recupero_words():
    assert sdi_state_from_odoo("forwarded") == "consegnata"
    assert sdi_state_from_odoo("forward_failed") == "mancata_consegna"
    assert sdi_state_from_odoo("rejected") == "scartata"
    assert sdi_state_from_odoo("processing") == "sent"
    assert sdi_state_from_odoo(False) == "not_sent"
    assert sdi_state_from_odoo("valore_mai_visto") == "sent"      # sconosciuto: non entra


def test_a_delivered_invoice_enters_with_its_real_data(test_db_session):
    s = test_db_session
    out = apply_snapshot(s, _snap([_move(11, total=244.0, residual=144.0)], due={11: date(2027, 2, 10)}))
    s.commit()
    (inv,) = _odoo_rows(s)
    assert out["created"] == 1
    assert (inv.invoice_number, inv.source_id, inv.status) == ("SAK/2027/00001", "11", "open")
    assert (inv.amount, inv.amount_due) == (244.0, 144.0)          # incasso parziale: vale il residuo
    assert (inv.due_date, inv.due_date_source) == (date(2027, 2, 10), "real")   # la rata aperta più vecchia
    assert inv.issue_date == date(2027, 1, 16)
    assert (inv.customer_name_raw, inv.customer_piva_raw) == ("Izakaya Prova SRL", VALID_PIVA)
    assert (inv.shopify_order_number, inv.shopify_order_id) == ("S00042", "odoo:S00042")
    assert inv.sdi_state == "consegnata" and inv.doc_id_verified is True


def test_what_sdi_has_not_delivered_stays_out_and_is_counted(test_db_session):
    s = test_db_session
    out = apply_snapshot(s, _snap([
        _move(1, name="SAK/2027/00001", edi=False), _move(2, name="SAK/2027/00002", edi="processing"),
        _move(3, name="SAK/2027/00003", edi="rejected"), _move(4, name="SAK/2027/00004", edi="forward_failed"),
        _move(5, name="SAK/2027/00005", currency="USD"),
    ]))
    s.commit()
    assert [i.invoice_number for i in _odoo_rows(s)] == ["SAK/2027/00004"]
    assert (out["skipped_not_sent"], out["skipped_pending"], out["skipped_scartata"], out["skipped_currency"]) == (1, 1, 1, 1)
    # Rientra da sola quando lo SDI la consegna.
    apply_snapshot(s, _snap([_move(1, name="SAK/2027/00001", edi="forwarded")]))
    s.commit()
    assert {i.invoice_number for i in _odoo_rows(s)} == {"SAK/2027/00001", "SAK/2027/00004"}


def test_paid_is_a_fact_read_from_odoo_and_never_touches_fatturapro(test_db_session):
    s = test_db_session
    fp = Invoice(invoice_number="2026/00000001/SAK - Fattura", amount=50, amount_due=50, source_platform="fatturapro",
                 source_id="11", status="open")
    s.add(fp)
    apply_snapshot(s, _snap([_move(11, total=100.0, residual=60.0)]))
    s.commit()
    out = apply_snapshot(s, _snap([], others={11: _move(11, residual=0.0, pay="paid")}), now=datetime(2027, 2, 1, 9, 0))
    s.commit()
    (inv,) = _odoo_rows(s)
    assert out["paid_detected"] == 1
    assert (inv.status, inv.amount_due, inv.amount_due_at_paid, inv.paid_at) == ("paid", 0, 60.0, datetime(2027, 2, 1, 9, 0))
    assert (fp.status, fp.amount_due, fp.missing_streak or 0) == ("open", 50, 0)   # stessa source_id, altra fonte


def test_in_payment_counts_as_paid_and_reversed_as_void(test_db_session):
    s = test_db_session
    apply_snapshot(s, _snap([_move(1, name="A"), _move(2, name="B")]))
    s.commit()
    out = apply_snapshot(s, _snap([], others={
        1: _move(1, name="A", residual=0.0, pay="in_payment"), 2: _move(2, name="B", residual=0.0, pay="reversed")}))
    s.commit()
    a, b = _odoo_rows(s)
    assert (a.status, b.status) == ("paid", "void")
    assert b.paid_at is None and "nota di credito" in b.void_reason
    assert (out["paid_detected"], out["voided"]) == (1, 1)


def test_back_to_draft_is_voided_only_at_the_second_reading(test_db_session):
    s = test_db_session
    apply_snapshot(s, _snap([_move(1)]))
    s.commit()
    draft = {1: _move(1, state="draft", residual=100.0)}
    out = apply_snapshot(s, _snap([], others=draft))
    s.commit()
    (inv,) = _odoo_rows(s)
    assert (inv.status, inv.missing_streak, out["awaiting_confirmation"]) == ("open", 1, 1)
    # Riconfermata dopo la correzione: tutto come prima.
    apply_snapshot(s, _snap([_move(1, residual=90.0)]))
    s.commit()
    assert (inv.status, inv.missing_streak, inv.amount_due) == ("open", 0, 90.0)
    for _ in range(GONE_STREAK):
        apply_snapshot(s, _snap([], others=draft))
        s.commit()
    assert inv.status == "void" and inv.paid_at is None


def test_an_incomplete_reading_closes_nothing(test_db_session):
    s = test_db_session
    apply_snapshot(s, _snap([_move(1)]))
    s.commit()
    out = apply_snapshot(s, _snap([], others={1: _move(1, residual=0.0, pay="paid")}, complete=False))
    s.commit()
    (inv,) = _odoo_rows(s)
    assert (inv.status, inv.missing_streak or 0, out["paid_detected"], out["voided"]) == ("open", 0, 0, 0)


def test_still_open_in_odoo_but_out_of_the_list_is_left_alone(test_db_session):
    s = test_db_session
    apply_snapshot(s, _snap([_move(1)]))
    s.commit()
    for _ in range(3):
        apply_snapshot(s, _snap([], others={1: _move(1, residual=100.0)}))
        s.commit()
    (inv,) = _odoo_rows(s)
    assert (inv.status, inv.amount_due, inv.missing_streak or 0) == ("open", 100.0, 0)


def test_a_paid_invoice_that_odoo_reopens_is_open_again(test_db_session):
    s = test_db_session
    apply_snapshot(s, _snap([_move(1)]))
    s.commit()
    apply_snapshot(s, _snap([], others={1: _move(1, residual=0.0, pay="paid")}))
    s.commit()
    out = apply_snapshot(s, _snap([_move(1, residual=100.0)]))
    s.commit()
    (inv,) = _odoo_rows(s)
    assert (inv.status, inv.amount_due, inv.paid_at, inv.amount_due_at_paid, out["reopened"]) == ("open", 100.0, None, None, 1)


def test_existing_invoice_rejected_by_sdi_is_voided_and_comes_back_when_delivered(test_db_session):
    s = test_db_session
    apply_snapshot(s, _snap([_move(1)]))
    s.commit()
    apply_snapshot(s, _snap([_move(1, edi="rejected")]))
    s.commit()
    (inv,) = _odoo_rows(s)
    assert (inv.status, inv.sdi_state) == ("void", "scartata")
    out = apply_snapshot(s, _snap([_move(1, edi="forwarded")]))
    s.commit()
    assert (inv.status, inv.amount_due, out["reactivated"]) == ("open", 100.0, 1)


def test_odoo_never_changes_a_customer_contact(test_db_session):
    """Telefono ed email restano quelli di Recupero: un'email presa da Odoo
    farebbe partire anche i promemoria delle fatture di FatturaPro."""
    s = test_db_session
    c = Customer(ragione_sociale="Izakaya Prova SRL", partita_iva="00743110157")
    s.add(c)
    s.flush()
    apply_snapshot(s, _snap([_move(1)]))
    s.commit()
    _odoo_rows(s)[0].customer_id = c.id
    s.commit()
    apply_snapshot(s, _snap([_move(1)]))
    s.commit()
    assert (c.phone, c.email) == (None, None)


def test_out_of_list_but_open_is_refreshed_with_todays_amount(test_db_session):
    s = test_db_session
    apply_snapshot(s, _snap([_move(1)]))
    s.commit()
    (inv,) = _odoo_rows(s)
    inv.missing_streak = 1
    apply_snapshot(s, _snap([], others={1: _move(1, residual=40.0)}, due={1: date(2027, 3, 1)}))
    s.commit()
    assert (inv.status, inv.amount_due, inv.due_date, inv.missing_streak) == ("open", 40.0, date(2027, 3, 1), 0)


def test_an_invoice_odoo_no_longer_returns_is_never_voided_by_itself(test_db_session):
    """Cancellata davvero, o chiave senza permessi / database sbagliato: da qui
    non si distingue. Resta aperta, in verifica, fuori da ogni email."""
    s = test_db_session
    apply_snapshot(s, _snap([_move(i, name=f"SAK/2027/{i:05d}") for i in (1, 2, 3)]))
    s.commit()
    rows = _odoo_rows(s)
    for _ in range(GONE_STREAK + 2):
        # Odoo «completo»: ne mostra una nota e una nuova, delle altre due nessuna traccia.
        out = apply_snapshot(s, _snap([_move(3, name="SAK/2027/00003"), _move(9, name="SAK/2027/00009")]))
        s.commit()
    assert (out["gone_unconfirmed"], out["voided"]) == (2, 0)
    assert [(i.status, i.missing_streak) for i in rows] == [("open", 1), ("open", 1), ("open", 0)]
    assert odoo_unconfirmed(rows[0]) and odoo_unconfirmed(rows[1]) and not odoo_unconfirmed(rows[2])
    # Tornano visibili: tutto come prima.
    apply_snapshot(s, _snap([_move(i, name=f"SAK/2027/{i:05d}") for i in (1, 2, 3)]))
    s.commit()
    assert {(i.status, i.missing_streak) for i in rows} == {("open", 0)}


def test_a_due_date_only_estimated_is_replaced_when_odoo_gives_one(test_db_session):
    s = test_db_session
    bare = _move(1)
    bare["invoice_date_due"] = False
    apply_snapshot(s, _snap([bare]))
    s.commit()
    (inv,) = _odoo_rows(s)
    assert inv.due_date is None
    inv.due_date, inv.due_date_source = date(2027, 2, 15), "assumed"      # come fa il ricalcolo generale
    s.commit()
    apply_snapshot(s, _snap([_move(1, due="2027-02-28")]))
    s.commit()
    assert (inv.due_date, inv.due_date_source) == (date(2027, 2, 28), "real")


def test_a_due_date_before_the_issue_date_is_not_taken_as_real(test_db_session):
    s = test_db_session
    apply_snapshot(s, _snap([_move(1, due="2027-01-10")]))          # emessa il 16/01
    s.commit()
    (inv,) = _odoo_rows(s)
    assert (inv.due_date, inv.due_date_source) == (None, None)       # resta stimata, fuori dalle email


def test_paid_wins_over_a_rejected_sdi_state(test_db_session):
    s = test_db_session
    apply_snapshot(s, _snap([_move(1)]))
    s.commit()
    apply_snapshot(s, _snap([], others={1: _move(1, residual=0.0, pay="paid", edi="rejected")}))
    s.commit()
    assert _odoo_rows(s)[0].status == "paid"


def test_manual_invoice_sync_reads_odoo_even_if_fatturapro_breaks(monkeypatch):
    import asyncio
    from fastapi import BackgroundTasks

    def boom():
        raise RuntimeError("x")
    called = []
    monkeypatch.setattr(sync_mod, "_sync_invoices_task", boom)
    monkeypatch.setattr(sync_odoo, "sync_odoo_invoices_task", lambda: called.append(1))
    tasks = BackgroundTasks()
    asyncio.run(sync_mod.sync_invoices(tasks))
    with pytest.raises(RuntimeError):
        tasks.tasks[0].func()
    assert called == [1]


def test_refresh_out_of_list_keeps_the_first_instalment_and_obeys_sdi(test_db_session):
    s = test_db_session
    apply_snapshot(s, _snap([_move(1, name="A"), _move(2, name="B")], due={1: date(2027, 1, 31), 2: date(2027, 1, 31)}))
    s.commit()
    a, b = _odoo_rows(s)
    # Riletta a parte senza rate: la «scadenza della fattura» (ultima rata) non sposta quella vera.
    apply_snapshot(s, _snap([], others={1: _move(1, name="A", residual=70.0, due="2027-03-31"),
                                        2: _move(2, name="B", edi="rejected")}))
    s.commit()
    assert (a.amount_due, a.due_date) == (70.0, date(2027, 1, 31))
    assert (b.status, b.sdi_state) == ("void", "scartata")


def test_a_double_row_of_the_same_odoo_invoice_does_not_stay_open(test_db_session):
    s = test_db_session
    apply_snapshot(s, _snap([_move(1)]))
    s.add(Invoice(invoice_number="SAK/2027/00001", amount=100, amount_due=100, source_platform="odoo", source_id="1", status="open"))
    s.commit()
    out = apply_snapshot(s, _snap([], others={1: _move(1, residual=0.0, pay="paid")}))
    s.commit()
    first, second = _odoo_rows(s)
    assert (first.status, second.status, out["duplicates_voided"]) == ("paid", "void", 1)
    # Se la prima è già annullata, vale quella viva.
    s.add(Invoice(invoice_number="B", amount=50, amount_due=0, source_platform="odoo", source_id="2", status="void"))
    s.add(Invoice(invoice_number="B", amount=50, amount_due=50, source_platform="odoo", source_id="2", status="open"))
    s.commit()
    out = apply_snapshot(s, _snap([], others={1: _move(1, residual=0.0, pay="paid"), 2: _move(2, name="B", residual=0.0, pay="paid")}))
    s.commit()
    assert [i.status for i in _odoo_rows(s)][2:] == ["void", "paid"] and out["paid_detected"] == 1


def test_an_unreadable_row_in_the_list_is_never_taken_for_gone(test_db_session):
    s = test_db_session
    apply_snapshot(s, _snap([_move(1)]))
    s.commit()
    broken = _move(1)
    broken["amount_residual"] = None
    for _ in range(GONE_STREAK + 1):
        out = apply_snapshot(s, _snap([broken]))
        s.commit()
    (inv,) = _odoo_rows(s)
    assert (inv.status, inv.missing_streak or 0, out["skipped_unreadable"]) == ("open", 0, 1)
    # Riletta a parte ma senza un residuo leggibile: nessuna decisione.
    for _ in range(GONE_STREAK + 1):
        apply_snapshot(s, _snap([], others={1: broken}))
        s.commit()
    assert (inv.status, inv.missing_streak or 0) == ("open", 0)


def test_only_a_single_plain_order_reference_is_shown(test_db_session):
    s = test_db_session
    apply_snapshot(s, _snap([_move(1, name="A", origin="S00042, S00043"), _move(2, name="B", origin="S00050")]))
    s.commit()
    a, b = _odoo_rows(s)
    assert (a.shopify_order_number, a.shopify_order_id) == (None, None)
    assert (b.shopify_order_number, b.shopify_order_id) == ("S00050", "odoo:S00050")


# ── Connettore ────────────────────────────────────────────────────────

class _Cfg:
    ODOO_URL = "https://prova.odoo.example"
    ODOO_DB = "prova"
    ODOO_API_KEY = "chiave-segreta-di-prova"
    ODOO_INVOICE_JOURNALS = "SAK"
    ODOO_INVOICES_FROM = "2027-01-01"
    REMINDER_FOLLOWUP_MAX_SYNC_AGE_HOURS = "3"


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_connector_only_reads_and_never_shows_the_key(monkeypatch):
    monkeypatch.setattr("backend.connectors.odoo.time.sleep", lambda *_: None)
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(403, json={"name": "odoo.exceptions.AccessError", "message": "riga di Mario Rossi chiave-segreta-di-prova"})

    conn = OdooConnector(cfg=_Cfg, client=_client(handler))
    for method in ("write", "create", "unlink", "web_save", "action_post", "read"):
        with pytest.raises(OdooError):
            conn._call("account.move", method, {})
    assert calls == []                                   # nessuna richiesta partita
    with pytest.raises(OdooError) as err:
        conn.search_count("account.move", [])
    assert "chiave-segreta-di-prova" not in str(err.value) and "Mario" not in str(err.value)
    assert "AccessError" in str(err.value) and len(calls) == 1
    assert calls[0].headers["authorization"] == "bearer chiave-segreta-di-prova"
    assert calls[0].headers["x-odoo-database"] == "prova"
    assert str(calls[0].url) == "https://prova.odoo.example/json/2/account.move/search_count"


def test_search_all_pages_and_says_when_the_reading_is_not_complete(monkeypatch):
    monkeypatch.setattr("backend.connectors.odoo.PAGE_SIZE", 2)
    import json
    total = {"n": 3}

    def handler(request):
        body = json.loads(request.content)
        if request.url.path.endswith("search_count"):
            return httpx.Response(200, json=total["n"])
        rows = [{"id": i} for i in (1, 2, 3)]
        return httpx.Response(200, json=rows[body["offset"]:body["offset"] + body["limit"]])

    conn = OdooConnector(cfg=_Cfg, client=_client(handler))
    assert conn.search_all("account.move", [], ["name"]) == ([{"id": 1}, {"id": 2}, {"id": 3}], True)
    total["n"] = 4                                       # una riga nata a metà lettura
    assert conn.search_all("account.move", [], ["name"])[1] is False


def test_network_error_is_retried_once_then_reported_without_details(monkeypatch):
    monkeypatch.setattr("backend.connectors.odoo.time.sleep", lambda *_: None)
    n = {"calls": 0}

    def handler(request):
        n["calls"] += 1
        raise httpx.ConnectError("boom chiave-segreta-di-prova")

    with pytest.raises(OdooError) as err:
        OdooConnector(cfg=_Cfg, client=_client(handler)).search_count("account.move", [])
    assert n["calls"] == 2 and "chiave" not in str(err.value)


class _FakeOdoo:
    """Risponde a search_all come Odoo, da tre elenchi inventati."""

    def __init__(self, moves, lines=(), partners=(), complete=True, fail=False):
        self.moves, self.lines, self.partners, self.complete, self.fail = list(moves), list(lines), list(partners), complete, fail
        self.asked = []

    def search_all(self, model, domain, fields, context=None):
        if self.fail:
            raise OdooError(503, "richiesta rifiutata")
        self.asked.append((model, domain, context))
        cond = {c[0]: c for c in domain}
        if model == "account.move" and "id" in cond:
            return [m for m in self.moves if m["id"] in cond["id"][2]], self.complete
        if model == "account.move":
            return [m for m in self.moves if m["state"] == "posted" and m["amount_residual"] > 0], self.complete
        if model == "account.move.line":
            return [ln for ln in self.lines if ln["move_id"][0] in cond["move_id"][2]], self.complete
        return [p for p in self.partners if p["id"] in cond["id"][2]], self.complete

    def search_count(self, model, domain):
        self.counted = domain
        return 0

    def close(self):
        pass


def test_fetch_takes_the_oldest_open_instalment_and_rereads_what_left_the_list():
    fake = _FakeOdoo(
        [_move(1), _move(2, name="B", residual=0.0, pay="paid")],
        lines=[{"move_id": [1, "x"], "date_maturity": "2027-03-31", "amount_residual": 50.0},
               {"move_id": [1, "x"], "date_maturity": "2027-02-28", "amount_residual": 50.0}],
        partners=[{"id": 7, "name": "Izakaya Prova SRL", "vat": VALID_PIVA, "phone": False, "email": False}],
    )
    snap = fetch_snapshot(fake, ["SAK"], known_ids=[1, 2], since=date(2027, 1, 1))
    assert [m["id"] for m in snap["open"]] == [1] and list(snap["others"]) == [2]
    assert snap["due_by_move"] == {1: date(2027, 2, 28)} and snap["complete"] is True
    first = fake.asked[0][1]
    assert ["journal_id.code", "in", ["SAK"]] in first and ["state", "=", "posted"] in first
    assert ["move_type", "=", "out_invoice"] in first and ["amount_residual", ">", 0] in first
    assert ["invoice_date", ">=", "2027-01-01"] in first          # le vecchie vivono su FatturaPro
    assert ["invoice_date", "<", "2027-01-01"] in fake.counted and snap["before_cutoff"] == 0   # ma si contano
    assert fake.asked[-2][2] == {"active_test": False}          # la scheda archiviata resta leggibile


# ── Il passo del sync e la protezione delle email ─────────────────────

def _run(monkeypatch, session, fake, cfg=_Cfg):
    monkeypatch.setattr(sync_mod, "get_session_direct", lambda: session)
    monkeypatch.setattr("backend.database.get_session_direct", lambda: session)
    monkeypatch.setattr(session, "close", lambda: None)
    return sync_odoo.sync_odoo_invoices_task(connector=fake, cfg=cfg)


def test_the_step_records_its_outcome_and_never_raises(monkeypatch, test_db_session):
    s = test_db_session
    res = _run(monkeypatch, s, _FakeOdoo([_move(1)], partners=[{"id": 7, "name": "Izakaya Prova SRL", "vat": VALID_PIVA}]))
    assert (res["success"], res["partial"], res["created"], res["open_in_odoo"]) == (True, False, 1, 1)
    state = s.query(SyncState).filter(SyncState.key == "invoices_odoo").one()
    assert state.result["success"] is True and odoo_read_status(s, cfg=_Cfg)["ok"] is True

    res = _run(monkeypatch, s, _FakeOdoo([], fail=True))
    assert res["success"] is False and "503" in res["error"]
    assert [i.status for i in _odoo_rows(s)] == ["open"]        # un errore non chiude nulla
    assert odoo_read_status(s, cfg=_Cfg)["ok"] is False

    class NoKey(_Cfg):
        ODOO_API_KEY = ""
    res = _run(monkeypatch, s, _FakeOdoo([_move(1)]), cfg=NoKey)
    assert (res["configured"], res["success"]) == (False, False)

    for bad in (dict(ODOO_INVOICES_FROM="gennaio"), dict(ODOO_INVOICE_JOURNALS=" , ")):
        fake = _FakeOdoo([_move(2, name="SAK/2027/00002")])
        res = _run(monkeypatch, s, fake, cfg=type("Bad", (_Cfg,), bad))
        assert res["success"] is False and fake.asked == []   # nessuna lettura: meglio niente che tutto


def test_days_overdue_are_right_as_soon_as_the_invoice_enters(monkeypatch, test_db_session):
    s = test_db_session
    past = (date.today() - timedelta(days=4)).isoformat()
    move = _move(1, due=past)
    move["invoice_date"] = (date.today() - timedelta(days=34)).isoformat()
    _run(monkeypatch, s, _FakeOdoo([move], partners=[{"id": 7, "name": "Izakaya Prova SRL", "vat": VALID_PIVA}]))
    assert _odoo_rows(s)[0].days_overdue == 4


def _state(session, minutes_ago=5, **result):
    session.info.pop("odoo_read_ok", None)
    session.query(SyncState).filter(SyncState.key == "invoices_odoo").delete()
    session.add(SyncState(key="invoices_odoo", last_sync=datetime.utcnow() - timedelta(minutes=minutes_ago),
                          result={"success": True, "partial": False, **result}))
    session.commit()


def test_automatic_emails_skip_an_odoo_invoice_unless_odoo_was_just_read(test_db_session):
    s = test_db_session
    c = Customer(ragione_sociale="Izakaya Prova SRL", partita_iva="00743110157", email="conti@izakaya.example")
    s.add(c)
    s.flush()
    common = dict(amount=100, amount_due=100, customer_id=c.id, status="open", due_date=date.today() - timedelta(days=3),
                  due_date_source="real", days_overdue=3, customer_name_raw="Izakaya Prova SRL",
                  customer_piva_raw="00743110157", audit_reviewed_at=datetime.utcnow())
    odoo = Invoice(invoice_number="SAK/2027/00001", source_platform="odoo", source_id="1", **common)
    fp = Invoice(invoice_number="2026/00000001/SAK - Fattura", source_platform="fatturapro", source_id="9", **common)
    s.add_all([odoo, fp])
    s.commit()

    assert skip_reason(fp, c) is None                    # FatturaPro: nulla cambia
    assert skip_reason(odoo, c) == "odoo_non_letto"      # mai letto
    assert [i.id for i in overdue_invoices(s, c.id)] == [fp.id]
    _state(s)
    assert skip_reason(odoo, c) is None and odoo_unverified(odoo) is False
    assert {i.id for i in overdue_invoices(s, c.id)} == {fp.id, odoo.id}
    for bad in (dict(success=False), dict(partial=True)):
        _state(s, **bad)
        assert skip_reason(odoo, c) == "odoo_non_letto"
    _state(s, minutes_ago=4 * 60)                        # riuscita ma vecchia
    assert skip_reason(odoo, c) == "odoo_non_letto"
    # Non più confermata in Odoo (in attesa della seconda lettura): né chiesta né sommata.
    _state(s)
    odoo.missing_streak = 1
    s.commit()
    assert skip_reason(odoo, c) == "odoo_non_confermata" and odoo_unconfirmed(fp) is False
    assert [i.id for i in overdue_invoices(s, c.id)] == [fp.id]
    fp.missing_streak = 1                                # FatturaPro: la regola di sempre
    s.commit()
    assert skip_reason(fp, c) == "forse_pagata" and [i.id for i in overdue_invoices(s, c.id)] == [fp.id]
    assert odoo_unverified(Invoice(invoice_number="x", amount=1, amount_due=1, source_platform="odoo")) is True


def test_aggiorna_incassi_adesso_reads_odoo_too(monkeypatch):
    monkeypatch.setattr(sync_mod, "_sync_invoices_task", lambda: {"fatturapro": {"paid_detected": 1}})
    answers = iter([{"configured": True, "success": True, "paid_detected": 2},
                    {"configured": True, "success": False, "error": "Odoo 503"},
                    {"configured": False, "success": False}])
    monkeypatch.setattr(sync_odoo, "sync_odoo_invoices_task", lambda: next(answers))
    assert sync_mod._reconcile_incassi_task()["marked_paid"] == 4          # 1 + 1 (due passaggi) + 2 da Odoo
    res = sync_mod._reconcile_incassi_task()
    assert res["marked_paid"] == 2 and "Odoo non letto" in res["message"]
    res = sync_mod._reconcile_incassi_task()                               # Odoo non collegato: come prima
    assert res["marked_paid"] == 2 and "Odoo" not in res["message"]

    def boom():
        raise RuntimeError("x")
    monkeypatch.setattr(sync_odoo, "sync_odoo_invoices_task", boom)
    assert "Odoo non letto" in sync_mod._reconcile_incassi_task()["message"]   # mai un errore verso l'operatore

"""Il passo successivo sulle fatture scelte: giorno e tipo decisi
dall'operatore, più gruppi in parallelo, calendario che racconta fatto e da fare."""
from datetime import date, datetime, timedelta

import pytest

from backend.database import Customer, Invoice, RecoveryAction, RecoveryActionInvoice, SyncState
from backend.engine.cases import ensure_open_case, refresh_customer_lifecycle
from backend.engine.steps import link_pending_steps, today_italy


def _day(n):
    return (today_italy() + timedelta(days=n)).isoformat()


@pytest.fixture
def cliente(test_db_session):
    """Cinque scadute (3 vecchie, 2 recenti) e tre che scadono fra 8 e 39 giorni."""
    s = test_db_session
    c = Customer(ragione_sociale="Trattoria Prova Srl")
    s.add(c)
    s.commit()
    today = today_italy()
    rows = []
    for i, d in enumerate([145, 145, 145, 53, 23, -8, -8, -39]):
        inv = Invoice(
            invoice_number=f"{600 + i}/2026", amount=1000.0, amount_due=1000.0, source_platform="fatturapro",
            issue_date=today - timedelta(days=d + 30), due_date=today - timedelta(days=d), days_overdue=max(d, 0),
            status="open", customer_id=c.id, due_date_source="real")
        s.add(inv)
        rows.append(inv)
    s.commit()
    return c, [i.id for i in rows]


def _sollecita(client, c, ids, **kw):
    r = client.post(f"/api/recovery/customers/{c.id}/solleciti", json={"invoice_ids": ids, **kw})
    assert r.status_code == 200, r.text
    return r.json()


def _todos(s, c):
    s.expire_all()
    return s.query(RecoveryAction).filter(
        RecoveryAction.customer_id == c.id, RecoveryAction.completed_at.is_(None),
        RecoveryAction.cancelled.isnot(True)).order_by(RecoveryAction.scheduled_date).all()


def _calendar(client, iso):
    d = date.fromisoformat(iso)
    r = client.get("/api/dashboard/calendar", params={"year": d.year, "month": d.month})
    assert r.status_code == 200, r.text
    return r.json()


class TestPassoScelto:
    def test_giorno_e_tipo_scelti_solo_su_quelle_fatture(self, test_client, test_db_session, cliente):
        c, ids = cliente
        out = _sollecita(test_client, c, ids[:3], channel="whatsapp_link",
                         next_step={"type": "telefonata", "date": _day(10)},
                         mentioned_overdue=2, mentioned_upcoming=3)
        assert out["registered"] and out["sollecito_n"] == 1
        assert out["next_action"]["scheduled_date"] == _day(10)
        assert out["next_action"]["title"] == "Telefonata"
        assert "released" not in out["next_action"]
        todo, = _todos(test_db_session, c)
        assert todo.invoice_ids == ids[:3] and todo.channel == "phone"
        done = test_db_session.get(RecoveryAction, out["action_id"])
        assert done.notes.startswith("Sollecito n. 1 via ") and done.notes.endswith("Segnalate anche 2 scadute e 3 in scadenza")
        test_db_session.refresh(c)
        assert c.next_action_date.isoformat() == _day(10)

    def test_senza_scelta_resta_la_progressione_ma_con_le_fatture(self, test_client, test_db_session, cliente):
        c, ids = cliente
        _sollecita(test_client, c, ids[:3])
        todo, = _todos(test_db_session, c)
        assert todo.action_type == "second_contact" and todo.invoice_ids == ids[:3]
        assert todo.scheduled_date == date.today() + timedelta(days=7)

    @pytest.mark.parametrize("step", [
        {"type": "sollecito", "date": "ieri"}, {"type": "piccione", "date": "2099-01-01"},
        {"type": "sollecito", "date": "2099-01-01"},
    ])
    def test_scelte_non_valide(self, test_client, test_db_session, cliente, step):
        c, ids = cliente
        r = test_client.post(f"/api/recovery/customers/{c.id}/solleciti", json={"invoice_ids": ids[:1], "next_step": step})
        assert r.status_code == 400
        assert not _todos(test_db_session, c)

    def test_oggi_o_passato_rifiutati(self, test_client, cliente):
        c, ids = cliente
        for n in (0, -1):
            r = test_client.post(f"/api/recovery/customers/{c.id}/solleciti", json={
                "invoice_ids": ids[:1], "next_step": {"type": "sollecito", "date": _day(n)}})
            assert r.status_code == 400

    def test_utilizzo_non_conta_la_telefonata_pianificata(self, test_client, cliente):
        c, ids = cliente
        _sollecita(test_client, c, ids[:1], next_step={"type": "telefonata", "date": _day(5)})
        assert [d["azioni"] for d in test_client.get("/api/recovery/utilizzo").json()["per_giorno"]] == [1]


class TestPiuGruppi:
    def test_due_gruppi_due_promemoria(self, test_client, test_db_session, cliente):
        c, ids = cliente
        _sollecita(test_client, c, ids[:3], next_step={"type": "sollecito", "date": _day(14)})
        _sollecita(test_client, c, ids[3:5], next_step={"type": "telefonata", "date": _day(5)})
        a, b = _todos(test_db_session, c)
        assert (a.invoice_ids, b.invoice_ids) == (ids[3:5], ids[:3])
        test_db_session.refresh(c)
        assert c.next_action_date.isoformat() == _day(5)

    def test_una_fattura_cambia_gruppo_e_annulla_rimette_a_posto(self, test_client, test_db_session, cliente):
        c, ids = cliente
        r = test_client.post(f"/api/recovery/customers/{c.id}/steps", json={
            "invoice_ids": ids[:3], "next_step": {"type": "sollecito", "date": _day(14)}, "note": "Sentire il titolare"})
        assert r.status_code == 200, r.text
        out = _sollecita(test_client, c, [ids[0], ids[4]], next_step={"type": "sollecito", "date": _day(4)})
        a, b = _todos(test_db_session, c)
        assert a.invoice_ids == [ids[0], ids[4]] and b.invoice_ids == ids[1:3]
        u = test_client.delete(f"/api/recovery/customers/{c.id}/solleciti/{out['action_id']}")
        assert u.status_code == 200, u.text
        todo, = _todos(test_db_session, c)
        assert todo.invoice_ids == ids[:3]
        test_db_session.refresh(c)
        assert c.next_action_date.isoformat() == _day(14)

    def test_riclic_nello_stesso_giorno_cambia_solo_il_passo(self, test_client, test_db_session, cliente):
        c, ids = cliente
        one = _sollecita(test_client, c, ids[:3], next_step={"type": "sollecito", "date": _day(7)})
        two = _sollecita(test_client, c, ids[:3], next_step={"type": "telefonata", "date": _day(9)})
        assert two["already_registered_today"] and two["action_id"] == one["action_id"]
        assert "released" not in two["next_action"]
        todo, = _todos(test_db_session, c)
        assert todo.scheduled_date.isoformat() == _day(9) and todo.channel == "phone"
        test_client.delete(f"/api/recovery/customers/{c.id}/solleciti/{one['action_id']}")
        assert _todos(test_db_session, c) == []

    def test_avvocato_su_altre_fatture_non_blocca(self, test_client, test_db_session, cliente):
        c, ids = cliente
        test_client.post(f"/api/recovery/customers/{c.id}/steps", json={
            "invoice_ids": ids[:2], "next_step": {"type": "avvocato", "date": _day(20)}})
        _sollecita(test_client, c, ids[3:5])
        kinds = [(t.action_type, t.invoice_ids) for t in _todos(test_db_session, c)]
        assert kinds == [("second_contact", ids[3:5]), ("lawyer", ids[:2])]


class TestSoloPromemoria:
    def test_non_conta_come_contatto_e_si_toglie(self, test_client, test_db_session, cliente):
        c, ids = cliente
        r = test_client.post(f"/api/recovery/customers/{c.id}/steps", json={
            "invoice_ids": ids[:2], "next_step": {"type": "sollecito", "date": _day(3)}, "note": "Aspetta il bonifico"})
        assert r.json()["next_action"]["title"] == "Primo sollecito"
        assert test_db_session.query(RecoveryActionInvoice).count() == 0
        d = test_client.get(f"/api/customers/{c.id}").json()
        assert d["contact_action_count"] == 0
        step, = d["steps"]
        assert step["note"] == "Aspetta il bonifico" and step["origin"] is None
        assert [i["invoice_number"] for i in step["invoices"]] == ["600/2026", "601/2026"]
        x = test_client.delete(f"/api/recovery/customers/{c.id}/steps/{step['id']}")
        assert x.status_code == 200 and _todos(test_db_session, c) == []

    def test_solo_fatture_scadute_del_cliente(self, test_client, cliente):
        c, ids = cliente
        for bad in ([], [ids[5]], [999999]):
            r = test_client.post(f"/api/recovery/customers/{c.id}/steps", json={
                "invoice_ids": bad, "next_step": {"type": "sollecito", "date": _day(3)}})
            assert r.status_code == 400


class TestPagamenti:
    def _pay(self, s, *ids):
        for i in ids:
            inv = s.get(Invoice, i)
            inv.status, inv.amount_due, inv.days_overdue = "paid", 0.0, 0
        s.commit()

    def test_pagate_tutte_si_chiude_da_solo(self, test_client, test_db_session, cliente):
        c, ids = cliente
        _sollecita(test_client, c, ids[:3], next_step={"type": "sollecito", "date": _day(7)})
        _sollecita(test_client, c, ids[3:4], next_step={"type": "sollecito", "date": _day(12)})
        self._pay(test_db_session, *ids[:3])
        refresh_customer_lifecycle(test_db_session, test_db_session.get(Customer, c.id))
        test_db_session.commit()
        todo, = _todos(test_db_session, c)
        assert todo.invoice_ids == ids[3:4]
        test_db_session.refresh(c)
        assert c.next_action_date.isoformat() == _day(12)

    def test_pagata_una_parte_resta_per_le_altre(self, test_client, test_db_session, cliente):
        c, ids = cliente
        _sollecita(test_client, c, ids[:3], next_step={"type": "sollecito", "date": _day(7)})
        self._pay(test_db_session, ids[0])
        refresh_customer_lifecycle(test_db_session, test_db_session.get(Customer, c.id))
        test_db_session.commit()
        step, = test_client.get(f"/api/customers/{c.id}").json()["steps"]
        assert [i["id"] for i in step["invoices"]] == ids[1:3] and step["paid_count"] == 1
        done = test_client.put(f"/api/recovery/customers/{c.id}/actions/{step['id']}/complete",
                               params={"outcome": "contacted"})
        assert done.status_code == 200, done.text
        a = test_db_session.get(RecoveryAction, step["id"])
        test_db_session.refresh(a)
        assert a.invoice_ids == ids[1:3]


class TestAvvocato:
    def test_si_consegnano_solo_quelle_del_passo(self, test_client, test_db_session, cliente):
        c, ids = cliente
        r = test_client.post(f"/api/recovery/customers/{c.id}/steps", json={
            "invoice_ids": ids[:2], "next_step": {"type": "avvocato", "date": _day(2)}})
        step_id = r.json()["next_action"]["id"]
        test_client.put(f"/api/recovery/customers/{c.id}/actions/{step_id}/complete")
        test_db_session.expire_all()
        assert test_db_session.get(RecoveryAction, step_id).invoice_ids == ids[:2]
        step, = test_client.get(f"/api/customers/{c.id}").json()["steps"]
        assert step["title"] == "Sentire l'avvocato" and [i["id"] for i in step["invoices"]] == ids[:2]
        test_client.put(f"/api/recovery/customers/{c.id}/actions/{step['id']}/complete")
        again, = test_client.get(f"/api/customers/{c.id}").json()["steps"]
        assert [i["id"] for i in again["invoices"]] == ids[:2]


class TestCalendario:
    def test_fatto_da_fare_e_scadenze(self, test_client, test_db_session, cliente):
        c, ids = cliente
        _sollecita(test_client, c, ids[:3], channel="whatsapp_link", mentioned_overdue=2, mentioned_upcoming=3,
                   next_step={"type": "sollecito", "date": _day(7)}, note="Risponde la figlia")
        oggi = _calendar(test_client, _day(0))["days"][_day(0)]
        done, = oggi
        assert done["kind"] == "done" and done["mentioned"] == "2 scadute e 3 in scadenza"
        assert done["note"] == "Risponde la figlia"
        todo, = _calendar(test_client, _day(7))["days"][_day(7)]
        assert todo["title"] == "Secondo sollecito" and len(todo["invoices"]) == 3
        assert todo["origin"]["date"] == _day(0) and todo["origin"]["mentioned"] == "2 scadute e 3 in scadenza"
        assert todo["other_overdue"] == {"count": 2, "total": 2000.0}
        assert [(u["days"], u["count"]) for u in todo["upcoming"]] == [(8, 2), (39, 1)]
        due = _calendar(test_client, _day(8))["due"][_day(8)]
        assert due["count"] == 2 and due["customers"][0]["customer_name"] == "Trattoria Prova Srl"

    def test_il_fatto_sta_nel_giorno_in_cui_si_fa(self, test_client, test_db_session, cliente):
        c, ids = cliente
        _sollecita(test_client, c, ids[:1], next_step={"type": "sollecito", "date": _day(7)})
        todo, = _todos(test_db_session, c)
        test_client.put(f"/api/recovery/customers/{c.id}/actions/{todo.id}/complete", params={"outcome": "contacted"})
        assert todo.id in [a["id"] for a in _calendar(test_client, _day(0))["days"][_day(0)]]
        assert todo.id not in [a["id"] for a in _calendar(test_client, _day(7))["days"].get(_day(7), [])]

    def test_spostare_un_gruppo_non_nasconde_il_piu_vicino(self, test_client, test_db_session, cliente):
        c, ids = cliente
        _sollecita(test_client, c, ids[:3], next_step={"type": "sollecito", "date": _day(5)})
        _sollecita(test_client, c, ids[3:5], next_step={"type": "sollecito", "date": _day(6)})
        far = _todos(test_db_session, c)[1]
        r = test_client.patch(f"/api/recovery/customers/{c.id}/actions/{far.id}/reschedule",
                              params={"new_date": _day(20)})
        assert r.status_code == 200, r.text
        assert r.json()["customer_next_action_date"] == _day(5)

    def test_todos_della_home_dicono_quali_fatture(self, test_client, cliente):
        c, ids = cliente
        _sollecita(test_client, c, ids[:3], next_step={"type": "sollecito", "date": _day(7)})
        t = next(t for t in test_client.get("/api/dashboard/todos").json()["todos"] if t["customer_id"] == c.id)
        assert t["step"]["title"] == "Secondo sollecito" and len(t["step"]["invoices"]) == 3


class TestCollegamentoStorico:
    def test_i_promemoria_gia_in_agenda_prendono_le_fatture(self, test_db_session, cliente):
        s, (c, ids) = test_db_session, cliente
        case = ensure_open_case(s, c)
        s.flush()
        now = datetime.utcnow()
        s.add(RecoveryAction(customer_id=c.id, case_id=case.id, action_type="first_contact", scheduled_date=date.today(),
                             completed_at=now, channel="whatsapp_copy", invoice_ids=ids[:3]))
        todo = RecoveryAction(customer_id=c.id, case_id=case.id, action_type="second_contact",
                              scheduled_date=date.today() + timedelta(days=7), notes="Auto-pianificata dopo il 1° contatto")
        s.add(todo)
        s.commit()
        assert link_pending_steps(s) == {"linked": 1, "seen": 1}
        s.refresh(todo)
        assert todo.invoice_ids == ids[:3]
        assert link_pending_steps(s) == {"skipped": True}
        assert s.query(SyncState).filter_by(key="steps_invoice_link").count() == 1


class TestPassoSuFattureNonLavorabili:
    def test_assegno_in_mano_niente_contatto_sul_passo(self, test_client, test_db_session, cliente):
        c, ids = cliente
        _sollecita(test_client, c, ids[:1], next_step={"type": "sollecito", "date": _day(7)})
        r = test_client.post(f"/api/positions/{ids[0]}/assegno", json={"expected_date": None, "note": "assegno"})
        assert r.status_code == 200, r.text
        step = _todos(test_db_session, c)[0]
        r = test_client.put(f"/api/recovery/customers/{c.id}/actions/{step.id}/complete", params={"outcome": "contacted"})
        assert r.status_code == 409, r.text
        todos = _todos(test_db_session, c)
        assert [t.id for t in todos] == [step.id] and todos[0].completed_at is None

    def test_una_in_incasso_il_contatto_vale_solo_per_le_altre(self, test_client, test_db_session, cliente):
        c, ids = cliente
        _sollecita(test_client, c, ids[:2], next_step={"type": "sollecito", "date": _day(7)})
        assert test_client.post(f"/api/positions/{ids[0]}/assegno", json={"expected_date": None, "note": "assegno"}).status_code == 200
        step = _todos(test_db_session, c)[0]
        r = test_client.put(f"/api/recovery/customers/{c.id}/actions/{step.id}/complete", params={"outcome": "contacted"})
        assert r.status_code == 200, r.text
        test_db_session.expire_all()
        assert test_db_session.get(RecoveryAction, step.id).invoice_ids == [ids[1]]
        assert all(ids[0] not in (t.invoice_ids or []) for t in _todos(test_db_session, c))

"""Link di pagamento Revolut: pagina del cliente, ordini, incasso confermato,
riga «da registrare su FatturaPro». Revolut è finto (tests/fake_revolut.py):
mai la rete, mai dati reali."""
import logging
from datetime import date, datetime, timedelta

import pytest

from backend.connectors.revolut import RevolutClient, signature_ok
from backend.database import (
    ActivityLog, Customer, Invoice, OnlineReceipt, PaymentLink, PaymentOrder, RecoveryCase, RevolutAccount,
)
from backend.engine import online_payments as pay
from tests.fake_revolut import KEY, SECRET, FakeRevolut


@pytest.fixture
def revolut(monkeypatch):
    fake = FakeRevolut()
    monkeypatch.setattr(pay, "RevolutClient", lambda key: RevolutClient(key, transport=fake.transport()))
    return fake


PAGE, SERVER = "https://paga.example.test", "https://server.example.test"


@pytest.fixture
def s(test_db_session, monkeypatch):
    """Una sola sessione anche per i lavori in background; indirizzi finti."""
    from backend import database
    from backend.api import pay as page
    from backend.config import config
    for mod in (database, page):
        monkeypatch.setattr(mod, "get_session_direct", lambda: test_db_session)
    monkeypatch.setattr(test_db_session, "close", lambda: None)
    monkeypatch.setattr(config, "PAYMENT_LINK_URL", PAGE)
    monkeypatch.setattr(config, "PUBLIC_API_URL", SERVER)
    return test_db_session


@pytest.fixture
def client(test_client, s, revolut):
    return test_client


@pytest.fixture
def key_in(client):
    """Chiave incollata: Revolut collegato, link ancora spenti."""
    assert client.post("/api/payments/connect", json={"api_key": KEY}).status_code == 200


@pytest.fixture
def connected(client, key_in):
    assert client.put("/api/payments/settings", json={"links_on": True}).json()["links_on"] is True


def _customer(s, name="Trattoria Alfa Srl", n=2, due=100.0):
    c = Customer(ragione_sociale=name, partita_iva="12345678903", source="shopify", email="alfa@example.test")
    s.add(c)
    s.flush()
    for i in range(n):
        number = 1700 + s.query(Invoice).count()
        s.add(Invoice(invoice_number=f"2026/{number:08d}/SAK - Fattura", amount=due + i, amount_due=due + i, issue_date=date(2026, 10, 1),
                      due_date=date.today() - timedelta(days=20 - i), due_date_source="real", days_overdue=20 - i, customer_id=c.id,
                      customer_name_raw=name, source_platform="fatturapro", source_id=str(number), status="open"))
        s.flush()
    s.commit()
    return c, s.query(Invoice).filter_by(customer_id=c.id).order_by(Invoice.id).all()


def _link(client, c, invoices, channel="whatsapp"):
    r = client.post("/api/payments/links", json={"customer_id": c.id, "invoice_ids": [i.id for i in invoices], "channel": channel})
    assert r.status_code == 200, r.text
    return r.json()


def _label(inv):
    return inv.invoice_number.replace(" - Fattura", "")


def _path(link):
    return "/p/" + link["url"].rsplit("/", 1)[1]


def _press_pay(client, link):
    return client.post(_path(link) + "/paga", follow_redirects=False)


def _pay_all(client, revolut, c, invoices, **kw):
    link = _link(client, c, invoices)
    assert _press_pay(client, link).status_code == 303
    order = revolut.pay(**kw)
    body, headers = revolut.notice(order)
    assert client.post("/api/revolut/webhook", content=body, headers=headers).status_code == 204
    return link


# ── Collegamento ──────────────────────────────────────────────────────

class TestAccount:
    def test_off_until_the_key_is_there(self, client, s):
        c, invoices = _customer(s)
        assert client.get("/api/payments/status").json()["ready"] is False
        assert _link(client, c, invoices) == {"enabled": False, "url": None, "code": None}
        assert s.query(PaymentLink).count() == 0
        assert pay.run_job() == {"skipped": "non collegato"}

    def test_the_key_alone_does_not_turn_the_links_on(self, client, s, key_in):
        """I link ai clienti li accende l'owner, dopo la prova da 1 €."""
        c, invoices = _customer(s)
        status = client.get("/api/payments/status").json()
        assert status["ready"] and status["links_on"] is False and status["emails_on"] is False
        assert _link(client, c, invoices)["enabled"] is False
        assert client.get(f"/api/customers/{c.id}").json()["payment_links"] is False
        client.put("/api/payments/settings", json={"links_on": True})
        assert _link(client, c, invoices)["url"].startswith(PAGE + "/p/")
        assert client.get(f"/api/customers/{c.id}").json()["payment_links"] is True

    def test_without_the_payment_address_everything_stays_off(self, client, s, connected, monkeypatch):
        """Il cliente non deve mai leggere l'indirizzo del server."""
        from backend.config import config
        from backend.engine.online_payments import example_link
        c, invoices = _customer(s)
        client.put("/api/payments/settings", json={"emails_on": True})
        monkeypatch.setattr(config, "PAYMENT_LINK_URL", "")
        assert _link(client, c, invoices) == {"enabled": False, "url": None, "code": None}
        assert client.get("/api/payments/status").json()["links_on"] is False
        assert example_link(s) is None and pay.email_link(s, c, invoices, "k1") is None
        assert client.post("/api/payments/trial").status_code == 409

    def test_the_notices_go_to_the_server_not_to_the_payment_page(self, client, s, key_in, revolut, monkeypatch):
        from backend.config import config
        assert revolut.webhooks[0]["url"] == SERVER + "/api/revolut/webhook"
        client.post("/api/payments/disconnect")
        monkeypatch.setattr(config, "PUBLIC_API_URL", "")
        monkeypatch.setattr(config, "PAYMENT_LINK_URL", "")
        r = client.post("/api/payments/connect", json={"api_key": KEY})
        assert r.status_code == 409 and "PUBLIC_API_URL" in r.json()["detail"] and revolut.webhooks == []

    def test_key_is_checked_encrypted_and_never_shown(self, client, s, revolut, caplog):
        caplog.set_level(logging.DEBUG)
        bad = client.post("/api/payments/connect", json={"api_key": "sk_sbagliata_ma_segreta"})
        assert bad.status_code == 400 and "sbagliata" not in bad.text and s.query(RevolutAccount).count() == 0
        r = client.post("/api/payments/connect", json={"api_key": f"  {KEY}\n"})
        assert r.status_code == 200 and r.json()["ready"] and r.json()["emails_on"] is False
        acc = s.get(RevolutAccount, 1)
        assert KEY not in acc.api_key_enc and SECRET not in acc.webhook_secret_enc
        assert KEY not in r.text + caplog.text and SECRET not in r.text + caplog.text
        assert revolut.webhooks[0]["url"].endswith("/api/revolut/webhook") and "ORDER_COMPLETED" in revolut.webhooks[0]["events"]
        client.post("/api/payments/connect", json={"api_key": KEY})
        assert len(revolut.webhooks) == 1, "ricollegarsi non deve creare doppioni"

    def test_key_without_permissions_says_which_ones(self, client, s, revolut):
        revolut.forbidden = True
        r = client.post("/api/payments/connect", json={"api_key": KEY})
        assert r.status_code == 400 and "Orders e Webhooks" in r.json()["detail"]
        assert pay.account(s) is None

    def test_disconnect_forgets_the_key(self, client, s, connected, revolut):
        c, invoices = _customer(s)
        link = _link(client, c, invoices)
        assert client.post("/api/payments/disconnect").json()["ready"] is False
        assert s.get(RevolutAccount, 1).api_key_enc is None and revolut.webhooks == []
        page = client.get(_path(link)).text
        assert "Paga " not in page and "IBAN" in page

    def test_a_passing_refusal_never_loses_sight_of_a_payment(self, client, s, connected, revolut):
        """Un 403 isolato spegne «Paga» (prudenza) ma gli ordini aperti si
        continuano a rileggere: chi paga intanto viene visto, e tutto si riaccende."""
        c, invoices = _customer(s)
        link = _link(client, c, invoices)
        _press_pay(client, link)
        revolut.forbidden = True
        pay.run_job()
        assert pay.ready(s) is False and "Paga " not in client.get(_path(link)).text
        revolut.forbidden = False
        revolut.pay()
        assert pay.run_job()["completed"] == 1 and pay.ready(s) is True
        s.refresh(invoices[0])
        assert invoices[0].payment_pending == "revolut"

    def test_disconnect_closes_the_open_pages_first(self, client, s, connected, revolut):
        c, invoices = _customer(s)
        _press_pay(client, _link(client, c, invoices))
        revolut.last()["state"] = "processing"
        r = client.post("/api/payments/disconnect")
        assert r.status_code == 409 and "in corso" in r.json()["detail"] and pay.ready(s)
        revolut.last()["state"] = "pending"
        revolut.down = True
        assert client.post("/api/payments/disconnect").status_code == 502 and pay.ready(s)
        revolut.down = False
        assert client.post("/api/payments/disconnect").json()["ready"] is False
        assert revolut.last()["state"] == "cancelled" and s.query(PaymentOrder).one().state == "cancelled"

    def test_only_who_is_logged_in(self, test_client, s):
        from backend.api.auth import verify_token
        from backend.main import app
        app.dependency_overrides.pop(verify_token)
        assert test_client.get("/api/payments/status").status_code in (401, 403)
        for method, path in (("post", "connect"), ("post", "disconnect"), ("put", "settings"), ("post", "links"), ("post", "trial"),
                             ("post", "trial/check"), ("post", "registrations/1/resolve"), ("get", "orders")):
            call = getattr(test_client, method)
            assert (call(f"/api/payments/{path}") if method == "get" else call(f"/api/payments/{path}", json={})).status_code in (401, 403), path

    def test_signature(self):
        fake = FakeRevolut()
        body, h = fake.notice({"id": "x"})
        stamp, sign = h["Revolut-Request-Timestamp"], h["Revolut-Signature"]
        assert signature_ok(SECRET, stamp, sign, body)
        assert not signature_ok("altro", stamp, sign, body) and not signature_ok(SECRET, stamp, sign, body + b" ")
        assert not signature_ok(SECRET, "", sign, body) and not signature_ok(SECRET, stamp, "", body)
        assert not signature_ok(SECRET, stamp, "v1=è", body)
        old_body, old = fake.notice({"id": "x"}, age=3600)
        assert not signature_ok(SECRET, old["Revolut-Request-Timestamp"], old["Revolut-Signature"], old_body)


# ── Prova da 1 € ──────────────────────────────────────────────────────

class TestTrial:
    def test_a_real_euro_without_customers_or_invoices(self, client, s, connected, revolut):
        assert client.get("/api/payments/status").json()["trial"] is None
        t = client.post("/api/payments/trial").json()["trial"]
        order = revolut.last()
        assert t["state"] == "pending" and order["amount"] == 100 and order["redirect_url"] == t["url"] + "?esito=ok"
        assert "Prova del pagamento online" in client.get(_path(t)).text
        assert _press_pay(client, t).headers["location"] == order["checkout_url"]
        assert "Prova" in order["description"] and "recupero" not in str(order).lower()
        assert client.post("/api/payments/trial").json()["trial"]["url"] == t["url"] and len(revolut.orders) == 1
        body, headers = revolut.notice(revolut.pay(fee=21))
        assert client.post("/api/revolut/webhook", content=body, headers=headers).status_code == 204
        done = client.get("/api/payments/status").json()["trial"]
        assert (done["state"], done["method"], done["fee"], done["noticed"], done["url"]) == ("completed", "banca", 0.21, True, None)
        assert "Pagamento ricevuto" in client.get(_path(t)).text and _press_pay(client, t).headers["location"] == _path(t)
        assert s.query(PaymentOrder).count() == s.query(OnlineReceipt).count() == s.query(PaymentLink).count() == 0

    def test_without_the_notice_the_check_finds_it_and_says_so(self, client, s, connected, revolut):
        client.post("/api/payments/trial")
        assert client.post("/api/payments/trial/check").json()["trial"]["state"] == "pending"
        revolut.pay(kind="card")
        done = client.post("/api/payments/trial/check").json()["trial"]
        assert done["state"] == "completed" and done["method"] == "carta" and done["noticed"] is False
        assert client.post("/api/payments/trial").json()["trial"]["state"] == "pending" and len(revolut.orders) == 2

    def test_an_order_of_another_key_does_not_block_a_new_trial(self, client, s, connected, revolut):
        client.post("/api/payments/trial")
        revolut.orders.clear()
        assert client.post("/api/payments/trial").json()["trial"]["state"] == "pending" and len(revolut.orders) == 1

    def test_needs_revolut(self, client, s, connected, revolut):
        client.post("/api/payments/trial")
        revolut.down = True
        assert client.post("/api/payments/trial/check").status_code == 502
        revolut.down = False
        client.post("/api/payments/disconnect")
        assert client.post("/api/payments/trial").status_code == 409
        assert client.get("/api/payments/status").json()["trial"] is None


# ── Link: uno per sollecito ───────────────────────────────────────────

class TestLinks:
    def test_same_until_the_message_goes_then_a_new_one(self, client, s, connected):
        c, invoices = _customer(s)
        first = _link(client, c, invoices)
        assert _link(client, c, invoices[::-1], "email")["url"] == first["url"]
        assert _link(client, c, invoices[:1])["url"] != first["url"], "altre fatture, altro link"
        r = client.post(f"/api/recovery/customers/{c.id}/solleciti", json={
            "invoice_ids": [i.id for i in invoices], "channel": "whatsapp_copy", "payment_link": first["code"]})
        assert r.status_code == 200 and r.json()["registered"]
        assert s.query(PaymentLink).filter_by(code=first["code"]).one().shared_at
        assert _link(client, c, invoices)["url"] != first["url"]

    def test_someone_elses_invoice_is_refused(self, client, s, connected):
        a, mine = _customer(s)
        b, other = _customer(s, "Osteria Beta Srl")
        r = client.post("/api/payments/links", json={"customer_id": a.id, "invoice_ids": [other[0].id]})
        assert r.status_code == 400

    def test_automatic_email_retry_keeps_its_link(self, client, s, connected):
        c, invoices = _customer(s)
        ids = [i.id for i in invoices]
        one = pay.link_for(s, c, ids, "automatica", "piattaforma", origin="email:g1")
        assert pay.link_for(s, c, ids, "automatica", "piattaforma", origin="email:g1").id == one.id
        assert pay.link_for(s, c, ids, "automatica", "piattaforma", origin="email:g2").id != one.id


# ── La pagina del cliente ─────────────────────────────────────────────

class TestPage:
    def test_shows_what_is_due_now(self, client, s, connected):
        c, invoices = _customer(s)
        link = _link(client, c, invoices)
        r = client.get(_path(link))
        assert r.status_code == 200 and "201,00 €" in r.text and "Trattoria Alfa Srl" in r.text
        assert r.headers["cache-control"] == "no-store" and "noindex" in r.headers["x-robots-tag"]
        assert "recupero" not in r.text.lower() and "<script" not in r.text and "IBAN" in r.text
        invoices[0].status = "paid"
        s.commit()
        again = client.get(_path(link)).text
        assert "Paga 101,00 €" in again and f"Già a posto: {_label(invoices[0])}" in again
        assert " - Fattura" not in again, "il numero come lo legge il cliente"

    def test_opened_counts_only_after_the_message_goes(self, client, s, connected):
        """Chi prepara il testo può aprire il link per vederlo: al cliente non
        è ancora arrivato, e la scheda non deve dire «mandato, aperto»."""
        c, invoices = _customer(s)
        link = _link(client, c, invoices)
        assert "Paga 201,00 €" in client.get(_path(link)).text
        assert client.get(f"/api/payments/orders?customer_id={c.id}").json()["links"] == []
        s.query(PaymentLink).one().opens = 2          # aperture contate prima di questa regola
        s.commit()
        client.post(f"/api/recovery/customers/{c.id}/solleciti", json={
            "invoice_ids": [i.id for i in invoices], "channel": "whatsapp_copy", "payment_link": link["code"]})
        opens = lambda: [ln["opens"] for ln in client.get(f"/api/payments/orders?customer_id={c.id}").json()["links"]]
        assert opens() == [0]
        client.get(_path(link))
        assert opens() == [1]

    def test_previews_do_not_count_and_create_nothing(self, client, s, connected, revolut):
        c, invoices = _customer(s)
        link = _link(client, c, invoices)
        r = client.get(_path(link), headers={"User-Agent": "WhatsApp/2.23.20.0"})
        meta = r.text.split("<style>")[0]
        assert "201" not in meta and "Trattoria" not in meta, "l'anteprima non dice né chi né quanto"
        assert s.query(PaymentLink).one().opens == 0 and revolut.orders == {}

    def test_unknown_or_old_link(self, client, s, connected):
        c, invoices = _customer(s)
        link = _link(client, c, invoices)
        for path in ("/p/niente", "/p/" + "A" * 16):
            assert client.get(path).status_code == 404 and client.post(path + "/paga").status_code == 404
        s.query(PaymentLink).one().created_at = datetime.utcnow() - timedelta(days=91)
        s.commit()
        assert client.get(_path(link)).status_code == 404

    def test_names_are_escaped(self, client, s, connected):
        c, invoices = _customer(s, name="<b>Bar & Co</b>")
        page = client.get(_path(_link(client, c, invoices))).text
        assert "&lt;b&gt;Bar &amp; Co&lt;/b&gt;" in page and "<b>Bar" not in page

    def test_pay_goes_to_revolut_with_todays_amounts(self, client, s, connected, revolut):
        c, invoices = _customer(s)
        link = _link(client, c, invoices)
        r = _press_pay(client, link)
        assert r.status_code == 303 and r.headers["location"].startswith("https://checkout.revolut.com/")
        order = revolut.last()
        assert order["amount"] == 20100 and order["currency"] == "EUR" and order["redirect_url"] == link["url"] + "?esito=ok"
        assert _label(invoices[0]) in order["description"] and " - Fattura" not in order["description"]
        assert "recupero" not in str(order).lower() and order["merchant_order_data"]["reference"].startswith("sake-")
        assert _press_pay(client, link).headers["location"] == r.headers["location"], "stesse cifre: stessa pagina"
        assert len(revolut.orders) == 1

    def test_only_one_open_order_for_the_same_invoice(self, client, s, connected, revolut):
        c, invoices = _customer(s)
        _press_pay(client, _link(client, c, invoices))
        first = revolut.last()
        _press_pay(client, _link(client, c, invoices[:1]))
        assert first["state"] == "cancelled" and revolut.last()["amount"] == 10000

    def test_nothing_left_to_pay(self, client, s, connected, revolut):
        c, invoices = _customer(s)
        link = _link(client, c, invoices)
        for i in invoices:
            i.payment_pending = "assegno"
        s.commit()
        assert "Non risulta nulla da pagare" in client.get(_path(link)).text
        assert _press_pay(client, link).headers["location"] == _path(link) and revolut.orders == {}

    def test_revolut_down_says_so_and_offers_the_transfer(self, client, s, connected, revolut):
        c, invoices = _customer(s)
        link = _link(client, c, invoices)
        revolut.down = True
        r = _press_pay(client, link)
        assert r.status_code == 200 and "non risponde" in r.text and "IBAN" in r.text

    def test_payment_address_shows_only_the_payment_page(self, client, s, connected):
        c, invoices = _customer(s)
        link = _link(client, c, invoices)
        host = {"Host": "paga.example.test"}
        assert client.get(_path(link), headers=host).status_code == 200
        assert client.get("/", headers=host).status_code == 404 and client.get("/api/payments/status", headers=host).status_code == 404
        assert client.post("/api/auth/login", json={"username": "x", "password": "y"}, headers=host).status_code == 404
        assert client.get("/p/../api/payments/status", headers=host).status_code == 404
        assert client.post("/api/revolut/webhook", content=b"{}", headers=host).status_code == 401, "gli avvisi passano, se firmati"

    def test_payment_address_answers_the_host_health_check(self, client):
        # Render chiama /health con l'indirizzo dei link (porta compresa): un 404 ferma ogni pubblicazione.
        for host in ({"Host": "paga.example.test"}, {"Host": "paga.example.test:10000"}):
            r = client.get("/health", headers=host)
            assert r.status_code == 200 and r.json() == {"status": "ok"}
            assert client.get("/api/health", headers=host).status_code == 404
            assert client.get("/health/", headers=host).status_code == 404
            assert client.get("/health/../api/payments/status", headers=host).status_code == 404


# ── La banca per prima ────────────────────────────────────────────────

PUBLIC = "pk_prova_mai_vera_1234567890"


@pytest.fixture
def bank_first(client, connected):
    assert client.put("/api/payments/settings", json={"public_key": f" {PUBLIC} "}).json()["bank_first"] is True


class TestBankFirst:
    def test_the_secret_key_can_never_reach_the_page(self, client, s, connected):
        for wrong in (KEY, "sk_altra_chiave_segreta", 'pk_"><script>alert(1)</script>', "qualcosa"):
            r = client.put("/api/payments/settings", json={"public_key": wrong})
            assert r.status_code == 400 and "pk_" in r.json()["detail"] and wrong not in r.text
        assert "segreta" in client.put("/api/payments/settings", json={"public_key": KEY}).json()["detail"]
        assert pay.bank_key(s) is None and client.get("/api/payments/status").json()["bank_first"] is False

    def test_bank_then_card_and_only_revolut_scripts(self, client, s, bank_first):
        c, invoices = _customer(s)
        link = _link(client, c, invoices)
        r = client.get(_path(link))
        assert r.text.index("Paga 201,00 € dalla banca") < r.text.index("Paga con carta") and PUBLIC in r.text
        policy = r.headers["content-security-policy"]
        nonce = policy.split("'nonce-")[1].split("'")[0]
        assert f'<script nonce="{nonce}">' in r.text and "script-src 'nonce-" in policy and "unsafe-eval" not in policy
        assert r.headers["referrer-policy"] == "strict-origin" and r.headers["cache-control"] == "no-store"
        assert nonce not in client.get(_path(link)).text
        assert client.put("/api/payments/settings", json={"public_key": ""}).json()["bank_first"] is False
        assert "<script" not in client.get(_path(link)).text

    def test_bank_and_card_share_the_same_order(self, client, s, bank_first, revolut):
        c, invoices = _customer(s)
        link = _link(client, c, invoices)
        asked = client.post(_path(link) + "/paga", headers={"Accept": "application/json"})
        assert asked.json() == {"token": revolut.last()["token"]} and asked.headers["cache-control"] == "no-store"
        assert _press_pay(client, link).headers["location"] == revolut.last()["checkout_url"] and len(revolut.orders) == 1

    def test_a_bank_that_does_not_work_is_explained_and_the_card_comes_first(self, client, s, bank_first, revolut):
        c, invoices = _customer(s)
        link = _link(client, c, invoices)
        page = client.get(_path(link)).text
        assert 'id="aiuto-banca"' in page and "non supporta il collegamento diretto" in page and "Alcune banche" not in page
        back = client.get(_path(link) + "?esito=banca").text
        assert "Alcune banche non supportano il collegamento diretto" in back and "bonifico qui sotto" in back
        assert back.index("Paga 201,00 € con carta") < back.index("Riprova dalla banca")
        # ha pagato davvero: niente scuse, si dice che è arrivato
        _press_pay(client, link)
        revolut.pay()
        paid = client.get(_path(link) + "?esito=banca").text
        assert "Pagamento ricevuto" in paid and "Alcune banche" not in paid and "Paga " not in paid

    def test_the_explanation_needs_the_bank_button_and_reaches_the_trial(self, client, s, connected):
        c, invoices = _customer(s)
        link = _link(client, c, invoices)
        assert "collegamento diretto" not in client.get(_path(link) + "?esito=banca").text
        client.put("/api/payments/settings", json={"public_key": PUBLIC})
        url = client.post("/api/payments/trial").json()["trial"]["url"]
        assert "Alcune banche" in client.get(url[url.index("/p/"):] + "?esito=banca").text

    def test_nothing_to_pay_and_revolut_down(self, client, s, bank_first, revolut):
        c, invoices = _customer(s)
        link = _link(client, c, invoices)
        ask = lambda: client.post(_path(link) + "/paga", headers={"Accept": "application/json"})
        revolut.down = True
        assert ask().status_code == 502
        revolut.down = False
        for i in invoices:
            i.payment_pending = "assegno"
        s.commit()
        assert ask().json() == {"token": None} and "<script" not in client.get(_path(link)).text


class TestLateFee:
    """Revolut scrive la commissione a incasso regolato, non alla conferma."""

    def test_read_again_until_it_is_there(self, client, s, connected, revolut):
        c, invoices = _customer(s)
        _pay_all(client, revolut, c, invoices, fee=None, at=datetime.utcnow().isoformat() + "Z")
        order = s.query(PaymentOrder).one()
        assert order.state == "completed" and order.fee_cents is None
        later = datetime.utcnow() + timedelta(hours=7)
        pay.poll(s, later)
        assert order.fee_cents is None
        revolut.late_fees = [{"type": "acquiring", "amount": 221, "currency": "EUR"}]
        pay.poll(s, later + timedelta(hours=1))
        assert order.fee_cents is None, "si rilegge ogni sei ore, non a ogni giro"
        pay.poll(s, later + timedelta(hours=7))
        assert order.fee_cents == 221 and s.query(OnlineReceipt).count() == 2
        asked = len(revolut.requests)
        pay.poll(s, later + timedelta(hours=20))
        assert len(revolut.requests) == asked

    def test_the_trial_too(self, client, s, connected, revolut):
        client.post("/api/payments/trial")
        revolut.pay(kind="card", fee=None, at=datetime.utcnow().isoformat() + "Z")
        done = client.post("/api/payments/trial/check").json()["trial"]
        assert done["state"] == "completed" and done["fee"] is None
        revolut.late_fees = [{"type": "acquiring", "amount": 21, "currency": "EUR"}]
        pay.poll(s, datetime.utcnow() + timedelta(hours=7))
        after = client.get("/api/payments/status").json()["trial"]
        assert after["fee"] == 0.21 and after["completed_at"] == done["completed_at"]


# ── Il pagamento arriva ───────────────────────────────────────────────

class TestPaid:
    def test_reminders_stop_and_a_person_registers_it_on_fatturapro(self, client, s, connected, revolut):
        c, invoices = _customer(s)
        link = _pay_all(client, revolut, c, invoices)
        for inv in invoices:
            s.refresh(inv)
            assert inv.payment_pending == "revolut" and inv.status == "open"
        from backend.engine.reminder_email import skip_reason
        assert skip_reason(invoices[0], c) == "in_incasso"
        order = s.query(PaymentOrder).one()
        assert (order.state, order.method, order.fee_cents) == ("completed", "banca", 150)
        assert [r.status for r in s.query(OnlineReceipt).all()] == ["da_registrare"] * 2
        page = client.get(_path(link)).text
        assert "Pagamento ricevuto" in page and "Paga " not in page
        item = client.get(f"/api/customers/{c.id}").json()["invoices"]["items"][0]
        assert item["in_incasso"] and item["paid_online"]
        listed = client.get(f"/api/payments/orders?customer_id={c.id}").json()
        assert listed["orders"][0]["amount"] == 201.0 and listed["summary"] == {"to_register": 2, "to_check": 0}
        assert listed["orders"][0]["registrations"][0]["invoice_number"] == _label(invoices[0])
        # non si sollecita più: il backend rifiuta
        r = client.post(f"/api/recovery/customers/{c.id}/solleciti", json={"invoice_ids": [invoices[0].id], "channel": "whatsapp_copy"})
        assert r.status_code == 200 and r.json()["registered"] is False

    def test_when_the_sync_sees_it_closed_the_row_is_done_by_itself(self, client, s, connected, revolut):
        c, invoices = _customer(s, n=2)
        _pay_all(client, revolut, c, invoices)
        inv = invoices[0]
        # ciò che fa il sync dopo due letture senza la fattura in «Da incassare»
        inv.amount_due_at_paid, inv.paid_at, inv.status, inv.payment_pending, inv.amount_due = inv.amount_due, datetime.utcnow(), "paid", None, 0
        s.commit()
        pay.run_job()
        first, second = s.query(OnlineReceipt).order_by(OnlineReceipt.invoice_id).all()
        assert (first.status, second.status) == ("fatta", "da_registrare") and first.done_at
        assert client.get("/api/payments/status").json()["registrations"] == {"to_register": 1, "to_check": 0}

    def test_vanished_from_fatturapro_is_not_asked(self, client, s, connected, revolut):
        """Sparita da «Da incassare» ma non ancora confermata pagata: quasi certamente saldata."""
        c, invoices = _customer(s)
        invoices[0].missing_streak = 1
        s.commit()
        link = _link(client, c, invoices)
        page = client.get(_path(link)).text
        assert "Paga 101,00 €" in page and f"Già a posto: {_label(invoices[0])}" in page
        _press_pay(client, link)
        assert revolut.last()["amount"] == 10100

    def test_vanished_after_the_order_was_opened_needs_a_person(self, client, s, connected, revolut):
        c, invoices = _customer(s)
        _press_pay(client, _link(client, c, invoices))
        invoices[0].missing_streak = 1
        s.commit()
        revolut.pay()
        pay.run_job()
        first, second = s.query(OnlineReceipt).order_by(OnlineReceipt.invoice_id).all()
        assert first.status == "da_verificare" and "due volte" in first.message and second.status == "da_registrare"

    def test_vanished_meanwhile_closes_the_open_page(self, client, s, connected, revolut):
        c, invoices = _customer(s, n=1)
        _press_pay(client, _link(client, c, invoices))
        invoices[0].missing_streak = 1
        s.commit()
        pay.poll(s)
        assert revolut.last()["state"] == "cancelled"

    def test_voided_after_the_payment_needs_a_person(self, client, s, connected, revolut):
        from backend.api.sync import _void_invoice
        c, invoices = _customer(s, n=1)
        _pay_all(client, revolut, c, invoices)
        s.query(PaymentOrder).one().notified_at = datetime.utcnow()
        assert _void_invoice(s, invoices[0], "scartata dallo SDI")
        s.commit()
        r = s.query(OnlineReceipt).one()
        assert r.status == "da_verificare" and "annullata" in r.message
        assert s.query(PaymentOrder).one().notified_at is None, "serve un nuovo avviso interno"
        assert pay.settle_from_scadenzario(s) == 0

    def test_notice_twice_counts_once_and_forged_ones_never(self, client, s, connected, revolut):
        c, invoices = _customer(s)
        _press_pay(client, _link(client, c, invoices))
        order = revolut.pay()
        body, headers = revolut.notice(order, secret="di-un-altro")
        assert client.post("/api/revolut/webhook", content=body, headers=headers).status_code == 401
        assert client.post("/api/revolut/webhook", content=body).status_code == 401
        s.refresh(invoices[0])
        assert invoices[0].payment_pending is None
        body, headers = revolut.notice(order)
        for _ in range(2):
            assert client.post("/api/revolut/webhook", content=body, headers=headers).status_code == 204
        assert s.query(OnlineReceipt).count() == 2
        assert s.query(ActivityLog).filter_by(action="pagamento_online").count() == 1

    def test_a_notice_alone_is_not_a_payment(self, client, s, connected, revolut):
        """L'avviso dice «completato» ma l'ordine riletto da Revolut no: non si tocca nulla."""
        c, invoices = _customer(s)
        _press_pay(client, _link(client, c, invoices))
        body, headers = revolut.notice(revolut.last())
        client.post("/api/revolut/webhook", content=body, headers=headers)
        s.refresh(invoices[0])
        assert invoices[0].payment_pending is None and s.query(OnlineReceipt).count() == 0

    def test_other_revolut_orders_are_ignored(self, client, s, connected, revolut):
        body, headers = revolut.notice({"id": "ordine-di-un-altro-negozio"})
        assert client.post("/api/revolut/webhook", content=body, headers=headers).status_code == 204
        assert s.query(PaymentOrder).count() == 0

    def test_lost_notice_is_picked_up_by_the_clock(self, client, s, connected, revolut):
        c, invoices = _customer(s)
        _press_pay(client, _link(client, c, invoices))
        revolut.pay()
        assert pay.run_job() == {"checked": 1, "completed": 1}
        s.refresh(invoices[0])
        assert invoices[0].payment_pending == "revolut"

    def test_bank_still_confirming(self, client, s, connected, revolut):
        c, invoices = _customer(s)
        link = _link(client, c, invoices)
        _press_pay(client, link)
        revolut.last()["state"] = "processing"
        page = client.get(_path(link)).text
        assert "Pagamento in corso" in page and "Paga " not in page
        from backend.engine.reminder_email import skip_reason
        assert skip_reason(invoices[0], c) == "pagamento_in_corso"
        assert _press_pay(client, link).headers["location"] == _path(link) and len(revolut.orders) == 1
        revolut.last()["state"] = "failed"
        assert "Paga 201,00 €" in client.get(_path(link)).text

    def test_the_example_link_opens_a_page_without_anyones_data(self, client, s, connected):
        r = client.get("/p/esempio")
        assert r.status_code == 200 and "Link di esempio" in r.text and "€" not in r.text

    def test_no_second_order_while_the_first_can_still_be_paid(self, client, s, connected, revolut, monkeypatch):
        c, invoices = _customer(s)
        _press_pay(client, _link(client, c, invoices))
        other = _link(client, c, invoices[:1])
        real = RevolutClient.cancel_order

        def refuse(self, order_id):
            raise pay.RevolutError("HTTP 429", "rete")

        monkeypatch.setattr(RevolutClient, "cancel_order", refuse)
        r = _press_pay(client, other)
        assert r.status_code == 200 and "non risponde" in r.text and len(revolut.orders) == 1
        monkeypatch.setattr(RevolutClient, "cancel_order", real)
        assert _press_pay(client, other).status_code == 303
        assert [o["state"] for o in revolut.orders.values()] == ["cancelled", "pending"]

    def test_paid_elsewhere_meanwhile_closes_the_open_page(self, client, s, connected, revolut):
        c, invoices = _customer(s)
        _press_pay(client, _link(client, c, invoices))
        invoices[0].status = "paid"
        s.commit()
        pay.poll(s)
        assert revolut.last()["state"] == "cancelled"

    def test_paid_twice_is_flagged_not_registered(self, client, s, connected, revolut):
        c, invoices = _customer(s)
        _press_pay(client, _link(client, c, invoices))
        invoices[0].status, invoices[0].paid_at = "paid", datetime.utcnow()
        s.commit()
        revolut.pay()
        pay.run_job()
        first, second = s.query(OnlineReceipt).order_by(OnlineReceipt.invoice_id).all()
        assert first.status == "da_verificare" and "due volte" in first.message and second.status == "da_registrare"
        assert pay.settle_from_scadenzario(s) == 0, "una riga da verificare non si chiude da sola"

    def test_two_payments_online_refunding_one_keeps_the_invoice_paid(self, client, s, connected, revolut):
        c, invoices = _customer(s, n=1)
        _pay_all(client, revolut, c, invoices)
        first = s.query(PaymentOrder).one()
        # un secondo ordine pagato sulla stessa fattura (non dovrebbe succedere: se succede, si vede)
        s.add(PaymentOrder(link_id=first.link_id, customer_id=c.id, revolut_id="doppio", amount_cents=first.amount_cents,
                           invoices=first.invoices, state="pending"))
        s.commit()
        revolut.orders["doppio"] = {**revolut.last(), "id": "doppio"}
        pay.run_job()
        one, two = s.query(OnlineReceipt).order_by(OnlineReceipt.id).all()
        assert (one.status, two.status) == ("da_registrare", "da_verificare") and "due volte" in two.message
        shown = client.get(f"/api/payments/orders?customer_id={c.id}").json()["orders"][0]["registrations"][0]
        assert shown["id"] == two.id and shown["already_covered"]
        url = f"/api/payments/registrations/{two.id}/resolve"
        assert client.post(url, json={"how": "rilascia"}).json()["status"] == "rimborsata"
        s.refresh(invoices[0])
        assert invoices[0].payment_pending == "revolut", "c'è ancora il primo pagamento: non si sollecita"
        assert client.post(f"/api/payments/registrations/{one.id}/resolve", json={"how": "rilascia"}).status_code == 200
        s.refresh(invoices[0])
        assert invoices[0].payment_pending is None and invoices[0].payment_pending_at is None
        assert not pay.has_online_payment(s, invoices[0].id)

    def test_amount_changed_meanwhile_needs_a_person(self, client, s, connected, revolut):
        c, invoices = _customer(s, n=1)
        _press_pay(client, _link(client, c, invoices))
        invoices[0].amount_due = 60.0
        s.commit()
        revolut.pay()
        pay.run_job()
        r = s.query(OnlineReceipt).one()
        assert r.status == "da_verificare" and "100,00 €" in r.message and "60,00 €" in r.message
        s.refresh(invoices[0])
        assert invoices[0].payment_pending == "revolut", "ha pagato: comunque non lo si sollecita"

    def test_person_decides(self, client, s, connected, revolut):
        c, invoices = _customer(s, n=3)
        _pay_all(client, revolut, c, invoices)
        rows = s.query(OnlineReceipt).order_by(OnlineReceipt.id).all()
        rows[1].status = "da_verificare"
        s.commit()
        url = "/api/payments/registrations/{}/resolve"
        assert client.post(url.format(rows[0].id), json={"how": "a_mano"}).json()["status"] == "fatta"
        assert client.post(url.format(rows[1].id), json={"how": "a_mano"}).json()["status"] == "fatta"
        assert client.post(url.format(rows[2].id), json={"how": "rilascia"}).status_code == 200
        assert client.post(url.format(rows[2].id), json={"how": "a_mano"}).status_code == 409
        assert client.post(url.format(rows[0].id), json={"how": "rilascia"}).status_code == 409, "già sistemata"
        s.query(OnlineReceipt).filter_by(id=rows[0].id).update({"status": "da_verificare"})
        s.commit()
        assert client.post(url.format(rows[0].id), json={"how": "riprova"}).status_code == 400, "su Sake non c'è nulla da riprovare"
        assert client.post(url.format(999), json={"how": "a_mano"}).status_code == 404
        for inv in invoices:
            s.refresh(inv)
        assert [i.payment_pending for i in invoices] == ["revolut", "revolut", None]
        assert s.query(RecoveryCase).filter_by(customer_id=c.id, status="open").count() == 1

    def test_cheque_buttons_do_not_apply(self, client, s, connected, revolut):
        c, invoices = _customer(s, n=1)
        _pay_all(client, revolut, c, invoices)
        i = invoices[0].id
        assert client.post(f"/api/positions/{i}/assegno", json={"method": "assegno"}).status_code == 409
        assert client.post(f"/api/positions/{i}/assegno/insoluto", json={}).status_code == 409
        assert client.delete(f"/api/positions/{i}/assegno").status_code == 409
        s.refresh(invoices[0])
        assert invoices[0].payment_pending == "revolut"

    def test_reopened_on_fatturapro_says_online_not_cheque(self, client, s, connected, revolut):
        from backend.api.sync import _flag_reopened_after_payment
        from backend.engine.overdue import is_suspect_bounce
        c, invoices = _customer(s, n=2)
        _pay_all(client, revolut, c, invoices[:1])
        inv, cheque = invoices
        cheque.payment_pending_at = datetime.utcnow()        # un assegno, poi chiusa dal sync
        for i in invoices:
            i.status, i.payment_pending = "paid", None
        s.commit()
        assert pay.settle_from_scadenzario(s) == 1
        for i in invoices:                                   # FatturaPro le riapre
            i.status = "open"
            _flag_reopened_after_payment(s, i)
        s.commit()
        assert inv.bounced_note == pay.REOPEN_NOTE and pay.paid_online(inv) and is_suspect_bounce(inv)
        from backend.engine.reminder_email import skip_reason
        assert skip_reason(inv, c) == "riaperta_dopo_pagamento" and skip_reason(cheque, c) != "riaperta_dopo_pagamento"
        assert "assegno" in cheque.bounced_note and not pay.paid_online(cheque)
        assert [a.action for a in s.query(ActivityLog).filter(ActivityLog.action.in_(("online_riaperta", "assegno_sospetto_insoluto"))).order_by(ActivityLog.id)] == ["online_riaperta", "assegno_sospetto_insoluto"]
        assert client.post(f"/api/positions/{inv.id}/assegno/insoluto", json={}).status_code == 409
        assert client.delete(f"/api/positions/{inv.id}/assegno").status_code == 200, "«non è un insoluto» toglie il sospetto"

    def test_system_alerts_tell_online_from_cheques(self, client, s, connected, revolut, monkeypatch):
        c, invoices = _customer(s, n=2)
        _pay_all(client, revolut, c, invoices)
        rows = s.query(OnlineReceipt).order_by(OnlineReceipt.id).all()
        rows[0].status = "da_verificare"
        invoices[1].payment_pending_expected = date.today() - timedelta(days=1)
        s.commit()
        from backend.api import system
        monkeypatch.setattr(system, "get_session_direct", lambda: s)
        alerts = client.get("/api/system").json()["alerts"]
        online = [a["message"] for a in alerts if a["component"] == "pagamenti online"]
        assert len(online) == 3 and not [a for a in alerts if a["component"] == "assegni"], alerts

    def test_merging_customers_moves_links_and_payments(self, client, s, connected, revolut):
        from backend.engine.merge import merge_customers
        a, mine = _customer(s)
        b, _ = _customer(s, "Trattoria Alfa S.r.l.", n=1)
        link = _pay_all(client, revolut, a, mine)
        merge_customers(s, b, a)
        s.commit()
        assert s.query(PaymentOrder).one().customer_id == b.id and s.query(PaymentLink).one().customer_id == b.id
        assert client.get(_path(link)).status_code == 200


# ── Avviso interno ────────────────────────────────────────────────────

class TestNotice:
    class Mailer:
        def __init__(self):
            self.sent = []

        def send(self, **kw):
            self.sent.append(kw)

    def test_one_email_per_payment_and_one_more_if_it_goes_wrong(self, client, s, connected, revolut, monkeypatch):
        from backend.engine import reminder_email, stuck_alert
        monkeypatch.setattr(reminder_email, "resolve_mode", lambda cfg: (reminder_email.MODE_REALE, None))
        monkeypatch.setattr(stuck_alert, "recipients", lambda: ["avvisi@example.test"])
        monkeypatch.setattr(pay, "announce", lambda session, mailer=None: 0)
        c, invoices = _customer(s, n=1)
        _pay_all(client, revolut, c, invoices)
        monkeypatch.undo()
        monkeypatch.setattr(reminder_email, "resolve_mode", lambda cfg: (reminder_email.MODE_REALE, None))
        monkeypatch.setattr(stuck_alert, "recipients", lambda: ["avvisi@example.test"])
        mailer = self.Mailer()
        assert pay.announce(s, mailer) == 1 and pay.announce(s, mailer) == 0
        msg = mailer.sent[0]
        assert msg["to"] == ["avvisi@example.test"] and msg["subject"] == "Pagamento online da Trattoria Alfa Srl: 100,00 € (da registrare)"
        assert f"- n. {_label(invoices[0])}, 100,00 €: da registrare su FatturaPro" in msg["text"]
        assert "dalla sua banca" in msg["text"] and f"https://recupero.sakecompany.com/customers/{c.id}" in msg["text"]
        assert " - Fattura" not in msg["text"] and "OneClick" not in msg["text"]
        from backend.api.sync import _void_invoice
        _void_invoice(s, invoices[0], "eliminata")
        s.commit()
        assert pay.announce(s, mailer) == 1 and "DA VERIFICARE. La fattura è stata annullata" in mailer.sent[1]["text"]
        assert "(da verificare)" in mailer.sent[1]["subject"]
        assert mailer.sent[0]["idempotency_key"] != mailer.sent[1]["idempotency_key"]

    def test_a_refused_notice_does_not_hold_the_others(self, client, s, connected, revolut, monkeypatch):
        from backend.engine import reminder_email, stuck_alert
        real = pay.announce
        monkeypatch.setattr(pay, "announce", lambda session, mailer=None: 0)
        a, first = _customer(s, n=1)
        b, second = _customer(s, "Osteria Beta Srl", n=1)
        _pay_all(client, revolut, a, first)
        _pay_all(client, revolut, b, second)
        monkeypatch.setattr(reminder_email, "resolve_mode", lambda cfg: (reminder_email.MODE_REALE, None))
        monkeypatch.setattr(stuck_alert, "recipients", lambda: ["avvisi@example.test"])

        class Picky(self.Mailer):
            def send(self, **kw):
                if "Alfa" in kw["subject"]:
                    raise RuntimeError("409")
                super().send(**kw)

        picky, mailer = Picky(), self.Mailer()
        assert real(s, picky) == 1 and "Beta" in picky.sent[0]["subject"]
        assert real(s, mailer) == 1 and "Alfa" in mailer.sent[0]["subject"]

import hashlib
import hmac
import pytest
from fastapi.testclient import TestClient

import main

SECRET = "test_secret"


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))  # a fresh database per test
    monkeypatch.setenv("RAZORPAY_KEY_ID", "rzp_test_key")
    monkeypatch.setenv("RAZORPAY_KEY_SECRET", SECRET)
    monkeypatch.setenv("PRICE_PAISE", "4900")
    monkeypatch.delenv("GST_RATE", raising=False)


def sign(order_id, payment_id, secret=SECRET):
    return hmac.new(secret.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()


ORDER = {"id": "order_1", "amount": 4900, "currency": "INR", "notes": {"product": "dokam_pro_lifetime"}}
PAID = {"id": "pay_1", "order_id": "order_1", "amount": 4900, "currency": "INR",
        "status": "captured", "created_at": 1764400000}


def fake_razorpay(records):
    calls = []

    def _call(method, path, **kwargs):
        calls.append((method, path, kwargs))
        if method == "POST" and path == "/orders":
            return {"id": "order_new", "amount": kwargs["json"]["amount"], "currency": "INR"}
        return records[path]

    _call.calls = calls
    return _call


@pytest.fixture
def client():
    return TestClient(main.app)


def test_order_is_49_rupees_and_returns_only_public_key(client, monkeypatch):
    fake = fake_razorpay({})
    monkeypatch.setattr(main, "razorpay", fake)
    r = client.post("/pro/order", json={"install_id": "abc"})
    assert r.status_code == 200
    assert r.json() == {"order_id": "order_new", "amount": 4900, "currency": "INR", "key_id": "rzp_test_key"}
    sent = fake.calls[0][2]["json"]
    assert sent["amount"] == 4900 and sent["notes"]["product"] == "dokam_pro_lifetime"
    assert SECRET not in r.text


def test_verify_grants_pro(client, monkeypatch):
    monkeypatch.setattr(main, "razorpay", fake_razorpay({"/payments/pay_1": PAID, "/orders/order_1": ORDER}))
    r = client.post("/pro/verify", json={"order_id": "order_1", "payment_id": "pay_1",
                                         "signature": sign("order_1", "pay_1")})
    assert r.status_code == 200 and r.json() == {"pro": True, "payment_id": "pay_1"}


def test_verify_rejects_forged_signature(client, monkeypatch):
    monkeypatch.setattr(main, "razorpay", fake_razorpay({"/payments/pay_1": PAID, "/orders/order_1": ORDER}))
    r = client.post("/pro/verify", json={"order_id": "order_1", "payment_id": "pay_1",
                                         "signature": sign("order_1", "pay_1", "wrong")})
    assert r.status_code == 400


@pytest.mark.parametrize("change", [
    {"status": "authorized"}, {"status": "refunded"}, {"amount": 100},
    {"currency": "USD"}, {"order_id": "order_other"},
])
def test_verify_rejects_unpaid_or_wrong_payment(client, monkeypatch, change):
    monkeypatch.setattr(main, "razorpay", fake_razorpay(
        {"/payments/pay_1": {**PAID, **change}, "/orders/order_1": ORDER}))
    r = client.post("/pro/verify", json={"order_id": "order_1", "payment_id": "pay_1",
                                         "signature": sign("order_1", "pay_1")})
    assert r.status_code == 402


def test_verify_rejects_order_for_other_product(client, monkeypatch):
    monkeypatch.setattr(main, "razorpay", fake_razorpay(
        {"/payments/pay_1": PAID, "/orders/order_1": {**ORDER, "notes": {"product": "other"}}}))
    r = client.post("/pro/verify", json={"order_id": "order_1", "payment_id": "pay_1",
                                         "signature": sign("order_1", "pay_1")})
    assert r.status_code == 402


def test_restore(client, monkeypatch):
    monkeypatch.setattr(main, "razorpay", fake_razorpay({"/payments/pay_1": PAID, "/orders/order_1": ORDER}))
    assert client.post("/pro/restore", json={"payment_id": " pay_1 "}).json() == {"pro": True}
    assert client.post("/pro/restore", json={"payment_id": "order_1"}).status_code == 400


def test_restore_refunded_is_not_pro(client, monkeypatch):
    monkeypatch.setattr(main, "razorpay", fake_razorpay(
        {"/payments/pay_1": {**PAID, "status": "refunded"}, "/orders/order_1": ORDER}))
    assert client.post("/pro/restore", json={"payment_id": "pay_1"}).json() == {"pro": False}


def test_legal_pages_are_served(client):
    import build_legal_site
    build_legal_site.build()
    import importlib
    importlib.reload(main)
    c = TestClient(main.app)
    for page in ["terms", "privacy", "security", "refund", "delivery", "contact", "help"]:
        r = c.get(f"/legal/{page}.html")
        assert r.status_code == 200 and "<h1>" in r.text, page
        assert "{{" not in r.text, f"unfilled placeholder in {page}"
    assert c.get("/legal/").status_code == 200


# ---------- Admin panel, promo codes, access codes ----------

@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_PASSWORD", "correct-horse-battery")
    return tmp_path


def login(client):
    r = client.post("/admin/api/login", json={"password": "correct-horse-battery"})
    assert r.status_code == 200
    return {"Authorization": "Bearer " + r.json()["token"]}


def test_admin_needs_login(client, data_dir):
    assert client.get("/admin/api/state").status_code == 401
    assert client.post("/admin/api/login", json={"password": "nope"}).status_code == 401


def test_price_change_is_live_in_config_and_orders(client, data_dir, monkeypatch):
    h = login(client)
    assert client.put("/admin/api/price", json={"paise": 9900}, headers=h).status_code == 200
    assert client.get("/pro/config").json()["price_paise"] == 9900
    fake = fake_razorpay({})
    monkeypatch.setattr(main, "razorpay", fake)
    assert client.post("/pro/order", json={}).json()["amount"] == 9900


def test_promo_discount_and_single_count(client, data_dir, monkeypatch):
    h = login(client)
    client.post("/admin/api/promos", json={"code": "half", "kind": "percent", "value": 50, "max_uses": 1}, headers=h)
    assert client.post("/pro/promo", json={"code": "HALF"}).json()["amount_paise"] == 2450
    order = {"id": "order_p", "amount": 2450, "currency": "INR",
             "notes": {"product": "dokam_pro_lifetime", "promo": "HALF", "install_id": "x"}}
    pay = {"id": "pay_p", "order_id": "order_p", "amount": 2450, "currency": "INR", "status": "captured"}
    monkeypatch.setattr(main, "razorpay", fake_razorpay({"/payments/pay_p": pay, "/orders/order_p": order}))
    body = {"order_id": "order_p", "payment_id": "pay_p", "signature": sign("order_p", "pay_p")}
    assert client.post("/pro/verify", json=body).json()["pro"] is True
    assert client.post("/pro/verify", json=body).json()["pro"] is True  # repeat: counted once
    promo = client.get("/admin/api/state", headers=h).json()["promos"][0]
    assert promo["used"] == 1
    # Used up: no longer valid.
    assert client.post("/pro/promo", json={"code": "HALF"}).json()["valid"] is False


def test_access_code_unlocks_once_per_code_but_same_phone_again(client, data_dir):
    h = login(client)
    code = client.post("/admin/api/codes", json={"count": 1, "max_uses": 1}, headers=h).json()["codes"][0]
    assert client.post("/pro/redeem", json={"code": code, "install_id": "phone1"}).json()["pro"] is True
    assert client.post("/pro/redeem", json={"code": code.lower(), "install_id": "phone1"}).json()["pro"] is True
    assert client.post("/pro/redeem", json={"code": code, "install_id": "phone2"}).json()["pro"] is False
    client.patch(f"/admin/api/codes/{code}", json={"active": False}, headers=h)
    assert client.post("/pro/redeem", json={"code": code, "install_id": "phone1"}).json()["pro"] is False


def test_hundred_percent_promo_is_refused(client, data_dir):
    h = login(client)
    r = client.post("/admin/api/promos", json={"code": "FREE", "kind": "percent", "value": 100}, headers=h)
    assert r.status_code == 400

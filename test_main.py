import hashlib
import hmac
import time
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


# ---------- Subscriptions ----------

def sub_fake(sub):
    calls = []

    def _call(method, path, **kwargs):
        calls.append((method, path, kwargs))
        if method == "POST" and path == "/plans":
            return {"id": "plan_m"}
        if method == "POST" and path == "/subscriptions":
            return {"id": "sub_1", **kwargs["json"]}
        return sub

    _call.calls = calls
    return _call


SUB = {"id": "sub_1", "status": "active", "current_end": 9_999_999_999,
       "notes": {"product": "dokam_pro_subscription", "plan": "monthly", "install_id": "abc"}}


def test_config_lists_plans(client):
    c = client.get("/pro/config").json()
    assert [p["id"] for p in c["plans"]] == ["monthly", "yearly"]
    assert c["plans"][0]["price_label"] == "₹49" and c["lifetime"] is True


def test_subscribe_makes_plan_once_and_subscription(client, monkeypatch):
    fake = sub_fake(SUB)
    monkeypatch.setattr(main, "razorpay", fake)
    r1 = client.post("/pro/subscribe", json={"install_id": "abc", "plan": "monthly"}).json()
    client.post("/pro/subscribe", json={"install_id": "abc", "plan": "monthly"})
    assert r1["subscription_id"] == "sub_1" and r1["key_id"] == "rzp_test_key"
    assert [c[1] for c in fake.calls].count("/plans") == 1  # plan reused at the same price
    body = fake.calls[1][2]["json"]
    assert body["plan_id"] == "plan_m" and body["notes"]["plan"] == "monthly"


def test_sub_verify_checks_signature_and_grants(client, monkeypatch):
    monkeypatch.setattr(main, "razorpay", sub_fake(SUB))
    bad = client.post("/pro/subscription/verify",
                      json={"subscription_id": "sub_1", "payment_id": "pay_9", "signature": "x"})
    assert bad.status_code == 400
    sig = hmac.new(SECRET.encode(), b"pay_9|sub_1", hashlib.sha256).hexdigest()
    ok = client.post("/pro/subscription/verify",
                     json={"subscription_id": "sub_1", "payment_id": "pay_9", "signature": sig}).json()
    assert ok["pro"] is True and ok["plan"] == "monthly"


def test_cancelled_keeps_pro_until_period_end_then_stops(client, monkeypatch):
    live = dict(SUB, status="cancelled", current_end=9_999_999_999)
    monkeypatch.setattr(main, "razorpay", sub_fake(live))
    assert client.post("/pro/subscription/status", json={"subscription_id": "sub_1"}).json()["pro"] is True
    ended = dict(SUB, status="cancelled", current_end=1)
    monkeypatch.setattr(main, "razorpay", sub_fake(ended))
    assert client.post("/pro/subscription/status", json={"subscription_id": "sub_1"}).json()["pro"] is False


def test_webhook_needs_signature(client, monkeypatch):
    monkeypatch.setenv("RAZORPAY_WEBHOOK_SECRET", "whsec")
    import json as j
    raw = j.dumps({"event": "subscription.charged",
                   "payload": {"subscription": {"entity": SUB}}}).encode()
    assert client.post("/razorpay/webhook", content=raw,
                       headers={"x-razorpay-signature": "nope"}).status_code == 400
    sig = hmac.new(b"whsec", raw, hashlib.sha256).hexdigest()
    assert client.post("/razorpay/webhook", content=raw,
                       headers={"x-razorpay-signature": sig}).status_code == 200


def test_first_subscription_gets_3_day_trial_once(client, monkeypatch):
    fake = sub_fake(SUB)
    monkeypatch.setattr(main, "razorpay", fake)
    r = client.post("/pro/subscribe", json={"install_id": "phone1", "plan": "monthly"}).json()
    first = [c for c in fake.calls if c[1] == "/subscriptions"][-1][2]["json"]
    assert r["trial_days"] == 3 and first["start_at"] > time.time() + 2.9 * 86400
    main.store.save_subscription("sub_1", "monthly", "phone1", "authenticated", 0)
    r2 = client.post("/pro/subscribe", json={"install_id": "phone1", "plan": "monthly"}).json()
    second = [c for c in fake.calls if c[1] == "/subscriptions"][-1][2]["json"]
    assert r2["trial_days"] == 0 and "start_at" not in second


IDEAS = '{"scene":"balcony","ideas":[{"title":"Lean","pose":"Lean on the railing.","where":"left third","camera":"1x","x":1.7,"tip":"relax"}]}'


def test_pose_ideas_falls_back_when_a_free_model_is_busy(client, monkeypatch):
    calls = []

    def fake(model, prompt, image):
        calls.append(model)
        if len(calls) == 1:
            raise RuntimeError("429")
        return "```json\n" + IDEAS + "\n```"

    monkeypatch.setattr(main, "openrouter", fake)
    r = client.post("/pose/ideas", json={"install_id": "p1", "image_b64": "A" * 200, "lang": "te"}).json()
    assert r["model"] == main.POSE_MODELS[1] and r["ideas"][0]["x"] == 1.0
    assert r["ideas"][0]["title"] == "Lean"


def test_pose_ideas_daily_limit(client, monkeypatch):
    monkeypatch.setattr(main, "openrouter", lambda *a: IDEAS)
    for _ in range(main.POSE_PER_DAY):
        assert client.post("/pose/ideas", json={"install_id": "p2", "image_b64": "A" * 200}).status_code == 200
    assert client.post("/pose/ideas", json={"install_id": "p2", "image_b64": "A" * 200}).status_code == 429


def test_ab_price_test_splits_phones_and_counts_per_group(client, data_dir, monkeypatch):
    h = login(client)
    # Off: everyone gets the normal price and nothing is counted.
    assert client.get("/pro/config?install_id=p0").json()["price_paise"] == 4900
    r = client.put("/admin/api/ab", headers=h,
                   json={"on": True, "lifetime": 9900, "monthly": 0, "yearly": 0})
    assert r.status_code == 200
    phones = [f"phone{i}" for i in range(40)]
    seen = {p: client.get(f"/pro/config?install_id={p}").json() for p in phones}
    groups = {p: main.store.variant(p) for p in phones}
    assert set(groups.values()) == {"a", "b"}  # both groups get phones
    for p in phones:
        want = 9900 if groups[p] == "b" else 4900
        assert seen[p]["price_paise"] == want
        assert seen[p]["plans"][0]["price_paise"] == 4900  # monthly B = 0 means same as A
        assert client.get(f"/pro/config?install_id={p}").json()["price_paise"] == want  # stable
    # A group-B phone pays the B price; the purchase is counted for group B.
    b_phone = next(p for p in phones if groups[p] == "b")
    fake = fake_razorpay({})
    monkeypatch.setattr(main, "razorpay", fake)
    assert client.post("/pro/order", json={"install_id": b_phone}).json()["amount"] == 9900
    notes = fake.calls[-1][2]["json"]["notes"]
    order = {"id": "order_b", "amount": 9900, "currency": "INR", "notes": notes}
    paid = dict(PAID, id="pay_b", order_id="order_b", amount=9900)
    monkeypatch.setattr(main, "razorpay", fake_razorpay({"/payments/pay_b": paid, "/orders/order_b": order}))
    v = client.post("/pro/verify", json={"order_id": "order_b", "payment_id": "pay_b",
                                         "signature": sign("order_b", "pay_b")})
    assert v.status_code == 200
    st = client.get("/admin/api/state", headers=h).json()["ab"]
    views_b = sum(1 for g in groups.values() if g == "b")
    assert st["on"] is True and st["stats"]["b"]["views"] == views_b
    assert st["stats"]["b"]["buyers"] == 1 and st["stats"]["b"]["revenue_paise"] == 9900
    assert st["stats"]["a"]["buyers"] == 0 and st["stats"]["a"]["views"] == 40 - views_b
    # Off again: back to one price for everyone.
    client.put("/admin/api/ab", headers=h, json={"on": False})
    assert client.get(f"/pro/config?install_id={b_phone}").json()["price_paise"] == 4900

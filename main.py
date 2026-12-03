"""DoKam Pro payments with Razorpay, plus the admin panel.

  0. App -> GET  /pro/config  : today's price (set live from the admin panel).
  1. App -> POST /pro/order   : server creates a Razorpay order (price, minus a promo code).
  2. App opens Razorpay Checkout with that order (UPI / cards / net banking / wallets).
  3. App -> POST /pro/verify  : server checks Razorpay's signature and the payment,
     then grants Pro.
  4. App -> POST /pro/restore : reinstall / new phone, by Razorpay payment ID.
  5. App -> POST /pro/redeem  : Pro with an access code made in the admin panel.

Subscriptions (monthly / yearly, Razorpay Subscriptions; autopay by UPI
mandate or card):
  6. App -> POST /pro/subscribe           : server makes (or reuses) the Razorpay
     plan for today's price and creates a subscription for this install.
  7. App opens Razorpay Checkout with the subscription_id (first payment +
     autopay mandate).
  8. App -> POST /pro/subscription/verify : signature HMAC(payment_id|subscription_id).
  9. App -> POST /pro/subscription/status : on every start; Pro while the
     subscription is active, or until the paid period ends after a cancel.
 10. Razorpay -> POST /razorpay/webhook   : subscription events (optional,
     RAZORPAY_WEBHOOK_SECRET) keep the admin panel live.

Admin panel: /admin (password ADMIN_PASSWORD). Price, promo codes, access
codes, payments and live activity. Data: SQLite in DATA_DIR (store.py).

Environment:
  RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET   Razorpay API keys (Dashboard → API Keys)
  ADMIN_PASSWORD                         admin panel password (long and random)
  DATA_DIR                               where dokam.db lives (a persistent disk)
  PRICE_PAISE                            starting price until set in the panel (29900 = ₹299)
  RAZORPAY_WEBHOOK_SECRET                webhook secret (Dashboard → Webhooks), optional
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import uuid

from pathlib import Path

import asyncio
import json
import time

import requests
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import store

log = logging.getLogger("dokam-pay")

PRODUCT = "dokam_pro_lifetime"
RAZORPAY_API = "https://api.razorpay.com/v1"


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        raise RuntimeError(f"Missing environment variable {name}")
    return value


# ---------- Razorpay ----------

def razorpay(method: str, path: str, **kwargs) -> dict:
    r = requests.request(
        method,
        f"{RAZORPAY_API}{path}",
        auth=(_env("RAZORPAY_KEY_ID"), _env("RAZORPAY_KEY_SECRET")),
        timeout=20,
        **kwargs,
    )
    if r.status_code >= 400:
        log.warning("Razorpay %s %s -> %s %s", method, path, r.status_code, r.text[:300])
        raise HTTPException(502, "payment_provider_error")
    return r.json()


def signature_ok(order_id: str, payment_id: str, signature: str) -> bool:
    """Razorpay Checkout signature: HMAC-SHA256(order_id|payment_id, key_secret)."""
    expected = hmac.new(
        _env("RAZORPAY_KEY_SECRET").encode(),
        f"{order_id}|{payment_id}".encode(),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


def is_paid_pro(payment: dict, order: dict) -> bool:
    """A captured INR payment of the full amount of a DoKam Pro order.

    The order (and its amount: the price at that time, minus any promo code)
    was created by this server, so paying it in full is what counts.
    """
    return (
        payment.get("status") == "captured"
        and payment.get("order_id") == order.get("id")
        and payment.get("amount") == order.get("amount")
        and payment.get("currency") == "INR"
        and (order.get("notes") or {}).get("product") == PRODUCT
    )


# ---------- API ----------

app = FastAPI(title="DoKam payments")

# Public policy pages (built from the app's legal.json by build_legal_site.py).
_legal = Path(__file__).parent / "static" / "legal"
if _legal.is_dir():
    app.mount("/legal", StaticFiles(directory=_legal, html=True), name="legal")


class OrderIn(BaseModel):
    install_id: str = ""
    promo: str = ""


class CodeIn(BaseModel):
    code: str = Field(max_length=40)
    install_id: str = Field(default="", max_length=64)


class VerifyIn(BaseModel):
    order_id: str
    payment_id: str
    signature: str


class RestoreIn(BaseModel):
    payment_id: str


@app.get("/health")
def health():
    return {"ok": True}


def _rupees(paise: int) -> str:
    return f"₹{paise // 100}" + (f".{paise % 100:02d}" if paise % 100 else "")


@app.get("/pro/config")
def config(install_id: str = ""):
    """Today's prices, for the app's paywall (change live from the admin panel).
    During an A/B price test the phone's group decides the prices."""
    group = store.variant(install_id)
    store.ab_view(install_id, group)
    p = store.ab_price("lifetime", group)
    plans = []
    for plan in ("monthly", "yearly"):
        sp = store.ab_price(plan, group)
        if sp >= 100:
            plans.append({"id": plan, "price_paise": sp, "price_label": _rupees(sp)})
    return {
        "price_paise": p, "price_label": _rupees(p), "currency": "INR",
        "lifetime": store.lifetime_on(),
        "plans": plans,
    }


# ---------- Subscriptions ----------

SUB_PRODUCT = "dokam_pro_subscription"
SUB_COUNTS = {"monthly": 120, "yearly": 10}  # charges before it ends by itself (10 years)
# Pro while Razorpay retries a failed charge, and until the paid period ends after a cancel.
SUB_GOOD = {"authenticated", "active"}
TRIAL_DAYS = 3  # free days before the first autopay charge (first subscription per phone)
SUB_GRACE = {"pending", "halted", "cancelled", "paused"}


class SubscribeIn(BaseModel):
    install_id: str = Field(default="", max_length=64)
    plan: str = Field(pattern=r"^(monthly|yearly)$")


class SubVerifyIn(BaseModel):
    subscription_id: str
    payment_id: str
    signature: str


class SubStatusIn(BaseModel):
    subscription_id: str


def _plan_for(plan: str, paise: int) -> str:
    pid = store.plan_id(plan, paise)
    if pid:
        return pid
    created = razorpay("POST", "/plans", json={
        "period": plan,
        "interval": 1,
        "item": {"name": f"DoKam Pro ({plan})", "amount": paise, "currency": "INR"},
        "notes": {"product": SUB_PRODUCT},
    })
    store.save_plan_id(plan, paise, created["id"])
    return created["id"]


def _sub_pro(sub: dict) -> bool:
    status = sub.get("status", "")
    end = int(sub.get("current_end") or 0)
    return status in SUB_GOOD or (status in SUB_GRACE and end > int(time.time()))


def _sub_plan(sub: dict) -> str:
    return (sub.get("notes") or {}).get("plan", "")


@app.post("/pro/subscribe")
def subscribe(body: SubscribeIn):
    group = store.variant(body.install_id)
    paise = store.ab_price(body.plan, group)
    if paise < 100:
        raise HTTPException(400, "plan_off")
    # 3-day free trial, once per phone: autopay is set up now (Checkout), the
    # first charge happens when the trial ends. Pro during the trial: the
    # subscription is "authenticated".
    trial = not store.install_had_subscription(body.install_id)
    req = {
        "plan_id": _plan_for(body.plan, paise),
        "total_count": SUB_COUNTS[body.plan],
        "customer_notify": 1,
        "notes": {"product": SUB_PRODUCT, "plan": body.plan, "install_id": body.install_id[:64],
                  "trial": "1" if trial else "0", "ab": group, "paise": str(paise)},
    }
    if trial:
        req["start_at"] = int(time.time()) + TRIAL_DAYS * 86400
    sub = razorpay("POST", "/subscriptions", json=req)
    return {
        "subscription_id": sub["id"],
        "plan": body.plan,
        "price_label": _rupees(paise),
        "trial_days": TRIAL_DAYS if trial else 0,
        "key_id": _env("RAZORPAY_KEY_ID"),
    }


@app.post("/pro/subscription/verify")
def subscription_verify(body: SubVerifyIn):
    expected = hmac.new(
        _env("RAZORPAY_KEY_SECRET").encode(),
        f"{body.payment_id}|{body.subscription_id}".encode(),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, body.signature):
        raise HTTPException(400, "bad_signature")
    sub = razorpay("GET", f"/subscriptions/{body.subscription_id}")
    if (sub.get("notes") or {}).get("product") != SUB_PRODUCT:
        raise HTTPException(400, "not_dokam")
    notes = sub.get("notes") or {}
    store.save_subscription(sub["id"], notes.get("plan", ""), notes.get("install_id", ""),
                            sub.get("status", ""), int(sub.get("current_end") or 0))
    store.ab_buy(sub["id"], notes.get("install_id", ""), notes.get("ab", ""),
                 int(notes.get("paise") or 0))
    return {"pro": _sub_pro(sub), "status": sub.get("status"),
            "current_end": int(sub.get("current_end") or 0), "plan": _sub_plan(sub)}


@app.post("/pro/subscription/status")
def subscription_status(body: SubStatusIn):
    sid = body.subscription_id.strip()
    if not sid.startswith("sub_"):
        raise HTTPException(400, "bad_subscription_id")
    sub = razorpay("GET", f"/subscriptions/{sid}")
    if (sub.get("notes") or {}).get("product") != SUB_PRODUCT:
        return {"pro": False, "status": "unknown"}
    notes = sub.get("notes") or {}
    store.save_subscription(sid, notes.get("plan", ""), notes.get("install_id", ""),
                            sub.get("status", ""), int(sub.get("current_end") or 0))
    return {"pro": _sub_pro(sub), "status": sub.get("status"),
            "current_end": int(sub.get("current_end") or 0), "plan": _sub_plan(sub)}


@app.post("/razorpay/webhook", include_in_schema=False)
async def razorpay_webhook(request: Request):
    """Subscription events from Razorpay (charged, cancelled, halted...)."""
    secret = os.environ.get("RAZORPAY_WEBHOOK_SECRET", "")
    raw = await request.body()
    sig = request.headers.get("x-razorpay-signature", "")
    good = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    if not secret or not hmac.compare_digest(good, sig):
        raise HTTPException(400, "bad_signature")
    event = json.loads(raw)
    sub = ((event.get("payload") or {}).get("subscription") or {}).get("entity") or {}
    notes = sub.get("notes") or {}
    if sub.get("id") and notes.get("product") == SUB_PRODUCT:
        store.save_subscription(sub["id"], notes.get("plan", ""), notes.get("install_id", ""),
                                sub.get("status", ""), int(sub.get("current_end") or 0))
    return {"ok": True}


@app.post("/pro/promo")
def check_promo(body: CodeIn):
    """What a promo code does to the price (before paying)."""
    hit = store.promo_price(body.code)
    if hit is None:
        return {"valid": False}
    amount, _ = hit
    return {"valid": True, "amount_paise": amount, "price_label": _rupees(amount)}


@app.post("/pro/order")
def create_order(body: OrderIn):
    group = store.variant(body.install_id)
    amount, promo = store.ab_price("lifetime", group), ""
    if body.promo.strip():
        hit = store.promo_price(body.promo)
        if hit is None:
            raise HTTPException(400, "bad_promo")
        amount, promo = hit[0], hit[1]["code"]
        if amount < 100:
            # Razorpay's minimum is ₹1; a 100% code is an access code's job.
            raise HTTPException(400, "promo_too_big")
    order = razorpay("POST", "/orders", json={
        "amount": amount,
        "currency": "INR",
        "receipt": f"dokam-{uuid.uuid4().hex[:24]}",
        "notes": {"product": PRODUCT, "install_id": body.install_id[:64], "promo": promo,
                  "ab": group},
    })
    return {
        "order_id": order["id"],
        "amount": order["amount"],
        "currency": order["currency"],
        "key_id": _env("RAZORPAY_KEY_ID"),  # public key; the secret never leaves the server
    }


@app.post("/pro/verify")
def verify(body: VerifyIn):
    if not signature_ok(body.order_id, body.payment_id, body.signature):
        raise HTTPException(400, "bad_signature")
    payment = razorpay("GET", f"/payments/{body.payment_id}")
    order = razorpay("GET", f"/orders/{body.order_id}")
    if not is_paid_pro(payment, order):
        raise HTTPException(402, "not_paid")
    notes = order.get("notes") or {}
    if store.record_payment(body.payment_id, body.order_id, payment["amount"],
                            notes.get("promo", ""), notes.get("install_id", "")):
        if notes.get("promo"):
            store.use_promo(notes["promo"])  # counted once, on the first verify
        store.ab_buy(body.payment_id, notes.get("install_id", ""), notes.get("ab", ""),
                     payment["amount"])
    return {"pro": True, "payment_id": body.payment_id}


@app.post("/pro/restore")
def restore(body: RestoreIn):
    pid = body.payment_id.strip()
    if not pid.startswith("pay_"):
        raise HTTPException(400, "bad_payment_id")
    payment = razorpay("GET", f"/payments/{pid}")
    if not payment.get("order_id"):
        return {"pro": False}
    order = razorpay("GET", f"/orders/{payment['order_id']}")
    return {"pro": is_paid_pro(payment, order)}


@app.post("/pro/redeem")
def redeem(body: CodeIn):
    """Pro with an access code from the admin panel (gifts, creators, testers)."""
    if not body.install_id:
        raise HTTPException(400, "no_install_id")
    return {"pro": store.redeem(body.code, body.install_id)}


# ---------- Admin panel ----------

_ADMIN_HTML = Path(__file__).parent / "static" / "admin.html"
TOKEN_HOURS = 12


def _admin_key() -> bytes:
    pw = os.environ.get("ADMIN_PASSWORD", "")
    if len(pw) < 10:
        raise HTTPException(503, "admin_disabled")  # set a long ADMIN_PASSWORD first
    return hashlib.sha256(b"dokam-admin:" + pw.encode()).digest()


def _token(expires: int) -> str:
    sig = hmac.new(_admin_key(), str(expires).encode(), hashlib.sha256).hexdigest()
    return f"{expires}.{sig}"


def _check_token(token: str) -> None:
    try:
        expires, sig = token.split(".", 1)
        ok = int(expires) > time.time() and hmac.compare_digest(_token(int(expires)).split(".")[1], sig)
    except (ValueError, TypeError):
        ok = False
    if not ok:
        raise HTTPException(401, "login_needed")


def admin(authorization: str = Header(default="")) -> None:
    _check_token(authorization.removeprefix("Bearer ").strip())


class LoginIn(BaseModel):
    password: str


class PriceIn(BaseModel):
    paise: int = Field(ge=100, le=10_000_000)


class PromoIn(BaseModel):
    code: str = Field(min_length=3, max_length=30, pattern=r"^[A-Za-z0-9_-]+$")
    kind: str = Field(pattern=r"^(percent|flat)$")
    value: int = Field(ge=1)
    max_uses: int = Field(default=0, ge=0)
    expires_at: int = Field(default=0, ge=0)


class CodesIn(BaseModel):
    count: int = Field(ge=1, le=500)
    prefix: str = Field(default="", max_length=10, pattern=r"^[A-Za-z0-9]*$")
    max_uses: int = Field(default=1, ge=0)
    expires_at: int = Field(default=0, ge=0)
    note: str = Field(default="", max_length=120)


class ActiveIn(BaseModel):
    active: bool


@app.get("/admin", include_in_schema=False)
def admin_page():
    return FileResponse(_ADMIN_HTML)


@app.post("/admin/api/login")
async def admin_login(body: LoginIn):
    key = os.environ.get("ADMIN_PASSWORD", "")
    if len(key) < 10 or not hmac.compare_digest(body.password.encode(), key.encode()):
        await asyncio.sleep(1)  # slows password guessing
        raise HTTPException(401, "wrong_password")
    return {"token": _token(int(time.time()) + TOKEN_HOURS * 3600)}


@app.get("/admin/api/state", dependencies=[Depends(admin)])
def admin_state():
    return store.state()


@app.put("/admin/api/price", dependencies=[Depends(admin)])
def admin_price(body: PriceIn):
    store.set_price(body.paise)
    return {"price_paise": body.paise}


class SubPriceIn(BaseModel):
    plan: str = Field(pattern=r"^(monthly|yearly)$")
    paise: int = Field(ge=0, le=10_000_000)  # 0 = plan not offered


@app.put("/admin/api/sub-price", dependencies=[Depends(admin)])
def admin_sub_price(body: SubPriceIn):
    if 0 < body.paise < 100:
        raise HTTPException(400, "min_1_rupee")
    store.set_sub_price(body.plan, body.paise)
    return {"plan": body.plan, "paise": body.paise}


class AbIn(BaseModel):
    on: bool
    lifetime: int = Field(default=0, ge=0, le=10_000_000)  # group B prices, paise; 0 = same as A
    monthly: int = Field(default=0, ge=0, le=10_000_000)
    yearly: int = Field(default=0, ge=0, le=10_000_000)


@app.put("/admin/api/ab", dependencies=[Depends(admin)])
def admin_ab(body: AbIn):
    prices = {"lifetime": body.lifetime, "monthly": body.monthly, "yearly": body.yearly}
    if any(0 < v < 100 for v in prices.values()):
        raise HTTPException(400, "min_1_rupee")
    store.set_ab(body.on, prices)
    return {"on": body.on, **prices}


@app.put("/admin/api/lifetime", dependencies=[Depends(admin)])
def admin_lifetime(body: ActiveIn):
    store.set_lifetime_on(body.active)
    return {"lifetime_on": body.active}


@app.post("/admin/api/promos", dependencies=[Depends(admin)])
def admin_add_promo(body: PromoIn):
    if body.kind == "percent" and body.value > 99:
        raise HTTPException(400, "use_an_access_code_for_100_percent")
    try:
        store.add_promo(body.code, body.kind, body.value, body.max_uses, body.expires_at)
    except store.sqlite3.IntegrityError:
        raise HTTPException(409, "code_exists")
    return {"ok": True}


@app.patch("/admin/api/promos/{code}", dependencies=[Depends(admin)])
def admin_toggle_promo(code: str, body: ActiveIn):
    store.db().execute("UPDATE promos SET active = ? WHERE code = ?", (int(body.active), store.norm(code)))
    store.log("promo_" + ("on" if body.active else "off"), code=store.norm(code))
    return {"ok": True}


@app.delete("/admin/api/promos/{code}", dependencies=[Depends(admin)])
def admin_delete_promo(code: str):
    store.db().execute("DELETE FROM promos WHERE code = ?", (store.norm(code),))
    store.log("promo_deleted", code=store.norm(code))
    return {"ok": True}


@app.post("/admin/api/codes", dependencies=[Depends(admin)])
def admin_add_codes(body: CodesIn):
    return {"codes": store.add_access_codes(body.count, body.prefix, body.max_uses,
                                            body.expires_at, body.note)}


@app.patch("/admin/api/codes/{code}", dependencies=[Depends(admin)])
def admin_toggle_code(code: str, body: ActiveIn):
    store.db().execute("UPDATE access_codes SET active = ? WHERE code = ?",
                       (int(body.active), store.norm(code)))
    store.log("code_" + ("on" if body.active else "off"), code=store.norm(code))
    return {"ok": True}


@app.delete("/admin/api/codes/{code}", dependencies=[Depends(admin)])
def admin_delete_code(code: str):
    store.db().execute("DELETE FROM access_codes WHERE code = ?", (store.norm(code),))
    store.log("code_deleted", code=store.norm(code))
    return {"ok": True}


@app.get("/admin/api/events")
async def admin_events(request: Request, token: str):
    """Live activity (Server-Sent Events): payments, redemptions, changes."""
    _check_token(token)

    async def stream():
        last = (store.activity_after(0, limit=1) or [{"id": 0}])[0]["id"]
        while not await request.is_disconnected():
            for a in reversed(store.activity_after(last)):
                last = a["id"]
                yield f"data: {json.dumps(a)}\n\n"
            yield ": keep-alive\n\n"
            await asyncio.sleep(2)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ---------- AI pose ideas ----------
# The app sends one small camera frame; a vision model suggests poses for that
# exact place. Free open models first (OpenRouter's free tier), the next one
# when a model is busy (429); a cheap paid model only if POSE_PAID_FALLBACK=1.
# The OpenRouter key stays here (OPENROUTER_API_KEY), never in the app.

POSE_MODELS = ["nvidia/nemotron-3.5-super-vl:free", "google/gemma-4-26b-a4b-it:free",
               "google/gemma-4-31b-it:free"]
POSE_PAID = "google/gemini-3.1-flash-lite"
POSE_PER_DAY = 30  # per phone
_pose_uses: dict[str, tuple[int, int]] = {}  # install_id -> (day, count)
_WHO = {"solo": "one person (solo)", "couple": "a couple (two people)", "group": "a group of friends (3+)"}
_LANG = {"en": "English", "hi": "Hindi", "te": "Telugu", "ta": "Tamil", "ml": "Malayalam", "kn": "Kannada"}


class PoseIdeasIn(BaseModel):
    install_id: str = Field(min_length=1, max_length=64)
    image_b64: str = Field(min_length=100, max_length=1_500_000)  # JPEG, about 768 px
    people: str = "solo"
    lang: str = "en"


def _pose_prompt(people: str, lang: str) -> str:
    return (
        "You are a photo pose coach for a camera app in India. This image is the live camera view of "
        f"the place where the photo will be taken. The photo is of {_WHO.get(people, _WHO['solo'])}. "
        "Give 4 pose ideas that fit THIS exact place, its light and its props, social-media friendly and "
        f"natural. Write the text in {_LANG.get(lang, 'English')} (simple words). Reply with JSON only: "
        '{"scene":"short description of the place and light","ideas":[{"title":"2-5 words",'
        '"pose":"what the person does, 1-2 short sentences","where":"where to stand",'
        '"camera":"phone height, lens 0.6x/1x/2x, angle","x":horizontal position of the person 0.0-1.0,'
        '"tip":"one short extra tip"}]}'
    )


def _parse_ideas(text: str) -> dict:
    t = text.strip()
    if t.startswith("```"):
        t = t.strip("`")
        t = t[t.find("{"):]
    t = t[t.find("{"): t.rfind("}") + 1]
    d = json.loads(t)
    ideas = []
    for i in (d.get("ideas") or [])[:5]:
        try:
            x = min(1.0, max(0.0, float(i.get("x", 0.5))))
        except (TypeError, ValueError):
            x = 0.5
        ideas.append({k: str(i.get(k, ""))[:300] for k in ("title", "pose", "where", "camera", "tip")} | {"x": x})
    if not ideas:
        raise ValueError("no ideas")
    return {"scene": str(d.get("scene", ""))[:300], "ideas": ideas}


def openrouter(model: str, prompt: str, image_b64: str) -> str:
    r = requests.post(
        "https://openrouter.ai/api/v1/chat/completions",
        headers={"Authorization": f"Bearer {_env('OPENROUTER_API_KEY')}", "X-Title": "DoKam"},
        json={"model": model, "messages": [{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + image_b64}},
        ]}]},
        timeout=60,
    )
    if r.status_code != 200:
        raise RuntimeError(f"{model}: {r.status_code}")
    return r.json()["choices"][0]["message"]["content"]


@app.post("/pose/ideas")
def pose_ideas(body: PoseIdeasIn):
    day = int(time.time()) // 86400
    d, n = _pose_uses.get(body.install_id, (day, 0))
    n = n + 1 if d == day else 1
    if n > POSE_PER_DAY:
        raise HTTPException(429, "daily_limit")
    _pose_uses[body.install_id] = (day, n)
    prompt = _pose_prompt(body.people, body.lang)
    models = POSE_MODELS + ([POSE_PAID] if os.environ.get("POSE_PAID_FALLBACK") == "1" else [])
    for model in models:
        try:
            return _parse_ideas(openrouter(model, prompt, body.image_b64)) | {"model": model}
        except Exception as e:  # busy, slow or bad JSON: the next model
            log.warning("pose ideas: %s", e)
    raise HTTPException(503, "busy")


# Website (features, store links) at /. Mounted last, so the API routes above win.
_site = Path(__file__).parent / "static" / "site"
if _site.is_dir():
    app.mount("/", StaticFiles(directory=_site, html=True), name="site")

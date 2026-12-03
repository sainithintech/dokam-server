"""DoKam admin data: price, promo codes, access codes, payments, activity.

One SQLite file (DATA_DIR/dokam.db). Small, no extra service to run; put
DATA_DIR on a persistent disk so codes and history survive redeploys.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path

_lock = threading.Lock()
_conn: sqlite3.Connection | None = None
_path: str | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS config (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS promos (
  code TEXT PRIMARY KEY, kind TEXT NOT NULL,          -- percent | flat
  value INTEGER NOT NULL,                             -- percent, or paise off
  max_uses INTEGER NOT NULL DEFAULT 0,                -- 0 = unlimited
  used INTEGER NOT NULL DEFAULT 0,
  expires_at INTEGER NOT NULL DEFAULT 0,              -- unix seconds, 0 = never
  active INTEGER NOT NULL DEFAULT 1, created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS access_codes (
  code TEXT PRIMARY KEY, note TEXT NOT NULL DEFAULT '',
  max_uses INTEGER NOT NULL DEFAULT 1, used INTEGER NOT NULL DEFAULT 0,
  expires_at INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1,
  created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS redemptions (
  code TEXT NOT NULL, install_id TEXT NOT NULL, at INTEGER NOT NULL,
  PRIMARY KEY (code, install_id));
CREATE TABLE IF NOT EXISTS payments (
  payment_id TEXT PRIMARY KEY, order_id TEXT NOT NULL, amount INTEGER NOT NULL,
  promo TEXT NOT NULL DEFAULT '', install_id TEXT NOT NULL DEFAULT '', at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS subscriptions (
  sub_id TEXT PRIMARY KEY, plan TEXT NOT NULL, install_id TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL, current_end INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS ab_views (
  install_id TEXT PRIMARY KEY, variant TEXT NOT NULL, at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS ab_buys (
  ref TEXT PRIMARY KEY, install_id TEXT NOT NULL, variant TEXT NOT NULL,
  paise INTEGER NOT NULL, at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS activity (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL);
"""


def db() -> sqlite3.Connection:
    """The shared connection (one per DATA_DIR; tests point it elsewhere)."""
    global _conn, _path
    path = str(Path(os.environ.get("DATA_DIR", ".")) / "dokam.db")
    if _conn is None or _path != path:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.executescript(SCHEMA)
        _path = path
    return _conn


def now() -> int:
    return int(time.time())


def log(event: str, **detail) -> None:
    db().execute("INSERT INTO activity (at, kind, detail) VALUES (?, ?, ?)",
                 (now(), event, json.dumps(detail)))


# ---------- Price ----------

def price_paise() -> int:
    row = db().execute("SELECT value FROM config WHERE key = 'price_paise'").fetchone()
    return int(row["value"]) if row else int(os.environ.get("PRICE_PAISE", "29900"))


def set_price(paise: int) -> None:
    db().execute("INSERT INTO config VALUES ('price_paise', ?) "
                 "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (str(paise),))
    log("price", paise=paise)


# ---------- Subscriptions ----------

# Default prices until set in the admin panel (paise; 0 = plan not offered).
SUB_DEFAULTS = {"monthly": 4900, "yearly": 39900}


def _config(key: str) -> str | None:
    row = db().execute("SELECT value FROM config WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def _set_config(key: str, value: str) -> None:
    db().execute("INSERT INTO config VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def sub_price(plan: str) -> int:
    v = _config(f"sub_{plan}_paise")
    return int(v) if v is not None else SUB_DEFAULTS[plan]


def set_sub_price(plan: str, paise: int) -> None:
    _set_config(f"sub_{plan}_paise", str(paise))
    log("sub_price", plan=plan, paise=paise)


def lifetime_on() -> bool:
    return _config("lifetime_on") != "0"


def set_lifetime_on(on: bool) -> None:
    _set_config("lifetime_on", "1" if on else "0")
    log("lifetime", on=on)


def plan_id(plan: str, paise: int) -> str | None:
    """Razorpay plan made earlier for this period and price (plans are fixed-price)."""
    return _config(f"rzp_plan_{plan}_{paise}")


def save_plan_id(plan: str, paise: int, pid: str) -> None:
    _set_config(f"rzp_plan_{plan}_{paise}", pid)


def install_had_subscription(install_id: str) -> bool:
    """True when this phone has started a subscription before (no second free trial)."""
    if not install_id:
        return True
    return db().execute("SELECT 1 FROM subscriptions WHERE install_id = ? LIMIT 1", (install_id[:64],)).fetchone() is not None


def save_subscription(sub_id: str, plan: str, install_id: str, status: str, current_end: int) -> bool:
    """Saves or updates a subscription; True when it is new or its status changed."""
    old = db().execute("SELECT status, current_end FROM subscriptions WHERE sub_id = ?", (sub_id,)).fetchone()
    t = now()
    if old is None:
        db().execute("INSERT INTO subscriptions VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (sub_id, plan, install_id[:64], status, current_end, t, t))
        log("subscribed", plan=plan, status=status)
        return True
    db().execute("UPDATE subscriptions SET status = ?, current_end = MAX(current_end, ?), updated_at = ? "
                 "WHERE sub_id = ?", (status, current_end, t, sub_id))
    if old["status"] != status:
        log("subscription", plan=plan, status=status)
        return True
    return False


# ---------- A/B price test ----------
# Each phone is put in group A (normal prices) or B (test prices) by its
# install id, so it always sees the same price. Off by default.

AB_KINDS = ("lifetime", "monthly", "yearly")


def ab_on() -> bool:
    return _config("ab_on") == "1"


def ab_prices() -> dict[str, int]:
    """Group B prices (paise); 0 = same as group A."""
    return {k: int(_config(f"ab_{k}_paise") or 0) for k in AB_KINDS}


def set_ab(on: bool, prices: dict[str, int]) -> None:
    _set_config("ab_on", "1" if on else "0")
    for k in AB_KINDS:
        _set_config(f"ab_{k}_paise", str(prices.get(k, 0)))
    log("ab_test", on=on, **prices)


def variant(install_id: str) -> str:
    if not install_id or not ab_on():
        return "a"
    return "ab"[hashlib.sha256(install_id[:64].encode()).digest()[0] % 2]


def ab_price(kind: str, group: str) -> int:
    """Price for this group: lifetime, monthly or yearly (paise)."""
    a = price_paise() if kind == "lifetime" else sub_price(kind)
    b = ab_prices()[kind] if group == "b" else 0
    return b or a


def ab_view(install_id: str, group: str) -> None:
    """A phone in the test saw the paywall (counted once per phone)."""
    if install_id and ab_on():
        db().execute("INSERT OR IGNORE INTO ab_views VALUES (?, ?, ?)", (install_id[:64], group, now()))


def ab_buy(ref: str, install_id: str, group: str, paise: int) -> None:
    """A purchase (or a started trial) by a phone in the test, counted once."""
    if install_id and group in ("a", "b"):
        db().execute("INSERT OR IGNORE INTO ab_buys VALUES (?, ?, ?, ?, ?)",
                     (ref, install_id[:64], group, paise, now()))


def ab_stats() -> dict:
    out = {}
    for g in ("a", "b"):
        views = db().execute("SELECT COUNT(*) FROM ab_views WHERE variant = ?", (g,)).fetchone()[0]
        b = db().execute("SELECT COUNT(DISTINCT install_id) n, COALESCE(SUM(paise), 0) s "
                         "FROM ab_buys WHERE variant = ?", (g,)).fetchone()
        out[g] = {"views": views, "buyers": b["n"], "revenue_paise": b["s"],
                  "conversion": round(100 * b["n"] / views, 1) if views else 0.0,
                  "per_view_paise": round(b["s"] / views) if views else 0}
    return out


# ---------- Promo codes (discounts) ----------

def norm(code: str) -> str:
    return code.strip().upper().replace(" ", "")


def promo_price(code: str) -> tuple[int, dict] | None:
    """(amount in paise after the discount, promo row) if the code works now."""
    p = db().execute("SELECT * FROM promos WHERE code = ?", (norm(code),)).fetchone()
    if not p or not p["active"]:
        return None
    if p["expires_at"] and p["expires_at"] < now():
        return None
    if p["max_uses"] and p["used"] >= p["max_uses"]:
        return None
    base = price_paise()
    off = base * p["value"] // 100 if p["kind"] == "percent" else p["value"]
    return max(0, base - off), dict(p)


def add_promo(code: str, kind: str, value: int, max_uses: int = 0, expires_at: int = 0) -> None:
    db().execute("INSERT INTO promos (code, kind, value, max_uses, expires_at, created_at) "
                 "VALUES (?, ?, ?, ?, ?, ?)", (norm(code), kind, value, max_uses, expires_at, now()))
    log("promo_created", code=norm(code), kind=kind, value=value)


def use_promo(code: str) -> None:
    db().execute("UPDATE promos SET used = used + 1 WHERE code = ?", (norm(code),))


# ---------- Access codes (Pro for free) ----------

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I: easy to type


def new_code(prefix: str = "") -> str:
    body = "".join(secrets.choice(ALPHABET) for _ in range(8))
    return f"{norm(prefix)}{'-' if prefix else ''}{body[:4]}-{body[4:]}"


def add_access_codes(count: int, prefix: str = "", max_uses: int = 1,
                     expires_at: int = 0, note: str = "") -> list[str]:
    codes = []
    with _lock:
        while len(codes) < count:
            c = new_code(prefix)
            try:
                db().execute("INSERT INTO access_codes (code, note, max_uses, expires_at, created_at) "
                             "VALUES (?, ?, ?, ?, ?)", (c, note[:120], max_uses, expires_at, now()))
                codes.append(c)
            except sqlite3.IntegrityError:
                continue  # astronomically rare clash: draw again
    log("codes_created", count=count, note=note[:120])
    return codes


def redeem(code: str, install_id: str) -> bool:
    """Unlocks Pro with an access code. The same phone may redeem again freely."""
    code = norm(code)
    with _lock:
        c = db().execute("SELECT * FROM access_codes WHERE code = ?", (code,)).fetchone()
        if not c or not c["active"] or (c["expires_at"] and c["expires_at"] < now()):
            return False
        if db().execute("SELECT 1 FROM redemptions WHERE code = ? AND install_id = ?",
                        (code, install_id)).fetchone():
            return True  # reinstall / same phone
        if c["max_uses"] and c["used"] >= c["max_uses"]:
            return False
        db().execute("INSERT INTO redemptions VALUES (?, ?, ?)", (code, install_id, now()))
        db().execute("UPDATE access_codes SET used = used + 1 WHERE code = ?", (code,))
    log("redeemed", code=code)
    return True


# ---------- Payments ----------

def record_payment(payment_id: str, order_id: str, amount: int, promo: str, install_id: str) -> bool:
    """Saves a payment once; True the first time (so a promo use counts once)."""
    try:
        db().execute("INSERT INTO payments VALUES (?, ?, ?, ?, ?, ?)",
                     (payment_id, order_id, amount, promo, install_id[:64], now()))
    except sqlite3.IntegrityError:
        return False
    log("payment", amount=amount, promo=promo)
    return True


# ---------- Admin view ----------

def rows(sql: str, *args) -> list[dict]:
    return [dict(r) for r in db().execute(sql, args).fetchall()]


def state() -> dict:
    day = now() - 86400
    pay = db().execute("SELECT COUNT(*) n, COALESCE(SUM(amount), 0) s FROM payments").fetchone()
    today = db().execute("SELECT COUNT(*) n, COALESCE(SUM(amount), 0) s FROM payments WHERE at > ?",
                         (day,)).fetchone()
    subs = db().execute("SELECT COUNT(*) n FROM subscriptions WHERE status IN ('active','authenticated')").fetchone()["n"]
    return {
        "price_paise": price_paise(),
        "lifetime_on": lifetime_on(),
        "sub_prices": {p: sub_price(p) for p in SUB_DEFAULTS},
        "ab": {"on": ab_on(), "prices": ab_prices(), "stats": ab_stats()},
        "subscriptions": rows("SELECT * FROM subscriptions ORDER BY updated_at DESC LIMIT 200"),
        "stats": {
            "payments": pay["n"], "revenue_paise": pay["s"],
            "payments_24h": today["n"], "revenue_24h_paise": today["s"],
            "redemptions": db().execute("SELECT COUNT(*) FROM redemptions").fetchone()[0],
            "pro_users": pay["n"] + db().execute("SELECT COUNT(*) FROM redemptions").fetchone()[0] + subs,
            "active_subscriptions": subs,
        },
        "promos": rows("SELECT * FROM promos ORDER BY created_at DESC"),
        "codes": rows("SELECT * FROM access_codes ORDER BY created_at DESC LIMIT 500"),
        "activity": activity_after(0, limit=50),
    }


def activity_after(last_id: int, limit: int = 100) -> list[dict]:
    out = rows("SELECT * FROM activity WHERE id > ? ORDER BY id DESC LIMIT ?", last_id, limit)
    for a in out:
        a["detail"] = json.loads(a["detail"])
    return out

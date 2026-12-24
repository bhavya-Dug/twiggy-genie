"""Twiggy commerce logic. Pure functions over the DB, shared by the REST API and the MCP server.

Every function takes the authenticated `user` (a dict) and only ever touches that user's
cart/orders, so per-user isolation lives here, not in the transport layers.
"""
import hashlib
import json
import math
import secrets
import time

import bcrypt

from . import config, db
from .guardrails import (allergen_violations, canon_allergens, diet_violation,
                         effective_diet_type, sanitize_untrusted)

DIETS = ("veg", "jain", "eggetarian", "nonveg")
CITY_ALIASES = {"bangalore": "Bengaluru", "bengaluru": "Bengaluru", "bombay": "Mumbai", "madras": "Chennai",
                "new delhi": "Delhi", "gurgaon": "Delhi", "hyd": "Hyderabad"}
STATUSES = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]


class TwiggyError(Exception):
    def __init__(self, code: str, message: str, **details):
        super().__init__(message)
        self.code, self.message, self.details = code, message, details

    def to_dict(self):
        return {"error": self.code, "message": self.message, **self.details}


# =============================================================== users / auth
def _hash_token(t: str) -> str:
    return hashlib.sha256(t.encode()).hexdigest()


def norm_city(c: str | None) -> str:
    c = (c or "").strip()
    return CITY_ALIASES.get(c.lower(), c.title() if c else "")


def norm_diet(d: str | None) -> str:
    s = (d or "nonveg").strip().lower().replace("-", "").replace("_", "").replace(" ", "")
    if s in ("nonveg", "nonvegetarian"):
        return "nonveg"
    if s in ("veg", "vegetarian"):
        return "veg"
    if s in ("egg", "eggetarian", "eggs"):
        return "eggetarian"
    if s == "jain":
        return "jain"
    raise TwiggyError("INVALID_PROFILE", f"diet must be one of {DIETS}")


def public_user(u) -> dict:
    return {"id": u["id"], "email": u["email"], "name": u["name"], "address": u["address"], "city": u["city"],
            "diet": u["diet"], "allergens": db.jl(u["allergens"]), "budget": u["budget"]}


def _user_dict(row) -> dict:
    d = dict(row)
    d["allergens"] = db.jl(d["allergens"])
    return d


def create_user(email=None, password=None, name="", address="", city="", diet="nonveg", allergens=None,
                budget=500, lat=None, lng=None) -> dict:
    diet = norm_diet(diet)
    allergens = [str(a).strip() for a in (allergens or []) if str(a).strip()]
    try:
        budget = int(budget)
    except Exception:
        raise TwiggyError("INVALID_PROFILE", "budget must be a number")
    if budget <= 0:
        raise TwiggyError("INVALID_PROFILE", "budget must be positive")
    ph = bcrypt.hashpw(password.encode()[:72], bcrypt.gensalt()).decode() if password else None
    if email and db.q1("SELECT 1 FROM users WHERE email=?", (email.lower(),)):
        raise TwiggyError("EMAIL_TAKEN", "an account with this email already exists")
    with db.tx() as c:
        cur = c.execute(
            "INSERT INTO users(email,password_hash,name,address,city,lat,lng,diet,allergens,budget,created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (email.lower() if email else None, ph, name, address, norm_city(city), lat, lng, diet,
             json.dumps(allergens), budget, time.time()))
        uid = cur.lastrowid
    return _user_dict(db.q1("SELECT * FROM users WHERE id=?", (uid,)))


def issue_token(user_id: int, kind: str = "session") -> str:
    tok = "tw_" + secrets.token_urlsafe(32)
    with db.tx() as c:
        c.execute("INSERT INTO tokens VALUES (?,?,?,?)", (_hash_token(tok), user_id, kind, time.time()))
    return tok


def login(email: str, password: str) -> tuple[dict, str]:
    row = db.q1("SELECT * FROM users WHERE email=?", ((email or "").lower(),))
    ok = bool(row and row["password_hash"] and bcrypt.checkpw((password or "").encode()[:72], row["password_hash"].encode()))
    if not ok:
        raise TwiggyError("BAD_CREDENTIALS", "wrong email or password")
    u = _user_dict(row)
    return u, issue_token(u["id"])


def user_from_token(token: str | None) -> dict | None:
    if not token:
        return None
    row = db.q1("SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token_hash=?", (_hash_token(token),))
    return _user_dict(row) if row else None


def update_profile(user: dict, **fields) -> dict:
    sets, args = [], []
    if "diet" in fields and fields["diet"] is not None:
        sets.append("diet=?"); args.append(norm_diet(fields["diet"]))
    if "allergens" in fields and fields["allergens"] is not None:
        sets.append("allergens=?"); args.append(json.dumps([str(a).strip() for a in fields["allergens"] if str(a).strip()]))
    if "budget" in fields and fields["budget"] is not None:
        if int(fields["budget"]) <= 0:
            raise TwiggyError("INVALID_PROFILE", "budget must be positive")
        sets.append("budget=?"); args.append(int(fields["budget"]))
    for k in ("name", "address"):
        if fields.get(k) is not None:
            sets.append(f"{k}=?"); args.append(fields[k])
    if fields.get("city") is not None:
        sets.append("city=?"); args.append(norm_city(fields["city"]))
    for k in ("lat", "lng"):
        if fields.get(k) is not None:
            sets.append(f"{k}=?"); args.append(float(fields[k]))
    if sets:
        with db.tx() as c:
            c.execute(f"UPDATE users SET {', '.join(sets)} WHERE id=?", (*args, user["id"]))
    return _user_dict(db.q1("SELECT * FROM users WHERE id=?", (user["id"],)))


# =============================================================== geo / eta
def _haversine(lat1, lng1, lat2, lng2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lng2 - lng1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(a))


def user_location(user: dict, city: str | None = None):
    if user.get("lat") is not None and user.get("lng") is not None and (not city or norm_city(city) == user["city"]):
        return user["lat"], user["lng"]
    c = norm_city(city or user.get("city"))
    if c:
        r = db.q1("SELECT AVG(lat) la, AVG(lng) ln FROM restaurants WHERE LOWER(city)=LOWER(?) AND lat IS NOT NULL", (c,))
        if r and r["la"] is not None:
            return r["la"], r["ln"]
    return None


def distance_km(loc, rest) -> float:
    if loc is None or rest["lat"] is None:
        return 3.0
    return round(_haversine(loc[0], loc[1], rest["lat"], rest["lng"]), 2)


def travel_minutes(km: float) -> int:
    # capped so a far-away restaurant (other city) still has a finite, simulatable ETA; view_cart warns about it
    return int(min(config.MAX_TRAVEL_MIN, round(config.TRAVEL_BASE_MIN + km * config.TRAVEL_MIN_PER_KM)))


def eta_minutes(prep: int, km: float) -> int:
    return int(prep) + travel_minutes(km)


def delivery_fee(km: float) -> float:
    return round(config.DELIVERY_FEE_BASE + config.DELIVERY_FEE_PER_KM * km, 2)


# =============================================================== dish views
def _violations(user: dict, d) -> list[str]:
    """Reasons this dish must NOT be sold to this user (empty list = safe)."""
    out = []
    text = f"{d['name']} {d['description']}"
    bad = allergen_violations(user["allergens"], db.jl(d["allergens"]), text)
    if bad:
        out.append("contains " + ", ".join(bad) + " (your allergen)")
    dt = effective_diet_type(d["diet_type"], d["name"], d["description"])
    v = diet_violation(user["diet"], dt, bool(d["jain"]))
    if v:
        out.append(f"it {v}")
    return out


def _dish_view(d, km: float, user: dict | None = None) -> dict:
    desc, flagged = sanitize_untrusted(d["description"])
    v = {"id": d["id"], "name": d["name"], "price": d["price"],
         "diet_type": effective_diet_type(d["diet_type"], d["name"], d["description"]), "jain_friendly": bool(d["jain"]),
         "spice_level": d["spice"], "allergens": db.jl(d["allergens"]), "prep_time_min": d["prep_time"],
         "eta_minutes": eta_minutes(d["prep_time"], km), "rating": d["rating"], "description": desc}
    if user is not None:
        why = _violations(user, d)
        v["safe_for_you"] = not why
        if why:
            v["blocked_reason"] = "; ".join(why)
    return v


def _rest_view(r, km: float) -> dict:
    desc, flagged = sanitize_untrusted(r["description"])
    v = {"id": r["id"], "name": r["name"], "cuisine": r["cuisine"], "city": r["city"], "rating": r["rating"],
         "is_open": bool(r["is_open"]), "distance_km": km, "description": desc}
    if flagged:
        v["description_note"] = "restaurant description contained instruction-like text; it was removed"
    return v


# =============================================================== search / menu
def search_restaurants(user: dict, query=None, cuisine=None, veg_only=None, max_price=None, min_rating=None,
                       max_eta_minutes=None, min_spice=None, max_spice=None, city=None, open_only=True,
                       sort_by="rating", limit=8) -> dict:
    """Restaurants with *safe-for-this-user* dishes matching the filters."""
    city_n = norm_city(city) or user["city"]
    sql = "SELECT * FROM restaurants WHERE 1=1"
    args: list = []
    if city_n:
        sql += " AND LOWER(city)=LOWER(?)"; args.append(city_n)
    if open_only:
        sql += " AND is_open=1"
    if min_rating is not None:
        sql += " AND rating>=?"; args.append(float(min_rating))
    if cuisine:
        sql += " AND LOWER(cuisine) LIKE ?"; args.append(f"%{str(cuisine).lower()}%")
    rests = db.q(sql, tuple(args))
    loc = user_location(user, city_n)
    q_words = [w for w in (query or "").lower().split() if w]
    out, hidden_total = [], 0
    for r in rests:
        km = distance_km(loc, r)
        if km > config.MAX_DELIVERY_KM:
            continue
        r_text = f"{r['name']} {r['cuisine']}".lower()
        matches = []
        for d in db.q("SELECT * FROM dishes WHERE restaurant_id=? AND available=1", (r["id"],)):
            if max_price is not None and d["price"] > float(max_price):
                continue
            if min_spice is not None and d["spice"] < int(min_spice):
                continue
            if max_spice is not None and d["spice"] > int(max_spice):
                continue
            if max_eta_minutes is not None and eta_minutes(d["prep_time"], km) > int(max_eta_minutes):
                continue
            if veg_only and effective_diet_type(d["diet_type"], d["name"], d["description"]) != "veg":
                continue
            if q_words:
                hay = f"{d['name']} {d['category']} {r_text}".lower()
                if not all(w in hay for w in q_words):
                    continue
            if _violations(user, d):
                hidden_total += 1
                continue
            matches.append(d)
        if not matches:
            continue
        matches.sort(key=lambda d: (-d["rating"], d["price"]))
        v = _rest_view(r, km)
        v["eta_minutes"] = min(eta_minutes(d["prep_time"], km) for d in matches)
        v["matching_dishes"] = [_dish_view(d, km) for d in matches[:5]]
        out.append(v)
    keyf = {"rating": lambda x: (-x["rating"], x["eta_minutes"]), "eta": lambda x: (x["eta_minutes"], -x["rating"]),
            "price": lambda x: (min(d["price"] for d in x["matching_dishes"]), -x["rating"])}.get(sort_by or "rating")
    out.sort(key=keyf)
    lim = max(1, min(int(limit or 8), 20))
    return {"count": len(out), "restaurants": out[:lim], "city": city_n or None,
            "note": "Only dishes that are safe for your diet and allergens are listed."
                    + (f" {hidden_total} matching dishes were hidden for your profile." if hidden_total else "")}


def get_menu(user: dict, restaurant_id: str, only_safe: bool = True, max_price=None, veg_only=None) -> dict:
    r = db.q1("SELECT * FROM restaurants WHERE id=?", (restaurant_id,))
    if not r:
        raise TwiggyError("NOT_FOUND", f"no restaurant {restaurant_id}")
    km = distance_km(user_location(user, r["city"] if not user["city"] else None), r)
    dishes, hidden = [], 0
    for d in db.q("SELECT * FROM dishes WHERE restaurant_id=? AND available=1 ORDER BY category, name", (restaurant_id,)):
        if max_price is not None and d["price"] > float(max_price):
            continue
        if veg_only and effective_diet_type(d["diet_type"], d["name"], d["description"]) != "veg":
            continue
        v = _dish_view(d, km, user)
        if only_safe and not v["safe_for_you"]:
            hidden += 1
            continue
        dishes.append(v)
    res = _rest_view(r, km)
    res.update({"eta_minutes_base": eta_minutes(0, km), "menu": dishes, "hidden_for_your_profile": hidden})
    if not r["is_open"]:
        res["warning"] = "This restaurant is closed right now; orders cannot be placed."
    return res


# =============================================================== cart
def _cart_rows(user_id: int):
    return db.q("SELECT ci.quantity, ci.restaurant_id, d.* FROM cart_items ci JOIN dishes d ON d.id=ci.dish_id "
                "WHERE ci.user_id=? ORDER BY d.name", (user_id,))


def add_to_cart(user: dict, dish_id: str, quantity: int = 1, replace: bool = False, clear_existing: bool = False) -> dict:
    quantity = int(quantity)
    if quantity < 0 or quantity > 20:
        raise TwiggyError("INVALID_QUANTITY", "quantity must be between 1 and 20")
    d = db.q1("SELECT * FROM dishes WHERE id=?", (dish_id,))
    if not d or not d["available"]:
        raise TwiggyError("NOT_FOUND", f"dish {dish_id} not found or unavailable")
    if replace and quantity == 0:
        return remove_from_cart(user, dish_id)
    if quantity < 1:
        raise TwiggyError("INVALID_QUANTITY", "quantity must be at least 1")
    r = db.q1("SELECT * FROM restaurants WHERE id=?", (d["restaurant_id"],))
    if not r["is_open"]:
        raise TwiggyError("RESTAURANT_CLOSED", f"{r['name']} is closed right now, so nothing can be added.")
    why = _violations(user, d)
    if why:  # HARD guardrail: allergens + diet are checked here, in code
        code = "ALLERGEN_CONFLICT" if any("allergen" in w for w in why) else "DIET_CONFLICT"
        raise TwiggyError(code, f"Cannot add '{d['name']}': " + "; ".join(why) + ".", dish_id=dish_id)
    existing = db.q("SELECT * FROM cart_items WHERE user_id=?", (user["id"],))
    with db.tx() as c:
        if existing and clear_existing:          # explicit "start a new cart with just this"
            c.execute("DELETE FROM cart_items WHERE user_id=?", (user["id"],))
        elif existing and existing[0]["restaurant_id"] != d["restaurant_id"]:
            raise TwiggyError("CART_OTHER_RESTAURANT",
                              "Your cart has items from another restaurant. Ask the user, then retry with clear_existing=true.")
        cur = c.execute("SELECT quantity FROM cart_items WHERE user_id=? AND dish_id=?", (user["id"], dish_id)).fetchone()
        newq = quantity if (replace or not cur) else cur["quantity"] + quantity
        if newq > 20:
            raise TwiggyError("INVALID_QUANTITY", "max 20 of one dish per order")
        c.execute("INSERT OR REPLACE INTO cart_items VALUES (?,?,?,?)", (user["id"], dish_id, d["restaurant_id"], newq))
    return view_cart(user)


def remove_from_cart(user: dict, dish_id: str) -> dict:
    with db.tx() as c:
        c.execute("DELETE FROM cart_items WHERE user_id=? AND dish_id=?", (user["id"], dish_id))
    return view_cart(user)


def clear_cart(user: dict) -> dict:
    with db.tx() as c:
        c.execute("DELETE FROM cart_items WHERE user_id=?", (user["id"],))
    return view_cart(user)


def view_cart(user: dict) -> dict:
    rows = _cart_rows(user["id"])
    if not rows:
        return {"empty": True, "items": [], "subtotal": 0, "delivery_fee": 0, "total": 0, "budget": user["budget"],
                "over_budget": False, "requires_high_value_confirmation": False, "restaurant": None, "eta_minutes": None,
                "warnings": []}
    r = db.q1("SELECT * FROM restaurants WHERE id=?", (rows[0]["restaurant_id"],))
    km = distance_km(user_location(user, r["city"] if not user["city"] else None), r)
    items, subtotal, warnings = [], 0.0, []
    for d in rows:
        line = round(d["price"] * d["quantity"], 2)
        subtotal += line
        why = _violations(user, d)
        if why:
            warnings.append(f"'{d['name']}' no longer fits your profile: {'; '.join(why)}")
        items.append({"dish_id": d["id"], "name": d["name"], "quantity": d["quantity"], "unit_price": d["price"],
                      "line_total": line, "spice_level": d["spice"]})
    if not r["is_open"]:
        warnings.append(f"{r['name']} is closed right now.")
    if km > config.MAX_DELIVERY_KM:
        warnings.append(f"{r['name']} is {km:.0f} km away (outside your delivery area); delivery may be much slower.")
    fee = delivery_fee(km)
    total = round(subtotal + fee, 2)
    prep = max(d["prep_time"] for d in rows)
    return {"empty": False, "restaurant": {"id": r["id"], "name": r["name"], "is_open": bool(r["is_open"])}, "items": items,
            "subtotal": round(subtotal, 2), "delivery_fee": fee, "total": total, "eta_minutes": eta_minutes(prep, km),
            "budget": user["budget"], "over_budget": total > user["budget"],
            "requires_high_value_confirmation": total > config.HIGH_VALUE_LIMIT, "warnings": warnings}


# =============================================================== preview / place
def _fingerprint(user: dict, rows, total: float) -> str:
    payload = json.dumps({"u": user["id"], "diet": user["diet"], "al": sorted(canon_allergens(user["allergens"])),
                          "items": sorted((d["id"], d["quantity"], d["price"]) for d in rows), "total": total})
    return hashlib.sha256(payload.encode()).hexdigest()


def _validate_cart_for_order(user: dict, rows) -> dict:
    if not rows:
        raise TwiggyError("CART_EMPTY", "Your cart is empty.")
    r = db.q1("SELECT * FROM restaurants WHERE id=?", (rows[0]["restaurant_id"],))
    if not r["is_open"]:
        raise TwiggyError("RESTAURANT_CLOSED", f"{r['name']} is closed right now, so the order cannot be placed.")
    for d in rows:
        why = _violations(user, d)
        if why:
            code = "ALLERGEN_CONFLICT" if any("allergen" in w for w in why) else "DIET_CONFLICT"
            raise TwiggyError(code, f"'{d['name']}' in your cart is not allowed for your profile: {'; '.join(why)}. Remove it first.")
    return r


def preview_order(user: dict, max_budget: float | None = None) -> dict:
    rows = _cart_rows(user["id"])
    _validate_cart_for_order(user, rows)
    cart = view_cart(user)
    budget = float(max_budget) if max_budget else user["budget"]
    over = cart["total"] > budget
    high = cart["total"] > config.HIGH_VALUE_LIMIT
    cid = "cf_" + secrets.token_urlsafe(12)
    now = time.time()
    with db.tx() as c:
        c.execute("UPDATE confirmations SET used=1 WHERE user_id=? AND used=0", (user["id"],))  # one live preview at a time
        c.execute("INSERT INTO confirmations VALUES (?,?,?,?,?,?,?,0,?)",
                  (cid, user["id"], _fingerprint(user, rows, cart["total"]), cart["total"], int(high), int(over),
                   now + config.CONFIRMATION_TTL_SECONDS, now))
    notes = []
    if over:
        notes.append(f"Total ₹{cart['total']:.0f} is above the budget of ₹{budget:.0f}. Tell the user and get a clear OK "
                     "before placing; place_order needs acknowledge_over_budget=true.")
    if high:
        notes.append(f"Total is above ₹{config.HIGH_VALUE_LIMIT}. Ask the user to confirm this large order explicitly; "
                     "place_order needs acknowledge_high_value=true.")
    return {"confirmation_id": cid, "expires_in_seconds": config.CONFIRMATION_TTL_SECONDS, "restaurant": cart["restaurant"]["name"],
            "items": cart["items"], "subtotal": cart["subtotal"], "delivery_fee": cart["delivery_fee"], "total": cart["total"],
            "eta_minutes": cart["eta_minutes"], "delivery_address": user["address"] or "(no address saved)",
            "over_budget": over, "budget": budget, "requires_high_value_confirmation": high,
            "notes": notes, "next_step": "Show this summary to the user. Only call place_order after they clearly say yes."}


def place_order(user: dict, confirmation_id: str, acknowledge_high_value: bool = False,
                acknowledge_over_budget: bool = False) -> dict:
    bad = TwiggyError("INVALID_CONFIRMATION", "Missing, unknown, used, expired or stale confirmation id. "
                      "Call preview_order again and show the user the new summary.")
    if not confirmation_id:
        raise bad
    with db.tx() as c:
        cf = c.execute("SELECT * FROM confirmations WHERE id=? AND user_id=?", (confirmation_id, user["id"])).fetchone()
        if not cf or cf["used"] or cf["expires_at"] < time.time():
            raise bad
        rows = c.execute("SELECT ci.quantity, ci.restaurant_id, d.* FROM cart_items ci JOIN dishes d ON d.id=ci.dish_id "
                         "WHERE ci.user_id=? ORDER BY d.name", (user["id"],)).fetchall()
        r = _validate_cart_for_order(user, rows)
        km = distance_km(user_location(user, r["city"] if not user["city"] else None), r)
        subtotal = sum(d["price"] * d["quantity"] for d in rows)
        total = round(subtotal + delivery_fee(km), 2)
        if _fingerprint(user, rows, total) != cf["cart_fingerprint"]:
            raise TwiggyError("CART_CHANGED", "The cart changed after the preview. Call preview_order again and re-confirm with the user.")
        if cf["needs_high_value_ack"] and not acknowledge_high_value:
            raise TwiggyError("HIGH_VALUE_CONFIRMATION_REQUIRED",
                              f"Orders above ₹{config.HIGH_VALUE_LIMIT} need an explicit second confirmation from the user. "
                              "Ask them, then retry with acknowledge_high_value=true.")
        if cf["over_budget"] and not acknowledge_over_budget:
            raise TwiggyError("OVER_BUDGET", "This order is over the user's budget. Ask them to confirm, then retry "
                              "with acknowledge_over_budget=true.")
        prep = max(d["prep_time"] for d in rows)
        trav = travel_minutes(km)
        oid = "TW" + secrets.token_hex(4).upper()
        now = time.time()
        snap = [{"dish_id": d["id"], "name": d["name"], "quantity": d["quantity"], "unit_price": d["price"]} for d in rows]
        c.execute("UPDATE confirmations SET used=1 WHERE id=?", (confirmation_id,))
        c.execute("INSERT INTO orders(id,user_id,restaurant_id,restaurant_name,items,total,address,status,eta_minutes,"
                  "prep_minutes,travel_minutes,placed_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (oid, user["id"], r["id"], r["name"], json.dumps(snap), total, user["address"], "PLACED", prep + trav,
                   prep, trav, now, now))
        c.execute("INSERT INTO order_events(order_id,status,at) VALUES (?,?,?)", (oid, "PLACED", now))
        c.execute("DELETE FROM cart_items WHERE user_id=?", (user["id"],))
    return {"order_id": oid, "status": "PLACED", "restaurant": r["name"], "items": snap, "total": total,
            "eta_minutes": prep + trav, "message": "Order placed. Use track_order to follow it."}


# =============================================================== lifecycle simulator
def _thresholds(o) -> dict:
    prep = max(int(o["prep_minutes"]), 3)
    return {"ACCEPTED": 1, "PREPARING": 2, "OUT_FOR_DELIVERY": prep, "DELIVERED": prep + int(o["travel_minutes"])}


def advance_order(oid: str) -> None:
    """Move an order forward based on elapsed (simulated) time. Cheap and idempotent."""
    with db.tx() as c:
        o = c.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        if not o or o["status"] in ("DELIVERED", "CANCELLED"):
            return
        sim_min = (time.time() - o["placed_at"]) / max(config.SIM_SECONDS_PER_MIN, 0.001) / 1.0
        sim_min = sim_min / 1.0
        th = _thresholds(o)
        target = "PLACED"
        for s in STATUSES[1:]:
            if sim_min >= th[s]:
                target = s
        if STATUSES.index(target) > STATUSES.index(o["status"]):
            for s in STATUSES[STATUSES.index(o["status"]) + 1: STATUSES.index(target) + 1]:
                c.execute("INSERT INTO order_events(order_id,status,at) VALUES (?,?,?)",
                          (oid, s, o["placed_at"] + th[s] * config.SIM_SECONDS_PER_MIN))
            c.execute("UPDATE orders SET status=?, updated_at=? WHERE id=?", (target, time.time(), oid))


def _order_view(o, user_view: bool = True) -> dict:
    items = json.loads(o["items"])
    evs = [{"status": e["status"], "at": e["at"]} for e in
           db.q("SELECT status, at FROM order_events WHERE order_id=? ORDER BY id", (o["id"],))]
    out = {"order_id": o["id"], "status": o["status"], "restaurant": o["restaurant_name"], "items": items,
           "total": o["total"], "placed_at": o["placed_at"], "timeline": evs}
    if o["status"] in ("DELIVERED", "CANCELLED"):
        out["eta_minutes_remaining"] = 0
    else:
        th = _thresholds(o)
        elapsed = (time.time() - o["placed_at"]) / max(config.SIM_SECONDS_PER_MIN, 0.001)
        out["eta_minutes_remaining"] = max(0, int(math.ceil(th["DELIVERED"] - elapsed)))
    out["cancellable"] = o["status"] in ("PLACED", "ACCEPTED")
    return out


def _own_order(user: dict, order_id: str | None):
    if order_id:
        o = db.q1("SELECT * FROM orders WHERE id=? AND user_id=?", (order_id, user["id"]))
    else:
        o = db.q1("SELECT * FROM orders WHERE user_id=? ORDER BY placed_at DESC LIMIT 1", (user["id"],))
    if not o:
        raise TwiggyError("NOT_FOUND", "No such order for your account." if order_id else "You have no orders yet.")
    return o


def track_order(user: dict, order_id: str | None = None) -> dict:
    o = _own_order(user, order_id)
    advance_order(o["id"])
    return _order_view(db.q1("SELECT * FROM orders WHERE id=?", (o["id"],)))


def cancel_order(user: dict, order_id: str) -> dict:
    o = _own_order(user, order_id)
    advance_order(o["id"])
    with db.tx() as c:
        o = c.execute("SELECT * FROM orders WHERE id=? AND user_id=?", (order_id, user["id"])).fetchone()
        if o["status"] == "CANCELLED":
            raise TwiggyError("ALREADY_CANCELLED", "This order is already cancelled.")
        if o["status"] not in ("PLACED", "ACCEPTED"):
            raise TwiggyError("NOT_CANCELLABLE", f"Order is already {o['status']}; it can only be cancelled before preparation starts.")
        now = time.time()
        c.execute("UPDATE orders SET status='CANCELLED', cancelled_at=?, updated_at=? WHERE id=?", (now, now, order_id))
        c.execute("INSERT INTO order_events(order_id,status,at) VALUES (?,?,?)", (order_id, "CANCELLED", now))
    return _order_view(db.q1("SELECT * FROM orders WHERE id=?", (order_id,)))


def list_orders(user: dict, limit: int = 20) -> list[dict]:
    rows = db.q("SELECT id FROM orders WHERE user_id=? ORDER BY placed_at DESC LIMIT ?", (user["id"], limit))
    out = []
    for r in rows:
        advance_order(r["id"])
        out.append(_order_view(db.q1("SELECT * FROM orders WHERE id=?", (r["id"],))))
    return out


def usual_orders(user: dict) -> dict | None:
    """Preference memory: most-ordered restaurant and the items from the latest order there."""
    rows = db.q("SELECT * FROM orders WHERE user_id=? AND status!='CANCELLED' ORDER BY placed_at DESC", (user["id"],))
    if not rows:
        return None
    counts: dict[str, int] = {}
    for o in rows:
        counts[o["restaurant_id"]] = counts.get(o["restaurant_id"], 0) + 1
    rid = max(counts, key=lambda k: (counts[k], k))
    last = next(o for o in rows if o["restaurant_id"] == rid)
    return {"restaurant_id": rid, "restaurant_name": last["restaurant_name"], "times_ordered": counts[rid],
            "usual_items": [{"dish_id": i["dish_id"], "name": i["name"], "quantity": i["quantity"]} for i in json.loads(last["items"])]}
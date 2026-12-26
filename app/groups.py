"""Group orders: the host shares a link, friends (no account needed) add dishes from the host's restaurant,
then the host merges everything into their own cart and goes through the normal preview -> "yes" -> place flow.

Safety stays in code: friends can only see and add dishes that are safe for the HOST's profile (diet + allergens),
and the merge goes through the same `svc.add_to_cart` guardrails again. Nothing is ever ordered from the shared page.
"""
import re
import secrets
import time
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import config, db
from . import services as svc

router = APIRouter()

GROUP_TTL_S = 6 * 3600
MAX_ITEMS = 40
MAX_QTY = 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS group_orders (
  code TEXT PRIMARY KEY, owner_id INTEGER NOT NULL, restaurant_id TEXT NOT NULL,
  created_at REAL NOT NULL, closed INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS group_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL, who TEXT NOT NULL,
  dish_id TEXT NOT NULL, quantity INTEGER NOT NULL, created_at REAL NOT NULL);
"""
_ready = False


def _ensure() -> None:
    global _ready
    if not _ready:
        db.conn().executescript(SCHEMA)
        _ready = True


def _owner_auth(authorization: Optional[str] = Header(None), token: Optional[str] = Query(None)) -> dict:
    t = authorization[7:].strip() if authorization and authorization.lower().startswith("bearer ") else token
    u = svc.user_from_token(t)
    if not u:
        raise HTTPException(401, "invalid or missing bearer token")
    return u


def _group(code: str):
    _ensure()
    g = db.q1("SELECT * FROM group_orders WHERE code=?", (code,))
    if not g:
        raise svc.TwiggyError("NOT_FOUND", "this group link does not exist")
    return g


def _open_group(code: str):
    g = _group(code)
    if g["closed"]:
        raise svc.TwiggyError("GROUP_CLOSED", "the host already merged this group order into their cart")
    if time.time() - g["created_at"] > GROUP_TTL_S:
        raise svc.TwiggyError("GROUP_EXPIRED", "this group link has expired")
    return g


def _owner(g) -> dict:
    row = db.q1("SELECT * FROM users WHERE id=?", (g["owner_id"],))
    return svc._user_dict(row)


def _clean_name(s: str) -> str:
    s = re.sub(r"\s+", " ", (s or "").strip())[:30]
    if not s:
        raise svc.TwiggyError("INVALID_NAME", "please tell us your name")
    return s


def _items(code: str) -> list[dict]:
    rows = db.q("SELECT gi.id, gi.who, gi.quantity, d.id AS dish_id, d.name, d.price FROM group_items gi "
                "JOIN dishes d ON d.id=gi.dish_id WHERE gi.code=? ORDER BY gi.id", (code,))
    return [{"id": r["id"], "who": r["who"], "dish_id": r["dish_id"], "name": r["name"], "quantity": r["quantity"],
             "price": r["price"], "line_total": round(r["price"] * r["quantity"], 2)} for r in rows]


# ---------------------------------------------------------------- host actions
class GroupCreate(BaseModel):
    restaurant_id: Optional[str] = None


@router.post("/api/groups")
def create_group(b: GroupCreate, u: dict = Depends(_owner_auth)):
    _ensure()
    rid = b.restaurant_id
    if not rid:
        rows = svc._cart_rows(u["id"])
        rid = rows[0]["restaurant_id"] if rows else None
    if not rid:
        raise svc.TwiggyError("NO_RESTAURANT", "Add a dish to your cart first (it picks the restaurant), or pass restaurant_id.")
    r = db.q1("SELECT * FROM restaurants WHERE id=?", (rid,))
    if not r:
        raise svc.TwiggyError("NOT_FOUND", f"no restaurant {rid}")
    if not r["is_open"]:
        raise svc.TwiggyError("RESTAURANT_CLOSED", f"{r['name']} is closed right now.")
    code = secrets.token_urlsafe(6).replace("_", "x").replace("-", "y")[:8]
    with db.tx() as c:
        c.execute("INSERT INTO group_orders (code, owner_id, restaurant_id, created_at) VALUES (?,?,?,?)",
                  (code, u["id"], rid, time.time()))
    return {"code": code, "path": f"/g/{code}", "restaurant": r["name"]}


@router.post("/api/groups/{code}/merge")
def merge_group(code: str, u: dict = Depends(_owner_auth)):
    g = _open_group(code)
    if g["owner_id"] != u["id"]:
        raise HTTPException(403, "only the host can merge this group order")
    totals: dict[str, int] = {}
    for row in svc._cart_rows(u["id"]):                      # the host's own cart items stay (same restaurant only)
        if row["restaurant_id"] == g["restaurant_id"]:
            totals[row["id"]] = totals.get(row["id"], 0) + row["quantity"]
    for it in _items(code):
        totals[it["dish_id"]] = totals.get(it["dish_id"], 0) + it["quantity"]
    if not totals:
        raise svc.TwiggyError("EMPTY_GROUP", "nobody has added anything yet")
    cart = None
    for i, (dish_id, qty) in enumerate(totals.items()):
        cart = svc.add_to_cart(u, dish_id, min(qty, 20), replace=True, clear_existing=(i == 0))   # same guardrails as any add
    with db.tx() as c:
        c.execute("UPDATE group_orders SET closed=1 WHERE code=?", (code,))
    return cart


# ---------------------------------------------------------------- friends (no account)
@router.get("/api/groups/{code}")
def group_state(code: str):
    g = _group(code)
    owner = _owner(g)
    menu = svc.get_menu(owner, g["restaurant_id"], True)                         # only dishes safe for the host's profile
    items = _items(code)
    return {"code": code, "host": (owner.get("name") or "Your friend").split(" ")[0], "closed": bool(g["closed"]),
            "expired": time.time() - g["created_at"] > GROUP_TTL_S,
            "restaurant": {"id": menu["id"], "name": menu["name"], "is_open": menu.get("is_open", True)},
            "menu": [{"id": d["id"], "name": d["name"], "price": d["price"], "diet_type": d["diet_type"],
                      "spice_level": d["spice_level"]} for d in menu["menu"]],
            "items": items, "total": round(sum(i["line_total"] for i in items), 2)}


class GroupAdd(BaseModel):
    who: str = Field(min_length=1, max_length=60)
    dish_id: str
    quantity: int = Field(default=1, ge=1, le=MAX_QTY)


@router.post("/api/groups/{code}/items")
def group_add(code: str, b: GroupAdd):
    g = _open_group(code)
    who = _clean_name(b.who)
    d = db.q1("SELECT * FROM dishes WHERE id=? AND restaurant_id=? AND available=1", (b.dish_id, g["restaurant_id"]))
    if not d:
        raise svc.TwiggyError("NOT_FOUND", "that dish is not on this restaurant's menu")
    if svc._violations(_owner(g), d):                                             # hard check, same rule as the host's cart
        raise svc.TwiggyError("NOT_ALLOWED", "this dish can't be added to this order (diet or allergen settings of the host).")
    if db.q1("SELECT COUNT(*) AS n FROM group_items WHERE code=?", (code,))["n"] >= MAX_ITEMS:
        raise svc.TwiggyError("GROUP_FULL", f"a group order can have at most {MAX_ITEMS} items")
    with db.tx() as c:
        c.execute("INSERT INTO group_items (code, who, dish_id, quantity, created_at) VALUES (?,?,?,?,?)",
                  (code, who, b.dish_id, b.quantity, time.time()))
    return group_state(code)


@router.delete("/api/groups/{code}/items/{item_id}")
def group_remove(code: str, item_id: int, who: str = Query(...)):
    _open_group(code)
    with db.tx() as c:
        c.execute("DELETE FROM group_items WHERE id=? AND code=? AND who=?", (item_id, code, _clean_name(who)))
    return group_state(code)


@router.get("/g/{code}")
def group_page(code: str):
    return FileResponse(config.BASE_DIR / "static" / "group.html")
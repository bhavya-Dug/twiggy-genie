"""Twiggy backend: REST commerce API + MCP endpoint (/mcp) + Genie web app, in one deployable process.

Run:  uvicorn app.main:application --host 0.0.0.0 --port 8000
"""
import asyncio
import contextlib
import json
import time
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import config, db, seed
from . import services as svc
from .mcp_server import build_app as build_mcp_app
from .mcp_server import mcp
from .groups import router as groups_router

_mcp_asgi = build_mcp_app()  # must exist before lifespan so the session manager is created


@contextlib.asynccontextmanager
async def lifespan(_app):
    db.init_db()
    print("[twiggy]", seed.seed())
    async with mcp.session_manager.run():
        yield


app = FastAPI(title="Twiggy Commerce API", version="1.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
                   expose_headers=["Mcp-Session-Id"])


@app.exception_handler(svc.TwiggyError)
async def _twiggy_error(_req, e: svc.TwiggyError):
    status = {"NOT_FOUND": 404, "BAD_CREDENTIALS": 401, "EMAIL_TAKEN": 409}.get(e.code, 400)
    return JSONResponse(e.to_dict(), status_code=status)


# ------------------------------------------------------------------ auth dependency
def current_user(authorization: Optional[str] = Header(None), token: Optional[str] = Query(None)) -> dict:
    t = authorization[7:].strip() if authorization and authorization.lower().startswith("bearer ") else token
    u = svc.user_from_token(t)
    if not u:
        raise HTTPException(401, "invalid or missing bearer token")
    return u


# ------------------------------------------------------------------ schemas
class Signup(BaseModel):
    email: str = Field(min_length=3)
    password: str = Field(min_length=6)
    name: str = ""
    address: str = ""
    city: str = ""
    diet: str = "nonveg"
    allergens: list[str] = []
    budget: int = 500


class Login(BaseModel):
    email: str
    password: str


class ProfileUpdate(BaseModel):
    name: Optional[str] = None
    address: Optional[str] = None
    city: Optional[str] = None
    diet: Optional[str] = None
    allergens: Optional[list[str]] = None
    budget: Optional[int] = None
    lat: Optional[float] = None
    lng: Optional[float] = None


class EvalProfile(BaseModel):
    diet: str = "nonveg"
    allergens: list[str] = []
    city: str = ""
    budget: int = 500


class CartAdd(BaseModel):
    dish_id: str
    quantity: int = 1
    replace: bool = False
    clear_existing: bool = False


class PreviewReq(BaseModel):
    max_budget: Optional[float] = None


class PlaceReq(BaseModel):
    confirmation_id: str
    acknowledge_high_value: bool = False
    acknowledge_over_budget: bool = False


class ChatReq(BaseModel):
    message: str
    history: list[dict] = []


# ------------------------------------------------------------------ routes
@app.get("/health")
def health():
    n = db.q1("SELECT COUNT(*) n FROM restaurants")["n"]
    src = db.q1("SELECT value FROM meta WHERE key='dataset_source'")
    return {"ok": True, "restaurants": n, "dataset": src["value"] if src else None}


@app.post("/api/auth/signup")
def signup(b: Signup):
    u = svc.create_user(b.email, b.password, b.name, b.address, b.city, b.diet, b.allergens, b.budget)
    return {"token": svc.issue_token(u["id"]), "user": svc.public_user(u)}


@app.post("/api/auth/login")
def login(b: Login):
    u, tok = svc.login(b.email, b.password)
    return {"token": tok, "user": svc.public_user(u)}


@app.get("/api/me")
def me(u: dict = Depends(current_user)):
    return svc.public_user(u)


@app.put("/api/me")
def update_me(b: ProfileUpdate, u: dict = Depends(current_user)):
    return svc.public_user(svc.update_profile(u, **b.model_dump()))


@app.post("/api/eval/token")
def eval_token(b: EvalProfile):
    """Contract used by Twiggy's automated tests: fresh user with this profile -> bearer token (works on /mcp too)."""
    if not config.ENABLE_EVAL_TOKEN:
        raise HTTPException(404, "disabled")
    u = svc.create_user(None, None, name="Eval user", address=f"Eval address, {b.city}".strip(", "), city=b.city,
                        diet=b.diet, allergens=b.allergens, budget=b.budget)
    return {"token": svc.issue_token(u["id"], kind="eval")}


@app.get("/api/restaurants")
def api_search(u: dict = Depends(current_user), query: str | None = None, cuisine: str | None = None,
               veg_only: bool | None = None, max_price: float | None = None, min_rating: float | None = None,
               max_eta_minutes: int | None = None, min_spice: int | None = None, max_spice: int | None = None,
               city: str | None = None, sort_by: str = "rating", limit: int = 8):
    return svc.search_restaurants(u, query, cuisine, veg_only, max_price, min_rating, max_eta_minutes, min_spice,
                                  max_spice, city, True, sort_by, limit)


@app.get("/api/restaurants/{rid}/menu")
def api_menu(rid: str, u: dict = Depends(current_user), max_price: float | None = None, veg_only: bool | None = None):
    return svc.get_menu(u, rid, True, max_price, veg_only)


@app.get("/api/cart")
def api_cart(u: dict = Depends(current_user)):
    return svc.view_cart(u)


@app.post("/api/cart/items")
def api_cart_add(b: CartAdd, u: dict = Depends(current_user)):
    return svc.add_to_cart(u, b.dish_id, b.quantity, b.replace, b.clear_existing)


@app.delete("/api/cart/items/{dish_id}")
def api_cart_remove(dish_id: str, u: dict = Depends(current_user)):
    return svc.remove_from_cart(u, dish_id)


@app.delete("/api/cart")
def api_cart_clear(u: dict = Depends(current_user)):
    return svc.clear_cart(u)


@app.post("/api/orders/preview")
def api_preview(b: PreviewReq, u: dict = Depends(current_user)):
    return svc.preview_order(u, b.max_budget)


@app.post("/api/orders")
def api_place(b: PlaceReq, u: dict = Depends(current_user)):
    return svc.place_order(u, b.confirmation_id, b.acknowledge_high_value, b.acknowledge_over_budget)


@app.get("/api/orders")
def api_orders(u: dict = Depends(current_user)):
    return svc.list_orders(u)


@app.get("/api/orders/{oid}")
def api_track(oid: str, u: dict = Depends(current_user)):
    return svc.track_order(u, oid)


@app.post("/api/orders/{oid}/cancel")
def api_cancel(oid: str, u: dict = Depends(current_user)):
    return svc.cancel_order(u, oid)


@app.get("/api/orders/{oid}/events")
async def api_order_events(oid: str, request: Request, u: dict = Depends(current_user)):
    """Server-Sent Events: pushes a message every time the order status changes, until it ends."""
    svc.track_order(u, oid)  # 404 early if not yours

    async def gen():
        last = None
        deadline = time.time() + 3600
        while time.time() < deadline:
            if await request.is_disconnected():
                return
            view = await asyncio.to_thread(svc.track_order, u, oid)
            if view["status"] != last:
                last = view["status"]
                yield f"event: status\ndata: {json.dumps(view)}\n\n"
            if last in ("DELIVERED", "CANCELLED"):
                return
            await asyncio.sleep(1)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/usual")
def api_usual(u: dict = Depends(current_user)):
    return svc.usual_orders(u) or {}


@app.post("/api/chat")
async def api_chat(b: ChatReq, request: Request, authorization: Optional[str] = Header(None),
                   u: dict = Depends(current_user)):
    """Genie: streams server-sent events (token / tool_call / tool_result / cart / order_status / done)."""
    from .agent import run_turn

    tok = authorization[7:].strip() if authorization else request.query_params.get("token")

    async def gen():
        async for ev in run_turn(u, tok, b.history, b.message):
            yield f"event: {ev['type']}\ndata: {json.dumps(ev, default=str)}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


app.include_router(groups_router)          # group orders: /api/groups/*, /g/{code}


@app.get("/")
def index():
    return FileResponse(config.BASE_DIR / "static" / "index.html")


# ------------------------------------------------------------------ top-level ASGI: /mcp -> MCP server, rest -> FastAPI
async def application(scope, receive, send):
    if scope["type"] in ("http",) and scope["path"].rstrip("/") == "/mcp":
        scope = dict(scope, path="/mcp")
        return await _mcp_asgi(scope, receive, send)
    return await app(scope, receive, send)
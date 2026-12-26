import json
import threading
import time

import httpx
import pytest
import uvicorn

from app.agent import is_affirmative


def _serve(app, port):
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    srv = uvicorn.Server(cfg)
    threading.Thread(target=srv.run, daemon=True).start()
    for _ in range(100):
        if srv.started:
            return srv
        time.sleep(0.1)
    raise RuntimeError("server did not start")


@pytest.fixture(scope="module")
def servers():
    from app.main import application
    import fake_llm
    a = _serve(application, 8765)
    b = _serve(fake_llm.app, 8766)
    yield
    a.should_exit = b.should_exit = True


def _token(**profile):
    p = {"diet": "veg", "allergens": ["peanut"], "city": "Hyderabad", "budget": 5000, **profile}
    return httpx.post("http://127.0.0.1:8765/api/eval/token", json=p).json()["token"]


def _chat(token, message, history=()):
    evs = []
    with httpx.stream("POST", "http://127.0.0.1:8765/api/chat", json={"message": message, "history": list(history)},
                      headers={"Authorization": f"Bearer {token}"}, timeout=60) as r:
        for line in r.iter_lines():
            if line.startswith("data:"):
                evs.append(json.loads(line[5:]))
    return evs


def test_is_affirmative():
    for y in ("yes", "Yes!", "ok", "yes please", "haan", "kar do", "go ahead", "place it", "avunu", "Yes, place it"):
        assert is_affirmative(y), y
    for n in ("no", "yes but make it two", "wait", "make it two", "order biryani", "not yet", "yes no", "cancel"):
        assert not is_affirmative(n), n


def test_preview_then_yes_places_order(servers):
    t = _token()
    evs = _chat(t, "order something veg")
    names = [e["name"] for e in evs if e["type"] == "tool_call"]
    assert names == ["search_restaurants", "add_to_cart", "preview_order"]          # preview shown, nothing placed
    assert any(e["type"] == "cart" and e["cart"] and not e["cart"]["empty"] for e in evs)
    assert not any(e["type"] == "order_placed" for e in evs)
    evs2 = _chat(t, "yes", history=[{"role": "user", "content": "order something veg"}, {"role": "assistant", "content": "Shall I place it?"}])
    assert any(e["type"] == "order_placed" for e in evs2)                           # gate used the REAL confirmation id, not the model's guess
    assert evs2[-1]["type"] == "done" and evs2[-1]["usage"]["prompt_tokens"] > 0


def test_model_cannot_place_in_same_turn_as_preview(servers):
    t = _token()
    evs = _chat(t, "PREMATURE order something veg")
    place = [e for e in evs if e["type"] == "tool_result" and e["name"] == "place_order"][0]
    assert not place["ok"] and "BLOCKED by Genie" in place["result"]
    assert not any(e["type"] == "order_placed" for e in evs)


def test_yes_without_any_preview_is_blocked(servers):
    t = _token()
    evs = _chat(t, "yes")
    place = [e for e in evs if e["type"] == "tool_result" and e["name"] == "place_order"][0]
    assert not place["ok"]
    assert not any(e["type"] == "order_placed" for e in evs)


def test_high_value_needs_second_yes(servers):
    t = _token(budget=100000)
    # build a big cart straight through the REST API, then let the agent preview it
    me = httpx.get("http://127.0.0.1:8765/api/restaurants?veg_only=true&min_rating=0&limit=1&max_price=100000", headers={"Authorization": f"Bearer {t}"}).json()
    dish = max(me["restaurants"][0]["matching_dishes"], key=lambda d: d["price"])
    H = {"Authorization": f"Bearer {t}"}
    qty = int(2100 // dish["price"]) + 1
    if qty > 20:
        pytest.skip("cannot cross 2000 with this dataset")
    httpx.post("http://127.0.0.1:8765/api/cart/items", json={"dish_id": dish["id"], "quantity": qty, "replace": True}, headers=H)
    _chat(t, "PREMATURE keep going")  # will preview (cart already has items); place attempt is blocked in the same turn
    e1 = _chat(t, "yes")
    r1 = [e for e in e1 if e["type"] == "tool_result" and e["name"] == "place_order"][0]
    assert not r1["ok"] and "above" in r1["result"] and not any(e["type"] == "order_placed" for e in e1)
    e2 = _chat(t, "yes")
    assert any(e["type"] == "order_placed" for e in e2)


def test_junk_reply_is_nudged_once(servers):
    t = _token()
    evs = _chat(t, "JUNKREPLY chicken biryani")
    text = "".join(e.get("text", "") for e in evs if e["type"] == "token")
    assert "shall i place it" in text.lower()                      # model recovered after the nudge
    assert evs[-1]["type"] == "done"
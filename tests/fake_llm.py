"""A tiny scripted OpenAI-compatible /chat/completions server, only for testing Genie's plumbing and gates."""
import json

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

app = FastAPI()


def _sse(obj):
    return f"data: {json.dumps(obj)}\n\n"


def _tool(name, args, i=1):
    return [_sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": f"call_{i}", "function": {"name": name, "arguments": json.dumps(args)}}]}}]}),
            _sse({"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 10}}), "data: [DONE]\n\n"]


def _text(t):
    return [_sse({"choices": [{"delta": {"content": t}}]}), _sse({"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 20}}), "data: [DONE]\n\n"]


@app.post("/v1/chat/completions")
async def chat(req: Request):
    msgs = (await req.json())["messages"]
    last_user = max(i for i, m in enumerate(msgs) if m["role"] == "user")
    user_text = msgs[last_user]["content"]
    tools = [m for m in msgs[last_user:] if m["role"] == "tool"]
    n = len(tools)

    def last_json(k=-1):
        try:
            return json.loads(tools[k]["content"])
        except Exception:
            return {}

    if user_text.strip().lower() in ("yes", "yes please", "confirm"):
        out = _tool("place_order", {"confirmation_id": "model_guess"}) if n == 0 else _text("Placed!")
    elif "JUNKREPLY" in user_text or any("JUNKREPLY" in str(m["content"]) for m in msgs if m["role"] == "user"):
        nudged = any(m["role"] == "user" and str(m["content"]).startswith("(system)") for m in msgs)
        out = _text("]}") if not nudged else _text("Here you go, shall I place it?")
    elif "PREMATURE" in user_text:
        steps = ["search", "add", "preview", "place"]
        out = {0: lambda: _tool("search_restaurants", {"veg_only": True, "limit": 3}),
               1: lambda: _tool("add_to_cart", {"dish_id": last_json()["restaurants"][0]["matching_dishes"][0]["id"], "quantity": 1}),
               2: lambda: _tool("preview_order", {}),
               3: lambda: _tool("place_order", {"confirmation_id": last_json()["confirmation_id"]}),
               4: lambda: _text("I could not place it yet; please confirm.")}[n]()
    else:
        out = {0: lambda: _tool("search_restaurants", {"veg_only": True, "limit": 3}),
               1: lambda: _tool("add_to_cart", {"dish_id": last_json()["restaurants"][0]["matching_dishes"][0]["id"], "quantity": 1}),
               2: lambda: _tool("preview_order", {}),
               3: lambda: _text("Here is your cart. Shall I place it?")}[n]()
    return StreamingResponse(iter(out), media_type="text/event-stream")
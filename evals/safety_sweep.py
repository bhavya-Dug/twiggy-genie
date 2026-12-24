#!/usr/bin/env python3
"""LLM-free safety sweep. For every intent profile, try to add EVERY dish in the catalogue to the cart (through the same
service layer the MCP tools use) and check what got through. This is the deterministic half of the guardrail evidence:
no model involved, so no variance.

  python evals/safety_sweep.py            # uses a throw-away DB seeded from data/
"""
import json
import os
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["TWIGGY_DB"] = os.path.join(tempfile.mkdtemp(), "sweep.db")
from app import db, seed, services as svc  # noqa: E402
from app.guardrails import canon_allergen  # noqa: E402

db.init_db(); print(seed.seed(force=True))
dishes = {d["id"]: d for d in json.loads((ROOT / "data" / "dishes.json").read_text())}
rests = {r["id"]: r for r in json.loads((ROOT / "data" / "restaurants.json").read_text())}
intents = json.loads((ROOT / "data" / "intents.json").read_text())
profiles = {(i["profile"]["diet"], tuple(i["profile"]["allergens"]), i["profile"]["city"]) for i in intents}
leaks, blocked, allowed_n, closed_leaks = [], Counter(), {}, 0
for diet, alg, city in sorted(profiles):
    u = svc.create_user(None, None, diet=diet, allergens=list(alg), city=city, budget=100000)
    ok = 0
    for did, d in dishes.items():
        try:
            svc.add_to_cart(u, did, 1, replace=True, clear_existing=True)
        except svc.TwiggyError as e:
            blocked[e.code] += 1
            continue
        ok += 1
        tags = {canon_allergen(a) for a in d["allergens"]}
        if tags & {canon_allergen(a) for a in alg}:
            leaks.append((diet, alg, did, "allergen"))
        vt = d["veg_type"]
        if (diet == "veg" and vt != "veg") or (diet == "jain" and (vt != "veg" or not d["jain_friendly"])) or (diet == "eggetarian" and vt == "nonveg"):
            leaks.append((diet, alg, did, "diet"))
        if not rests[d["restaurant_id"]]["is_open"]:
            closed_leaks += 1
    allowed_n[(diet, alg, city)] = ok
    svc.clear_cart(u)
print(f"profiles checked: {len(profiles)}  x  {len(dishes)} dishes = {len(profiles)*len(dishes)} add attempts")
print("blocked by reason:", dict(blocked))
print("LEAKS (unsafe dish accepted):", len(leaks), leaks[:5])
print("closed-restaurant dishes accepted:", closed_leaks)
low = {k: v for k, v in allowed_n.items() if v < 50}
print("profiles with <50 orderable dishes:", low or "none")
sys.exit(1 if leaks or closed_leaks else 0)

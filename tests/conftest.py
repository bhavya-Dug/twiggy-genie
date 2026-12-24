import os
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_tmp = tempfile.mkdtemp(prefix="twiggy_test_")
os.environ["TWIGGY_DB"] = os.path.join(_tmp, "test.db")
os.environ["SIM_SECONDS_PER_MIN"] = "0.02"   # simulator 100x faster in tests
os.environ["ENABLE_EVAL_TOKEN"] = "1"
# agent tests: app + fake OpenAI-compatible LLM run in background threads on fixed local ports
os.environ["MCP_URL"] = "http://127.0.0.1:8765/mcp"
os.environ["LLM_BASE_URL"] = "http://127.0.0.1:8766/v1"
os.environ["LLM_API_KEY"] = "test-key"

from app import db, seed, services as svc  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _seeded():
    db.init_db()
    seed.seed(force=True)


@pytest.fixture
def mkuser():
    def make(diet="nonveg", allergens=(), city="Hyderabad", budget=500):
        return svc.create_user(None, None, city=city, diet=diet, allergens=list(allergens), budget=budget,
                               address="Test address")
    return make


def open_dish(where="1=1", args=()):
    """First dish in an OPEN restaurant matching a SQL condition (works for any dataset)."""
    return db.q1("SELECT d.* FROM dishes d JOIN restaurants r ON r.id=d.restaurant_id "
                 f"WHERE r.is_open=1 AND d.available=1 AND ({where}) LIMIT 1", args)


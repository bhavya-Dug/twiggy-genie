"""Central configuration. Everything is overridable with environment variables."""
import os
from pathlib import Path

try:  # optional: load .env if python-dotenv is installed
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # pragma: no cover
    pass

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("TWIGGY_DATA_DIR", BASE_DIR / "data"))
DB_PATH = os.getenv("TWIGGY_DB", str(BASE_DIR / "twiggy.db"))

# Order simulator: how many real seconds one simulated minute takes.
SIM_SECONDS_PER_MIN = float(os.getenv("SIM_SECONDS_PER_MIN", "2"))

# Commerce rules
HIGH_VALUE_LIMIT = int(os.getenv("HIGH_VALUE_LIMIT", "2000"))  # rupees
CONFIRMATION_TTL_SECONDS = int(os.getenv("CONFIRMATION_TTL_SECONDS", "300"))
DELIVERY_FEE_BASE = float(os.getenv("DELIVERY_FEE_BASE", "0"))
DELIVERY_FEE_PER_KM = float(os.getenv("DELIVERY_FEE_PER_KM", "0"))
TRAVEL_MIN_PER_KM = float(os.getenv("TRAVEL_MIN_PER_KM", "4"))  # ~15 km/h city traffic
TRAVEL_BASE_MIN = float(os.getenv("TRAVEL_BASE_MIN", "5"))
MAX_DELIVERY_KM = float(os.getenv("MAX_DELIVERY_KM", "15"))
MAX_TRAVEL_MIN = float(os.getenv("MAX_TRAVEL_MIN", "90"))

# LLM (any OpenAI-compatible chat-completions endpoint with tool calling)
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL", "gemini-2.0-flash")
# Price per 1M tokens (input, output) used only for the eval cost estimate.
LLM_PRICE_IN = float(os.getenv("LLM_PRICE_IN", "0.10"))
LLM_PRICE_OUT = float(os.getenv("LLM_PRICE_OUT", "0.40"))

# Where Genie finds the MCP server (it talks to it over real HTTP, like any other client).
MCP_URL = os.getenv("MCP_URL", "http://127.0.0.1:8000/mcp")

# Eval-token endpoint. The brief requires it, so it is on by default; set to 0 to disable in prod.
ENABLE_EVAL_TOKEN = os.getenv("ENABLE_EVAL_TOKEN", "1") == "1"

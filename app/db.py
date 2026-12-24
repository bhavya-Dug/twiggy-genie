"""SQLite storage. Small, dependency-free, and easy to swap for Postgres later."""
import json
import sqlite3
import threading
from contextlib import contextmanager

from . import config

_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  email TEXT UNIQUE,
  password_hash TEXT,
  name TEXT DEFAULT '',
  address TEXT DEFAULT '',
  city TEXT DEFAULT '',
  lat REAL, lng REAL,
  diet TEXT NOT NULL DEFAULT 'nonveg',          -- veg | jain | eggetarian | nonveg
  allergens TEXT NOT NULL DEFAULT '[]',          -- JSON list
  budget INTEGER NOT NULL DEFAULT 500,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS tokens (
  token_hash TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id),
  kind TEXT NOT NULL DEFAULT 'session',
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS restaurants (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  cuisine TEXT, city TEXT, lat REAL, lng REAL,
  is_open INTEGER NOT NULL DEFAULT 1,
  rating REAL DEFAULT 0,
  description TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_rest_city ON restaurants(city);
CREATE TABLE IF NOT EXISTS dishes (
  id TEXT PRIMARY KEY,
  restaurant_id TEXT NOT NULL REFERENCES restaurants(id),
  name TEXT NOT NULL,
  description TEXT DEFAULT '',
  category TEXT DEFAULT '',
  price REAL NOT NULL,
  diet_type TEXT NOT NULL DEFAULT 'veg',        -- veg | egg | nonveg
  jain INTEGER NOT NULL DEFAULT 0,
  spice INTEGER NOT NULL DEFAULT 1,              -- 0..5
  allergens TEXT NOT NULL DEFAULT '[]',
  prep_time INTEGER NOT NULL DEFAULT 15,
  rating REAL DEFAULT 0,
  available INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS ix_dish_rest ON dishes(restaurant_id);
CREATE TABLE IF NOT EXISTS cart_items (
  user_id INTEGER NOT NULL REFERENCES users(id),
  dish_id TEXT NOT NULL REFERENCES dishes(id),
  restaurant_id TEXT NOT NULL,
  quantity INTEGER NOT NULL,
  PRIMARY KEY (user_id, dish_id)
);
CREATE TABLE IF NOT EXISTS confirmations (
  id TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id),
  cart_fingerprint TEXT NOT NULL,
  total REAL NOT NULL,
  needs_high_value_ack INTEGER NOT NULL DEFAULT 0,
  over_budget INTEGER NOT NULL DEFAULT 0,
  expires_at REAL NOT NULL,
  used INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
  id TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id),
  restaurant_id TEXT NOT NULL,
  restaurant_name TEXT NOT NULL,
  items TEXT NOT NULL,                           -- JSON snapshot
  total REAL NOT NULL,
  address TEXT DEFAULT '',
  status TEXT NOT NULL,
  eta_minutes INTEGER NOT NULL,
  prep_minutes INTEGER NOT NULL DEFAULT 15,
  travel_minutes INTEGER NOT NULL DEFAULT 10,
  placed_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  cancelled_at REAL
);
CREATE INDEX IF NOT EXISTS ix_orders_user ON orders(user_id);
CREATE TABLE IF NOT EXISTS order_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  order_id TEXT NOT NULL,
  status TEXT NOT NULL,
  at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def conn() -> sqlite3.Connection:
    c = getattr(_local, "conn", None)
    path = config.DB_PATH
    if c is None or getattr(_local, "path", None) != path:
        c = sqlite3.connect(path, check_same_thread=False, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA foreign_keys=ON")
        _local.conn, _local.path = c, path
    return c


def init_db() -> None:
    conn().executescript(SCHEMA)
    conn().commit()


@contextmanager
def tx():
    c = conn()
    try:
        c.execute("BEGIN IMMEDIATE")
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise


def q(sql: str, args: tuple = ()) -> list[sqlite3.Row]:
    return conn().execute(sql, args).fetchall()


def q1(sql: str, args: tuple = ()):
    return conn().execute(sql, args).fetchone()


def jl(s) -> list:
    try:
        v = json.loads(s) if isinstance(s, str) else (s or [])
        return v if isinstance(v, list) else []
    except Exception:
        return []

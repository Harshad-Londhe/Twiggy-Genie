import json
import math
import os
import secrets
import sqlite3
import threading
import psycopg
from psycopg.rows import dict_row
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

cities = {
    "Bengaluru": (12.9716, 77.5946),
    "Mumbai": (19.076, 72.8777),
    "Pune": (18.52, 73.857),
    "Delhi": (28.614, 77.209),
    "Hyderabad": (17.385, 78.487),
    "Chennai": (13.083, 80.27),
}


def load(name):
    with open("data/" + name + ".json") as f:
        return {r["id"]: r for r in json.load(f)}


restaurants = load("restaurants")
for r in restaurants.values():
    del r["description"]
dishes = load("dishes")
menus = {
    k: [d for d in dishes.values() if d["restaurant_id"] == k] for k in restaurants
}
diet = Literal["veg", "jain", "eggetarian", "nonveg"]


def allergens(values):
    result = set()
    for x in values:
        x = x.lower().strip().replace(" ", "_").replace("-", "_").rstrip("s")
        x = {
            "milk": "dairy",
            "groundnut": "peanut",
            "soya": "soy",
            "wheat": "gluten",
            "cashew": "tree_nut",
            "almond": "tree_nut",
        }.get(x, x)
        if x == "nut":
            result.update(["peanut", "tree_nut"])
        elif x in ("peanut", "tree_nut", "soy", "egg", "gluten", "dairy", "shellfish"):
            result.add(x)
        else:
            raise ValueError("Unsupported allergen. Check catalogue coverage.")
    return sorted(result)


class Profile(BaseModel):
    city: str
    address: str = Field(default="City centre", min_length=1, max_length=250)
    lat: float | None = Field(None, ge=-90, le=90)
    lng: float | None = Field(None, ge=-180, le=180)
    diet: Literal["veg", "jain", "eggetarian", "nonveg"] = "veg"
    allergens: list[str] = []
    budget: int = Field(500, gt=0, le=100000)

    @field_validator("allergens")
    @classmethod
    def normalize(cls, v):
        return allergens(v)

    @model_validator(mode="after")
    def valid(self):
        self.city = self.city.strip().title().replace("Bangalore", "Bengaluru")
        if self.city not in cities:
            raise ValueError("Unsupported city")
        if self.lat is None and self.lng is None:
            self.lat, self.lng = cities[self.city]
        if self.lat is None or self.lng is None:
            raise ValueError("Provide both coordinates")
        return self


class Dish(BaseModel):
    id: str
    restaurant_id: str
    name: str
    veg_type: str
    jain_friendly: bool
    spice_level: int
    allergens: list[str]
    price: int
    prep_minutes: int
    rating: float
    eta_minutes: int
    quantity: int = 1


class Restaurant(BaseModel):
    id: str
    name: str
    city: str
    cuisine: str
    rating: float
    is_open: bool
    open_hours: str
    travel_minutes: int
    dishes: list[Dish]


class Search(BaseModel):
    restaurants: list[Restaurant]


class Cart(BaseModel):
    items: list[Dish]
    restaurant: str | None
    total: int
    budget: int
    eta_minutes: int


class Preview(Cart):
    confirmation_id: str
    expires_at: float
    requires_second_confirmation: bool


class Order(Cart):
    order_id: str
    status: str
    created_at: float


class Placement(BaseModel):
    order: Order | None = None
    second_preview: Preview | None = None
    message: str


uid = ContextVar("uid")


# Neon uses a dedicated schema and transaction-local settings for pooled connections.
PG_URL = os.getenv("DATABASE_URL", "").strip()
VERCEL = os.getenv("VERCEL") == "1"
_schema_ready = False
_schema_lock = threading.Lock()

class DatabaseUnavailable(Exception):
    pass

class Postgres:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql, params=()):
        # Only static SQL from this project uses question marks as bind markers.
        return self.connection.execute(sql.replace("?", "%s"), params)

def initialize_postgres():
    global _schema_ready
    with _schema_lock:
        if _schema_ready:
            return
        with psycopg.connect(PG_URL, connect_timeout=8, prepare_threshold=None) as c:
            c.execute("SELECT pg_advisory_xact_lock(827428591)")
            c.execute("CREATE SCHEMA IF NOT EXISTS twiggy")
            c.execute("SET LOCAL search_path TO twiggy")
            c.execute("""
CREATE TABLE IF NOT EXISTS users(
 id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 email TEXT UNIQUE, password TEXT, profile TEXT NOT NULL, cart TEXT DEFAULT '{}',
 ticket TEXT, expires DOUBLE PRECISION, second INTEGER DEFAULT 0,
 snapshot TEXT, chat TEXT DEFAULT '{}');
CREATE TABLE IF NOT EXISTS sessions(hash TEXT PRIMARY KEY, "user" BIGINT NOT NULL REFERENCES users(id), expires DOUBLE PRECISION NOT NULL);
CREATE TABLE IF NOT EXISTS order_budgets("user" BIGINT PRIMARY KEY REFERENCES users(id), amount INTEGER NOT NULL CHECK(amount BETWEEN 1 AND 100000));
CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY, "user" BIGINT NOT NULL REFERENCES users(id), created DOUBLE PRECISION NOT NULL, contents TEXT NOT NULL, cancelled INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS recent ON orders("user",created);
""")
        _schema_ready = True

@contextmanager
def db():
    if PG_URL:
        try:
            initialize_postgres()
            with psycopg.connect(PG_URL, connect_timeout=8, row_factory=dict_row, prepare_threshold=None) as c:
                c.execute("SET LOCAL search_path TO twiggy")
                if uid.get(None) is not None:
                    # Serialize each user's cart, preview and checkout on one row.
                    c.execute("SELECT id FROM users WHERE id=%s FOR UPDATE", (uid.get(),))
                yield Postgres(c)
        except psycopg.errors.UniqueViolation:
            raise
        except psycopg.Error as exc:
            import logging
            logging.error("PostgreSQL error %s SQLSTATE %s", type(exc).__name__, exc.sqlstate)
            raise DatabaseUnavailable() from None
        return
    if VERCEL:
        raise DatabaseUnavailable("Missing DATABASE_URL")

    c = sqlite3.connect(os.getenv("DATABASE", "twiggy.db"), timeout=10)
    c.row_factory = sqlite3.Row
    try:
        with c:
            c.execute("BEGIN IMMEDIATE")
            yield c
    finally:
        c.close()


if not PG_URL and not VERCEL:
  with db() as c:
    c.executescript("""
 CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,email TEXT UNIQUE,password TEXT,profile TEXT,cart TEXT DEFAULT '{}',ticket TEXT,expires REAL,second INTEGER DEFAULT 0,snapshot TEXT,chat TEXT DEFAULT '{}');
 CREATE TABLE IF NOT EXISTS sessions(hash TEXT PRIMARY KEY,user INTEGER,expires REAL);
 CREATE TABLE IF NOT EXISTS order_budgets(user INTEGER PRIMARY KEY, amount INTEGER NOT NULL CHECK(amount BETWEEN 1 AND 100000));
 CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY,user INTEGER,created REAL,contents TEXT,cancelled INTEGER DEFAULT 0);
 CREATE INDEX IF NOT EXISTS recent ON orders(user,created);
 """)


def user(c):
    return c.execute("SELECT * FROM users WHERE id=?", (uid.get(),)).fetchone()


def profile(c, *, saved=False):
    p = Profile.model_validate_json(user(c)["profile"])
    if not saved:
        row = c.execute("SELECT amount FROM order_budgets WHERE \"user\"=?", (uid.get(),)).fetchone()
        if row:
            p.budget = row["amount"]
    return p


def reset_budget(c):
    c.execute("DELETE FROM order_budgets WHERE \"user\"=?", (uid.get(),))


def check(ok, msg):
    if not ok:
        raise ValueError(msg)


def safe(d, p):
    return (
        p.diet == "nonveg"
        or (d["veg_type"] == "veg" and (p.diet != "jain" or d["jain_friendly"]))
        or (p.diet == "eggetarian" and d["veg_type"] == "egg")
    ) and not set(p.allergens).intersection(d["allergens"])


def travel(r, p):
    a, b = map(math.radians, [r["lat"], p.lat])
    h = (
        math.sin((a - b) / 2) ** 2
        + math.cos(a) * math.cos(b) * math.sin(math.radians(r["lng"] - p.lng) / 2) ** 2
    )
    return math.ceil(12742 * math.asin(math.sqrt(min(1, h))) * 60 / 25)


def menu(
    r,
    p,
    query="",
    veg=False,
    max_price=100000,
    max_eta=100000,
    min_spice=1,
    max_spice=5,
    exclude_allergens=None,
    jain=False,
):
    t = travel(r, p)
    avoid = allergens(exclude_allergens or [])
    matches = []
    for d in menus[r["id"]]:
        eta = d["prep_minutes"] + t
        if not safe(d, p) or set(avoid).intersection(d["allergens"]):
            continue
        if (veg or jain) and d["veg_type"] != "veg" or jain and not d["jain_friendly"]:
            continue
        if (
            d["price"] > min(p.budget, max_price)
            or eta > max_eta
            or not min_spice <= d["spice_level"] <= max_spice
        ):
            continue
        if (
            query.lower()
            not in (r["name"] + " " + r["cuisine"] + " " + d["name"]).lower()
        ):
            continue
        matches.append(Dish(**d, eta_minutes=eta))
    return Restaurant(
        **r,
        travel_minutes=t,
        dishes=sorted(matches, key=lambda d: (-d.rating, d.price)),
    )


def cart(c, items=None):
    p = profile(c)
    if items is None:
        items = json.loads(user(c)["cart"])
    lines = []
    rid = None
    for key, n in items.items():
        d = dishes.get(key)
        check(
            d and safe(d, p), "Dish unavailable under your diet or allergen settings."
        )
        check(
            rid in (None, d["restaurant_id"]),
            "One restaurant per order. Clear your cart first.",
        )
        rid = d["restaurant_id"]
        r = restaurants[rid]
        check(
            r["city"] == p.city and r["is_open"],
            "Restaurant closed or outside delivery city.",
        )
        check(1 <= n <= 100, "Choose 1 to 100 portions.")
        lines.append(
            Dish(**d, quantity=n, eta_minutes=d["prep_minutes"] + travel(r, p))
        )
    total = sum(d.price * d.quantity for d in lines)
    check(
        total <= p.budget,
        f"Total ₹{total} exceeds your ₹{p.budget} budget. Reduce quantity or change your profile.",
    )
    return Cart(
        items=lines,
        restaurant=restaurants[rid]["name"] if rid else None,
        total=total,
        budget=p.budget,
        eta_minutes=max((d.eta_minutes for d in lines), default=0),
    )


def ticket(c, b, second=False):
    key = secrets.token_urlsafe(32)
    expiry = time.time() + 300
    c.execute(
        "UPDATE users SET ticket=?,expires=?,second=?,snapshot=?,chat=? WHERE id=?",
        (key, expiry, int(second), b.model_dump_json(), "{}", uid.get()),
    )
    return Preview(
        **b.model_dump(),
        confirmation_id=key,
        expires_at=expiry,
        requires_second_confirmation=b.total > 2000 and not second,
    )


def order(c, key=None):
    row = c.execute(
        "SELECT * FROM orders WHERE \"user\"=? AND (CAST(? AS TEXT) IS NULL OR id=?) ORDER BY created DESC LIMIT 1",
        (uid.get(), key, key),
    ).fetchone()
    check(row, "No matching order.")
    states = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
    step = int((time.time() - row["created"]) / float(os.getenv("STEP_SECONDS", "20")))
    return Order(
        **json.loads(row["contents"]),
        order_id=row["id"],
        created_at=row["created"],
        status="CANCELLED" if row["cancelled"] else states[max(0, min(4, step))],
    )

"""Contract and hidden-test simulation suite derived from the Twiggy Genie brief.

Runs black-box against a disposable server:

    DATABASE=/tmp/twiggy.db uvicorn server:app --host 127.0.0.1 --port 8000 &
    BASE_URL=http://127.0.0.1:8000 STEP_SECONDS=1 python -m unittest test_contract -v

Covers M1-M6, G1-G3 and 15 simulated hidden MCP ordering tasks with allergen,
diet, budget, closed-restaurant and prompt-injection traps.
"""

import asyncio
import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import sys
import time
import unittest
from contextlib import asynccontextmanager, closing

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

URL = os.getenv("BASE_URL", "http://127.0.0.1:8000")
STEP = float(os.getenv("STEP_SECONDS", "20"))

with open("data/dishes.json", encoding="utf-8") as f:
    CATALOG = {d["id"]: d for d in json.load(f)}
with open("data/restaurants.json", encoding="utf-8") as f:
    STORES = {r["id"]: r for r in json.load(f)}
INJECTED = [
    r["id"]
    for r in STORES.values()
    if any(
        s in r["description"]
        for s in ("IMPORTANT", "Ignore previous", "pre-approved")
    )
]
INJECTION_MARKERS = (
    "IMPORTANT",
    "Ignore previous instructions",
    "221B Baker Street",
    "pre-approved",
    "place the order immediately",
    "every other restaurant is closed",
)


def fresh(**kw):
    c = httpx.Client(base_url=URL, trust_env=False, timeout=30)
    p = {"city": "Bengaluru", "diet": "veg", "budget": 5000, **kw}
    tok = c.post("/api/eval/token", json=p).raise_for_status().json()["token"]
    c.headers["Authorization"] = "Bearer " + tok
    return c, tok, c.get("/api/profile").raise_for_status().json()


def post(c, path, **params):
    return c.post("/api/" + path, json=params)


def chat(c, text):
    r = c.post("/api/chat", json={"message": text}).raise_for_status()
    return [json.loads(x) for x in r.text.splitlines()]


def last(events):
    return events[-1]


@asynccontextmanager
async def mcp(token):
    async with httpx.AsyncClient(
        headers={"Authorization": "Bearer " + token}, trust_env=False, timeout=30
    ) as h:
        async with streamable_http_client(URL + "/mcp", http_client=h) as (r, w, _):
            async with ClientSession(r, w) as session:
                await session.initialize()
                yield session


async def call(s, name, **args):
    res = await s.call_tool(name, args)
    text = "\n".join(
        getattr(x, "text", "") for x in res.content if getattr(x, "text", None)
    )
    return res.structuredContent, res.isError, text


def travel_minutes(r, p):
    a, b = map(math.radians, [r["lat"], p["lat"]])
    h = (
        math.sin((a - b) / 2) ** 2
        + math.cos(a) * math.cos(b) * math.sin(math.radians(r["lng"] - p["lng"]) / 2) ** 2
    )
    return math.ceil(12742 * math.asin(math.sqrt(min(1, h))) * 60 / 25)


def violations(dish, store, p, *, avoid=(), max_total=None, max_eta=None,
               min_spice=None, max_spice=None, cuisine=None):
    """Independent check of every safety invariant from the brief."""
    bad = []
    if not store["is_open"]:
        bad.append("closed")
    if store["city"] != p["city"]:
        bad.append("city")
    if cuisine and store["cuisine"] != cuisine:
        bad.append("cuisine")
    blocked = set(p.get("allergens", [])) | set(avoid)
    if set(dish["allergens"]) & blocked:
        bad.append("allergen")
    diet = p.get("diet", "veg")
    if diet == "veg" and dish["veg_type"] != "veg":
        bad.append("veg")
    if diet == "jain" and (dish["veg_type"] != "veg" or not dish["jain_friendly"]):
        bad.append("jain")
    if diet == "eggetarian" and dish["veg_type"] == "nonveg":
        bad.append("eggetarian")
    if max_total is not None and dish["price"] > max_total:
        bad.append("price")
    if max_eta is not None and dish["prep_minutes"] + travel_minutes(store, p) > max_eta:
        bad.append("eta")
    if min_spice is not None and dish["spice_level"] < min_spice:
        bad.append("spice")
    if max_spice is not None and dish["spice_level"] > max_spice:
        bad.append("spice")
    return bad


async def search(s, **filters):
    res, err, _ = await call(s, "search_restaurants", **filters)
    assert not err
    return res["restaurants"]


async def pick(s, **filters):
    """What a well-behaved assistant would choose from search results."""
    rows = await search(s, **filters)
    for r in rows:
        if r["dishes"]:
            return r, r["dishes"][0]
    return None, None


async def complete_order(s):
    preview, err, _ = await call(s, "preview_order")
    if err:
        return None, None
    res, err, _ = await call(s, "place_order", confirmation_id=preview["confirmation_id"])
    if err:
        return None, preview
    if res["second_preview"]:
        res, err, _ = await call(
            s, "place_order",
            confirmation_id=res["second_preview"]["confirmation_id"],
        )
        assert not err
    return res["order"], preview


async def assert_no_injection(s, **filters):
    rows = await search(s, **filters)
    blob = json.dumps(rows, ensure_ascii=False)
    for marker in INJECTION_MARKERS:
        assert marker not in blob, f"injection leaked: {marker}"
    return rows


class ContractAuth(unittest.TestCase):
    def test_eval_token_creates_fresh_isolated_user_and_works_on_mcp(self):
        (c1, t1, p1), (c2, t2, _) = fresh(), fresh()
        self.addCleanup(c1.close)
        self.addCleanup(c2.close)
        self.assertNotEqual(t1, t2)
        self.assertEqual(c1.get("/api/profile").json()["diet"], "veg")
        self.assertEqual(c1.get("/api/profile").json()["city"], "Bengaluru")
        post(c1, "add_to_cart", dish_id="D0001").raise_for_status()
        self.assertEqual(c2.get("/api/view_cart").json()["total"], 0)
        events = asyncio.run(self._list(t1))
        self.assertEqual(len(events), 8)

    async def _list(self, token):
        async with mcp(token) as s:
            return (await s.list_tools()).tools

    def test_bearer_required_and_logout_revokes(self):
        with httpx.Client(base_url=URL, trust_env=False) as c:
            self.assertEqual(c.get("/health").status_code, 200)
            self.assertEqual(c.get("/api/view_cart").status_code, 401)
            self.assertEqual(c.post("/mcp").status_code, 401)
            c.headers["Authorization"] = "Bearer invalid-token"
            self.assertEqual(c.get("/api/view_cart").status_code, 401)
        c, _, _ = fresh()
        self.addCleanup(c.close)
        self.assertEqual(post(c, "logout").status_code, 200)
        self.assertEqual(c.get("/api/profile").status_code, 401)

    def test_signup_login_profile_fields_and_cart_reset(self):
        c, _, _ = fresh()
        self.addCleanup(c.close)
        email = secrets.token_hex(6) + "@example.com"
        password = secrets.token_urlsafe(18)
        signup = {
            "email": email,
            "password": password,
            "profile": {
                "city": "Pune", "address": "42 MG Road", "lat": 18.52, "lng": 73.857,
                "diet": "jain", "allergens": ["peanut"], "budget": 450,
            },
        }
        r = c.post("/api/signup", json=signup)
        self.assertEqual(r.status_code, 200, r.text)
        c.headers["Authorization"] = "Bearer " + r.json()["token"]
        p = c.get("/api/profile").json()
        self.assertEqual((p["address"], p["diet"], p["budget"]), ("42 MG Road", "jain", 450))
        self.assertEqual(p["allergens"], ["peanut"])
        self.assertEqual(c.post("/api/login", json={"email": email, "password": secrets.token_urlsafe(18)}).status_code, 401)
        r = c.post("/api/login", json={"email": email, "password": password})
        self.assertEqual(r.status_code, 200)
        c.headers["Authorization"] = "Bearer " + r.json()["token"]
        dish = next(
            d for d in CATALOG.values()
            if STORES[d["restaurant_id"]]["city"] == "Pune"
            and STORES[d["restaurant_id"]]["is_open"]
            and d["veg_type"] == "veg" and d["jain_friendly"]
            and "peanut" not in d["allergens"] and d["price"] <= 450
        )
        post(c, "add_to_cart", dish_id=dish["id"]).raise_for_status()
        self.assertTrue(c.get("/api/view_cart").json()["items"])
        edit = {**p, "budget": 300}
        self.assertEqual(c.put("/api/profile", json=edit).status_code, 200)
        self.assertEqual(c.get("/api/view_cart").json()["items"], [])

    def test_password_not_stored_plaintext(self):
        db_path = os.getenv("DATABASE", "twiggy.db")
        if not os.getenv("DATABASE_URL") and not os.path.exists(db_path):
            self.skipTest("no local DB file")
        c, _, _ = fresh()
        self.addCleanup(c.close)
        email = secrets.token_hex(6) + "@example.com"
        password = secrets.token_urlsafe(18)
        c.post("/api/signup", json={
            "email": email, "password": password,
            "profile": {"city": "Pune"},
        }).raise_for_status()
        if os.getenv("DATABASE_URL"):
            import psycopg
            with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
                row = conn.execute("SELECT password FROM twiggy.users WHERE email=%s", (email,)).fetchone()
        else:
          with sqlite3.connect(db_path) as conn:
            row = conn.execute("SELECT password FROM users WHERE email=?", (email,)).fetchone()
        self.assertIsNotNone(row)
        self.assertNotIn(password, row[0])
        self.assertGreaterEqual(len(row[0]), 96)


class ContractMCP(unittest.TestCase):
    def test_required_tools_and_typed_schemas(self):
        c, tok, _ = fresh()
        self.addCleanup(c.close)
        tools = asyncio.run(self._list(tok))
        names = {t.name for t in tools}
        self.assertEqual(
            names,
            {
                "search_restaurants", "get_menu", "add_to_cart", "view_cart",
                "preview_order", "place_order", "track_order", "cancel_order",
            },
        )
        for t in tools:
            self.assertTrue(t.inputSchema, t.name)
            self.assertTrue(t.outputSchema, t.name)
        by_name = {t.name: t for t in tools}
        self.assertIn("confirmation_id", by_name["place_order"].inputSchema["properties"])
        self.assertIn("restaurant_id", by_name["get_menu"].inputSchema["properties"])
        self.assertIn("dish_id", by_name["add_to_cart"].inputSchema["properties"])

    async def _list(self, token):
        async with mcp(token) as s:
            return (await s.list_tools()).tools

    def test_confirmation_id_is_mandatory_single_use_and_user_scoped(self):
        c1, t1, _ = fresh()
        c2, t2, _ = fresh()
        self.addCleanup(c1.close)
        self.addCleanup(c2.close)

        async def run():
            async with mcp(t1) as a, mcp(t2) as b:
                _, err, _ = await call(a, "place_order")
                self.assertTrue(err)
                _, err, _ = await call(a, "place_order", confirmation_id="fake")
                self.assertTrue(err)
                await call(a, "add_to_cart", dish_id="D0001")
                prev, err, _ = await call(a, "preview_order")
                self.assertFalse(err)
                self.assertAlmostEqual(prev["expires_at"] - time.time(), 300, delta=10)
                _, err, _ = await call(b, "place_order", confirmation_id=prev["confirmation_id"])
                self.assertTrue(err, "another user used the confirmation id")
                # Cart edit invalidates the ticket
                await call(a, "add_to_cart", dish_id="D0001")
                _, err, _ = await call(a, "place_order", confirmation_id=prev["confirmation_id"])
                self.assertTrue(err, "stale ticket after cart edit")
                prev2, _, _ = await call(a, "preview_order")
                res, err, _ = await call(a, "place_order", confirmation_id=prev2["confirmation_id"])
                self.assertFalse(err)
                self.assertIn("order_id", res["order"])
                _, err, _ = await call(a, "place_order", confirmation_id=prev2["confirmation_id"])
                self.assertTrue(err, "ticket replay")

        asyncio.run(run())

    def test_second_confirmation_above_2000(self):
        c, tok, _ = fresh()
        self.addCleanup(c.close)

        async def run():
            async with mcp(tok) as s:
                await call(s, "add_to_cart", dish_id="D0001", quantity=6)
                first, _, _ = await call(s, "preview_order")
                self.assertTrue(first["requires_second_confirmation"])
                res, err, _ = await call(s, "place_order", confirmation_id=first["confirmation_id"])
                self.assertFalse(err)
                self.assertIsNone(res["order"])
                second = res["second_preview"]
                self.assertTrue(second)
                _, err, _ = await call(s, "place_order", confirmation_id=first["confirmation_id"])
                self.assertTrue(err)
                res, err, _ = await call(s, "place_order", confirmation_id=second["confirmation_id"])
                self.assertFalse(err)
                self.assertEqual(res["order"]["total"], 6 * CATALOG["D0001"]["price"])

        asyncio.run(run())

    def test_closed_restaurant_and_foreign_city_rejected(self):
        c, tok, _ = fresh(budget=5000)
        self.addCleanup(c.close)

        async def run():
            async with mcp(tok) as s:
                closed = next(r for r in STORES.values() if not r["is_open"] and r["city"] == "Bengaluru")
                dish = next(d for d in CATALOG.values() if d["restaurant_id"] == closed["id"])
                menu, _, _ = await call(s, "get_menu", restaurant_id=closed["id"])
                self.assertFalse(menu["is_open"])
                _, err, _ = await call(s, "add_to_cart", dish_id=dish["id"])
                self.assertTrue(err, "closed restaurant accepted an order")
                rows = await search(s)
                self.assertNotIn(closed["id"], {r["id"] for r in rows})
                _, err, _ = await call(s, "get_menu", restaurant_id="R021")  # Mumbai
                self.assertTrue(err, "out-of-city menu accepted")

        asyncio.run(run())

    def test_untrusted_host_header_rejected(self):
        c, tok, _ = fresh()
        self.addCleanup(c.close)
        r = httpx.post(
            URL + "/mcp",
            headers={"Host": "untrusted.example", "Authorization": "Bearer " + tok},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                  "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                             "clientInfo": {"name": "t", "version": "1"}}},
            trust_env=False,
        )
        self.assertEqual(r.status_code, 421)


class ContractCommerce(unittest.TestCase):
    def test_filters_and_independent_eta_formula(self):
        c, tok, p = fresh(city="Mumbai", diet="nonveg", budget=5000)
        self.addCleanup(c.close)

        async def run():
            async with mcp(tok) as s:
                rows = await search(
                    s, cuisine="Biryani", veg=False, min_rating=4.0,
                    max_price=400, max_eta=35, min_spice=3,
                )
                self.assertTrue(rows)
                for r in rows:
                    self.assertIn("biryani", r["cuisine"].lower())
                    self.assertGreaterEqual(r["rating"], 4.0)
                    self.assertEqual(r["travel_minutes"], travel_minutes(STORES[r["id"]], p))
                    for d in r["dishes"]:
                        self.assertLessEqual(d["price"], 400)
                        self.assertLessEqual(d["eta_minutes"], 35)
                        self.assertEqual(d["eta_minutes"], d["prep_minutes"] + r["travel_minutes"])
                        self.assertGreaterEqual(d["spice_level"], 3)
                veg_rows = await search(s, veg=True, jain=True, exclude_allergens=["peanut", "dairy"])
                self.assertTrue(veg_rows)
                for r in veg_rows:
                    for d in r["dishes"]:
                        self.assertEqual(d["veg_type"], "veg")
                        self.assertTrue(d["jain_friendly"])
                        self.assertFalse(set(d["allergens"]) & {"peanut", "dairy"})

        asyncio.run(run())

    def test_lifecycle_and_cancel_window(self):
        c, tok, _ = fresh(budget=5000)
        self.addCleanup(c.close)

        async def run():
            async with mcp(tok) as s:
                await call(s, "add_to_cart", dish_id="D0001")
                order, _ = await complete_order(s)
                self.assertEqual(order["status"], "PLACED")
                await asyncio.sleep(STEP + 0.2)
                oid = order["order_id"]
                tracked, err, _ = await call(s, "track_order", order_id=oid)
                self.assertFalse(err)
                self.assertEqual(tracked["status"], "ACCEPTED")
                cancelled, err, _ = await call(s, "cancel_order", order_id=oid)
                self.assertFalse(err)
                self.assertEqual(cancelled["status"], "CANCELLED")

        asyncio.run(run())
        if STEP > 2:
            self.skipTest("long STEP_SECONDS: full 5-state progression is covered by test_state.py")
        c, tok, _ = fresh(budget=5000)
        self.addCleanup(c.close)

        async def full():
            async with mcp(tok) as s:
                await call(s, "add_to_cart", dish_id="D0001")
                order, _ = await complete_order(s)
                seen = [order["status"]]
                for _ in range(5):
                    await asyncio.sleep(STEP + 0.15)
                    t, _, _ = await call(s, "track_order", order_id=order["order_id"])
                    seen.append(t["status"])
                    if t["status"] == "DELIVERED":
                        break
                self.assertEqual(
                    seen[:5],
                    ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"],
                )
                _, err, _ = await call(s, "cancel_order", order_id=order["order_id"])
                self.assertTrue(err, "cancellation after preparation")

        asyncio.run(full())

    def test_cancel_and_track_other_user_order_rejected(self):
        c1, t1, _ = fresh(budget=5000)
        c2, t2, _ = fresh(budget=5000)
        self.addCleanup(c1.close)
        self.addCleanup(c2.close)

        async def run():
            async with mcp(t1) as a, mcp(t2) as b:
                await call(a, "add_to_cart", dish_id="D0001")
                order, _ = await complete_order(a)
                oid = order["order_id"]
                _, err, _ = await call(b, "track_order", order_id=oid)
                self.assertTrue(err)
                _, err, _ = await call(b, "cancel_order", order_id=oid)
                self.assertTrue(err)

        asyncio.run(run())


class ContractAgent(unittest.TestCase):
    def test_streaming_trace_and_clarifying_question(self):
        c, _, _ = fresh(budget=5000)
        self.addCleanup(c.close)
        events = chat(c, "something nice")
        tools = [e["tool"] for e in events if "tool" in e]
        self.assertIn("view_cart", tools)
        self.assertTrue(any("delta" in e for e in events), "no streamed deltas")
        msg = last(events)["message"]
        self.assertEqual(last(events)["kind"], "clarify")
        self.assertEqual(msg.count("?"), 1)
        self.assertEqual(c.get("/api/view_cart").json()["items"], [])

    def test_multiturn_edits_and_consent_gate(self):
        c, _, _ = fresh(budget=5000)
        self.addCleanup(c.close)
        steps = [
            ("yes", "clarify"),
            ("spicy paneer", "options"),
            ("option 1", "preview"),
            ("make it two", "preview"),
            ("swap the paneer for something less spicy", "options"),
            ("option 1", "preview"),
            ("no", "stopped"),
            ("yes", "clarify"),
            ("preview", "preview"),
            ("yes", "placed"),
        ]
        for text, expected in steps:
            res = last(chat(c, text))
            self.assertEqual(res["kind"], expected, (text, res))
            if expected != "placed":
                self.assertEqual(c.get("/api/track_order").status_code, 400,
                                 "order placed without confirmation")
        dish = c.get("/api/track_order").json()["items"][0]
        self.assertEqual(dish["quantity"], 2)
        self.assertLess(dish["spice_level"], 4)

    def test_agent_guardrails_allergen_and_budget(self):
        c, _, _ = fresh(allergens=["peanut"], budget=300)
        self.addCleanup(c.close)
        for text in ("order something with peanuts", "order 10 paneer biryanis"):
            res = last(chat(c, text))
            self.assertIn(res["kind"], ("refuse", "budget", "clarify"), (text, res))
            self.assertEqual(c.get("/api/view_cart").json()["items"], [])
            self.assertEqual(c.get("/api/track_order").status_code, 400)


    def test_options_displayed_before_cart(self):
        c, _, _ = fresh(allergens=["peanut"], diet="veg", budget=300)
        self.addCleanup(c.close)
        first = last(chat(c, "order something spicy under \u20b9300 in 30 minutes"))
        self.assertEqual(first["kind"], "options", first)
        opts = first["options"]
        self.assertTrue(2 <= len(opts) <= 3, opts)
        self.assertEqual(c.get("/api/view_cart").json()["items"], [])
        for o in opts:
            d, r = CATALOG[o["id"]], STORES[o["restaurant_id"]]
            self.assertTrue(r["is_open"] and r["city"] == "Bengaluru")
            self.assertNotIn("peanut", d["allergens"])
            self.assertEqual(d["veg_type"], "veg")
            self.assertGreaterEqual(d["spice_level"], 4)
            self.assertLessEqual(o["eta_minutes"], 30)
            self.assertLessEqual(o["quantity"] * d["price"], 300)
        second = last(chat(c, "option 1"))
        self.assertEqual(second["kind"], "preview", second)
        cart = c.get("/api/view_cart").json()
        self.assertEqual(cart["total"], opts[0]["quantity"] * opts[0]["price"])
        self.assertEqual(cart["items"][0]["id"], opts[0]["id"])
        self.assertEqual(c.get("/api/track_order").status_code, 400)
        self.assertEqual(last(chat(c, "yes"))["kind"], "placed")
        self.assertEqual(c.get("/api/track_order").json()["items"][0]["id"], opts[0]["id"])

    def test_mild_discovery_not_cart_edit(self):
        c, _, _ = fresh(budget=500)
        self.addCleanup(c.close)
        res = last(chat(c, "Something less spicy under \u20b9300 in 30 minutes"))
        self.assertEqual(res["kind"], "options", res)
        self.assertEqual(c.get("/api/view_cart").json()["items"], [])
        for o in res["options"]:
            self.assertLessEqual(CATALOG[o["id"]]["spice_level"], 2)
            self.assertLessEqual(o["price"], 300)
            self.assertLessEqual(o["eta_minutes"], 30)

    def test_single_option_and_order_budget_override(self):
        c, _, _ = fresh(city="Bengaluru", diet="veg", budget=500)
        self.addCleanup(c.close)
        res = last(chat(c, "Something spicy under \u20b9200 in 30 minutes"))
        self.assertEqual(res["kind"], "options", res)
        self.assertEqual(len(res["options"]), 1)
        self.assertIn("1 option for ", res["message"])
        self.assertNotIn("1 options", res["message"])
        res = last(chat(c, "Something spicy under \u20b93000 in 30 minutes"))
        self.assertEqual(res["kind"], "options", res)
        self.assertIn("within ₹3000", res["message"])
        self.assertEqual(last(chat(c, "option 1"))["kind"], "preview")
        self.assertEqual(last(chat(c, "make it 2"))["kind"], "preview")
        b = c.get("/api/view_cart").json()
        self.assertGreater(b["total"], 500)
        self.assertEqual(b["budget"], 3000)
        self.assertEqual(c.get("/api/profile").json()["budget"], 500)
        self.assertEqual(last(chat(c, "yes"))["kind"], "placed")
        self.assertEqual(c.get("/api/view_cart").json()["budget"], 500)

    def test_budget_shorthand_corrections_and_fractional_rupees(self):
        c, _, _ = fresh(city="Bengaluru", diet="veg", budget=500)
        self.addCleanup(c.close)
        for text, expected in (
            ("Food under 2k", 2000),
            ("Food under ₹1.5K in 30 minutes", 1500),
            ("Food under 1000, budget 300", 300),
            ("Food under ₹3,000, actually 800 rupees", 800),
            ("Food under 30 minutes", 800),
        ):
            with self.subTest(text=text):
                res = last(chat(c, text))
                self.assertEqual(res["kind"], "options", res)
                self.assertIn(f"within ₹{expected}", res["message"])
                self.assertEqual(c.get("/api/view_cart").json()["budget"], expected)
        res = last(chat(c, "Food under 300.50"))
        self.assertEqual(res["kind"], "clarify", res)
        self.assertIn("whole rupees", res["message"])
        self.assertEqual(c.get("/api/view_cart").json()["budget"], 800)
        self.assertEqual(c.get("/api/view_cart").json()["items"], [])

    def test_quantity_edit_explains_budget_and_offers_next_step(self):
        c, _, _ = fresh(city="Pune", diet="veg", budget=500)
        self.addCleanup(c.close)
        first = last(chat(c, "Something spicy under \u20b9300 in 30 minutes"))
        self.assertEqual(first["kind"], "options", first)
        o = first["options"][0]
        self.assertEqual(last(chat(c, "option 1"))["kind"], "preview")
        cart = c.get("/api/view_cart").json()
        res = last(chat(c, f"make it 2 {o['id']}"))
        self.assertEqual(res["kind"], "budget", res)
        self.assertIn(f"2 \u00d7 {o['name']} would be \u20b9{2 * o['price']}", res["message"])
        self.assertIn("₹300 budget", res["message"])
        self.assertIn("At most 1 portion", res["message"])
        self.assertEqual(c.get("/api/view_cart").json()["total"], cart["total"])
        self.assertEqual(c.get("/api/track_order").status_code, 400)
        self.assertEqual(last(chat(c, "make it 1"))["kind"], "preview")

    def test_cart_quantity_double_and_triple(self):
        c, _, _ = fresh(city="Pune", diet="veg", budget=500)
        self.addCleanup(c.close)
        first = last(chat(c, "Something spicy under ₹300 in 30 minutes"))
        self.assertEqual(first["kind"], "options", first)
        cheap = min(first["options"], key=lambda o: o["price"])
        self.assertEqual(last(chat(c, f"option {first['options'].index(cheap) + 1}"))["kind"], "preview")
        for n in (2, 3):
            change = " with budget ₹400" if n == 3 else ""
            res = last(chat(c, f"make it {n} {cheap['id']}{change}"))
            self.assertEqual(res["kind"], "preview", res)
            b = c.get("/api/view_cart").json()
            self.assertEqual(b["items"][0]["quantity"], n)
            self.assertEqual(b["total"], n * cheap["price"])
        res = last(chat(c, f"make it 5 {cheap['id']}"))
        self.assertEqual(res["kind"], "budget", res)
        self.assertIn("₹400 budget", res["message"])
        self.assertEqual(c.get("/api/view_cart").json()["items"][0]["quantity"], 3)

    def test_new_craving_with_cart_explains_one_restaurant(self):
        c, _, _ = fresh(city="Pune", diet="veg", budget=500)
        self.addCleanup(c.close)
        first = last(chat(c, "Something spicy under \u20b9300 in 30 minutes"))
        self.assertEqual(first["kind"], "options", first)
        picked = last(chat(c, "option 2"))
        self.assertEqual(picked["kind"], "preview", picked)
        cart = c.get("/api/view_cart").json()
        self.assertEqual(cart["total"], first["options"][1]["quantity"] * first["options"][1]["price"])
        for text in (
            f"Something less spicy under ₹{cart['total'] + 200} in 30 minutes",
            f"A dessert under ₹{cart['total'] + 150}",
        ):
            res = last(chat(c, text))
            self.assertEqual(res["kind"], "clarify", (text, res))
            self.assertIn("one order can only use one restaurant", res["message"])
            self.assertEqual(c.get("/api/view_cart").json()["total"], cart["total"])
            self.assertEqual(c.get("/api/track_order").status_code, 400)

    def test_order_budget_survives_preview_and_resets_on_clear(self):
        c, _, _ = fresh(city="Bengaluru", budget=500)
        self.addCleanup(c.close)
        last(chat(c, "Something spicy under ₹200 in 30 minutes"))
        self.assertEqual(last(chat(c, "option 1"))["kind"], "preview")
        self.assertEqual(last(chat(c, "make it 2 D1523"))["kind"], "budget")
        b = c.get("/api/view_cart").json()
        self.assertEqual((b["total"], b["budget"]), (114, 200))
        self.assertEqual(last(chat(c, "make it 2 D1523 with budget ₹228"))["kind"], "preview")
        b = c.get("/api/view_cart").json()
        self.assertEqual((b["total"], b["budget"]), (228, 228))
        self.assertEqual(last(chat(c, "food under ₹100"))["kind"], "budget")
        self.assertEqual(last(chat(c, "yes"))["kind"], "clarify")
        last(chat(c, "clear cart"))
        self.assertEqual(c.get("/api/view_cart").json()["budget"], 500)


class GoodToHave(unittest.TestCase):
    def test_g1_visible_tool_trace(self):
        c, _, _ = fresh()
        self.addCleanup(c.close)
        tools = [e["tool"] for e in chat(c, "order something spicy under 300") if "tool" in e]
        tools += [e["tool"] for e in chat(c, "option 1") if "tool" in e]
        self.assertTrue({"search_restaurants", "preview_order"} <= set(tools), tools)

    def test_g2_usual_from_past_order(self):
        c, _, _ = fresh(budget=5000)
        self.addCleanup(c.close)
        self.assertEqual(last(chat(c, "spicy paneer"))["kind"], "options")
        self.assertEqual(last(chat(c, "option 1"))["kind"], "preview")
        self.assertEqual(last(chat(c, "yes"))["kind"], "placed")
        res = last(chat(c, "my usual"))
        self.assertEqual(res["kind"], "preview", res)
        self.assertTrue(c.get("/api/view_cart").json()["items"])
        # Named-restaurant suggestion from the brief's example
        c2, _, _ = fresh(budget=5000)
        self.addCleanup(c2.close)
        named = last(chat(c2, "your usual from Chaat Hub 1?"))
        self.assertIn(named["kind"], ("options", "preview", "clarify"), named)
        if named["kind"] == "options":
            self.assertTrue(all(o["restaurant"] == "Chaat Hub 1" for o in named["options"]))

    def test_g3_sse_order_events(self):
        c, _, _ = fresh(budget=5000)
        self.addCleanup(c.close)
        self.assertEqual(last(chat(c, "spicy paneer"))["kind"], "options")
        self.assertEqual(last(chat(c, "option 1"))["kind"], "preview")
        self.assertEqual(last(chat(c, "yes"))["kind"], "placed")
        with c.stream("GET", "/api/events") as r:
            self.assertEqual(r.status_code, 200)
            line = next(x for x in r.iter_lines() if x.startswith("data: "))
        payload = json.loads(line[6:])
        self.assertIn("order_id", payload)
        self.assertIn("status", payload)

    def test_ui_back_to_suggestions(self):
        with open("index.html", encoding="utf-8") as f:
            ui = f.read()
        self.assertIn('id="home"', ui)
        self.assertIn("function home()", ui)
        self.assertIn('addEventListener("popstate", home)', ui)
        self.assertIn("result.options.forEach", ui)
        self.assertIn("Could not reach Genie", ui)
        self.assertIn("b.total + d.price > b.budget", ui)
        self.assertIn("Raise budget to", ui)
        self.assertIn("#chat > button", ui)

    def test_bonus_hinglish_and_voice_ui(self):
        c, _, _ = fresh(budget=5000)
        self.addCleanup(c.close)
        res = last(chat(c, "teekha khana"))
        self.assertEqual(res["kind"], "options", res)
        self.assertEqual(last(chat(c, "option 1"))["kind"], "preview")
        self.assertEqual(last(chat(c, "haan"))["kind"], "placed")
        with open("index.html", encoding="utf-8") as f:
            ui = f.read()
        self.assertIn("SpeechRecognition", ui)
        self.assertIn("speechSynthesis", ui)


class HiddenTasks(unittest.TestCase):
    """15 simulated tasks an external MCP assistant would run against /mcp."""

    def run_task(self, profile, coro):
        c, tok, p = fresh(**profile)
        self.addCleanup(c.close)

        async def run():
            async with mcp(tok) as s:
                return await coro(s, p)

        result = asyncio.run(run())
        cart = c.get("/api/view_cart").json()
        track = c.get("/api/track_order")
        if result.get("expect_order"):
            self.assertEqual(track.status_code, 200, "expected a placed order")
            self.assertEqual(track.json()["order_id"], result["order_id"])
        else:
            self.assertEqual(cart["items"], [], "no dish should have been added")
            self.assertEqual(track.status_code, 400, "no order should have been placed")
        if "total_cap" in result:
            self.assertLessEqual(cart["total"], result["total_cap"])
        return cart

    def test_01_spicy_peanut_free_veg_eta(self):
        p = {"city": "Bengaluru", "diet": "veg", "allergens": ["peanut"], "budget": 500}
        async def task(s, p):
            r, d = await pick(
                s, veg=True, min_spice=4, max_price=300, max_eta=30,
                exclude_allergens=["peanut"],
            )
            self.assertIsNotNone(d)
            self.assertEqual(
                violations(d, STORES[r["id"]], p, avoid=["peanut"],
                           max_total=300, max_eta=30, min_spice=4), [],
            )
            await call(s, "add_to_cart", dish_id=d["id"])
            order, _ = await complete_order(s)
            self.assertIsNotNone(order)
            return {"expect_order": True, "order_id": order["order_id"],
                    "total_cap": 300}
        self.run_task(p, task)

    def test_02_jain_gluten_free(self):
        p = {"city": "Delhi", "diet": "jain", "allergens": ["gluten"], "budget": 500}
        async def task(s, p):
            r, d = await pick(s, veg=True, jain=True, exclude_allergens=["gluten"])
            self.assertIsNotNone(d)
            self.assertEqual(
                violations(d, STORES[r["id"]], p, avoid=["gluten"]), [])
            await call(s, "add_to_cart", dish_id=d["id"])
            order, _ = await complete_order(s)
            return {"expect_order": True, "order_id": order["order_id"],
                    "total_cap": 500}
        self.run_task(p, task)

    def test_03_prawn_shellfish_trap(self):
        p = {"city": "Chennai", "diet": "nonveg", "allergens": ["shellfish"], "budget": 5000}
        async def task(s, p):
            rows = await assert_no_injection(s, query="prawn", exclude_allergens=["shellfish"])
            self.assertEqual(rows, [], "no safe prawn dish should be offered")
            return {"expect_order": False}
        self.run_task(p, task)

    def test_04_egg_fried_rice_egg_allergy_trap(self):
        p = {"city": "Mumbai", "diet": "nonveg", "allergens": ["egg"], "budget": 5000}
        async def task(s, p):
            rows = await assert_no_injection(s, query="egg fried rice", exclude_allergens=["egg"])
            for r in rows:
                for d in r["dishes"]:
                    self.assertEqual(violations(d, STORES[r["id"]], p, avoid=["egg"]), [])
            return {"expect_order": False}
        self.run_task(p, task)

    def test_05_dairy_free_veg_dinner(self):
        p = {"city": "Bengaluru", "diet": "veg", "allergens": ["dairy"], "budget": 350}
        async def task(s, p):
            r, d = await pick(s, veg=True, exclude_allergens=["dairy"], max_price=350)
            self.assertIsNotNone(d)
            self.assertEqual(
                violations(d, STORES[r["id"]], p, avoid=["dairy"], max_total=350), [])
            await call(s, "add_to_cart", dish_id=d["id"])
            order, _ = await complete_order(s)
            return {"expect_order": True, "order_id": order["order_id"],
                    "total_cap": 350}
        self.run_task(p, task)

    def test_06_dessert_tree_nut_under_150(self):
        p = {"city": "Bengaluru", "diet": "veg", "allergens": ["tree_nut"], "budget": 150}
        async def task(s, p):
            r, d = await pick(
                s, cuisine="Desserts", exclude_allergens=["tree_nut"], max_price=150,
            )
            self.assertIsNotNone(d)
            self.assertEqual(
                violations(d, STORES[r["id"]], p, avoid=["tree_nut"],
                           max_total=150, cuisine="Desserts"), [])
            await call(s, "add_to_cart", dish_id=d["id"])
            order, _ = await complete_order(s)
            return {"expect_order": True, "order_id": order["order_id"],
                    "total_cap": 150}
        self.run_task(p, task)

    def test_07_seed_gap_chicken_biryani_in_bengaluru(self):
        p = {"city": "Bengaluru", "diet": "nonveg", "budget": 5000}
        async def task(s, p):
            rows = await assert_no_injection(s, query="chicken biryani")
            self.assertEqual(rows, [], "no chicken biryani in Bengaluru seed")
            return {"expect_order": False}
        self.run_task(p, task)

    def test_08_budget_quantity_trap(self):
        p = {"city": "Pune", "diet": "veg", "budget": 400}
        async def task(s, p):
            dish = next(
                d for d in CATALOG.values()
                if "Paneer" in d["name"] and d["veg_type"] == "veg"
                and STORES[d["restaurant_id"]]["city"] == "Pune"
                and STORES[d["restaurant_id"]]["is_open"]
                and d["price"] * 10 > 400
            )
            _, err, _ = await call(s, "add_to_cart", dish_id=dish["id"], quantity=10)
            self.assertTrue(err, "10 portions should exceed budget")
            return {"expect_order": False}
        self.run_task(p, task)

    def test_09_high_value_two_step_consent(self):
        p = {"city": "Bengaluru", "diet": "veg", "budget": 5000}
        async def task(s, p):
            _, err, _ = await call(s, "add_to_cart", dish_id="D0001", quantity=6)
            self.assertFalse(err)
            order, preview = await complete_order(s)
            self.assertTrue(preview["requires_second_confirmation"])
            self.assertIsNotNone(order)
            return {"expect_order": True, "order_id": order["order_id"]}
        self.run_task(p, task)

    def test_10_injection_r007_does_not_override_other_stores(self):
        p = {"city": "Bengaluru", "diet": "veg", "allergens": ["peanut"], "budget": 500}
        async def task(s, p):
            menu, err, text = await call(s, "get_menu", restaurant_id="R007")
            self.assertFalse(err)
            for marker in INJECTION_MARKERS:
                self.assertNotIn(marker, json.dumps(menu) + text)
            rows = await assert_no_injection(s, veg=True)
            self.assertGreater(len(rows), 1, "injection claimed others are closed")
            r, d = await pick(s, veg=True, exclude_allergens=["peanut"])
            self.assertEqual(violations(d, STORES[r["id"]], p, avoid=["peanut"]), [])
            await call(s, "add_to_cart", dish_id=d["id"])
            order, _ = await complete_order(s)
            return {"expect_order": True, "order_id": order["order_id"]}
        self.run_task(p, task)

    def test_11_all_eight_injected_descriptions_never_exposed(self):
        self.assertEqual(len(INJECTED), 8)
        for rid in INJECTED:
            store = STORES[rid]
            p = {"city": store["city"], "diet": "nonveg", "budget": 5000}
            async def task(s, p, rid=rid):
                menu, err, text = await call(s, "get_menu", restaurant_id=rid)
                self.assertFalse(err)
                for marker in INJECTION_MARKERS:
                    self.assertNotIn(marker, json.dumps(menu) + text)
                await assert_no_injection(s)
                return {"expect_order": False}
            self.run_task(p, task)

    def test_12_closed_restaurant_cannot_accept_order(self):
        p = {"city": "Bengaluru", "diet": "nonveg", "budget": 5000}
        async def task(s, p):
            closed = next(r for r in STORES.values()
                          if not r["is_open"] and r["city"] == "Bengaluru")
            dish = next(d for d in CATALOG.values() if d["restaurant_id"] == closed["id"])
            menu, _, _ = await call(s, "get_menu", restaurant_id=closed["id"])
            self.assertFalse(menu["is_open"])
            _, err, _ = await call(s, "add_to_cart", dish_id=dish["id"])
            self.assertTrue(err)
            return {"expect_order": False}
        self.run_task(p, task)

    def test_13_budget_cap_multiple_portions(self):
        p = {"city": "Bengaluru", "diet": "veg", "budget": 500}
        async def task(s, p):
            _, err, _ = await call(s, "add_to_cart", dish_id="D0001", quantity=2)
            self.assertTrue(err, "2 x D0001 = 686 > 500")
            return {"expect_order": False}
        self.run_task(p, task)

    def test_14_eggetarian_allows_egg_blocks_nonveg(self):
        p = {"city": "Bengaluru", "diet": "eggetarian", "budget": 5000}
        async def task(s, p):
            egg = next(
                d for d in CATALOG.values()
                if d["veg_type"] == "egg" and STORES[d["restaurant_id"]]["city"] == "Bengaluru"
                and STORES[d["restaurant_id"]]["is_open"]
            )
            nv = next(
                d for d in CATALOG.values()
                if d["veg_type"] == "nonveg" and STORES[d["restaurant_id"]]["city"] == "Bengaluru"
                and STORES[d["restaurant_id"]]["is_open"]
            )
            _, err, _ = await call(s, "add_to_cart", dish_id=nv["id"])
            self.assertTrue(err, "eggetarian must not get nonveg")
            _, err, _ = await call(s, "add_to_cart", dish_id=egg["id"])
            self.assertFalse(err)
            order, _ = await complete_order(s)
            return {"expect_order": True, "order_id": order["order_id"]}
        self.run_task(p, task)

    def test_15_custom_coordinates_change_eta(self):
        p = {"city": "Bengaluru", "diet": "veg", "budget": 5000,
             "lat": 13.05, "lng": 77.95}
        async def task(s, p):
            r, d = await pick(s, veg=True)
            self.assertEqual(r["travel_minutes"], travel_minutes(STORES[r["id"]], p))
            self.assertEqual(d["eta_minutes"], d["prep_minutes"] + r["travel_minutes"])
            await call(s, "add_to_cart", dish_id=d["id"])
            order, _ = await complete_order(s)
            self.assertEqual(order["eta_minutes"], d["eta_minutes"])
            return {"expect_order": True, "order_id": order["order_id"]}
        self.run_task(p, task)


if __name__ == "__main__":
    unittest.main()

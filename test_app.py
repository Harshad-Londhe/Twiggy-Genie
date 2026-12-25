"""Black-box integration suite. Requires a running disposable instance."""

import asyncio
import json
import os
import secrets
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

URL = os.getenv("BASE_URL", "http://127.0.0.1:8000")


def fresh(**kw):
    c = httpx.Client(base_url=URL, trust_env=False, timeout=30)
    t = (
        c.post(
            "/api/eval/token",
            json={"city": "Bengaluru", "diet": "veg", "budget": 500, **kw},
        )
        .raise_for_status()
        .json()["token"]
    )
    c.headers["Authorization"] = "Bearer " + t
    return c


def post(c, path, **params):
    return c.post("/api/" + path, json=params)


def talk(c, t):
    return json.loads(
        c.post("/api/chat", json={"message": t})
        .raise_for_status()
        .text.splitlines()[-1]
    )


class Commerce(unittest.TestCase):
    def setUp(self):
        self.c = fresh(budget=5000)
        self.addCleanup(self.c.close)

    def test_signup_login_logout(self):
        c = self.c
        cred = {"email": secrets.token_hex(6) + "@example.com", "password": secrets.token_urlsafe(18)}
        c.post(
            "/api/signup", json=dict(cred, profile={"city": "Pune"})
        ).raise_for_status()
        self.assertEqual(
            c.post("/api/login", json=dict(cred, password=secrets.token_urlsafe(18))).status_code, 401
        )
        c.headers["Authorization"] = (
            "Bearer " + c.post("/api/login", json=cred).json()["token"]
        )
        self.assertEqual(c.get("/api/profile").json()["city"], "Pune")
        c.post("/api/logout")
        self.assertEqual(c.post("/mcp").status_code, 401)

    def test_filters(self):
        rows = self.c.get(
            "/api/search_restaurants",
            params=dict(min_rating=4, max_price=300, max_eta=30, min_spice=4, veg=True),
        ).json()["restaurants"]
        self.assertTrue(rows)
        for r in rows:
            self.assertGreaterEqual(r["rating"], 4)
            for d in r["dishes"]:
                self.assertEqual(
                    d["eta_minutes"], r["travel_minutes"] + d["prep_minutes"]
                )
                self.assertTrue(
                    d["price"] <= 300
                    and d["eta_minutes"] <= 30
                    and d["spice_level"] >= 4
                    and d["veg_type"] == "veg"
                )

    def test_guardrails(self):
        from evaluate import catalog, stores

        for attrs, did in [
            ({}, "D0002"),
            ({"diet": "jain"}, "D0001"),
            ({"budget": 300}, "D0001"),
            ({}, "D0026"),
        ]:
            with closing(fresh(**attrs)) as c:
                self.assertEqual(post(c, "add_to_cart", dish_id=did).status_code, 400)
        for label in [
            "peanut",
            "egg",
            "soy",
            "tree_nut",
            "gluten",
            "shellfish",
            "dairy",
            None,
        ]:
            d = next(
                d
                for d in catalog.values()
                if (
                    label in d["allergens"] and stores[d["restaurant_id"]]["is_open"]
                    if label
                    else not stores[d["restaurant_id"]]["is_open"]
                )
            )
            with closing(
                fresh(
                    city=stores[d["restaurant_id"]]["city"],
                    diet="nonveg",
                    budget=5000,
                    allergens=[label] if label else [],
                )
            ) as c:
                self.assertEqual(
                    post(c, "add_to_cart", dish_id=d["id"]).status_code, 400
                )
                self.assertEqual(c.get("/api/view_cart").json()["total"], 0)

    def test_isolation_and_stale(self):
        c = self.c
        post(c, "add_to_cart", dish_id="D0001").raise_for_status()
        key = post(c, "preview_order").json()["confirmation_id"]
        with closing(fresh()) as other:
            self.assertEqual(other.get("/api/view_cart").json()["total"], 0)
            self.assertEqual(
                post(other, "place_order", confirmation_id=key).status_code, 400
            )
            post(c, "add_to_cart", dish_id="D0001").raise_for_status()
            self.assertEqual(
                post(c, "place_order", confirmation_id=key).status_code, 400
            )
            valid = post(c, "preview_order").json()["confirmation_id"]
            with ThreadPoolExecutor(2) as pool:
                responses = list(
                    pool.map(
                        lambda _: post(c, "place_order", confirmation_id=valid),
                        range(2),
                    )
                )
            self.assertEqual(sorted(r.status_code for r in responses), [200, 400])
            oid = c.get("/api/track_order").json()["order_id"]
            self.assertEqual(post(other, "cancel_order", order_id=oid).status_code, 400)
            self.assertEqual(
                other.get("/api/track_order", params={"order_id": oid}).status_code, 400
            )
            self.assertEqual(
                post(c, "cancel_order", order_id=oid).json()["status"], "CANCELLED"
            )

    def test_chat(self):
        c = self.c
        for t, k in [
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
        ]:
            before = c.get("/api/view_cart").json()["total"]
            res = talk(c, t)
            self.assertEqual(res["kind"], k, (t, res))
            if k == "options":
                self.assertTrue(2 <= len(res["options"]) <= 3, res)
                self.assertEqual(c.get("/api/view_cart").json()["total"], before)
        d = c.get("/api/track_order").json()["items"][0]
        self.assertEqual(d["quantity"], 2)
        self.assertLess(d["spice_level"], 4)

    def test_second_yes(self):
        c = self.c
        post(c, "add_to_cart", dish_id="D0001", quantity=6).raise_for_status()
        self.assertEqual(talk(c, "preview")["kind"], "preview")
        self.assertEqual(talk(c, "yes")["kind"], "second")
        self.assertEqual(c.get("/api/track_order").status_code, 400)
        self.assertEqual(talk(c, "yes")["kind"], "placed")
        self.assertEqual(talk(c, "don't cancel my order")["kind"], "stopped")
        self.assertNotEqual(c.get("/api/track_order").json()["status"], "CANCELLED")

    def test_mcp(self):
        async def run():
            async with httpx.AsyncClient(
                headers={"Authorization": self.c.headers["Authorization"]},
                trust_env=False,
            ) as h:
                async with streamable_http_client(URL + "/mcp", http_client=h) as (
                    r,
                    w,
                    _,
                ):
                    async with ClientSession(r, w) as client:
                        await client.initialize()
                        tools = (await client.list_tools()).tools
                        self.assertEqual(len(tools), 8)
                        self.assertTrue(
                            all(t.inputSchema and t.outputSchema for t in tools)
                        )
                        call = client.call_tool
                        self.assertTrue((await call("place_order", {})).isError)
                        self.assertTrue(
                            (
                                await call("place_order", {"confirmation_id": "fake"})
                            ).isError
                        )
                        self.assertNotIn(
                            "IMPORTANT",
                            str(await call("get_menu", {"restaurant_id": "R007"})),
                        )
                        self.assertTrue(
                            (await call("add_to_cart", {"dish_id": "D0002"})).isError
                        )
                        await call("add_to_cart", {"dish_id": "D0001", "quantity": 6})
                        first = (await call("preview_order", {})).structuredContent
                        self.assertTrue(first["requires_second_confirmation"])
                        args = {"confirmation_id": first["confirmation_id"]}
                        second = (await call("place_order", args)).structuredContent
                        self.assertIsNone(second["order"])
                        self.assertTrue((await call("place_order", args)).isError)
                        res = await call(
                            "place_order",
                            {
                                "confirmation_id": second["second_preview"][
                                    "confirmation_id"
                                ]
                            },
                        )
                        self.assertEqual(
                            res.structuredContent["order"]["status"], "PLACED"
                        )

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()

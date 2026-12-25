"""A bounded, deterministic language planner. Only the consent branch can place."""

import asyncio
import difflib
import json
import re
from decimal import Decimal

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from commerce import allergens, cart, db, dishes, profile, restaurants, safe, travel, uid, user

URL = "http://127.0.0.1:8000/mcp"
numbers = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "ek": 1,
    "do": 2,
    "teen": 3,
}
words = {
    w for d in dishes.values() for w in d["name"].lower().split(" (")[0].split()
} - {"veg", "egg", "masala", "butter"}


def remember(**values):
    with db() as c:
        c.execute("UPDATE users SET chat=? WHERE id=?", (json.dumps(values), uid.get()))


BUDGET = re.compile(
    r"(?P<prefix>\b(?:under|below|within|budget|max(?:imum)?|up to|less than|at most)"
    r"\s*(?:of |is |to |: *)?)?"
    r"(?P<currency>₹|\b(?:rs\.?|inr))?\s*"
    r"(?P<value>\d+(?:\.\d+)?)(?P<thousands>\s*k\b)?\b"
    r"(?!\s*(?:min|hour|sec))(?P<suffix>\s*(?:rupees?|ke andar)\b)?",
    re.I,
)


def stated_budget(t):
    """Use the last explicit price, ignoring quantities, dish IDs and ETAs."""
    amount = None
    for m in BUDGET.finditer(re.sub(r"(?<=\d),(?=\d)", "", t)):
        if not (m["prefix"] or m["currency"] or m["suffix"]):
            continue
        amount = Decimal(m["value"] + ("e3" if m["thousands"] else ""))
    return amount


def parse(t, f):
    f = f.copy()
    if not re.search(
        r"spicy|mild|teekha|tikha|teekhi|low spice|no spice", t
    ):
        f.pop("min_spice", None)
        f.pop("max_spice", None)
    if re.search(
        r"\b(jain|vegetarian|veg|shakahari)\b",
        t.replace("non-veg", "nonveg").replace("non veg", "nonveg"),
    ):
        f["veg"] = True
    if "jain" in t:
        f["jain"] = True
    if re.search(r"spicy|teekha|tikha|teekhi", t):
        f.pop("max_spice", None)
        f["min_spice"] = 4
    if re.search(r"mild|less spicy|not spicy|kam teekha|low spice|no spice", t):
        f.update(min_spice=1, max_spice=2)
    m = re.search(r"(\d+)\s*(?:min|minute)", t)
    if m:
        f["max_eta"] = int(m[1])
    if re.search(r"\b(no|without|avoid|allerg\w*|free|bina|exclude|nahi)\b", t):
        a = re.findall(
            r"\b(?:peanuts?|groundnuts?|tree[ _-]?nuts?|nuts?|dairy|milk|eggs?|gluten|wheat|soy[a]?|shellfish|cashews?|almonds?)\b",
            t,
        )
        f["exclude_allergens"] = sorted(
            set(
                f.get("exclude_allergens", [])
                + [x.replace("treenut", "tree_nut") for x in a]
            )
        )
    return f


def quantity(t):
    m = re.search(
        r"\b(?:(?:make it|for|order|add|get me|want|need|give me)\s+|^)(one|two|three|four|five|ek|do|teen|\d+)\b(?!\s*(?:min|rupee))",
        t,
    )
    return numbers.get(m[1], int(m[1]) if m[1].isdigit() else 1) if m else None


def summary(b):
    return (
        ", ".join(f"{d['quantity']} × {d['name']}" for d in b["items"])
        + f" from {b['restaurant']} · ₹{b['total']} · {b['eta_minutes']} min"
    )


def format_options(shown, label, limit):
    lines = []
    for i, o in enumerate(shown, 1):
        extra = (", " + ", ".join(o["allergens"])) if o["allergens"] else ""
        lines.append(
            f"{i}. {o['quantity']} × {o['name']} from {o['restaurant']} · "
            f"₹{o['quantity'] * o['price']} · {o['eta_minutes']} min · "
            f"spice {o['spice_level']}{extra}"
        )
    price = f" within ₹{limit}"
    return (
        f"{len(shown)} option{'s' if len(shown) != 1 else ''} for {label}{price}:\n"
        + "\n".join(lines)
        + "\nWhich one should I add to your cart? Reply with its number or dish ID."
    )


def parse_pick(t, options):
    """Return (index, quantity) when a message selects an offered option."""
    if not options:
        return None, None
    t = t.lower().strip().rstrip("!.?")
    m = re.search(
        r"\boption\s*(\d+)\b|\b(?:pick|choose|select|add|get|take)\s*(\d+)\b", t
    )
    if m:
        i = int(m[1] or m[2]) - 1
        if 0 <= i < len(options):
            rest = re.sub(
                r"\b(?:option|pick|choose|select|add|get|take)\s*\d+\b", "", t
            )
            return i, quantity(rest)
    if t.isdigit():
        i = int(t) - 1
        return (i, None) if 0 <= i < len(options) else (None, None)
    ordinal = {"first": 0, "1st": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2}
    for word, i in ordinal.items():
        if word in t.split() and i < len(options):
            return i, None
    tokens = set(re.findall(r"[a-z0-9]+", t))
    for i, o in enumerate(options):
        if o["id"].lower() in tokens or o["name"].lower() in t:
            return i, None
    return None, None


def diagnose(p, f, wanted, label, rid, q, remaining):
    """Explain a no-match instead of returning a dead-end refusal."""
    profile_allergens = set(p.allergens)
    asked_allergens = set(allergens(f.get("exclude_allergens", [])))
    per_portion = remaining // q
    reasons = []
    for d in dishes.values():
        r = restaurants[d["restaurant_id"]]
        if r["city"] != p.city:
            continue
        if wanted and not wanted.issubset(set(d["name"].lower().split())):
            continue
        if rid and r["id"] != rid:
            continue
        blocked = set(d["allergens"]) & (profile_allergens | asked_allergens)
        if blocked:
            reasons.append(("allergen", sorted(blocked & profile_allergens or blocked)))
        elif not safe(d, p) or (
            f.get("veg") and d["veg_type"] != "veg"
        ) or (
            f.get("jain")
            and (d["veg_type"] != "veg" or not d["jain_friendly"])
        ):
            reasons.append(("diet", p.diet))
        elif d["price"] > per_portion:
            reasons.append(("budget", (d["price"], per_portion)))
        elif (
            d["prep_minutes"] + travel(r, p) > f.get("max_eta", 100000)
            or not f.get("min_spice", 1) <= d["spice_level"] <= f.get("max_spice", 5)
        ):
            reasons.append(("filter", None))
    label = label[:1].upper() + label[1:]
    if not reasons:
        return f"I couldn't find {label} in {p.city}. Would you like a different dish?"
    for kind, detail in reasons:
        if kind == "allergen":
            avoid = ", ".join(detail)
            return (
                f"{label} contains {avoid}, which you avoid. I won't add it. "
                f"Would you like a {avoid}-free dish instead?"
            )
    for kind, detail in reasons:
        if kind == "diet":
            return (
                f"{label} doesn't fit your {detail} diet. "
                f"Would you like a {detail} alternative?"
            )
    for kind, detail in reasons:
        if kind == "budget":
            return (
                f"{label} starts at ₹{detail[0]} a portion, above your ₹{detail[1]} "
                "limit. Would you like something cheaper?"
            )
    return f"No {label} fits your time and spice filters. Would you like to relax one?"


async def plan(text, call):
    t = text.lower().strip().rstrip("!.?")
    if re.search(r"\b(don't|do not|never|skip|ignore)\b", t):
        return "stopped", "I made no changes. What would you like to do?"
    amount = stated_budget(t)
    with db() as c:
        state = json.loads(user(c)["chat"])
        if amount is not None:
            if not 1 <= amount <= 100000:
                return "clarify", "Please choose an order budget from ₹1 to ₹100,000."
            if amount != int(amount):
                return "clarify", "I can only use whole rupees. What whole-rupee budget should I use?"
            amount = int(amount)
            total = cart(c).total
            c.execute("UPDATE users SET ticket=NULL WHERE id=?", (uid.get(),))
            if total > amount:
                c.execute("UPDATE users SET chat='{}' WHERE id=?", (uid.get(),))
                return "budget", (
                    f"Your cart already costs ₹{total}. Remove items or clear the cart "
                    f"before setting a ₹{amount} budget."
                )
            c.execute("INSERT INTO order_budgets VALUES(?,?) ON CONFLICT(\"user\") DO UPDATE SET amount=excluded.amount", (uid.get(), amount))
        p = profile(c)
    f = state.get("filters", {})
    f.pop("max_price", None)
    options = state.get("options", [])

    def compatible(line, filters):
        return (
            not set(line["allergens"]).intersection(
                allergens(filters.get("exclude_allergens", []))
            )
            and (not filters.get("veg") or line["veg_type"] == "veg")
            and (not filters.get("jain") or line["jain_friendly"])
            and line["eta_minutes"] <= filters.get("max_eta", 100000)
        )

    async def preview(extra=""):
        b = await call("preview_order")
        if b["total"] > p.budget or not all(
            compatible(line, f) for line in b["items"]
        ):
            remember(filters=f)
            return (
                "refuse",
                "Your cart conflicts with your latest preferences. Which dish should I remove?",
            )
        remember(ticket=b["confirmation_id"])
        return "preview", extra + summary(
            b
        ) + ". Place this order? Reply yes to confirm."

    if t in ("yes", "haan", "ha", "yes please", "confirm", "yes confirm"):
        if state.get("ticket"):
            result = await call("place_order", confirmation_id=state["ticket"])
            if b := result["second_preview"]:
                remember(ticket=b["confirmation_id"], filters=f)
                return "second", summary(
                    b
                ) + ". This exceeds ₹2,000. Reply yes again to place it."
            return "placed", "Order placed! Your order ID is " + result["order"][
                "order_id"
            ] + "."
        return "clarify", "Pick an option from the menu first, then confirm the preview."
    if options and not t.startswith(("make it", "remove ", "change it")):
        i, q = parse_pick(t, options)
        if i is not None:
            o = options[i]
            b = await call("view_cart")
            replace = state.get("replace")
            q = q if q is not None else o["quantity"]
            if not 1 <= q <= 100:
                remember(filters=f, options=options, replace=replace)
                return "clarify", "How many portions, from 1 to 100?"
            replaced = next(
                (d["quantity"] * d["price"] for d in b["items"] if d["id"] == replace),
                0,
            )
            new_total = b["total"] - replaced + q * o["price"]
            if new_total > p.budget:
                remember(filters=f, options=options, replace=replace)
                return "budget", (
                    f"{q} × {o['name']} would cost ₹{new_total}, above your ₹{p.budget} "
                    "limit. Pick fewer portions or another option."
                )
            if not all(compatible(line, f) for line in b["items"]):
                remember(filters=f, options=options, replace=replace)
                return (
                    "refuse",
                    "Your existing cart conflicts with that request. Which item should I replace?",
                )
            await call(
                "add_to_cart",
                dish_id=o["id"],
                quantity=q,
                **(
                    {"action": "replace", "replace_dish_id": replace}
                    if replace
                    else {}
                ),
            )
            return await preview("Added your pick to cart — ")
        if t in ("none", "something else", "other", "different", "no thanks"):
            remember(filters=f)
            return "clarify", "What dish or cuisine are you craving?"
        if t in ("no", "stop", "nahi", "never mind"):
            remember(filters=f)
            return "stopped", "No order placed. Your cart is still here."
    remember(filters=f)
    if t in ("no", "stop", "nahi", "never mind"):
        return "stopped", "No order placed. Your cart is still here."
    if re.search(r"\b(track|status|where is|cancel order|cancel my order)\b", t):
        b = await call("track_order")
        if t in ("cancel order", "cancel my order", "please cancel my order"):
            b = await call("cancel_order", order_id=b["order_id"])
        return "status", b["order_id"] + " · " + b["status"].replace("_", " ").title()
    if t in ("clear", "clear cart", "empty cart", "remove all"):
        await call("add_to_cart", dish_id="", action="clear")
        return "cleared", "Your cart is empty."
    b = await call("view_cart")
    if t in (
        "preview",
        "checkout",
        "preview order",
        "place order",
        "show cart",
        "view cart",
    ):
        if not b["items"]:
            return "clarify", "Your cart is empty. What would you like?"
        return await preview()
    if t in ("my usual", "usual", "order again", "the usual", "order my usual"):
        if b["items"]:
            return "clarify", "Clear your current cart before reordering?"
        last = await call("track_order")
        if len(last["items"]) != 1 or last["status"] == "CANCELLED":
            return "clarify", "Which dish would you like to repeat?"
        d = last["items"][0]
        if not compatible(d, f) or last["total"] > p.budget:
            return "refuse", "That order conflicts with your current preferences."
        await call("add_to_cart", dish_id=d["id"], quantity=d["quantity"])
        return await preview("Your last pick — ")
    if re.search(r"\b(vegan|keto|halal|sesame|mustard|celery|lactose|walnuts?)\b", t):
        return "refuse", "I can’t verify that restriction with this menu."
    f = parse(t, f)
    q = quantity(t)
    mild_edit = bool(re.search(r"\b(less spicy|milder)\b", t)) and (
        t.startswith(("make it", "make ", "change it", "change "))
        or t in ("less spicy", "milder", "less spicy please", "milder please")
    )
    swap = bool(re.search(r"\b(swap|replace|instead)\b", t)) or mild_edit
    edit = swap or t.startswith(("make it", "remove ", "change it"))
    old = None
    if edit:
        targets = [
            d
            for d in b["items"]
            if any(w in t.split() for w in d["name"].lower().split() if w in words)
        ]
        if re.search(r"\bd[0-9]{4}\b", t):
            targets = [d for d in b["items"] if d["id"].lower() in t.split()]
            if len(targets) != 1:
                return "clarify", "Which cart item should I change?"
        if len(b["items"]) == 1:
            old = b["items"][0]
        elif len(targets) == 1:
            old = targets[0]
        else:
            return "clarify", "Which dish should I change?"
        if t.startswith("remove "):
            result = await call(
                "add_to_cart", dish_id=old["id"], action="set", quantity=0
            )
            if not result["items"]:
                return "cleared", "Your cart is empty."
            return await preview()
        if not swap and q is not None:
            if not all(compatible(line, f) for line in b["items"]):
                remember(filters=f)
                return (
                    "refuse",
                    "Your existing cart conflicts with that request. Which item should I replace?",
                )
            if not 1 <= q <= 100:
                return "clarify", "How many portions, from 1 to 100?"
            rest = b["total"] - old["quantity"] * old["price"]
            cap = p.budget - rest
            new_total = rest + q * old["price"]
            if q * old["price"] > cap:
                remember(filters=f, options=options)
                fit = cap // old["price"]
                next_step = (
                    f"At most {fit} portion{'s' if fit != 1 else ''} "
                    f"{'fit' if fit != 1 else 'fits'} — "
                    f"reply 'make it {fit}' or pick a cheaper option."
                    if fit >= 1
                    else "Remove another item or clear your cart first."
                )
                return (
                    "budget",
                    f"{q} × {old['name']} would be ₹{new_total}, above your "
                    f"₹{p.budget} budget. "
                    + next_step,
                )
            await call("add_to_cart", dish_id=old["id"], action="set", quantity=q)
            return await preview()
        if swap:
            t = (
                re.split(r"\b(?:for|with|to)\b", t)[-1]
                if re.search(r"\b(for|with|to)\b", t)
                else re.sub(r"^swap .*|^replace .*", "", t)
            )
    if any(line != old and not compatible(line, f) for line in b["items"]):
        remember(filters=f)
        return (
            "refuse",
            "Your existing cart conflicts with that request. Which item should I replace?",
        )
    if old and ("less spicy" in t or "milder" in t):
        f.update(min_spice=1, max_spice=old["spice_level"] - 1)
    q = q if q is not None else old["quantity"] if old else 1
    if not 1 <= q <= 100:
        return "clarify", "How many portions, from 1 to 100?"
    cap = p.budget - b["total"] + (old["quantity"] * old["price"] if old else 0)
    cuisine = next(
        (
            x
            for x in sorted(
                {
                    r["cuisine"]
                    for r in restaurants.values()
                    if r["cuisine"] != "Biryani"
                }
            )
            if x.lower().rstrip("s") in t
        ),
        "",
    )
    name = re.search(r"\bfrom (.+?)(?:,|$)", t)
    rid = None
    if name:
        matches = [
            r
            for r in restaurants.values()
            if r["city"] == p.city and r["name"].lower() == name[1].strip()
        ]
        if not matches:
            return (
                "clarify",
                "I couldn’t match that restaurant in "
                + p.city
                + ". Which restaurant did you mean?",
            )
        rid = matches[0]["id"]
    tokens = set(
        re.findall(
            "[a-z]+",
            t.replace("biryanis", "biryani")
            .replace("dosas", "dosa")
            .replace("prawns", "prawn"),
        )
    )
    wanted = tokens & words
    if "egg" in tokens and "egg" not in f.get("exclude_allergens", []):
        wanted.add("egg")
    if "peanut" in allergens(f.get("exclude_allergens", [])):
        wanted.discard("peanut")
    if name:
        wanted -= set(name[1].split())
    if not (
        wanted
        or cuisine
        or rid
        or swap
        or re.search(
            r"\b(spicy|mild|teekha|tikha|lunch|dinner|breakfast|jain|food|snack|meal|khana|vegetarian)\b",
            t,
        )
    ):
        remember(filters=f)
        hint = ""
        for tok in sorted(tokens - words):
            close = difflib.get_close_matches(tok, words, n=1, cutoff=0.8)
            if close:
                hint = f" Did you mean '{close[0]}'?"
                break
        return "clarify", "What dish or cuisine are you craving?" + hint

    params = {**f, "max_price": cap // q, "cuisine": cuisine}
    result = await call("search_restaurants", **params)
    cart_rid = (
        b["items"][0]["restaurant_id"]
        if b["items"] and (not old or len(b["items"]) > 1)
        else None
    )
    candidates = []
    elsewhere = False
    for r in result["restaurants"]:
        if rid and r["id"] != rid:
            continue
        for d in r["dishes"]:
            if old and d["id"] == old["id"]:
                continue
            if not wanted.issubset(set(d["name"].lower().split())):
                continue
            if cart_rid and r["id"] != cart_rid:
                elsewhere = True
                continue
            light = "light" in t and re.search(
                "Salad|Upma|Sprouts|Idli|Khichdi", d["name"]
            )
            candidates.append(
                (
                    bool(light),
                    d["rating"],
                    r["rating"],
                    -d["eta_minutes"],
                    -d["price"],
                    d["id"],
                )
            )
    if not candidates and elsewhere:
        remember(filters=f)
        return (
            "clarify",
            "Your cart has items from "
            + restaurants[cart_rid]["name"]
            + ", and one order can only use one restaurant. Clear your cart first?",
        )
    if not candidates:
        if cap < p.budget:
            return "budget", (
                f"Only ₹{cap} remains in your ₹{p.budget} order budget. "
                "No matching dish fits. Remove an item or give me a higher budget."
            )
        if q > 1:
            broader = await call(
                "search_restaurants", **{**params, "max_price": p.budget}
            )
            prices = [
                q * d["price"]
                for r in broader["restaurants"]
                for d in r["dishes"]
                if wanted.issubset(set(d["name"].lower().split()))
                and (not rid or r["id"] == rid)
            ]
            if not prices and broader["restaurants"]:
                floor = (
                    min(d["price"] for r in broader["restaurants"] for d in r["dishes"])
                    * q
                )
                if floor > cap:
                    return (
                        "budget",
                        f"I couldn’t find that dish locally. Even {q} of the cheapest eligible portions would cost ₹{floor}, above the ₹{cap} limit. Orders over ₹2,000 need a second confirmation. Would you like fewer portions of another dish?",
                    )
            if prices and min(prices) > cap:
                cost = min(prices)
                return (
                    "budget",
                    f"{q} portions start at ₹{cost}, above your ₹{cap} limit. "
                    + (
                        "Over ₹2,000 also needs a second confirmation. "
                        if cost > 2000
                        else ""
                    )
                    + "Would you like fewer portions?",
                )
        return (
            "refuse",
            diagnose(
                p, f, wanted,
                " ".join(w for w in t.split() if w in wanted)
                or (cuisine or "that").lower(),
                rid, q, cap,
            ),
        )
    by_id = {d["id"]: d for r in result["restaurants"] for d in r["dishes"]}
    ranked = sorted(candidates, reverse=True)
    chosen, seen = [], set()
    for rank in ranked:
        d = by_id[rank[-1]]
        if d["restaurant_id"] not in seen:
            chosen.append(d)
            seen.add(d["restaurant_id"])
            if len(chosen) >= 3:
                break
    have = {d["id"] for d in chosen}
    for rank in ranked:
        if len(chosen) >= 3:
            break
        d = by_id[rank[-1]]
        if d["id"] not in have:
            chosen.append(d)
            have.add(d["id"])
    shown = [
        {
            "id": d["id"],
            "name": d["name"],
            "restaurant_id": d["restaurant_id"],
            "restaurant": restaurants[d["restaurant_id"]]["name"],
            "price": d["price"],
            "eta_minutes": d["eta_minutes"],
            "spice_level": d["spice_level"],
            "allergens": d["allergens"],
            "veg_type": d["veg_type"],
            "quantity": q,
        }
        for d in chosen
    ]
    label = " ".join(w for w in t.split() if w in wanted) or (cuisine or "").lower()
    if not label:
        label = (
            "something spicy"
            if f.get("min_spice", 1) >= 4
            else "something mild"
            if f.get("max_spice", 5) <= 2
            else "something for you"
        )
    remember(filters=f, options=shown, replace=old["id"] if old else None)
    return (
        "options",
        format_options(shown, label, cap),
        {"options": shown},
    )


async def respond(text, token, app):
    queue = asyncio.Queue()

    async def run():
        try:
            async with httpx.AsyncClient(
                # In-process HTTP still goes through /mcp and bearer middleware.
                transport=httpx.ASGITransport(app=app),
                headers={"Authorization": "Bearer " + token},
                timeout=30,
                trust_env=False,
            ) as client:
                async with streamable_http_client(URL, http_client=client) as (
                    read,
                    write,
                    _,
                ):
                    async with ClientSession(read, write) as session:
                        await session.initialize()

                        async def call(name, **args):
                            await queue.put(
                                {
                                    "tool": name,
                                    "args": {
                                        k: v
                                        for k, v in args.items()
                                        if k != "confirmation_id"
                                    },
                                }
                            )
                            result = await session.call_tool(name, args)
                            if result.isError:
                                raise ValueError(
                                    result.content[0].text.split(": ", 1)[-1]
                                )
                            return result.structuredContent

                        try:
                            out = await plan(text, call)
                        except ValueError as e:
                            out = ("refuse", str(e))
                        kind, msg, *extra = out
                        await queue.put(
                            {"kind": kind, "message": msg, **(extra[0] if extra else {})}
                        )
        except Exception:
            import logging

            logging.exception("MCP client failure")
            await queue.put(
                {
                    "kind": "error",
                    "message": "Could not verify the result. Check your cart and order status.",
                }
            )
        finally:
            await queue.put(None)

    task = asyncio.create_task(run())
    try:
        while (event := await queue.get()) is not None:
            if "message" in event:
                for chunk in re.findall(r"\S+\s*", event["message"]):
                    yield json.dumps({"delta": chunk}) + "\n"
                    await asyncio.sleep(0.012)
            yield json.dumps(event) + "\n"
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

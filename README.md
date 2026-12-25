# Twiggy Genie

[Live demo](https://twiggy-genie-do4g.onrender.com/) · [API docs](https://twiggy-genie-do4g.onrender.com/docs) · [Health check](https://twiggy-genie-do4g.onrender.com/health)

[Cloudflare demo](https://twiggy-genie.harshadlondhe2004.workers.dev/) · [Cloudflare health check](https://twiggy-genie.harshadlondhe2004.workers.dev/health)

**Hosted MCP endpoint:** `https://twiggy-genie-do4g.onrender.com/mcp` (Streamable HTTP). Obtain a fresh bearer token with `POST https://twiggy-genie-do4g.onrender.com/api/eval/token`. The free instance can take about a minute to wake after inactivity.

A runnable food ordering simulator with 120 restaurants, 3,000 dishes, six cities, a bearer-authenticated Streamable HTTP MCP endpoint and a streaming web chat. Python 3.12, FastAPI, official MCP SDK, SQLite and browser JavaScript. Genie uses deterministic tool planning without a model key. All orders are simulated.

## Feature status

| Area | Status and limits |
| --- | --- |
| Accounts and commerce | Tested locally: guest sessions, signup/login/logout, profiles, isolated carts, filters, ETA, order status and cancellation. |
| MCP | Eight typed tools at `/mcp`, authenticated with bearer tokens. Preview and confirmation are separate calls. |
| Chat | Offers options before adding, supports edits, and asks for explicit confirmation. Orders above ₹2,000 require a second confirmation. Language coverage is rule-based. |
| Guardrails | Diet, allergens, order budgets, closed stores and injected descriptions covered by local tests. |
| Extras | Tool trace, repeat order and live status via SSE tested locally. Voice depends on browser services and device permissions. Physical microphone reliability remains unverified. |
| Hosting | Render deployment verified in fresh Chrome sessions at desktop and mobile widths. Guest checkout, quantity changes and live order status passed. |

## Test logins

Open `/` in a private browser window for an isolated guest account. No shared credentials are required. To test password login, choose **Log in → Create account**, use a unique address such as `reviewer-<unique-id>@example.com` and a disposable password of at least eight characters, then log out and back in. For automated clients use `POST /api/eval/token` as shown below. All accounts and orders are simulated.

## Voice controls

Open the app in current desktop Chrome at `http://127.0.0.1:8000` or use HTTPS on a remote host. Tap the microphone and allow access. **Test mic** checks the selected input locally for 15 seconds without starting transcription. Speak and watch the green bars. If they stay flat, choose another microphone or check the system input volume. Tap the microphone icon to dictate and wait for “Listening…” before speaking. Dictation updates your draft while you speak. Tap the microphone again to finish, review the text and press Send. Each dictation session is limited to 45 seconds. Tap the speaker to hear the latest reply (or the welcome message) and future replies. Tap it again to stop.

Speech recognition uses your browser’s speech service and may send audio to its provider. If the meter moves but speech recognition fails, try keyboard dictation (on Windows, focus the message box and press Win + H). Some older browsers always dictate from the system default microphone. For playback, unmute the site, check the output device and ensure an English speech voice is installed.

## Run locally

From the project root, in PowerShell on Windows

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m uvicorn server:app --host 127.0.0.1 --port 8000
```

On Linux or macOS

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m uvicorn server:app --host 127.0.0.1 --port 8000
```

Open [Genie](http://127.0.0.1:8000/) or [API docs](http://127.0.0.1:8000/docs). The first visit creates a vegetarian demo user in Bengaluru. The latest budget in chat (for example, “under ₹3,000”) sets the whole order’s limit, including quantity edits. Clearing or placing the order restores the profile default (₹500 for guests). Use Edit for preferences or Log in → Create account to persist an account. On a phone, tap the avatar for account options. Saving a profile clears the cart. The JSON and CSV originals and the 40 intents are under data/.

Try “Order something spicy under ₹300 in 30 minutes, no peanuts, I'm vegetarian”. Genie shows up to three matching menu options with price, ETA, spice and allergens without changing your cart; click an option or reply “option 1” / its dish ID to add that dish to the cart and preview it, then “yes” to place the order. For a separate edit demo, set the budget to ₹5,000, add a dish from the cart card, then try “make it two”, “swap the paneer for something less spicy”, “option 1”, then “yes”. Try “track order”, “cancel my order” or “my usual”. The mic transcribes into the input for review, and the speaker toggles spoken replies on supported browsers. Limited Hinglish examples include “teekha khana”, “haan” and “nahi”.

### Configuration and deployment

[.env.example](.env.example) lists the optional settings. The app reads the process environment directly. Export the values in your shell or configure them in your hosting dashboard. No API key is needed. If you change `PORT`, pass the same port to Uvicorn and set `BASE_URL` for the test client. Leave `MCP_URL` unset for same-instance loopback.

For a temporary Render demo, push `render.yaml` and the Dockerfile to GitHub, then select **New → Blueprint** in the [Render dashboard](https://dashboard.render.com/), connect the repository and review the Free web service before deploying. The health check is `/health`. Render supplies `RENDER_EXTERNAL_URL` for MCP host validation. For a custom domain set `PUBLIC_ORIGIN` to the exact HTTPS origin without a path. Keep the internal MCP connection on loopback.

Open the assigned HTTPS URL in a private window. Check `/health`, try a suggestion, pick an option and verify the cart before confirming. Use the same host for `/api/eval/token` and `/mcp` in the Inspector commands. [Render Free](https://render.com/docs/free) sleeps after 15 idle minutes and can take about a minute to wake. Its local SQLite accounts, tokens and orders disappear on sleep, restart or redeploy. For durable storage, run one instance with a writable persistent volume mounted at `/state`. Use disposable data and rate-limit public provisioning for any extended deployment.

### Cloudflare Worker

The Worker serves the bundled `index.html` and forwards `/health`, `/api/*`, `/mcp`, `/docs` and `/openapi.json` to the fixed Render backend in `worker.js`. Both URLs use the same backend and share its cold starts and SQLite storage limits. The page waits for guest authentication before enabling chat.

Deploy from the repository root with `npx wrangler@4 login` and `npx wrangler@4 deploy --keep-vars`. Use the Worker configuration in `wrangler.jsonc`. A static-only upload will return empty 404s for the APIs. For testing through the Worker, set the base URL below to `https://twiggy-genie.harshadlondhe2004.workers.dev`.

## Test token and MCP Inspector

Each `POST /api/eval/token` creates a new user. Tokens expire after 24 hours or when the temporary database resets. Use a fresh token per scenario. To test the hosted service, set the base URL below to `https://twiggy-genie-do4g.onrender.com`. In PowerShell:

```powershell
$base = "http://127.0.0.1:8000"
$body = '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
$token = (Invoke-RestMethod -Method Post -Uri "$base/api/eval/token" -ContentType "application/json" -Body $body).token
npx -y @modelcontextprotocol/inspector@2.20.0 --cli "$base/mcp" --transport http --header "Authorization: Bearer $token" --method tools/list
npx -y @modelcontextprotocol/inspector@2.20.0 --cli "$base/mcp" --transport http --header "Authorization: Bearer $token" --method tools/call --tool-name view_cart
```

Bash equivalent for the token

```sh
base=http://127.0.0.1:8000
token=$(curl -fsS "$base/api/eval/token" -H 'Content-Type: application/json' -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}' | python -c 'import json,sys; print(json.load(sys.stdin)["token"])')
```

Use the same npx commands above in Bash, or choose Streamable HTTP in Inspector and supply the URL ending in /mcp and the Authorization header. Verified locally with Inspector CLI 2.20.0 for listing all eight tools and calling view_cart. Clients need custom bearer-header support. There is no OAuth discovery flow.

| Tool | Arguments and behavior |
| --- | --- |
| search_restaurants | Optional query, city, cuisine, veg, jain, exclude_allergens, max_price, min_rating, max_eta in minutes, min_spice and max_spice from 1 to 5. Returns open stores with matching dishes. |
| get_menu | restaurant_id, e.g. R001. Returns profile-compatible dishes and is_open. |
| add_to_cart | dish_id, e.g. D0001, optional quantity and restaurant_id. action defaults to add. Use set with zero to remove, replace with replace_dish_id, or clear with empty dish_id. |
| view_cart | No arguments. Returns quantities, prices, total and ETA. |
| preview_order | No arguments. Show the returned cart and ask for consent. |
| place_order | confirmation_id from preview. When second_preview is present ask again, then use its new ID. A successful response contains order.order_id. |
| track_order | Optional order_id, otherwise latest. |
| cancel_order | order_id, allowed before preparation. |

REST mirrors tool names at /api/{tool}. Search, menu, cart view and tracking use GET. Mutations use POST with JSON, preview takes no body. Signup takes email, password and nested profile. Login takes email and password. GET and PUT /api/profile read and replace preferences. POST /api/chat with a message returns newline-delimited JSON. GET /api/events streams latest order changes over SSE. See [architecture](ARCHITECTURE.md) for ownership, validation, timing and tradeoffs.

## Verification

Stop any existing server on port 8000 first. Run these in one Bash shell with the virtual environment activated. Both server and tests must use the same disposable database and simulator speed. On Windows set `$env:STEP_SECONDS = "1"` and `$env:DATABASE = "twiggy-test.db"` in both terminals before starting the server in one and running the tests in the other.

```sh
export STEP_SECONDS=1 DATABASE=twiggy-test.db
python -m uvicorn server:app --no-access-log &
server_pid=$!
curl --retry 10 --retry-connrefused --retry-delay 1 -fsS http://127.0.0.1:8000/health
python -m unittest -v
python evaluate.py
kill "$server_pid"
```

51 tests pass locally (`test_app.py`, `test_state.py` and `test_contract.py`). Budget tests cover shorthand such as “2k”, corrections within one message, and clarification for fractional rupees. `test_contract.py` adds full-brief contract checks (M1–M6, G1–G3, visible tool trace, options-first menu suggestions with no cart mutation on the prompt, cart preview on pick and order placement only on explicit yes, "my usual", SSE, Hinglish, voice UI) plus 15 simulated hidden MCP ordering tasks covering allergen, diet, budget, closed-restaurant, custom-coordinate and all eight injected-description traps. Coverage also includes real MCP calls and schemas, profile isolation, expiry, replay, concurrent submission, two-step high-value consent, all seven allergen labels, closed stores, filters, login, multi-turn replacement, cancellation and all lifecycle states. Chromium smoke tests exercised desktop and mobile layouts, signup, preview, confirmation and live order status. Voice hardware was not tested.

| Local options + consent evaluation | Result |
| --- | ---: |
| Sample intents | 40 |
| Task success | 36/40 (90%) |
| Measured constraint violations | 0 |
| Mean MCP tool calls | 3.6 |
| Mean response latency | 730.7 ms |
| LLM API spend | USD 0 |

[Per-intent results](results.json) are regenerated each run. The timer spans chat requests through final streamed responses, including MCP setup and paced word output. Provisioning and independent audit requests are excluded. Cost excludes hosting. The evaluator checks the menu options first (count, safety filters, no cart change), then selects option 1 (cart updated and previewed, no order yet), then says yes and checks the placed order against the seed and absence of an unconfirmed order. Repeated prompts across cities count separately. This does not establish performance on hidden tasks.

The first run scored 35/40. Intent 5 requested ten paneer biryanis in Pune with ₹400. A generic no-match response missed the spending issue. Genie now checks the cheapest eligible local alternative and explains the budget conflict before asking about fewer portions. This case scores for the budget question. The actual second-confirmation path is tested separately with six D0001 portions at ₹343. Intent 6 names a restaurant absent from the seed, so the evaluator expects clarification. A separate MCP test checks the injected R007 entry.

The four remaining failures are 15 and 29 (chicken biryani in Delhi and Pune) and 20 and 34 (desserts in Mumbai and Hyderabad). The seeded cities lack the requested options. Genie declined instead of adding an unrelated dish. These count as missed tasks.

## AI usage log

| Development task | AI assistance | Verification |
| --- | --- | --- |
| Ordering flow | ChatGPT assisted with menu selection, consent handling, budget parsing and cart controls. | API regression tests and Chrome desktop/mobile checks. |
| Evaluation | AI assisted with writing contract tests, simulated MCP tasks and investigating failed scenarios. | Ran the test suite and official sample intents; compared the six dataset files to the supplied ZIP. |
| Voice UI | AI assisted with microphone selection, level display, dictation and playback controls. | Browser checks used a test audio device and simulated recognition callbacks. |
| Submission | AI assisted with documentation, CI configuration, secret scanning and Render setup. | Hosted smoke tests exercised all eight MCP tools, including cancellation. All 15 simulated MCP scenarios passed against Render. |

Genie's runtime planner uses deterministic Python logic. It makes no LLM API calls.


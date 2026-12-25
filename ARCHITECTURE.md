# Twiggy architecture

Each FastAPI instance serves three interfaces. Vercel instances share Neon PostgreSQL. The public MCP transport and the REST handlers call the same commerce functions. The chat planner stores conversational state and order budgets directly, then connects through an in-process ASGI HTTP transport with the official MCP SDK and the incoming bearer token for commerce operations.

```mermaid
flowchart TD
  UI[Web chat] -->|messages| Genie[Genie planner]
  Genie -->|Streamable HTTP| MCP[FastMCP]
  Genie -->|chat state and order budget| DB[(Neon PostgreSQL)]
  Client[External assistant] -->|Streamable HTTP| MCP
  UI -->|profile and cart| API[Commerce REST]
  API --> Domain[Commerce checks]
  MCP --> Domain
  Domain --> Catalogue[In-memory catalogue]
  Domain --> DB
  DB --> Events[Order simulator and SSE]
  Events --> UI
```

## Data model and ownership

| Table | Key and relationships | Stored state |
| --- | --- | --- |
| `users` | `id`, unique nullable `email` | Salted password hash for registered users, profile JSON, cart, chat, preview ticket, expiry, second-confirmation flag and snapshot. |
| `sessions` | Token digest `hash`, many sessions per `user` | Session expiry and user ID. |
| `order_budgets` | `user`, at most one row per user | Active order limit in whole rupees, from 1 to 100,000. Cleared on empty cart, placement or profile save. |
| `orders` | `id`, many orders per `user` | Creation time, priced contents and cancellation flag. |

The application enforces user ownership in queries. The catalogue stays read-only: each dish references a restaurant through `restaurant_id`; cart quantities are keyed by dish ID.

The JSON seed is indexed by restaurant and dish ID at startup. Only typed catalogue fields are returned. Descriptions are discarded before tools or the planner see them. Names are rendered with textContent and never parsed as instructions. The raw dataset stays outside the static web surface.

The database keeps each profile, cart, chat state and active confirmation in one user row. Sessions map SHA-256 digests of random bearer tokens to that row for 24 hours. Passwords use scrypt with a fresh salt per signup. Orders have random IDs, an owner index, immutable priced lines, placement time and cancellation flag. A request-scoped identity comes from middleware. Tool arguments cannot select another user. A profile update clears the cart and pending preview. The web demo uses sessionStorage, so treat browser script integrity as security-sensitive.

## Invariants and confirmation

A cart contains one open restaurant in the profile city. The seed's is_open flag drives availability. No real-world opening-hour calculations are applied. Vegetarians accept veg, Jain requires both veg and jain_friendly, eggetarians accept veg and egg, and nonveg accepts any veg_type. Any intersection with normalized profile allergens blocks a dish. Unknown profile allergens fail validation. Labels come from the dataset and cannot describe kitchen cross-contact. The latest valid budget stated in chat overrides the saved default for the entire cart. Search, cart edits and checkout use this amount until the cart is emptied, the order is placed or the profile is saved. ETA is prep time plus Haversine distance at 25 km/h rounded up to whole travel minutes. The slowest line determines cart ETA. Coordinates default to the city centre. Street text is a label and is not geocoded. There are no additional fees.

Preview revalidates the cart and stores a random, user-scoped, five-minute ID and a snapshot of the priced contents. Edits, re-preview and checkout invalidate the old ID. Placement rechecks the owner, expiry, contents, eligibility and amount inside a transaction. PostgreSQL locks the authenticated user row with SELECT FOR UPDATE before reading cart state. The local SQLite fallback uses BEGIN IMMEDIATE. The transaction either consumes the ticket and inserts one order or issues a second ticket for amounts above ₹2,000. That second ticket needs another call. A racing duplicate finds the original ticket gone. This logic belongs in code because an external caller can skip conversational steps or replay an old request. A ticket proves preview, not human intent. External assistants must obtain consent themselves. Genie accepts explicit standalone affirmations only when its own chat has a pending preview.

## Ask versus act

Genie recognizes dish words, cuisines, quantities, preferences, time and price limits with a bounded grammar. It asks one question for missing references, vague cravings or an unmatched restaurant. It filters through search_restaurants, ranks compatible candidates by light-meal fit, dish rating, restaurant rating, ETA and price, then returns up to three menu options (number, dish ID, restaurant, price, ETA, spice, allergens) without touching the cart. Picking an option (“option 1”, its number, or its dish ID, optionally with a quantity) calls add_to_cart and preview_order so the dish is visibly in the cart with quantity controls, but never places an order. Only explicit “yes” calls place_order (with a second “yes” above ₹2,000). Edits retain constraints and can replace a line atomically. It refuses empty result sets and explains the blocking constraint. A typed “no” removes the chat's pending consent. The “usual” feature rechecks the last single-line, non-cancelled order if it is the latest order. The trace omits confirmation IDs, and options never include restaurant descriptions.

The simulator derives PLACED, ACCEPTED, PREPARING, OUT_FOR_DELIVERY and DELIVERED from elapsed time. Cancellation is possible in the first two states. SSE checks the newest order every second and emits changes. Timestamps survive restarts. The default stream runs up to two minutes.

## Trade-offs and limits

The deterministic planner keeps decisions reproducible and avoids model fees, at the cost of narrower language coverage. An in-process HTTP client exercises the same authenticated /mcp endpoint without requiring a loopback listener on Vercel. External clients use Streamable HTTP over HTTPS. JSON snapshots preserve checkout prices and simplify replay checks, while making cross-order reporting harder. Neon persists state across deployments. Each transaction establishes a database connection, so keep the function close to the database and use the pooled Neon URL. The first connection initializes the twiggy schema under a transaction-scoped advisory lock. Schema changes beyond this initial bootstrap require explicit migrations.

Single-instance SQLite serializes transactions. Chat state is per user, so concurrent chat tabs can supersede one another. The parser cannot guarantee understanding of arbitrary free text, implicit ingredients, complex negation or several independent requests in a sentence. Keep persistent restrictions in the profile. The web UI needs a browser supporting streaming fetch. Speech input may send audio to the browser's speech provider. No payment, rider dispatch or geocoding service is connected. For a production service add rate limits and session cleanup, restrict evaluation provisioning, and use an independent user approval channel for untrusted clients.

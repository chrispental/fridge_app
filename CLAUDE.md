# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Read [AGENTS.md](AGENTS.md) first for shared working preferences and Docker testing
commands, and [docs/project-notes.md](docs/project-notes.md) for durable product
decisions and deferred work.

## What this is

An AI app that suggests meals from fridge/pantry inventory and user preferences.
FastAPI + SQLAlchemy backend, React/Vite frontend, AI via OpenRouter, deployed with
Docker Compose. Brave Search enriches suggestions with related recipe links, gates
grilling on live weather, and powers the once-a-week delivery lookup.

It runs in one of two modes, chosen by whether `SUPABASE_URL` is set:

- **Local mode (default):** single user, no login, SQLite file + photos on the `data/`
  volume. `docker compose up` with only AI keys must always keep working.
- **Cloud mode:** multi-user. Supabase Auth (JWT verified server-side), Supabase
  Postgres, Supabase Storage for photos. Backend/frontend still run in this repo's
  Docker Compose; only the data/auth services are Supabase's.

## Commands

Use the Docker workflows in [AGENTS.md](AGENTS.md). The user's preference is to run
and test this app in containers, including backend tests and frontend lint/tests/build.
Use the isolated preview for test data; the normal `docker compose up --build`
deployment uses `.env` and saved kitchen data (frontend :8080, API :8000).
Run Alembic authoring commands inside a backend container with a disposable database.
For keyless local MCP, use the standalone `docker-compose.mcp-local.yml` with project
`fridge-mcp-local`: fixed loopback UI :18080, API :18000, a separate SQLite named
volume, and no host `.env`/cloud credentials. Do not merge it with another Compose
file or expose it through a tunnel/proxy. `down` preserves its kitchen; `down --volumes`
explicitly deletes that isolated test data. See `docs/mcp.md`.

The frontend has ESLint (flat config), Vitest/Testing Library regression tests, and
Node theme tests (`npm test`). There is no Python linter.

## Architecture

**Auth seam — `backend/app/auth.py`.** Every endpoint takes `user: CurrentUser`
(`Annotated[AuthUser, Depends(get_current_user)]`). In local mode that resolves to the
fixed `settings.local_user_id` with no header at all; in cloud mode the request must carry
`Authorization: Bearer <Supabase access token>`, verified **locally** against the project
JWKS (`PyJWKClient`, ES256/RS256 only — legacy HS256 projects are rejected) with
`aud=authenticated` and `iss={SUPABASE_URL}/auth/v1`. The `users` row is upserted on
first sight. `/api/health` and `/docs` are the only unauthenticated routes. Routers never
branch on the mode. Because local mode has no credentials, `app/browser_guard.py` (ASGI middleware,
local mode only) refuses unsafe requests whose `Origin` isn't the app and any request
whose `Host` isn't in `LOCAL_ALLOWED_HOSTS`, so other web pages in the user's browser
can't post to the API or DNS-rebind onto it.

**Per-user scoping — `backend/app/services/scope.py`.** The one place that knows how
ownership is enforced: `get_prefs(db, user_id)` (get-or-create, seeds default staples —
there is no longer a singleton `id=1` row), `inventory_for`, `staples_for`, and
`get_owned(db, Model, id, user_id, label=…)` which 404s (not 403s) on rows belonging to
someone else. Every user-owned table has a `user_id` (`String(36)`, indexed; unique on
`preferences`); `meal_plan_entries` is scoped through its parent plan. **Every new model
gets `user_id`; every new query filters on it; every new endpoint takes `CurrentUser`.**
`meal_engine` functions take `user_id` as an explicit positional argument.

**Database + migrations.** SQLAlchemy models in `app/models.py` are the source of truth;
**Alembic owns the `public` schema** (`backend/alembic/`, `app/migrations.py`). `lifespan`
runs `run_migrations()` on every start, so pre-Alembic `data/fridge.db` files upgrade in
place (revision `0001` is idempotent for that reason). `tests/test_migrations.py::
test_head_matches_models` fails whenever `models.py` changes without a revision — write one
with `alembic revision --autogenerate` and review it (SQLite needs batch mode, already
configured in `env.py`; name any new FK constraint explicitly). Unit tests still use
`create_all` on in-memory SQLite for speed; `test_create_all_matches_head` keeps that
honest. Don't insert explicit integer primary keys (Postgres sequences won't advance).
On Postgres, RLS is **enabled with no policies** on every table: the backend connects as
the table owner and is unaffected, while Supabase's auto-generated REST API (reachable
with the publishable key that ships in the browser bundle) is denied outright. If tables
are ever exposed to the browser via PostgREST, real policies come first.

**Connection.** `app/database.py` builds the engine from `DATABASE_URL`: SQLite gets
`check_same_thread=False`; Postgres gets a small pool with `pool_pre_ping` (the Supavisor
pooler and paused free-tier projects drop idle connections). Cloud installs should use the
Supavisor **session** pooler (port 5432); the direct host is IPv6-only, and transaction
mode (6543) breaks psycopg prepared statements.

**Photo storage — `backend/app/services/blob_storage.py`.** `get_blob_storage()` returns
`LocalDiskStorage` (files under `UPLOAD_DIR`; tolerates legacy absolute paths) or
`SupabaseStorage` (private bucket, key `<user_id>/<uuid>.jpg`, plain `httpx` against the
Storage REST API with the secret key). `ExtractionBatch.image_key` is opaque; the
client-facing URL is always `/api/inventory/extract/{id}/image`, which 302s to a
short-lived signed URL when the backend can mint one, else streams the bytes. Unlike
Brave, storage is **not** fail-soft — a failed upload is a 502 from `/extract`.
`services/vision.preprocess()` is pure (bytes in, JPEG bytes + data URL out).

**AI access — `backend/app/services/ai_client.py`.** Every AI call goes through
`call_structured()`, which uses the `openai` SDK pointed at OpenRouter. OpenRouter
routes to many providers with uneven structured-output support, so it runs a fallback
ladder: `json_schema` → `json_object` → plain → one repair retry. Two models are
configured independently via env vars (`OPENROUTER_VISION_MODEL`,
`OPENROUTER_MEAL_MODEL`). OpenRouter model slugs go stale — verify against
`https://openrouter.ai/api/v1/models` before changing a default.

**Photo → inventory is a two-step extract/confirm flow.** `POST /inventory/extract`
downscales the image (Pillow), stores it via blob storage, calls the vision model,
creates an `ExtractionBatch` (`pending_review`), and returns proposed items **without
persisting them**. `POST /inventory/extract/{id}/confirm` persists the user-reviewed
list. AI quantity estimates are unreliable by design — the human review step is the
safeguard.

**Meal suggestion — `backend/app/services/meal_engine.py`.** `suggest_meals(db, user_id, …)`
builds a prompt from preferences + inventory + recent meal titles, then enforces three
rules **server-side after the AI responds** (the LLM's compliance is only a hint):
the allergy filter, the no-repeat window (prompt instruction + fuzzy `difflib`
post-filter on normalized titles), and the **grill gate** (drop suggestions whose
`cooking_method`/title/steps look grilled when the weather is bad — see below). Every
returned suggestion is logged as a `Meal` row immediately, so the no-repeat window
applies even to un-cooked suggestions. Each kept suggestion is then enriched with a
related recipe link via `_enrich_with_brave()` before persistence. `_generate()`
validates the requested serving count and retries the full recipe once if needed.
`adjust_meal(db, user_id, meal, instruction)` (`POST /meals/{id}/adjust`, suggested
meals only) rewrites a recipe **in place** from a short instruction using
`prompts/adjust_system.md`; it keeps the meal id so plans and history stay attached,
re-runs the allergy and grill guards (a violation raises `AdjustmentRejected` → 422),
and appends the instruction to `recipe_json["adjustments"]` so later adjustments build
on earlier ones. The frontend patches every cached copy of the meal via
`useAdjustMeal`.

**Brave Search — `backend/app/services/brave_search.py`.** Singleton `httpx` client,
keyed by `BRAVE_API_KEY`. `search_web()` and `search_image()` are **fail-soft by
contract** — any error (network, non-200, response shape) is logged and returned as
`[]`/`None`, so suggestion and delivery never hard-fail when Brave is unavailable. Used
for related recipe links, the weather snippet, and delivery order links. Image search
remains for the legacy inventory backfill API; the UI now uses consistent icons.

**Weather grill gate — `backend/app/services/weather.py`.** Brave has no weather endpoint,
so `get_weather(location)` web-searches the forecast and keyword-scans the snippet for
precipitation (negation-aware, e.g. "no rain" doesn't trip it); winter is derived
deterministically from the month. It **fails open** (ambiguity → grill allowed) because
this is a soft convenience, not a safety rule. Results are cached in-memory per location
(`WEATHER_CACHE_TTL`). The gate is skipped entirely when `Preferences.location` is empty.

**Weekly delivery — routes in `backend/app/routers/meals.py`.** One meal per rolling
7-day window **per user** can be marked ordered for delivery. State lives on the `Meal`
row (`delivery_ordered_at` + `status="ordered"`); `most_recent_delivery(db, user_id)`
enforces the quota. `POST /meals/{id}/order-delivery` returns 422 if no location is set,
409 if the weekly slot is used, else stamps the order and stores Brave order links in
`recipe_json["delivery_options"]`. Only results on known delivery services (`DELIVERY_HOSTS`)
are kept; the UI asks for confirmation first and states that nothing was actually ordered. `GET /meals/delivery/status` reports
`{used, remaining, next_available_at}` — declared **before** the dynamic `/{meal_id}`
route so the path isn't captured as an id.

**Recipe book — `backend/app/services/recipe_import.py`.** `POST /meals/import` takes a
URL or pasted text. URLs are fetched with a public-host check enforced at connect time,
redirect hops and re-resolved names included (non-global addresses are refused), schema.org `Recipe` JSON-LD is parsed deterministically (ingredient lines
via `parse_ingredient_line`, metric amounts stay unknown), and only pages without it fall
back to the meal model with `prompts/import_system.md`. Imported meals have
`status="saved"`; `Meal.favorite` pins any meal. `GET /meals/recipes` lists saved or
favourite meals; `GET /meals` (no status) and `/meals/stats` exclude saved rows, as does
the no-repeat window. Cooking a saved recipe (and `POST /plans/add-meal`) creates a fresh
Meal copy with `recipe_json["saved_from"]` so the book entry never changes state; the
cook receipt stores the copy's id for replays. Favourites outside the no-repeat window are
offered to the suggestion prompt as a hint by exact title.

**Nutrition — `backend/app/services/nutrition.py`.** `recipe_json["nutrition"]` holds
approximate per-serving `{calories, protein_g, carbs_g, fat_g, source}`. Suggestion,
adjustment and AI import ask for it in the same model call (`NUTRITION_FIELDS` is part of
`SUGGESTION_SCHEMA`; `parse_nutrition` clamps and tolerates missing values). schema.org
imports read `nutrition` with `source="recipe"`. `POST /meals/{id}/nutrition` backfills a
recipe that has none (one extra model call). `compute_stats` averages cooked meals that
carry an estimate. The UI always labels the figures approximate.

**Data export — `backend/app/routers/export.py`.** `GET /api/export` returns the user's
whole kitchen as one versioned JSON attachment (`fridge-chef-export/1`): preferences,
inventory, every Meal row (including the recipe book, ratings, and adjustments), the
shopping list, plans with their meal ids, and scan metadata (no photos). Everything is
scoped by `user_id`; the frontend downloads the blob from Settings.

**Shopping aisles — `backend/app/services/aisles.py`.** `ShoppingListItem.category` is
a store section from the inventory category vocabulary (`AISLES`, mirrored by
`frontend/src/utils/aisles.js`). `guess_category(name)` is a whole-word keyword table,
ordered so fresh items with pantry words ("bell pepper") resolve first; rows are stamped
on create/import, legacy NULL rows are backfilled on first list, and the edit dialog can
move a row. `checked-to-inventory` carries the aisle into `InventoryItem.category` and
seeds storage via `storage_from_category`; expiry stays unset for the user to choose.

**Leftovers.** `POST /meals/{id}/cook` with `save_leftovers=true` adds an inventory
row `leftover <title>` (category/source `leftover`, fridge, unknown amount, expiry from
`services/expiry.py`) inside the same idempotent cook action. Ingredient identity is
whole-key, so a leftover never counts as stock for its own ingredients.

**Plans.** `MealPlan.servings` and `MealPlan.start_date` are optional per-plan overrides
chosen at creation; `plan_jobs.fill_plan` and `swap_slot` pass the plan's servings to
`suggest_meals`, and the UI derives each slot's date as `start_date + slot_index`.

**Units — `backend/app/services/units.py`.** US customary, a fixed enum. `normalize_unit`
maps free-text to the canonical set; metric units normalize to `"unknown"` rather than
being relabeled (relabeling would lie about the amount). `try_subtract` does best-effort
inventory decrement when a meal is marked cooked. **The `UNITS` array in
`frontend/src/api/client.js` must stay in sync with this enum.** Likewise the
shelf-life table in `frontend/src/utils/expiry.js` mirrors `services/expiry.py` so the
manual-add form can prefill the same estimate the photo flow gets server-side.

**Prompts** are markdown files in `backend/app/prompts/`, loaded by
`services/prompts.py` — edit those rather than embedding prompt text in code.

**Frontend.** React Router; all API calls go through the single wrapper in
`src/api/client.js`, which attaches `Authorization: Bearer` when `AuthProvider` has
installed a token getter and signs the user out on a 401. `src/auth/supabase.js` creates
the supabase-js client only when `VITE_SUPABASE_URL` + `VITE_SUPABASE_PUBLISHABLE_KEY`
were present at build time (`AUTH_ENABLED`); those are Docker build args in
`docker-compose.yml`, so changing them needs a rebuild. `App.jsx` gates in order:
session (cloud mode only → `pages/Login.jsx`) → onboarding → app; the onboarding status
query is `enabled` only once signed in so a 401 is never read as "not onboarded".
`AuthProvider` clears the React Query cache on sign-out / account switch. The dark theme
is driven entirely by CSS variables in `src/index.css`; the responsive nav is one
component (`Nav.jsx`, which shows the account email and a sign-out control in cloud
mode) that CSS renders as a desktop sidebar or a mobile bottom pill bar. `MealCard.jsx`
renders a cooking-method icon/chip, source link, and the "Order delivery"
button (gated on the weekly quota fetched by the page); the location field lives in
`PreferencesForm.jsx`.

## Conventions

- Runtime versions are pinned deliberately and move together: Python 3.14 (`backend/Dockerfile`
  + the CI matrix in `.github/workflows/ci.yml`) and Node 22 LTS (`frontend/Dockerfile`).
  Dependabot proposes framework majors as grouped PRs (react+react-dom, vite+@vitejs/*).
- Config is centralized in `backend/app/config.py` (pydantic-settings).
  `OPENROUTER_API_KEY` and `BRAVE_API_KEY` are required for full functionality; the
  Supabase settings are optional and switch on cloud mode; everything else has a
  sensible default. `SUPABASE_SECRET_KEY` is backend-only — never a `VITE_` var or a
  Docker build arg.
- `design.pen` is a Pencil design file — open it with the Pencil tools, never as text.
  **Keep it in sync with the frontend:** whenever you change UI in `frontend/src`, make
  the matching update in `design.pen` (components and the affected screens) in the same
  change unless the user explicitly defers it.

**Reliability:** ingredient identity/quantity allocation is shared in `services/ingredients.py`;
plan shopping and imports share `remaining_plan_meals()` to exclude cooked and
ordered meals. Generated batches use a refreshable query cache, retaining order
and cooked cards while stock changes. Plain cooking water is always a staple;
specialty waters still require stock.
Cooking progress and the active-recipe reminder are scoped by user in browser
storage; the reminder fetches the owned recipe and validates its saved stamp.
Shopping-row editing uses the existing owned PATCH endpoint and preserves its
checked state and import source.
allergen aliases live in `services/allergens.py`. `ActionReceipt` deduplicates imports,
cooking requests, and plan submissions. `/api/plans` creates a durable queued job;
`services/plan_jobs.py` processes it in the single shipped Uvicorn process. Preserve
slot-level atomic commits and explicit resume after interruptions. Use the isolated
`docker-compose.test.yml` stack for PostgreSQL tests; migration tests wipe their DB.

## Optional MCP resource server

`app/mcp_server.py` uses the standalone `fastmcp` package, explicitly registering
five tools over stateless Streamable HTTP only when `MCP_ENABLED` is true. It does
not auto-export the REST API. Its lifespan is managed by the parent FastAPI app.
`MCP_MODE=remote` remains the default, requiring cloud mode and the OAuth checks
below; invalid remote configuration never falls back to local access.

The standalone local stack explicitly selects `MCP_MODE=local`, empty Supabase and
OAuth settings, and the exact resource `http://127.0.0.1:18080/mcp`. All local CLI
connections resolve to the existing single local kitchen with one shared local
client identity and both tool scopes. There is no auth provider or per-client
identity isolation. Every MCP `Origin` header is rejected; normal browser REST and
approval routes still work. Fixed Docker loopback bindings keep this no-login stack
on a trusted local host. Host-header/IP checks are defense in depth, not proof of
network isolation. Never tunnel, publicly proxy, rebind, or merge this stack into
remote/cloud deployment.

For remote mode, `mcp_auth.py` enforces a separate issuer, exact resource audience,
short-lived RFC 9068 access JWTs and an explicit `(subject, client_id)` allowlist in
`MCP_GRANTS` mapped to existing app users. There is no grants table or automatic
provisioning; grant changes/revocation require all backend replicas to reload
configuration. Ordinary cloud app sessions remain Supabase-authenticated and
cannot be substituted with delegated MCP credentials.

`services/mcp_tools.py` provides bounded, scoped reads and persisted exact-delta
shopping approvals; `routers/mcp_approvals.py` and `McpApprovalPage.jsx` provide the
first-party human review flow. No MCP tool can approve. Preview, explicit approval,
import, stale-state checks, and same-ID replay apply in both modes. In no-login local
mode this is an accident guard: another local program can call the REST API, so it
is not a security boundary against that program. Remote preview/import require
`fridge:shopping` in both provider token and app grant. See `docs/mcp.md` for local
quickstart, full remote setup, locking, replay, revocation and deployment validation.

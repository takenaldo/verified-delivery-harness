# Design — Verified Delivery Harness

## 1. System Goal & Boundaries

`verified-delivery-harness` builds, verifies, deploys, and serves client automation apps from discovered MCP tool catalogs without modifying client systems manually. Product repositories contain generated output bundles; this repository contains the orchestration, routing, verification, and serving harness.

## 2. Harness Identity, Product Repositories & Issue Tracking

- **Harness identity / git author / bot account:** `TBD — add exact GitHub username/app identity and token env var name`
- **Product repository creation module:** `TBD — cite exact file and function that initializes product repos`
- **Issue / ticket creation module:** `TBD — cite exact file and function that creates issues under harness identity`
- **Generated product bundle contents observed in `AppSynthesizer` output:** `src/app.py`, `src/__init__.py`, `pyproject.toml`, `Makefile`, `README.md`, `CHANGELOG.md`, `.env.example`, `.editorconfig`, `.gitignore`, `.gitattributes`.
- **Example generated product IDs observed:**
  - Live SimHours ledger: `prod-larkspur-pantry-85671243`, `prod-check-client-name-22d0e9ed`
  - Local mock repro: `prod-larkspur-pantry-7160c1a8`, `prod-larkspur-pantry-49b47da0`, `prod-larkspur-pantry-8109ec2f`, `prod-larkspur-pantry-1ce448fe`

## 3. Pipeline Stages & Stage Routing

`DeliveryOrchestrator._run_order_pipeline` (`src/delivery_harness/orchestrator.py:481`) executes a 5-stage pipeline (`[1/5 DISCOVER]` through `[5/5 ...]`), persisted to `data/ledger.db` (`stage_runs`):

| Stage             | Module                                                                              | Key Responsibility                                                                                                                                        |
| :---------------- | :---------------------------------------------------------------------------------- | :-------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1. Discover       | `src/delivery_harness/discovery/engine.py`                                          | Connects to target MCP endpoint, calls `_select_doc_tools`, builds client mold via `discover_and_build_mold`.                                             |
| 2. Plan           | `src/delivery_harness/discovery/engine.py` (`TBD: verify planner module`)           | Produces spec/plan (`PLAN_MAX_TOKENS = 8192` noted at line 78; increase to `32768` for reasoning-heavy models that omit OpenRouter's `reasoning` toggle). |
| 3. Implement      | `src/delivery_harness/builder/synthesizer.py`                                       | `AppSynthesizer` synthesizes product code bundle (`src/app.py` and scaffolding).                                                                          |
| 4. Verify & Gate  | `src/delivery_harness/examiner/holdout.py` + `src/delivery_harness/orchestrator.py` | Runs holdout cases inside `InMemorySandboxTransport`, checks Z3 verification and mutation score, retries up to 3 attempts on gate failure.                |
| 5. Deploy & Serve | `src/delivery_harness/orchestrator.py` (`FrontDoorServer`)                          | `TBD: cite exact deploy/activation/rollback functions` — serves live requests, logs `delivery_events`, and tracks `served_by_version`.                    |

### LLM Routing (`src/delivery_harness/routing/router.py`)

- Stage-to-model assignments are loaded via `HarnessSettings.from_env()` (`src/delivery_harness/config.py`) into `model_discovery`, `model_planner`, `model_builder`, and `model_examiner` (plus `MODEL_RUNTIME_EXTRACTOR`).
- `_chat_completion_sync` (`router.py:150`) sends raw `POST` requests using `urllib.request.urlopen(req, timeout=180.0)`. Because it does not use the OpenAI SDK, endpoint URLs **must** include the full `/v1/chat/completions` path with no trailing slash (a bare `/v1` causes HTTP 404; `/v1/models` causes HTTP 405).
- OpenRouter-specific `payload["reasoning"]` options are gated behind `"openrouter.ai" in url.lower()`.
- `router.py:372-387` retries HTTP 400 errors once with compatibility defaults (handles gateways rejecting optional/token params). Note: server-side `DEGRADED function cannot be invoked` 400 errors are not recoverable by parameter fallback.
- Fallback behavior: when no fallback endpoint/model is configured, errors in `complete()` re-raise and mark the stage failed in `stage_runs`.

## 4. Where Checks Live & Release Gate

**Repository location of checks:** **This repository (`verified-delivery-harness`)** — `TBD: confirm whether any external checks repository exists; if so, name it here`.

- **Holdout verification & assertions:** `src/delivery_harness/examiner/holdout.py` (executes generated holdout cases against `InMemorySandboxTransport` in `src/delivery_harness/orchestrator.py`).
- **Formal check / Z3 & mutation scoring:** `TBD — cite exact file path(s) and gate thresholds (observed log format: holdout cases X/Y, Z3=True, mutation=0.00)`.
- **Local end-to-end repro suite:** `test_larkspur_repro.py` — 23-service Larkspur Pantry mock MCP catalog (`LARKSPUR_TOOLS`), isolated temp storage, 0 SimHours attempts; flags `--live-synth`, `--live-full`, `--with-change`, `--timeout`.
- **LLM preflight check:** `test_simhours_preflight.py --check-llm`.
- **Environment safety check:** `test_larkspur_repro.py` (`chk_env`) checks configured stage models against known degraded model IDs and verifies `DEBUG` cache flags (`dev_harness_reuse_cached_mold`, `dev_implement_stage`) are disabled.

## 5. Deployment, Serving Traffic & Version Switching

- **Front-door & Orchestrator:** `FrontDoorServer` and `DeliveryOrchestrator` initialized by `relay_bridge.py`.
- **Version tracking:** `delivery_events.served_by_version` records which version served each event (observed `v0` on `check-kind` probes when no product version was deployed yet).
- **Idempotency tracking:** `idempotent_deliveries` table in `data/ledger.db` (0 rows observed in the latest snapshot).
- **Version promotion / rollback / traffic switch implementation:** `TBD — cite exact function names, CLI/API triggers, and blue-green/atomic swap logic`.

## 6. SimHours Relay Integration

- `relay_bridge.py` connects to `simhours.10academy.org/api/mcp/relay`.
- Discovered relay tools: `endpoint_inbox_next`, `endpoint_reply`, `endpoint_inbox_ack`, `run_webhook_send`.
- Polls `endpoint_inbox_next` with `wait_s=20` and emits periodic heartbeats (`polling active | orders=none` when idle).

## 7. Data Stores & Artifact Directories

- `data/ledger.db` (SQLite): tables `stage_runs`, `delivery_events`, `idempotent_deliveries`, `sqlite_sequence`.
- `conversations/`: `TBD — document exact filename pattern for discovery transcripts and saved molds`.
- `ledger/`: `TBD — document exported JSON/JSONL/SQLite snapshot synced with data/ledger.db`.
- `deliveries/`: `TBD — document exported delivery receipts synced with delivery_events`.

## 8. Key Operational Lessons & Open Issues

- **Read-only vs. mutating tool accounting in sandbox:** `audit_log_event` is marked `readOnlyHint: false` and asserted in `actions` by some holdout cases (e.g., `LC-005`). Redirecting `audit_log*` out of `state["actions"]` breaks those assertions.
- **Event payload extraction & entity IDs:** Synthesized handlers should read event fields from `params["payload"]` (not the outer JSON-RPC envelope) and parse explicit entity ID tokens from ticket `subject`/`message` text or call `*_list*` before rejecting a missing ID.
- **Examiner date/assertion noise observed locally:** Local runs produced occasional contradictory holdout expectations (e.g., `holdout-005` expecting a skip 5 days before cutoff to be blocked; `holdout-004` asserting `actions len_eq 1` on a rejected refund with no refund action).
- **Provider quota & model health:** OpenRouter free-tier quota (`HTTP 429`) blocked both observed live `larkspur-order-1` runs (`stage_runs` IDs 3 and 6). Direct NVIDIA migration requires `/v1/chat/completions`, no `:free` suffix, and a healthy non-degraded chat model.
- **Dotenv override safety:** `test_larkspur_repro.py`'s original `_load_dotenv()` used `os.environ.setdefault`, which lets stale shell variables override `.env`. Prefer strict override loading (`override=True`) in local runners or explicit `unset` before `source .env`.

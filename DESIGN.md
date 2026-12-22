# Design — Verified Delivery Harness

## 1. System Goal & Boundaries

`verified-delivery-harness` builds, verifies, deploys, and serves client automation apps from discovered MCP tool catalogs without modifying client systems manually. Product repositories contain generated output bundles; this repository contains the orchestration, routing, verification, and serving harness.

## 2. Harness Identity, Product Repositories & Issue Tracking

- **Harness identity / git author / bot account:** `verified-delivery-harness[bot]` (GitHub App, RS256 JWT), managed by `ProductRepoManager` in `src/delivery_harness/repo_manager/manager.py` (`__init__` loads the PEM, `_build_app_jwt`, `_resolve_bot_identity`).
- **Product repository creation module:** `ProductRepoManager.ensure_repo(product_id)` in `src/delivery_harness/repo_manager/manager.py` (local `repo_dir(product_id)` under `HARNESS_REPOS_DIR`; remote GitHub via `_ensure_remote_github_repo` / `_push_to_github` when GitHub App credentials are configured).
- **Issue / ticket creation module:** `ProductRepoManager.create_issue(product_id, title, body)` and `close_issue(product_id, issue_id, commit_sha)` in `src/delivery_harness/repo_manager/manager.py`.
- **Generated product bundle contents observed in `AppSynthesizer` output:** `src/app.py`, `src/__init__.py`, `pyproject.toml`, `Makefile`, `README.md`, `CHANGELOG.md`, `.env.example`, `.editorconfig`, `.gitignore`, `.gitattributes`.
- **Example generated product IDs observed:**
  - Live SimHours ledger: `prod-larkspur-pantry-85671243`, `prod-check-client-name-22d0e9ed`
  - Local mock repro: `prod-larkspur-pantry-7160c1a8`, `prod-larkspur-pantry-49b47da0`, `prod-larkspur-pantry-8109ec2f`, `prod-larkspur-pantry-1ce448fe`

## 3. Pipeline Stages & Stage Routing

`DeliveryOrchestrator._run_order_pipeline` (`src/delivery_harness/orchestrator.py:481`) executes a 5-stage pipeline (`[1/5 DISCOVER]` through `[5/5 ...]`), persisted to `data/ledger.db` (`stage_runs`):

| Stage             | Module                                                                              | Key Responsibility                                                                                                                                        |
| :---------------- | :---------------------------------------------------------------------------------- | :-------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1. Discover       | `src/delivery_harness/discovery/engine.py`                                          | Connects to target MCP endpoint, calls `_select_doc_tools`, builds client mold via `discover_and_build_mold`.                                             |
| 2. Plan           | `src/delivery_harness/discovery/engine.py`                                          | Produces spec/plan (`DISCOVER_MAX_TOKENS` and `PLAN_MAX_TOKENS` are `32768` in `discovery/engine.py`).                                                    |
| 3. Implement      | `src/delivery_harness/builder/synthesizer.py`                                       | `AppSynthesizer` synthesizes product code bundle (`src/app.py` and scaffolding); parses explicit entity ID tokens and resolves missing entity IDs.            |
| 4. Verify & Gate  | `src/delivery_harness/examiner/holdout.py` + `src/delivery_harness/orchestrator.py` | Runs holdout cases inside `InMemorySandboxTransport`, checks Z3 verification and mutation score, retries up to 3 attempts on gate failure.                |
| 5. Deploy & Serve | `src/delivery_harness/runtime/blue_green.py` + `src/delivery_harness/front_door/server.py` | `BlueGreenRuntimeManager.deploy_and_promote` / `acquire_active_slot`; `FrontDoorServer` serves live requests, logs `delivery_events`, tracks `served_by_version`. |

### LLM Routing (`src/delivery_harness/routing/router.py`)

- Stage-to-model assignments are loaded via `HarnessSettings.from_env()` (`src/delivery_harness/config.py`) into `model_discovery`, `model_planner`, `model_builder`, `model_examiner` (plus `MODEL_RUNTIME_EXTRACTOR`).
- `_chat_completion_sync` (`router.py`) sends raw `POST` requests using `urllib.request.urlopen(req, timeout=180.0)`. Because it does not use the OpenAI SDK, endpoint URLs **must** include the full `/v1/chat/completions` path (router normalizes bare `/v1` base URLs to `.../v1/chat/completions` via `_normalize_chat_url`; a bare `/v1` causes HTTP 404, `/v1/models` causes HTTP 405).
- OpenRouter-specific `payload["reasoning"]` options are gated behind `"openrouter.ai" in url.lower()`.
- Retry behavior:
  - HTTP 400/422 rejected-parameter errors are retried once with compatibility defaults (drops `response_format`/`reasoning`, caps `max_tokens` at 16384).
  - HTTP 400 with `DEGRADED` in the body is **not** retried with compatibility defaults against the same broken model.
  - On HTTP 429 (after retry exhaustion), DEGRADED HTTP 400, or HTTP 404, if `FALLBACK_LLM_MODEL` is configured, one immediate retry is attempted against the fallback model/endpoint (base URL and API key default to the primary values).
- When no fallback endpoint/model is configured, errors in `complete()` re-raise and mark the stage failed in `stage_runs`.

## 4. Factory Contract v1 Interface

The harness exposes **Factory Contract v1** over `FrontDoorServer` (`src/delivery_harness/front_door/server.py`), served via MCP Streamable HTTP (`/mcp`) and REST (`/tools/{name}`). Startup command:

```bash
PYTHONPATH=src python3 -m delivery_harness.cli serve --host 0.0.0.0 --port 8080
```

Contract tools (exact fields from `MCP_TOOLS_SCHEMA`, `server.py:27`):

| Tool | Required fields | Optional fields | Behavior |
| :--- | :--- | :--- | :--- |
| `describe` | (none) | (none) | Returns harness capabilities, contract version, harnesses, and models (`contract_version: "1"`). |
| `submit_order` | `order_id`, `run_id`, `kind`, `client_name`, `request_text`, `world`, `virtual_now` | `product_id`, `model_gateway` | Submits a `new_product` or `change` order; orchestrates discover → plan → implement → verify → deploy. Idempotent on `order_id` (`submit_order` in `orchestrator.py`). |
| `order_status` | `order_id` | (none) | Returns discovery/build/test/deployment status of an order. |
| `deliver` | `product_id`, `request_id`, `kind`, `virtual_now`, `payload` | (none) | Delivers a live event to a live product; idempotent deliveries tracked in `idempotent_deliveries` (`TrafficChannel.deliver`, `traffic/channel.py`). |

Idempotency rules: `submit_order` is idempotent on `order_id`; repeated `deliver` calls with the same `request_id` are detected as duplicates and not re-executed (`idempotent_deliveries` remains 0 rows in the latest ledger snapshot because all observed events were deferred/check-kind).

## 5. Where Checks Live & Release Gate

**Repository location of checks:** **This repository (`verified-delivery-harness`)** — all checks live here; no external checks repository.

- **Holdout verification & assertions:** `src/delivery_harness/examiner/holdout.py` (`IsolatedExaminer`, Z3 + mutation audit) executes generated holdout cases against `InMemorySandboxTransport` in `src/delivery_harness/orchestrator.py`.
- **Formal check / Z3 & mutation scoring:** `src/delivery_harness/examiner/holdout.py` (observed log format: holdout cases X/Y, Z3=True, mutation=0.00); release decision by `ReleaseGate` (`src/delivery_harness/gate/verifier.py`, `pass_k=2`, up to `pass_k` verification trials).
- **Guardrails:** `GuardrailEngine` (`src/delivery_harness/guardrails/engine.py`, `assert_test_mode`, `check_run_allowed`, `trigger_kill_switch`, `verify_money_invariant`).
- **Test suites:** `tests/test_general_harness.py`, `tests/test_simhours_contract.py`, `tests/test_simhours_preflight.py`, `test_larkspur_repro.py`.
- **Local end-to-end repro suite:** `test_larkspur_repro.py` — 23-service Larkspur Pantry mock MCP catalog (`LARKSPUR_TOOLS`), isolated temp storage, 0 SimHours attempts; flags `--live-synth`, `--live-full`, `--with-change`, `--timeout`.
- **LLM preflight check:** `test_simhours_preflight.py --check-llm`.
- **Environment safety check:** `test_larkspur_repro.py` (`chk_env`) checks configured stage models against known degraded model IDs and verifies `DEBUG` cache flags (`dev_harness_reuse_cached_mold`, `dev_implement_stage`) are disabled.

## 6. Deployment, Serving Traffic & Version Switching

- **Front-door & Orchestrator:** `FrontDoorServer` and `DeliveryOrchestrator` initialized by `relay_bridge.py`.
- **Blue-green deployment:** `BlueGreenRuntimeManager` (`src/delivery_harness/runtime/blue_green.py`): `deploy_and_promote(product_id, ...)` builds/health-checks and promotes a slot; `acquire_active_slot(product_id)` returns the active `DeployedSlot`; `invoke_slot`, `release_slot`, `shutdown_all`; `PolyglotProcessRunner` (`src/delivery_harness/runtime/polyglot_runner.py`, `stdio_jsonrpc_v1`) runs synthesized product apps.
- **Traffic serving:** `TrafficChannel` (`src/delivery_harness/traffic/channel.py`) persists deliveries, skips caching `v0` deferred misses, tracks `served_by_version`.
- **Version tracking:** `delivery_events.served_by_version` records which version served each event (observed `v0` on `check-kind` probes when no product version was deployed yet).
- **Idempotency tracking:** `idempotent_deliveries` table in `data/ledger.db` (0 rows observed in the latest snapshot).

## 7. SimHours Relay Integration

- `relay_bridge.py` connects to `simhours.10academy.org/api/mcp/relay` (`KeepAliveRelayClient`).
- Discovered relay tools: `endpoint_inbox_next`, `endpoint_reply`, `endpoint_inbox_ack`, `run_webhook_send`.
- Polls `endpoint_inbox_next` with `wait_s=20` and emits periodic heartbeats (`polling active | orders=none` when idle).

## 8. Data Stores & Artifact Directories

- `data/ledger.db` (SQLite, gitignored, not committed): tables `stage_runs`, `delivery_events`, `idempotent_deliveries`, `sqlite_sequence`.
- `ledger/`: committed secret-redacted evidence snapshot exported from `data/ledger.db` — `stage_runs.json` (11 rows), `delivery_events.json` (8 rows), `idempotent_deliveries.json` (0 rows). Generated with `scripts/export_evidence.py`.
- `deliveries/`: committed redacted delivery receipts — `deliveries/summary.json` (summary/receipt matching `delivery_events` plus the local E2E preflight run).
- `conversations/`: committed discovery transcripts + saved molds — `conversations/sample_mold.json` (redacted discovery transcript + mold, from `test_files/mold.spec.json`).

## 9. Key Operational Lessons & Open Issues

- **Read-only vs. mutating tool accounting in sandbox:** `audit_log_event` is marked `readOnlyHint: false` and asserted in `actions` by some holdout cases (e.g., `LC-005`). Redirecting `audit_log*` out of `state["actions"]` breaks those assertions (already handled in `InMemorySandboxTransport`).
- **Event payload extraction & entity IDs:** Synthesized handlers read event fields from `params["payload"]` (not the outer JSON-RPC envelope) and parse explicit entity ID tokens from ticket `subject`/`message` text or call `*_list*` before rejecting a missing ID (already in `synthesizer.py`).
- **Examiner date/assertion noise observed locally:** Local runs produced occasional contradictory holdout expectations (e.g., `holdout-005` expecting a skip 5 days before cutoff to be blocked; `holdout-004` asserting `actions len_eq 1` on a rejected refund with no refund action). Not patched; documented under Known Gaps in `CLAIMS.md`.
- **Provider quota & model health:** OpenRouter free-tier quota (`HTTP 429`) blocked observed live `larkspur-order-1` runs (`stage_runs` IDs 3, 6, 9). Direct NVIDIA integration requires `/v1/chat/completions`, no `:free` suffix, and a healthy non-degraded chat model. Only `nvidia/nemotron-3.5-super-vl-120b-a12b` returned OK 200 during live probing; `z-ai/glm-5.3-flash`, `nvidia/nemotron-3.5-bolt-e4b`, and `moonshotai/kimi-k3.1-pro` timed out (>60s). No second healthy model confirmed yet, so `FALLBACK_LLM_MODEL` is intentionally unset.
- **Dotenv override safety:** `.env` loaders (`config.py`, `relay_bridge.py`, `test_larkspur_repro.py`, `tests/test_simhours_preflight.py`) now strip leading `export ` and override stale shell variables by default (`override=True`).

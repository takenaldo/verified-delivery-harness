# Verified Delivery Harness (Factory Contract v1)

A **domain-agnostic Verified Delivery Harness** in Python 3.10+ that turns _any_ client request into a synthesized, verified, versioned, and live-served application—with zero mandatory external runtime dependencies.

Whether the caller is Sim Hours, a chat surface, a CLI tool, or an automated webhook, any client can submit a `new_product` or `change` order to the Front Door, have the harness interview stakeholders, compile a versioned **Mold**, synthesize standalone Python application code (`src/app.py`), verify it against an **isolated Holdout Gate** (with build–test–repair retries, Z3 invariant proofs, and mutation testing), deploy it via **Blue-Green zero-downtime swaps**, and serve live traffic idempotently.

## Quick Start

```bash

# 1. Start the Factory Contract v1 Front Door HTTP/MCP server
PYTHONPATH=src python3 -m delivery_harness.cli serve --host 0.0.0.0 --port 8080
```

Automated delivery harness that discovers client systems over MCP, plans and synthesizes product bundles, runs verification checks and release gates, and serves versioned deployments over a front-door and SimHours relay bridge.

> Note: This repository contains the **harness** itself (not hand-written client app code). Generated product code is created under separate product repositories/outputs (e.g., the synthesized `src/app.py` bundle plus `pyproject.toml`, `Makefile`, `README.md` scaffolding produced by `AppSynthesizer`).

## Architecture Overview

1. **Discover (`src/delivery_harness/discovery/engine.py`)** — Inspects the target MCP world, selects documentation tools (`_select_doc_tools`), and builds the structured client mold (`discover_and_build_mold`).
2. **Plan & Synthesize (`src/delivery_harness/builder/synthesizer.py`)** — Compiles rules and policy parameters into a runnable product bundle (`src/app.py` plus repository scaffolding via `AppSynthesizer`).
3. **Verify & Gate (`src/delivery_harness/examiner/holdout.py`)** — Generates/runs holdout verification cases against `InMemorySandboxTransport`, checks Z3 verification and mutation scoring, and enforces the release gate (`ReleaseGate` in `src/delivery_harness/gate/verifier.py`, `pass_k=2`).
4. **Deploy, Serve & Version Switch (`src/delivery_harness/orchestrator.py`, `src/delivery_harness/runtime/blue_green.py`)** — `DeliveryOrchestrator` coordinates the pipeline and records runs in `data/ledger.db`; `BlueGreenRuntimeManager.deploy_and_promote` / `acquire_active_slot` (`src/delivery_harness/runtime/blue_green.py`) drive blue-green swaps; `FrontDoorServer` (`src/delivery_harness/front_door/server.py`) serves live traffic and tracks `served_by_version`.
5. **External Relay (`relay_bridge.py`)** — Connects to `simhours.10academy.org/api/mcp/relay` and long-polls `endpoint_inbox_next` (`wait_s=20`) using tools `endpoint_inbox_next`, `endpoint_reply`, `endpoint_inbox_ack`, and `run_webhook_send`.
6. **Identity & Repos (`src/delivery_harness/repo_manager/manager.py`)** — `ProductRepoManager` (GitHub App RS256 JWT, `verified-delivery-harness[bot]`, `ensure_repo`, `create_issue`, `close_issue`, `write_and_commit`).

## Repository Layout

```text
verified-delivery-harness/
├── README.md
├── DESIGN.md
├── RELEASES.md
├── RESULTS.md
├── CLAIMS.md
├── relay_bridge.py
├── test_simhours_preflight.py
├── test_larkspur_repro.py
├── new_product.sh
├── preflight_simhours_v2.sh
├── pyproject.toml
├── .env.example                     # local-only config template (do not commit real keys)
├── .gitignore
├── scripts/
│   ├── __init__.py
│   ├── demo_multi_client.py
│   ├── mock_world_server.py
│   └── export_evidence.py           # generates ledger/, deliveries/, conversations/ snapshots
├── src/
│   └── delivery_harness/
│       ├── __init__.py
│       ├── cli.py
│       ├── config.py                # HarnessSettings.from_env(), dotenv loading (override=True)
│       ├── models.py
│       ├── orchestrator.py
│       ├── routing/
│       │   ├── __init__.py
│       │   └── router.py            # ModelRouter, URL normalization, DEGRADED/429 fallback
│       ├── discovery/
│       │   ├── __init__.py
│       │   └── engine.py
│       ├── builder/
│       │   ├── __init__.py
│       │   └── synthesizer.py
│       ├── examiner/
│       │   ├── __init__.py
│       │   └── holdout.py           # IsolatedExaminer (Z3 + mutation audit)
│       ├── front_door/
│       │   ├── __init__.py
│       │   ├── auth.py
│       │   └── server.py            # FrontDoorServer, MCP_TOOLS_SCHEMA (describe/submit_order/order_status/deliver)
│       ├── gate/
│       │   ├── __init__.py
│       │   └── verifier.py          # ReleaseGate (pass_k=2)
│       ├── guardrails/
│       │   ├── __init__.py
│       │   └── engine.py            # GuardrailEngine
│       ├── ledger/
│       │   ├── __init__.py
│       │   └── store.py
│       ├── repo_manager/
│       │   ├── __init__.py
│       │   └── manager.py           # ProductRepoManager
│       ├── runtime/
│       │   ├── __init__.py
│       │   ├── blue_green.py        # BlueGreenRuntimeManager (deploy_and_promote, acquire_active_slot)
│       │   └── polyglot_runner.py   # PolyglotProcessRunner (stdio_jsonrpc_v1)
│       ├── traffic/
│       │   ├── __init__.py
│       │   └── channel.py           # TrafficChannel (idempotent deliver)
│       ├── watching/
│       │   ├── __init__.py
│       │   └── watcher.py
│       └── world/
│           ├── __init__.py
│           └── client.py
├── tests/
│   ├── __init__.py
│   ├── test_general_harness.py      # domain-agnostic synthesis, flexible auth, blue-green swaps
│   ├── test_simhours_contract.py
│   ├── test_simhours_preflight.py   # offline env/component/E2E checks (--fast), --check-llm
│   ├── test_orders.sh
│   ├── test_preflight_example.sh
│   └── test_larkspur_repro.py       # (moved to repo root; identical copy removed)
├── test_larkspur_repro.py           # 23-service Larkspur Pantry mock MCP E2E suite (0 SimHours attempts)
├── test_files/
│   ├── mold.spec.json               # sample mold + discovery transcript
│   └── implement_result.json
├── ledger/                          # committed evidence snapshot from data/ledger.db
│   ├── stage_runs.json              # all 11 stage_runs rows
│   ├── delivery_events.json         # all 8 delivery_events rows
│   └── idempotent_deliveries.json   # 0 rows
├── deliveries/                      # committed delivery receipts
│   └── summary.json                 # redacted summary/receipt matching delivery_events + local E2E run
├── conversations/                   # committed discovery transcripts + molds
│   └── sample_mold.json             # redacted discovery transcript + mold (Halden Trail)
└── data/ledger.db                   # Runtime SQLite ledger (stage_runs, delivery_events, idempotent_deliveries) — gitignored, not committed
```

## Environment Setup

Configure `.env` before running preflights or starting the relay bridge. Do **not** commit real API keys or tokens. `.env`, `*.pem`, `data/`, and `last_model_response*.json` are gitignored.

- **Endpoint URL:** Use the full chat-completions URL with no trailing slash:
  - NVIDIA direct: `https://integrate.api.nvidia.com/v1/chat/completions`
  - OpenRouter: `https://openrouter.ai/api/v1/chat/completions`
- **Model slugs:** On NVIDIA direct, use exact chat model IDs **without** the OpenRouter-only `:free` suffix.
  - Current stage variables: `MODEL_DISCOVERY`, `MODEL_PLANNER`, `MODEL_BUILDER`, `MODEL_EXAMINER`, `MODEL_RUNTIME_EXTRACTOR`.
  - Optional fallback: `FALLBACK_LLM_BASE_URL`, `FALLBACK_LLM_API_KEY`, `FALLBACK_LLM_MODEL` (used once on HTTP 429 / DEGRADED 400 / 404; defaults to primary base URL/key).
- **Avoid stale shell overrides:** `.env` values now override stale shell exports (`override=True`); alternatively `unset MODEL_*` before `source .env`.

```bash
unset MODEL_DISCOVERY MODEL_PLANNER MODEL_BUILDER MODEL_EXAMINER MODEL_RUNTIME_EXTRACTOR
set -a; source .env; set +a
```

## Quickstart Commands

```bash
# 1. Verify LLM endpoint connectivity
PYTHONPATH=src python3 test_simhours_preflight.py --check-llm

# 2. Run local 23-service Larkspur mock E2E suite (isolated temp storage, 0 SimHours attempts)
PYTHONPATH=src python3 test_larkspur_repro.py --live-full
PYTHONPATH=src python3 test_larkspur_repro.py --live-full --with-change

# 3. Run offline preflight checks (env, components, E2E pipeline)
PYTHONPATH=src python3 tests/test_simhours_preflight.py --fast

# 4. Run unit test suite
PYTHONPATH=src python3 -m unittest tests/test_general_harness.py

# 5. Start the SimHours relay bridge
python3 relay_bridge.py
```

## Documentation Index

- **[DESIGN.md](DESIGN.md)** — Component design, routing, checks & release gate, identity & repo creation, deployment/version switching, Factory Contract v1 interface, and known caveats.
- **[RELEASES.md](RELEASES.md)** — Observed live SimHours orders and local repro runs with explicit pass/fail status.
- **[RESULTS.md](RESULTS.md)** — Aggregated metrics reconciled with `data/ledger.db` and `test_larkspur_repro.py` outputs.
- **[CLAIMS.md](CLAIMS.md)** — Evidence-backed claims mapped directly to repository files and artifacts (Verified Capabilities + Known Gaps & Explicit Limits).

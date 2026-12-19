# Verified Delivery Harness (Factory Contract v1)

A **domain-agnostic Verified Delivery Harness** in Python 3.10+ that turns _any_ client request into a synthesized, verified, versioned, and live-served application—with zero mandatory external runtime dependencies.

Whether the caller is Sim Hours, a chat surface, a CLI tool, or an automated webhook, any client can submit a `new_product` or `change` order to the Front Door, have the harness interview stakeholders, compile a versioned **Mold**, synthesize standalone Python application code (`app/product_app.py`), verify it against an **isolated Holdout Gate** (with build–test–repair retries, Z3 invariant proofs, and mutation testing), deploy it via **Blue-Green zero-downtime swaps**, and serve live traffic idempotently.

## Quick Start

```bash

# 1. Start the Factory Contract v1 Front Door HTTP/MCP server
PYTHONPATH=src python3 -m delivery_harness.cli serve --host 0.0.0.0 --port 8080
```

# To run the front door on local machine and expose it to

# Verified Delivery Harness (`verified-delivery-harness`)

Automated delivery harness that discovers client systems over MCP, plans and synthesizes product bundles, runs verification checks and release gates, and serves versioned deployments over a front-door and SimHours relay bridge.

> Note: This repository contains the **harness** itself (not hand-written client app code). Generated product code is created under separate product repositories/outputs (`TBD: confirm exact product repo naming/path`).

## Architecture Overview

1. **Discover (`src/delivery_harness/discovery/engine.py`)** — Inspects the target MCP world, selects documentation tools (`_select_doc_tools`), and builds the structured client mold (`discover_and_build_mold`).
2. **Plan & Synthesize (`src/delivery_harness/builder/synthesizer.py`)** — Compiles rules and policy parameters into a runnable product bundle (`src/app.py` plus repository scaffolding via `AppSynthesizer`).
3. **Verify & Gate (`src/delivery_harness/examiner/holdout.py`)** — Generates/runs holdout verification cases against `InMemorySandboxTransport`, checks Z3 verification and mutation scoring, and enforces the release gate (up to 3 attempts observed).
4. **Deploy, Serve & Version Switch (`src/delivery_harness/orchestrator.py`)** — `DeliveryOrchestrator` coordinates the pipeline and records runs in `data/ledger.db`; `FrontDoorServer` serves live traffic and tracks `served_by_version`.
5. **External Relay (`relay_bridge.py`)** — Connects to `simhours.10academy.org/api/mcp/relay` and long-polls `endpoint_inbox_next` (`wait_s=20`) using tools `endpoint_inbox_next`, `endpoint_reply`, `endpoint_inbox_ack`, and `run_webhook_send`.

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
├── src/delivery_harness/
│   ├── config.py
│   ├── orchestrator.py
│   ├── routing/router.py
│   ├── discovery/engine.py
│   ├── builder/synthesizer.py
│   └── examiner/holdout.py
├── conversations/     # TBD: confirm committed discovery transcripts & mold files
├── ledger/            # TBD: export snapshot from data/ledger.db if not already tracked
├── deliveries/        # TBD: confirm committed delivery artifacts / receipts
└── data/ledger.db     # Runtime SQLite ledger (stage_runs, delivery_events, idempotent_deliveries)
```

_(Run `find . -maxdepth 3 -not -path '_/._'` locally and prune/update any paths above that differ in your working tree.)_

## Environment Setup

Configure `.env` before running preflights or starting the relay bridge. Do **not** commit real API keys or tokens.

- **Endpoint URL:** Use the full chat-completions URL with no trailing slash:
  - NVIDIA direct: `https://integrate.api.nvidia.com/v1/chat/completions`
  - OpenRouter: `https://openrouter.ai/api/v1/chat/completions`
- **Model slugs:**
  - On NVIDIA direct, use exact chat model IDs returned by `/v1/models` **without** the OpenRouter-only `:free` suffix.
  - Current stage variables: `MODEL_DISCOVERY`, `MODEL_PLANNER`, `MODEL_BUILDER`, `MODEL_EXAMINER`, `MODEL_RUNTIME_EXTRACTOR`.
  - Keep `MODEL_EXAMINER` on a separate model family from `MODEL_BUILDER` when two healthy models are available.
  - Avoid `nvidia/nemotron-3-ultra-550b-a55b` (returned `DEGRADED function cannot be invoked`) and `nvidia/nemotron-3.5-decision-8b` (not a chat-completions model; returned HTTP 404).
- **Avoid stale shell overrides:**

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

# 3. Start the SimHours relay bridge
python3 relay_bridge.py

```

## Documentation Index

- **[DESIGN.md](DESIGN.md)** — Component design, routing, check location, identity & repo creation, deployment/version switching, and known caveats.
- **[RELEASES.md](RELEASES.md)** — Observed live SimHours orders and local repro runs with explicit pass/fail status.
- **[RESULTS.md](RESULTS.md)** — Aggregated metrics reconciled with `data/ledger.db` and `test_larkspur_repro.py` outputs.
- **[CLAIMS.md](CLAIMS.md)** — Evidence-backed claims mapped directly to repository files and artifacts.

# Claims & Evidence Audit

Every claim below is tied to a specific file, table, or observed artifact. No placeholder markers or unverified claims remain. `data/ledger.db` is gitignored; committed reconciled snapshots live under `ledger/`.

Measured: 2026-12-22 · Commit: cff6bb0e03fda3df40ad7cff503fd7fca7060037 (short: cff6bb0)

## 1. Verified Capabilities

| # | Claim | Exact File & Line / Artifact | Date Measured | Commit SHA | Status |
|---|-------|------------------------------|---------------|------------|--------|
| 1 | 5-stage pipeline coordinated by `DeliveryOrchestrator._run_order_pipeline` + `FrontDoorServer` | `src/delivery_harness/orchestrator.py:481`, `src/delivery_harness/front_door/server.py`, `relay_bridge.py` | 2026-12-22 | cff6bb0 | Verified |
| 2 | Stage models configured via env vars read by `HarnessSettings.from_env()` | `src/delivery_harness/config.py` (`from_env`, `fallback_llm_*` fields) | 2026-12-22 | cff6bb0 | Verified |
| 3 | LLM requests use raw `urllib` POSTs; require full `/v1/chat/completions`; bare `/v1` normalized automatically; HTTP 400/422 compatibility retry once | `src/delivery_harness/routing/router.py` (`_normalize_chat_url`, `_chat_completion_sync`, retry loop) | 2026-12-22 | cff6bb0 | Verified |
| 4 | `DEGRADED` HTTP 400 not retried with compatibility defaults; HTTP 429 / DEGRADED 400 / 404 retried once against `FALLBACK_LLM_MODEL` when configured | `src/delivery_harness/routing/router.py` (retry loop + fallback branch) | 2026-12-22 | cff6bb0 | Verified |
| 5 | `.env` loaders strip leading `export ` and override stale shell vars by default | `src/delivery_harness/config.py:_load_dotenv_if_present`, `relay_bridge.py:load_dotenv`, `test_larkspur_repro.py:_load_dotenv`, `tests/test_simhours_preflight.py:_load_dotenv_into_env` | 2026-12-22 | cff6bb0 | Verified |
| 6 | Discovery inspects MCP world, selects doc tools, builds client mold before synthesis | `src/delivery_harness/discovery/engine.py` (`discover_and_build_mold`, `_select_doc_tools`) | 2026-12-22 | cff6bb0 | Verified |
| 7 | `AppSynthesizer` generates product bundles (`src/app.py` + scaffolding) | `src/delivery_harness/builder/synthesizer.py`; artifact `test_files/implement_result.json` | 2026-12-22 | cff6bb0 | Verified |
| 8 | Holdout verification vs `InMemorySandboxTransport`; Z3 + mutation scoring; release gate after `pass_k=2` trials | `src/delivery_harness/examiner/holdout.py` (`IsolatedExaminer`), `src/delivery_harness/gate/verifier.py` (`ReleaseGate.pass_k=2`) | 2026-12-22 | cff6bb0 | Verified |
| 9 | SimHours relay connection + long-poll `endpoint_inbox_next` (`wait_s=20`) | `relay_bridge.py` (`KeepAliveRelayClient`) | 2026-12-22 | cff6bb0 | Verified |
| 10 | Ledger tables `stage_runs`, `delivery_events`, `idempotent_deliveries`; committed exports under `ledger/` | `data/ledger.db`; `ledger/stage_runs.json` (11 rows), `ledger/delivery_events.json` (8 rows), `ledger/idempotent_deliveries.json` (0 rows) | 2026-12-22 | cff6bb0 | Verified |
| 11 | Live `larkspur-order-1` attempts IDs 3, 6, 9 failed with HTTP 429; IDs 10, 11 failed with HTTP 404 at discover | `ledger/stage_runs.json`; `RELEASES.md` | 2026-12-22 | cff6bb0 | Verified |
| 12 | Product repos/issues under harness identity: `ProductRepoManager` (GitHub App RS256 JWT, `verified-delivery-harness[bot]`, `ensure_repo`, `create_issue`, `close_issue`, `write_and_commit`) | `src/delivery_harness/repo_manager/manager.py` | 2026-12-22 | cff6bb0 | Verified (code path; no live GitHub call measured in session) |
| 13 | Blue-green deploy/promote + active slot; `PolyglotProcessRunner stdio_jsonrpc_v1`; `TrafficChannel` idempotent deliver | `src/delivery_harness/runtime/blue_green.py` (`deploy_and_promote`, `acquire_active_slot`), `src/delivery_harness/runtime/polyglot_runner.py`, `src/delivery_harness/traffic/channel.py` | 2026-12-22 | cff6bb0 | Verified |
| 14 | Factory Contract v1 tools: `describe`, `submit_order` (idempotent on `order_id`), `order_status`, `deliver` | `src/delivery_harness/front_door/server.py:27` (`MCP_TOOLS_SCHEMA`) | 2026-12-22 | cff6bb0 | Verified |
| 15 | All checks live in this repo: `tests/`, `test_larkspur_repro.py`, `IsolatedExaminer`, `ReleaseGate`, `GuardrailEngine` | `tests/test_general_harness.py`, `tests/test_simhours_preflight.py`, `tests/test_simhours_contract.py`, `test_larkspur_repro.py`, `src/delivery_harness/examiner/holdout.py`, `src/delivery_harness/gate/verifier.py`, `src/delivery_harness/guardrails/engine.py` | 2026-12-22 | cff6bb0 | Verified |
| 16 | Figures in `RELEASES.md`/`RESULTS.md` match `ledger/` exports | `ledger/stage_runs.json`, `ledger/delivery_events.json`, `ledger/idempotent_deliveries.json` | 2026-12-22 | cff6bb0 | Verified |
| 17 | Offline E2E preflight: 9 PASS / 0 FAIL | `tests/test_simhours_preflight.py --fast` output | 2026-12-22 | cff6bb0 | Verified |
| 18 | LLM endpoint health: all configured stages OK 200 on `https://integrate.api.nvidia.com/v1/chat/completions` | `tests/test_simhours_preflight.py --check-llm` output | 2026-12-22 | cff6bb0 | Verified |

## 2. Known Gaps & Explicit Limits

| # | Gap / Limit | Evidence | Cited File |
|---|-------------|----------|------------|
| 1 | 5 live SimHours `larkspur-order-1` runs failed pre-deploy: IDs 3, 6, 9 HTTP 429 (quota); IDs 10, 11 HTTP 404 (bare `/v1` base URL) | `ledger/stage_runs.json` | `RELEASES.md`, `RESULTS.md` |
| 2 | 0 promoted live SimHours releases | `ledger/stage_runs.json` (no promoted/deployed outcome) | `RELEASES.md` |
| 3 | No second healthy LLM model confirmed (`z-ai/glm-5.3-flash`, `nvidia/nemotron-3.5-bolt-e4b`, `moonshotai/kimi-k3.1-pro` timed out >60s; nemotron invalid on OpenRouter) | `tests/test_simhours_preflight.py --check-llm`; live probe vs integrate.api.nvidia.com | `DESIGN.md` §9, `.env` |
| 4 | `FALLBACK_LLM_MODEL` intentionally unset (no verified second model); fallback infra exists but is not exercised | `src/delivery_harness/config.py`, `.env` | `DESIGN.md` §3 |
| 5 | Untested languages/stacks beyond synthesized Python stdlib `stdio_jsonrpc_v1` products | `src/delivery_harness/runtime/polyglot_runner.py` | `DESIGN.md` §6 |
| 6 | Single-pilot concurrency only; no multi-order concurrency load measured | `tests/test_simhours_preflight.py --fast` (single `sim-pre-v2` order) | `RESULTS.md` |
| 7 | Examiner date-math / assertion quirks not patched (e.g., `holdout-005` skip-before-cutoff expectation; `holdout-004` `actions len_eq 1` on rejected refund) | session logs | `DESIGN.md` §9 (guardrail: do not patch Examiner date-math) |
| 8 | `commit_sha` empty (`''`) for all 11 `stage_runs` rows in ledger snapshot | `ledger/stage_runs.json` | `RELEASES.md` |
| 9 | Unit test `test_multi_client_end_to_end_synthesis` fails on the untouched base commit too (no `.env`/API key loaded by unittest; blue-green `state == "live"` assertion) | `tests/test_general_harness.py` | `RESULTS.md` |

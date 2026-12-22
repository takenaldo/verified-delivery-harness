# Results — Verified Delivery Harness (Factory Contract v1)

Aggregated metrics reconciled 100% against `ledger/stage_runs.json` (11 rows), `ledger/delivery_events.json` (8 rows), and `ledger/idempotent_deliveries.json` (0 rows), exported from `data/ledger.db`.

## Release Metrics (from `ledger/`)

| Metric | Value |
| :--- | :--- |
| `stage_runs` rows | 11 |
| `stage_runs` with failed outcome | 11 |
| `delivery_events` rows | 8 |
| `delivery_events` served_by_version = v0 | 8 |
| `delivery_events` status = deferred | 8 |
| `delivery_events` cost_usd = 0.0 | 8 |
| `delivery_events` duplicate_replay = 0 | 8 |
| `idempotent_deliveries` rows | 0 |
| Promoted live SimHours releases | 0 |

### `delivery_events` breakdown (all 8 rows)

- `kind`: `check-kind` (8 rows)
- `served_by_version`: `v0` (8 rows — no product version was deployed at probe time)
- `status`: `deferred` (8 rows)
- `tokens_used`: 0 (8 rows)
- `cost_usd`: 0.0 (8 rows)
- `duplicate_replay`: 0 (8 rows)

### `stage_runs` breakdown (all 11 rows)

| Group | Count | Details |
| :--- | :--- | :--- |
| `check-*` probe failures (IDs 1, 2, 4, 5, 7, 8) | 6 | `unknown url type: 'check-mcp_url'` (discover) / no existing product for change order (queued) |
| Live `larkspur-order-1` HTTP 429 (IDs 3, 6, 9) | 3 | `HTTP Error 429: Too Many Requests` at discover |
| Live `larkspur-order-1` HTTP 404 (IDs 10, 11) | 2 | `HTTP Error 404: Not Found` at discover (bare `/v1` base URL; since fixed by URL normalization in `router.py`) |

## Non-Release Section: Local Offline E2E Run (Step 3 of fix plan)

These results are **local mock E2E runs only** — strictly separated from live SimHours runs. No SimHours attempts were made.

| Check | Command | Result |
| :--- | :--- | :--- |
| Unit tests | `PYTHONPATH=src python3 -m unittest tests/test_general_harness.py` | 2 PASS / 1 FAIL (FAIL is pre-existing: `test_multi_client_end_to_end_synthesis` blue-green state assertion, fails on the untouched base commit too — no `.env`/API key is loaded by the unittest harness; unrelated to this week's changes) |
| Offline preflight (env + components + E2E pipeline) | `PYTHONPATH=src python3 tests/test_simhours_preflight.py --fast` | 9 PASS | 0 FAIL | 2 WARN | 0 SKIP |
| LLM endpoint health | `PYTHONPATH=src python3 tests/test_simhours_preflight.py --check-llm` | 7 PASS | 0 FAIL | 2 WARN |
| Compile check | `python3 -m py_compile src/delivery_harness/config.py src/delivery_harness/routing/router.py relay_bridge.py test_larkspur_repro.py tests/test_simhours_preflight.py` | OK |

**Timestamp:** 2026-12-22T03:01:52Z (observed start of the `--fast` run output)
**Commit SHA:** cff6bb0e03fda3df40ad7cff503fd7fca7060037 (short: cff6bb0)
**E2E outcome:** full v1→v2 SimHours-shaped pipeline (`sim-pre-v2`) — holdout cases 5/5, Z3=True, blue-green deploy of `prod-preflight-ops-f497424a@v2` promoted healthy, v1/v2 live traffic delivered, state continuity (APP-1 approved in v2), replays and notify hooks OK.

## Notes

- Live SimHours runs and local mock E2E runs are strictly separated; live SimHours numbers appear only in RELEASES.md/this section's release metrics, never in local-run figures.
- `data/ledger.db` is gitignored; committed reconciled snapshots live under `ledger/`.
- Examiner date-math quirks (e.g., `holdout-005`) are not patched; see `CLAIMS.md` — Known Gaps & Explicit Limits.

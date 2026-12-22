# Releases — Verified Delivery Harness (Factory Contract v1)

All figures below are reconciled against `ledger/stage_runs.json` and `ledger/delivery_events.json`, exported from `data/ledger.db` (SQLite tables `stage_runs`, `delivery_events`, `idempotent_deliveries`). No metrics are fabricated.

## Release Summary

| Metric | Value | Source |
| :--- | :--- | :--- |
| Promoted live SimHours releases | 0 | `ledger/stage_runs.json` — no stage_run reached a promoted/deployed outcome |
| Total `stage_runs` rows | 11 | `ledger/stage_runs.json` |
| Total `delivery_events` rows | 8 | `ledger/delivery_events.json` |
| Total `idempotent_deliveries` rows | 0 | `ledger/idempotent_deliveries.json` |
| `delivery_events` served_by_version | all `v0` | `ledger/delivery_events.json` |
| `delivery_events` status | all `deferred` | `ledger/delivery_events.json` |
| `delivery_events` cost_usd | all 0.0 | `ledger/delivery_events.json` |
| Live SimHours `larkspur-order-1` attempts | 5 (all failed pre-deploy) | `ledger/stage_runs.json` IDs 3, 6, 9, 10, 11 |

## Stage Runs (all 11 rows from `ledger/stage_runs.json`)

| id | run_id | order_id | stage | outcome |
|----|--------|----------|-------|---------|
| 1 | check-run_id | check-order_id | discover | failed: unknown url type: 'check-mcp_url' |
| 2 | check-run_id | check-order_id-change | queued | failed: Cannot apply change order: no existing product found for 'prod-check-client-name-22d0e9ed' |
| 3 | 01a2902f-8a73-7577-992f-903480e751fa | larkspur-order-1 | discover | failed: HTTP Error 429: Too Many Requests |
| 4 | check-run_id | check-order_id | discover | failed: unknown url type: 'check-mcp_url' |
| 5 | check-run_id | check-order_id-change | queued | failed: Cannot apply change order: no existing product found for 'prod-check-client-name-22d0e9ed' |
| 6 | 01a2903a-e498-705f-367f47cd073c | larkspur-order-1 | discover | failed: HTTP Error 429: Too Many Requests |
| 7 | check-run_id | check-order_id | discover | failed: unknown url type: 'check-mcp_url' |
| 8 | check-run_id | check-order_id-change | queued | failed: Cannot apply change order: no existing product found for 'prod-check-client-name-22d0e9ed' |
| 9 | 01a290a3-8394-72ed-b472-772bdd9234da | larkspur-order-1 | discover | failed: HTTP Error 429: Too Many Requests |
| 10 | 01a290a9-5399-7120-a49c-aae9efadfdca | larkspur-order-1 | discover | failed: HTTP Error 404: Not Found |
| 11 | 01a290b4-c08d-7692-9bb2-660ff2331bba | larkspur-order-1 | discover | failed: HTTP Error 404: Not Found |

### Probes (`check-*` orders: IDs 1, 2, 4, 5, 7, 8)

Six check-stage probes against fixture `prod-check-client-name-22d0e9ed`. All failed pre-deploy (bad probe URL / no existing product for change order). None reached delivery; no product version was promoted.

### Live SimHours (`larkspur-order-1`, IDs 3, 6, 9, 10, 11)

Five live `larkspur-order-1` attempts against `prod-larkspur-pantry-85671243`, all failing at the `discover` stage before any deployment:

- IDs 3, 6, 9 — `HTTP Error 429: Too Many Requests` (OpenRouter free-tier quota exhaustion on the Examiner/gateway path).
- IDs 10, 11 — `HTTP Error 404: Not Found` (base URL `/v1` without `/chat/completions`; since fixed by URL normalization in `src/delivery_harness/routing/router.py`).

**0 promoted live SimHours releases.** All live attempts failed before deploy; the release gate was never reached for a live order.

## Known Data Limitations

- `commit_sha` is empty (`''`) for all 11 `stage_runs` rows in the snapshot.
- Costs are 0.0 across all rows (discovery-only failures; no completed token-bearing generation was recorded in this snapshot).
- Examiner date-math quirks (e.g., `holdout-005`) are not patched; see `CLAIMS.md` — Known Gaps & Explicit Limits.

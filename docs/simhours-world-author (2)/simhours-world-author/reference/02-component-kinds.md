# Component-kind catalogue (R0)

> Display metadata, presets and deprecation of these kinds are managed rows since spec 56
> (`component_kind`, migration 0125; [docs/admin/component-kinds.md](../../../docs/admin/component-kinds.md)).
> This contract is unchanged: the world compiler, the catalog and the MCP `component_catalog`
> read the code `KINDS` below and never the table.

Every component has these **display params** (all optional):

| Param | Type | Meaning |
|---|---|---|
| `team` | slug | owning team (`commerce`, `data`, …) |
| `stat` | string | the one-line status the diagram shows |
| `config` | list of `[label, value]` string pairs | the config panel |
| `layout` | `{col: int, row: int}` | grid position on the canvas |
| `card` | `{purpose*, owner, schedule, quirks: [string] ≤ 10}` | what the component is for, shown on Learn the world (spec 38 §5.1); display strings only, never a fault or an answer |
| `normal_views` | list (≤ 8) of `{id, title, generator, params}` | the component's normal-day views on Learn: an evidence generator that targets its kind, rendered on the world's baseline episode (no scenario, seed 0, 00:00–18:00). Without them Learn uses a default per kind (`swan.learn.normal.DEFAULTS`); a view whose generator does not target the kind or whose params do not validate is skipped |

Kind-specific params (`*` = required). Models are implemented in `swan.sim.models` (spec 05).

| Kind | Model | Params |
|---|---|---|
| `ui_app` | `static` | — |
| `gateway` | `static` | — |
| `service` | `static` | — |
| `postgres` | `static` | — |
| `worker` | `consumer` when `source` is set, else `static` | `source` (an `outbox` or `queue`), `target` (an `outbox`, `queue` or `external_api`; required with `source`), `batch_per_min` (default 100), `breaker_threshold` (consecutive API failures; none = no breaker), `breaker_cooldown_min` (default 1); spec 34 P2: `accepts` (attribute → values it claims), `rules` (`{on: <type>, enqueue: {store, ratio_bp, attrs}}`: a processed event of that type enqueues one message next minute; with rules a consumer needs no `target`), `jobs` (standing jobs `{id, every_min \| at_local HH:MM, do: refresh\|enqueue\|cleanup\|emit, provider, calls, store, count, attrs, keep_min}`, spec 34 §6); spec 34 P3: `routes` (one attribute → value → target), `calls` (side-call APIs per processed message, e.g. an LLM), `templates` + `display` (`lead`/`company`/`signal` lists: draft text; a worker with templates and a store target is a drafter), `lead_state` (`replied`, `opted_out`: drop a lead's messages once a processed inbound event says so) |
| `cdc` | `static` | — |
| `cache` | `static` | — |
| `message_log` | `message_log` | `partitions`* (1–64), `rate_per_min`* (events/min/partition), `retention_hours`*, `base_offsets` (one per partition: first offset at t=0) |
| `object_store` | `sink_store` when `role: sink`, `beacon_store` when `role: beacon`, else `static` | `role` (`sink`\|`beacon`\|`plain`), `source` (the `message_log` a sink reads, or whose events a beacon store mirrors), `files` (`hourly_parquet`) |
| `table` | `table` | `source`* (an `object_store`), `partitioned_by` (`hour`) |
| `dashboard` | `dashboard` | `source`* (a `table`), `metric`* (string), `ratio_bp`* (metric = events × ratio_bp / 10000) |
| `outbox` | `store` | `rate_per_min` (messages its producers add; default 0), `first_id` (first message id), `max_attempts` (then dead), `dead_letter` (a `queue`; needs `max_attempts`), `retry_after_min` (default 1), `backoff` (`fixed`\|`linear`, linear caps at 30 min); spec 34 P3: `leads` (each message belongs to one lead by a stable hash; per-lead state) |
| `queue` | `store` | as `outbox` (an SQS-style queue; `max_attempts` is the max receive count) |
| `external_api` | `provider` | `key_version` (the credential version in use at t=0; default 1); spec 34 P3: `inbound` `{to (a queue), reply_bp, reply_lag_min, bounce_bp}` (a delivered message gets a reply or a bounce by its stable hash; events land in `to` with `type` reply or bounce) |
| `scheduled_job` | `scheduled_job` | `target`* (component id), `minute`* (0–59, runs hourly), `keep_minutes`* (retention cutoff), `runs_as` (string) |
| `gate` | `gate` | `target`* (a consumer `worker`), `holds`* (attribute → values: while engaged the target leaves matching messages pending; the rest flow), `engaged` (0\|1 at t=0; default 0). Spec 34 §5.1 |
| `audit_log` | `audit_log` | `staff` (display names; each manual send a store's own producers make is attributed to one, by a stable hash of the id). Spec 34 §3 g |
| `knowledge_base` | `knowledge_base` | `docs`: `{id (kb-…), title, kind (runbook\|policy\|faq\|decision\|note), owner, updated, status (current\|draft\|deprecated), keywords, lines}`, display strings only; read through `kb.doc` evidence and the `knowledge-base` assistant persona. Spec 08 §10 |
| `chat` | `chat` | `threads`: `{id, title, messages: [{at_min, sender, text}]}`, display strings only; read through `chat.thread` (a message shows once its time has passed). Spec 34 §3 |
| `stats_board` | `stats_board` | `sources`* (outboxes, queues and external APIs), `window_hours` (display; default 24). Spec 34 §3 e |

**Typed messages** (`outbox` and `queue`, optional; spec 34 §4). `producers`: a list of
`{id, per_min, attrs}` that replaces `rate_per_min` (each has its own seeded rate; in each minute
the producers' ids come in declared order, so an id traces back to one producer). `mix`: per
attribute, basis-point shares per value (`mix_shares`: they sum to 10 000); it gives the attributes
a producer does not fix, by a stable hash of the id. Attribute names: `source`, `channel`, `task`,
`campaign`, `type`; values are slugs. Nothing is stored per message, and a store with neither keeps
its old behaviour. `store.enqueue` may fix `attrs` for the messages it adds. Generators
`store.rows` (with `where`), `store.depth_by` and `api.deliveries_by` show and split by them.

Rules the compiler enforces beyond the table:
- `source` and `target` must name components in the same world.
- An `object_store.source` and a `scheduled_job.target` must be `message_log` components.
- A `dead_letter` must be a `queue`; a consumer's `source` an `outbox` or `queue`, its `target`
  an `outbox`, `queue` or `external_api`. Stores give their messages disjoint id ranges
  (`first_id`), so a delivery traces back to one message.
- All numbers are integers (no floats anywhere in a world).

## Connector protocols (schema 1.11.0, owner 2026-11-03)

A connector names *what* flows with `kind` (`stream`, `batch`, `query`, `cdc`) and, optionally,
*how* it travels with `protocol` (spec 00 §6.1). The simulation does not read `protocol`: it is
modelling and display data (the system viewer colours and labels edges by it). Pick the protocol
the real component would use:

| Family | Protocols | Typical connectors |
|---|---|---|
| request/response | `http`, `rest`, `graphql`, `grpc`, `soap`, `json_rpc` | UI → gateway (`rest`, `graphql`), service → service (`grpc`), worker → external API (`rest`), feeds (`http`) |
| push · realtime | `websocket`, `sse`, `webrtc`, `webhook` | live consoles (`websocket`, `sse`), calls and media (`webrtc`), provider callbacks (`webhook`) |
| agents · tools | `mcp` | an agent or assistant calling tools |
| messaging | `kafka`, `amqp`, `mqtt`, `nats`, `pubsub`, `sqs`, `sns` | message logs (`kafka`), queues (`sqs`, `amqp`), fan-out (`sns`, `pubsub`), devices (`mqtt`) |
| data access | `sql`, `redis`, `s3`, `replication` | service → database or outbox table (`sql`), cache (`redis`), lake files (`s3`), CDC from WAL/binlog (`replication`) |
| files · mail | `sftp`, `file`, `smtp` | partner file drops, shared volumes, outbound mail |
| raw transport | `tcp`, `udp` | anything below an application protocol |

```yaml
connectors:
  - {id: c-gateway-checkout, from: {component_id: gateway, port_id: out}, to: {component_id: checkout, port_id: in}, kind: query, protocol: grpc}
  - {id: c-ordersdb-outbox, from: {component_id: ordersdb, port_id: out}, to: {component_id: outbox, port_id: in}, kind: cdc, protocol: replication}
```

Every built-in world names a protocol on every connector. A world without protocols stays valid
and keeps its `world_hash`.

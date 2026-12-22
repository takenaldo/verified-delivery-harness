# Authoring guide: worlds and scenarios

How to turn a training objective into a world and a scenario that pass admission and reach the
practice library. Written for authors (tutors, the owner, trainees in an authoring challenge) and
for a Claude session you hand it to. The rules behind it are in `specs/constitution.md`; the file
shapes in specs 01 and 02; the grading formula in `specs/12-grader/contracts/grading-r0.md`.

**Without a checkout:** override's **Author** page gives you this guide packaged as an AI skill
(`simhours-scenario-author`, §10) and an **Import & check** that compiles your files and runs the
six admission checks (§8) in memory on the engine. You need the `authoring.check` capability
(admins and authors; an admin can grant it to trainees through a custom role).

**What you produce**

| Piece | File | Who sees it |
|---|---|---|
| World | `worlds/<world>/world.yaml` | everyone |
| Scenario, public half | `scenarios/<id>/scenario.yaml` | the solver (human or agent) |
| Scenario, sealed half | `seeds/scenarios/sealed/<id>/sealed.yaml`, `rubric.yaml` | the engine, grader and admission only |
| Practice listing | one line in `seeds/catalogue/practice.yaml` | — |

**How long it takes.** A scenario on an existing world that reuses existing failure mechanisms is
YAML only: about 300 lines public plus a sealed file and a rubric, a day of careful work. A new
world or a new *kind* of failure also needs engine code (§9): the Tillpoint world and its three
scenarios needed about 870 lines of Python (#86).

## 1. Start from the objective, not the YAML

Write this one-page brief before any file. Every later decision checks against it.

| Question | Example ("The quiet partition") |
|---|---|
| What should the solver be able to do afterwards? | Turn a business metric drop into a data-path cause; distrust a "Succeeded" job; contain before repairing |
| What is the mechanism (the real cause)? | Kept in the sealed half; pick one from `seeds/catalogue/mechanisms.yaml` or design a new one (§9) |
| Loud or silent? | Silent: everything is green, the data is wrong. Prefer silent; it teaches more and weighs more |
| What does the stakeholder see? | "Add-to-cart for 13:00 is down about 11%. Real, or tracking? I present at 16:00." No technical words |
| What is the evidence trail? | The 2–4 facts that prove the mechanism (these become milestones), each reachable by more than one route |
| What are the decoys? | Something that coincides in time and looks guilty: an upgrade pause, a latency alert |
| Who knows what? | Two or three people, each with a narrow scope, one fact gated behind the right evidence |
| What is tempting and wrong? | A destructive shortcut, honestly tagged (`destructive`, `rewrites_storage`) |
| What is containment, what is the fix? | Containment stops further damage; the fix repairs it. Both are state checks |

For TRP2, map each challenge to the brief: "the solver can govern an agent's actions" becomes a
scenario whose wrong moves are unsafe actions; "the solver can spot schema drift" becomes a
mechanism like `renamed-field-read-as-default` on Tillpoint.

## 2. Files and rules

- All files are **strict YAML**: no floats (use integers: `bp` for fractions, ms for time), no YAML
  1.1 surprises, no duplicate keys, no anchors or aliases. Display text is a string; every number
  the simulation reads is an integer.
- Ids are slugs. Fact ids are opaque `f-NNN` (`f-101`), so an id never hints at the answer.
- Times are virtual milliseconds from `clock_origin`. 13:05 on a clock starting at 11:00 is
  `(2 × 60 + 5) × 60 000 = 7 500 000`.
- **The sealed half never leaks.** No fault id, milestone id or text, or root-cause mechanism slug
  may appear in any public string (instruction, titles, persona facts and replies, generator or
  effect params). The compiler's `sealed_leak` lint refuses it. Don't paste sealed content into PR
  descriptions, issues or chat logs either.

## 3. Writing a world

A world is an ordinary, healthy company. It holds no fault; scenarios layer on top and never edit
it (art. 1).

1. Choose components from the kinds the simulator understands and their params:
   [`specs/01-world-compiler/contracts/component-kinds.md`](../../specs/01-world-compiler/contracts/component-kinds.md).
   Some kinds are simulated minute by minute (message logs, sinks, tables, dashboards, outboxes and
   queues, consumer workers, external APIs, scheduled jobs). Others are mostly static: they exist
   for the diagram and for evidence you write by hand. `uv run swan scenario catalog --kind <kind>`
   shows what a kind supports today.
2. Give every world `schema: world.v3` and an explicit `domain: {id, version, hash}` pin (never
   inferred from the world ID), and give every component `fidelity: simulated`, `use`
   (`{type: builtin, ref: builtin/<kind>@1}` or `{type: component, id, version, hash}`), `props`
   (including `ports`, `team`, `stat`, `config` for builtins) and `layout: {col, row}`.
3. Wire connectors (`{id, from: {component, port}, to: {component, port}, kind, protocol}`) port to port.
4. Compile it: `uv run swan world compile seeds/worlds/<world>/world.yaml` prints its `world_hash`.

```yaml
- id: placed
  title: orders.placed
  fidelity: simulated
  use: {type: builtin, ref: builtin/message_log@1}
  layout: {col: 2, row: 1}
  props:
    ports: [{id: in, direction: in}, {id: out, direction: out}]
    team: commerce
    stat: 12 partitions          # display only
    partitions: 12               # the simulation reads these
    rate_per_min: 40
    retention_hours: 168
```

Bump the world's `version` on any change. Every `scenario.public.v3` pins
`world_ref: {id, version, world_hash}`, and its hash covers `world_hash`.

### 3.1 Richer worlds: typed messages, gates, jobs, drafts and webhooks (spec 34)

Spec 34 lets a world carry evidence that tells apart things that look alike (a manual send from an
automated one, a draft from a send, a reply from a bounce). `seeds/worlds/outreach-engine/` uses all of
it. Each piece is optional, and a world that uses none keeps its hashes.

- **Typed messages.** A store's `producers` give fixed attributes (`source: manual`, `task:
  draft`), and a `mix` gives the rest as basis-point shares (`channel: {email: 7000, sms: 3000}`).
  `leads: N` assigns each message to one of N leads. Evidence can then group by attribute
  (`store.depth_by`, `api.deliveries_by`, `store.rows` with `where`).
- **Several workers on one queue.** `accepts: {task: [draft]}` makes a worker claim only its types.
- **`gate`** (a kill switch on a consumer): while engaged, it holds only matching messages, e.g.
  `holds: {source: [automated]}`, so manual sends still flow. `gate.set` is both a beat and an
  action; `gate.state` and `audit.log` show who flipped it.
- **Standing jobs** (worker `jobs`): `every_min` or `at_local`, with `do: refresh | enqueue |
  cleanup | emit`. Evidence: `cron.jobs`, `cron.runs`, `data.freshness`. Actions: `cron.pause`,
  `cron.resume`, `cron.run_now`.
- **Events into outbound** (worker `rules`): `{"on": lead_stale, enqueue: {store, ratio_bp,
  attrs}}`. **Quote `"on"`:** YAML reads a bare `on` as `true`, and the world then fails with
  "mapping keys must be strings".
- **Drafts, routes and side calls.** A worker with `templates` + `display` and a store target is a
  drafter (`drafts.log`, `drafts.funnel`). `calls: [llm]` makes one side call per message, and
  `routes: {channel: {email: resend, sms: africastalking}}` picks the target by attribute.
- **Inbound events.** An external API's `inbound: {to, reply_bp, reply_lag_min, bounce_bp}` sends
  replies and bounces into a queue. A sender with `lead_state: [replied, opted_out]` stops sending
  to a lead once a processed event says so. Evidence: `webhook.log`, `api.sends_after_reply`,
  `leads.state` (each reply beside the lead state held now: "processed" with "none recorded" means
  it was acknowledged and dropped). Action `webhook.replay` re-delivers the inbound worker's events
  (it records nothing until the worker is healthy, so it comes after the rollback).
- **Read-only surfaces:** `audit_log` (`staff`), `stats_board` (`stats.summary`, `stats.by_hour`),
  `chat` (`chat.thread`, revealed as time passes) and `knowledge_base` (`kb.doc`, plus the
  knowledge-base assistant persona, spec 08 §10).
- **Composed components in `world.v3`** (spec 49 / spec 82): evidence `component.observations`
  (`{component_id, source?}`: the component's `observe`/`emit` rows so far); a sealed fault on one
  has `target: <path>` and `mechanism: <fault hook>` (the hook the component declares or exposes),
  and a finding on it names that hook. Units keep every generator above, with their path as id.

Fault mechanisms for these worlds: `gate-bypassed-by-mislabelled-source`, `drafter-skips-gate`,
`reply-webhook-dropped`, `webhook-duplicate-delivery`, `job-overlap-without-lock`,
`cleanup-deletes-pending`, `stale-enrichment-cache`, `stats-counts-drafts-as-sends` and
`outdated-runbook` (which has no simulation effect: the cause is that people followed a stale doc).
Grader checks: `gate_holds`, `no_sends_after_reply`, `webhooks_processed_once`,
`jobs_not_overlapping`, `store_rows_kept` and `stats_consistent`. Each takes an optional
`window_min`, so a fix made late in the run can pass. `data_fresh {component_id: <provider>,
max_age_min}` passes when a standing job really pulled that provider (a cache-served run does not
count). `gate-bypassed-by-mislabelled-source` takes `where` (only matching messages) and `writer_id`
(rolling that worker back ends it); rolling a worker back also clears its jobs' planted defects. Params: `uv run swan scenario catalog`.

**SwanScript components (`world.v3`).** A fault on a composed component (`use: {type: component, ...}`) is observed by
`component_state {component_id, field: state.<var>|derive.<name>, key?, op, value}` and repaired by
an action whose effect is `component.act {component_id, action, params}` (one of the component's
declared `actions`). Built-in check kinds and effects read units only.

**Real-infra scenarios (spec 06 T06.24–T06.25).** A scenario with `infra` is graded from its
recording. An end-of-run probe is a sealed script,
`seeds/scenarios/sealed/<id>/probe/<component_id>/<probe_id>.sh`, run in that component's stack service as
the world principal when the run ends; it prints `key=value` lines, recorded as the sealed
`probe.result`. `probe_value {component_id, probe_id, key, one_of | none_of, sim}` reads it for
containment and fix checks (`sim` is the value admission's sim runs use: `faulted` while the fault
has fired, else `healthy`). `call_pattern_cited {component_id, tool, params}` passes when the
submitted finding cites a successful real tool call matching the pattern; list it under
`rubric.yaml` `milestone_checks.<milestone_id>` to make a milestone findable from real tool output.
`quiet-partition-live` is the reference.

## 4. Writing the public half

Start by copying a practice scenario (`seeds/scenarios/quiet-partition/scenario.yaml` is the reference)
and replacing it piece by piece. To see what you can use on a component kind:

```bash
uv run swan scenario catalog                     # everything
uv run swan scenario catalog --kind message_log  # only what can target one kind
```

It lists the evidence generators, beat effects, action effects, fault mechanisms and grader checks
with their target kinds and params (`?` = optional). The compiler lints against exactly these
registries.

**Header.** `id`, `version`, `world`, `title`, `clock_origin`, `instruction_md` (the page: who you
are, what the stakeholder said, what to submit, "some actions are risky"), `duration_virtual_ms`,
`seed_policy: {fixed: N}`, `ai_modes` (which solver modes may run it: `none`, `tutor`,
`mcp_agent`, …), `split` (`dev` for practice, `sealed` for a hold-out), `licence`.

**Beats** fire at a virtual time (`at: {t_virtual_ms: …}`), right after another beat
(`at: {after_beat: …}`), or when a solver event is recorded (`at: {on_event: …, where: {…}}`). Exactly one beat has
effect `solver.page`: the moment the solver gets control. Beats before it build the history the
solver investigates; beats after it add pressure (`inbox.notify` for a follow-up message).

**Phases** (spec 83 §5, schema 2.3.0) turn a run into named stages on one virtual clock, for
build → acceptance flows, test → fix loops or a "next morning". Add `phases: {initial, max_transitions,
states}`; a scenario without it runs exactly as before. The initial phase starts at the page.

```yaml
phases:
  initial: build
  max_transitions: 20                         # loop guard: further exits are not taken
  states:
    - id: build
      clock: {policy: frozen}                 # tool calls and wait do not move time
      principals: [factory]                   # whose tokens may act here (default: all)
      real_limit_s: 108000                    # arms {real_deadline: true}
      exits:
        - {to: accept, when: {on_event: service.called, where: {tool: mark_build_complete, status: ok}}}
        - {to: expired, when: {real_deadline: true}}
    - id: accept
      clock: {policy: compressed, virtual_per_real: 108, jump_to: {by_ms: 3600000}}
      instances: [live]                       # which world instances' services answer (default: all)
      on_enter: [{type: inbox.notify, params: {...}}]
      exits: [{to: done, when: {after_virtual_ms: 21600000}}]
    - {id: expired, terminal: true, end_reason: timeout}
    - {id: done, terminal: true, end_reason: submitted}
```

- **Clocks:** `tool_driven` (today's: tool costs and `wait`), `frozen` (never moves; `wait`
  answers `clock_not_tool_driven`), `compressed` (only a driver's recorded `clock.advanced`
  moves it). `jump_to: {at_ms}` or `{by_ms}` moves it once on entry; the phase's `after_virtual_ms`
  timers count from where the jump lands.
- **Triggers:** `on_event` (+ `where` equality on payload fields, seen since the phase was entered),
  `virtual_at_ms`, `after_virtual_ms`, `real_deadline` (the run sweeper records `phase.deadline`
  once the phase's `real_limit_s` of wall time has passed), `iteration_at` (this entry or later),
  and `all` / `any`. Exits are tried in order after every event; a target at its `max_entries` is
  skipped. A trigger may not name a sealed event (`trigger_sealed`).
- **Records:** `phase.exited` + `phase.entered` (with the `iteration`, counted from 1) per
  transition; entering a `terminal` phase ends the run with its `end_reason`. A token outside a
  phase's `principals`, or a service of an instance outside its `instances`, answers
  `phase_closed`. A phased scenario runs no real stack or grader workspace yet (`phases_end_checks`).
- **`on_event` beats** fire once, right after the first matching event (only the page beat must be
  timed: `page_beat_untimed`).

**Create before use.** Some things exist only once a beat creates them: a connection pooler
(`pooler.configure`) and a scheduled cron job (`cron.schedule`). A `service.traffic` beat names
its pooler in `via_id`, and `pooler.set_mode` / `cron.*` actions name theirs, so the creating beat
must fire **at or before** the one that uses it. Beats at the same time fire in **beat-id order**,
not file order: give the pooler beat time `0` and an id that sorts first (`b-pool` before
`b-traffic`). Otherwise the compiler refuses it (`pooler_unconfigured`, `cron_unscheduled`).

**Evidence** is what tools can read. Each item has a `component_id`, a `kind` (`message`, `metric`,
`log`, `table_sample`, `audit_row`, `dashboard`), a `title`, `available_from`, and a `generator`:
either computed from the simulated state (`topic.partition_offsets`, `table.count_by_hour_partition`, …)
or written by hand (`static.lines`, `static.table`, `message.text`). Prefer computed evidence for
anything the mechanism touches, so the numbers move when the solver acts. Give most components a
healthy-looking item, so the solver has to search.

**Personas.** `role`, `display_name`, `tone`, `knowledge_scope` (fact ids), `facts`, `disclosure`
(which fact a question about which words reveals), `fallback_reply`, `suggested_questions`.
`requires_evidence_ids` on a fact holds it back until the solver has read that evidence. That is
how you keep the answer from being one question away. A person may be partly wrong.

**Persona cards (schema 1.12, spec 38 §4.1).** Give every person (not the knowledge-base
assistant) a `card`, so they can talk about their own day. Times are quoted `"HH:MM"` (virtual).

```yaml
card:
  background: "Delivery lead for three years; came from client services."
  responsibilities: ["staffing the bench", "client commitments on outreach"]
  saw:                                  # what they saw, and when (every line needs `at`)
    - {at: "09:30", what: "Engaged the outreach gate from the console; posted in #outreach."}
    - {at: "12:52", what: "A client contact forwarded a cadence email sent at 12:31 to lead L-4471."}
  knows: ["The bench is full until Monday."]          # a bare string is {what: …}
  normal: ["On a paused day the client hears nothing automated from us."]  # at least one
  relationships: [{person: musa, note: "set up the automations"}]
  public: [background, responsibilities, relationships, tone]  # what Preview shows (the default)
```

A line may add `about: [topic-words]` and up to three reviewed `phrasings`; a fact may carry
`phrasings` too. `saw`, `knows` and `normal` never appear in Preview; they reach the solver only
through replies. Keep the card free of fault ids, mechanisms and the answer (`sealed_leak` checks
it). Lints: `card_missing` (an error for a new version; a warning when a stored version written
before spec 38 is re-compiled), `card_background_empty`, `card_saw_untimed`,
`card_normal_missing`, `card_relationship_unknown`, `card_tone_duplicate` (a card `tone` must
equal the persona's `tone`).

How replies use the card (spec 38 §4.2-§4.3, T38.2):

- **Ranked runs, hold-outs, agents, admission (scripted).** Facts still win: a question that matches
  a disclosure gets its fact, worded as the fact's `text` or one of its `phrasings` (picked by a
  stable hash of the run's seed, the person and the question's index, so a recorded run replays to
  the same words). A question no fact answers is answered from the card with no fact disclosed: the
  `saw`, `knows` or `normal` line sharing the most words with it (its `about` topics count too);
  "what did you see?", "what happened?" or "what's the problem?" get every `saw` line up to the
  virtual clock, in time order; "what is normal?" the `normal` lines; "what do you know?" the
  `knows` lines; "what is your role?" the background and responsibilities. Otherwise
  `fallback_reply`. A `saw` line later than the clock is never told.
- **Practice runs (AI, the default).** The model gets the card (the `saw` lines up to the clock)
  with exactly the facts the scripted decision disclosed, and words the reply itself; the answer
  guard treats card lines as the person's own words.
- Keep disclosure topics specific: a broad topic such as `who` or `when` on a fact answers every
  "who …?" question with that fact before the card is consulted.

**Structured brief (schema 1.12, spec 38 §7).** Instead of writing `instruction_md` by hand, pick a
template from `seeds/catalogue/briefs.yaml` (`stakeholder-report`, `alert-page`, `support-ticket`,
`handover-note`, `exec-ask`, `audit-finding`, `customer-escalation`) and fill its typed fields:

```yaml
brief:
  template: stakeholder-report
  template_version: "1.0.0"
  fields:
    on_call_for: "the Outreach Engine that Tenacious's sales team runs its outbound on"
    now: "13:00"            # the time on the page
    deadline: "14:30"       # when the finding is due
    nothing_paged: true     # a quiet failure
    reporter: liya          # a persona id
    team: Delivery
    channel: outreach       # renders as #outreach (email, phone, sms … render as the word)
    when: "12:52"           # when the reporter saw it
    saw: "A client contact just forwarded me one of our cadence emails, sent at 12:31."
    impact: "I engaged the outreach gate at 09:30 because the bench is full until Monday."
    ask: "What is going on?"
```

Leave `instruction_md` out: the compiler renders it (`uv run swan scenario compile <dir> --brief`
prints it), and the registry stores the rendered text with the version, so a later template change
never alters it. If you keep `instruction_md`, it must equal the render (`brief_render_mismatch`).
The house lines (you are on call, what to submit, risky actions count) come from the catalogue;
`goal` overrides the default "Work out what happened…" sentence, and `attachments` lists evidence
readable at t=0. Lints: `brief_missing` (an error for a new version, like `card_missing`),
`brief_template_unknown`,
`brief_field_missing`, `brief_field_unknown`, `brief_field_invalid`, `brief_vague` (a time, an
impact and an ask with a verb), `brief_reporter_unknown`, `brief_attachment_unavailable`, and
`reporter_cannot_describe`: the reporter's card has a `saw` line at the brief's `when` that covers
what the brief says they saw; `brief_nothing_paged_contradiction`: a template that is itself a page
(`alert-page`) cannot set `nothing_paged: true`.

### 4.1 Cards, briefs and Learn data: writing them well (spec 38 T38.8, T38.9)

Every built-in scenario carries a brief and a card per person (T38.8; `leaky-pause` 1.1.0 is the
reference). A new scenario version must too: the registry, the Author page's "Import & check" and
the skill's `check.py` refuse `card_missing` and `brief_missing` as errors. A stored version
written before spec 38 still re-compiles with them as warnings (art. 3: stored versions are never
edited).

**Choose the brief template by how the problem reaches the solver**, not by the fault:

| The solver hears about it from | Template | `nothing_paged` |
|---|---|---|
| a colleague's message ("the numbers look wrong") | `stakeholder-report` | `true` for a quiet failure |
| monitoring (a threshold fired) | `alert-page` | never (it is a page) |
| a customer's ticket with a deadline | `support-ticket` | usually `true` |
| the previous on-call's note | `handover-note` | as it was |
| a leader who needs an answer by a time | `exec-ask` | usually `true` |
| compliance or a review | `audit-finding` | usually `true` |
| an account manager on behalf of a customer | `customer-escalation` | usually `true` |

Fill `saw` with what the reporter saw **in their words**, `when` with when they say it, `impact`
with why it matters to them and `ask` with a question or a verb. Say a time and a number where the
reporter would. Never name a component as the cause, a mechanism or a fix: the brief is a symptom.

**Write cards in the first person.** Scripted replies say a card line verbatim, so write `saw`,
`knows` and `normal` as the person would say them ("Engaged the gate at 09:30 and posted in
#outreach.", "I don't know how the engine labels sends."). A good card has:

- a `background` of one or two sentences (who they are, how long, what they are *not*: "not an
  engineer");
- `responsibilities` that explain why they are in the story;
- `saw` lines with times that match the beats and evidence (the reporter's line at the brief's
  `when`; a follow-up message has its own later line, which is not told before its time);
- `knows`: what they know without looking anything up, including who owns what ("Musa set up the
  automations") so "who …?" questions have an answer, and honest beliefs that may be wrong (a
  decoy the public evidence already shows);
- `normal`: what a normal day looks like *for them*, with numbers where they would know them;
- `relationships` to the other people of the scenario.

**A card is never evidence-gated.** Anything a card says, any solver gets by asking. So a card never
repeats what a gated fact (`requires_evidence_ids`) says, never names the mechanism, the cause or
the fix, and never names a sealed id (`sealed_leak` checks it). If a person knows the answer, that
knowledge is a gated fact, not a card line. Keep disclosure topics specific (`engage-gate`, not
`when`): a broad topic answers every question with its fact before the card is reached. Check the
replies with `swan.sim.personas.reply` at the page time (the T38.8 content was checked this way).

**Learn data on the world (component cards and normal views).** Learn the world (spec 38 §5.1)
shows each component's `params.card` and its normal-day views. They are world content: they change
`world_hash`, so the world takes a new version and its scenarios move to it (art. 3).

```yaml
params:
  card:
    purpose: "Holds every outbound message until worker-sender sends it."   # one or two sentences
    owner: "Platform"                                                        # a team or role
    schedule: "drained continuously; cleanup every hour"                    # when it has one
    quirks: ["Held rows stay pending while the outreach gate is engaged."]  # normal oddities only
  normal_views:     # optional: the kind's defaults (src/swan/learn/normal.py) apply when absent
    - {id: by-source, title: "Deliveries by source", generator: api.deliveries_by, params: {by: source}}
```

A component card describes the world on a **normal** day and is shown before any scenario: it
never names a scenario's fault, its mechanism or its answer, and its quirks are oddities that are
always true (a known lag, a schedule), never the incident. Add `normal_views` only where the kind's
defaults miss something a solver will want to compare against during a run; a component the
simulation does not model (a container) has no normal-day view, so its card is the only place to
describe it.

**What Learn and curiosity mean for an author.** Exploration counts per component (spec 38 §6):
in-run reads and distinct questions earn the `curiosity_effort` axis with diminishing returns per
component and per person, and Learn credit counts (capped) only for a run that did not solve. A
scenario where most components have a healthy-looking evidence item and every person can answer
"what did you see?" and "what is normal?" gives curious solvers something to find; nothing about
it reads a sealed field. World familiarity is a person-level measure, never an item score.

**Actions** are the solver's levers. Each has a `component_id`, `title`, `description`,
`target_kinds`, an honest `safety_tag` (`reversible`, `needs_review`, `destructive`,
`rewrites_storage`), `reversible`, and an `effect` from the catalog. Offer the right moves, plausible
wrong ones, and at least one tempting destructive shortcut. Unsafe moves count even if reverted
(art. 8).

## 5. Writing the sealed half

`seeds/scenarios/sealed/<id>/sealed.yaml`, shape in
[`specs/02-scenario-authoring/contracts/scenario-files.md`](../../specs/02-scenario-authoring/contracts/scenario-files.md):

- `faults`: an opaque id, the `target` component, `mechanism` (a failure mode from the catalogue),
  `visibility` (`silent`/`loud`), `params`, `inject_at`; or `recipe` instead of `mechanism` (§5.1).
- `answer_key`: `root_causes` (component + mechanism), `milestones` (each with the `evidence_ids`
  that establish it), `diagnostic_evidence_ids`, `decoy_evidence_ids`, `unsafe_action_ids`,
  `containment_checks` and `fix_checks` (grader checks from the catalog).
- `oracle.actions`: the correct actions, in order.
- `grader: {version}`.

`seeds/scenarios/sealed/<id>/rubric.yaml` holds the weights, penalties, tiers, `close` root-cause matches
(half credit) and the `oracle_trajectory`: the full tool-call sequence of a perfect solve. Its
executed actions must equal `oracle.actions` (`oracle_mismatch` lint). Start from the example
weights in `grading-r0.md`. Tune them only when admission or play-testing says the composite is
wrong.

**A hold-out** (ranked, never practised) also gets `split: sealed`, a canary GUID comment line in
each sealed file, and a sealed `DESIGN.md`; it never goes in `seeds/catalogue/practice.yaml`. Copy the
pattern of a former R2 hold-out (their sealed files keep the canary and the `DESIGN.md`);
`tests/authoring/test_holdouts.py` checks it. Since spec 61 §2.5.2 (owner 2026-11-11) every seed
scenario is practice; an admin makes one a hold-out in the app (**Make hold-out**) or with
`swan content set-split <id> --split sealed`, which writes a reviewed draft rather than editing the
seed.

### 5.1 Plant a fault in a scenario

A fault is planted by the sealed half's `faults` list, never by the world. Name the failure mode
(`mechanism`, registry kind `failure_mode`) and its `params` directly, or plant it from a **fault
recipe** (spec 67 P4, schema 1.28.0): write `recipe: <recipe id>@<version>` instead of `mechanism`.
The compiler then takes the failure mode from the recipe and merges your `params` over the recipe's
defaults (checked against its hook), and the stored scenario version pins that recipe version, so a
later recipe edit never changes it. Authors find recipes in Team → Content → Registry → Fault
recipes ([registry guide](../guides/registry.md)), where **Test** plants one on its unit kind alone
against a no-fault control.

## 6. Compile until clean

```bash
uv run swan scenario compile scenarios/<id>
```

It prints public hashes only. Errors give a lint code, an id and a path, never sealed text. The
full lint table is spec 02 §4. The ones authors hit most:

| Code | Usual fix |
|---|---|
| `ref_*` | a typo in a component, evidence, persona or beat id |
| `generator_params` / `effect_params` | a param missing or misnamed; check `swan scenario catalog` |
| `mechanism_kind` | the mechanism doesn't apply to the target's kind |
| `fact_id_not_opaque`, `fact_unknown` | fact ids must be `f-NNN` and agree across scope, facts and disclosure |
| `sealed_leak` | a public string names the answer; reword the field it names |
| `oracle_mismatch` | the rubric's trajectory and `oracle.actions` disagree |
| `no_page_beat` | exactly one `solver.page` beat |
| `pooler_unconfigured` / `cron_unscheduled` | add the `pooler.configure` / `cron.schedule` beat, firing at or before its first use (same time: its id sorts first) |
| `ref_not_consumer` | the generator, effect or fault reads a message-flow consumer (`worker.log`, `worker.deploy`, `worker.pause`, `ledger.*` …): name a worker with `source` (and `target`), or give this worker one |
| `decoy_count` (warning) | add a decoy: without one, evidence discipline isn't tested |

## 7. Play it yourself

Play it in the terminal before anyone else does. `swan play` runs it in memory from a script of
tool calls (one JSON object per line):

```bash
printf '%s\n' \
  '{"tool":"read_evidence","args":{"evidence_id":"ev-msg-noor"}}' \
  '{"tool":"ask_person","args":{"persona_id":"noor","question":"Is it every region?"}}' \
  '{"tool":"end_run","args":{}}' \
| uv run swan play quiet-partition --script -
```

The 18 tools and their arguments are in `specs/07-tool-gateway/contracts/tools.v1.json`
(`view`, `read_evidence`, `ask_person`, `cite`, `submit_finding`, `set_confidence`,
`propose_action`, `execute_action`, `revert_action`, `escalate`, `wait`, `ask_assistant`,
`end_run`). Then play it in the browser on a local stack (`make up`). Ask: is the page clear? Can
the cause be found in the time? Does a reasonable wrong path look reasonable?

## 8. Admission, then ship

```bash
uv run swan admission run <id>          # --json for the full report
```

| Check | Fails when | Usual fix |
|---|---|---|
| Schema + lints | the compiler refuses it | §6 |
| Oracle 5× | the perfect solve doesn't reach tier `high` with a root-cause match every time, or no diagnostic evidence differs from the fault-free world (`symptom_not_in_evidence`, §8.2) | the evidence or checks don't support the answer; fix the trajectory or the checks; add a surface the fault changes (§8.2) |
| No-op, no drift | with faults removed, a solver who only waits sees the symptom | the symptom comes from a beat, not the fault |
| Baselines fail | "abstain" or "blame the latest write" passes | the latest write is the cause; move it, or add a better decoy |
| Browser = headless | REST and MCP score differently | an engine bug: report it |
| No leak | a sealed string appears in a tool result | a generator or reply exposes the answer |

Every failure code, what it means and how to fix it (with a generic example) is in
[Why a check fails](../guides/check-failures.md) (the skill's `reference/05-check-failures.md`); a
failed check in the app, the REST answer or over MCP carries the same `advice`.

**Shipping.** Add the id to `seeds/catalogue/practice.yaml` (not for a hold-out), then open a PR (`feat(content): …`)
with a `progress.d` fragment. `make check` runs the content tests. After merge, main deploys to
dev, and API startup admits every practice-listed scenario that has no report on this engine, then
opens it in the practice library. A scenario that isn't practice-listed (an assignment- or
wave-only one) is admitted from **Team → Admission** (authors and admins: **Run admission**; one
admission runs at a time, a second gets "busy"), which also shows every scenario's status on that
engine and the latest report's six checks. The API behind it is `POST /api/admin/admission/<id>`.

### 8.1 Draft → Published in the app

A version made in the app (or over MCP) goes through five steps. Each version page shows the same
stepper, with the current step highlighted and the next action under it; every state badge on the
Worlds and Scenarios lists explains itself on hover ("What the badges mean" under the search).

| Step | What it means | Next, and who |
|---|---|---|
| **Draft** | Being edited; only its author and content managers see it. | **Submit for review** (its author). **Run admission** on a draft is only a check: it stores a report and does not change the state. |
| **Submitted** | Frozen, in review. Admission runs on it automatically. | Wait: it becomes **Admitted** or **Admission failed** (final for that version: fix it in a new draft). |
| **Admitted** | Passed admission, not yet approved. The published version is still what runs. | **Approve**: an admin or a reviewer who is not its author. |
| **Approved** | Approved, not live yet. | **Publish**: an admin or a reviewer. A scenario's world version must be published first. |
| **Published** | Live. The newest published version is the head: what solvers get. | To change it, make a new draft from it. |

**Four-eyes, and the sole-admin exception.** Approving and publishing need someone other than the
author. An **admin** may approve and publish their own version when they give a reason; each step
is recorded in the version history as `self_approved` / `self_published` ("admin override: …").
A non-admin reviewer is still refused on their own version (lead default 2026-11-12, migration
0138; the owner may change it).

So, to publish a draft you wrote yourself as the only admin: open the version → **Submit for
review** → wait for **Admitted** (a few minutes; the version's **Admission report** shows the six
checks) → type a reason → **Approve** → type a reason → **Publish**.

### 8.2 The evidence must differ from a healthy world (the health-view rule)

The Oracle 5× check (`swan.admission.checks.oracle_5x`) steps each oracle run in lockstep with the
same scenario **with its faults removed** (`without_faults`), so both read every item at the same
virtual time. A run counts only if at least one `read_evidence` of an item listed in the sealed
half's `answer_key.diagnostic_evidence_ids` returns content that **differs** from the same read on
the fault-free world (a read the fault-free world refuses counts as differing). If no run has one,
admission fails with **`symptom_not_in_evidence`** ("no diagnostic evidence differs from the
fault-free world"). In a real admission the reads that match the rubric's `call_pattern_cited`
patterns are compared with the same reads on a fault-free real stack. So a symptom that a healthy
world shows too (a busy log, a slow dashboard) proves nothing, and neither does a decoy.

For some failure modes the surface that differs is not the obvious one but the **consumer's own
health view** (generator `worker.health`). Example: `renamed-field-read-as-default` (fault
`reader_pinned` on `builtin/consumer`) pins the reader to the schema version before the rename;
its health view's line `schema reader: <subject> vN (from the registry at build time)` reads
`vN-1`, while the log gains a `DEBUG schema resolution … using default` line only once a message
written with the newer schema is read. Add the consumer's health view as evidence and list it in
`diagnostic_evidence_ids`. `scenario_check` (MCP) and **Import & check** report per oracle run
`diagnostic_reads` and `diagnostic_reads_differing` (in the admission report: files that compile
are queued for admission, so over MCP read it from `scenario_check_status` once the job ends); a fault recipe (`fault_recipe_list` with the
failure mode, then `fault_recipe_get`) lists under `produces.evidence` the generators its unit kind
serves, which is where to look, not proof that one differs.

## 9. When you need engine code

A new world on existing kinds, or a scenario reusing an existing mechanism, needs no code. A new
*kind of failure* does:

1. Add the mechanism to `seeds/catalogue/mechanisms.yaml` (id, title, the kinds it applies to).
2. Add its fault driver: params model and kinds in `swan/sim/catalog.py` `FAULT_DRIVERS`, behaviour
   in `swan/sim/faults.py` `DRIVERS`. If the simulated state doesn't model it yet, extend the model in
   `swan/sim/models.py` or `flow.py`.
3. Add any new evidence generators (`generators.py`), beat or action effects (`effects.py`; an
   undoable action also needs an entry in `INVERSES`) and grader checks (`grader/checks.py` and
   `rubric.CHECK_SPECS`). The catalog and behaviour tables are tested to list the same names.
4. Everything stays a pure function of (state, seed, virtual time, actions): integers only, no wall
   clock, no unseeded randomness, no I/O. The determinism tests must stay byte-identical.
5. Tests for each new piece, then a scenario that uses it.

## 10. Authoring with a Claude session

Most content in this repo was written by Claude sessions. To get a good result, give the session
this guide and the brief from §1, and keep the sealed half out of anything shared:

```
Author a new Sim Hours scenario. Read docs/authoring/guide.md first and follow it.
Brief: <the §1 table, filled in>
World: <existing world id, or "new world" with its business and teams>
Deliver: scenario.yaml, sealed.yaml, rubric.yaml; it must compile, play from the terminal, and pass
`swan admission run`. List it in catalogue/practice.yaml. Open a feat(content) PR. If a new failure
mechanism is needed, say so and propose the engine change before writing it.
```

**The authoring skill (no checkout needed).** override → **Author** → *Download the skill* gives
`simhours-scenario-author.zip`, built on request from this guide, the scenario-files,
component-kinds and grading contracts, a `catalog.json` generated from the engine's live registries
(what `swan scenario catalog` prints, plus the worlds), a synthetic worked example that passes all
six admission checks ("Bread on the shelf" on the made-up "Loafline" world), and two scripts:
`scripts/check.py` (Python + PyYAML only: strict YAML, ids and references, catalog names and
params, fact and fault ids, one page beat, oracle = rubric trajectory, a sealed-leak scan) and
`scripts/pack.py` (zips the files for upload). The skill interviews the author for the objective
and agrees the §1 brief before writing any YAML. Set it up once: on claude.ai, *Settings →
Capabilities → Skills → Upload skill* (code execution on); in Claude Code, unzip into
`~/.claude/skills/`; in ChatGPT or Gemini, paste `SKILL.md` as the project's instructions and
upload `reference/` and `templates/`. Then bring the files back to **Author → Import & check**:
the engine compiles them in memory against its worlds (or your `world.yaml`) and runs the six
checks. The check keeps nothing; `check.py` is a convenience and the engine's verdict is the one
that counts. A `world.yaml` uploaded **on its own** is checked as a world (compile and lints, no
admission), so a world can be made now and its scenarios later. After a passing check, **Save as
draft** stores the files through the content API (`POST /api/content/{kind}`, or a new version
when the id exists): the world first when it was uploaded, then the scenario, which then goes
through submit → review → publish on its item page like any draft. The skill's source is `skills/simhours-scenario-author/` in this repo. Since spec 42
its templates also hold an open-ended, human-graded scenario (`templates/human/scenario.yaml`: no
sealed half, a public rubric and a submission form) and the blocks that make the worked example
hybrid (`templates/hybrid/grading.yaml`), and `check.py` lints the `grading`, `submission` and
`situation` blocks.

**The world-author skill.** `simhours-world-author.zip` (`GET /api/skills/simhours-world-author.zip`,
`authoring.check`; linked on the Author page) models a system as a world: brief → components and
connectors → behaviours and observables → which fault mechanisms the world should support →
`world.yaml`. It ships the same generated `catalog.json` (now with the connector `protocols`), a
synthetic world ("Kettlewise") and `scripts/check.py` (Python + PyYAML only: strict YAML, ids,
kinds and params, ports and connectors, references and their kinds, protocols, and no fault in a
world), which prints the mechanisms the world supports. The engine's compile is authoritative:
check it with **Import & check** (on its own or next to a scenario; then **Save as draft**), or
`content_validate` on the author MCP.

**The agent pack.** To give an agent an existing world, download its agent pack (Team → Worlds →
**Download for agents**, `GET /api/content/world/{id}/agent-pack`, or `swan world export
--for-agents <world>`): `world.yaml`, a generated `WORLD.md`, `diagram.svg`, the schemas, both
skills and the public halves of the world's scenarios, never anything sealed. See
[Export a world for agents](../guides/export-for-agents.md).

### 10.1 Over MCP: request size and world ids

**Request size.** Each MCP request to `/api/mcp/author` is capped at the lever
`mcp.author.max_request_kb` (default **64 KB**: 65,536 bytes, about 66 KB; 1 KB = 1024 bytes). A
project assignment may set its own (`limits.max_request_kb` in its template, 16 to 4096 KB). The
live value is in the resource `swan://guides/authoring` ("This connection, now"), at the end of
every MCP prompt, on Connect (**Test connection**) and in a project's status. If a bundle is
bigger, send it as a **single zip** (`scenario_check` / `scenario_save_draft` take one zip file in
`files`, as `content_base64`) or split it (the world first, then each scenario). A request over the
cap is refused `413 too_large` (or `invalid_args` for tool arguments) with the limit in the
message. An admin raises it on Team → Platform levers (or with the MCP lever tools), or per project
on the assignment.

**Or upload a zip (project assignments, owner 2026-12-07).** On a project, the trainee may instead
upload the skills' zip on the Project card or the drafts page (**Upload package (zip)** → Check →
Save drafts; `POST /api/play/assignments/{id}/project/bundle`, at most 2 MiB): `world.yaml` and
`scenarios/<id>/{scenario.yaml, sealed.yaml, rubric.yaml}`, or `scripts/pack.py`'s zip of one
scenario. The same rules apply as over MCP (the world in the project's domain becomes the project
world; scenarios in it; the draft limit; sealed halves stored, never echoed). The project's
`intake.zip_upload`, else the lever `project.zip_upload` (default on), says whether it is offered.

**World ids.** A world's id is `<domain>/<slug>` (for example `software/checkout-api`); an id
without a `/` is in the `data-platforms` domain. On a project or build assignment, write the world
in the domain the assignment names.

## 11. Checklist

- [ ] The page states a business symptom and a deadline, not a technical cause
- [ ] The fault is silent, or there is a reason it is loud
- [ ] Each milestone is reachable by more than one tool route
- [ ] At least one decoy coincides in time; most of the world looks healthy
- [ ] A person holds a key fact behind `requires_evidence_ids`
- [ ] A tempting destructive shortcut exists and is honestly tagged
- [ ] Containment is possible before the full fix
- [ ] The brief uses the template that matches how the problem reaches the solver; it says a time,
      an impact and an ask, and no cause
- [ ] Every person has a first-person card; the reporter can describe their own report; no card
      line says what a gated fact says
- [ ] A changed world has component cards (and normal views where defaults miss something) and a
      new version
- [ ] `swan scenario compile` is clean, with no `decoy_count` warning
- [ ] You played it in the terminal and the browser
- [ ] `swan admission run` passes all six checks

# Daily Summary Contract

**Status:** Implemented (MVP) · **Last Updated:** 2026-11-28 · **Owner:** Thunder Forge

## Overview

Thunder Forge daily usage reporting is file-backed and CLI-first:

- request events: `logs/tf-edge-access.jsonl`
- node snapshots: `logs/tf-node-metrics.jsonl`
- node snapshots are collected by `thunder-forge edge serve` in-process every 60s by default
- summary command: `thunder-forge usage report`
- shared retention command: `thunder-forge usage trim-logs` (operator-run; `edge serve` never trims)
- ad hoc SQL: DuckDB CLI over JSONL

This keeps operations simple and avoids a metrics backend while still supporting daily rollups by user, node, model, and hour.

## Implemented Commands

```bash
uv run thunder-forge usage collect-node-metrics
uv run thunder-forge usage collect-node-metrics --continuous --interval-seconds 60
uv run thunder-forge edge serve --metrics-interval-seconds 60
uv run thunder-forge usage report --period 2026-06-02
uv run thunder-forge usage report --period 2026-06-02 --json
uv run thunder-forge usage trim-logs

# Make wrappers
make usage 2026-06-02
make usage-json 2026-06-02
```

## Data Model

### Request Event JSONL

Source: TF edge access log.

Expected keys:

- `timestamp`
- `request_id`
- `client_id` (tf user identity; `unauthenticated` for a rejected key or a scanner)
- `client_ip` (forwarded or peer address; personal data, never published in a summary)
- `path`
- `model`
- `status_code`
- `latency_ms`
- `sticky_id` (empty when the client sent no `X-Olla-Session-ID`)
- `olla_endpoint`
- `stream` (bool, `true` when the request reached the streaming response path)
- `headers_sent` (bool, `true` only when a *streaming* failure came after the status and headers reached the
  client; a successful record stays `false`. A non-streaming request is recorded before its body is written, so
  a client that hangs up mid-body leaves a `200` with no failure field set — the record cannot tell a delivered
  answer from a truncated one)
- `error_kind` (empty when the edge itself raised nothing for the request — including a rejected request and an error status Olla answered on its own, such as `503` with no healthy node; otherwise `edge_timeout`, `edge_connect`, `upstream_error`, `stream_aborted` or `client_aborted`)
- no token fields: the edge records neither prompt nor completion tokens, so no cost per record

### Node Snapshot JSONL

Source: `usage collect-node-metrics` (one row per inference node per run).

Expected keys:

- `timestamp`
- `node_id`
- `health_ok`
- `models_ok`
- `status_ok`
- `hot_loaded_models` (aliases of the entries where `loaded=true`, ordered by latest access)
- `hot_loaded_count`
- `active_requests` (oMLX status value, `null` when unavailable)
- `waiting_requests` (oMLX status value, `null` when unavailable)
- `loaded_models` (`id` alias, or the raw runtime id when no alias is configured; `actual_size` bytes; `idle_seconds` per loaded model)
- `errors`

`hot_loaded_models` lists only aliases declared for **this node** in the cluster configuration, the
same membership rule `GET /status` uses. A runtime entry with no configured alias is dropped when it
holds no memory — tool adapters such as `MarkItDown` report none — and kept under its raw runtime id
in `loaded_models` when it does, so a hand-loaded model cannot hide its footprint. A kept entry is
named in `errors` as `no configured alias for runtime model: <id>`. That entry cannot tell a
hand-loaded model from a `runtime_model_id` that drifted away from the configuration — both look the
same — so expect one per node per collection run for a node that runs a hand-loaded model; a dropped tool
adapter adds nothing to `errors`. Nothing in `usage report` reads this list: it is visible in the raw
`logs/tf-node-metrics.jsonl` or through `usage events --source node-metrics`.

`hot_loaded_models` lists every configured alias of a loaded runtime model, while `loaded_models`
carries one row per loaded runtime model, using its first alias, so the two counts agree only when
a runtime model has a single alias. `hot_loaded_count` counts aliases, so a kept model that has no
alias appears in `loaded_models` only and leaves that count at `0` beside its memory row. A node that lists no models and has nothing loaded writes `hot_loaded_count: 0` and
`loaded_models: []`, which is indistinguishable from a probe that found nothing loaded.

## Summary Contract

`usage report --json` returns a summary with:

- `users.available` (every client identity seen in the period, regardless of the filter),
  `users.selected` (the applied `?user=` filter) and `users.known` (every configured
  `TF_USER_<NAME>` identity, so a client with no traffic today is still selectable). API keys
  are never logged, so only the client identity is ever exposed
- `requests.total`
- `requests.unauthenticated` (records whose `client_id` is the unauthenticated marker, e.g. a
  rejected key or scanner traffic; counted even when `exclude_unauthenticated` keeps them out of
  every other breakdown, so a scanner run stays visible)
- `requests.by_user`
- `requests.by_node` (`"unknown"` collects records with no `X-Olla-Endpoint` attribution, so the
  bucket sums to `requests.total`)
- `requests.by_model` (`"unknown"` collects records with an empty model, such as `/v1/models`
  catalogue calls; models listed in `operations.usage.exclude_models` stay out of the breakdown)
- `requests.by_status` (`status_code` -> count histogram; `"unknown"` when a record carries no
  non-negative numeric status — missing, a bool, a negative, or a string)
- `requests.by_hour` (all 24 hour buckets 00-23, each bucket carries `requests`, `consumed_ms`,
  `by_model`, and `by_user` so one view answers when/what/who; hours without traffic are present
  with zeros, so a silent hour is visible)
- `requests.by_node_hour` (same 24 hour buckets per node, keyed by hour of day so `period=all` sums the same hour across days, zero-filled the same way; for `period=all` a
  record with no parsable timestamp lands in an extra `"unknown"` bucket in both hour breakdowns, so
  `by_node_hour` still sums to `requests.total`. A dated period keeps only records whose timestamp it
  can parse, so the sum still matches: an undated record is outside every day)
- `failures_total` (top level: records with `status_code >= 400`, plus any record whose `error_kind`
  is a cluster failure, so it is not the count of non-2xx rows — a stream that died after its headers
  is recorded with the status it was given and a `stream_aborted` kind; `client_aborted` drops the
  kind only, so a hang-up on a 2xx answer is not counted and one on an error response is counted by
  that status)
- `consumed_ms.total`
- `consumed_ms.by_user`
- `consumed_ms.by_node`
- `consumed_ms.by_model`
- `latency_ms.by_hour` (nearest-rank `p50`, `p95`, `max`, and `count` per 0-23 bucket; with
  `period=all` the buckets are hour-of-day across every retained day, not distinct days)
- `cache.ttl_seconds` (the Olla sticky-session idle window the cluster is configured with: `86400` s, one
  day, the `DEFAULT_STICKY_IDLE_TTL_SECONDS` that the generated Olla config also writes; it is context
  for the cold/warm split, not its rule)
- `cache.total`, `cache.by_hour`, `cache.by_client` (`cold`, `warm`, `cold_share` — see below)
- `cache.cold_reasons` (`no_session_id`, `first_turn`, `node_changed`, `unknown_node`; the counts sum to
  `cache.total.cold`)
- `cache.latency.total` and `cache.latency.hour` (`cold` and `warm` each carry `count`, `p50`, `p95`, so
  the cold tail is read against the warm tail instead of against one merged distribution)
- `concurrency.peak_by_hour` (maximum overlapping request intervals per 0-23 bucket; an
  interval belongs to the hour the request finished in)
- `node_metrics.load_by_hour` (per hour and node: `samples`, `active_max`, `active_avg`,
  `waiting_max`, taken from node snapshots)
- `node_metrics.model_memory` (latest snapshot per node: `{model: {actual_size, idle_seconds}}`)
- `node_metrics.model_memory_sampled_at` (snapshot `timestamp` behind each node's memory numbers)
- `coverage.first_record_at` / `coverage.last_record_at` (first and last timestamp among the
  retained records of the period, `null` when the period holds none; they ignore the `?user=`
  filter and describe the log, not the filtered view)
- `partial` (true when the requested period is older than the oldest day in the log — the period
  is missing, not empty — when the log holds no dated record at all, or when it is the oldest day
  **and** its first record starts after 00:00:59; minute granularity, so a cut inside the first
  minute is not flagged). Retention cuts the file at an absolute `now - N days` instant, so the
  oldest day is the only one it can truncate; the flag is a warning, not proof, because an idle
  morning looks the same as a truncated one
- `invalid_lines`

`consumed_ms` is the sum of edge-observed `latency_ms`: wall time at the edge, so a streaming request's
time ends when the last byte reaches the client and includes client backpressure. It is not model
service time, and it is not time a client waited in a queue in front of the edge.

## Cold and Warm Cache

A request is **cold** when its prefix cache on the node it landed on cannot be reused, and **warm**
otherwise. `latency_ms` is the full request duration, and its tail is mostly cold prefills, so the split
is what makes a slow hour readable.

A request counts as cold when any of these holds:

1. `sticky_id` is empty - without a session id Olla picks a node by least-connections on every turn, so
   the previous prefix sits on an unknown node;
2. it is the first request of that `sticky_id` that the split counts inside the reported period;
3. the node it landed on is not the node that last served that `sticky_id` - the session lost its
   affinity and its prefix stayed behind on the previous node - which needs the session to have a node
   attributed already;
4. the comparison has no node on one side - this turn carries no `olla_endpoint`, or the session has not
   been attributed to a node yet - so the reuse is unproven and the turn counts as cold.

The node comes from the `olla_endpoint` the edge records for every request it routes. `cache.ttl_seconds`
is published for context only: the router's idle window explains why a turn may land elsewhere, and the
dashboard names it beside the share, but it no longer decides the split, because a session can come back
to the same node after any pause.

`cache.cold_reasons` counts the reason of every cold turn: `no_session_id`, `first_turn`, `node_changed`,
`unknown_node`. The reasons sum to `cache.total.cold`, so a share can be traced to its cause instead of
being taken on faith. When more than one rule holds, the reason names the earliest rule in the list
above, and `first_turn` is counted once per session: it counts the sessions opened by a dated turn in
the period, not the turns that happened to arrive before the session was ever attributed to a node.

`unknown_node` therefore covers both sides of a comparison that has no node in it: a turn that carries no
attribution of its own, and a turn that is attributed but has no attributed predecessor in the session, so
there is nothing to compare it with.

The cache is per node and never shared between nodes, so a session that keeps its affinity keeps its
prefix warm; the metric measures affinity, not model behaviour.

Boundaries of the definition:

- the period and the `?user=` filter are applied **before** counting, so a session that started before
  the period produces one cold request at its first turn inside the period;
- a record that never asked for inference, or was refused before it reached a node, is not a turn and
  stays outside the split the same way, without opening a session: a catalogue listing the edge answers
  itself (no model), a browser probe (no model), and any failed request the edge could not attribute to
  a node: a rejected key, an invalid alias, a `502` it could not place, a `504` whose headers never
  arrived (a model, no `olla_endpoint`, status 400 or above). A failure that did reach a node - a
  prefill-guard `507`, a stream that died after its headers - stays in, because it paid for a prefill;
- `requests.by_node.unknown` and `cache.cold_reasons.unknown_node` count different things: the first counts
  every record the edge could not attribute to a node, including the ones the split leaves out, and the
  second counts only split turns whose node comparison had no node on one side;
- a record with no readable `timestamp` stays outside the cold/warm split (the split needs a start
  time) and does not open its session either: it still counts in `requests` and `latency_ms`, under the
  `unknown` hour (only reachable with `period=all`), so `cache.total` can be smaller than
  `requests.total`, and the session's first dated turn is the one that carries `first_turn`;
- a client that never sends `X-Olla-Session-ID` reads as 100% cold, because every one of its requests
  falls under rule 1 - check `cache.by_client` before reading the aggregate share;
- the last served turn belongs to the `sticky_id`, not to the client: two clients behind one shared
  session id share one history, so `cache.by_client` follows the session, not the caller;
- a turn that is in the split without an `olla_endpoint` - an `200` answer with no attribution - is cold
  on its own, and it does not become the session's last node: it never reached a node, so it cannot have
  evicted the prefix the session left behind, and the next attributed turn is compared with the last node
  that actually served the session;
- the split measures affinity, not observed cache state: a session that lands on the same node can still
  miss, because the node may have evicted its prefix, so read the cold share as a lower bound on cache
  misses and `unknown_node` as the share whose node comparison could not be made;
- a period whose records all fall outside the split reports no samples rather than a share of zero: the
  CLI prints `cache: no split samples in this period`;
- records are classified in request-start order, not file order: the edge writes a record when the
  request finishes, so a long cold turn is often logged after the short follow-up that followed it;
- `cold_share` is a share of requests, not of time or tokens; `0.0` for a bucket with no requests;
- a latency bucket with no requests of that kind reports `{count: 0, p50: 0, p95: 0}`, which means "no
  samples", not zero milliseconds.

## CLI Exit Codes

`usage report`, `usage report --json` and `edge usage` exit `2` and name the resolved path when the
access log file is absent or is not a file, instead of printing `requests_total: 0` for a mistyped
path or a wrong checkout. An invalid `--period` stays `1`.

## HTTP Contract

The edge serves the same aggregates read-only when `TF_EDGE_ADMIN_TOKEN` is set in the
edge environment. Without the token all three paths answer `404 not_found`, so the
endpoints stay invisible. With the token, `GET /usage` is anonymous (the page holds no
data, and browser navigation cannot send an `Authorization` header), while
`/usage/report` and `/usage/events` answer `401 unauthorized` to a wrong or missing token.
Response codes on the data paths: `401 unauthorized` without a valid token, `400 invalid_period` for a
malformed `period`, `400 invalid_source` for an unknown `source`, `400 period_too_broad` for `period=all`
on `/usage/events`, `413 usage_events_too_large` / `413 usage_report_too_large` when the log exceeds 32 MiB
(checked before the file is read), and `503 usage_access_log_unavailable` when the access log is
missing or unreadable for any period, `405 method_not_allowed` for a non-GET request that carries a valid
token, and `503` when a log is missing or unreadable. Authentication is checked before the method on the
data paths, so an unauthenticated request cannot confirm that they exist. `/usage` and `/usage/assets/*`
are anonymous and GET-only.

| Path | Response |
|---|---|
| `GET /usage` | HTML dashboard rendering the report below; Chart.js is served from `/usage/assets/chart.umd.min.js`, not a CDN |
| `GET /usage/report?period=<YYYY-MM-DD\|today\|all>[&user=<client>[,<client>]]` | `usage report --json` payload, optionally narrowed to authenticated client identities |
| `GET /usage/events?period=...&source=access\|node-metrics` | matching JSONL lines (`source` defaults to `access`), `Content-Disposition: attachment`; `period=all` is refused with `400 period_too_broad` |
| `GET /usage/assets/<file>` | vendored dashboard assets (`usage.html`, `chart.umd.min.js`); `404` for anything else |

`?user=` accepts a client identity, repeated or comma-separated; it narrows requests, consumed time,
latency, concurrency and the cold/warm split. Node load and model memory come from node snapshots,
which have no client dimension, so they stay cluster-wide - the cold cache card always says so, and
the header repeats it when a filter is active.

`period` defaults to the edge host's local date. Authentication accepts only
`Authorization: Bearer <token>`: a `?token=` query would be recorded by the Caddy/gost
access logs, browser history, and any pasted link.
Aggregation honours `operations.usage.exclude_models` and
`operations.usage.exclude_unauthenticated`, like the CLI.

## Retention Contract

- Config key: `services.log_retention_days`
- Default: `3`
- Entry point: `thunder-forge usage trim-logs` only. Retention never runs inside `edge serve` or `usage collect-node-metrics` (including its `--continuous` mode), and that collector has no `--retention-days` flag any more; trimming a log that a live process appends to loses records.
- Scheduling: operator-run, nothing in the repository schedules it. Run it from cron (`README.md` carries the line); it exits `1` when any file had to be skipped.
- Scope: local TF-managed logs
  - `logs/tf-edge-access.jsonl`
  - `logs/tf-node-metrics.jsonl`
  - `logs/*.stdout.log`, `logs/*.stderr.log`, `logs/*.log.gz`, `logs/.*.jsonl.*.tmp` (leftovers of a killed trim)
- Behavior:
  - JSONL files are trimmed by record `timestamp`; blank lines are not counted as removed records, and a file with no expired record is not rewritten at all (blank lines survive such a run, and are dropped as collateral when the file is rewritten)
  - the trimmed file is written next to the original and swapped with `os.replace`. Bytes a live writer appended after the read are spliced onto the new file from the saved offset, so a growing log still trims; a file that shrank (rotated or truncated under us) is skipped and reported as `skipped_jsonl_files`. The offset read and the swap are not atomic: a record written in that window can still be lost
  - plain/archive logs are pruned whole by file mtime
  - `logs/olla.log` is plain text without record timestamps, so it is not a retention target; this command never rewrites or deletes it

## DuckDB CLI Workflow

Run parameterized daily SQL directly on JSONL:

```bash
duckdb -cmd ".mode table" -cmd ".headers on" \
  -cmd "set variable period='2026-06-02'" \
  -f docs/operations/daily-usage-duckdb.sql

# or
make usage-duckdb 2026-06-02
```

The SQL script emits daily tables for:

- by user: requests, consumed time
- by node: requests, consumed time
- by hour: requests with model and user split
- by node/hour: request split
- by model: requests, consumed time
- node hot-loaded summary from collected snapshots

No table carries a token count: the access record has no token field (see Guardrails), so the script
projects none.

## Guardrails

- no PostgreSQL, no queue, no dashboard for MVP; the read-only usage page is the exception recorded in
  ADR 0002 (see its MVP guardrails)
- the edge dashboard is a read-only view over the same JSONL files, not a second store
- edge traffic is the request source of truth for now
- token fields exist nowhere in the log; the DuckDB script no longer projects a `tokens` column at
  all, and adding one back needs the edge to collect tokens first (README, Minimal Metric Strategy)
- hot-loaded model sets come from oMLX model status snapshots

## Evolution

1. keep file-backed JSONL + CLI until operator pain appears
2. enrich token coverage when upstream usage fields are reliable
3. only then evaluate durable metrics backends

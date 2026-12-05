# Usage Reporting in Depth

Field reference, failure semantics, coverage flags, and ad-hoc analysis. The exact contract lives in [daily-summary-contract.md](daily-summary-contract.md).

## Daily Usage Reporting

Thunder Forge now has a file-backed daily usage workflow designed for KISS/DRY/YAGNI operation:

- Request events come from `logs/tf-edge-access.jsonl`.
- Node snapshots (health + hot-loaded models) come from `logs/tf-node-metrics.jsonl`.
- Daily rollups are produced by the TF CLI and can also be queried with DuckDB CLI.
- Shared log retention is controlled by `services.log_retention_days` in `tfconfig.yaml` (default: `3`) and
  is applied only by an operator-run `make usage-trim`. Nothing schedules it for you; the hourly line below
  is the whole of the automation, and a skipped file exits `1` so the wrapper notices:

  ```cron
  0 3 * * * cd /mnt/samsung/thunder-forge && make usage-trim >> logs/usage-trim.log 2>&1 || logger -t tf-usage-trim "log retention skipped a file"
  ```
- Retention is operator-only: neither `edge serve` nor `usage collect-node-metrics` (including `--continuous`) trims logs while requests are appended, so the command below is the single entry point. `edge serve` prints `log_retention: on_demand (thunder-forge usage trim-logs)` where it used to trim at startup, and `usage collect-node-metrics` lost its `--retention-days` flag along with the trim it used to run.

TF edge now collects node metrics in-process every 60 seconds by default, so no separate metrics process is required.

Manual collector commands remain available for diagnostics:

```bash
uv run thunder-forge usage collect-node-metrics

# continuous collector every minute
uv run thunder-forge usage collect-node-metrics --continuous --interval-seconds 60
```

Edge serve flags for this behavior:

```bash
uv run thunder-forge edge serve --metrics-interval-seconds 60
uv run thunder-forge edge serve --no-collect-node-metrics
uv run thunder-forge edge serve --timeout 300  # default 180, minimum 125; upstream Olla I/O timeout in seconds. Flag only: there is no tfconfig key, the generated LaunchAgent does not pass it, and `make restart` rewrites the plist, so a hand edit is lost.
```

### Edge access log fields

Every `logs/tf-edge-access.jsonl` row records `timestamp`, `request_id`, `client_id`, `sticky_id`, `model`, `path`, `status_code`, `latency_ms`, `client_ip`, and `olla_endpoint`, never the API key or request content. Three failure fields separate cases that one `status_code` cannot express:

| Field | Meaning |
|---|---|
| `stream` | `true` when the request reached the streaming response path (a rejected request never gets far enough to be known as streaming) |
| `headers_sent` | `true` only when a streaming failure came after the response status and headers reached the client, so the client holds a partial answer; a successful record stays `false`, and a non-streaming request is recorded before its body is written, so a client that hangs up mid-body leaves a `200` with no failure field set |
| `error_kind` | Empty when the *edge* raised nothing for this request, otherwise one value from the closed vocabulary below. An error Olla itself answered (a `502`/`503` because no node is healthy) keeps an empty `error_kind`: it is visible in `status_code` only |

`error_kind` vocabulary:

- `edge_timeout` — Olla did not answer within the edge timeout (`status_code: 504`).
- `edge_connect` — Olla was unreachable or the connection dropped before headers (`status_code: 502`).
- `upstream_error` — any other upstream transport or protocol failure (`status_code: 502`).
- `stream_aborted` — the stream died after `headers_sent: true`. `status_code` keeps the cause (`502` or `504`) and this value says the client holds a partial answer.
- `client_aborted` — the client disconnected mid-stream (best effort). `headers_sent: false` means it hung up before the response headers were written, so nothing reached it.

A timeout that happens after the headers were sent keeps `status_code: 504` with `error_kind: "stream_aborted"`: the status names the cause, `error_kind` names what the client received.

Manually run shared log trimming across edge access logs, node metrics, and local service logs:

```bash
uv run thunder-forge usage trim-logs

# optional override
uv run thunder-forge usage trim-logs --retention-days 7
```

What the command touches:

- `logs/tf-edge-access.jsonl` and `logs/tf-node-metrics.jsonl` are trimmed by record `timestamp`. The kept records go to a temp file that is swapped in with `os.replace`, and the swap is abandoned when the source changed since it was read: a file that grew under a live writer is left intact and reported as `skipped_jsonl_files`. The check and the swap are not one atomic step, so a writer that already holds the file open can still land a record in the replaced inode.
- `logs/*.stdout.log`, `logs/*.stderr.log` and `logs/*.log.gz` are pruned whole once their mtime is older than the retention window.
- A file that changed during the run is left alone and named in a `Warning:` line on stderr, so a scheduled trim that could not run says so instead of reporting a quiet zero.
- `logs/olla.log` is plain text without record timestamps, so it is not a retention target and is never rewritten or deleted.

Print daily summary from structured logs:

```bash
uv run thunder-forge usage report --period 2026-06-02
uv run thunder-forge usage report --period 2026-06-02 --json

# or
make usage 2026-06-02
make usage-json 2026-06-02
```

Alert on recent failures from the same access log:

```bash
uv run thunder-forge usage check
uv run thunder-forge usage check --window 1h --max-failure-rate 0.02 --min-requests 20
uv run thunder-forge usage check --window 15m --include-client-errors --json

# or
make usage-check 15m
```

`usage check` reads the log resolved from `services.edge.access_log` (default `logs/tf-edge-access.jsonl`),
or `--access-log <path>` (which needs no `tfconfig.yaml` beside the copy), keeps the records whose
`timestamp` falls inside `--window` (default `15m`;
suffix `s`, `m`, or `h`), and compares the failure ratio against `--max-failure-rate` (default `0.05`).
A record counts as a failure when `status_code >= 500`, when `--include-client-errors` widens the floor
to `>= 400`, or when it carries a cluster `error_kind` — the same `error_kind` rule `usage report` counts
with, so a stream that died after its headers (`502`/`504` with `error_kind: stream_aborted`) is a
failure here too. A `client_aborted` row drops the kind only: a hang-up on a 2xx answer is not a
failure, one on an error response is counted by its status, which is the client's own doing. A row
with no usable `status_code` is not a request here, so its `error_kind` cannot count either, while
`usage report` still counts that row and its cluster failure.
`--max-failure-rate` is a ratio (`0.05` is
five percent) and is rejected outside `0…1`. Below `--min-requests` (default `5`) it reports
`insufficient data` instead of breaching — unless every request that did arrive failed, which is an
outage, not a small sample.

`--json` prints one object: `window_seconds`, `requests`, `failures`, `failure_rate`, `threshold`,
`min_requests`, `breached`, `insufficient_data`, `stale`, `statuses`, `log_path`, `checked_at`,
`newest_record_at`. The last one is the newest record in the whole log, outside the window too.

`--max-staleness` turns silence into a breach: when the newest record is older than that (seconds,
minutes or hours, like `--window`), the edge stopped writing and no request failure can show it. Pick it
longer than the quietest night this cluster has, or leave it off; `8h` is the cron example's choice.

Each run reads the whole log file in memory, whatever retention has left; at a few thousand records a day
that is milliseconds, and it is the reason a scheduled `usage trim-logs` matters.

Exit codes:

- `0`: healthy, or too few requests in the window to judge
- `1`: breach — the failure rate is over the threshold, or the log is staler than `--max-staleness`
  (`make usage-check` reports a breach as make's own exit `2`, so a wrapper that needs the three
  codes calls `uv run thunder-forge usage check` directly, as the cron line below does)
- `2`: operator error: a missing or unreadable access log, an invalid `--window` or `--max-staleness`, a `--max-failure-rate` outside `0…1`, or a negative `--min-requests`

Run it from a host that can read the log, for example every five minutes from cron:

```cron
*/5 * * * * cd /mnt/samsung/thunder-forge && uv run thunder-forge usage check --window 15m --max-staleness 8h >> logs/usage-check.log 2>&1 || logger -t tf-usage-check "usage check exit $?"
```

Summary dimensions include:

- by user (`tf_user`/`client_id`): requests, consumed time (`latency_ms` sum)
- by node (`msm1`-`msm4`): requests, consumed time, by-model split, by-hour split
- by model: requests, consumed time
- node hot-loaded model sets from collected node snapshots

Failure and coverage signals in the same summary:

- `requests.by_status`: histogram of `status_code` responses, and `failures_total` for `status_code >= 400`
  plus any row whose `error_kind` is a cluster failure, which is why the count is not the same as the
  number of non-2xx rows. `client_aborted` drops the cluster kind only: a hang-up on a 2xx answer is
  not counted, one on an error response is counted by its status, which is the client's own doing
- residual buckets keep the breakdowns honest: `requests.by_node["unknown"]` (no endpoint attribution),
  `requests.by_model["unknown"]` (empty model, for example `/v1/models`), and
  `requests.unauthenticated` (records carrying the unauthenticated marker, counted even when
  `operations.usage.exclude_unauthenticated` keeps them out of the other breakdowns)
- every breakdown sums to `requests.total` except the model ones, which still omit models listed in
  `operations.usage.exclude_models` by design
- `requests.by_hour` and `requests.by_node_hour` always carry all 24 hours, keyed by hour of day: with
  `--period all` the same hour of different days is summed into one bucket, so 16:00 is the total of every
  16:00 in the log, not one day's. An idle hour reads
  as a zero instead of vanishing; with `--period all` a record with no parsable timestamp
  lands in an extra `"unknown"` bucket instead of being dropped, while a dated period can only judge a
  record by the timestamp it lacks, so that record is left out
- `coverage.first_record_at` / `coverage.last_record_at` and `partial: true` when the period is older
  than the oldest day in the log (missing, not empty), when the log holds no dated record at all, or
  when it is the oldest day and its first record starts after the first minute, which is the day
  retention can truncate

Two things the summary deliberately cannot answer. The access log carries no token counts and no
first-token timestamp, so there is no cost per client and no "how long until the answer started"
figure; [Minimal Metric Strategy](#minimal-metric-strategy) lists the first-token timestamp still to
collect, and nothing collects tokens at all. `consumed_ms` is edge-observed `latency_ms`, not model
service time; `docs/operations/daily-summary-contract.md` carries the exact definition.

### Ad-hoc Analysis with DuckDB

For ad hoc SQL analysis, use DuckDB directly over JSONL:

```bash
duckdb -cmd ".mode table" -cmd ".headers on" \
	-cmd "set variable period='2026-06-02'" \
	-f docs/operations/daily-usage-duckdb.sql

# or
make usage-duckdb 2026-06-02
```

The `make usage-duckdb` default period is the local date (`date +%F`), matching the local offset
in each log record; pass `YYYY-MM-DD` to query another day.

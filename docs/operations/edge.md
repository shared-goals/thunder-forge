# Edge Auth and Status

Client keys, the admin token, build provenance, and the anonymous-vs-bearer `/status` split.

## Edge Users

TF edge API keys are local secrets stored in ignored `.env` lines named `TF_USER_<CLIENT>`. The suffix maps to a stable `client_id`, so `TF_USER_OPENCODE` authenticates requests as `opencode`:

```dotenv
TF_USER_OPENCODE=replace-with-long-random-key
TF_USER_HINDSIGHT=replace-with-long-random-key
```

Prefer generating keys instead of editing them by hand:

```bash
make edge-keys EDGE_CLIENTS="opencode hindsight"
```

`edge serve` loads all `TF_USER_<CLIENT>` entries and accepts requests with `Authorization: Bearer <api-key>`. The access log records the mapped `client_id`, model, endpoint, status, and latency, but never the API key. `edge smoke --client-id hindsight` reads that client's key from `TF_USER_HINDSIGHT`; `make edge-usage` summarizes the JSONL access log.

`edge serve` also resolves the build it is about to execute once at startup: the package version from `thunder_forge.__version__` plus the git commit of the checkout being run, read with one `git -C <repo_root> status --porcelain=v2 --branch -unormal` call that also decides whether the tree is dirty. An unavailable git or checkout publishes `commit: "unknown"` and `dirty: "unknown"` — read that as unknown, never as a clean tree — instead of blocking startup. A tree without `.git` — a deploy by `git archive`, tar or rsync — publishes `unknown` rather than the answer of an enclosing repository. A caller that supplies no build at all publishes the same `unknown` values. It prints a single `build: version=... commit=... dirty=<yes|no|unknown>` startup line, `GET /status` exposes the same values under a top-level `"build": {"version", "commit", "dirty"}` key, and `cluster status` prints the same line first, so a restart can be traced in the service log and matched to a deployment. Both git calls are capped at three seconds, so a wedged git costs up to six at startup and publishes `unknown`; it never hangs the listener. The commit is read from the checkout on the host that runs the edge, not from a built artifact.

The reverse proxy in front of the edge (Caddy on `rock`, reached through gost) must forward `/usage` and
`/usage/assets/*` to the edge port; that proxy config lives outside this repository.

Read-only usage endpoints stay disabled until `TF_EDGE_ADMIN_TOKEN` is set in the environment of `edge serve` — from the repo `.env`, which it loads, or the shell that started it, but not the launchd plist, whose environment every local process can read. With a token, `GET /usage` serves the browser dashboard, `GET /usage/report?period=<YYYY-MM-DD|today|all>` returns the aggregated JSON, and `GET /usage/events?period=...` downloads the matching access-log lines as ndjson. While the token is unset all three answer `404 not_found`. Once it is set, `GET /usage` serves the HTML page
anonymously - it carries no data and a browser navigation cannot send an `Authorization` header - while
`/usage/report` and `/usage/events` require `Authorization: Bearer <token>` (never a query token, which would
leak into proxy logs) and answer `401` without it.

### Status Endpoint

`GET /health` and `GET /status` stay anonymous. An anonymous `GET /status` is a liveness/version check:

- `ok`, `target`, `build` (version, commit, dirty — see below)
- `summary` with `inference_total`, `inference_healthy`, `loaded_models`, `readiness`,
  `latest_omlx_version` and `omlx_upgrade_hint`. A count, not a list: `loaded_models` is how many
  models are loaded across the cluster, and `loading_models` is not published. The load itself is
  still observable: `readiness` reads `partial` while a model loads, which is the signal a poller
  wants, and a bare count gave it nothing more
- per node `name`, `health`, `models`, `omlx_version`, `macos_version` and `served_models`; the
  gateway keeps `name`, `olla_version`, `latest_olla_version` and `upgrade`; cache nodes keep `name`
  and `macos_version`. No per-node model list: `hot_loaded_models` is ordered by `last_access`, so
  it would carry alias-level activity

An anonymous request also skips the probes only the full view needs: no SSH `sw_vers` per node and
no upstream release lookups, so `macos_version`, `latest_olla_version`, `upgrade` and
`summary.omlx_upgrade_hint` read `unknown`. One SSH `omlx --version` per inference node remains,
because the runtime version is part of the version check. `cluster status` without a token prints that
reduced payload as it is and does not fill the versions back in.
A `503` for an anonymous caller says only `status_unavailable`, without the failing host in the text.
Live client identities (`active_edge_requests`, i.e. who is generating against which alias right now),
live load (`summary.active_requests`, `waiting_requests`, `traffic_state`), memory turnover
(`recently_used_models`, `stale_loaded_models`, `recent_idle_threshold_seconds`), the per-node
`model_statuses` (`runtime_id`, `actual_size`, `idle_seconds`, `last_access`), node `host`,
`public_host` and `admin_url`, the top-level `health` block and per-node `errors` are only returned to
a request that carries `Authorization: Bearer <TF_EDGE_ADMIN_TOKEN>` - the same admin token as the
usage data paths. An invalid or
missing token is treated as anonymous: it never reveals the detail and never becomes an error on this route, so
liveness monitoring keeps working without credentials even when a token is configured. `thunder-forge cluster
status` (`make status`) sends the token when the repo `.env` has one and otherwise prints the reduced payload.

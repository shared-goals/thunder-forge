# Changelog

All notable changes to this project will be documented in this file.

## v0.3.0 - 2026-12-04

### Changed

- `edge usage` refuses a missing access log with exit `2`, like `usage report` and `usage check`, instead
  of printing a confident zero for a mistyped path.
- `edge usage`, `usage report` and `usage check` count a failure with one function instead of two rules
  written three times, and the record field set, the failure rule, the status coercion and the
  endpoint-to-node label have one implementation owner in `cluster/access_log.py`. No figure moves on a
  log the edge writes: a cluster failure always carries the status the edge classified (502/504) plus
  its `error_kind`, so the old `status_code >= 400` rule counted the same rows. The views part only on a
  hand-written or re-exported record: a `500.0` status is now a counted request and a failure
  everywhere, and a bool or a negative status is no status at all — `usage check` also leaves such
  a row out of its ratio, while `usage report` buckets it under `unknown` and `edge usage` counts it
  in `requests`. `latency_ms` is read through the same coercion: `10.5` is 10 ms in every view, and
  a bool or a negative latency costs the whole row (`invalid_lines`), where `edge usage` only drops
  the sample.
- The usage report measures cache affinity instead of inferring it from the router's idle window: a
  turn is cold when it has no session id, opens the session, landed on a different node than the one
  that last served that session, or carries no node attribution on either side. `cache.cold_reasons`
  names the cause of every cold turn, so "is the sticky window too short?" is answered by the payload
  rather than by a hand-written script over the raw log. `cache.ttl_seconds` is published as context,
  not as the definition. `cold_share` is not comparable with earlier periods: it no longer counts every
  turn after an idle gap as cold.
- The generated Olla config now keeps a sticky session pinned for a day (`idle_ttl_seconds: 86400`, was
  `600`): an ordinary pause between turns of one conversation must not cost the session its node, and with
  it the node-local prefix cache. Tail latencies on resumed sessions are the reason: on the live cluster 74%
  of the turns that followed a pause longer than ten minutes landed on another node and paid a cold prefill.
  The report's cold/warm split does not follow this value: it reads the node each turn landed on, so read
  the effect as the share of sessions that changed `olla_endpoint`, not as `cold_share`.
- Log retention is operator-run only: `edge serve` and `usage collect-node-metrics` no longer trim, and the
  collector lost `--retention-days`. `usage trim-logs` splices live appends instead of skipping a growing log,
  keeps owner and mode, follows symlinks, and exits `1` when a file had to be skipped.
- `usage collect-node-metrics` keeps a loaded model that holds memory in `loaded_models` under its raw
  runtime id when no alias is configured, and names it in `errors`; a zero-memory adapter is dropped
  silently. A node snapshot is no longer able to hide a hand-loaded model's footprint.
- Edge access records carry `error_kind`, `stream` and `headers_sent`, so a failure Olla never answered is
  distinguishable from one it did. `--timeout` cannot be set below the Olla connect plus backend budget
  (`OLLA_CONNECT_TIMEOUT_SECONDS` + `OLLA_BACKEND_TIMEOUT_SECONDS`, 125 s by default).

### Fixed

- The DuckDB recipes derive the node id from `olla_endpoint` the way the code does. `^([^-]+)-omlx-`
  could not match a node id that contains a hyphen, so `infer-03-omlx-live` and every label like it
  disappeared from the per-node queries. The recipes also say where they part with `usage report`:
  an unattributed row is dropped by the per-node queries and bucketed as `unknown` in the report,
  and the recipes count every client and model while the report honours `exclude_models` and
  `exclude_unauthenticated`.
- A byte that is not UTF-8 in a copied access log costs one `invalid_lines` instead of failing
  `edge usage` and the `cluster status` user enrichment with a decode error.

### Added

- Agent rules for the live cluster, the publication boundary and secrets, plus an executable release runbook
  in `docs/operations/release.md`.

## v0.2.0 - 2026-06-02

### Added

- Unified Thunder Forge v2 runtime stack across TF edge, Olla routing, and oMLX node runtime workflows.
- Cluster-level prepare/restart/smoke/status/sync command paths for gateway, cache, and inference roles.
- Native oMLX artifact preparation and sync workflows, including fabric-aware transport behavior.
- Usage reporting pipeline from JSONL logs, including daily summaries and DuckDB query support.
- Log retention tooling for shared operational logs.
- OpenCode and Hermes client-config generation based on assigned model aliases.

### Changed

- Role model standardized to gateway, cache, and inference operation paths.
- Operational defaults and model routing behavior are now centered on tfconfig-driven v2 config.
- Bootstrap/restart flows are hardened around narrow sudo/su escalation rules for operator-managed automation.

### Fixed

- Multiple reliability fixes for daemon bootstrap/restart behavior, remote cache artifact workflows, and edge client key prompting.

### Upgrade Notes

- Treat this as the second-generation milestone release.
- Review tfconfig.yaml roles, service defaults, and model placement before rollout.
- Run config lint, regenerate Olla config, then perform bootstrap/restart before smoke checks on migrated nodes.

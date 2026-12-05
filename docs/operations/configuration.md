# Configuration Reference

Every knob outside the [Start Here](../README.md#start-here) recipes: ports, operator defaults, and parameter sources.

## Service Ports

Thunder Forge service ports live in `tfconfig.yaml` under `services:`:

| Config key | Default | Service |
|------------|---------|---------|
| `services.olla.port` | `40115` | Local Olla router on the frontend host |
| `services.olla.version` | `v0.0.27` | Olla release used by `cluster prepare` |
| `services.olla.bin_dir` | `olla-bin` | Local Olla binary install directory |
| `services.edge.host` | `0.0.0.0` | TF edge bind address; use `0.0.0.0` for LAN clients, keep raw Olla private |
| `services.edge.port` | `40116` | Local TF edge OpenAI-compatible proxy |
| `services.omlx.port` | `8018` | Default oMLX node runtime port when a node runtime omits `port` |
| `services.omlx.gpu_memory_gb` | `null` | Host-wide GPU wired-memory ceiling in GiB; null/omitted means actual node RAM minus 3 GiB |
| `services.edge.access_log` | `logs/tf-edge-access.jsonl` | TF edge JSONL accounting log |
| `services.frontend.admin_user` | empty | Admin account used for frontend system-daemon sudo operations |

Explicit CLI flags such as `--port` still win over config defaults, and explicit `nodes.<node>.runtime.port` values still win over the shared oMLX default.

## Operator Defaults

Non-secret Make/CLI defaults live in `tfconfig.yaml` under `operations:`. `operations.smoke.alias` and `operations.smoke.client_id` let `make smoke <node>` run without model IDs in the Makefile; when `operations.smoke.model` is omitted, Thunder Forge resolves the backend runtime model id from the configured alias. `operations.sync.transport`, `operations.sync.timeout`, and `operations.sync.restart_runtime` drive `make sync <node>`.

## Config

Copy the tracked config example, then create/edit local files:

```bash
cp tfconfig.example.yaml tfconfig.yaml
touch .env
```

For TF v2, `tfconfig.yaml` is the local source of truth. `models.<id>` is the public alias and Thunder Forge model identity. Each model declares `runtime_model_id`, the id exposed by oMLX. Nodes declare which model ids they can serve with `nodes.<node>.models`, and Olla config generation derives endpoints and aliases from that placement. Temporary comparison aliases such as `memory-bf16` may be used for benchmarks, but they are not canonical role names.

Run `uv run thunder-forge config lint` before generating runtime/router config. It catches unknown model assignments, duplicate runtime model ids, benchmark-only placements, invalid runtime ports, and oMLX `0.0.0.0` exposure without `trusted_network: true`.

### Parameter Sources

- Cache artifact root: `.env` key `TF_CACHE_OMLX_MODELS_DIR`, default `~/.omlx/models`. Artifact `status`, `download`, and `sync` use this path on the cache execution host (local cache role or remotely dispatched cache role).
- Node oMLX process args: `tfconfig.yaml` under `nodes.<node>.runtime`. `type` and `port` are required; optional keys map directly to `omlx serve` flags: `model_dir`, `bind_host`, `base_path`, `log_level`, `memory_guard`, `memory_guard_gb`, `max_concurrent_requests`, `paged_ssd_cache_dir`, `paged_ssd_cache_max_size`, `hot_cache_max_size`, `no_cache`, `mcp_config`, and `hf_endpoint`.
- Olla generated endpoints: `generate-olla-config` reads `nodes.<node>.host`, `nodes.<node>.runtime.port`, and node names. Endpoint names are `<node>-omlx-live`.
- Olla model aliases: generated from `models.<alias>.runtime_model_id` and `nodes.<node>.models`.
- Olla router defaults: still owned by `thunder_forge.cluster.config.generate_olla_config` rather than a YAML schema. Use `olla smoke --expected-endpoint <node>-omlx-live` or `olla dev-smoke --expected-endpoint <node>-omlx-live` when you want smoke tests to pin a specific generated endpoint.

oMLX memory settings follow the [current CLI contract](https://github.com/jundot/omlx/blob/7a5a3d75ce7463300bdfa5fedccd34348f60ff46/omlx/cli.py#L1246), verified against `v0.7.1rc1`. `memory_guard` accepts `safe`, `balanced`, `aggressive`, or the quoted YAML string `"off"`. `memory_guard_gb` accepts a finite positive number in oMLX's GB units, including fractions; it selects a custom ceiling and enables the guard. A custom ceiling takes precedence over a tier and cannot be combined with `"off"`. Omitted or null settings add no CLI overrides, preserving oMLX's saved settings/defaults. The obsolete `max_model_memory` and `max_process_memory` keys now fail config validation: remove them and choose a guard tier or custom ceiling explicitly. Their meanings are different, so TF does not convert them automatically. This configures oMLX's memory guard; it does not change the macOS GPU wired-memory ceiling.

With no `.env` and no TF-specific environment variables, Thunder Forge uses these defaults: cache artifacts under `~/.omlx/models`; omitted node users from `GATEWAY_SSH_USER`, then `$USER`, then `unknown`; and no TF edge clients because no `TF_USER_<CLIENT>` entries are set. Commands that need edge auth, such as `edge smoke`, fail until the requested client has a matching key such as `TF_USER_HINDSIGHT`.

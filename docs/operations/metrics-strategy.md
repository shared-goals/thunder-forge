# Metrics Strategy

What to collect, what to compute, and how routing should treat each use case.

### Minimal Metric Strategy

Thunder Forge should collect only the smallest set of base signals needed to answer two questions:

1. How fast does a request reach its first useful answer?
2. How well is the cluster being used across nodes, models, and sessions?

Base signals to collect:

#### `logs/tf-edge-access.jsonl`

| Field | Keep? | Why |
|---|---|---|
| `timestamp` | useful | Required for all time-bucketed metrics |
| `client_id` | useful | Needed to split by user/account/use-case class |
| `model` | useful | Needed to split latency and routing by model |
| `node_id` | useful | Needed to attribute routing outcomes to nodes |
| `time_to_first_token_ms` | useful | Primary latency metric for "shortest wait before answer" |
| `completion_latency_ms` | secondary only | Keep only if total-response analysis is needed; not required for the key cluster metrics |
| `session_key` or sticky header value | useful when available | Needed to measure session reuse and sticky routing effectiveness |

#### `logs/tf-node-metrics.jsonl`

| Field | Keep? | Why |
|---|---|---|
| `timestamp` | useful | Required for joining with edge-access by minute or sample time |
| `node_id` | useful | Required to attribute metrics to a node |
| `health_ok` / `status_ok` | useful | Needed to exclude unhealthy nodes from routing decisions |
| `hot_loaded_models` | useful | Needed to measure hot-load hit rate and warm-node reuse |
| `active_jobs` | new, needed if oMLX exposes it | Needed to measure node pressure directly instead of inferring it indirectly |
| `queue_depth` | new, needed if oMLX exposes it | Needed to measure queue time / overload pressure directly |
| `cache_hit` / `prompt_cache_hit` | new, needed if oMLX exposes it | Needed to measure reuse of prior session/request context |

Key metrics to compute from those base signals:

| Key metric | Formula |
|---|---|
| Time-to-first-token p95 | `percentile(time_to_first_token_ms, 95)` grouped by model, client class, and node |
| Hot-load hit rate | `requests where chosen node had model in hot_loaded_models / total requests` |
| Sticky/session reuse rate | `requests with same session_key routed to the same node as the previous request for that session / total repeat-session requests` |
| Model spread | `count(distinct node_id serving model) / count(distinct eligible nodes for that model)` |
| Routing regret | `chosen_node_ttf_ms - min(ttf_ms over eligible nodes in same time bucket)` |
| Node pressure spread | `max(active_jobs + queue_depth) - min(active_jobs + queue_depth)` across eligible nodes in the same time bucket |
| Cluster imbalance ratio | `minutes where max(node_pressure) > 0 and min(node_pressure) = 0 / total minutes` |

What to avoid:

- Do not keep base metrics that are not used to compute one of the key metrics above.
- Do not add secondary metrics unless they directly improve a routing or placement decision.
- Prefer the smallest set of measurements that can drive the next implementation step.

Implementation rule:

- Collect base metrics first, calculate key metrics in DuckDB, then use the results to refine Olla routing, oMLX observability, or Thunder Forge integration only when needed.

### Request Routing by Use Case

The routing policy should be use-case aware, not global.

| Use case | Desired routing rule | Why |
|---|---|---|
| `memory` / hindsight | Route to the most-idle node that is capable of serving `memory`, then prefer nodes with the model already hot-loaded | Minimize total wait time without wasting a warm node on a busier request |
| `opencode` / `vscode` | Keep sticky session affinity and prefer the same node for the same session | Reuse model load and prompt/session cache to reduce time-to-first-token |
| `hermes-agent` | Investigate upstream/session-header support first; until then use the least-idle capable node with a cold-load penalty | Preserve latency while avoiding a weaker sticky strategy than the editor clients |

Important Hermes sticky finding:

- Injecting a sticky key as `hermes-<account>` is too coarse: it can pin unrelated conversations from one user to one node, which reduces effective KV/prompt-cache reuse and harms cluster balance.
- If sticky is used for Hermes, the key must be conversation/session-scoped (`hermes-<session-id>`), not account-scoped.
- Reuse Olla sticky capability directly; avoid implementing a parallel Thunder Forge sticky router.


# Direction and Roadmap

## Similar Repo Landscape (Olla/oMLX/Mac Cluster)

The current landscape has partial matches but few complete implementations of the exact target architecture (Olla + oMLX + small multi-node Mac homelab cluster).

| Repo | Core idea | Match to TF target | Good findings to reuse |
|---|---|---|---|
| [shared-goals/thunder-forge](https://github.com/shared-goals/thunder-forge) | TF edge + Olla routing + oMLX nodes for Apple Silicon | **Direct match** | Existing baseline for auth boundary, model aliases, node metrics, and operator workflows |
| [JoacoEsteban/omlx-ollama-proxy](https://github.com/JoacoEsteban/omlx-ollama-proxy) | Lightweight Ollama-compatible proxy in front of oMLX | **Partial** (bridge pattern, not cluster orchestration) | Clean API translation pattern (`/api/tags` and `/api/chat`), minimal adapter philosophy, simple client compatibility layer |
| [ThiagoLPereira/ollama-swarm-balancer](https://github.com/ThiagoLPereira/ollama-swarm-balancer) | Async application-level balancer for multiple Ollama nodes | **Partial** (balancing patterns, no oMLX/Olla stack) | Round-robin + health-check failover pattern, connection pooling behavior, per-request node attribution + latency annotations |
| [robert-mcdermott/ollama-batch-cluster](https://github.com/robert-mcdermott/ollama-batch-cluster) | Batch processing across many Ollama instances/hosts | **Partial** (distributed execution ideas, not Mac/oMLX) | Host-level parallel dispatch ideas, simple cluster config for multi-host fanout, throughput-oriented benchmarking examples |

Interpretation:

- There is no widely adopted public repo that already ships the full Olla + oMLX + 2-4 Mac node homelab operator workflow.
- Thunder Forge should continue as the integration reference while pushing reusable behaviors upstream to Olla/oMLX.

## Reuse Plan and Roadmap

The roadmap is upstream-first: integrate existing upstream features first, then propose upstream improvements before expanding Thunder Forge-local logic.

### Phase 1: Measure and Attribute (now)

- Harvest the minimal base metrics from TF edge access logs and oMLX node snapshots.
- Encode the key metric calculations in DuckDB and surface them in `make usage`.
- Compare request latency by model, client class, node, and session-friendly client type.

### Phase 2: Thin Integration Enhancements

- Keep balancing and sticky behavior in Olla configuration, not custom TF routing code.
- Keep inference scheduling/runtime behaviors in oMLX.
- Keep TF changes focused on topology config, auth boundary, minimal observability, and operator ergonomics.

### Phase 3: Upstream Contributions

Open upstream issues/PRs when the need is generic:

- **Olla candidates**:
	- richer routing telemetry for endpoint decisions,
	- model-aware routing hints that remain generic,
	- clearer balancing introspection for sticky-session-heavy workloads.
- **oMLX candidates**:
	- explicit time-to-first-token and cache/reuse fields in status for external schedulers/operators,
	- stronger runtime model-state telemetry for hot-loaded/cold-loaded transitions,
	- scheduling observability hooks that reduce local heuristics.

### Phase 4: Deletion-Oriented Cleanup

- Remove Thunder Forge-local stopgaps once upstream support lands.
- Keep a small migration checklist per removed workaround.
- Track net reduction of Thunder Forge-specific control-plane code as a success metric.

Execution rule:

- For each feature request, decide in order: **reuse upstream as-is -> wire existing upstream capability -> contribute upstream -> only then add minimal local temporary workaround**.


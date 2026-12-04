"""Thunder Forge CLI — cluster management commands."""

import base64
import json
import os
import platform
import re
import shlex
import socket
import sys
import threading
import time
import urllib.request
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast

import httpx
import typer
import yaml
from rich.console import Console
from rich.table import Table

from thunder_forge.cluster.access_log import (
    as_non_negative_int,
    is_failure,
    node_id_from_endpoint,
    read_jsonl_records,
)
from thunder_forge.cluster.artifacts import (
    ArtifactDownloadPlan,
    ArtifactPresence,
    ArtifactReadinessAction,
    ArtifactSyncPlan,
    artifact_complete_command,
    build_artifact_download_plan,
    build_artifact_identity,
    build_artifact_readiness_plan,
    build_artifact_sync_plan,
    cache_omlx_models_dir_from_env,
    probe_artifact_presence,
    run_artifact_download,
    run_artifact_sync,
)
from thunder_forge.cluster.bootstrap import (
    LATEST_OLLA_RELEASE_API,
    ensure_cache_hub_dir,
    ensure_olla_binary,
    write_generated_olla_config,
)
from thunder_forge.cluster.config import ClusterConfig, Node, NodeRole, NodeRuntime, ServiceConfig, resolve_build_info
from thunder_forge.cluster.edge import (
    EDGE_DEFAULT_TIMEOUT_SECONDS,
    EDGE_MIN_TIMEOUT_SECONDS,
    EDGE_USER_PREFIX,
    USAGE_TOKEN_ENV,
    EdgeInspectorConfig,
    EdgeModelCatalogEntry,
    EdgeProxyConfig,
    build_edge_clients_from_env,
    edge_api_key_from_env,
    ensure_edge_api_keys,
    run_edge_service_restart,
    serve_edge_proxy,
    smoke_edge_contract,
    summarize_edge_usage,
)
from thunder_forge.cluster.fabric import TransportPlan, build_transport_plan
from thunder_forge.cluster.gateway import GatewayDaemonSetupResult, run_gateway_daemon_setup
from thunder_forge.cluster.log_retention import trim_local_logs
from thunder_forge.cluster.model_aliases import map_runtime_models_to_aliases, runtime_model_aliases
from thunder_forge.cluster.olla import dev_smoke_olla, run_olla_service_restart, smoke_olla_router
from thunder_forge.cluster.omlx import (
    OMLX_API_KEY_ENV,
    OMLX_TOOL_REPO_SPEC,
    check_omlx_health,
    ensure_omlx_auth_settings,
    ensure_omlx_tooling,
    resolve_latest_omlx_release,
    resolve_omlx_api_key,
    run_omlx_daemon_restart,
    run_omlx_daemon_setup,
    run_omlx_install,
    run_omlx_process_restart,
    run_omlx_runtime_restart,
    run_omlx_runtime_start,
    smoke_omlx_chat,
)
from thunder_forge.cluster.ports import (
    DEFAULT_EDGE_PORT,
    DEFAULT_OLLA_PORT,
    local_base_url,
    resolve_port,
)
from thunder_forge.cluster.remote_cache import (
    cache_hf_tooling_setup_command as _cache_hf_tooling_setup_command,
)
from thunder_forge.cluster.remote_cache import (
    cache_hub_setup_command as _cache_hub_setup_command,
)
from thunder_forge.cluster.remote_cache import (
    remote_artifact_download_command as _remote_artifact_download_command,
)
from thunder_forge.cluster.remote_cache import (
    remote_cache_stage_command as _remote_cache_stage_command,
)
from thunder_forge.cluster.remote_cache import (
    remote_cache_sync_command as _remote_cache_sync_command,
)
from thunder_forge.cluster.remote_cache import (
    remote_transport_plan_probe_command as _remote_transport_plan_probe_command,
)
from thunder_forge.cluster.ssh import ssh_run
from thunder_forge.cluster.status import normalize_model_statuses
from thunder_forge.cluster.usage import (
    extract_hot_loaded_models,
    parse_timestamp,
    resolve_usage_period,
    select_usage_events,
    summarize_daily_usage,
)

app = typer.Typer(
    name="thunder-forge",
    help="CLI for managing a local MLX inference cluster.",
    no_args_is_help=True,
)

LATEST_OMLX_RELEASE_API = "https://api.github.com/repos/jundot/omlx/releases/latest"
runtime_app = typer.Typer(help="Manage node-level runtimes such as oMLX.", no_args_is_help=True)
artifact_app = typer.Typer(help="Inspect model artifact readiness for oMLX nodes.", no_args_is_help=True)
edge_app = typer.Typer(help="Smoke-test and operate the minimal TF edge.", no_args_is_help=True)
olla_app = typer.Typer(help="Smoke-test the generated Olla router layer.", no_args_is_help=True)
config_app = typer.Typer(help="Inspect and validate Thunder Forge configuration.", no_args_is_help=True)
service_app = typer.Typer(help="Install and restart managed Thunder Forge services.", no_args_is_help=True)
cluster_app = typer.Typer(help="Prepare the gateway, cache hub, and inference nodes.", no_args_is_help=True)
usage_app = typer.Typer(help="Summarize daily usage from structured JSONL logs.", no_args_is_help=True)
app.add_typer(runtime_app, name="runtime")
app.add_typer(artifact_app, name="artifact")
app.add_typer(edge_app, name="edge")
app.add_typer(olla_app, name="olla")
app.add_typer(config_app, name="config")
app.add_typer(service_app, name="service")
app.add_typer(cluster_app, name="cluster")
app.add_typer(usage_app, name="usage")

DEFAULT_OPENCODE_API_KEY_ENV = "TF_USER_OPENCODE"
DEFAULT_HERMES_API_KEY_ENV = "TF_USER_HERMES"
DEFAULT_VSCODE_API_KEY_ENV = "TF_USER_VSCODE"
REMOTE_CACHE_EXEC_ENV = "TF_CACHE_REMOTE_EXEC"


@dataclass(frozen=True)
class ArtifactSyncExecutionPlan:
    source_path: str
    destination: str
    command: str
    runtime_model_id: str
    model_dir_name: str
    readiness_actions: list[ArtifactReadinessAction]
    sync_plan: ArtifactSyncPlan | None = None


def _load_config() -> tuple[ClusterConfig, Path]:
    """Load the TF cluster config. Returns (ClusterConfig, repo_root Path)."""
    import thunder_forge.cluster.config as _cfg

    _load_repo_dotenv()
    repo_root = _cfg.find_repo_root()
    cluster_config_path = _cfg.default_cluster_config_path(repo_root)
    if not cluster_config_path.exists():
        typer.echo(f"Error: {cluster_config_path} not found", err=True)
        raise typer.Exit(1)
    return _cfg.load_cluster_config(cluster_config_path), repo_root


def _load_config_if_present() -> tuple[ClusterConfig, Path] | None:
    """Load cluster config when it exists without making ad-hoc smoke checks require it."""
    import thunder_forge.cluster.config as _cfg

    repo_root = _cfg.find_repo_root()
    cluster_config_path = _cfg.default_cluster_config_path(repo_root)
    if not cluster_config_path.exists():
        return None
    return _cfg.load_cluster_config(cluster_config_path), repo_root


def _resolve_olla_port_from_optional_config(port: int | None) -> int:
    if port is not None:
        return resolve_port(port, default=DEFAULT_OLLA_PORT)
    loaded = _load_config_if_present()
    default_port = loaded[0].services.olla_port if loaded is not None else DEFAULT_OLLA_PORT
    return resolve_port(None, default=default_port)


def _repo_root() -> Path:
    from thunder_forge.cluster.config import find_repo_root

    return find_repo_root()


def _load_repo_dotenv() -> tuple[Path, Path]:
    """Load repo-local .env without overriding process env. Returns (repo_root, env_file)."""
    from dotenv import load_dotenv

    repo_root = _repo_root()
    env_file = repo_root / ".env"
    if env_file.exists():
        load_dotenv(env_file, override=False)
    return repo_root, env_file


def _repo_relative_path(repo_root: Path, path: Path) -> Path:
    expanded = path.expanduser()
    return expanded if expanded.is_absolute() else repo_root / expanded


def _resolve_olla_binary_and_workdir(
    *,
    repo_root: Path,
    config: ClusterConfig,
    binary_override: Path | None = None,
) -> tuple[Path, Path | None]:
    if binary_override is not None:
        resolved_binary = _repo_relative_path(repo_root, binary_override)
    elif config.services.olla_local_binary:
        resolved_binary = _repo_relative_path(repo_root, Path(config.services.olla_local_binary))
    else:
        resolved_binary = _repo_relative_path(repo_root, Path(config.services.olla_bin_dir) / "olla")

    working_directory = None
    candidate_working_directory = resolved_binary.parent.parent
    if (candidate_working_directory / "config" / "profiles").is_dir():
        working_directory = candidate_working_directory
    return resolved_binary, working_directory


def _edge_access_log_path(repo_root: Path, config: ClusterConfig, access_log: Path | None) -> Path:
    configured = str(access_log) if access_log is not None else config.services.edge_access_log
    return _repo_relative_path(repo_root, Path(configured))


def _latest_access_by_node_model(repo_root: Path, config: ClusterConfig) -> dict[tuple[str, str], tuple[datetime, str]]:
    """Return the latest access-log record (timestamp, TF client) per node/model pair.

    The access log records the public alias the client asked for, so the model
    component of each key is an alias, not the oMLX runtime model id.
    """
    latest: dict[tuple[str, str], tuple[datetime, str]] = {}
    path = _edge_access_log_path(repo_root, config, None)
    records, _ = read_jsonl_records(path)
    for record in records:
        client_id = record.get("client_id")
        model = record.get("model")
        endpoint = record.get("olla_endpoint")
        timestamp = record.get("timestamp")
        if not all(isinstance(value, str) and value.strip() for value in (client_id, model, endpoint, timestamp)):
            continue
        parsed_timestamp = parse_timestamp(timestamp)
        if parsed_timestamp is None:
            continue
        node_id = node_id_from_endpoint(endpoint)
        key = (node_id, model)
        previous = latest.get(key)
        if previous is None or parsed_timestamp > previous[0]:
            latest[key] = (parsed_timestamp, client_id)
    return latest


def _enrich_status_with_tf_users(
    payload: dict[str, object], *, repo_root: Path, config: ClusterConfig
) -> None:
    latest_access = _latest_access_by_node_model(repo_root, config)
    now = datetime.now().astimezone()
    inference = payload.get("inference")
    if not isinstance(inference, list):
        return
    for node in inference:
        if not isinstance(node, dict):
            continue
        node_id = node.get("name")
        model_statuses = node.get("model_statuses")
        if not isinstance(node_id, str) or not isinstance(model_statuses, list):
            continue
        for status in model_statuses:
            if not isinstance(status, dict):
                continue
            # The access log records the public alias the client asked for, while
            # a runtime status entry covers one loaded model whose aliases may
            # collapse onto it (agent/coder/memory share one runtime). Index by
            # alias so each rendered row gets the user and idle time of its own
            # alias rather than the shared runtime model's values.
            tf_user_by_alias: dict[str, str] = {}
            idle_by_alias: dict[str, float] = {}
            for alias in _model_status_aliases(status):
                access = latest_access.get((node_id, alias))
                if access is None:
                    tf_user_by_alias[alias] = "-"
                    continue
                accessed_at, client_id = access
                tf_user_by_alias[alias] = client_id
                idle_by_alias[alias] = max(0.0, (now - accessed_at).total_seconds())
            status["tf_user_by_alias"] = tf_user_by_alias
            status["idle_seconds_by_alias"] = idle_by_alias


def _usage_metrics_log_path(repo_root: Path, metrics_log: Path | None) -> Path:
    if metrics_log is None:
        return repo_root / "logs" / "tf-node-metrics.jsonl"
    return _repo_relative_path(repo_root, metrics_log)


def _collect_node_metric_snapshots(config: ClusterConfig, *, timeout: float) -> list[dict[str, object]]:
    snapshots: list[dict[str, object]] = []
    for node_id, node in sorted(config.compute_nodes.items()):
        if node.runtime is None:
            continue
        base_url = f"http://{node.host}:{_runtime(node).port}"
        health = check_omlx_health(base_url, timeout=timeout, include_models=True)
        hot_loaded_runtime_ids = extract_hot_loaded_models(health.model_statuses)
        hot_loaded_models = map_runtime_models_to_aliases(
            config, node, hot_loaded_runtime_ids, include_unmanaged=False
        )
        # Same membership rule as `include_unmanaged=False` above: `runtime_model_aliases` is
        # keyed only by models configured for this node, so an unmanaged entry has no key here.
        aliases_by_runtime = runtime_model_aliases(config, node)
        loaded_models: list[dict[str, object]] = []
        errors = list(health.errors)
        sampled_at = time.time()
        for runtime_id, status in sorted(health.model_statuses.items()):
            if not isinstance(status, dict) or status.get("loaded") is not True:
                continue
            actual_size = as_non_negative_int(status.get("actual_size"))
            # A runtime entry with no configured alias is a tool adapter (MarkItDown reports no
            # memory) or a drifted model. Memory is the tell: an entry holding RAM stays in the
            # snapshot under its raw runtime id, so a hand-loaded model cannot hide the footprint.
            aliases = aliases_by_runtime.get(runtime_id)
            if not aliases and not actual_size:
                continue
            if not aliases:
                errors.append(f"no configured alias for runtime model: {runtime_id}")
            entry: dict[str, object] = {"id": aliases[0] if aliases else runtime_id}
            if actual_size is not None:
                entry["actual_size"] = actual_size
            # oMLX reports last_access; idle time is derived, never sent by the node.
            last_access = status.get("last_access")
            if isinstance(last_access, (int, float)) and not isinstance(last_access, bool):
                entry["idle_seconds"] = max(0, int(sampled_at - float(last_access)))
            loaded_models.append(entry)
        snapshots.append(
            {
                "timestamp": datetime.now().astimezone().isoformat(),
                "node_id": node_id,
                "health_ok": health.health_ok,
                "models_ok": health.models_ok,
                "status_ok": health.status_ok,
                "hot_loaded_models": hot_loaded_models,
                "hot_loaded_count": len(hot_loaded_models),
                "active_requests": health.active_requests,
                "waiting_requests": health.waiting_requests,
                "loaded_models": loaded_models,
                "errors": errors,
            }
        )
    return snapshots


def _append_snapshots(metrics_path: Path, snapshots: list[dict[str, object]]) -> None:
    with metrics_path.open("a") as handle:
        for snapshot in snapshots:
            handle.write(json.dumps(snapshot, separators=(",", ":")) + "\n")


def _print_snapshot_summary(snapshots: list[dict[str, object]]) -> None:
    for snapshot in snapshots:
        node_id = str(snapshot.get("node_id", ""))
        hot_loaded = snapshot.get("hot_loaded_models")
        if isinstance(hot_loaded, list):
            hot_loaded_display = ",".join(str(item) for item in hot_loaded)
        else:
            hot_loaded_display = ""
        typer.echo(
            f"node: {node_id} health={'ok' if snapshot.get('health_ok') else 'fail'} "
            f"models={'ok' if snapshot.get('models_ok') else 'fail'} "
            f"hot_loaded_count={snapshot.get('hot_loaded_count', 0)} "
            f"hot_loaded={hot_loaded_display}"
        )


def _first_cache_node(config: ClusterConfig) -> tuple[str, Node] | None:
    for node_id, node in config.nodes.items():
        if node.has_role(NodeRole.CACHE):
            return node_id, node
    return None


def _remote_cache_target(config: ClusterConfig) -> tuple[str, Node] | None:
    if os.environ.get(REMOTE_CACHE_EXEC_ENV) == "1":
        return None
    cache_target = _first_cache_node(config)
    if cache_target is None:
        return None
    cache_name, cache_node = cache_target
    if _is_local_host(cache_node.host):
        return None
    return cache_name, cache_node


def _is_local_host(host: str) -> bool:
    normalized = host.strip().lower()
    if normalized in {"localhost", "127.0.0.1", "::1"}:
        return True

    local_names = {socket.gethostname().lower(), socket.getfqdn().lower()}
    local_short_names = {name.split(".")[0] for name in local_names}
    if normalized in local_names or normalized.split(".")[0] in local_short_names:
        return True

    return False


def _dispatch_cache_command_if_remote(
    *,
    config: ClusterConfig,
    cache_command_args: list[str],
    timeout: int,
) -> bool:
    cache_target = _remote_cache_target(config)
    if cache_target is None:
        return False
    cache_name, cache_node = cache_target

    remote_command = " ".join(
        shlex.quote(arg)
        for arg in [
            "env",
            f"{REMOTE_CACHE_EXEC_ENV}=1",
            "uv",
            "run",
            "thunder-forge",
            *cache_command_args,
        ]
    )

    typer.echo(f"cache_exec: remote {cache_name} ({cache_node.host})")
    result = ssh_run(
        cache_node.user,
        cache_node.host,
        remote_command,
        timeout=timeout,
        stream=True,
        shell=cache_node.shell,
        node_id=cache_name,
    )
    if result.returncode != 0:
        typer.echo(f"Error: remote cache command failed with exit code {result.returncode}", err=True)
        raise typer.Exit(result.returncode)
    return True


# Marker prefix for batched artifact-presence lines (one ssh, many models).
_PRESENCE_MARKER = "TFPRESENCE|"
_HUB_MODELS_ROOT_EXPR = '"${TF_CACHE_OMLX_MODELS_DIR:-$HOME/.omlx/models}"'
_NODE_MODELS_ROOT_EXPR = '"$HOME/.omlx/models"'


def _remote_models_presence(
    *,
    node: Node,
    model_dir_names: list[str],
    root_expr: str,
    timeout: int = 30,
) -> dict[str, bool]:
    """Check completeness of many model dirs on one host in a single ssh call."""
    if not model_dir_names:
        return {}
    lines = [f"ROOT={root_expr}"]
    check = artifact_complete_command('"$ROOT/$MODEL_DIR"')
    for name in model_dir_names:
        lines.append(f"MODEL_DIR={shlex.quote(name)}")
        lines.append(
            f'if {{ {check} ; }}; then echo "{_PRESENCE_MARKER}$MODEL_DIR=1"; '
            f'else echo "{_PRESENCE_MARKER}$MODEL_DIR=0"; fi'
        )
    result = ssh_run(
        node.user,
        node.host,
        "; ".join(lines),
        timeout=timeout,
        shell=node.shell,
    )
    presence: dict[str, bool] = {}
    if result.returncode != 0:
        return presence
    for line in (result.stdout or "").splitlines():
        if not line.startswith(_PRESENCE_MARKER):
            continue
        key, _, value = line[len(_PRESENCE_MARKER) :].rpartition("=")
        if key:
            presence[key] = value == "1"
    return presence


def _remote_artifact_complete_on_cache(*, cache_node: Node, model_dir_name: str, timeout: int = 30) -> bool:
    presence = _remote_models_presence(
        node=cache_node,
        model_dir_names=[model_dir_name],
        root_expr=_HUB_MODELS_ROOT_EXPR,
        timeout=timeout,
    )
    return presence.get(model_dir_name, False)


def _remote_transport_plan_probe(
    probe_node: Node,
    *,
    requested_transport: str,
    management_host: str,
    node_user: str,
    fabric_host: bool,
    timeout: int,
) -> TransportPlan:
    """Run the dynamic fabric probe on probe_node toward management_host."""
    payload = {
        "requested_transport": requested_transport,
        "management_host": management_host,
        "node_user": node_user,
        "fabric_host": fabric_host,
        "timeout": 2,
    }
    payload_b64 = base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
    result = ssh_run(
        probe_node.user,
        probe_node.host,
        _remote_transport_plan_probe_command(payload_b64=payload_b64),
        timeout=max(timeout + 30, 60),
        shell=probe_node.shell,
        node_id=probe_node.host,
    )
    if result.returncode != 0:
        typer.echo(f"Error: remote transport probe failed on {probe_node.host}", err=True)
        stderr = (result.stderr or "").strip()
        if stderr:
            typer.echo(stderr, err=True)
        raise typer.Exit(result.returncode)

    marker = "__TF_TRANSPORT_PLAN__"
    payload_line = next(
        (line for line in reversed((result.stdout or "").splitlines()) if line.startswith(marker)),
        None,
    )
    if payload_line is None:
        typer.echo(
            f"Error: remote transport probe on {probe_node.host} returned no plan",
            err=True,
        )
        raise typer.Exit(1)

    plan_data = json.loads(payload_line[len(marker) :])
    return TransportPlan(
        requested_transport=str(plan_data["requested_transport"]),
        management_host=str(plan_data["management_host"]),
        transport_host=str(plan_data["transport_host"]),
        resolved_transport_host=str(plan_data["resolved_transport_host"]),
        fabric_fallback=str(plan_data.get("fabric_fallback", "")),
        error=str(plan_data.get("error", "")),
        fabric_rejected=tuple(str(item) for item in plan_data.get("fabric_rejected", [])),
    )


def _resolve_transport_plan_for_sync(
    *,
    requested_transport: str,
    runtime_node: Node,
    remote_cache_target: tuple[str, Node] | None,
    timeout: int,
) -> TransportPlan:
    if remote_cache_target is None or requested_transport == "management" or not runtime_node.fabric_host:
        return build_transport_plan(
            requested_transport=requested_transport,
            management_host=runtime_node.host,
            node_user=runtime_node.user,
            fabric_host=runtime_node.fabric_host,
        )

    cache_name, cache_node = remote_cache_target
    return _remote_transport_plan_probe(
        cache_node,
        requested_transport=requested_transport,
        management_host=runtime_node.host,
        node_user=runtime_node.user,
        fabric_host=runtime_node.fabric_host,
        timeout=timeout,
    )


def _prepare_cache_role_node(
    *,
    cache_name: str,
    cache_node: Node,
    timeout: int,
) -> None:
    if cache_node.home_dir is None:
        cache_node.home_dir = f"/Users/{cache_node.user}"

    if _is_local_host(cache_node.host):
        ensure_cache_hub_dir(progress=_progress)
        return

    _progress(f"tooling: ensuring Hugging Face downloader on {cache_name} ({cache_node.host})")
    tooling_result = ssh_run(
        cache_node.user,
        cache_node.host,
        _cache_hf_tooling_setup_command(),
        timeout=max(timeout, 900),
        stream=True,
        shell=cache_node.shell,
        node_id=cache_name,
    )
    if tooling_result.returncode != 0:
        typer.echo(f"Error: cache tooling setup failed on {cache_name}", err=True)
        raise typer.Exit(tooling_result.returncode)

    _progress(f"cache_exec: ensuring cache hub on {cache_name} ({cache_node.host})")
    setup_result = ssh_run(
        cache_node.user,
        cache_node.host,
        _cache_hub_setup_command(),
        timeout=timeout,
        stream=True,
        shell=cache_node.shell,
        node_id=cache_name,
    )
    if setup_result.returncode != 0:
        typer.echo(f"Error: remote cache setup failed on {cache_name} ({cache_node.host})", err=True)
        raise typer.Exit(setup_result.returncode)


def _get_runtime_node(config: ClusterConfig, node: str) -> Node:
    """Return a configured oMLX runtime node or exit with a CLI error."""
    from thunder_forge.cluster.config import RuntimeType

    if node not in config.nodes:
        typer.echo(f"Error: node '{node}' not found", err=True)
        raise typer.Exit(1)
    runtime_node = config.nodes[node]
    if runtime_node.runtime is None:
        typer.echo(f"Error: node '{node}' has no runtime configured", err=True)
        raise typer.Exit(1)
    if runtime_node.runtime.type != RuntimeType.OMLX:
        typer.echo(f"Error: unsupported runtime '{runtime_node.runtime.type}'", err=True)
        raise typer.Exit(1)
    return runtime_node


def _format_bytes(size_bytes: int) -> str:
    value = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} GB"


def _runtime(runtime_node: Node) -> NodeRuntime:
    return cast(NodeRuntime, runtime_node.runtime)


def _edge_model_catalog_from_config(config: ClusterConfig) -> list[EdgeModelCatalogEntry]:
    assigned_aliases: set[str] = set()
    for node in config.nodes.values():
        if not node.models or not node.has_role(NodeRole.INFERENCE) or node.runtime is None:
            continue
        assigned_aliases.update(model_id for model_id in node.models if model_id in config.models)

    catalog: list[EdgeModelCatalogEntry] = []
    for model_id in assigned_aliases:
        model = config.models[model_id]
        base_model = model.model_info.base_model if model.model_info is not None else ""
        real_llm_id = base_model or model.source.repo or model.runtime_model_id
        description_parts = [real_llm_id] if real_llm_id else []
        if model.runtime_model_id and model.runtime_model_id != real_llm_id:
            description_parts.append(f"runtime: {model.runtime_model_id}")
        if model.notes:
            description_parts.append(model.notes)
        catalog.append(
            EdgeModelCatalogEntry(
                id=model_id,
                name=model_id,
                description="; ".join(description_parts),
                runtime_model_id=model.runtime_model_id,
                source_repo=model.source.repo,
                base_model=base_model,
                context_length=model.max_context,
                disk_gb=model.disk_gb,
                benchmark_only=model.benchmark_only,
            )
        )
    return catalog


def _edge_base_url_from_config(config: ClusterConfig) -> str:
    try:
        host = config.gateway.host
    except ValueError:
        host = "127.0.0.1"
    return f"http://{host}:{config.services.edge_port}/v1"


def _opencode_config_from_catalog(
    *,
    model_catalog: list[EdgeModelCatalogEntry],
    provider_id: str,
    provider_name: str,
    base_url: str,
    api_key: str,
    session_id: str | None = None,
    model: str | None = None,
    small_model: str | None = None,
) -> dict[str, object]:
    models: dict[str, dict[str, object]] = {}
    for entry in sorted(model_catalog, key=lambda item: item.id):
        models[entry.id] = _opencode_model_config(entry)

    provider: dict[str, object] = {
        "npm": "@ai-sdk/openai-compatible",
        "name": provider_name,
        "options": {
            "baseURL": base_url,
            "apiKey": api_key,
        },
        "models": models,
    }
    if session_id:
        for model_id, entry in provider["models"].items():
            entry["headers"] = {"X-Olla-Session-ID": f"{model_id}-{session_id}"}

    payload: dict[str, object] = {
        "$schema": "https://opencode.ai/config.json",
        "provider": {provider_id: provider},
    }
    if model:
        payload["model"] = f"{provider_id}/{model}"
    if small_model:
        payload["small_model"] = f"{provider_id}/{small_model}"
    return payload


def _opencode_model_comment(entry: EdgeModelCatalogEntry) -> str:
    if entry.source_repo:
        base = entry.source_repo
    elif entry.runtime_model_id:
        base = entry.runtime_model_id
    else:
        description = entry.description.strip()
        if not description:
            base = entry.id
        else:
            base = description.split(";", 1)[0].strip()

    return f"{base}; disk_gb: {entry.disk_gb:.1f}"


def _format_disk_gb(total_disk_gb: float) -> str:
    rounded = round(total_disk_gb)
    if abs(total_disk_gb - rounded) < 1e-9:
        return f"{int(rounded)}G"
    return f"{total_disk_gb:.1f}G"


def _sum_aliases_disk_gb(config: ClusterConfig, aliases: list[str]) -> float:
    """Sum disk usage of the listed aliases, counting each runtime model once.

    Aliases that share a runtime_model_id (unified layout) point at the same
    on-disk model, so they must not be summed per alias.
    """
    disk_by_runtime: dict[str, float] = {}
    for model in config.models.values():
        if model.runtime_model_id:
            disk_by_runtime.setdefault(model.runtime_model_id, model.disk_gb)
    seen_runtimes: set[str] = set()
    total = 0.0
    for alias in aliases:
        model = config.models.get(alias)
        if model is None:
            continue
        if model.runtime_model_id:
            if model.runtime_model_id in seen_runtimes:
                continue
            seen_runtimes.add(model.runtime_model_id)
            total += disk_by_runtime.get(model.runtime_model_id, model.disk_gb)
        else:
            total += model.disk_gb
    return total


def _render_opencode_config(
    *,
    payload: dict[str, object],
    model_catalog: list[EdgeModelCatalogEntry],
    api_key_env_name: str,
) -> str:
    rendered = json.dumps(payload, indent=2, ensure_ascii=False)

    model_comments = {entry.id: _opencode_model_comment(entry) for entry in model_catalog}
    lines = rendered.splitlines()
    output_lines: list[str] = []
    in_models = False
    models_indent = 0

    for line in lines:
        stripped = line.lstrip()
        indent = len(line) - len(stripped)

        if stripped == '"models": {':
            in_models = True
            models_indent = indent
        elif in_models and indent <= models_indent and stripped == "}":
            in_models = False

        if stripped.startswith('"apiKey":'):
            output_lines.append(f"{' ' * indent}// {api_key_env_name}: check .env")

        if in_models and indent == models_indent + 2 and stripped.startswith('"') and stripped.endswith('": {'):
            model_alias = stripped[1:].split('"', 1)[0]
            comment = model_comments.get(model_alias)
            if comment:
                output_lines.append(f"{' ' * indent}// {comment}")

        output_lines.append(line)

    return "\n".join(output_lines) + "\n"


def _context_length(entry: EdgeModelCatalogEntry) -> int | None:
    if entry.context_length > 0:
        return entry.context_length
    return None


def _opencode_model_config(entry: EdgeModelCatalogEntry) -> dict[str, object]:
    model_config: dict[str, object] = {
        "name": entry.name,
    }
    if entry.benchmark_only:
        model_config["status"] = "beta"

    context_length = _context_length(entry)
    if context_length is not None:
        # OpenCode model limits require context+output; output defaults to a safe cap.
        model_config["limit"] = {"context": context_length, "output": min(32768, context_length)}
    return model_config


def _hermes_model_config(entry: EdgeModelCatalogEntry) -> dict[str, object]:
    context_length = _context_length(entry)
    if context_length is not None:
        return {"context_length": context_length}
    return {}


def _yaml_inline_model_mapping(model_config: dict[str, object]) -> str:
    if not model_config:
        return "{}"
    context_length = model_config.get("context_length")
    if isinstance(context_length, int) and context_length > 0:
        return f"{{context_length: {context_length}}}"
    return "{}"


def _yaml_scalar(value: str) -> str:
    if value and all(char.isalnum() or char in "._/:+-" for char in value):
        return value
    return json.dumps(value, ensure_ascii=False)


def _edge_api_key_env_name(
    *,
    client_id: str | None,
    api_key_env: str | None,
    default_api_key_env: str,
) -> str:
    if client_id:
        resolved_env, _ = edge_api_key_from_env(env={}, client_id=client_id, users_env=EDGE_USER_PREFIX)
        return resolved_env
    return api_key_env or default_api_key_env


def _ensure_edge_client_key_if_requested(
    *,
    client_id: str | None,
    create_missing_key: bool,
    yes: bool,
) -> None:
    if not create_missing_key:
        return
    if not client_id:
        typer.echo("Error: --create-missing-key requires a client id", err=True)
        raise typer.Exit(1)

    resolved_env, _ = edge_api_key_from_env(env={}, client_id=client_id, users_env=EDGE_USER_PREFIX)
    _repo_root, env_file = _load_repo_dotenv()
    if _dotenv_value(env_file, resolved_env):
        typer.echo(f"{resolved_env}: present in {env_file}", err=True)
        return
    if not yes and not _confirm_create_edge_key(resolved_env, env_file):
        typer.echo(f"Error: {resolved_env} was not created", err=True)
        raise typer.Exit(1)

    result = ensure_edge_api_keys(env_file=env_file, clients=[client_id], users_env=EDGE_USER_PREFIX)
    status = result.keys[0].status if result.keys else "present"
    typer.echo(f"{resolved_env}: {status} in {env_file}", err=True)


def _hermes_config_yaml_from_catalog(
    *,
    model_catalog: list[EdgeModelCatalogEntry],
    provider_id: str,
    base_url: str,
    api_key_env: str,
) -> str:
    lines = [
        "custom_providers:",
        f"  - name: {_yaml_scalar(provider_id)}",
        f"    base_url: {_yaml_scalar(base_url)}",
        f"    key_env: {_yaml_scalar(api_key_env)}",
        "    api_mode: chat_completions",
        "    models:",
    ]
    for entry in sorted(model_catalog, key=lambda item: item.id):
        model_config = _hermes_model_config(entry)
        if model_config:
            lines.append(f"      {entry.id}:")
            context_length = model_config.get("context_length")
            if isinstance(context_length, int) and context_length > 0:
                lines.append(f"        context_length: {context_length}")
        else:
            lines.append(f"      {entry.id}: {{}}")
    return "\n".join(lines) + "\n"


def _dotenv_value(env_file: Path, env_name: str) -> str:
    from dotenv import dotenv_values

    value = dotenv_values(env_file).get(env_name)
    return str(value or "").strip()


def _confirm_create_edge_key(env_name: str, env_file: Path) -> bool:
    if not sys.stdin.isatty():
        typer.echo(f"Error: {env_name} is not set; rerun with --yes to create it in {env_file}", err=True)
        raise typer.Exit(1)
    print(f"{env_name} is not set. Create it in {env_file}? [Y/n] ", end="", file=sys.stderr, flush=True)
    answer = sys.stdin.readline().strip().lower()
    return answer in {"", "y", "yes"}


def _osc52_clipboard_sequence(text: str) -> str:
    return _multiplexer_aware_osc52_sequence(text, env=os.environ)


def _raw_osc52_clipboard_sequence(text: str) -> str:
    encoded = base64.b64encode(text.encode()).decode("ascii")
    return f"\033]52;c;{encoded}\a"


def _tmux_passthrough_sequence(sequence: str) -> str:
    escape = "\033"
    escaped_sequence = sequence.replace(escape, escape * 2)
    return f"{escape}Ptmux;{escaped_sequence}{escape}\\"


def _screen_passthrough_sequence(sequence: str) -> str:
    return f"\033P{sequence}\033\\"


def _multiplexer_aware_osc52_sequence(text: str, *, env: dict[str, str]) -> str:
    sequence = _raw_osc52_clipboard_sequence(text)
    term = env.get("TERM", "").lower()
    if env.get("TMUX") or term.startswith("tmux") or (term.startswith("screen") and not env.get("STY")):
        return _tmux_passthrough_sequence(sequence)
    if env.get("STY") or term.startswith("screen"):
        return _screen_passthrough_sequence(sequence)
    return sequence


def _copy_to_clipboard(text: str) -> None:
    try:
        with Path("/dev/tty").open("w") as terminal:
            terminal.write(_osc52_clipboard_sequence(text))
            terminal.flush()
            return
    except OSError:
        pass

    if not sys.stderr.isatty():
        typer.echo("Error: no terminal available for OSC52 clipboard copy", err=True)
        raise typer.Exit(2)
    sys.stderr.write(_osc52_clipboard_sequence(text))
    sys.stderr.flush()


def _resolve_opencode_api_key(
    *,
    client_id: str | None,
    api_key_env: str | None,
    inject_api_key: bool,
    create_missing_key: bool,
    yes: bool,
) -> str:
    resolved_env = api_key_env or DEFAULT_OPENCODE_API_KEY_ENV
    if client_id:
        resolved_env, _ = edge_api_key_from_env(env={}, client_id=client_id, users_env=EDGE_USER_PREFIX)

    if not inject_api_key:
        return f"{{env:{resolved_env}}}"

    _repo_root, env_file = _load_repo_dotenv()
    if client_id:
        resolved_env, api_key = edge_api_key_from_env(client_id=client_id, users_env=EDGE_USER_PREFIX)
    else:
        api_key = os.environ.get(resolved_env, "").strip()
    if not api_key:
        api_key = _dotenv_value(env_file, resolved_env)

    if api_key:
        return api_key
    if not client_id or not create_missing_key:
        typer.echo(f"Error: {resolved_env} is not set", err=True)
        raise typer.Exit(1)

    if not yes and not _confirm_create_edge_key(resolved_env, env_file):
        typer.echo(f"Error: {resolved_env} was not created", err=True)
        raise typer.Exit(1)

    result = ensure_edge_api_keys(env_file=env_file, clients=[client_id], users_env=EDGE_USER_PREFIX)
    api_key = _dotenv_value(env_file, resolved_env)
    if not api_key:
        typer.echo(f"Error: failed to create {resolved_env} in {env_file}", err=True)
        raise typer.Exit(1)
    status = result.keys[0].status if result.keys else "present"
    typer.echo(f"{resolved_env}: {status} in {env_file}", err=True)
    return api_key


def _resolve_vscode_api_key(
    *,
    client_id: str | None,
    api_key_env: str | None,
    inject_api_key: bool,
    create_missing_key: bool,
    yes: bool,
) -> str:
    if not inject_api_key:
        return "<API-ID-VALUE>"

    resolved_env = api_key_env or DEFAULT_VSCODE_API_KEY_ENV
    if client_id:
        resolved_env, api_key = edge_api_key_from_env(client_id=client_id, users_env=EDGE_USER_PREFIX)
    else:
        _repo_root, env_file = _load_repo_dotenv()
        api_key = os.environ.get(resolved_env, "").strip()
        if not api_key:
            api_key = _dotenv_value(env_file, resolved_env)

    if api_key:
        return api_key
    if not client_id or not create_missing_key:
        typer.echo(f"Error: {resolved_env} is not set", err=True)
        raise typer.Exit(1)

    _repo_root, env_file = _load_repo_dotenv()
    if not yes and not _confirm_create_edge_key(resolved_env, env_file):
        typer.echo(f"Error: {resolved_env} was not created", err=True)
        raise typer.Exit(1)

    result = ensure_edge_api_keys(env_file=env_file, clients=[client_id], users_env=EDGE_USER_PREFIX)
    api_key = _dotenv_value(env_file, resolved_env)
    if not api_key:
        typer.echo(f"Error: failed to create {resolved_env} in {env_file}", err=True)
        raise typer.Exit(1)
    status = result.keys[0].status if result.keys else "present"
    typer.echo(f"{resolved_env}: {status} in {env_file}", err=True)
    return api_key


def _vscode_model_token_budget(context_length: int) -> tuple[int, int]:
    if context_length <= 1:
        return 1, 0
    max_output_tokens = max(1024, context_length // 10)
    if max_output_tokens >= context_length:
        max_output_tokens = max(1, context_length // 2)
    max_input_tokens = context_length - max_output_tokens
    return max_input_tokens, max_output_tokens


def _vscode_model_config(
    entry: EdgeModelCatalogEntry,
    *,
    base_url: str,
    session_id: str | None,
) -> dict[str, object]:
    model_config: dict[str, object] = {
        "id": entry.id,
        "name": entry.name,
        "url": base_url,
        "toolCalling": True,
        "vision": True,
    }

    context_length = _context_length(entry)
    if context_length is not None:
        max_input_tokens, max_output_tokens = _vscode_model_token_budget(context_length)
        model_config["maxInputTokens"] = max_input_tokens
        model_config["maxOutputTokens"] = max_output_tokens
    if session_id:
        model_config["requestHeaders"] = {"X-Olla-Session-ID": f"{entry.id}-{session_id}"}
    return model_config


def _vscode_config_from_catalog(
    *,
    model_catalog: list[EdgeModelCatalogEntry],
    provider_name: str,
    base_url: str,
    api_key: str,
    session_id: str | None = None,
) -> list[dict[str, object]]:
    provider: dict[str, object] = {
        "name": provider_name,
        "vendor": "customendpoint",
        "apiKey": api_key,
        "apiType": "chat-completions",
        "models": [],
    }
    for entry in sorted(model_catalog, key=lambda item: item.id):
        provider["models"].append(_vscode_model_config(entry, base_url=base_url, session_id=session_id))
    return [provider]


def _gateway_restart_notice(config: ClusterConfig) -> str:
    try:
        gateway_name = config.gateway_name
    except ValueError:
        return ""
    return (
        "gateway_routes: unchanged; run "
        f"`make restart {gateway_name}` only after changing model placement or node topology"
    )


def _assigned_repo_ids_for_node(config: ClusterConfig, node_id: str, runtime_node: Node) -> list[str]:
    if not runtime_node.models:
        typer.echo(f"Error: node '{node_id}' has no models configured", err=True)
        raise typer.Exit(1)

    repo_ids: list[str] = []
    for model_id in runtime_node.models:
        configured_model = config.models.get(model_id)
        if configured_model is None:
            typer.echo(f"Error: node '{node_id}' references unknown model '{model_id}'", err=True)
            raise typer.Exit(1)
        repo_id = configured_model.source.repo.strip()
        if not repo_id:
            typer.echo(f"Error: models.{model_id}.source.repo is required for full node sync", err=True)
            raise typer.Exit(1)
        if repo_id not in repo_ids:
            repo_ids.append(repo_id)
    return repo_ids


def _assigned_model_dirs_for_node(config: ClusterConfig, node_id: str, runtime_node: Node) -> set[str]:
    repo_ids = _assigned_repo_ids_for_node(config, node_id, runtime_node)
    return {
        build_artifact_identity(repo_id).model_dir_name
        for repo_id in repo_ids
    }


def _list_node_cache_model_dirs(runtime_node: Node, *, timeout: int) -> list[str]:
    if runtime_node.home_dir is None:
        runtime_node.home_dir = f"/Users/{runtime_node.user}"
    models_dir = f"{runtime_node.home_dir}/.omlx/models"
    command = (
        "set -euo pipefail; "
        f"MODELS_DIR={shlex.quote(models_dir)}; "
        "if [ ! -d \"$MODELS_DIR\" ]; then exit 0; fi; "
        "find \"$MODELS_DIR\" -mindepth 2 -maxdepth 2 -type d"
    )
    result = ssh_run(
        runtime_node.user,
        runtime_node.host,
        command,
        timeout=timeout,
        shell=runtime_node.shell,
    )
    if result.returncode != 0:
        typer.echo(f"Error: failed to list node cache model directories on {runtime_node.host}", err=True)
        if result.stderr:
            typer.echo(result.stderr.strip(), err=True)
        raise typer.Exit(result.returncode)

    model_dirs: list[str] = []
    prefix = f"{models_dir}/"
    for raw_line in result.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(prefix):
            line = line.removeprefix(prefix)
        if "/" not in line:
            continue
        model_dirs.append(line)
    return sorted(dict.fromkeys(model_dirs))


def _prune_node_cache_models(
    *,
    config: ClusterConfig,
    node_id: str,
    runtime_node: Node,
    dry_run: bool,
    timeout: int,
) -> None:
    if runtime_node.home_dir is None:
        runtime_node.home_dir = f"/Users/{runtime_node.user}"
    assigned_model_dirs = _assigned_model_dirs_for_node(config, node_id, runtime_node)
    current_model_dirs = _list_node_cache_model_dirs(runtime_node, timeout=timeout)
    stale_model_dirs = [model_dir for model_dir in current_model_dirs if model_dir not in assigned_model_dirs]

    typer.echo("")
    typer.echo("== Cache Prune ==")
    typer.echo(f"assigned_models: {len(assigned_model_dirs)}")
    typer.echo(f"cached_models: {len(current_model_dirs)}")
    if not stale_model_dirs:
        typer.echo("status: prune not needed")
        return

    for model_dir in stale_model_dirs:
        typer.echo(f"prune_model_dir: {model_dir}")

    if dry_run:
        typer.echo("mode: dry-run")
        return

    for model_dir in stale_model_dirs:
        absolute_model_dir = f"{runtime_node.home_dir}/.omlx/models/{model_dir}"
        result = ssh_run(
            runtime_node.user,
            runtime_node.host,
            f"rm -rf {shlex.quote(absolute_model_dir)}",
            timeout=timeout,
            shell=runtime_node.shell,
        )
        if result.returncode != 0:
            typer.echo(f"Error: prune failed for {model_dir} on {runtime_node.host}", err=True)
            if result.stderr:
                typer.echo(result.stderr.strip(), err=True)
            raise typer.Exit(result.returncode)

    typer.echo(f"status: pruned {len(stale_model_dirs)} model_dir(s)")


def _resolve_cluster_smoke_inputs(
    config: ClusterConfig,
    *,
    model: str | None,
    alias: str | None,
    client_id: str | None,
    timeout: float | None,
) -> tuple[str, str, str, float]:
    resolved_alias = alias or config.operations.smoke.alias
    resolved_model = model or config.operations.smoke.model
    resolved_client_id = client_id or config.operations.smoke.client_id
    resolved_timeout = timeout or config.operations.smoke.timeout

    if not resolved_alias:
        typer.echo("Error: --alias is required unless operations.smoke.alias is set", err=True)
        raise typer.Exit(1)
    if not resolved_model:
        configured_model = config.models.get(resolved_alias)
        if configured_model is not None:
            resolved_model = configured_model.runtime_model_id
    if not resolved_model:
        typer.echo(
            "Error: --model is required unless operations.smoke.model is set "
            "or operations.smoke.alias names a configured model",
            err=True,
        )
        raise typer.Exit(1)
    if not resolved_client_id:
        typer.echo("Error: --client-id is required unless operations.smoke.client_id is set", err=True)
        raise typer.Exit(1)

    return resolved_model, resolved_alias, resolved_client_id, resolved_timeout


def _print_runtime_node_header(node: str, runtime_node: Node) -> None:
    typer.echo(f"node: {node}")
    typer.echo(f"runtime: {_runtime(runtime_node).type}")
    typer.echo(f"management_host: {runtime_node.host}")
    if runtime_node.fabric_host:
        typer.echo("fabric_host: true")


def _sanitize_model_alias(candidate: str) -> str:
    normalized = re.sub(r"[^a-z0-9]+", "-", candidate.strip().lower()).strip("-")
    return normalized or "model"


def _unique_model_alias(base_alias: str, existing: set[str]) -> str:
    if base_alias not in existing:
        return base_alias
    suffix = 2
    while f"{base_alias}-{suffix}" in existing:
        suffix += 1
    return f"{base_alias}-{suffix}"


def _derive_model_alias(repo_id: str, existing: set[str]) -> str:
    identity = build_artifact_identity(repo_id)
    base_alias = _sanitize_model_alias(identity.repo_name)
    return _unique_model_alias(base_alias, existing)


def _fetch_hf_model_metadata(repo_id: str, *, timeout: float) -> dict:
    response = httpx.get(f"https://huggingface.co/api/models/{repo_id}", timeout=timeout)
    if response.status_code == 404:
        msg = f"Hugging Face model not found: {repo_id}"
        raise ValueError(msg)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        msg = f"Unexpected Hugging Face API payload for: {repo_id}"
        raise ValueError(msg)
    return payload


def _extract_hf_model_hints(metadata: dict) -> tuple[float | None, int | None, int | None, str]:
    used_storage = metadata.get("usedStorage")
    disk_gb: float | None = None
    if isinstance(used_storage, int) and used_storage > 0:
        disk_gb = round(used_storage / (1024**3), 1)

    config = metadata.get("config") if isinstance(metadata.get("config"), dict) else {}
    quantization = config.get("quantization_config") if isinstance(config.get("quantization_config"), dict) else {}
    quant_bits = quantization.get("bits") if isinstance(quantization.get("bits"), int) else None

    max_context: int | None = None
    for value in (
        config.get("max_position_embeddings"),
        config.get("text_config", {}).get("max_position_embeddings")
        if isinstance(config.get("text_config"), dict)
        else None,
    ):
        if isinstance(value, int) and value > 0:
            max_context = value
            break

    pipeline_tag = str(metadata.get("pipeline_tag", "")).strip()
    return disk_gb, quant_bits, max_context, pipeline_tag


def _model_notes_text(*, pipeline_tag: str, quant_bits: int | None) -> str:
    hints: list[str] = []
    if pipeline_tag:
        hints.append(f"pipeline={pipeline_tag}")
    if quant_bits is not None:
        hints.append(f"quant_bits={quant_bits}")
    suffix = f" ({', '.join(hints)})" if hints else ""
    return f"Auto-added from Hugging Face metadata{suffix}. Review before node assignment."


def _model_yaml_block(
    *,
    alias: str,
    repo_id: str,
    runtime_model_id: str,
    disk_gb: float | None,
    max_context: int | None,
    notes: str,
) -> list[str]:
    lines = [
        f"  {alias}:",
        "    source:",
        f'      repo: "{repo_id}"',
        f"    runtime_model_id: {runtime_model_id}",
    ]
    if disk_gb is not None:
        lines.append(f"    disk_gb: {disk_gb:.1f}")
    if max_context is not None:
        lines.append(f"    max_context: {max_context}")
    escaped_notes = notes.replace("'", "''")
    lines.append(f"    notes: '{escaped_notes}'")
    return lines


def _insert_model_yaml_block(tfconfig_path: Path, block_lines: list[str], *, alias: str) -> None:
    text = tfconfig_path.read_text()
    raw = yaml.safe_load(text)
    if not isinstance(raw, dict):
        msg = "tfconfig.yaml must contain a top-level mapping"
        raise ValueError(msg)
    models = raw.get("models")
    if not isinstance(models, dict):
        msg = "tfconfig.yaml must contain a top-level 'models' mapping"
        raise ValueError(msg)
    if alias in models:
        msg = f"models.{alias} already exists"
        raise ValueError(msg)

    lines = text.splitlines()
    models_start: int | None = None
    insert_index: int | None = None
    for idx, line in enumerate(lines):
        if models_start is None:
            if re.match(r"^models:\s*$", line):
                models_start = idx
            continue

        if re.match(r"^[A-Za-z0-9_-]+:\s*$", line):
            insert_index = idx
            break

    if models_start is None:
        msg = "Could not find top-level 'models:' section in tfconfig.yaml"
        raise ValueError(msg)
    if insert_index is None:
        insert_index = len(lines)

    while insert_index > models_start + 1 and lines[insert_index - 1].strip() == "":
        insert_index -= 1

    insertion = [""] + block_lines + [""]
    updated_lines = [*lines[:insert_index], *insertion, *lines[insert_index:]]
    tfconfig_path.write_text("\n".join(updated_lines) + "\n")


@config_app.command("add-model")
def config_add_model(
    repo: str = typer.Option(..., "--repo", help="Hugging Face repo id, for example mlx-community/Qwen3.6-27B-mxfp8."),
    alias: str | None = typer.Option(None, "--alias", help="Optional TF alias. Defaults to a slug from the repo name."),
    dry_run: bool = typer.Option(
        True,
        "--dry-run/--apply",
        help="Print the model entry without writing by default.",
    ),
    timeout: float = typer.Option(
        15.0,
        "--timeout",
        help="HTTP timeout in seconds for Hugging Face source verification.",
    ),
) -> None:
    """Verify a Hugging Face model and append an unassigned models.<alias> entry to tfconfig.yaml."""
    config, repo_root = _load_config()
    config_path = repo_root / "tfconfig.yaml"

    try:
        identity = build_artifact_identity(repo)
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc

    existing_aliases = set(config.models.keys())
    resolved_alias = alias.strip() if alias is not None else _derive_model_alias(repo, existing_aliases)
    if not resolved_alias:
        typer.echo("Error: --alias cannot be empty", err=True)
        raise typer.Exit(1)

    if alias is not None:
        resolved_alias = _sanitize_model_alias(resolved_alias)
    if resolved_alias in existing_aliases:
        typer.echo(f"Error: models.{resolved_alias} already exists", err=True)
        raise typer.Exit(1)

    typer.echo(f"hf_source: checking {repo}")
    try:
        metadata = _fetch_hf_model_metadata(repo, timeout=timeout)
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc
    except httpx.HTTPError as exc:
        typer.echo(f"Error: Hugging Face source check failed: {exc}", err=True)
        raise typer.Exit(1) from exc

    disk_gb, quant_bits, max_context, pipeline_tag = _extract_hf_model_hints(metadata)
    notes = _model_notes_text(pipeline_tag=pipeline_tag, quant_bits=quant_bits)
    block_lines = _model_yaml_block(
        alias=resolved_alias,
        repo_id=repo,
        runtime_model_id=identity.runtime_model_id,
        disk_gb=disk_gb,
        max_context=max_context,
        notes=notes,
    )

    typer.echo("tfconfig_entry:")
    for line in block_lines:
        typer.echo(line)

    if dry_run:
        typer.echo("mode: dry-run")
        return

    try:
        _insert_model_yaml_block(config_path, block_lines, alias=resolved_alias)
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc

    typer.echo(f"status: added models.{resolved_alias} to {config_path}")
    typer.echo("status: no node assignments were changed")


@config_app.command("lint")
def config_lint() -> None:
    """Validate Thunder Forge desired state before generating runtime/router config."""
    from thunder_forge.cluster.config import lint_cluster_config

    config, _ = _load_config()
    issues = lint_cluster_config(config)
    if not issues:
        typer.echo("config: ok")
        return

    typer.echo("config: issues found")
    for issue in issues:
        typer.echo(f"{issue.severity}: {issue.path}: {issue.message}")
    if any(issue.severity == "error" for issue in issues):
        raise typer.Exit(1)


def _print_launchd_service_result(result, *, manager: str, dry_run: bool) -> None:
    systemd_layout = manager == "systemd" or result.plist_path.endswith(".service")
    manager_display = "systemd (daemon alias)" if manager == "daemon" and systemd_layout else manager
    typer.echo(f"service: {result.service}")
    typer.echo(f"manager: {manager_display}")
    path_label = "unit_path" if systemd_layout else "plist_path"
    staging_label = "staging_unit_path" if systemd_layout else "staging_plist_path"
    content_label = "unit" if systemd_layout else "plist"
    typer.echo(f"{path_label}: {result.plist_path}")
    if result.staging_plist_path:
        typer.echo(f"{staging_label}: {result.staging_plist_path}")
    typer.echo(f"label: {result.label}")
    typer.echo(f"mode: {'dry-run' if dry_run else 'apply'}")
    if result.plist_content:
        typer.echo(f"{content_label}:")
        for line in result.plist_content.splitlines():
            typer.echo(f"  {line}")
    if result.commands:
        typer.echo("commands:")
        for cmd in result.commands:
            typer.echo(f"  - {cmd}")
    if result.applied:
        typer.echo(f"service_label_verified: {'yes' if result.service_label_verified else 'no'}")
        typer.echo(f"health_ok: {'yes' if result.health_ok else 'no'}")
        if result.ok:
            typer.echo("status: restarted")
    for error in result.errors:
        typer.echo(f"Error: {error}", err=True)


def _service_result_failed(result) -> bool:
    return bool(result.errors) or (result.applied and not result.ok)


def _restart_omlx_runtime_strict(
    *,
    runtime_node: Node,
    apply: bool,
    timeout: int,
) -> tuple[object, bool]:
    """Restart oMLX and retry once on transient failure.

    Returns (result, retried) where retried indicates whether a second attempt was made.
    """
    first_result = run_omlx_daemon_restart(runtime_node, apply=apply, timeout=timeout)
    if not apply or not _service_result_failed(first_result):
        return first_result, False

    retry_result = run_omlx_daemon_restart(runtime_node, apply=apply, timeout=timeout)
    if _service_result_failed(retry_result):
        merged_errors: list[str] = []
        if first_result.errors:
            merged_errors.extend([f"attempt1: {error}" for error in first_result.errors])
        if retry_result.errors:
            merged_errors.extend([f"attempt2: {error}" for error in retry_result.errors])
        if merged_errors:
            retry_result.errors = merged_errors
    return retry_result, True


def _gateway_operator_user(config: ClusterConfig, user: str) -> str:
    if user:
        return user
    try:
        return config.gateway.user or os.environ.get("USER", "")
    except ValueError:
        return os.environ.get("USER", "")


def _frontend_system_manager() -> str:
    return "systemd" if platform.system() == "Linux" else "daemon"


def _gateway_frontend_setup_reason() -> str:
    if platform.system() == "Linux":
        return "install Olla + TF edge systemd services"
    return "install Olla + TF edge LaunchDaemons"


def _print_gateway_daemon_setup_result(result: GatewayDaemonSetupResult, *, dry_run: bool) -> None:
    systemd_layout = any(service.plist_path.endswith(".service") for service in result.services)
    typer.echo("scope: gateway")
    typer.echo("manager: systemd (daemon alias)" if systemd_layout else "manager: daemon")
    typer.echo(f"operator_user: {result.user}")
    typer.echo(f"admin_user: {result.admin_user or '(direct sudo)'}")
    typer.echo(f"sudoers_path: {result.sudoers_path}")
    typer.echo(f"script_path: {result.script_path}")
    typer.echo(f"mode: {'dry-run' if dry_run else 'apply'}")
    if result.services:
        typer.echo("services:")
        for service in result.services:
            service_systemd = service.plist_path.endswith(".service")
            path_label = "unit_path" if service_systemd else "plist_path"
            staging_label = "staging_unit_path" if service_systemd else "staging_plist_path"
            typer.echo(f"  - {service.service}: {service.label}")
            typer.echo(f"    {path_label}: {service.plist_path}")
            typer.echo(f"    {staging_label}: {service.staging_plist_path}")
    if dry_run and result.script_content:
        typer.echo("script:")
        for line in result.script_content.splitlines():
            typer.echo(f"  {line}")
    if result.commands:
        typer.echo("commands:")
        for cmd in result.commands:
            typer.echo(f"  - {cmd}")
    if result.applied:
        typer.echo(f"sudoers_verified: {'yes' if result.sudoers_verified else 'no'}")
        typer.echo(f"service_labels_verified: {'yes' if result.service_labels_verified else 'no'}")
        typer.echo(f"health_ok: {'yes' if result.health_ok else 'no'}")
        if result.ok:
            typer.echo("status: daemon setup complete")
    for error in result.errors:
        typer.echo(f"Error: {error}", err=True)


def _node_ids_with_role(config: ClusterConfig, role: NodeRole) -> list[str]:
    return [name for name, node in config.nodes.items() if node.has_role(role)]


def _resolve_prepare_targets(config: ClusterConfig, target: str | None) -> tuple[list[str], list[str], list[str]]:
    if target:
        if target not in config.nodes:
            typer.echo(f"Error: node '{target}' not found", err=True)
            raise typer.Exit(1)
        node = config.nodes[target]
        gateway_names = [target] if node.has_role(NodeRole.GATEWAY) else []
        cache_names = [target] if node.has_role(NodeRole.CACHE) else []
        inference_names = [target] if node.has_role(NodeRole.INFERENCE) else []
        if not gateway_names and not cache_names and not inference_names:
            typer.echo(f"Error: node '{target}' has no prepare role", err=True)
            raise typer.Exit(1)
        return gateway_names, cache_names, inference_names

    gateway_names = _node_ids_with_role(config, NodeRole.GATEWAY)[:1]
    cache_names = _node_ids_with_role(config, NodeRole.CACHE)
    inference_names = list(config.compute_nodes.keys())
    return gateway_names, cache_names, inference_names


def _print_prepare_plan(
    *,
    target: str | None,
    dry_run: bool,
    gateway_names: list[str],
    cache_names: list[str],
    inference_names: list[str],
    config: ClusterConfig,
) -> None:
    typer.echo("Thunder Forge cluster prepare")
    typer.echo(f"target: {target or 'all'}")
    typer.echo(f"mode: {'dry-run' if dry_run else 'apply'}")
    typer.echo("plan:")
    if gateway_names:
        for name in gateway_names:
            node = config.nodes[name]
            typer.echo(f"  gateway: {name} ({node.host}) -> Olla + TF edge")
    else:
        typer.echo("  gateway: skipped")
    if cache_names:
        for name in cache_names:
            node = config.nodes[name]
            typer.echo(f"  cache: {name} ({node.host}) -> oMLX model hub")
    else:
        typer.echo("  cache: skipped")
    if inference_names:
        typer.echo(f"  inference: {', '.join(inference_names)} -> oMLX LaunchDaemon")
    else:
        typer.echo("  inference: skipped")


def _edge_status_base_url(config: ClusterConfig) -> str:
    try:
        gateway_host = config.gateway.host
    except ValueError:
        gateway_host = "127.0.0.1"
    return f"http://{gateway_host}:{config.services.edge_port}"


def _fetch_cluster_status_payload(config: ClusterConfig, *, target: str | None) -> dict[str, object]:
    base_url = _edge_status_base_url(config)
    params = {"target": target} if target else None
    # Anonymous /status answers with the reduced liveness payload; the admin token
    # (repo .env, loaded by _load_config) unlocks the full per-node detail.
    token = os.environ.get(USAGE_TOKEN_ENV, "").strip()
    headers = {"Authorization": f"Bearer {token}"} if token else None
    with httpx.Client(base_url=base_url, timeout=30.0, trust_env=False) as client:
        try:
            response = client.get("/status", params=params, headers=headers)
        except httpx.HTTPError as exc:
            typer.echo(f"Error: failed to fetch cluster status from {base_url}: {exc}", err=True)
            raise typer.Exit(1)
    try:
        payload = response.json()
    except ValueError as exc:
        typer.echo(f"Error: edge status endpoint returned invalid JSON: {exc}", err=True)
        raise typer.Exit(1) from exc
    if not isinstance(payload, dict):
        typer.echo("Error: edge status endpoint returned an invalid payload", err=True)
        raise typer.Exit(1)
    if payload.get("error"):
        typer.echo(f"Error: edge status endpoint error: {payload['error']}", err=True)
        raise typer.Exit(1)
    if token:
        # The edge skipped these lookups because the request was anonymous; do not pay for them
        # here either, or "prints the reduced payload" would be false.
        _enrich_cluster_status_payload_with_olla_version(payload)
        _enrich_cluster_status_payload_with_omlx_version(payload)
        # Only the full payload carries model statuses. Normalising the reduced one would
        # rewrite "warm, 1 loaded" as "cold, 0 loaded" — a plausible-looking lie.
        _normalize_cluster_status_payload(payload)
    return payload


def _enrich_cluster_status_payload_with_olla_activity(
    config: ClusterConfig, payload: dict[str, object]
) -> None:
    try:
        gateway_host = config.gateway.host
    except ValueError:
        return
    try:
        with httpx.Client(
            base_url=f"http://{gateway_host}:{config.services.olla_port}",
            timeout=5.0,
            trust_env=False,
        ) as client:
            response = client.get("/internal/status")
        if not response.is_success:
            return
        status_payload = response.json()
    except (httpx.HTTPError, ValueError):
        return
    if not isinstance(status_payload, dict):
        return

    system = status_payload.get("system")
    active_connections = system.get("active_connections") if isinstance(system, dict) else None
    if isinstance(active_connections, int) and not isinstance(active_connections, bool):
        summary = payload.setdefault("summary", {})
        if isinstance(summary, dict):
            summary["active_connections"] = active_connections
            summary["traffic_state"] = "ACTIVE" if active_connections > 0 else "IDLE"
            summary["traffic_source"] = "olla /internal/status"

    endpoint_connections: list[dict[str, object]] = []
    endpoints = status_payload.get("endpoints")
    if isinstance(endpoints, list):
        endpoint_connections = [item for item in endpoints if isinstance(item, dict)]
    inference = payload.get("inference")
    if not isinstance(inference, list):
        return
    for node in inference:
        if not isinstance(node, dict):
            continue
        node_id = str(node.get("name", "")).lower()
        node_host = str(node.get("host", "")).lower()
        matched_connections = 0
        matched = False
        for endpoint in endpoint_connections:
            endpoint_name = str(endpoint.get("name", "")).lower()
            if node_id and (node_id in endpoint_name or node_host in endpoint_name):
                connections = endpoint.get("connections")
                if isinstance(connections, int) and not isinstance(connections, bool):
                    matched_connections += connections
                    matched = True
        if matched:
            node["active_connections"] = matched_connections
            node["traffic_state"] = "ACTIVE" if matched_connections > 0 else "IDLE"


def _normalize_version_token(value: str) -> str:
    return value.strip().lower().removeprefix("v")


def _latest_omlx_release_version(*, timeout: int = 5) -> str:
    request = urllib.request.Request(LATEST_OMLX_RELEASE_API, headers={"User-Agent": "thunder-forge"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode())
    except (OSError, TimeoutError, ValueError, TypeError):
        return ""
    latest = str(payload.get("tag_name", "")).strip()
    return latest


def _enrich_cluster_status_payload_with_omlx_version(payload: dict[str, object]) -> None:
    summary_raw = payload.get("summary")
    if isinstance(summary_raw, dict):
        summary = summary_raw
    else:
        summary = {}
        payload["summary"] = summary

    if summary.get("latest_omlx_version") not in {None, "", "unknown"}:
        return

    inference_raw = payload.get("inference")
    inference_nodes = inference_raw if isinstance(inference_raw, list) else []
    omlx_versions: list[str] = []
    for node in inference_nodes:
        if not isinstance(node, dict):
            continue
        version = str(node.get("omlx_version", "")).strip()
        if version and version != "unknown":
            omlx_versions.append(version)

    known_versions = sorted(set(omlx_versions))
    unknown_count = 0
    if isinstance(inference_raw, list):
        unknown_count = sum(
            1
            for node in inference_raw
            if isinstance(node, dict) and str(node.get("omlx_version", "")).strip() in {"", "unknown"}
        )

    latest_omlx = _latest_omlx_release_version(timeout=5)
    summary["latest_omlx_version"] = latest_omlx or "unknown"

    normalized_latest_omlx = _normalize_version_token(latest_omlx)
    normalized_known_versions = sorted({_normalize_version_token(version) for version in known_versions})
    if len(known_versions) > 1:
        summary["omlx_upgrade_hint"] = f"yes (version drift: {', '.join(known_versions)})"
    elif (
        normalized_latest_omlx
        and normalized_known_versions
        and normalized_known_versions[0] != normalized_latest_omlx
    ):
        summary["omlx_upgrade_hint"] = f"yes (latest={latest_omlx}, installed={known_versions[0]})"
    elif unknown_count:
        summary["omlx_upgrade_hint"] = "check (unknown versions present)"
    else:
        summary["omlx_upgrade_hint"] = "no (versions aligned)"


def _enrich_cluster_status_payload_with_olla_version(payload: dict[str, object]) -> None:
    gateway_raw = payload.get("gateway")
    if not isinstance(gateway_raw, dict):
        return
    installed = str(gateway_raw.get("olla_version", "")).strip()
    latest = str(gateway_raw.get("latest_olla_version", "")).strip()
    if latest in {"", "unknown"}:
        latest = _latest_olla_release_version(timeout=5)
    gateway_raw["latest_olla_version"] = latest or "unknown"
    if latest and installed and installed != "unknown":
        gateway_raw["upgrade"] = (
            "no" if _normalize_version_token(installed) == _normalize_version_token(latest) else "yes"
        )
    else:
        gateway_raw["upgrade"] = "unknown"


def _normalize_cluster_status_payload(payload: dict[str, object]) -> None:
    inference = payload.get("inference")
    inference_nodes = [item for item in inference if isinstance(item, dict)] if isinstance(inference, list) else []
    for node in inference_nodes:
        model_statuses = node.get("model_statuses")
        if isinstance(model_statuses, list) and model_statuses:
            continue
        hot_loaded_models = node.get("hot_loaded_models")
        if not isinstance(hot_loaded_models, list):
            continue
        node["model_statuses"] = [
            {"id": str(model), "state": "loaded"}
            for model in hot_loaded_models
            if isinstance(model, str) and model.strip()
        ]

    model_statuses = [
        status
        for node in inference_nodes
        for status in node.get("model_statuses", [])
        if isinstance(status, dict)
    ]
    loaded_count = sum(1 for status in model_statuses if status.get("state") == "loaded")
    loading_count = sum(1 for status in model_statuses if status.get("state") == "loading")
    recent_count = sum(
        1
        for status in model_statuses
        if status.get("state") == "loaded"
        and isinstance(status.get("idle_seconds"), (int, float))
        and status["idle_seconds"] < 60
    )
    stale_count = sum(
        1
        for status in model_statuses
        if status.get("state") == "loaded"
        and isinstance(status.get("idle_seconds"), (int, float))
        and status["idle_seconds"] >= 60
    )
    idle_data_count = sum(
        1
        for status in model_statuses
        if status.get("state") == "loaded" and isinstance(status.get("idle_seconds"), (int, float))
    )
    healthy = bool(inference_nodes) and all(
        node.get("health") == "ok" and node.get("models") == "ok" for node in inference_nodes
    )
    summary = payload.get("summary")
    if not isinstance(summary, dict):
        summary = {}
        payload["summary"] = summary
    summary.update(
        {
            "inference_total": len(inference_nodes),
            "inference_healthy": sum(
                1 for node in inference_nodes if node.get("health") == "ok" and node.get("models") == "ok"
            ),
            "loaded_models": loaded_count,
            "loading_models": loading_count,
            "recently_used_models": recent_count,
            "stale_loaded_models": stale_count,
            "idle_data_available": idle_data_count > 0,
            "recent_idle_threshold_seconds": 60,
            "readiness": "warm" if healthy and loaded_count else "cold" if healthy and not loading_count else "partial",
            "utilization": "unknown",
        }
    )


def _enrich_cluster_status_payload_with_direct_model_status(
    config: ClusterConfig, payload: dict[str, object]
) -> None:
    inference = payload.get("inference")
    if not isinstance(inference, list):
        return
    active_total = 0
    waiting_total = 0
    activity_nodes = 0
    for node_payload in inference:
        if not isinstance(node_payload, dict):
            continue
        node_id = node_payload.get("name")
        if not isinstance(node_id, str):
            continue
        runtime_node = config.nodes.get(node_id)
        if runtime_node is None or runtime_node.runtime is None:
            continue
        base_url = f"http://{runtime_node.host}:{runtime_node.runtime.port}"
        needs_models = not isinstance(node_payload.get("model_statuses"), list)
        health = check_omlx_health(base_url, timeout=5.0, include_models=needs_models)
        if needs_models and not health.status_ok:
            continue
        if health.active_requests is not None:
            node_payload["active_requests"] = health.active_requests
            node_payload["traffic_state"] = "ACTIVE" if health.active_requests > 0 else "IDLE"
            active_total += health.active_requests
            waiting_total += health.waiting_requests or 0
            activity_nodes += 1
        if needs_models:
            node_payload["model_statuses"] = normalize_model_statuses(
                health.model_statuses,
                map_aliases=lambda model_ids: map_runtime_models_to_aliases(
                    config, runtime_node, model_ids, include_unmanaged=False
                ),
            )
    if activity_nodes:
        summary = payload.setdefault("summary", {})
        if isinstance(summary, dict):
            summary["active_connections"] = active_total
            summary["waiting_requests"] = waiting_total
            summary["traffic_state"] = "ACTIVE" if active_total > 0 else "IDLE"
            summary["traffic_source"] = "oMLX /api/status"


def _format_model_idle(seconds: object) -> str:
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or seconds < 0:
        return "-"
    total_seconds = int(seconds)
    if total_seconds < 60:
        return f"{total_seconds}s"
    minutes, remaining_seconds = divmod(total_seconds, 60)
    if minutes < 60:
        return f"{minutes}m{remaining_seconds:02d}s"
    hours, remaining_minutes = divmod(minutes, 60)
    return f"{hours}h{remaining_minutes:02d}m"


def _format_model_size(size: object) -> str:
    if not isinstance(size, (int, float)) or isinstance(size, bool) or size < 0:
        return "-"
    size_gb = float(size) / (1024**3)
    return f"{size_gb:.1f}G"


def _status_view(payload: dict[str, object]) -> dict[str, object]:
    inference = payload.get("inference")
    inference_nodes = [item for item in inference if isinstance(item, dict)] if isinstance(inference, list) else []
    model_statuses = [
        (str(node.get("name", "node")), status)
        for node in inference_nodes
        for status in node.get("model_statuses", [])
        if isinstance(status, dict)
    ]
    loaded_count = sum(1 for _, status in model_statuses if status.get("state") == "loaded")
    recent_count = sum(
        1
        for _, status in model_statuses
        if status.get("state") == "loaded"
        and isinstance(status.get("idle_seconds"), (int, float))
        and status["idle_seconds"] < 60
    )
    stale_count = sum(
        1
        for _, status in model_statuses
        if status.get("state") == "loaded"
        and isinstance(status.get("idle_seconds"), (int, float))
        and status["idle_seconds"] >= 60
    )
    idle_data_count = sum(
        1
        for _, status in model_statuses
        if status.get("state") == "loaded" and isinstance(status.get("idle_seconds"), (int, float))
    )
    healthy_count = sum(1 for node in inference_nodes if node.get("health") == "ok" and node.get("models") == "ok")
    summary = payload.get("summary")
    if not model_statuses and isinstance(summary, dict):
        # Anonymous payload: the edge publishes counts, not the statuses they were counted from.
        reported_loaded = summary.get("loaded_models")
        if isinstance(reported_loaded, int) and not isinstance(reported_loaded, bool):
            loaded_count = reported_loaded
    active_requests = summary.get("active_requests") if isinstance(summary, dict) else None
    if not isinstance(active_requests, int):
        active_requests = summary.get("active_connections") if isinstance(summary, dict) else None
    return {
        "inference_nodes": inference_nodes,
        "model_statuses": model_statuses,
        "healthy_count": healthy_count,
        "loaded_count": loaded_count,
        "recent_count": recent_count,
        "stale_count": stale_count,
        "idle_data_count": idle_data_count,
        "distinct_count": len({status.get("id") for _, status in model_statuses}) if model_statuses else "-",
        "active_requests": active_requests,
    }


def _status_node_view(node: dict[str, object]) -> dict[str, object]:
    statuses = [status for status in node.get("model_statuses", []) if isinstance(status, dict)]
    loaded_count = sum(1 for status in statuses if status.get("state") == "loaded")
    recent_count = sum(
        1
        for status in statuses
        if status.get("state") == "loaded"
        and isinstance(status.get("idle_seconds"), (int, float))
        and status["idle_seconds"] < 60
    )
    idle_data_count = sum(
        1
        for status in statuses
        if status.get("state") == "loaded" and isinstance(status.get("idle_seconds"), (int, float))
    )
    return {
        "statuses": statuses,
        "loaded_count": loaded_count,
        "recent_count": recent_count,
        "idle_data_count": idle_data_count,
    }


def _active_model_users(payload: dict[str, object]) -> dict[tuple[str, str], set[str]]:
    requests = payload.get("active_edge_requests")
    if not isinstance(requests, list):
        return {}
    inference = payload.get("inference")
    active_nodes = {
        str(node.get("name"))
        for node in inference
        if isinstance(node, dict)
        and isinstance(node.get("name"), str)
        and isinstance(node.get("active_requests"), int)
        and not isinstance(node.get("active_requests"), bool)
        and node["active_requests"] > 0
    } if isinstance(inference, list) else set()
    active_users: dict[tuple[str, str], set[str]] = {}
    for request in requests:
        if not isinstance(request, dict):
            continue
        model = request.get("model")
        client_id = request.get("client_id")
        if isinstance(model, str) and model and isinstance(client_id, str) and client_id:
            request_node = request.get("node")
            node_names = {request_node} if isinstance(request_node, str) and request_node else active_nodes
            if len(node_names) == 1:
                node_name = next(iter(node_names))
                active_users.setdefault((node_name, model), set()).add(client_id)
    return active_users


def _model_status_aliases(status: dict) -> list[str]:
    aliases = status.get("aliases")
    if isinstance(aliases, list) and aliases and all(isinstance(a, str) and a for a in aliases):
        return aliases
    return [str(status.get("id", status.get("runtime_id", "model")))]


def _model_display_id(status: dict) -> str:
    aliases = _model_status_aliases(status)
    runtime_id = str(status.get("runtime_id", aliases[0]))
    if len(aliases) > 1:
        return f"{','.join(aliases)} ({runtime_id})"
    return aliases[0]


def _expand_alias_rows(status: dict) -> list[dict[str, object]]:
    """Expand one runtime-model status into one row per configured alias.

    The alias label becomes the row identity; the shared runtime model id and
    size are carried on every row so the display can render one row per alias.
    Idle time is per alias too (from the edge access log, like the TF user);
    aliases without a recorded access show "-" instead of the shared runtime
    model's idle.
    """
    aliases = _model_status_aliases(status)
    runtime_id = str(status.get("runtime_id", aliases[0]))
    actual_size = status.get("actual_size")
    tf_user_by_alias = status.get("tf_user_by_alias")
    idle_by_alias = status.get("idle_seconds_by_alias")
    rows: list[dict[str, object]] = []
    for index, alias in enumerate(aliases):
        if isinstance(tf_user_by_alias, dict):
            tf_user = tf_user_by_alias.get(alias, "-")
        else:
            tf_user = status.get("tf_user", "-")
        if isinstance(idle_by_alias, dict):
            idle_seconds = idle_by_alias.get(alias)
        else:
            idle_seconds = status.get("idle_seconds")
        rows.append(
            {
                "alias": str(alias),
                "runtime_id": runtime_id,
                "actual_size": actual_size if index == 0 else None,
                "state": status.get("state", "unknown"),
                "idle_seconds": idle_seconds,
                "tf_user": tf_user,
            }
        )
    return rows


def _node_idle_seconds(node: dict[str, object]) -> float | None:
    active_requests = node.get("active_requests")
    if isinstance(active_requests, int) and active_requests > 0:
        return 0.0
    statuses = [status for status in node.get("model_statuses", []) if isinstance(status, dict)]
    idle_values = [
        float(status["idle_seconds"])
        for status in statuses
        if status.get("state") == "loaded" and isinstance(status.get("idle_seconds"), (int, float))
    ]
    return min(idle_values) if idle_values else None


def _print_cluster_status_rich(payload: dict[str, object], *, console: Console) -> None:
    view = _status_view(payload)
    inference_nodes = cast(list[dict[str, object]], view["inference_nodes"])
    model_statuses = cast(list[tuple[str, dict[str, object]]], view["model_statuses"])
    healthy_count = int(view["healthy_count"])
    loaded_count = int(view["loaded_count"])

    console.print("[bold]Thunder Forge cluster status[/bold]")
    console.print(f"Target: {payload.get('target', 'all')}")
    console.print()
    gateway = payload.get("gateway")
    if isinstance(gateway, dict):
        console.print(
            f"Gateway: {gateway.get('name', 'gateway')} Olla {gateway.get('olla_version', 'unknown')} "
            f"(latest {gateway.get('latest_olla_version', 'unknown')}, upgrade {gateway.get('upgrade', 'unknown')})"
        )
    cache = payload.get("cache")
    if isinstance(cache, list):
        for node in cache:
            if isinstance(node, dict):
                console.print(
                    f"Cache: {node.get('name', 'cache')} macOS {node.get('macos_version', 'unknown')}"
                )
    summary_payload = payload.get("summary")
    if isinstance(summary_payload, dict):
        console.print(
            f"Upgrades: Olla {gateway.get('upgrade', 'unknown') if isinstance(gateway, dict) else 'unknown'}, "
            f"oMLX {summary_payload.get('omlx_upgrade_hint', 'unknown')} "
            f"(latest {summary_payload.get('latest_omlx_version', 'unknown')})"
        )
    console.print()
    summary = Table(show_header=False, box=None, padding=(0, 2))
    summary.add_column(style="bold")
    summary.add_column()
    summary.add_row("Nodes", f"{healthy_count}/{len(inference_nodes)} healthy")
    summary.add_row("Loaded models", str(loaded_count))
    summary.add_row("Distinct models", str(view["distinct_count"]))
    summary_payload = payload.get("summary")
    if isinstance(view["active_requests"], int):
        summary.add_row(
            "Traffic",
            f"{summary_payload.get('traffic_state', 'UNKNOWN') if isinstance(summary_payload, dict) else 'UNKNOWN'} "
            f"({view['active_requests']} active requests, "
            f"{summary_payload.get('waiting_requests', 0)} waiting)",
        )
    active_edge_requests = payload.get("active_edge_requests")
    if isinstance(active_edge_requests, list) and active_edge_requests:
        summary.add_row(
            "Current requests",
            ", ".join(
                f"{item.get('model', 'unknown')} ({item.get('client_id', 'unknown')})"
                for item in active_edge_requests
                if isinstance(item, dict)
            ),
        )
    console.print(summary)
    console.print()

    node_table = Table(title="Nodes")
    node_table.add_column("Node", style="bold")
    node_table.add_column("Health")
    node_table.add_column("macOS")
    node_table.add_column("oMLX")
    node_table.add_column("Loaded", justify="right")
    node_table.add_column("Idle", justify="right")
    for node in inference_nodes:
        node_view = _status_node_view(node)
        # An anonymous payload carries no per-model statuses: show that, not a zero.
        node_loaded = str(node_view["loaded_count"]) if node.get("model_statuses") else "-"
        node_idle = _format_model_idle(_node_idle_seconds(node))
        health = "[green]OK[/green]" if node.get("health") == "ok" and node.get("models") == "ok" else "[red]FAIL[/red]"
        node_table.add_row(
            str(node.get("name", "node")),
            health,
            str(node.get("macos_version", "unknown")),
            str(node.get("omlx_version", "unknown")),
            str(node_loaded),
            node_idle,
        )
    console.print(node_table)
    console.print()

    admin_urls = [
        (str(node.get("name", "node")), str(node["admin_url"]))
        for node in inference_nodes
        if node.get("admin_url")
    ]
    if admin_urls:
        console.print("Admin URLs:")
        for node_name, admin_url in admin_urls:
            console.print(f"  {node_name}: [link={admin_url}]{admin_url}[/link]")
        console.print()

    if model_statuses:
        active_users = _active_model_users(payload)
        model_table = Table(title="Models")
        model_table.add_column("Node", style="bold")
        model_table.add_column("Alias")
        model_table.add_column("Model")
        model_table.add_column("TF User")
        model_table.add_column("State")
        model_table.add_column("Idle", justify="right")
        model_table.add_column("RAM", justify="right")
        for node_name, status in model_statuses:
            rows = _expand_alias_rows(status)
            for row in rows:
                alias = str(row["alias"])
                runtime_id = str(row["runtime_id"])
                model_label = runtime_id
                base_state = str(row.get("state", "unknown"))
                matched_users: set[str] = set()
                for active_key in ((node_name, alias) for alias in _model_status_aliases(status)):
                    matched_users |= active_users.get(active_key, set())
                state = "active" if matched_users else base_state
                tf_user = ", ".join(sorted(matched_users)) if matched_users else str(row.get("tf_user", "-"))
                state_style = {"loaded": "green", "loading": "yellow", "cold": "dim"}.get(
                    state, "bold green" if state == "active" else "red"
                )
                model_table.add_row(
                    node_name,
                    alias,
                    model_label,
                    tf_user,
                    f"[{state_style}]{state}[/{state_style}]",
                    _format_model_idle(row.get("idle_seconds")),
                    _format_model_size(row.get("actual_size")),
                )
        console.print(model_table)
        console.print()


def _build_line(build: object) -> str:
    """The one spelling of the build line, shared by serve and by `cluster status`."""
    values = build if isinstance(build, dict) else {}
    return (
        f"build: version={values.get('version', 'unknown')}"
        f" commit={values.get('commit', 'unknown')}"
        f" dirty={values.get('dirty', 'unknown')}"
    )


def _print_cluster_status_payload(
    payload: dict[str, object], *, config: ClusterConfig, plain: bool = False
) -> None:
    if not plain and sys.stdout.isatty():
        typer.echo(_build_line(payload.get("build")))
        _print_cluster_status_rich(payload, console=Console())
        return
    view = _status_view(payload)
    summary = payload.get("summary")
    gateway = payload.get("gateway")
    typer.echo("Thunder Forge cluster status")
    typer.echo(f"target: {payload.get('target', 'all')}")
    typer.echo(_build_line(payload.get("build")))
    typer.echo("")
    typer.echo("summary:")
    typer.echo(f"  nodes: {view['healthy_count']}/{len(view['inference_nodes'])} healthy")
    typer.echo(f"  loaded_models: {view['loaded_count']}")
    typer.echo(f"  distinct_models: {view['distinct_count']}")
    active_requests = view["active_requests"]
    if isinstance(active_requests, int):
        typer.echo(
            f"  traffic: {summary.get('traffic_state', 'UNKNOWN') if isinstance(summary, dict) else 'UNKNOWN'} "
            f"({active_requests} active requests, "
            f"{summary.get('waiting_requests', 0)} waiting)"
        )
    active_edge_requests = payload.get("active_edge_requests")
    if isinstance(active_edge_requests, list) and active_edge_requests:
        typer.echo(
            "  current_requests: "
            + ", ".join(
                f"{item.get('model', 'unknown')} ({item.get('client_id', 'unknown')})"
                for item in active_edge_requests
                if isinstance(item, dict)
            )
        )
    typer.echo("")

    if isinstance(gateway, dict):
        typer.echo(
            f"{gateway.get('name', 'gateway')}: olla_version={gateway.get('olla_version', 'unknown')} "
            f"latest={gateway.get('latest_olla_version', 'unknown')} upgrade={gateway.get('upgrade', 'unknown')}"
        )

    cache = payload.get("cache")
    if isinstance(cache, list):
        for node in cache:
            if isinstance(node, dict):
                typer.echo(
                    f"{node.get('name', 'cache')}: cache macos_version={node.get('macos_version', 'unknown')}"
                )
    if isinstance(summary, dict):
        if isinstance(gateway, dict):
            typer.echo(f"olla_upgrade: {gateway.get('upgrade', 'unknown')}")
        if summary.get("latest_omlx_version"):
            typer.echo(f"latest_omlx_version: {summary['latest_omlx_version']}")
        if summary.get("omlx_upgrade_hint"):
            typer.echo(f"omlx_upgrade_hint: {summary['omlx_upgrade_hint']}")
    typer.echo("")

    inference = payload.get("inference")
    active_users = _active_model_users(payload)
    if isinstance(inference, list):
        for node in inference:
            if not isinstance(node, dict):
                continue
            if node is not inference[0]:
                typer.echo("")
            typer.echo(
                f"{node.get('name', 'node')}: health={node.get('health', 'fail')} "
                f"models={node.get('models', 'fail')}"
            )
            typer.echo(f"  idle: {_format_model_idle(_node_idle_seconds(node))}")
            # Show admin URL if available
            admin_url = node.get("admin_url")
            if admin_url:
                typer.echo(f"  {admin_url}")
            typer.echo(f"  macos_version: {node.get('macos_version', 'unknown')}")
            typer.echo(f"  omlx_version: {node.get('omlx_version', 'unknown')}")
            served_models = node.get("served_models")
            if isinstance(served_models, list) and served_models:
                served_aliases = [str(item) for item in served_models]
                served_disk = _format_disk_gb(_sum_aliases_disk_gb(config, served_aliases))
                typer.echo(f"  served_models ({served_disk}): {', '.join(served_aliases)}")
            hot_loaded_models = node.get("hot_loaded_models")
            if isinstance(hot_loaded_models, list) and hot_loaded_models:
                hot_loaded_aliases = [str(item) for item in hot_loaded_models]
                hot_loaded_disk = _format_disk_gb(_sum_aliases_disk_gb(config, hot_loaded_aliases))
                typer.echo(f"  hot_loaded_models ({hot_loaded_disk}): {', '.join(hot_loaded_aliases)}")
            model_statuses = node.get("model_statuses")
            if isinstance(model_statuses, list):
                for model_status in model_statuses:
                    if not isinstance(model_status, dict):
                        continue
                    node_name = str(node.get("name", "node"))
                    alias_keys = _model_status_aliases(model_status)
                    rows = _expand_alias_rows(model_status)
                    for row in rows:
                        alias = str(row["alias"])
                        runtime_id = str(row["runtime_id"])
                        model_id = runtime_id if alias == runtime_id else f"{alias} ({runtime_id})"
                        active_keys = [(node_name, a) for a in alias_keys]
                        matched_users: set[str] = set()
                        for active_key in active_keys:
                            matched_users |= active_users.get(active_key, set())
                        state = "active" if matched_users else str(row.get("state", "unknown"))
                        tf_user = ", ".join(sorted(matched_users)) if matched_users else str(row.get("tf_user", "-"))
                        typer.echo(
                            f"  model: {model_id} "
                            f"tf_user={tf_user} "
                            f"state={state} "
                            f"idle={_format_model_idle(row.get('idle_seconds'))} "
                            f"ram={_format_model_size(row.get('actual_size'))}"
                        )
            errors = node.get("errors")
            if isinstance(errors, list):
                for error in errors:
                    typer.echo(f"Error: {node.get('name', 'node')}: {error}", err=True)

def _extract_version_token(raw_output: str) -> str:
    semver_pattern = re.compile(r"^v?\d+(?:\.\d+)*(?:\.[A-Za-z0-9]+)*(?:[-+][A-Za-z0-9.-]+)?$")
    fallback = ""
    for line in raw_output.splitlines():
        stripped_line = line.strip()
        if not stripped_line:
            continue
        if not fallback:
            fallback = stripped_line
        normalized_line = (
            stripped_line.replace("(", " ")
            .replace(")", " ")
            .replace(",", " ")
            .replace(";", " ")
            .replace(":", " ")
            .replace("=", " ")
        )
        for token in normalized_line.split():
            normalized = token.strip()
            if not normalized:
                continue
            if semver_pattern.match(normalized):
                return normalized
    return fallback


def _probe_node_version(node: Node, command: str, *, timeout: int = 8) -> str:
    try:
        result = ssh_run(
            node.user,
            node.host,
            command,
            timeout=timeout,
            shell=node.shell,
        )
    except Exception:
        return "unknown"

    output = "\n".join(part for part in [result.stdout, result.stderr] if part)
    version = _extract_version_token(output)
    if not version:
        return "unknown"
    return version


def _gateway_olla_version_for_node(config: ClusterConfig, repo_root: Path, gateway_node: Node) -> str:
    candidate = str((repo_root / config.services.olla_bin_dir / "olla").expanduser())
    command = (
        "set -u; "
        f"CANDIDATE={shlex.quote(candidate)}; "
        "LOCAL_CANDIDATE=\"$HOME/.local/bin/olla\"; "
        "if [ -x \"$CANDIDATE\" ]; then \"$CANDIDATE\" --version; "
        "elif [ -x \"$LOCAL_CANDIDATE\" ]; then \"$LOCAL_CANDIDATE\" --version; "
        "elif command -v olla >/dev/null 2>&1; then \"$(command -v olla)\" --version; "
        "else exit 127; fi"
    )
    return _probe_node_version(gateway_node, command)


def _omlx_version_for_node(runtime_node: Node) -> str:
    home_dir = runtime_node.home_dir or f"/Users/{runtime_node.user}"
    candidate = f"{home_dir}/.local/bin/omlx" if home_dir else ""
    if candidate:
        command = (
            "set -u; "
            f"CANDIDATE={shlex.quote(candidate)}; "
            "LOCAL_CANDIDATE=\"$HOME/.local/bin/omlx\"; "
            "if [ -x \"$CANDIDATE\" ]; then \"$CANDIDATE\" --version; "
            "elif [ -x \"$LOCAL_CANDIDATE\" ]; then \"$LOCAL_CANDIDATE\" --version; "
            "elif command -v omlx >/dev/null 2>&1; then \"$(command -v omlx)\" --version; "
            "else exit 127; fi"
        )
    else:
        command = (
            "set -u; "
            "if command -v omlx >/dev/null 2>&1; then \"$(command -v omlx)\" --version; "
            "else exit 127; fi"
        )
    return _probe_node_version(runtime_node, command)


def _latest_olla_release_version(*, timeout: int = 5) -> str:
    request = urllib.request.Request(LATEST_OLLA_RELEASE_API, headers={"User-Agent": "thunder-forge"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode())
    except (OSError, TimeoutError, ValueError, TypeError):
        return ""
    latest = str(payload.get("tag_name", "")).strip()
    return latest


_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _omlx_api_key_from_env() -> str:
    return resolve_omlx_api_key(None)


def _resolved_olla_version_for_prepare(*, cli_version: str | None, services: ServiceConfig) -> str:
    if cli_version is not None and cli_version.strip():
        return cli_version.strip()
    if services.olla_version_pinned:
        return services.olla_version
    return "latest"


def _progress(message: str) -> None:
    typer.echo(f"  {message}")


def _fail_on_setup_errors(errors: list[str]) -> None:
    for error in errors:
        typer.echo(f"Error: {error}", err=True)
    if errors:
        raise typer.Exit(1)


def _olla_upgrade_note(status: str) -> str:
    if status == "upgraded":
        return "upgrade applied"
    if status == "installed":
        return "installed (fresh bootstrap)"
    if status == "current":
        return "already current"
    return "checked and applied if newer"


@cluster_app.command("prepare")
def cluster_prepare(
    target: str | None = typer.Argument(
        None,
        help="Optional node name. Omit for gateway + cache + all inference nodes.",
    ),
    dry_run: bool = typer.Option(
        True,
        "--dry-run/--apply",
        help="Print the prepare plan without changing hosts by default.",
    ),
    admin_user: str = typer.Option(
        "",
        "--admin-user",
        help="Override the inference admin account used for remote su/sudo bootstrap.",
    ),
    timeout: int = typer.Option(300, "--timeout", help="Timeout in seconds for daemon setup commands."),
    upgrade_omlx: bool = typer.Option(
        True,
        "--upgrade-omlx/--no-upgrade-omlx",
        help="Upgrade oMLX tooling during prepare instead of keeping the current installed version.",
    ),
    olla_version: str | None = typer.Option(
        None,
        "--olla-version",
        help="Olla release version override. When omitted and config is unpinned, uses latest.",
    ),
    olla_os: str | None = typer.Option(None, "--olla-os", help="Olla release OS segment."),
    olla_arch: str | None = typer.Option(None, "--olla-arch", help="Olla release architecture segment."),
    olla_bin_dir: Path | None = typer.Option(None, "--olla-bin-dir", help="Local Olla binary directory."),
) -> None:
    """Prepare the gateway, cache/download hub, and inference daemons as one cluster."""
    config, repo_root = _load_config()
    resolved_olla_version = _resolved_olla_version_for_prepare(
        cli_version=olla_version,
        services=config.services,
    )
    resolved_olla_os = olla_os or config.services.olla_os
    resolved_olla_arch = olla_arch or config.services.olla_arch
    resolved_olla_bin_dir = olla_bin_dir or Path(config.services.olla_bin_dir)
    configured_local_olla_binary = (
        _repo_relative_path(repo_root, Path(config.services.olla_local_binary))
        if config.services.olla_local_binary
        else None
    )
    _resolved_binary, configured_local_olla_working_directory = _resolve_olla_binary_and_workdir(
        repo_root=repo_root,
        config=config,
    )
    gateway_names, cache_names, inference_names = _resolve_prepare_targets(config, target)
    _print_prepare_plan(
        target=target,
        dry_run=dry_run,
        gateway_names=gateway_names,
        cache_names=cache_names,
        inference_names=inference_names,
        config=config,
    )

    if dry_run:
        if gateway_names:
            if configured_local_olla_binary is not None:
                typer.echo(f"would: use local Olla binary {configured_local_olla_binary}")
                if configured_local_olla_working_directory is not None:
                    typer.echo(f"would: use local Olla working directory {configured_local_olla_working_directory}")
            else:
                preview_olla_path = resolved_olla_bin_dir / "olla"
                typer.echo(f"would: ensure Olla {resolved_olla_version} at {preview_olla_path}")
            typer.echo("would: generate config/olla-config.yaml")
        if cache_names:
            for name in cache_names:
                cache_node = config.nodes[name]
                home_dir = cache_node.home_dir or f"/Users/{cache_node.user}"
                action = "upgrade" if upgrade_omlx else "ensure"
                typer.echo(f"would: {action} oMLX CLI at {home_dir}/.local/bin/omlx")
                if _is_local_host(cache_node.host):
                    typer.echo(f"would: ensure cache hub {cache_omlx_models_dir_from_env()}")
                else:
                    typer.echo("would: ensure remote cache hub ${TF_CACHE_OMLX_MODELS_DIR:-$HOME/.omlx/models}")
        for name in inference_names:
            node = config.nodes[name]
            resolved_admin_user = admin_user or node.admin_user
            escalation = f"su={resolved_admin_user}" if resolved_admin_user else f"sudo={node.user}"
            home_dir = node.home_dir or f"/Users/{node.user}"
            action = "upgrade" if upgrade_omlx else "ensure"
            typer.echo(
                f"would: {action} oMLX CLI at {home_dir}/.local/bin/omlx "
                "(latest release tag resolved at apply time)"
            )
            typer.echo(f"would: write oMLX 0.7 auth settings at {home_dir}/.omlx/settings.json")
            typer.echo(f"would: bootstrap {name} ssh={node.user}@{node.host} {escalation}")
        return

    binary_path = _repo_relative_path(repo_root, resolved_olla_bin_dir) / "olla"
    if gateway_names:
        typer.echo("")
        typer.echo("== Gateway Tooling ==")
        if configured_local_olla_binary is not None:
            if not configured_local_olla_binary.exists():
                typer.echo(
                    f"Error: configured local Olla binary not found: {configured_local_olla_binary}",
                    err=True,
                )
                raise typer.Exit(1)
            binary_path = configured_local_olla_binary
            typer.echo(f"  local_olla_binary: {binary_path}")
            if configured_local_olla_working_directory is not None:
                typer.echo(f"  local_olla_workdir: {configured_local_olla_working_directory}")
        else:
            olla_result = ensure_olla_binary(
                version=resolved_olla_version,
                os_name=resolved_olla_os,
                arch=resolved_olla_arch,
                bin_dir=_repo_relative_path(repo_root, resolved_olla_bin_dir),
                progress=_progress,
            )
            binary_path = olla_result.binary_path
            typer.echo(f"  latest_olla: {getattr(olla_result, 'version', resolved_olla_version)}")
            typer.echo(f"  upgrade_note: {_olla_upgrade_note(getattr(olla_result, 'status', ''))}")
        config_path = write_generated_olla_config(config, repo_root=repo_root)
        typer.echo(f"  config: generated {config_path}")

    for gateway_name in gateway_names:
        gateway_node = config.nodes[gateway_name]
        typer.echo("")
        typer.echo(f"== Gateway: {gateway_name} ({gateway_node.host}) ==")
        gateway_admin_user = config.services.frontend_admin_user or gateway_node.admin_user or "(direct sudo)"
        typer.echo(
            "  auth: "
            f"operator={_gateway_operator_user(config, '')} admin={gateway_admin_user} "
            f"reason={_gateway_frontend_setup_reason()}"
        )
        result = run_gateway_daemon_setup(
            repo_root=repo_root,
            binary=binary_path,
            config_path=repo_root / "config" / "olla-config.yaml",
            edge_host=config.services.edge_host,
            olla_port=resolve_port(None, default=config.services.olla_port),
            edge_port=resolve_port(None, default=config.services.edge_port),
            olla_base_url=local_base_url(config.services.olla_port),
            users_env=EDGE_USER_PREFIX,
            access_log_path=_edge_access_log_path(repo_root, config, None),
            olla_working_directory=configured_local_olla_working_directory,
            user=_gateway_operator_user(config, ""),
            admin_user=config.services.frontend_admin_user or gateway_node.admin_user,
            interactive_sudo=True,
            apply=True,
            timeout=timeout,
            progress=_progress,
        )
        _fail_on_setup_errors(result.errors)
        if not result.ok:
            typer.echo("Error: gateway setup did not verify cleanly", err=True)
            raise typer.Exit(1)
        typer.echo("  status: gateway ready")

    for cache_name in cache_names:
        cache_node = config.nodes[cache_name]
        typer.echo("")
        typer.echo(f"== Cache Hub: {cache_name} ({cache_node.host}) ==")
        _prepare_cache_role_node(
            cache_name=cache_name,
            cache_node=cache_node,
            timeout=timeout,
        )
        typer.echo("  status: cache hub ready")

    omlx_tool_spec = ""
    if inference_names:
        omlx_api_key = _omlx_api_key_from_env()
        unkeyed_nodes = [
            node_id
            for node_id in inference_names
            if config.nodes[node_id].runtime is not None
            and config.nodes[node_id].runtime.bind_host not in _LOOPBACK_HOSTS
            and not omlx_api_key
        ]
        if unkeyed_nodes:
            typer.echo(
                f"Error: {OMLX_API_KEY_ENV} is not set; oMLX 0.7 requires an API key for "
                f"non-loopback binds on: {', '.join(unkeyed_nodes)}. "
                f"Add {OMLX_API_KEY_ENV} to .env (openssl rand -hex 32).",
                err=True,
            )
            raise typer.Exit(1)

        try:
            omlx_release_tag = resolve_latest_omlx_release()
        except Exception as exc:
            typer.echo(f"Error: failed to resolve latest oMLX release: {exc}", err=True)
            raise typer.Exit(1) from exc
        omlx_tool_spec = f"{OMLX_TOOL_REPO_SPEC}@{omlx_release_tag}"
        typer.echo(f"omlx: latest release tag {omlx_release_tag} ({omlx_tool_spec})")

    for node_id in inference_names:
        runtime_node = _get_runtime_node(config, node_id)
        if runtime_node.home_dir is None:
            runtime_node.home_dir = f"/Users/{runtime_node.user}"
        resolved_admin_user = admin_user or runtime_node.admin_user
        via_su = bool(resolved_admin_user)
        typer.echo("")
        typer.echo(f"== Inference: {node_id} ({runtime_node.host}) ==")
        if via_su:
            typer.echo(
                "  auth: "
                f"ssh={runtime_node.user}@{runtime_node.host} method=su admin={resolved_admin_user} "
                "reason=install oMLX LaunchDaemon"
            )
        else:
            typer.echo(
                "  auth: "
                f"ssh={runtime_node.user}@{runtime_node.host} method=sudo user={runtime_node.user} "
                "reason=install oMLX LaunchDaemon"
            )
        tooling_result = ensure_omlx_tooling(
            runtime_node,
            apply=True,
            timeout=timeout,
            upgrade=upgrade_omlx,
            tool_spec=omlx_tool_spec,
            progress=_progress,
        )
        _fail_on_setup_errors(tooling_result.errors)
        if not tooling_result.ok:
            typer.echo("Error: oMLX tooling setup did not verify cleanly", err=True)
            raise typer.Exit(1)
        typer.echo(f"  latest_omlx: {tooling_result.resolved_omlx_version or 'unknown'}")
        typer.echo(
            "  upgrade_note: upgrade enabled"
            if upgrade_omlx
            else "  upgrade_note: upgrade disabled; keeping current installed version"
        )
        auth_result = ensure_omlx_auth_settings(
            runtime_node,
            api_key=omlx_api_key,
            apply=True,
            timeout=timeout,
            progress=_progress,
        )
        _fail_on_setup_errors(auth_result.errors)
        if not auth_result.ok:
            typer.echo("Error: oMLX auth settings did not verify cleanly", err=True)
            raise typer.Exit(1)
        result = run_omlx_daemon_setup(
            runtime_node,
            admin_user=resolved_admin_user or None,
            via_su=via_su,
            apply=True,
            timeout=timeout,
            progress=_progress,
        )
        _fail_on_setup_errors(result.errors)
        if not result.ok:
            typer.echo("Error: inference setup did not verify cleanly", err=True)
            raise typer.Exit(1)
        restart_result, retried = _restart_omlx_runtime_strict(
            runtime_node=runtime_node,
            apply=True,
            timeout=timeout,
        )
        typer.echo(f"  omlx: restarted {restart_result.label}")
        if retried and not _service_result_failed(restart_result):
            typer.echo("  omlx: recovered after restart retry")
        if _service_result_failed(restart_result):
            _fail_on_setup_errors(restart_result.errors or ["oMLX restart did not verify cleanly"])
        typer.echo("  status: inference ready")

    typer.echo("")
    typer.echo("status: cluster prepare complete")


@cluster_app.command("restart")
def cluster_restart(
    target: str | None = typer.Argument(
        None,
        help="Optional node name. Omit for gateway + all inference nodes.",
    ),
    dry_run: bool = typer.Option(
        True,
        "--dry-run/--apply",
        help="Print the restart plan without changing hosts by default.",
    ),
    timeout: int = typer.Option(300, "--timeout", help="Timeout in seconds for daemon restart commands."),
    binary: Path | None = typer.Option(None, "--binary", help="Local Olla binary path."),
) -> None:
    """Restart gateway and inference daemons through the configured managers."""
    config, repo_root = _load_config()
    resolved_binary, configured_local_olla_working_directory = _resolve_olla_binary_and_workdir(
        repo_root=repo_root,
        config=config,
        binary_override=binary,
    )
    gateway_names, _cache_names, inference_names = _resolve_prepare_targets(config, target)
    typer.echo("Thunder Forge cluster restart")
    typer.echo(f"target: {target or 'all'}")
    typer.echo(f"mode: {'dry-run' if dry_run else 'apply'}")
    frontend_manager = _frontend_system_manager()

    if gateway_names:
        typer.echo("")
        typer.echo("== Gateway ==")
        if dry_run:
            typer.echo("  would: generate config/olla-config.yaml")
        else:
            write_generated_olla_config(config, repo_root=repo_root)
            typer.echo("  config: generated config/olla-config.yaml")

        olla_result = run_olla_service_restart(
            repo_root=repo_root,
            binary=resolved_binary,
            config_path=repo_root / "config" / "olla-config.yaml",
            port=resolve_port(None, default=config.services.olla_port),
            manager=frontend_manager,
            apply=not dry_run,
            timeout=timeout,
            user=_gateway_operator_user(config, ""),
            working_directory=configured_local_olla_working_directory,
        )
        typer.echo(f"  olla: {olla_result.label}")
        if not dry_run and _service_result_failed(olla_result):
            _fail_on_setup_errors(olla_result.errors or ["Olla restart did not verify cleanly"])

        edge_result = run_edge_service_restart(
            repo_root=repo_root,
            host=config.services.edge_host,
            port=resolve_port(None, default=config.services.edge_port),
            manager=frontend_manager,
            apply=not dry_run,
            timeout=timeout,
            users_env=EDGE_USER_PREFIX,
            access_log_path=_edge_access_log_path(repo_root, config, None),
            user=_gateway_operator_user(config, ""),
        )
        typer.echo(f"  edge: {edge_result.label}")
        if not dry_run and _service_result_failed(edge_result):
            _fail_on_setup_errors(edge_result.errors or ["TF edge restart did not verify cleanly"])

    if inference_names:
        inference_jobs: list[tuple[str, object, object, bool]] = []

        def restart_inference(node_id: str):
            runtime_node = _get_runtime_node(config, node_id)
            if runtime_node.home_dir is None:
                runtime_node.home_dir = f"/Users/{runtime_node.user}"
            result, retried = _restart_omlx_runtime_strict(
                runtime_node=runtime_node,
                apply=not dry_run,
                timeout=timeout,
            )
            return node_id, runtime_node, result, retried

        max_workers = min(len(inference_names), 8)
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [executor.submit(restart_inference, node_id) for node_id in inference_names]
            for future in as_completed(futures):
                inference_jobs.append(future.result())

        jobs_by_name = {
            node_id: (runtime_node, result, retried)
            for node_id, runtime_node, result, retried in inference_jobs
        }
        for node_id in inference_names:
            runtime_node, result, retried = jobs_by_name[node_id]
            typer.echo("")
            typer.echo(f"== Inference: {node_id} ({runtime_node.host}) ==")
            typer.echo(f"  omlx: {result.label}")
            if retried and not _service_result_failed(result):
                typer.echo("  omlx: recovered after restart retry")
            if not dry_run and _service_result_failed(result):
                _fail_on_setup_errors(result.errors or ["oMLX restart did not verify cleanly"])

    if not gateway_names and not inference_names:
        typer.echo("status: nothing to restart")
        return
    typer.echo("")
    typer.echo("status: cluster restart complete" if not dry_run else "status: dry-run complete")


@cluster_app.command("bench")
def cluster_bench(
    node_id: str = typer.Argument(..., help="Node name from tfconfig.yaml (e.g. msm1)."),
    model_alias: str = typer.Argument(..., help="Model alias from tfconfig, or a raw HF repo id."),
    compare_alias: str = typer.Argument(
        "agent",
        help="The assigned alias slot the candidate would take over (default: agent).",
    ),
    skip_local: bool = typer.Option(False, "--skip-local", help="Card + omlx.ai data only; run no local benchmarks."),
    run_context: bool = typer.Option(
        False,
        "--context",
        help="Also run the context-window benchmark (minutes of pure prefill; off by default).",
    ),
    skip_throughput: bool = typer.Option(False, "--skip-throughput", help="Skip the local throughput benchmark."),
    target_context: int = typer.Option(
        65536,
        "--target-context",
        help="Context benchmark target tokens (16384..524288). Lower = faster (prefill cost scales).",
    ),
    generation_length: int = typer.Option(128, "--generation-length", help="Throughput bench generation tokens."),
    prompt_lengths: str = typer.Option(
        "1024,4096", "--prompt-lengths", help="Comma-separated prompt lengths for the throughput bench."
    ),
    batch_sizes: str = typer.Option(
        "2,4", "--batch-sizes", help="Comma-separated batch sizes for the throughput bench."
    ),
    accuracy: str = typer.Option(
        "",
        "--accuracy",
        help=(
            "Optional accuracy run as name=samples CSV, e.g. 'livecodebench=25,gsm8k=50,mmlu=50'. "
            "Expensive; off by default."
        ),
    ),
    timeout_context: int = typer.Option(2400, "--timeout-context", help="Context bench timeout in seconds."),
    timeout_throughput: int = typer.Option(1800, "--timeout-throughput", help="Throughput bench timeout in seconds."),
) -> None:
    """Benchmark a model on a node and compare it with the assigned model set.

    Pulls model-card facts from Hugging Face, published chip benchmarks from
    omlx.ai, then runs the throughput benchmark locally. `--context` adds the
    context-window (memory boundary) benchmark; `--accuracy` adds quality
    indexes. Embedding and reranker models assigned to the node are
    reserved: never benchmarked, always subtracted from the budget. Reports
    are saved under reports/bench/.
    """
    import thunder_forge.cluster.bench as bench_mod

    config, repo_root = _load_config()
    if node_id not in config.nodes:
        typer.echo(f"Error: node '{node_id}' is not defined in tfconfig.yaml", err=True)
        raise typer.Exit(1)
    node = config.nodes[node_id]
    if node.runtime is None:
        typer.echo(f"Error: node '{node_id}' has no runtime configured", err=True)
        raise typer.Exit(1)

    def _progress(message: str) -> None:
        typer.echo(f"  {message}")

    accuracy_specs: dict[str, int] | None = None
    if accuracy.strip():
        accuracy_specs = {}
        for part in accuracy.split(","):
            name, _, size = part.partition("=")
            accuracy_specs[name.strip()] = int(size or 0)

    lengths = tuple(int(part) for part in prompt_lengths.split(",") if part.strip())
    batches = tuple(int(part) for part in batch_sizes.split(",") if part.strip())

    try:
        report_lines, report_path = bench_mod.run_bench_workflow(
            config=config,
            node_id=node_id,
            node=node,
            repo_root=repo_root,
            model_alias=model_alias,
            compare_alias=compare_alias,
            api_key=_omlx_api_key_from_env(),
            skip_local=skip_local,
            run_context=run_context,
            skip_throughput=skip_throughput,
            target_context=target_context,
            generation_length=generation_length,
            prompt_lengths=lengths,
            batch_sizes=batches,
            accuracy=accuracy_specs,
            timeout_context=timeout_context,
            timeout_throughput=timeout_throughput,
            progress=_progress,
        )
    except bench_mod.BenchError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc

    typer.echo("")
    for line in report_lines:
        typer.echo(line)
    typer.echo("")
    typer.echo(f"report: saved to {report_path}")
    typer.echo("status: bench complete")


@cluster_app.command("status")
def cluster_status(
    target: str | None = typer.Argument(
        None,
        help="Optional node name, or 'inference' or 'cache'. Omit for all status roles.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
    plain: bool = typer.Option(False, "--plain", help="Use stable plain text instead of Rich output."),
) -> None:
    """Check cluster status through the edge /status JSON endpoint."""
    config, repo_root = _load_config()
    payload = _fetch_cluster_status_payload(config, target=target)
    _enrich_status_with_tf_users(payload, repo_root=repo_root, config=config)
    if json_output:
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    else:
        _print_cluster_status_payload(payload, config=config, plain=plain)


@cluster_app.command("sync")
def cluster_sync(
    target: str = typer.Argument(..., help="Inference node name to sync."),
    model: str | None = typer.Option(
        None,
        "--model",
        help="Optional Hugging Face model repo id. Omit to sync every model assigned to the node.",
    ),
    dry_run: bool = typer.Option(True, "--dry-run/--apply", help="Print sync commands without executing by default."),
    transport: str | None = typer.Option(
        None,
        "--transport",
        help="Transport selection: auto, fabric, or management. Defaults to operations.sync.transport.",
    ),
    management: bool = typer.Option(
        False,
        "--management",
        help="Force management host even when fabric_host probing is enabled.",
    ),
    timeout: int | None = typer.Option(None, "--timeout", help="Timeout in seconds for rsync when applying."),
    restart_runtime: bool = typer.Option(False, "--restart-runtime", help="Restart node runtime after sync."),
    no_restart_runtime: bool = typer.Option(False, "--no-restart-runtime", help="Skip node runtime restart."),
    prune: bool = typer.Option(
        False,
        "--prune",
        help="Prune node cache models that are not assigned to this inference node before restart.",
    ),
) -> None:
    """Sync configured model artifacts to a node and optionally restart its runtime."""
    if restart_runtime and no_restart_runtime:
        typer.echo("Error: use only one of --restart-runtime or --no-restart-runtime", err=True)
        raise typer.Exit(1)

    config, _ = _load_config()
    runtime_node = _get_runtime_node(config, target)
    resolved_transport = transport or config.operations.sync.transport
    resolved_timeout = timeout or config.operations.sync.timeout
    resolved_restart = config.operations.sync.restart_runtime
    if restart_runtime:
        resolved_restart = True
    if no_restart_runtime:
        resolved_restart = False

    typer.echo("Thunder Forge cluster sync")
    typer.echo(f"target: {target}")
    typer.echo(f"mode: {'dry-run' if dry_run else 'apply'}")
    _run_artifact_sync_workflow(
        config=config,
        node=target,
        model=model,
        dry_run=dry_run,
        transport=resolved_transport,
        management=management,
        timeout=resolved_timeout,
    )

    if prune:
        _prune_node_cache_models(
            config=config,
            node_id=target,
            runtime_node=runtime_node,
            dry_run=dry_run,
            timeout=resolved_timeout,
        )

    if resolved_restart:
        if dry_run:
            typer.echo(f"would: restart {target} oMLX runtime after sync")
        else:
            if runtime_node.home_dir is None:
                runtime_node.home_dir = f"/Users/{runtime_node.user}"
            typer.echo("")
            typer.echo("== Runtime Restart ==")
            result, retried = _restart_omlx_runtime_strict(
                runtime_node=runtime_node,
                apply=True,
                timeout=resolved_timeout,
            )
            typer.echo(f"  omlx: restarted {result.label}")
            if retried and not _service_result_failed(result):
                typer.echo("  omlx: recovered after restart retry")
            if _service_result_failed(result):
                _fail_on_setup_errors(result.errors or ["oMLX restart did not verify cleanly"])
    else:
        typer.echo("runtime_restart: skipped")

    if notice := _gateway_restart_notice(config):
        typer.echo(notice)


@cluster_app.command("export")
def cluster_export(
    node: str | None = typer.Argument(
        None,
        help="Inference node name. Omit to export all configured inference nodes.",
    ),
    output: Path | None = typer.Option(
        None,
        "--output",
        help="Output directory for the archive. Defaults to reports/exports under the repo root.",
    ),
) -> None:
    """Export oMLX runtime state (settings, stats, model settings, usage DB, logs)."""
    from thunder_forge.cluster.config import NodeRole
    from thunder_forge.cluster.export import export_cluster

    config, repo_root = _load_config()
    if node is not None:
        runtime_node = _get_runtime_node(config, node)
        targets = [(node, runtime_node)]
    else:
        targets = [
            (node_id, config.nodes[node_id])
            for node_id in sorted(config.nodes)
            if config.nodes[node_id].has_role(NodeRole.INFERENCE) and config.nodes[node_id].runtime is not None
        ]
        if not targets:
            typer.echo("Error: no inference nodes configured in tfconfig.yaml", err=True)
            raise typer.Exit(1)

    output_dir = output or repo_root / "reports" / "exports"
    typer.echo(f"export scope: {', '.join(node_id for node_id, _ in targets)}")
    results, final_path = export_cluster(targets, output_dir)
    for result in results:
        if result.ok:
            typer.echo(f"  {result.node_id}: ok")
        else:
            typer.echo(f"  {result.node_id}: failed ({result.error})", err=True)
    if any(not result.ok for result in results):
        raise typer.Exit(1)
    if final_path is not None:
        typer.echo(f"archive: {final_path}")


@cluster_app.command("smoke")
def cluster_smoke(
    target: str | None = typer.Argument(
        None,
        help="Optional node name. Omit for all inference nodes plus gateway smoke.",
    ),
    model: str | None = typer.Option(None, "--model", help="Backend runtime model id to verify."),
    alias: str | None = typer.Option(None, "--alias", help="Public alias routed by Olla to the backend model."),
    client_id: str | None = typer.Option(None, "--client-id", help="TF edge client id whose API key should be used."),
    timeout: float | None = typer.Option(None, "--timeout", help="HTTP timeout in seconds."),
) -> None:
    """Smoke inference node health, Olla routing, and TF edge auth/proxy."""
    config, _ = _load_config()
    model, alias, client_id, timeout = _resolve_cluster_smoke_inputs(
        config,
        model=model,
        alias=alias,
        client_id=client_id,
        timeout=timeout,
    )
    _gateway_names, _cache_names, inference_names = _resolve_prepare_targets(config, target)
    typer.echo("Thunder Forge cluster smoke")
    typer.echo(f"target: {target or 'all'}")

    failed = False
    for node_id in inference_names:
        runtime_node = _get_runtime_node(config, node_id)
        base_url = f"http://{runtime_node.host}:{_runtime(runtime_node).port}"
        health = check_omlx_health(base_url)
        health_status = "ok" if health.health_ok else "fail"
        model_visible = model in health.models
        models_status = "ok" if health.models_ok and model_visible else "fail"
        typer.echo(
            f"runtime {node_id}: health={health_status} "
            f"models={models_status} model_visible={'yes' if model_visible else 'no'}"
        )
        if health.models_ok and not model_visible:
            typer.echo(f"Error: {node_id}: model '{model}' is not visible", err=True)
        failed = failed or not (health.health_ok and health.models_ok and model_visible)

    expected_endpoint = f"{inference_names[0]}-omlx-live" if target and len(inference_names) == 1 else None
    olla_result = smoke_olla_router(
        base_url=local_base_url(config.services.olla_port),
        model=model,
        alias=alias,
        expected_endpoint=expected_endpoint,
        timeout=timeout,
    )
    typer.echo(
        "olla: "
        f"health={'ok' if olla_result.health_ok else 'fail'} "
        f"chat={'ok' if olla_result.chat_ok else 'fail'} "
        f"alias={'ok' if olla_result.alias_ok else 'fail'}"
    )
    failed = failed or not olla_result.ok

    env_name, api_key = edge_api_key_from_env(client_id=client_id, users_env=EDGE_USER_PREFIX)
    if not api_key:
        typer.echo(f"Error: {env_name} is not set", err=True)
        raise typer.Exit(1)
    edge_result = smoke_edge_contract(
        base_url=local_base_url(config.services.edge_port),
        api_key=api_key,
        model=alias,
        prompt="Reply with one short word: pong.",
        timeout=timeout,
    )
    typer.echo(
        "edge: "
        f"auth={'ok' if edge_result.missing_auth_401 and edge_result.invalid_auth_401 else 'fail'} "
        f"chat={'ok' if edge_result.chat_ok else 'fail'} "
        f"session={'ok' if edge_result.session_ok else 'fail'}"
    )
    failed = failed or not edge_result.ok

    for result in [olla_result, edge_result]:
        for error in result.errors:
            typer.echo(f"Error: {error}", err=True)
    if failed:
        raise typer.Exit(1)
    typer.echo("status: cluster smoke complete")


@service_app.command("setup-daemon")
def service_setup_daemon(
    dry_run: bool = typer.Option(
        True,
        "--dry-run/--apply",
        help="Print gateway setup script and commands without executing by default.",
    ),
    timeout: int = typer.Option(300, "--timeout", help="Timeout in seconds for setup commands."),
    user: str = typer.Option(
        "",
        "--user",
        help="Operator/runtime user to grant narrow sudoers rights. Defaults to the configured gateway user.",
    ),
    admin_user: str = typer.Option(
        "",
        "--admin-user",
        help="Admin account that can run sudo on the gateway. Defaults to services.frontend.admin_user.",
    ),
    script_path: str = typer.Option(
        "",
        "--script-path",
        help="Local path for the generated setup script. Defaults to .tmp/run/thunder-forge-gateway-daemon-setup.sh.",
    ),
    binary: Path = typer.Option(Path("olla-bin/olla"), "--binary", help="Olla binary path."),
    config_path: Path = typer.Option(Path("config/olla-config.yaml"), "--config", help="Olla config path."),
    edge_host: str | None = typer.Option(
        None,
        "--host",
        help="Host/interface for TF edge. Defaults to tfconfig services.edge.host.",
    ),
    olla_port: int | None = typer.Option(
        None,
        "--olla-port",
        help="Olla port. Defaults to tfconfig services.olla.port.",
    ),
    edge_port: int | None = typer.Option(
        None,
        "--edge-port",
        help="Edge port. Defaults to tfconfig services.edge.port.",
    ),
    olla_base_url: str | None = typer.Option(
        None,
        "--olla-base-url",
        help=f"Olla base URL for edge. Defaults to tfconfig services.olla.port or {DEFAULT_OLLA_PORT}.",
    ),
    users_env: str = typer.Option(
        EDGE_USER_PREFIX,
        "--users-env",
        help="Env var prefix for per-user TF_USER_<NAME> API keys (gateway setup).",
    ),
    access_log: Path | None = typer.Option(
        None,
        "--access-log",
        help="TF edge JSONL access log path. Defaults to tfconfig services.edge.access_log.",
    ),
    allow_sudo_prompt: bool = typer.Option(
        False,
        "--allow-sudo-prompt",
        help="Allow gateway setup to prompt through sudo/su. Use from a real terminal.",
    ),
) -> None:
    """Set up gateway Olla/Edge system daemons and narrow sudoers for future repairs."""
    config, repo_root = _load_config()
    resolved_admin_user = admin_user or config.services.frontend_admin_user
    if not dry_run and resolved_admin_user and not allow_sudo_prompt:
        typer.echo(
            "Error: gateway setup through an admin user requires --allow-sudo-prompt from a real terminal",
            err=True,
        )
        raise typer.Exit(1)

    setup_kwargs = {
        "repo_root": repo_root,
        "binary": binary,
        "config_path": config_path,
        "edge_host": edge_host or config.services.edge_host,
        "olla_port": resolve_port(olla_port, default=config.services.olla_port),
        "edge_port": resolve_port(edge_port, default=config.services.edge_port),
        "olla_base_url": olla_base_url or local_base_url(config.services.olla_port),
        "users_env": users_env,
        "access_log_path": _edge_access_log_path(repo_root, config, access_log),
        "user": _gateway_operator_user(config, user),
        "admin_user": resolved_admin_user,
        "interactive_sudo": allow_sudo_prompt,
        "script_path": script_path or None,
        "apply": not dry_run,
        "timeout": timeout,
    }
    if not dry_run:
        setup_kwargs["progress"] = typer.echo
    result = run_gateway_daemon_setup(**setup_kwargs)
    _print_gateway_daemon_setup_result(result, dry_run=dry_run)
    if bool(result.errors) or (result.applied and not result.ok):
        raise typer.Exit(1)


@service_app.command("restart")
def service_restart(
    service: str = typer.Option(..., "--service", help="Service to restart: olla, edge, or omlx."),
    node: str = typer.Option("", "--node", help="Node name for node-scoped services such as omlx."),
    manager: str = typer.Option(
        "launchd",
        "--manager",
        help="Service manager. Olla/edge: launchd, daemon, or systemd. oMLX: process, daemon, or launchd.",
    ),
    dry_run: bool = typer.Option(
        True,
        "--dry-run/--apply",
        help="Print plist and commands without executing by default.",
    ),
    timeout: int = typer.Option(60, "--timeout", help="Timeout in seconds for service commands."),
    binary: Path | None = typer.Option(None, "--binary", help="Olla binary path."),
    config_path: Path = typer.Option(Path("config/olla-config.yaml"), "--config", help="Olla config path."),
    port: int | None = typer.Option(
        None,
        "--port",
        help="Service port. Defaults to the matching tfconfig services.*.port value.",
    ),
    host: str | None = typer.Option(
        None,
        "--host",
        help="Host/interface for frontend services such as edge. Defaults to tfconfig services.edge.host.",
    ),
    olla_base_url: str | None = typer.Option(
        None,
        "--olla-base-url",
        help=f"Olla base URL for edge. Defaults to tfconfig services.olla.port or {DEFAULT_OLLA_PORT}.",
    ),
    users_env: str = typer.Option(
        EDGE_USER_PREFIX,
        "--users-env",
        help="Env var prefix for per-user TF_USER_<NAME> API keys (service restart).",
    ),
    access_log: Path | None = typer.Option(
        None,
        "--access-log",
        help="TF edge JSONL access log path. Defaults to tfconfig services.edge.access_log.",
    ),
    allow_sudo_prompt: bool = typer.Option(
        False,
        "--allow-sudo-prompt",
        help="Allow frontend system-daemon install commands to prompt for sudo instead of requiring sudo -n.",
    ),
) -> None:
    """Restart a managed Thunder Forge service through its configured service manager."""
    normalized_service = service.lower()
    normalized_manager = manager.lower()

    if normalized_service == "olla":
        config, repo_root = _load_config()
        resolved_port = resolve_port(port, default=config.services.olla_port)
        resolved_binary, resolved_working_directory = _resolve_olla_binary_and_workdir(
            repo_root=repo_root,
            config=config,
            binary_override=binary,
        )
        result = run_olla_service_restart(
            repo_root=repo_root,
            binary=resolved_binary,
            config_path=config_path,
            port=resolved_port,
            manager=normalized_manager,
            apply=not dry_run,
            timeout=timeout,
            interactive_sudo=allow_sudo_prompt,
            admin_user=config.services.frontend_admin_user if allow_sudo_prompt else "",
            working_directory=resolved_working_directory,
        )
        _print_launchd_service_result(result, manager=normalized_manager, dry_run=dry_run)
        if _service_result_failed(result):
            raise typer.Exit(1)
        return

    if normalized_service == "edge":
        config, repo_root = _load_config()
        resolved_port = resolve_port(port, default=config.services.edge_port)
        resolved_olla_base_url = olla_base_url or local_base_url(config.services.olla_port)
        access_log_path = _edge_access_log_path(repo_root, config, access_log)
        result = run_edge_service_restart(
            repo_root=repo_root,
            host=host or config.services.edge_host,
            port=resolved_port,
            olla_base_url=resolved_olla_base_url,
            users_env=users_env,
            access_log_path=access_log_path,
            manager=normalized_manager,
            apply=not dry_run,
            timeout=timeout,
            interactive_sudo=allow_sudo_prompt,
            admin_user=config.services.frontend_admin_user if allow_sudo_prompt else "",
        )
        _print_launchd_service_result(result, manager=normalized_manager, dry_run=dry_run)
        if _service_result_failed(result):
            raise typer.Exit(1)
        return

    if normalized_service != "omlx":
        typer.echo("Error: --service must be 'olla', 'edge', or 'omlx'", err=True)
        raise typer.Exit(1)
    if not node:
        typer.echo("Error: --service omlx requires --node", err=True)
        raise typer.Exit(1)

    config, _ = _load_config()
    runtime_node = _get_runtime_node(config, node)
    if runtime_node.home_dir is None:
        runtime_node.home_dir = f"/Users/{runtime_node.user}"
    _print_runtime_node_header(node, runtime_node)

    if normalized_manager == "process":
        process_result = run_omlx_process_restart(runtime_node, apply=not dry_run, timeout=timeout)
        typer.echo("service: omlx")
        typer.echo(f"manager: {normalized_manager}")
        typer.echo(f"command: {process_result.command}")
        typer.echo(f"pid_path: {process_result.pid_path}")
        typer.echo(f"stdout_log: {process_result.stdout_log}")
        typer.echo(f"stderr_log: {process_result.stderr_log}")
        typer.echo(f"mode: {'dry-run' if dry_run else 'apply'}")
        if process_result.commands:
            typer.echo("commands:")
            for cmd in process_result.commands:
                typer.echo(f"  - {cmd}")
        if process_result.applied:
            if process_result.pid:
                typer.echo(f"pid: {process_result.pid}")
            typer.echo(f"health_ok: {'yes' if process_result.health_ok else 'no'}")
            if process_result.ok:
                typer.echo("status: restarted")
        for error in process_result.errors:
            typer.echo(f"Error: {error}", err=True)
        if process_result.errors or (process_result.applied and not process_result.ok):
            raise typer.Exit(1)
        return

    if normalized_manager == "daemon":
        result = run_omlx_daemon_restart(runtime_node, apply=not dry_run, timeout=timeout)
    elif normalized_manager == "launchd":
        result = run_omlx_runtime_restart(runtime_node, apply=not dry_run, timeout=timeout)
    else:
        typer.echo("Error: omlx --manager must be 'process', 'daemon', or 'launchd'", err=True)
        raise typer.Exit(1)
    result.service = "omlx"
    _print_launchd_service_result(result, manager=normalized_manager, dry_run=dry_run)
    if _service_result_failed(result):
        raise typer.Exit(1)


@edge_app.command("smoke")
def edge_smoke(
    base_url: str | None = typer.Option(
        None,
        "--base-url",
        help=f"TF edge base URL. Defaults to tfconfig services.edge.port or {DEFAULT_EDGE_PORT}.",
    ),
    users_env: str = typer.Option(
        EDGE_USER_PREFIX,
        "--users-env",
        help="Env var prefix for per-user TF_USER_<NAME> API keys (smoke).",
    ),
    client_id: str = typer.Option(..., "--client-id", help="Client id whose API key should be used."),
    model: str = typer.Option(..., "--model", help="Model or alias to use for the chat smoke."),
    prompt: str = typer.Option("Reply with one short word: pong.", "--prompt", help="Short smoke-test prompt."),
    timeout: float = typer.Option(30.0, "--timeout", help="HTTP timeout in seconds."),
) -> None:
    """Run a black-box smoke test against a running TF edge."""
    config, _ = _load_config()
    resolved_base_url = base_url or local_base_url(config.services.edge_port)
    env_name, api_key = edge_api_key_from_env(client_id=client_id, users_env=users_env)
    if not api_key:
        typer.echo(f"Error: {env_name} is not set", err=True)
        raise typer.Exit(1)

    result = smoke_edge_contract(
        base_url=resolved_base_url,
        api_key=api_key,
        model=model,
        prompt=prompt,
        timeout=timeout,
    )
    typer.echo(f"base_url: {result.base_url}")
    typer.echo(f"model: {result.model}")
    typer.echo(f"missing_auth_401: {'yes' if result.missing_auth_401 else 'no'}")
    typer.echo(f"invalid_auth_401: {'yes' if result.invalid_auth_401 else 'no'}")
    typer.echo(f"models: {'ok' if result.models_ok else 'fail'}")
    typer.echo(f"chat: {'ok' if result.chat_ok else 'fail'}")
    typer.echo(f"session: {'ok' if result.session_ok else 'fail'}")
    typer.echo(f"latency_ms: {result.latency_ms}")
    if result.olla_endpoint:
        typer.echo(f"olla_endpoint: {result.olla_endpoint}")
    for error in result.errors:
        typer.echo(f"Error: {error}", err=True)
    if not result.ok:
        raise typer.Exit(1)


@edge_app.command("keys")
def edge_keys(
    clients: list[str] = typer.Option(
        [],
        "--client",
        help="Client id to ensure in .env. Repeat for multiple clients.",
    ),
    env_file: Path = typer.Option(Path(".env"), "--env-file", help="Dotenv file to update."),
    users_env: str = typer.Option(
        EDGE_USER_PREFIX,
        "--users-env",
        help="Env var prefix for per-user TF_USER_<NAME> API keys (keys).",
    ),
) -> None:
    """Generate missing MVP TF edge API keys into a local dotenv file."""
    if not clients:
        typer.echo("Error: provide at least one --client", err=True)
        raise typer.Exit(1)
    repo_root, _ = _load_repo_dotenv()
    env_path = _repo_relative_path(repo_root, env_file)
    result = ensure_edge_api_keys(
        env_file=env_path,
        clients=clients,
        users_env=users_env,
    )
    typer.echo(f"env_file: {result.env_file}")
    typer.echo(f"users_env: {users_env}")
    for key in result.keys:
        typer.echo(f"client: {key.client_id}")
        typer.echo(f"status: {key.status}")
    typer.echo("secrets_printed: no")


@edge_app.command("usage")
def edge_usage(
    access_log: Path | None = typer.Option(
        None,
        "--access-log",
        help="JSONL access log path. Defaults to tfconfig services.edge.access_log.",
    ),
) -> None:
    """Summarize TF edge JSONL request accounting by client id."""
    config, repo_root = _load_config()
    log_path = _edge_access_log_path(repo_root, config, access_log)
    if not log_path.is_file():
        # A mistyped path must not look like a quiet day with zero traffic.
        typer.echo(f"Error: access log not found: {log_path}", err=True)
        raise typer.Exit(2)
    summary = summarize_edge_usage(log_path)
    typer.echo(f"access_log: {summary.access_log_path}")
    typer.echo(f"requests_total: {summary.requests_total}")
    typer.echo(f"invalid_lines: {summary.invalid_lines}")
    if not summary.clients:
        typer.echo("clients: []")
        return
    typer.echo("clients:")
    for client in summary.clients:
        typer.echo(f"  - client_id: {client.client_id}")
        typer.echo(f"    requests: {client.requests}")
        typer.echo(f"    failures: {client.failures}")
        typer.echo(f"    latency_ms_p50: {client.latency_ms_p50}")
        typer.echo(f"    latency_ms_p95: {client.latency_ms_p95}")
        if client.models:
            typer.echo("    models:")
            for model, count in client.models.items():
                typer.echo(f"      {model}: {count}")
        if client.endpoints:
            typer.echo("    endpoints:")
            for endpoint, count in client.endpoints.items():
                typer.echo(f"      {endpoint}: {count}")


@usage_app.command("report")
def usage_report(
    period: str | None = typer.Option(
        None,
        "--period",
        help="Optional YYYY-MM-DD day to summarize. Use 'all' to summarize all records.",
    ),
    access_log: Path | None = typer.Option(
        None,
        "--access-log",
        help="JSONL edge access log path. Defaults to tfconfig services.edge.access_log.",
    ),
    node_metrics_log: Path | None = typer.Option(
        None,
        "--node-metrics-log",
        help="Optional JSONL node metrics file with hot-loaded model samples.",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Emit machine-readable JSON instead of a compact text summary.",
    ),
) -> None:
    """Summarize daily TF usage by user, node, model, and hour (who/what/when)."""
    config, repo_root = _load_config()
    access_log_path = _edge_access_log_path(repo_root, config, access_log)
    node_metrics_path = _usage_metrics_log_path(repo_root, node_metrics_log)
    try:
        period = resolve_usage_period(period or "")
    except ValueError:
        typer.echo(f"Error: invalid period {period!r}, expected YYYY-MM-DD, today, or all", err=True)
        raise typer.Exit(1)
    if not access_log_path.is_file():
        # A missing or mistyped log must not look like a quiet day with zero traffic.
        typer.echo(f"Error: access log not found: {access_log_path}", err=True)
        raise typer.Exit(2)
    summary = summarize_daily_usage(
        access_log_path,
        period=period,
        node_metrics_path=node_metrics_path,
        excluded_models=config.operations.usage.exclude_models,
        exclude_unauthenticated=config.operations.usage.exclude_unauthenticated,
        # Same configured roster the HTTP report carries, so both views agree.
        known_client_ids=sorted({client.client_id for client in build_edge_clients_from_env().values()}),
    )

    if json_output:
        typer.echo(json.dumps(summary.to_json_dict(), indent=2, sort_keys=True))
        return

    typer.echo(f"period: {summary.period}")
    typer.echo(f"access_log: {summary.access_log_path}")
    if summary.node_metrics_path:
        typer.echo(f"node_metrics_log: {summary.node_metrics_path}")
    def _fmt_number(value: int) -> str:
        return f"{value:,}"

    typer.echo(f"requests_total: {_fmt_number(summary.requests_total)}")
    typer.echo(f"failures_total: {_fmt_number(summary.failures_total)}")
    typer.echo(f"unauthenticated: {_fmt_number(summary.requests_unauthenticated)}")
    typer.echo(f"consumed_ms_total: {_fmt_number(summary.consumed_ms_total)}")
    typer.echo(f"invalid_lines: {_fmt_number(summary.invalid_lines)}")
    typer.echo(f"first_record_at: {summary.coverage_first_record_at or '-'}")
    typer.echo(f"last_record_at: {summary.coverage_last_record_at or '-'}")
    typer.echo(f"partial: {str(summary.partial).lower()}")

    def _print_mapping(title: str, mapping: dict[str, int]) -> None:
        typer.echo(f"{title}:")
        if not mapping:
            typer.echo("  []")
            return
        for key, value in mapping.items():
            typer.echo(f"  - {key}: {_fmt_number(value)}")

    _print_mapping("requests_by_user", summary.requests_by_user)
    _print_mapping("consumed_ms_by_user", summary.consumed_ms_by_user)
    if summary.requests_by_user_model:
        typer.echo("requests_by_user_model:")
        for client_id, models in summary.requests_by_user_model.items():
            typer.echo(f"  - {client_id}:")
            for model, count in models.items():
                typer.echo(f"      {model}: {_fmt_number(count)}")
    _print_mapping("requests_by_node", summary.requests_by_node)
    _print_mapping("requests_by_model", summary.requests_by_model)
    _print_mapping("requests_by_status", summary.requests_by_status)
    if summary.cache_total.cold + summary.cache_total.warm == 0:
        # A period with no split samples has no share: report the absence, not 0%.
        typer.echo("cache: no split samples in this period")
    else:
        share = summary.cache_total.to_json_dict()["cold_share"]
        typer.echo(
            f"cache: cold {_fmt_number(summary.cache_total.cold)} warm {_fmt_number(summary.cache_total.warm)}"
            f" cold_share {share}"
        )
    _print_mapping("cache_cold_reasons", summary.cache_cold_reasons)
    typer.echo("requests_by_hour:")
    if not summary.requests_by_hour:
        typer.echo("  []")
    else:
        for hour, bucket in summary.requests_by_hour.items():
            typer.echo(f"  - {hour}: {_fmt_number(int(bucket['requests']))}")
            typer.echo(f"      consumed_ms: {_fmt_number(int(bucket['consumed_ms']))}")
            for key in ("by_model", "by_user"):
                parts = cast("dict[str, int]", bucket[key])
                rendered = ", ".join(f"{name}: {_fmt_number(count)}" for name, count in parts.items())
                typer.echo(f"      {key}: {rendered or '[]'}")


_USAGE_CHECK_WINDOW = re.compile(r"^(\d+)([smh])$")
_USAGE_CHECK_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600}


def _parse_usage_check_window(raw: str) -> int:
    """Return the look-back window in seconds for a value like 30s, 15m, or 2h."""
    match = _USAGE_CHECK_WINDOW.fullmatch((raw or "").strip())
    if match is None:
        raise ValueError(raw)
    amount, unit = match.groups()
    seconds = int(amount) * _USAGE_CHECK_UNIT_SECONDS[unit]
    if seconds <= 0:
        raise ValueError(raw)
    return seconds


@usage_app.command("check")
def usage_check(
    access_log: Path | None = typer.Option(
        None,
        "--access-log",
        help="Access log path. Defaults to tfconfig services.edge.access_log.",
    ),
    max_staleness: str | None = typer.Option(
        None,
        "--max-staleness",
        help="Breach when the newest record in the log is older than this (same suffixes as --window).",
    ),
    window: str = typer.Option(
        "15m",
        "--window",
        help="Look-back window relative to now: a number plus s, m, or h (for example 30s, 15m, 2h).",
    ),
    max_failure_rate: float = typer.Option(
        0.05,
        "--max-failure-rate",
        help="Breach when the failure ratio over the window exceeds this value.",
    ),
    min_requests: int = typer.Option(
        5,
        "--min-requests",
        help="Report insufficient data and never breach below this many requests in the window.",
    ),
    include_client_errors: bool = typer.Option(
        False,
        "--include-client-errors",
        help="Count 4xx responses as failures too. Default counts only 5xx.",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Emit a single machine-readable JSON object instead of one text line.",
    ),
) -> None:
    """Check recent edge failures against a threshold. Exit 1 on breach, 2 on error."""
    try:
        window_seconds = _parse_usage_check_window(window)
    except ValueError:
        typer.echo(f"Error: invalid window {window!r}, expected a duration like 30s, 15m, or 2h", err=True)
        raise typer.Exit(2)
    if not 0 <= max_failure_rate <= 1:
        typer.echo("Error: --max-failure-rate is a ratio between 0 and 1 (0.05 is five percent)", err=True)
        raise typer.Exit(2)
    if min_requests < 0:
        typer.echo("Error: --min-requests must not be negative", err=True)
        raise typer.Exit(2)
    max_staleness_seconds: int | None = None
    if max_staleness is not None:
        try:
            max_staleness_seconds = _parse_usage_check_window(max_staleness)
        except ValueError:
            typer.echo(f"Error: invalid --max-staleness {max_staleness!r}, expected like 15m or 2h", err=True)
            raise typer.Exit(2)
    if access_log is not None:
        # An explicit log needs no config: checking a copy taken off the host is the point.
        log_path = access_log
    else:
        config, repo_root = _load_config()
        log_path = _edge_access_log_path(repo_root, config, None)
    if not log_path.is_file():
        # A missing or mistyped log must not look like a healthy cluster.
        typer.echo(f"Error: access log not found: {log_path}", err=True)
        raise typer.Exit(2)
    try:
        records = select_usage_events(log_path)
    except OSError as exc:
        typer.echo(f"Error: cannot read access log {log_path}: {exc}", err=True)
        raise typer.Exit(2)

    checked_at = datetime.now().astimezone()
    try:
        cutoff = checked_at - timedelta(seconds=window_seconds)
        stale_cutoff = (
            checked_at - timedelta(seconds=max_staleness_seconds) if max_staleness_seconds is not None else None
        )
    except OverflowError:
        # Exit 1 is "breach": an unrepresentable window must not page anyone.
        typer.echo("Error: --window or --max-staleness is too large", err=True)
        raise typer.Exit(2)
    failure_floor = 400 if include_client_errors else 500
    requests = 0
    failures = 0
    statuses: Counter[str] = Counter()
    newest_record_at: datetime | None = None
    for record in records:
        timestamp = parse_timestamp(record.get("timestamp"))
        if timestamp is None:
            continue
        if newest_record_at is None or timestamp > newest_record_at:
            newest_record_at = timestamp
        if timestamp < cutoff:
            continue
        status_code = as_non_negative_int(record.get("status_code"))
        if status_code is None:
            continue
        requests += 1
        statuses[str(status_code)] += 1
        if is_failure(record, status_floor=failure_floor):
            failures += 1

    failure_rate = failures / requests if requests else 0.0
    # Too few requests to judge a rate, unless everything that did arrive failed: an all-failure
    # window is the shape a real outage has on a quiet cluster.
    insufficient_data = requests < min_requests and (requests == 0 or failures < requests)
    stale = stale_cutoff is not None and (newest_record_at is None or newest_record_at < stale_cutoff)
    breached = stale or (not insufficient_data and failure_rate > max_failure_rate)

    if json_output:
        payload = {
            "window_seconds": window_seconds,
            "requests": requests,
            "failures": failures,
            "failure_rate": failure_rate,
            "threshold": max_failure_rate,
            "min_requests": min_requests,
            "breached": breached,
            "insufficient_data": insufficient_data,
            "stale": stale,
            "statuses": dict(sorted(statuses.items())),
            "log_path": str(log_path),
            "checked_at": checked_at.isoformat(),
            # Deliberately not a breach: an idle cluster is silent too. A wrapper decides.
            "newest_record_at": newest_record_at.isoformat() if newest_record_at is not None else None,
        }
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    else:
        result = (
            "stale_log" if stale else "breach" if breached else "insufficient_data" if insufficient_data else "ok"
        )
        typer.echo(
            f"usage check: window={window} requests={requests} failures={failures} "
            f"rate={failure_rate * 100:.1f}% threshold={max_failure_rate * 100:.1f}% "
            f"newest={newest_record_at.isoformat() if newest_record_at is not None else 'none'} result={result}"
        )
    if breached:
        raise typer.Exit(1)


@usage_app.command("collect-node-metrics")
def usage_collect_node_metrics(
    output: Path | None = typer.Option(
        None,
        "--output",
        help="JSONL output path. Defaults to logs/tf-node-metrics.jsonl.",
    ),
    timeout: float = typer.Option(
        5.0,
        "--timeout",
        help="Per-node oMLX health/status timeout in seconds.",
    ),
    interval_seconds: int = typer.Option(
        60,
        "--interval-seconds",
        help="Collection interval in seconds when --continuous is enabled.",
    ),
    continuous: bool = typer.Option(
        False,
        "--continuous/--once",
        help="Run continuously. Default is one collection run.",
    ),
) -> None:
    """Collect usage snapshots per inference node for hot-loaded model reporting."""
    config, repo_root = _load_config()
    if interval_seconds <= 0:
        typer.echo("Error: interval seconds must be positive", err=True)
        raise typer.Exit(1)
    metrics_path = _usage_metrics_log_path(repo_root, output)
    metrics_path.parent.mkdir(parents=True, exist_ok=True)
    run_count = 0

    while True:
        run_count += 1
        # No retention here: `usage trim-logs` is the only trimmer, so this collector never
        # rewrites a log the edge is appending to.
        snapshots = _collect_node_metric_snapshots(config, timeout=timeout)
        _append_snapshots(metrics_path, snapshots)

        typer.echo(f"output: {metrics_path}")
        typer.echo(f"run: {run_count}")
        typer.echo(f"samples_written: {len(snapshots)}")
        _print_snapshot_summary(snapshots)

        if not continuous:
            break
        typer.echo(f"next_run_in_seconds: {interval_seconds}")
        time.sleep(interval_seconds)


@usage_app.command("trim-logs")
def usage_trim_logs(
    node_metrics_log: Path | None = typer.Option(
        None,
        "--node-metrics-log",
        help="Optional node metrics JSONL path. Defaults to logs/tf-node-metrics.jsonl.",
    ),
    retention_days: int | None = typer.Option(
        None,
        "--retention-days",
        help="Override log retention days. Defaults to tfconfig services.log_retention_days (3).",
    ),
) -> None:
    """Trim local TF logs with one shared retention policy."""
    config, repo_root = _load_config()
    days = retention_days if retention_days is not None else config.services.log_retention_days
    if days <= 0:
        typer.echo("Error: retention days must be positive", err=True)
        raise typer.Exit(1)
    summary = trim_local_logs(
        repo_root=repo_root,
        config=config,
        node_metrics_log_path=_usage_metrics_log_path(repo_root, node_metrics_log),
        retention_days=days,
    )
    skipped = [result.path for result in summary.jsonl_results if result.skipped]
    typer.echo(f"retention_days: {days}")
    typer.echo(f"trimmed_jsonl_records: {sum(result.removed_lines for result in summary.jsonl_results)}")
    typer.echo(f"pruned_log_files: {sum(1 for result in summary.file_results if result.removed)}")
    typer.echo(f"skipped_jsonl_files: {len(skipped)}")
    if skipped:
        # A busy log makes the swap impossible; say so instead of reporting a quiet success.
        typer.echo(
            "Warning: left these logs intact because they were rotated or could not be rewritten: "
            + ", ".join(skipped),
            err=True,
        )
        # Retention that did not happen is not a success: let the cron wrapper see it.
        raise typer.Exit(1)


@olla_app.command("smoke")
def olla_smoke(
    base_url: str | None = typer.Option(
        None,
        "--base-url",
        help=f"Olla base URL. Defaults to tfconfig services.olla.port or {DEFAULT_OLLA_PORT}.",
    ),
    model: str = typer.Option(..., "--model", help="Backend runtime model id to verify."),
    alias: str = typer.Option(..., "--alias", help="Public alias routed by Olla to the backend model."),
    expected_endpoint: str | None = typer.Option(
        None,
        "--expected-endpoint",
        help="Require this Olla endpoint to be healthy in /internal/status/endpoints.",
    ),
    prompt: str = typer.Option("Reply with one short word: pong.", "--prompt", help="Short smoke-test prompt."),
    timeout: float = typer.Option(30.0, "--timeout", help="HTTP timeout in seconds."),
) -> None:
    """Run a black-box smoke test against a running Olla router."""
    resolved_base_url = base_url or local_base_url(_resolve_olla_port_from_optional_config(None))
    result = smoke_olla_router(
        base_url=resolved_base_url,
        model=model,
        alias=alias,
        expected_endpoint=expected_endpoint,
        prompt=prompt,
        timeout=timeout,
    )
    typer.echo(f"base_url: {result.base_url}")
    typer.echo(f"model: {result.model}")
    typer.echo(f"alias: {result.alias}")
    typer.echo(f"health: {'ok' if result.health_ok else 'fail'}")
    typer.echo(f"endpoints: {'ok' if result.endpoints_ok else 'fail'}")
    typer.echo(f"models: {'ok' if result.models_ok else 'fail'}")
    typer.echo(f"chat: {'ok' if result.chat_ok else 'fail'}")
    typer.echo(f"alias_routing: {'ok' if result.alias_ok else 'fail'}")
    typer.echo(f"session: {'ok' if result.session_ok else 'fail'}")
    typer.echo(f"root_v1: {'absent' if result.root_v1_absent else 'present'}")
    typer.echo(f"latency_ms: {result.latency_ms}")
    if result.olla_endpoint:
        typer.echo(f"olla_endpoint: {result.olla_endpoint}")
    if result.alias_endpoint:
        typer.echo(f"alias_endpoint: {result.alias_endpoint}")
    for error in result.errors:
        typer.echo(f"Error: {error}", err=True)
    if not result.ok:
        raise typer.Exit(1)


@olla_app.command("dev-smoke")
def olla_dev_smoke(
    binary: str = typer.Option(..., "--binary", help="Path to the Olla binary."),
    model: str = typer.Option(..., "--model", help="Backend runtime model id to verify."),
    alias: str = typer.Option(..., "--alias", help="Public alias routed by Olla to the backend model."),
    expected_endpoint: str | None = typer.Option(
        None,
        "--expected-endpoint",
        help="Require this Olla endpoint to be healthy in /internal/status/endpoints.",
    ),
    prompt: str = typer.Option("Reply with one short word: pong.", "--prompt", help="Short smoke-test prompt."),
    timeout: float = typer.Option(30.0, "--timeout", help="HTTP timeout in seconds for smoke checks."),
    port: int | None = typer.Option(
        None,
        "--port",
        help=f"Olla service port. Defaults to tfconfig services.olla.port or {DEFAULT_OLLA_PORT}.",
    ),
) -> None:
    """Generate Olla config, spawn Olla, smoke, teardown. Single-command dev workflow."""
    resolved_port = _resolve_olla_port_from_optional_config(port)
    result = dev_smoke_olla(
        binary=binary,
        model=model,
        alias=alias,
        expected_endpoint=expected_endpoint,
        prompt=prompt,
        smoke_timeout=timeout,
        port=resolved_port,
    )
    typer.echo(f"config_generated: {'yes' if result.config_generated else 'no'}")
    if result.config_path:
        typer.echo(f"config_path: {result.config_path}")
    typer.echo(f"olla_started: {'yes' if result.olla_started else 'no'}")
    typer.echo(f"olla_healthy: {'yes' if result.olla_healthy else 'no'}")
    if result.smoke_result is not None:
        sr = result.smoke_result
        typer.echo(f"health: {'ok' if sr.health_ok else 'fail'}")
        typer.echo(f"endpoints: {'ok' if sr.endpoints_ok else 'fail'}")
        typer.echo(f"models: {'ok' if sr.models_ok else 'fail'}")
        typer.echo(f"chat: {'ok' if sr.chat_ok else 'fail'}")
        typer.echo(f"alias_routing: {'ok' if sr.alias_ok else 'fail'}")
        typer.echo(f"session: {'ok' if sr.session_ok else 'fail'}")
        typer.echo(f"root_v1: {'absent' if sr.root_v1_absent else 'present'}")
        typer.echo(f"latency_ms: {sr.latency_ms}")
        if sr.olla_endpoint:
            typer.echo(f"olla_endpoint: {sr.olla_endpoint}")
        if sr.alias_endpoint:
            typer.echo(f"alias_endpoint: {sr.alias_endpoint}")
        for error in sr.errors:
            typer.echo(f"Error: {error}", err=True)
    typer.echo(f"olla_terminated: {'yes' if result.olla_terminated else 'no'}")
    for error in result.errors:
        typer.echo(f"Error: {error}", err=True)
    if not result.ok:
        raise typer.Exit(1)


@edge_app.command("serve")
def edge_serve(
    host: str = typer.Option("127.0.0.1", "--host", help="Host/interface for the TF edge listener."),
    port: int | None = typer.Option(
        None,
        "--port",
        help=f"Port for the TF edge listener. Defaults to tfconfig services.edge.port or {DEFAULT_EDGE_PORT}.",
    ),
    olla_base_url: str | None = typer.Option(
        None,
        "--olla-base-url",
        help=f"Olla base URL. Defaults to tfconfig services.olla.port or {DEFAULT_OLLA_PORT}.",
    ),
    users_env: str = typer.Option(
        EDGE_USER_PREFIX,
        "--users-env",
        help="Env var prefix for per-user TF_USER_<NAME> API keys (serve).",
    ),
    access_log: Path | None = typer.Option(
        None,
        "--access-log",
        help="JSONL access log path. Defaults to tfconfig services.edge.access_log.",
    ),
    collect_node_metrics: bool = typer.Option(
        True,
        "--collect-node-metrics/--no-collect-node-metrics",
        help="Collect node metrics in-process while edge is running.",
    ),
    metrics_interval_seconds: int = typer.Option(
        60,
        "--metrics-interval-seconds",
        help="Node metrics collection interval in seconds.",
    ),
    metrics_timeout: float = typer.Option(
        5.0,
        "--metrics-timeout",
        help="Per-node oMLX health/status timeout in seconds for edge metrics collector.",
    ),
    upstream_timeout: float = typer.Option(
        EDGE_DEFAULT_TIMEOUT_SECONDS,
        "--timeout",
        help=f"Upstream Olla I/O timeout in seconds for edge serve (default {EDGE_DEFAULT_TIMEOUT_SECONDS:g}).",
    ),
) -> None:
    """Run the minimal TF edge proxy."""
    cluster_config, repo_root = _load_config()
    if metrics_interval_seconds <= 0:
        typer.echo("Error: metrics interval seconds must be positive", err=True)
        raise typer.Exit(1)
    if upstream_timeout < EDGE_MIN_TIMEOUT_SECONDS:
        typer.echo(
            f"Error: upstream timeout must be at least {EDGE_MIN_TIMEOUT_SECONDS:g} seconds: "
            "Olla's backend timeout plus its connect attempt",
            err=True,
        )
        raise typer.Exit(1)
    resolved_port = resolve_port(port, default=cluster_config.services.edge_port)
    resolved_olla_base_url = olla_base_url or local_base_url(cluster_config.services.olla_port)
    clients_by_key = build_edge_clients_from_env(
        users_env=users_env,
    )
    if not clients_by_key:
        typer.echo(
            "Error: no edge API keys found. Run "
            f"`thunder-forge edge keys --client ...` or `make edge-keys EDGE_CLIENTS=...`, or set {users_env}.",
            err=True,
        )
        raise typer.Exit(1)

    access_log_path = _edge_access_log_path(repo_root, cluster_config, access_log)
    metrics_path = _usage_metrics_log_path(repo_root, None)

    def log_sink(line: str) -> None:
        access_log_path.parent.mkdir(parents=True, exist_ok=True)
        with access_log_path.open("a") as handle:
            handle.write(f"{line}\n")

    client_ids = sorted({client.client_id for client in clients_by_key.values()})
    usage_admin_token = os.environ.get(USAGE_TOKEN_ENV, "").strip() or None
    build_info = resolve_build_info(repo_root)

    edge_proxy_config = EdgeProxyConfig(
        olla_base_url=resolved_olla_base_url,
        clients_by_key=clients_by_key,
        cluster_config=cluster_config,
        repo_root=repo_root,
        access_log_sink=log_sink,
        model_catalog=_edge_model_catalog_from_config(cluster_config),
        timeout=upstream_timeout,
        usage_admin_token=usage_admin_token,
        usage_access_log_path=access_log_path,
        usage_node_metrics_path=metrics_path,
        build=build_info,
        inspector=EdgeInspectorConfig(
            enabled=cluster_config.services.edge_inspector_enabled,
            output_dir=(
                repo_root / cluster_config.services.edge_inspector_output_dir
                if not Path(cluster_config.services.edge_inspector_output_dir).is_absolute()
                else Path(cluster_config.services.edge_inspector_output_dir)
            ),
        ),
    )
    typer.echo(f"serving_edge: http://{host}:{resolved_port}")
    typer.echo(_build_line(build_info))
    typer.echo(f"olla_base_url: {resolved_olla_base_url}")
    typer.echo(f"clients: {', '.join(client_ids)}")
    typer.echo(f"api_key_count: {len(clients_by_key)}")
    typer.echo(f"access_log: {access_log_path}")
    if usage_admin_token:
        typer.echo("usage_endpoints: enabled paths=/usage,/usage/report,/usage/events")
    else:
        typer.echo(f"usage_endpoints: disabled (set {USAGE_TOKEN_ENV} to enable)")
    if edge_proxy_config.inspector is not None and edge_proxy_config.inspector.enabled:
        typer.echo(f"edge_inspector: enabled output_dir={edge_proxy_config.inspector.output_dir}")
    else:
        typer.echo("edge_inspector: disabled")
    typer.echo("log_retention: on_demand (thunder-forge usage trim-logs)")

    stop_metrics_collector = threading.Event()

    def _run_edge_metrics_collector() -> None:
        while not stop_metrics_collector.is_set():
            try:
                snapshots = _collect_node_metric_snapshots(cluster_config, timeout=metrics_timeout)
                if snapshots:
                    _append_snapshots(metrics_path, snapshots)
            except Exception as exc:
                # Keep edge serving even when metrics sampling fails transiently.
                typer.echo(f"node_metrics_collector_error: {exc}")
            if stop_metrics_collector.wait(metrics_interval_seconds):
                break

    collector_thread: threading.Thread | None = None
    if collect_node_metrics:
        typer.echo(f"node_metrics_collector: enabled interval_seconds={metrics_interval_seconds}")
        typer.echo(f"node_metrics_log: {metrics_path}")
        collector_thread = threading.Thread(target=_run_edge_metrics_collector, daemon=True)
        collector_thread.start()
    else:
        typer.echo("node_metrics_collector: disabled")

    try:
        serve_edge_proxy(host=host, port=resolved_port, config=edge_proxy_config)
    finally:
        if collector_thread is not None:
            stop_metrics_collector.set()
            collector_thread.join(timeout=2.0)


def _validate_client_config_model_aliases(
    model_catalog: list[EdgeModelCatalogEntry],
    *,
    model: str | None,
    small_model: str | None,
) -> None:
    model_ids = {entry.id for entry in model_catalog}
    for option_name, option_value in (("--model", model), ("--small-model", small_model)):
        if option_value is not None and option_value not in model_ids:
            typer.echo(f"Error: {option_name} alias '{option_value}' is not assigned to an inference node", err=True)
            raise typer.Exit(1)


@edge_app.command("client-config")
def edge_client_config(
    target: str = typer.Argument(..., help="Client config target: opencode, hermes, or vscode."),
    client_id: str | None = typer.Argument(
        None,
        help="Optional TF edge client id. For Hermes this selects key_env; for OpenCode it can inject the key.",
    ),
    base_url: str | None = typer.Option(
        None,
        "--base-url",
        help="TF edge OpenAI-compatible base URL. Defaults to http://<gateway-host>:<edge-port>/v1.",
    ),
    provider_id: str = typer.Option("thunder-forge", "--provider-id", help="Provider id/name for the client config."),
    provider_name: str = typer.Option("Thunder Forge", "--provider-name", help="Provider display name."),
    api_key_env: str | None = typer.Option(None, "--api-key-env", help="Env var name used for API key references."),
    model: str | None = typer.Option(None, "--model", help="Optional default TF alias for OpenCode model."),
    small_model: str | None = typer.Option(
        None,
        "--small-model",
        help="Optional default TF alias for OpenCode small_model.",
    ),
    output_format: str = typer.Option("auto", "--format", help="Output format: auto, jsonc, or yaml."),
    copy: bool = typer.Option(False, "--copy", help="Copy the generated config to the terminal clipboard via OSC52."),
    output: Path | None = typer.Option(None, "--output", help="Optional file path to write the generated config."),
    inject_api_key: bool = typer.Option(
        False,
        "--inject-api-key",
        help="OpenCode only: write the actual API key instead of an env placeholder.",
    ),
    create_missing_key: bool = typer.Option(
        False,
        "--create-missing-key",
        help="Create a missing TF_USER_<CLIENT> key in .env when a client id is provided.",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Create a missing client key without prompting."),
) -> None:
    """Print client config generated from assigned TF model aliases."""
    config, _ = _load_config()
    model_catalog = _edge_model_catalog_from_config(config)
    if not model_catalog:
        typer.echo("Error: no TF model aliases are assigned to inference nodes", err=True)
        raise typer.Exit(1)

    normalized_target = target.strip().lower()
    normalized_format = output_format.strip().lower()
    if normalized_format == "auto":
        if normalized_target == "opencode":
            normalized_format = "jsonc"
        elif normalized_target == "hermes":
            normalized_format = "yaml"
        else:
            normalized_format = "json"
    resolved_base_url = base_url or _edge_base_url_from_config(config)

    if normalized_target == "opencode":
        _validate_client_config_model_aliases(model_catalog, model=model, small_model=small_model)
        resolved_api_key_env_name = _edge_api_key_env_name(
            client_id=client_id,
            api_key_env=api_key_env,
            default_api_key_env=DEFAULT_OPENCODE_API_KEY_ENV,
        )
        resolved_api_key = _resolve_opencode_api_key(
            client_id=client_id,
            api_key_env=api_key_env,
            inject_api_key=inject_api_key,
            create_missing_key=create_missing_key,
            yes=yes,
        )
        if normalized_format == "jsonc":
            payload = _opencode_config_from_catalog(
                model_catalog=model_catalog,
                provider_id=provider_id,
                provider_name=provider_name,
                base_url=resolved_base_url,
                api_key=resolved_api_key,
                session_id=client_id,
                model=model,
                small_model=small_model,
            )
            output_text = _render_opencode_config(
                payload=payload,
                model_catalog=model_catalog,
                api_key_env_name=resolved_api_key_env_name,
            )
        else:
            typer.echo("Error: --format must be auto or jsonc for opencode", err=True)
            raise typer.Exit(1)
        label = "OpenCode"
    elif normalized_target == "hermes":
        if model or small_model:
            typer.echo("Error: Hermes config snippets do not set top-level model defaults", err=True)
            raise typer.Exit(1)
        if inject_api_key:
            typer.echo("Error: Hermes config uses key_env; do not use --inject-api-key", err=True)
            raise typer.Exit(1)
        if normalized_format not in {"yaml", "yml"}:
            typer.echo("Error: --format must be auto or yaml for hermes", err=True)
            raise typer.Exit(1)
        _ensure_edge_client_key_if_requested(client_id=client_id, create_missing_key=create_missing_key, yes=yes)
        output_text = _hermes_config_yaml_from_catalog(
            model_catalog=model_catalog,
            provider_id=provider_id,
            base_url=resolved_base_url,
            api_key_env=_edge_api_key_env_name(
                client_id=client_id,
                api_key_env=api_key_env,
                default_api_key_env=DEFAULT_HERMES_API_KEY_ENV,
            ),
        )
        label = "Hermes"
    elif normalized_target == "vscode":
        if normalized_format not in {"json", "jsonc"}:
            typer.echo("Error: --format must be auto or json for vscode", err=True)
            raise typer.Exit(1)
        resolved_api_key = _resolve_vscode_api_key(
            client_id=client_id,
            api_key_env=api_key_env,
            inject_api_key=inject_api_key,
            create_missing_key=create_missing_key,
            yes=yes,
        )
        payload = _vscode_config_from_catalog(
            model_catalog=model_catalog,
            provider_name=provider_name,
            base_url=resolved_base_url,
            api_key=resolved_api_key,
            session_id=client_id,
        )
        output_text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
        label = "VS Code"
    else:
        typer.echo("Error: target must be opencode, hermes, or vscode", err=True)
        raise typer.Exit(1)

    typer.echo(output_text, nl=False)
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(output_text)
        typer.echo(f"wrote {output}", err=True)
    if copy:
        _copy_to_clipboard(output_text)
        typer.echo(f"copied {label} config to clipboard", err=True)
        if normalized_target == "vscode":
            typer.echo(
                "Update API Key with VS Code menu item in Language models management panel",
                err=True,
            )

@artifact_app.command("status")
def artifact_status(
    model: str = typer.Option(..., "--model", help="Hugging Face model repo id."),
    node: str = typer.Option(..., "--node", help="Node name to check artifact readiness for (e.g. infer-01)."),
) -> None:
    """Inspect oMLX model-directory readiness without downloading or syncing."""
    config, _ = _load_config()
    runtime_node = _get_runtime_node(config, node)
    node_home_dir = runtime_node.home_dir or f"/Users/{runtime_node.user}"
    cache_omlx_models_dir = cache_omlx_models_dir_from_env()
    cache_target = _first_cache_node(config)
    presence = probe_artifact_presence(
        repo_id=model,
        node_user=runtime_node.user,
        node_host=runtime_node.host,
        node_home_dir=node_home_dir,
        cache_omlx_models_dir=cache_omlx_models_dir,
    )
    if cache_target is not None:
        _, cache_node = cache_target
        if not _is_local_host(cache_node.host):
            identity = build_artifact_identity(model)
            presence = ArtifactPresence(
                cache_omlx_model_dir=_remote_artifact_complete_on_cache(
                    cache_node=cache_node,
                    model_dir_name=identity.model_dir_name,
                ),
                node_omlx_model_dir=presence.node_omlx_model_dir,
            )
    plan = build_artifact_readiness_plan(
        repo_id=model,
        node=node,
        node_home_dir=node_home_dir,
        presence=presence,
        cache_omlx_models_dir=cache_omlx_models_dir,
    )

    typer.echo(f"model: {model}")
    typer.echo(f"model_dir_name: {plan.model_dir_name}")
    typer.echo(f"runtime_model_id: {plan.runtime_model_id}")
    _print_runtime_node_header(node, runtime_node)
    typer.echo(f"cache_omlx_model_dir_path: {plan.cache_omlx_model_dir}")
    typer.echo(f"node_omlx_model_dir_path: {plan.node_omlx_model_dir}")
    typer.echo(f"cache_omlx_model_dir: {'ready' if presence.cache_omlx_model_dir else 'missing_or_incomplete'}")
    typer.echo(f"node_omlx_model_dir: {'ready' if presence.node_omlx_model_dir else 'missing_or_incomplete'}")
    typer.echo(f"ready: {'yes' if plan.ready else 'no'}")
    if plan.actions:
        typer.echo("next_actions:")
        for action in plan.actions:
            typer.echo(f"  - {action.value}")


def _artifact_download_display(plan: ArtifactDownloadPlan, *, remote_cache: bool) -> tuple[str, str]:
    if not remote_cache:
        return plan.destination, plan.command

    remote_cache_root = '${TF_CACHE_OMLX_MODELS_DIR:-$HOME/.omlx/models}'
    display_destination = f"{remote_cache_root}/{plan.model_dir_name}"
    display_command = (
        "python3 remote-helper (cache host) -> "
        "omlx serve --host 127.0.0.1 --port 8020 "
        f"--model-dir {remote_cache_root}; "
        f"POST http://127.0.0.1:8020/admin/api/hf/download repo_id={plan.repo_id} hf_token=$HF_TOKEN"
    )
    return display_destination, display_command


def _print_artifact_download_plan(
    *,
    model: str,
    plan: ArtifactDownloadPlan,
    remote_cache_target: tuple[str, Node] | None,
) -> None:
    display_destination, display_command = _artifact_download_display(
        plan,
        remote_cache=remote_cache_target is not None,
    )

    typer.echo(f"model: {model}")
    typer.echo(f"model_dir_name: {plan.model_dir_name}")
    typer.echo(f"runtime_model_id: {plan.runtime_model_id}")
    typer.echo(f"destination: {display_destination}")
    typer.echo("action: download_to_cache_omlx")
    typer.echo(f"command: {display_command}")


def _run_remote_artifact_download(
    *,
    model: str,
    plan: ArtifactDownloadPlan,
    remote_cache_target: tuple[str, Node],
    timeout: int,
) -> None:
    cache_name, cache_node = remote_cache_target
    typer.echo(f"cache_exec: remote {cache_name} ({cache_node.host})")
    result = ssh_run(
        cache_node.user,
        cache_node.host,
        _remote_artifact_download_command(
            repo_id=model,
            model_dir_name=plan.model_dir_name,
            timeout=timeout,
        ),
        timeout=max(timeout + 120, 300),
        stream=True,
        shell=cache_node.shell,
        node_id=cache_name,
    )
    if result.returncode != 0:
        typer.echo(f"Error: download failed with exit code {result.returncode}", err=True)
        raise typer.Exit(result.returncode)
    typer.echo("status: downloaded")


def _artifact_download_progress_printer() -> Callable[[dict], None]:
    last_progress_bucket: int | None = None
    last_progress_status: str | None = None

    def print_progress(task: dict) -> None:
        nonlocal last_progress_bucket, last_progress_status
        status = str(task.get("status") or "unknown")
        progress = float(task.get("progress") or 0.0)
        progress_bucket = int(progress)
        if status == last_progress_status and progress_bucket == last_progress_bucket:
            return
        last_progress_status = status
        last_progress_bucket = progress_bucket
        downloaded_size = int(task.get("downloaded_size") or 0)
        total_size = int(task.get("total_size") or 0)
        if total_size > 0:
            typer.echo(
                "download_progress: "
                f"{status} {progress:.1f}% "
                f"({_format_bytes(downloaded_size)} / {_format_bytes(total_size)})"
            )
        elif downloaded_size > 0:
            typer.echo(f"download_progress: {status} {_format_bytes(downloaded_size)}")
        else:
            typer.echo(f"download_progress: {status}")

    return print_progress


def _run_local_artifact_download(plan: ArtifactDownloadPlan, *, timeout: int) -> None:
    result = run_artifact_download(
        plan,
        timeout=timeout,
        progress_callback=_artifact_download_progress_printer(),
    )
    if result.returncode != 0:
        typer.echo(f"Error: download failed with exit code {result.returncode}", err=True)
        if result.stderr:
            typer.echo(result.stderr, err=True)
        raise typer.Exit(result.returncode)
    typer.echo("status: downloaded")


@artifact_app.command("download")
def artifact_download(
    model: str = typer.Option(..., "--model", help="Hugging Face model repo id."),
    dry_run: bool = typer.Option(
        True,
        "--dry-run/--apply",
        help="Print download command without executing by default.",
    ),
    timeout: int = typer.Option(7200, "--timeout", help="Timeout in seconds for model download when applying."),
) -> None:
    """Download a model directly into cache role's oMLX model directory."""
    config, _ = _load_config()
    remote_cache_target = _remote_cache_target(config)

    _load_repo_dotenv()
    plan = build_artifact_download_plan(
        repo_id=model,
        cache_omlx_models_dir=cache_omlx_models_dir_from_env(),
    )

    _print_artifact_download_plan(model=model, plan=plan, remote_cache_target=remote_cache_target)
    if dry_run:
        typer.echo("mode: dry-run")
        return

    if remote_cache_target is not None:
        _run_remote_artifact_download(
            model=model,
            plan=plan,
            remote_cache_target=remote_cache_target,
            timeout=timeout,
        )
        return

    _run_local_artifact_download(plan, timeout=timeout)


def _remote_cache_target_for_artifact_workflow(config: ClusterConfig) -> tuple[str, Node] | None:
    if os.environ.get(REMOTE_CACHE_EXEC_ENV) == "1":
        return None
    cache_target = _first_cache_node(config)
    if cache_target is None:
        return None
    cache_name, cache_node = cache_target
    if _is_local_host(cache_node.host):
        return None
    return cache_name, cache_node


def _build_artifact_sync_execution_plan(
    *,
    repo_id: str,
    node: str,
    runtime_node: Node,
    node_home_dir: str,
    cache_omlx_models_dir: str,
    transport_plan: TransportPlan,
    remote_cache_target: tuple[str, Node] | None,
) -> ArtifactSyncExecutionPlan:
    ssh_host_key_alias = runtime_node.host if transport_plan.uses_fabric else None
    if remote_cache_target is not None:
        source_path, destination, command = _remote_cache_sync_command(
            repo_id=repo_id,
            runtime_node=runtime_node,
            node_home_dir=node_home_dir,
            transport_host=transport_plan.resolved_transport_host,
            ssh_host_key_alias=ssh_host_key_alias,
        )
        identity = build_artifact_identity(repo_id)
        return ArtifactSyncExecutionPlan(
            source_path=source_path,
            destination=destination,
            command=command,
            runtime_model_id=identity.runtime_model_id,
            model_dir_name=identity.model_dir_name,
            readiness_actions=[],
        )

    presence = probe_artifact_presence(
        repo_id=repo_id,
        node_user=runtime_node.user,
        node_host=runtime_node.host,
        node_home_dir=node_home_dir,
        cache_omlx_models_dir=cache_omlx_models_dir,
    )
    readiness_plan = build_artifact_readiness_plan(
        repo_id=repo_id,
        node=node,
        node_home_dir=node_home_dir,
        presence=presence,
        cache_omlx_models_dir=cache_omlx_models_dir,
    )
    sync_plan = build_artifact_sync_plan(
        repo_id=repo_id,
        node_user=runtime_node.user,
        node_host=transport_plan.resolved_transport_host,
        node_home_dir=node_home_dir,
        cache_omlx_models_dir=cache_omlx_models_dir,
        ssh_host_key_alias=ssh_host_key_alias,
    )
    return ArtifactSyncExecutionPlan(
        source_path=sync_plan.source_path,
        destination=sync_plan.destination,
        command=sync_plan.command,
        runtime_model_id=sync_plan.runtime_model_id,
        model_dir_name=sync_plan.model_dir_name,
        readiness_actions=readiness_plan.actions,
        sync_plan=sync_plan,
    )


def _print_artifact_sync_execution_plan(
    *,
    node: str,
    runtime_node: Node,
    repo_id: str,
    plan: ArtifactSyncExecutionPlan,
    transport_plan: TransportPlan,
) -> None:
    typer.echo(f"model: {repo_id}")
    typer.echo(f"model_dir_name: {plan.model_dir_name}")
    typer.echo(f"runtime_model_id: {plan.runtime_model_id}")
    _print_runtime_node_header(node, runtime_node)
    typer.echo("source: cache")
    typer.echo(f"transport_host: {transport_plan.transport_host}")
    if transport_plan.resolved_transport_host != transport_plan.transport_host:
        typer.echo(f"resolved_transport_host: {transport_plan.resolved_transport_host}")
    if transport_plan.fabric_fallback:
        detail = f": {', '.join(transport_plan.fabric_rejected)}" if transport_plan.fabric_rejected else ""
        typer.echo(f"fabric_fallback: {transport_plan.fabric_fallback}{detail}")
    typer.echo(f"source_path: {plan.source_path}")
    typer.echo(f"destination: {plan.destination}")
    typer.echo("action: sync_to_node_omlx")
    typer.echo(f"command: {plan.command}")


def _local_artifact_sync_needed(plan: ArtifactSyncExecutionPlan) -> bool:
    if ArtifactReadinessAction.DOWNLOAD_TO_CACHE_OMLX in plan.readiness_actions:
        typer.echo(
            "Error: cache oMLX model directory is missing or incomplete; "
            "download the model to cache oMLX models first",
            err=True,
        )
        raise typer.Exit(1)
    if ArtifactReadinessAction.SYNC_TO_NODE_OMLX not in plan.readiness_actions:
        typer.echo("status: sync not needed")
        return False
    return True


def _run_artifact_sync_execution(
    *,
    plan: ArtifactSyncExecutionPlan,
    remote_cache_target: tuple[str, Node] | None,
    timeout: int,
) -> None:
    if remote_cache_target is None:
        if plan.sync_plan is None:
            msg = "local artifact sync plan is missing"
            raise RuntimeError(msg)
        result = run_artifact_sync(plan.sync_plan, timeout=timeout)
    else:
        cache_name, cache_node = remote_cache_target
        result = ssh_run(
            cache_node.user,
            cache_node.host,
            plan.command,
            timeout=timeout,
            stream=True,
            shell=cache_node.shell,
            node_id=cache_name,
        )
    if result.returncode != 0:
        typer.echo(f"Error: sync failed with exit code {result.returncode}", err=True)
        raise typer.Exit(result.returncode)
    typer.echo("status: synced")


def _stage_missing_models_to_hub(
    *,
    config: ClusterConfig,
    target_node: Node,
    repo_ids: list[str],
    dry_run: bool,
    requested_transport: str,
    timeout: int,
    remote_cache_target: tuple[str, Node],
) -> set[str]:
    """Ensure the hub holds what the sync target needs, and nothing more.

    Models downloaded directly on an inference node (e.g. the testing node) never
    reach the hub on their own; without staging, the hub-to-node sync fails with
    'missing cache oMLX model dir'. Only models the target node is actually
    missing get staged onto the hub - hub gaps for models the node already has
    are informational. Staging runs smallest-first over the best transport
    (fabric first, management fallback).
    """
    cache_name, cache_node = remote_cache_target
    dir_names = {repo_id: build_artifact_identity(repo_id).model_dir_name for repo_id in repo_ids}

    if dry_run:
        typer.echo(
            f"would: verify hub models on {cache_name} and stage only models "
            f"{target_node.host} still lacks"
        )
        return set()

    hub_presence = _remote_models_presence(
        node=cache_node,
        model_dir_names=list(dir_names.values()),
        root_expr=_HUB_MODELS_ROOT_EXPR,
    )
    node_presence = _remote_models_presence(
        node=target_node,
        model_dir_names=list(dir_names.values()),
        root_expr=_NODE_MODELS_ROOT_EXPR,
    )

    stage_set: list[str] = []
    satisfied_on_node: set[str] = set()
    for repo_id in repo_ids:
        model_dir = dir_names[repo_id]
        on_node = node_presence.get(model_dir, False)
        on_hub = hub_presence.get(model_dir, False)
        if on_hub:
            typer.echo(f"hub: ready {repo_id}")
        if on_node:
            typer.echo(f"node: ready {repo_id}")
            if not on_hub:
                # Hub gap this sync does not need: report it, never copy it, and
                # drop the repo from the hub->node dispatch (no source to read).
                typer.echo(f"hub: skip {repo_id} (not needed by {target_node.host})")
                satisfied_on_node.add(repo_id)
            continue
        if not on_hub:
            stage_set.append(repo_id)

    if not stage_set:
        return satisfied_on_node

    # Smallest first: quick wins before any multi-hundred-GB pull.
    stage_set.sort(key=lambda repo_id: _model_disk_gb(config, repo_id))
    hub_models_dir: str | None = None
    sources = _find_staging_sources(
        config,
        target_node=target_node,
        repo_ids=stage_set,
        dir_names=dir_names,
    )

    for repo_id in stage_set:
        source_node = sources.get(repo_id)
        if source_node is None:
            typer.echo(
                f"Error: hub is missing {repo_id}, {target_node.host} needs it, and no inference node "
                f"has it complete; seed it first: make model {repo_id}",
                err=True,
            )
            raise typer.Exit(1)
        if hub_models_dir is None:
            hub_models_dir = _remote_cache_models_dir(cache_node)
        _stage_model_to_hub(
            source_node=source_node,
            cache_node=cache_node,
            repo_id=repo_id,
            hub_models_dir=hub_models_dir,
            requested_transport=requested_transport,
            timeout=timeout,
        )

    return satisfied_on_node


def _model_disk_gb(config: ClusterConfig, repo_id: str) -> float:
    """Configured size for a repo in GB; models without a size sort last."""
    for model in config.models.values():
        if model.source is not None and model.source.repo == repo_id:
            if not model.disk_gb:
                return float("inf")
            return float(model.disk_gb)
    return float("inf")


def _find_staging_sources(
    config: ClusterConfig,
    *,
    target_node: Node,
    repo_ids: list[str],
    dir_names: dict[str, str],
) -> dict[str, Node]:
    """Map each repo to the first inference node with a complete copy.

    One ssh call per candidate node, regardless of how many models are pending.
    """
    sources: dict[str, Node] = {}
    pending = {repo_id: dir_names[repo_id] for repo_id in repo_ids}
    for candidate in config.nodes.values():
        if not pending:
            break
        if not candidate.has_role(NodeRole.INFERENCE) or candidate.host == target_node.host:
            continue
        presence = _remote_models_presence(
            node=candidate,
            model_dir_names=list(pending.values()),
            root_expr=_NODE_MODELS_ROOT_EXPR,
        )
        for repo_id, model_dir in list(pending.items()):
            if presence.get(model_dir, False):
                sources[repo_id] = candidate
                del pending[repo_id]
    return sources


def _stage_model_to_hub(
    *,
    source_node: Node,
    cache_node: Node,
    repo_id: str,
    hub_models_dir: str,
    requested_transport: str,
    timeout: int,
) -> None:
    """Rsync one model from a source node onto the hub (fabric preferred)."""
    if source_node.home_dir is None:
        source_node.home_dir = f"/Users/{source_node.user}"

    transport_host = cache_node.host
    ssh_host_key_alias: str | None = None
    transport_label = "management"
    if source_node.fabric_host and requested_transport != "management":
        plan = _remote_transport_plan_probe(
            source_node,
            requested_transport=requested_transport,
            management_host=cache_node.host,
            node_user=cache_node.user,
            fabric_host=True,
            timeout=timeout,
        )
        if plan.ok and plan.uses_fabric:
            transport_host = plan.resolved_transport_host
            ssh_host_key_alias = cache_node.host
            transport_label = "fabric"
        elif requested_transport == "fabric":
            typer.echo(f"Error: {plan.error}", err=True)
            raise typer.Exit(1)
        elif plan.fabric_fallback:
            detail = f": {', '.join(plan.fabric_rejected)}" if plan.fabric_rejected else ""
            typer.echo(f"hub_stage: fabric fallback ({plan.fabric_fallback}{detail})")

    source_path, destination, command = _remote_cache_stage_command(
        repo_id=repo_id,
        source_node=source_node,
        cache_node=cache_node,
        cache_models_dir=hub_models_dir,
        transport_host=transport_host,
        ssh_host_key_alias=ssh_host_key_alias,
    )
    typer.echo(f"hub_stage: {repo_id} from {source_node.host} ({transport_label})")
    typer.echo(f"hub_stage_source: {source_path}")
    typer.echo(f"hub_stage_dest: {destination}")
    result = ssh_run(
        source_node.user,
        source_node.host,
        command,
        timeout=max(timeout, 600),
        stream=True,
        shell=source_node.shell,
        node_id=source_node.host,
    )
    if result.returncode != 0:
        typer.echo(f"Error: staging {repo_id} to hub failed with exit code {result.returncode}", err=True)
        stderr = (result.stderr or "").strip()
        if stderr:
            typer.echo(stderr, err=True)
        raise typer.Exit(result.returncode)
    typer.echo(f"hub_stage: staged {repo_id}")


def _remote_cache_models_dir(cache_node: Node) -> str:
    """Resolve the hub's literal oMLX models dir (env override aware)."""
    result = ssh_run(
        cache_node.user,
        cache_node.host,
        'printf %s "${TF_CACHE_OMLX_MODELS_DIR:-$HOME/.omlx/models}"',
        timeout=30,
        shell=cache_node.shell,
        node_id=cache_node.host,
    )
    if result.returncode != 0 or not (result.stdout or "").strip():
        typer.echo(f"Error: could not resolve cache models dir on {cache_node.host}", err=True)
        raise typer.Exit(1)
    return (result.stdout or "").strip()


def _run_artifact_sync_workflow(
    *,
    config: ClusterConfig,
    node: str,
    model: str | None,
    dry_run: bool,
    transport: str,
    management: bool,
    timeout: int,
) -> None:
    remote_cache_target = _remote_cache_target_for_artifact_workflow(config)
    runtime_node = _get_runtime_node(config, node)
    node_home_dir = runtime_node.home_dir or f"/Users/{runtime_node.user}"
    cache_omlx_models_dir = cache_omlx_models_dir_from_env()
    repo_ids = [model] if model else []
    if not repo_ids:
        repo_ids = _assigned_repo_ids_for_node(config, node, runtime_node)

    requested_transport = "management" if management else transport
    transport_plan = _resolve_transport_plan_for_sync(
        requested_transport=requested_transport,
        runtime_node=runtime_node,
        remote_cache_target=remote_cache_target,
        timeout=timeout,
    )
    if not transport_plan.ok:
        typer.echo(f"Error: {transport_plan.error}", err=True)
        raise typer.Exit(1)

    satisfied_on_node: set[str] = set()
    if remote_cache_target is not None:
        satisfied_on_node = _stage_missing_models_to_hub(
            config=config,
            target_node=runtime_node,
            repo_ids=repo_ids,
            dry_run=dry_run,
            requested_transport=requested_transport,
            timeout=timeout,
            remote_cache_target=remote_cache_target,
        )

    if len(repo_ids) > 1:
        typer.echo("sync_scope: node")
        typer.echo(f"models: {len(repo_ids)}")

    if remote_cache_target is not None and not dry_run:
        cache_name, cache_node = remote_cache_target
        typer.echo(f"cache_exec: remote {cache_name} ({cache_node.host})")

    for index, repo_id in enumerate(repo_ids, start=1):
        if repo_id in satisfied_on_node:
            continue
        if len(repo_ids) > 1:
            typer.echo("")
            typer.echo(f"== Model {index}/{len(repo_ids)} ==")
        sync_execution_plan = _build_artifact_sync_execution_plan(
            repo_id=repo_id,
            node=node,
            runtime_node=runtime_node,
            node_home_dir=node_home_dir,
            cache_omlx_models_dir=cache_omlx_models_dir,
            transport_plan=transport_plan,
            remote_cache_target=remote_cache_target,
        )
        _print_artifact_sync_execution_plan(
            node=node,
            runtime_node=runtime_node,
            repo_id=repo_id,
            plan=sync_execution_plan,
            transport_plan=transport_plan,
        )

        if remote_cache_target is None and not _local_artifact_sync_needed(sync_execution_plan):
            continue
        if dry_run:
            typer.echo("mode: dry-run")
            continue

        _run_artifact_sync_execution(
            plan=sync_execution_plan,
            remote_cache_target=remote_cache_target,
            timeout=timeout,
        )

    if len(repo_ids) > 1:
        status = "node sync dry-run complete" if dry_run else "node sync complete"
        typer.echo(f"status: {status}")


@artifact_app.command("sync")
def artifact_sync(
    model: str | None = typer.Option(
        None,
        "--model",
        help="Optional Hugging Face model repo id. Omit to sync every model assigned to the node.",
    ),
    node: str = typer.Option(..., "--node", help="Node name to sync artifact to (e.g. infer-01)."),
    dry_run: bool = typer.Option(True, "--dry-run/--apply", help="Print sync command without executing by default."),
    transport: str | None = typer.Option(
        None,
        "--transport",
        help="Transport selection: auto, fabric, or management. Defaults to operations.sync.transport.",
    ),
    management: bool = typer.Option(
        False,
        "--management",
        help="Force management host even when fabric_host probing is enabled.",
    ),
    timeout: int | None = typer.Option(None, "--timeout", help="Timeout in seconds for rsync when applying."),
) -> None:
    """Sync oMLX model directories from cache to a node."""
    config, _ = _load_config()
    _run_artifact_sync_workflow(
        config=config,
        node=node,
        model=model,
        dry_run=dry_run,
        transport=transport or config.operations.sync.transport,
        management=management,
        timeout=timeout or config.operations.sync.timeout,
    )


@runtime_app.command("start")
def runtime_start(
    node: str = typer.Option(..., "--node", help="Node name to start runtime on (e.g. infer-01)."),
    dry_run: bool = typer.Option(True, "--dry-run/--apply", help="Print command without executing by default."),
    timeout: int = typer.Option(30, "--timeout", help="Timeout in seconds for the SSH start command."),
) -> None:
    """Start or dry-run a node-level runtime such as oMLX."""
    from thunder_forge.cluster.omlx import build_omlx_serve_command

    config, _ = _load_config()
    runtime_node = _get_runtime_node(config, node)
    if runtime_node.home_dir is None:
        runtime_node.home_dir = f"/Users/{runtime_node.user}"

    command = build_omlx_serve_command(runtime_node)
    _print_runtime_node_header(node, runtime_node)
    typer.echo(f"command: {command}")

    if dry_run:
        typer.echo("mode: dry-run")
        return

    base_url = f"http://{runtime_node.host}:{_runtime(runtime_node).port}"
    health = check_omlx_health(base_url)
    if health.health_ok and health.models_ok:
        typer.echo(f"base_url: {health.base_url}")
        typer.echo("status: already running")
        return

    result = run_omlx_runtime_start(runtime_node, timeout=timeout)
    if result.returncode != 0:
        typer.echo(f"Error: runtime start failed with exit code {result.returncode}", err=True)
        if result.stderr:
            typer.echo(result.stderr.strip(), err=True)
        raise typer.Exit(result.returncode)
    if result.pid:
        typer.echo(f"pid: {result.pid}")
    typer.echo("status: started")


@runtime_app.command("setup-daemon")
def runtime_setup_daemon(
    node: str = typer.Option(..., "--node", help="Node name to set up for system oMLX daemon management."),
    admin_user: str = typer.Option(
        "",
        "--admin-user",
        help="Admin account that can run sudo on the node. Defaults to nodes.<node>.admin_user, then the node user.",
    ),
    via_su: bool = typer.Option(
        False,
        "--via-su/--direct-sudo",
        help="SSH as the node user, then run the setup script through su - ADMIN_USER.",
    ),
    script_path: str = typer.Option(
        "",
        "--script-path",
        help="Remote path for the generated setup script. Defaults to /tmp/thunder-forge-setup-<label>.sh.",
    ),
    dry_run: bool = typer.Option(
        True,
        "--dry-run/--apply",
        help="Print the setup script and remote commands without executing by default.",
    ),
    timeout: int = typer.Option(300, "--timeout", help="Timeout in seconds for remote setup when applying."),
) -> None:
    """Set up a node for sudo-backed system oMLX daemon management."""
    config, _ = _load_config()
    runtime_node = _get_runtime_node(config, node)
    if runtime_node.home_dir is None:
        runtime_node.home_dir = f"/Users/{runtime_node.user}"
    resolved_admin_user = admin_user or runtime_node.admin_user
    if via_su and not resolved_admin_user:
        typer.echo("Error: --via-su requires --admin-user or nodes.<node>.admin_user", err=True)
        raise typer.Exit(1)

    if not dry_run:
        if via_su:
            typer.echo(
                f"[{runtime_node.host}] auth: ssh={runtime_node.user}@{runtime_node.host} "
                f"method=su admin={resolved_admin_user} reason=install oMLX LaunchDaemon"
            )
        else:
            typer.echo(
                f"[{runtime_node.host}] auth: ssh={runtime_node.user}@{runtime_node.host} "
                f"method=sudo user={runtime_node.user} reason=install oMLX LaunchDaemon"
            )

    result = run_omlx_daemon_setup(
        runtime_node,
        admin_user=resolved_admin_user or None,
        via_su=via_su,
        script_path=script_path or None,
        apply=not dry_run,
        timeout=timeout,
    )

    typer.echo("")
    _print_runtime_node_header(node, runtime_node)
    typer.echo("manager: daemon")
    typer.echo(f"admin_user: {result.admin_user}")
    typer.echo(f"ssh_user: {result.ssh_user}")
    typer.echo(f"via_su: {'yes' if result.via_su else 'no'}")
    typer.echo(f"plist_path: {result.plist_path}")
    typer.echo(f"staging_plist_path: {result.staging_plist_path}")
    typer.echo(f"sudoers_path: {result.sudoers_path}")
    typer.echo(f"script_path: {result.script_path}")
    typer.echo(f"label: {result.label}")
    typer.echo(f"mode: {'dry-run' if dry_run else 'apply'}")
    if dry_run and result.script_content:
        typer.echo("script:")
        for line in result.script_content.splitlines():
            typer.echo(f"  {line}")
    if result.commands:
        typer.echo("commands:")
        for cmd in result.commands:
            typer.echo(f"  - {cmd}")
    if result.applied:
        typer.echo(f"sudoers_verified: {'yes' if result.sudoers_verified else 'no'}")
        typer.echo(f"service_label_verified: {'yes' if result.service_label_verified else 'no'}")
        typer.echo(f"health_ok: {'yes' if result.health_ok else 'no'}")
        if result.ok:
            typer.echo("status: daemon setup complete")
    for error in result.errors:
        typer.echo(f"Error: {error}", err=True)
    if result.applied and not result.ok:
        raise typer.Exit(1)


@runtime_app.command("restart")
def runtime_restart(
    node: str = typer.Option(..., "--node", help="Node name to restart runtime on (e.g. infer-01)."),
    manager: str = typer.Option(
        "process",
        "--manager",
        help=(
            "Restart manager: process for no-GUI/no-sudo SSH control, "
            "daemon for sudo-backed system launchd, or launchd for a user LaunchAgent."
        ),
    ),
    dry_run: bool = typer.Option(
        True,
        "--dry-run/--apply",
        help="Print plist and commands without executing by default.",
    ),
    timeout: int = typer.Option(60, "--timeout", help="Timeout in seconds for each SSH command."),
) -> None:
    """Restart a node-level runtime on a remote node."""
    config, _ = _load_config()
    runtime_node = _get_runtime_node(config, node)
    if runtime_node.home_dir is None:
        runtime_node.home_dir = f"/Users/{runtime_node.user}"

    _print_runtime_node_header(node, runtime_node)
    normalized_manager = manager.lower()
    typer.echo(f"manager: {normalized_manager}")

    if normalized_manager == "process":
        process_result = run_omlx_process_restart(runtime_node, apply=not dry_run, timeout=timeout)
        typer.echo(f"command: {process_result.command}")
        typer.echo(f"pid_path: {process_result.pid_path}")
        typer.echo(f"stdout_log: {process_result.stdout_log}")
        typer.echo(f"stderr_log: {process_result.stderr_log}")
        typer.echo(f"mode: {'dry-run' if dry_run else 'apply'}")
        if process_result.commands:
            typer.echo("commands:")
            for cmd in process_result.commands:
                typer.echo(f"  - {cmd}")
        if process_result.applied:
            if process_result.pid:
                typer.echo(f"pid: {process_result.pid}")
            typer.echo(f"health_ok: {'yes' if process_result.health_ok else 'no'}")
            if process_result.ok:
                typer.echo("status: restarted")
        for error in process_result.errors:
            typer.echo(f"Error: {error}", err=True)
        if not process_result.ok and process_result.applied:
            raise typer.Exit(1)
        return

    if normalized_manager == "daemon":
        result = run_omlx_daemon_restart(runtime_node, apply=not dry_run, timeout=timeout)
        typer.echo(f"plist_path: {result.plist_path}")
        if result.staging_plist_path:
            typer.echo(f"staging_plist_path: {result.staging_plist_path}")
        typer.echo(f"label: {result.label}")
        typer.echo(f"mode: {'dry-run' if dry_run else 'apply'}")
        if result.plist_content:
            typer.echo("plist:")
            for line in result.plist_content.splitlines():
                typer.echo(f"  {line}")
        if result.commands:
            typer.echo("commands:")
            for cmd in result.commands:
                typer.echo(f"  - {cmd}")
        if result.applied:
            typer.echo(f"service_label_verified: {'yes' if result.service_label_verified else 'no'}")
            typer.echo(f"health_ok: {'yes' if result.health_ok else 'no'}")
            if result.ok:
                typer.echo("status: restarted")
        for error in result.errors:
            typer.echo(f"Error: {error}", err=True)
        if not result.ok and result.applied:
            raise typer.Exit(1)
        return

    if normalized_manager != "launchd":
        typer.echo("Error: --manager must be 'process', 'daemon', or 'launchd'", err=True)
        raise typer.Exit(1)

    result = run_omlx_runtime_restart(runtime_node, apply=not dry_run, timeout=timeout)
    typer.echo(f"plist_path: {result.plist_path}")
    typer.echo(f"label: {result.label}")
    typer.echo(f"mode: {'dry-run' if dry_run else 'apply'}")
    if result.plist_content:
        typer.echo("plist:")
        for line in result.plist_content.splitlines():
            typer.echo(f"  {line}")
    if result.commands:
        typer.echo("commands:")
        for cmd in result.commands:
            typer.echo(f"  - {cmd}")
    if result.applied:
        typer.echo(f"service_label_verified: {'yes' if result.service_label_verified else 'no'}")
        typer.echo(f"health_ok: {'yes' if result.health_ok else 'no'}")
        if result.ok:
            typer.echo("status: restarted")
    for error in result.errors:
        typer.echo(f"Error: {error}", err=True)
    if not result.ok and result.applied:
        raise typer.Exit(1)


@runtime_app.command("status")
def runtime_status(
    node: str = typer.Option(..., "--node", help="Node name to check runtime status for (e.g. infer-01)."),
) -> None:
    """Probe a node-level oMLX runtime directly."""
    config, _ = _load_config()
    runtime_node = _get_runtime_node(config, node)
    base_url = f"http://{runtime_node.host}:{_runtime(runtime_node).port}"
    result = check_omlx_health(base_url)

    _print_runtime_node_header(node, runtime_node)
    typer.echo(f"base_url: {result.base_url}")
    typer.echo(f"health: {'ok' if result.health_ok else 'fail'}")
    typer.echo(f"models: {'ok' if result.models_ok else 'fail'}")
    if result.status_ok is not None:
        typer.echo(f"status: {'ok' if result.status_ok else 'unavailable'}")
    if result.models:
        typer.echo("served_models:")
        for model_id in result.models:
            typer.echo(f"  - {model_id}")
    for error in result.errors:
        typer.echo(f"Error: {error}", err=True)

    if not result.health_ok or not result.models_ok:
        raise typer.Exit(1)


@runtime_app.command("smoke")
def runtime_smoke(
    node: str = typer.Option(..., "--node", help="Node name to smoke-test runtime for (e.g. infer-01)."),
    model: str = typer.Option(..., "--model", help="oMLX model id to test, usually the model directory name."),
    prompt: str = typer.Option("Reply with one short word: pong.", "--prompt", help="Short smoke-test prompt."),
    timeout: float = typer.Option(30.0, "--timeout", help="HTTP timeout in seconds."),
) -> None:
    """Run a direct oMLX chat smoke test."""
    config, _ = _load_config()
    runtime_node = _get_runtime_node(config, node)
    base_url = f"http://{runtime_node.host}:{_runtime(runtime_node).port}"
    result = smoke_omlx_chat(base_url, model=model, prompt=prompt, timeout=timeout)

    _print_runtime_node_header(node, runtime_node)
    typer.echo(f"base_url: {result.base_url}")
    typer.echo(f"model: {result.model}")
    typer.echo(f"health: {'ok' if result.health_ok else 'fail'}")
    typer.echo(f"models: {'ok' if result.models_ok else 'fail'}")
    typer.echo(f"model_visible: {'yes' if result.model_visible else 'no'}")
    typer.echo(f"chat: {'ok' if result.chat_ok else 'fail'}")
    typer.echo(f"latency_ms: {result.latency_ms}")
    if result.answer:
        typer.echo(f"answer: {result.answer}")
    if result.models:
        typer.echo("served_models:")
        for model_id in result.models:
            typer.echo(f"  - {model_id}")
    for error in result.errors:
        typer.echo(f"Error: {error}", err=True)

    if not result.ok:
        raise typer.Exit(1)


@runtime_app.command("install")
def runtime_install(
    node: str = typer.Option(..., "--node", help="Node name to install launchd daemon for (e.g. infer-01)."),
    dry_run: bool = typer.Option(
        True,
        "--dry-run/--apply",
        help="Print plist and commands without executing by default.",
    ),
    timeout: int = typer.Option(60, "--timeout", help="Timeout in seconds for each SSH command."),
) -> None:
    """Install or update a node-level oMLX launchd daemon."""
    config, _ = _load_config()
    runtime_node = _get_runtime_node(config, node)
    if runtime_node.home_dir is None:
        runtime_node.home_dir = f"/Users/{runtime_node.user}"

    result = run_omlx_install(runtime_node, apply=not dry_run, timeout=timeout)

    _print_runtime_node_header(node, runtime_node)
    typer.echo(f"plist_path: {result.plist_path}")
    typer.echo(f"label: {result.label}")
    typer.echo(f"mode: {'dry-run' if dry_run else 'apply'}")
    if result.plist_content:
        typer.echo("plist:")
        for line in result.plist_content.splitlines():
            typer.echo(f"  {line}")
    if result.commands:
        typer.echo("commands:")
        for cmd in result.commands:
            typer.echo(f"  - {cmd}")
    if result.applied:
        typer.echo(f"service_label_verified: {'yes' if result.service_label_verified else 'no'}")
        typer.echo(f"health_ok: {'yes' if result.health_ok else 'no'}")
    for error in result.errors:
        typer.echo(f"Error: {error}", err=True)
    if not result.ok and result.applied:
        raise typer.Exit(1)


@app.command("generate-olla-config")
def generate_olla_config_cmd(
    port: int | None = typer.Option(
        None,
        "--port",
        help=f"Olla service port. Defaults to tfconfig services.olla.port or {DEFAULT_OLLA_PORT}.",
    ),
) -> None:
    """Generate olla-config.yaml from the TF cluster config."""
    config, repo_root = _load_config()
    config_path = write_generated_olla_config(config, repo_root=repo_root, port=port)
    typer.echo(f"generated: {config_path}")

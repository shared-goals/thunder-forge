"""Tests for config parsing, validation, and generation."""

import os
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest
import yaml as yaml_lib

from thunder_forge import __version__
from thunder_forge.cluster.config import (
    DEFAULT_EDGE_ACCESS_LOG,
    DEFAULT_EDGE_HOST,
    DEFAULT_LOG_RETENTION_DAYS,
    find_repo_root,
    generate_olla_config,
    lint_cluster_config,
    load_cluster_config,
    parse_cluster_config,
    resolve_build_info,
)
from thunder_forge.cluster.usage import DEFAULT_STICKY_IDLE_TTL_SECONDS

# GitHub runners have no usable git identity (no user.name, empty passwd gecos), so a temp-repo
# commit carries one explicitly. Env beats config, so this also survives a host that sets an empty
# GIT_AUTHOR_NAME.
_IDENTITY_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
}


@pytest.fixture()
def cluster_yaml(tmp_path: Path) -> Path:
    """Create a minimal tfconfig.yaml for testing."""
    content = dedent("""\
        models:
          coder:
            source:
              repo: "mlx-community/Qwen3-Coder-Next-4bit"
            runtime_model_id: Qwen3-Coder-Next-4bit
            disk_gb: 44.8
            kv_per_32k_gb: 8
            max_context: 131072

        nodes:
          rock: { host: "rock.lan", ram_gb: 32, user: "infra_user", roles: [gateway] }
          infer-01:
            host: "infer-01.lan"
            ram_gb: 128
            user: "admin"
            roles: [inference]
            admin_user: admin
            runtime: { type: omlx, port: 8018 }
            models: [coder]
    """)
    path = tmp_path / "tfconfig.yaml"
    path.write_text(content)
    return path


def test_load_cluster_config(cluster_yaml: Path) -> None:
    config = load_cluster_config(cluster_yaml)
    assert "coder" in config.models
    assert config.models["coder"].source.type == "huggingface"
    assert config.models["coder"].runtime_model_id == "Qwen3-Coder-Next-4bit"
    assert config.models["coder"].disk_gb == 44.8
    assert "infer-01" in config.nodes
    assert config.nodes["infer-01"].host == "infer-01.lan"
    assert config.nodes["infer-01"].role == "inference"
    assert config.nodes["infer-01"].admin_user == "admin"
    assert config.nodes["infer-01"].models == ["coder"]
    assert "rock" in config.nodes
    assert config.nodes["rock"].role == "gateway"


def test_parse_config_admin_users() -> None:
    config = parse_cluster_config(
        {
            "services": {
                "log_retention_days": 5,
                "frontend": {"admin_user": "serpo"},
                "olla": {
                    "version": "v9.9.9",
                    "bin_dir": ".tmp/custom-olla",
                    "local_binary": "olla/bin/olla",
                    "log_level": "info",
                },
                "edge": {
                    "inspector": {
                        "enabled": True,
                        "output_dir": "logs/inspector/custom-edge",
                    }
                },
            },
            "operations": {
                "smoke": {"alias": "memory", "client_id": "admin", "timeout": 12},
                "sync": {"transport": "management", "timeout": 123, "restart_runtime": False},
            },
            "models": {},
            "nodes": {
                "gateway-cache-01": {
                    "host": "gateway-cache-01.lan",
                    "ram_gb": 128,
                    "user": "shag",
                    "admin_user": "serpo",
                    "roles": ["gateway", "cache"],
                },
                "infer-03": {
                    "host": "infer-03.lan",
                    "ram_gb": 128,
                    "user": "shag",
                    "admin_user": "admin",
                    "roles": ["inference"],
                },
            },
        }
    )

    assert config.services.frontend_admin_user == "serpo"
    assert config.services.log_retention_days == 5
    assert config.services.olla_version == "v9.9.9"
    assert config.services.olla_version_pinned is True
    assert config.services.olla_bin_dir == ".tmp/custom-olla"
    assert config.services.olla_local_binary == "olla/bin/olla"
    assert config.services.olla_log_level == "info"
    assert config.services.edge_inspector_enabled is True
    assert config.services.edge_inspector_output_dir == "logs/inspector/custom-edge"
    assert config.operations.smoke.alias == "memory"
    assert config.operations.smoke.client_id == "admin"
    assert config.operations.smoke.timeout == 12
    assert config.operations.sync.transport == "management"
    assert config.operations.sync.timeout == 123
    assert config.operations.sync.restart_runtime is False
    assert config.operations.usage.exclude_models == ["MarkItDown"]
    assert config.nodes["gateway-cache-01"].roles == ["gateway", "cache"]
    assert config.nodes["gateway-cache-01"].admin_user == "serpo"
    assert config.nodes["infer-03"].user == "shag"
    assert config.nodes["infer-03"].admin_user == "admin"


def test_parse_config_olla_version_is_unpinned_when_olla_block_omits_version() -> None:
    config = parse_cluster_config(
        {
            "services": {
                "olla": {
                    "os": "linux",
                    "arch": "arm64",
                }
            },
            "models": {},
            "nodes": {},
        }
    )

    assert config.services.olla_version == "v0.0.27"
    assert config.services.olla_version_pinned is False
    assert config.services.olla_log_level == "debug"
    assert config.services.edge_inspector_enabled is False
    assert config.services.edge_inspector_output_dir == "logs/inspector/edge"


def test_parse_config_olla_version_default_is_pinned_when_olla_block_is_missing() -> None:
    config = parse_cluster_config(
        {
            "models": {},
            "nodes": {},
        }
    )

    assert config.services.olla_version == "v0.0.27"
    assert config.services.olla_version_pinned is True
    assert config.services.olla_log_level == "debug"
    assert config.services.edge_inspector_enabled is False
    assert config.services.edge_inspector_output_dir == "logs/inspector/edge"


def test_parse_config_rejects_empty_olla_local_binary() -> None:
    with pytest.raises(ValueError, match="services.olla.local_binary"):
        parse_cluster_config(
            {
                "services": {
                    "olla": {
                        "local_binary": "   ",
                    }
                },
                "models": {},
                "nodes": {},
            }
        )


def test_parse_config_log_retention_days_default() -> None:
    config = parse_cluster_config(
        {
            "models": {},
            "nodes": {},
        }
    )

    assert config.services.log_retention_days == DEFAULT_LOG_RETENTION_DAYS


def test_parse_config_usage_exclude_models_override() -> None:
    config = parse_cluster_config(
        {
            "operations": {
                "usage": {
                    "exclude_models": ["MarkItDown", "ToolX"],
                }
            },
            "models": {},
            "nodes": {},
        }
    )

    assert config.operations.usage.exclude_models == ["MarkItDown", "ToolX"]


def test_parse_config_usage_exclude_unauthenticated_override() -> None:
    config = parse_cluster_config(
        {
            "operations": {
                "usage": {
                    "exclude_unauthenticated": True,
                }
            },
            "models": {},
            "nodes": {},
        }
    )

    assert config.operations.usage.exclude_unauthenticated is True


def test_parse_config_rejects_invalid_usage_exclude_unauthenticated() -> None:
    with pytest.raises(ValueError, match="operations.usage.exclude_unauthenticated"):
        parse_cluster_config(
            {
                "operations": {
                    "usage": {
                        "exclude_unauthenticated": "yes",
                    }
                },
                "models": {},
                "nodes": {},
            }
        )


def test_parse_config_rejects_invalid_usage_exclude_models() -> None:
    with pytest.raises(ValueError, match="operations.usage.exclude_models"):
        parse_cluster_config(
            {
                "operations": {
                    "usage": {
                        "exclude_models": ["MarkItDown", "   "],
                    }
                },
                "models": {},
                "nodes": {},
            }
        )


def test_parse_config_rejects_role_field() -> None:
    with pytest.raises(ValueError, match="'role' is not supported"):
        parse_cluster_config(
            {
                "models": {},
                "nodes": {
                    "gateway-cache-01": {
                        "host": "gateway-cache-01.lan",
                        "ram_gb": 128,
                        "role": "gateway",
                    }
                },
            }
        )


def test_load_cluster_config_user_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both node and gateway default to the current OS user when no YAML user or GATEWAY_SSH_USER is set."""
    import thunder_forge.cluster.config as config_module

    monkeypatch.setenv("USER", "testuser")
    monkeypatch.delenv("GATEWAY_SSH_USER", raising=False)
    # Point find_repo_root to tmp_path so no real .env is loaded (which could set GATEWAY_SSH_USER)
    monkeypatch.setattr(config_module, "find_repo_root", lambda: tmp_path)

    content = dedent("""\
        models:
          coder:
            source: { type: huggingface, repo: "test/coder" }
            disk_gb: 10
        nodes:
          rock: { host: "rock.lan", ram_gb: 32, roles: [gateway] }
          infer-01: { host: "infer-01.lan", ram_gb: 128, roles: [inference] }
    """)
    path = tmp_path / "tfconfig.yaml"
    path.write_text(content)
    config = load_cluster_config(path)
    assert config.nodes["infer-01"].user == "testuser"
    assert config.nodes["rock"].user == "testuser"


def test_load_cluster_config_rejects_node_role(tmp_path: Path) -> None:
    content = dedent("""\
        models:
          coder:
            source: { type: huggingface, repo: "test/coder" }
            disk_gb: 10
        nodes:
          infer-01: { host: "infer-01.lan", ram_gb: 128, user: "admin", roles: [node] }
    """)
    path = tmp_path / "tfconfig.yaml"
    path.write_text(content)
    with pytest.raises(ValueError, match="not a valid"):
        load_cluster_config(path)


def test_load_cluster_config_rejects_scalar_roles(tmp_path: Path) -> None:
        content = dedent("""\
                models: {}
                nodes:
                    infer-01: { host: "infer-01.lan", ram_gb: 128, user: "admin", roles: inference }
        """)
        path = tmp_path / "tfconfig.yaml"
        path.write_text(content)
        with pytest.raises(ValueError, match="roles must be a non-empty list"):
                load_cluster_config(path)


def test_node_resolved_fields_default_to_none(cluster_yaml: Path) -> None:
    """Resolved fields are None after initial load - populated later by pre-flight."""
    config = load_cluster_config(cluster_yaml)
    for node in config.nodes.values():
        assert node.platform is None
        assert node.shell is None
        assert node.home_dir is None
        assert node.homebrew_prefix is None


def test_parse_node_runtime_identity_defaults_to_omlx_model_dir(tmp_path: Path) -> None:
    """A v2 node can declare management host, fabric probing, and node-level oMLX runtime."""
    content = dedent("""\
        models: {}
        nodes:
          infer-03:
            host: infer-03.lan
            fabric_host: true
            ram_gb: 128
            user: shag
            roles: [inference]
            home_dir: /srv/shag
            runtime:
              type: omlx
              port: 8018
    """)
    path = tmp_path / "tfconfig.yaml"
    path.write_text(content)

    config = load_cluster_config(path)
    node = config.nodes["infer-03"]

    assert node.host == "infer-03.lan"
    assert node.fabric_host is True
    assert node.home_dir == "/srv/shag"
    assert node.runtime is not None
    assert node.runtime.type == "omlx"
    assert node.runtime.port == 8018
    assert node.runtime.model_dir is None
    assert node.models == []


def test_parse_node_runtime_options_for_omlx_serve(tmp_path: Path) -> None:
    content = dedent("""\
        models: {}
        nodes:
          infer-03:
            host: infer-03.lan
            ram_gb: 128
            user: shag
            roles: [inference]
            runtime:
              type: omlx
              port: 8018
              bind_host: 127.0.0.1
              base_path: /Users/shag/.omlx-tf
              log_level: warning
              memory_guard: balanced
              memory_guard_gb: 90.5
              max_concurrent_requests: 4
              paged_ssd_cache_dir: /Users/shag/.omlx/cache
              paged_ssd_cache_max_size: 50GB
              hot_cache_max_size: 8GB
              no_cache: true
              mcp_config: /Users/shag/.omlx/mcp.json
              hf_endpoint: https://hf.example
              trusted_network: true
    """)
    path = tmp_path / "node-assignments.yaml"
    path.write_text(content)

    config = load_cluster_config(path)
    runtime = config.nodes["infer-03"].runtime

    assert runtime is not None
    assert runtime.bind_host == "127.0.0.1"
    assert runtime.base_path == "/Users/shag/.omlx-tf"
    assert runtime.log_level == "warning"
    assert runtime.memory_guard == "balanced"
    assert runtime.memory_guard_gb == 90.5
    assert runtime.max_concurrent_requests == 4
    assert runtime.paged_ssd_cache_dir == "/Users/shag/.omlx/cache"
    assert runtime.paged_ssd_cache_max_size == "50GB"
    assert runtime.hot_cache_max_size == "8GB"
    assert runtime.no_cache is True
    assert runtime.mcp_config == "/Users/shag/.omlx/mcp.json"
    assert runtime.hf_endpoint == "https://hf.example"
    assert runtime.trusted_network is True


def test_parse_node_runtime_requires_type() -> None:
    with pytest.raises(ValueError, match=r"nodes\.infer-03\.runtime\.type is required"):
        parse_cluster_config(
            {
                "models": {},
                "nodes": {
                    "infer-03": {
                        "host": "infer-03.lan",
                        "ram_gb": 128,
                        "roles": ["inference"],
                        "runtime": {"port": 8018},
                    }
                },
            }
        )


@pytest.mark.parametrize("options", [
    {"max_model_memory": "90GB"},
    {"max_process_memory": "auto"},
    {"max_model_memory": None},
    {"memory_guard": "custom"},
    {"memory_guard": False},
    {"memory_guard_gb": 0},
    {"memory_guard_gb": -1},
    {"memory_guard_gb": True},
    {"memory_guard_gb": float("inf")},
    {"memory_guard_gb": float("nan")},
    {"memory_guard_gb": "90GB"},
    {"memory_guard": "off", "memory_guard_gb": 90},
])
def test_parse_node_runtime_rejects_invalid_memory_settings(options: dict) -> None:
    with pytest.raises(ValueError, match="nodes.infer-03.runtime.*memory_guard"):
        parse_cluster_config({"nodes": {"infer-03": {
            "host": "infer-03.lan", "ram_gb": 128,
            "runtime": {"type": "omlx", **options},
        }}})


@pytest.mark.parametrize("field", ["no_cache", "trusted_network"])
def test_parse_node_runtime_rejects_string_booleans(field: str) -> None:
    with pytest.raises(ValueError, match=rf"nodes\.infer-03\.runtime\.{field} must be boolean true/false"):
        parse_cluster_config(
            {
                "models": {},
                "nodes": {
                    "infer-03": {
                        "host": "infer-03.lan",
                        "ram_gb": 128,
                        "roles": ["inference"],
                        "runtime": {"type": "omlx", field: "false"},
                    }
                },
            }
        )


@pytest.mark.parametrize("value", [0, "many"])
def test_parse_node_runtime_rejects_invalid_max_concurrent_requests(value: object) -> None:
    with pytest.raises(ValueError, match=r"nodes\.infer-03\.runtime\.max_concurrent_requests must"):
        parse_cluster_config(
            {
                "models": {},
                "nodes": {
                    "infer-03": {
                        "host": "infer-03.lan",
                        "ram_gb": 128,
                        "roles": ["inference"],
                        "runtime": {
                            "type": "omlx",
                            "max_concurrent_requests": value,
                        },
                    }
                },
            }
        )


def test_parse_node_runtime_rejects_empty_string_options() -> None:
    with pytest.raises(ValueError, match=r"nodes\.infer-03\.runtime\.mcp_config must not be empty"):
        parse_cluster_config(
            {
                "models": {},
                "nodes": {
                    "infer-03": {
                        "host": "infer-03.lan",
                        "ram_gb": 128,
                        "roles": ["inference"],
                        "runtime": {
                            "type": "omlx",
                            "mcp_config": " ",
                        },
                    }
                },
            }
        )


def test_example_config_keeps_active_omlx_runtime_blocks_consistent() -> None:
    example_path = Path(__file__).parents[1] / "tfconfig.example.yaml"
    raw = yaml_lib.safe_load(example_path.read_text())
    runtime_blocks = [
        node["runtime"]
        for node in raw.get("nodes", {}).values()
        if isinstance(node, dict) and node.get("runtime", {}).get("type") == "omlx"
    ]

    assert len(runtime_blocks) >= 1
    assert all(runtime == runtime_blocks[0] for runtime in runtime_blocks)


def test_parse_node_rejects_string_fabric_host(tmp_path: Path) -> None:
    content = dedent("""\
        models: {}
        nodes:
          infer-03:
            host: infer-03.lan
            fabric_host: infer-03-fabric
            ram_gb: 128
            user: shag
            roles: [inference]
    """)
    path = tmp_path / "tfconfig.yaml"
    path.write_text(content)

    with pytest.raises(ValueError, match="fabric_host must be boolean"):
        load_cluster_config(path)


def test_load_cluster_config_user_from_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """GATEWAY_SSH_USER env var overrides default when no YAML user is set."""
    content = dedent("""\
        models:
          coder:
            source: { type: huggingface, repo: "test/coder" }
            disk_gb: 10
        nodes:
          infer-01: { host: "infer-01.lan", ram_gb: 128, roles: [inference] }
    """)
    path = tmp_path / "tfconfig.yaml"
    path.write_text(content)
    monkeypatch.setenv("GATEWAY_SSH_USER", "deploy_bot")
    config = load_cluster_config(path)
    assert config.nodes["infer-01"].user == "deploy_bot"


def test_generate_olla_config_node_models_with_alias_and_failover_probe(tmp_path: Path) -> None:
    content = dedent("""\
        models:
          qwen3-1.7b-omlx-infer-03-test:
            source: { repo: mlx-community/Qwen3-1.7B-4bit }
            runtime_model_id: Qwen3-1.7B-4bit
        nodes:
          gateway-cache-01:
            host: gateway-cache-01.lan
            ram_gb: 64
            user: shag
            roles: [gateway]
          infer-03:
            host: infer-03.lan
            ram_gb: 128
            user: shag
            roles: [inference]
            runtime:
              type: omlx
              port: 8018
            models:
              - qwen3-1.7b-omlx-infer-03-test
    """)
    path = tmp_path / "tfconfig.yaml"
    path.write_text(content)
    config = load_cluster_config(path)

    result = generate_olla_config(config, repo_root=tmp_path)
    parsed = yaml_lib.safe_load(result)

    assert result.startswith("# AUTO-GENERATED")
    assert parsed["server"]["host"] == "127.0.0.1"
    assert parsed["server"]["port"] == 40115
    assert parsed["logging"]["level"] == "debug"
    assert parsed["logging"]["output"] == "stdout"
    assert parsed["proxy"]["engine"] == "olla"
    assert parsed["proxy"]["connection_timeout"] == "5s"
    assert parsed["proxy"]["sticky_sessions"]["enabled"] is True
    assert parsed["proxy"]["sticky_sessions"]["idle_ttl_seconds"] == DEFAULT_STICKY_IDLE_TTL_SECONDS
    assert parsed["proxy"]["sticky_sessions"]["key_sources"] == ["session_header"]
    endpoints = parsed["discovery"]["static"]["endpoints"]
    assert endpoints == [
        {
            "url": "http://infer-03.lan:8018",
            "name": "infer-03-omlx-live",
            "type": "omlx",
            "priority": 100,
            "model_url": "/v1/models",
            "health_check_url": "/health",
            "check_interval": "3s",
            "check_timeout": "2s",
            "model_filter": {"include": ["Qwen3-1.7B-4bit"]},
        }
    ]
    assert parsed["model_aliases"] == {
        "qwen3-1.7b-omlx-infer-03-test": ["Qwen3-1.7B-4bit"],
    }


def test_generate_olla_config_uses_service_port_and_ignores_env(monkeypatch) -> None:
    monkeypatch.setenv("TF_OLLA_PORT", "45115")
    config = parse_cluster_config(
        {
            "services": {"olla": {"port": 46115, "log_level": "warning"}},
            "models": {
                "memory": {
                    "source": {"repo": "mlx-community/gpt-oss-20b-MXFP4-Q8"},
                    "runtime_model_id": "gpt-oss-20b-MXFP4-Q8",
                }
            },
            "nodes": {
                "infer-03": {
                    "host": "infer-03.lan",
                    "ram_gb": 128,
                    "roles": ["inference"],
                    "runtime": {"type": "omlx", "port": 8018},
                    "models": ["memory"],
                }
            },
        },
    )

    parsed = yaml_lib.safe_load(generate_olla_config(config))

    assert parsed["server"]["port"] == 46115
    assert parsed["logging"]["level"] == "warning"


def test_runtime_port_defaults_to_shared_omlx_service_port() -> None:
    config = parse_cluster_config(
        {
            "services": {"omlx": {"port": 8818}},
            "models": {},
            "nodes": {
                "infer-03": {
                    "host": "infer-03.lan",
                    "ram_gb": 128,
                    "roles": ["inference"],
                    "runtime": {"type": "omlx"},
                }
            },
        },
    )

    assert config.nodes["infer-03"].runtime is not None
    assert config.nodes["infer-03"].runtime.port == 8818


def test_edge_defaults_and_overrides() -> None:
    default_config = parse_cluster_config({"models": {}, "nodes": {}})
    assert default_config.services.edge_host == DEFAULT_EDGE_HOST
    assert default_config.services.edge_access_log == DEFAULT_EDGE_ACCESS_LOG

    configured = parse_cluster_config(
        {
            "services": {"edge": {"host": "127.0.0.1", "access_log": "logs/custom-edge.jsonl"}},
            "models": {},
            "nodes": {},
        }
    )
    assert configured.services.edge_host == "127.0.0.1"
    assert configured.services.edge_access_log == "logs/custom-edge.jsonl"


def test_generate_olla_config_rejects_unknown_node_model(tmp_path: Path) -> None:
    content = dedent("""\
        models: {}
        nodes:
          infer-03:
            host: infer-03.lan
            ram_gb: 128
            user: shag
            roles: [inference]
            runtime:
              type: omlx
              port: 8018
            models:
              - missing-model
    """)
    path = tmp_path / "tfconfig.yaml"
    path.write_text(content)
    config = load_cluster_config(path)

    with pytest.raises(ValueError, match="unknown model 'missing-model'"):
        generate_olla_config(config)


def test_lint_cluster_config_reports_unknown_models_and_exposure_warnings(tmp_path: Path) -> None:
    content = dedent("""\
        models:
          memory:
            source: { repo: mlx-community/gpt-oss-20b-MXFP4-Q8 }
            runtime_model_id: gpt-oss-20b-MXFP4-Q8
          memory-copy:
            source: { repo: mlx-community/gpt-oss-20b-MXFP4-Q8 }
            runtime_model_id: gpt-oss-20b-MXFP4-Q8
          memory-bf16:
            source: { repo: mlx-community/gpt-oss-20b-mxfp4-bf16 }
            benchmark_only: true
            runtime_model_id: gpt-oss-20b-mxfp4-bf16
        nodes:
          infer-03:
            host: infer-03.lan
            ram_gb: 128
            user: shag
            roles: [inference]
            runtime:
              type: omlx
              port: 8018
            models:
              - memory
              - memory-bf16
              - missing
    """)
    path = tmp_path / "node-assignments.yaml"
    path.write_text(content)
    config = load_cluster_config(path)

    issues = lint_cluster_config(config)

    assert ("error", "nodes.infer-03.models", "unknown model 'missing'") in [
        (issue.severity, issue.path, issue.message) for issue in issues
    ]
    assert ("warning", "nodes.infer-03.models", "benchmark-only model 'memory-bf16' is assigned to node") in [
        (issue.severity, issue.path, issue.message) for issue in issues
    ]
    assert ("warning", "models.memory-copy.runtime_model_id", "runtime model id also used by 'memory'") in [
        (issue.severity, issue.path, issue.message) for issue in issues
    ]
    assert ("warning", "nodes.infer-03.runtime", "oMLX runtime binds 0.0.0.0 without trusted_network: true") in [
        (issue.severity, issue.path, issue.message) for issue in issues
    ]


def test_lint_cluster_config_reports_unusable_topology() -> None:
    empty_config = parse_cluster_config({"models": {}, "nodes": {}})

    empty_issues = lint_cluster_config(empty_config)

    assert any(issue.severity == "error" and issue.path == "nodes" for issue in empty_issues)
    assert any("gateway" in issue.message for issue in empty_issues)
    assert any("inference" in issue.message for issue in empty_issues)

    no_route_config = parse_cluster_config(
        {
            "models": {
                "memory": {
                    "source": {"repo": "mlx-community/gpt-oss-20b-MXFP4-Q8"},
                    "runtime_model_id": "gpt-oss-20b-MXFP4-Q8",
                }
            },
            "nodes": {
                "gateway-cache-01": {
                    "host": "gateway-cache-01.lan",
                    "ram_gb": 64,
                    "roles": ["gateway"],
                },
                "infer-03": {
                    "host": "infer-03.lan",
                    "ram_gb": 128,
                    "roles": ["inference"],
                    "runtime": {"type": "omlx", "port": 8018},
                },
            },
        }
    )

    no_route_issues = lint_cluster_config(no_route_config)

    assert any(
        issue.severity == "error"
        and issue.path == "nodes"
        and "no routable model placements" in issue.message
        for issue in no_route_issues
    )


def test_load_cluster_config_loads_dotenv(cluster_yaml: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """load_cluster_config loads .env from repo root."""
    import thunder_forge.cluster.config as config_module

    monkeypatch.delenv("HF_HOME", raising=False)

    # Create .env next to configs/ (find_repo_root() will find this)
    repo_root = cluster_yaml.parent.parent
    (repo_root / ".git").mkdir(exist_ok=True)  # find_repo_root() needs a git marker
    dotenv_path = repo_root / ".env"
    dotenv_path.write_text("HF_HOME=/test/hf/cache\n")

    monkeypatch.setattr(config_module, "find_repo_root", lambda: repo_root)

    load_cluster_config(cluster_yaml)

    import os

    assert os.environ.get("HF_HOME") == "/test/hf/cache"


def test_find_repo_root_ignores_node_assignments_without_tfconfig(monkeypatch, tmp_path: Path) -> None:
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    (config_dir / "node-assignments.yaml").write_text("models: {}\nnodes: {}\n")
    monkeypatch.chdir(tmp_path)

    with pytest.raises(FileNotFoundError) as exc_info:
        find_repo_root()
    assert "tfconfig.yaml" in str(exc_info.value)


def test_resolve_build_info_reports_unknown_when_git_is_unavailable(monkeypatch, tmp_path: Path) -> None:
    import thunder_forge.cluster.config as config_module

    def _no_git(*args, **kwargs):
        raise FileNotFoundError("git not installed")

    monkeypatch.setattr(config_module.subprocess, "run", _no_git)

    assert resolve_build_info(tmp_path) == {
        "version": __version__,
        "commit": "unknown",
        "dirty": "unknown",
    }


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        ("# branch.oid abc1234\n", {"commit": "abc1234", "dirty": "no"}),
        ("# branch.oid abc1234\n? new.log\n", {"commit": "abc1234", "dirty": "yes"}),
        ("# branch.oid (initial)\n", {"commit": "unknown", "dirty": "unknown"}),
        ("", {"commit": "unknown", "dirty": "unknown"}),
    ],
)
def test_resolve_build_info_reads_the_commit_and_the_tree_state(
    monkeypatch, tmp_path: Path, stdout: str, expected: dict[str, str]
) -> None:
    """One git call answers both facts, and an unreadable answer is never a clean tree."""
    import thunder_forge.cluster.config as config_module

    seen: list[list[str]] = []

    def fake_run(argv, **kwargs):
        seen.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(config_module.subprocess, "run", fake_run)
    (tmp_path / ".git").mkdir()

    result = resolve_build_info(tmp_path)

    assert result == {"version": __version__, **expected}
    assert len(seen) == 1
    # One call answers both facts, and -unormal keeps untracked files in the answer.
    assert seen[0][3:] == ["status", "--porcelain=v2", "--branch", "-unormal"]


def test_parse_model_info() -> None:
    """model_info is parsed into ModelInfo dataclass."""
    raw = {
        "models": {
            "coder": {
                "source": {"type": "huggingface", "repo": "test/coder"},
                "disk_gb": 10,
                "model_info": {
                    "base_model": "meta-llama/Llama-3-70b",
                    "mode": "chat",
                    "input_cost_per_token": 0.000001,
                    "output_cost_per_token": 0.000002,
                    "supports_vision": True,
                    "supports_function_calling": True,
                    "supports_parallel_function_calling": False,
                    "supports_response_schema": True,
                },
            }
        },
        "nodes": {},
    }
    config = parse_cluster_config(raw)
    model_info = config.models["coder"].model_info
    assert model_info is not None
    assert model_info.base_model == "meta-llama/Llama-3-70b"
    assert model_info.mode == "chat"
    assert model_info.input_cost_per_token == 0.000001
    assert model_info.output_cost_per_token == 0.000002
    assert model_info.supports_vision is True
    assert model_info.supports_function_calling is True
    assert model_info.supports_parallel_function_calling is False
    assert model_info.supports_response_schema is True


def test_parse_model_info_absent() -> None:
    """model_info is None when not provided."""
    raw = {
        "models": {
            "coder": {
                "source": {"type": "huggingface", "repo": "test/coder"},
                "disk_gb": 10,
            }
        },
        "nodes": {},
    }
    config = parse_cluster_config(raw)
    assert config.models["coder"].model_info is None


def test_parse_model_rejects_obsolete_serving_key() -> None:
    with pytest.raises(ValueError, match=r"models\.coder\.serving is not supported"):
        parse_cluster_config(
            {
                "models": {
                    "coder": {
                        "source": {"type": "huggingface", "repo": "test/coder"},
                        "serving": "chat",
                    }
                },
                "nodes": {},
            }
        )


def test_resolve_build_info_ignores_a_git_environment_pointing_elsewhere(tmp_path: Path, monkeypatch) -> None:
    """GIT_DIR overrides -C, so an inherited one would report another repository's HEAD."""
    other = tmp_path / "other"
    other.mkdir()
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    subprocess.run(
        ["git", "-C", str(other), "commit", "-q", "--allow-empty", "-m", "x"],
        env={**os.environ, **_IDENTITY_ENV},
        check=True,
    )
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))

    info = resolve_build_info(Path(__file__).resolve().parent.parent)

    assert info["commit"] != subprocess.run(
        ["git", "-C", str(other), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()


def test_resolve_build_info_does_not_borrow_the_enclosing_repository(tmp_path: Path) -> None:
    """A deploy without .git sits inside some other repo on the host; its HEAD is not this code."""
    deployed = tmp_path / "outer" / "deploy"
    deployed.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(tmp_path / "outer")], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path / "outer"), "commit", "-q", "--allow-empty", "-m", "x"],
        env={**os.environ, **_IDENTITY_ENV},
        check=True,
    )

    info = resolve_build_info(deployed)

    assert info["commit"] == "unknown"
    assert info["dirty"] == "unknown"

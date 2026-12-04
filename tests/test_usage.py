"""Tests for the daily usage aggregation helpers."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from thunder_forge.cluster.usage import (
    DEFAULT_STICKY_IDLE_TTL_SECONDS,
    extract_hot_loaded_models,
    nearest_rank_percentile,
    peak_concurrency,
    resolve_usage_period,
    select_usage_events,
    summarize_daily_usage,
)


def _access_log(tmp_path: Path, records: list[object]) -> Path:
    """Write one JSONL access log; a raw string record is kept verbatim as a broken line."""
    path = tmp_path / "tf-edge-access.jsonl"
    path.write_text("\n".join(json.dumps(record) if isinstance(record, dict) else str(record) for record in records))
    return path


def test_summarize_daily_usage_groups_by_user_node_model_and_hour(tmp_path: Path) -> None:
    access_log = _access_log(
        tmp_path,
        [
            {
                "timestamp": "2026-06-02T08:15:00+00:00",
                "client_id": "alice",
                "model": "coder",
                "latency_ms": 100,
                "olla_endpoint": "msm1-omlx-live",
            },
            {
                "timestamp": "2026-06-02T08:45:00+00:00",
                "client_id": "alice",
                "model": "coder",
                "latency_ms": 200,
                "olla_endpoint": "msm1-omlx-live",
            },
            {
                "timestamp": "2026-06-02T09:00:00+00:00",
                "client_id": "bob",
                "model": "agent",
                "latency_ms": 150,
                "olla_endpoint": "msm2-omlx-live",
            },
            "not json",
        ],
    )

    node_metrics = tmp_path / "tf-node-metrics.jsonl"
    node_metrics.write_text(
        "\n".join(
            [
                json.dumps({"timestamp": "2026-06-02T08:00:00+00:00", "node_id": "msm1", "hot_loaded_count": 2}),
                json.dumps({"timestamp": "2026-06-02T08:05:00+00:00", "node_id": "msm1", "hot_loaded_count": 1}),
            ]
        )
        + "\n"
    )

    summary = summarize_daily_usage(access_log, period="2026-06-02", node_metrics_path=node_metrics)

    assert summary.requests_total == 3
    assert summary.invalid_lines == 1
    assert summary.requests_by_user == {"alice": 2, "bob": 1}
    assert summary.consumed_ms_by_user == {"alice": 300, "bob": 150}
    assert summary.requests_by_user_model == {"alice": {"coder": 2}, "bob": {"agent": 1}}
    assert summary.requests_by_node == {"msm1": 2, "msm2": 1}
    assert summary.requests_by_model == {"agent": 1, "coder": 2}
    assert summary.requests_by_hour["08"] == {
        "requests": 2,
        "consumed_ms": 300,
        "by_model": {"coder": 2},
        "by_user": {"alice": 2},
    }
    assert summary.requests_by_hour["09"] == {
        "requests": 1,
        "consumed_ms": 150,
        "by_model": {"agent": 1},
        "by_user": {"bob": 1},
    }
    assert len(summary.requests_by_hour) == 24
    assert summary.requests_by_hour["04"] == {"requests": 0, "consumed_ms": 0, "by_model": {}, "by_user": {}}
    assert len(summary.requests_by_node_hour["msm1"]) == 24
    assert summary.requests_by_node_hour["msm1"]["04"] == 0


def test_extract_hot_loaded_models_orders_by_last_access() -> None:
    model_statuses = {
        "cold": {"loaded": False, "last_access": 200.0},
        "warm": {"loaded": True, "last_access": 100.0},
        "hot": {"loaded": True, "last_access": 300.0},
    }

    assert extract_hot_loaded_models(model_statuses) == ["hot", "warm"]


def test_summarize_daily_usage_excludes_tool_models_from_model_metrics(tmp_path: Path) -> None:
    access_log = _access_log(
        tmp_path,
        [
            {
                "timestamp": "2026-06-02T08:15:00+00:00",
                "client_id": "alice",
                "model": "MarkItDown",
                "latency_ms": 100,
                "olla_endpoint": "msm1-omlx-live",
            },
            {
                "timestamp": "2026-06-02T08:16:00+00:00",
                "client_id": "alice",
                "model": "coder",
                "latency_ms": 120,
                "olla_endpoint": "msm1-omlx-live",
            },
        ],
    )

    node_metrics = tmp_path / "tf-node-metrics.jsonl"
    node_metrics.write_text(
        json.dumps(
            {
                "timestamp": "2026-06-02T08:17:00+00:00",
                "node_id": "msm1",
                "hot_loaded_models": ["coder", "MarkItDown"],
                "hot_loaded_count": 2,
            }
        )
        + "\n"
    )

    summary = summarize_daily_usage(access_log, period="2026-06-02", node_metrics_path=node_metrics)

    assert summary.requests_total == 2
    assert summary.requests_by_model == {"coder": 1}
    assert summary.consumed_ms_by_model == {"coder": 120}
    assert summary.requests_by_user_model == {"alice": {"coder": 1}}
    assert summary.requests_by_hour["08"]["by_model"] == {"coder": 1}
    assert summary.node_hot_loaded_models == {"msm1": ["coder"]}
    assert summary.node_hot_loaded_count == {"msm1": 1}


def test_summarize_daily_usage_include_tool_models_when_exclusion_is_empty(tmp_path: Path) -> None:
    access_log = _access_log(
        tmp_path,
        [
            {
                "timestamp": "2026-06-02T08:15:00+00:00",
                "client_id": "alice",
                "model": "MarkItDown",
                "latency_ms": 100,
                "olla_endpoint": "msm1-omlx-live",
            },
        ],
    )

    summary = summarize_daily_usage(access_log, period="2026-06-02", excluded_models=[])

    assert summary.requests_by_model == {"MarkItDown": 1}
    assert summary.consumed_ms_by_model == {"MarkItDown": 100}
    assert summary.requests_by_user_model == {"alice": {"MarkItDown": 1}}


def test_summarize_daily_usage_excludes_unauthenticated_when_configured(tmp_path: Path) -> None:
    access_log = _access_log(
        tmp_path,
        [
            {
                "timestamp": "2026-06-02T08:15:00+00:00",
                "client_id": "unauthenticated",
                "model": "agent",
                "latency_ms": 100,
                "olla_endpoint": "msm1-omlx-live",
            },
            {
                "timestamp": "2026-06-02T08:16:00+00:00",
                "client_id": "alice",
                "model": "coder",
                "latency_ms": 120,
                "olla_endpoint": "msm1-omlx-live",
            },
        ],
    )

    summary = summarize_daily_usage(access_log, period="2026-06-02", exclude_unauthenticated=True)

    assert summary.requests_total == 1
    assert summary.requests_by_user == {"alice": 1}
    assert summary.consumed_ms_total == 120


def test_percentile_and_peak_concurrency_helpers() -> None:
    assert nearest_rank_percentile([], 95) == 0
    assert nearest_rank_percentile([10, 20, 30, 40], 50) == 20
    assert nearest_rank_percentile([10, 20, 30, 40], 95) == 40

    start = datetime(2026, 6, 2, 8, 0, tzinfo=UTC)
    intervals = [
        (start, start + timedelta(seconds=30)),
        (start + timedelta(seconds=10), start + timedelta(seconds=40)),
        (start + timedelta(seconds=35), start + timedelta(seconds=50)),
    ]
    assert peak_concurrency(intervals) == 2
    assert peak_concurrency([]) == 0


def test_resolve_usage_period_and_select_usage_events(tmp_path: Path) -> None:
    access_log = _access_log(
        tmp_path,
        [
            {"timestamp": "2026-06-02T08:00:00+00:00", "client_id": "alice", "latency_ms": 10},
            {"timestamp": "2026-06-03T09:00:00+00:00", "client_id": "bob", "latency_ms": 20},
        ],
    )

    assert resolve_usage_period("all") == "all"
    assert resolve_usage_period("2026-06-02") == "2026-06-02"
    with pytest.raises(ValueError):
        resolve_usage_period("02.06.2026")

    selected = select_usage_events(access_log, period="2026-06-02")
    assert [record["client_id"] for record in selected] == ["alice"]
    assert len(select_usage_events(access_log, period="all")) == 2


def test_summarize_daily_usage_accepts_float_sizes_and_clears_unloaded_nodes(tmp_path: Path) -> None:
    access_log = tmp_path / "tf-edge-access.jsonl"
    access_log.write_text("")
    node_metrics = tmp_path / "tf-node-metrics.jsonl"
    base = {"health_ok": True, "models_ok": True, "status_ok": True, "errors": []}
    node_metrics.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        **base,
                        "timestamp": "2026-06-02T08:00:00+00:00",
                        "node_id": "msm1",
                        "hot_loaded_models": ["agent"],
                        "hot_loaded_count": 1,
                        # oMLX may report the footprint as a float.
                        "loaded_models": [{"id": "agent", "actual_size": 1073741824.9, "idle_seconds": 5}],
                    }
                ),
                json.dumps(
                    {
                        **base,
                        "timestamp": "2026-06-02T08:00:00+00:00",
                        "node_id": "msm2",
                        "hot_loaded_models": ["agent"],
                        "hot_loaded_count": 1,
                        "loaded_models": [{"id": "agent", "actual_size": 2048, "idle_seconds": 1}],
                    }
                ),
                json.dumps(
                    {
                        **base,
                        "timestamp": "2026-06-02T09:00:00+00:00",
                        "node_id": "msm2",
                        "hot_loaded_models": [],
                        "hot_loaded_count": 0,
                        "loaded_models": [],
                    }
                ),
            ]
        )
        + "\n"
    )

    summary = summarize_daily_usage(access_log, period="2026-06-02", node_metrics_path=node_metrics)

    assert summary.node_model_memory["msm1"]["agent"]["actual_size"] == 1073741824
    # idle_seconds is reported here, so it must survive aggregation.
    assert summary.node_model_memory["msm1"]["agent"]["idle_seconds"] == 5
    assert summary.node_model_memory_sampled_at["msm1"] == "2026-06-02T08:00:00+00:00"
    # The later msm2 sample has nothing loaded, so its footprint must not survive.
    assert "msm2" not in summary.node_model_memory


def test_summarize_daily_usage_does_not_invent_idle_time(tmp_path: Path) -> None:
    access_log = tmp_path / "tf-edge-access.jsonl"
    access_log.write_text("")
    node_metrics = tmp_path / "tf-node-metrics.jsonl"
    node_metrics.write_text(
        json.dumps(
            {
                "timestamp": "2026-06-02T08:00:00+00:00",
                "node_id": "msm1",
                "health_ok": True,
                "models_ok": True,
                "status_ok": True,
                "hot_loaded_models": ["agent"],
                "hot_loaded_count": 1,
                "loaded_models": [{"id": "agent", "actual_size": 2048}],
                "errors": [],
            }
        )
        + "\n"
    )

    summary = summarize_daily_usage(access_log, period="2026-06-02", node_metrics_path=node_metrics)

    # The node reported no idle time, so the aggregate must not claim 0 seconds.
    assert summary.node_model_memory["msm1"]["agent"] == {"actual_size": 2048}


def test_summarize_daily_usage_keeps_memory_when_the_node_probe_failed(tmp_path: Path) -> None:
    access_log = tmp_path / "tf-edge-access.jsonl"
    access_log.write_text("")
    node_metrics = tmp_path / "tf-node-metrics.jsonl"
    good = {
        "timestamp": "2026-06-02T08:00:00+00:00",
        "node_id": "msm1",
        "health_ok": True,
        "models_ok": True,
        "status_ok": True,
        "hot_loaded_models": ["agent"],
        "hot_loaded_count": 1,
        "active_requests": 1,
        "waiting_requests": 2,
        "loaded_models": [{"id": "agent", "actual_size": 2048, "idle_seconds": 7}],
        "errors": [],
    }
    failed = {
        **good,
        "timestamp": "2026-06-02T09:00:00+00:00",
        "health_ok": False,
        "models_ok": False,
        "status_ok": False,
        "hot_loaded_models": [],
        "hot_loaded_count": 0,
        "active_requests": None,
        "waiting_requests": None,
        "loaded_models": [],
        "errors": ["GET /health failed"],
    }
    # A node that answers but only reports active requests.
    no_queue = {
        **good,
        "timestamp": "2026-06-02T09:00:00+00:00",
        "node_id": "msm2",
        "waiting_requests": None,
        "active_requests": 3,
        "loaded_models": [],
        "hot_loaded_models": [],
        "hot_loaded_count": 0,
    }
    node_metrics.write_text("\n".join(json.dumps(item) for item in (good, failed, no_queue)) + "\n")

    summary = summarize_daily_usage(access_log, period="2026-06-02", node_metrics_path=node_metrics)

    # A transient probe failure reports no models; it must not erase a real footprint.
    assert summary.node_model_memory["msm1"]["agent"]["actual_size"] == 2048
    assert summary.node_model_memory_sampled_at["msm1"] == "2026-06-02T08:00:00+00:00"
    # The failed probe contributes no load sample for that node.
    assert "msm1" not in summary.node_load_by_hour["09"]
    assert summary.node_load_by_hour["08"]["msm1"]["waiting_max"] == 2
    # A node that never reports a queue must read as unknown, not as an empty queue.
    assert summary.node_load_by_hour["09"]["msm2"]["active_max"] == 3
    assert summary.node_load_by_hour["09"]["msm2"]["waiting_max"] is None


def test_summarize_daily_usage_filters_by_client_id(tmp_path: Path) -> None:
    access_log = _access_log(
        tmp_path,
        [
            {"timestamp": "2026-06-02T08:00:00+00:00", "client_id": "gnezim", "model": "agent", "latency_ms": 1000},
            {"timestamp": "2026-06-02T08:10:00+00:00", "client_id": "hermes", "model": "agent", "latency_ms": 9000},
            {"timestamp": "2026-06-02T08:20:00+00:00", "client_id": "dirge", "model": "coder", "latency_ms": 3000},
        ],
    )

    everyone = summarize_daily_usage(access_log, period="2026-06-02")
    only_hermes = summarize_daily_usage(access_log, period="2026-06-02", client_ids=["hermes"])

    assert everyone.available_users == ["dirge", "gnezim", "hermes"]
    assert everyone.selected_users == []
    assert everyone.requests_total == 3

    # The filter narrows the numbers but never hides who else exists in the period.
    assert only_hermes.selected_users == ["hermes"]
    assert only_hermes.available_users == ["dirge", "gnezim", "hermes"]
    assert only_hermes.requests_total == 1
    assert only_hermes.consumed_ms_total == 9000
    assert only_hermes.latency_ms_by_hour["08"] == {"count": 1, "p50": 9000, "p95": 9000, "max": 9000}
    assert only_hermes.requests_by_user == {"hermes": 1}


def test_summarize_daily_usage_counts_status_codes_and_failures(tmp_path: Path) -> None:
    access_log = tmp_path / "tf-edge-access.jsonl"
    access_log.write_text(
        "\n".join(
            json.dumps(item)
            for item in (
                {"timestamp": "2026-11-27T16:56:06+04:00", "client_id": "shag", "model": "agent",
                 "latency_ms": 60, "olla_endpoint": "", "status_code": 502},
                {"timestamp": "2026-11-27T16:57:10+04:00", "client_id": "gnezim", "model": "coder",
                 "latency_ms": 30, "olla_endpoint": "msm2-omlx-live", "status_code": 502},
                {"timestamp": "2026-11-27T17:00:00+04:00", "client_id": "alice", "model": "coder",
                 "latency_ms": 100, "olla_endpoint": "msm1-omlx-live", "status_code": 200},
                {"timestamp": "2026-11-27T17:01:00+04:00", "client_id": "unauthenticated", "model": "",
                 "latency_ms": 5, "olla_endpoint": "", "status_code": 401},
            )
        )
        + "\n"
    )

    summary = summarize_daily_usage(access_log, period="2026-11-27")

    assert summary.requests_total == 4
    assert summary.requests_by_status == {"200": 1, "401": 1, "502": 2}
    assert summary.failures_total == 3
    # Every response lands in the histogram, including rows without a status code.
    assert sum(summary.requests_by_status.values()) == summary.requests_total


def test_summarize_daily_usage_reads_latency_the_way_it_reads_status(tmp_path: Path) -> None:
    """A re-exported 10.5 ms is 10 ms; a JSON `true` is not a latency and costs the whole row."""
    access_log = tmp_path / "tf-edge-access.jsonl"
    access_log.write_text(
        "\n".join(
            json.dumps(item)
            for item in (
                {"timestamp": "2026-11-27T16:56:06+04:00", "client_id": "a", "model": "agent",
                 "latency_ms": 10.5, "status_code": 200},
                {"timestamp": "2026-11-27T16:57:06+04:00", "client_id": "a", "model": "agent",
                 "latency_ms": True, "status_code": 200},
            )
        )
        + "\n"
    )

    summary = summarize_daily_usage(access_log, period="2026-11-27")

    assert summary.requests_total == 1
    assert summary.invalid_lines == 1
    assert summary.consumed_ms_total == 10


def test_summarize_daily_usage_buckets_a_status_it_cannot_read_as_unknown(tmp_path: Path) -> None:
    access_log = tmp_path / "tf-edge-access.jsonl"
    access_log.write_text(
        "\n".join(
            json.dumps(item)
            for item in (
                {"timestamp": "2026-11-27T16:56:06+04:00", "client_id": "a", "model": "agent",
                 "latency_ms": 10, "status_code": True},
                {"timestamp": "2026-11-27T16:57:06+04:00", "client_id": "a", "model": "agent",
                 "latency_ms": 10, "status_code": 200},
                {"timestamp": "2026-11-27T16:58:06+04:00", "client_id": "a", "model": "agent",
                 "latency_ms": 10, "error_kind": "stream_aborted"},
            )
        )
        + "\n"
    )

    summary = summarize_daily_usage(access_log, period="2026-11-27")

    assert summary.requests_total == 3
    assert summary.requests_by_status == {"200": 1, "unknown": 2}
    # A cluster failure with no readable status is still a failure, unlike in `usage check`.
    assert summary.failures_total == 1


def test_summarize_daily_usage_reconciles_breakdowns_with_residual_buckets(tmp_path: Path) -> None:
    access_log = tmp_path / "tf-edge-access.jsonl"
    access_log.write_text(
        "\n".join(
            json.dumps(item)
            for item in (
                # No endpoint attribution: counted, but nothing to attribute it to.
                {"timestamp": "2026-06-02T08:00:00+00:00", "client_id": "alice", "model": "coder",
                 "latency_ms": 100, "olla_endpoint": "", "status_code": 200},
                # Model listing: a real request with no model name.
                {"timestamp": "2026-06-02T08:10:00+00:00", "client_id": "alice", "model": "",
                 "latency_ms": 100, "olla_endpoint": "msm1-omlx-live", "status_code": 200},
                # Rejected key: a pseudo-identity, not a client.
                {"timestamp": "2026-06-02T08:20:00+00:00", "client_id": "unauthenticated", "model": "",
                 "latency_ms": 100, "olla_endpoint": "", "status_code": 401},
            )
        )
        + "\n"
    )

    summary = summarize_daily_usage(access_log, period="2026-06-02")

    assert summary.requests_total == 3
    assert summary.requests_by_node == {"msm1": 1, "unknown": 2}
    assert summary.requests_by_model == {"coder": 1, "unknown": 2}
    assert summary.requests_unauthenticated == 1
    assert sum(summary.requests_by_node.values()) == summary.requests_total
    assert sum(summary.requests_by_model.values()) == summary.requests_total
    assert sum(summary.requests_by_user.values()) == summary.requests_total
    assert sum(int(bucket["requests"]) for bucket in summary.requests_by_hour.values()) == 3
    assert sum(sum(row.values()) for row in summary.requests_by_node_hour.values()) == summary.requests_total


def test_summarize_daily_usage_zero_fills_an_idle_day(tmp_path: Path) -> None:
    access_log = tmp_path / "tf-edge-access.jsonl"
    access_log.write_text(
        json.dumps(
            {"timestamp": "2026-06-03T08:00:00+00:00", "client_id": "alice", "model": "coder",
             "latency_ms": 100, "olla_endpoint": "msm1-omlx-live", "status_code": 200}
        )
        + "\n"
    )

    summary = summarize_daily_usage(access_log, period="2026-06-02")

    assert summary.requests_total == 0
    assert set(summary.requests_by_hour) == {f"{hour:02d}" for hour in range(24)}
    assert all(
        bucket == {"requests": 0, "consumed_ms": 0, "by_model": {}, "by_user": {}}
        for bucket in summary.requests_by_hour.values()
    )
    assert summary.latency_ms_by_hour == {}
    assert summary.requests_by_node_hour == {}
    assert summary.coverage_first_record_at is None


def test_summarize_daily_usage_flags_a_truncated_oldest_day(tmp_path: Path) -> None:
    access_log = tmp_path / "tf-edge-access.jsonl"
    access_log.write_text(
        "\n".join(
            json.dumps(item)
            for item in (
                # Retention cut the file at 04:00 local on the oldest day it kept.
                {"timestamp": "2026-11-26T04:00:12+04:00", "client_id": "alice", "model": "coder",
                 "latency_ms": 100, "olla_endpoint": "msm1-omlx-live", "status_code": 200},
                {"timestamp": "2026-11-26T23:59:00+04:00", "client_id": "alice", "model": "coder",
                 "latency_ms": 100, "olla_endpoint": "msm1-omlx-live", "status_code": 200},
                {"timestamp": "2026-11-27T00:00:00+04:00", "client_id": "alice", "model": "coder",
                 "latency_ms": 100, "olla_endpoint": "msm1-omlx-live", "status_code": 200},
            )
        )
        + "\n"
    )

    truncated = summarize_daily_usage(access_log, period="2026-11-26")
    complete = summarize_daily_usage(access_log, period="2026-11-27")
    everything = summarize_daily_usage(access_log, period="all")

    assert truncated.partial is True
    assert truncated.coverage_first_record_at == "2026-11-26T04:00:12+04:00"
    assert truncated.coverage_last_record_at == "2026-11-26T23:59:00+04:00"
    # A later day is not the oldest in the file, so retention cannot have cut its start.
    assert complete.partial is False
    assert complete.coverage_first_record_at == "2026-11-27T00:00:00+04:00"
    # "all" merges days, so there is no oldest-day boundary to warn about.
    assert everything.partial is False
    assert everything.coverage_first_record_at == "2026-11-26T04:00:12+04:00"


def test_summary_excludes_configured_models_from_the_model_breakdown_only(tmp_path: Path) -> None:
    """A configured exclusion disappears from by_model but never from requests.total."""
    access_log = tmp_path / "access.jsonl"
    records = [
        {"timestamp": "2026-06-02T10:00:00+00:00", "client_id": "alice", "model": "markitdown", "latency_ms": 5,
         "olla_endpoint": "msm1-omlx-live", "status_code": 200},
        {"timestamp": "2026-06-02T10:01:00+00:00", "client_id": "alice", "model": "memory", "latency_ms": 5,
         "olla_endpoint": "msm1-omlx-live", "status_code": 200},
    ]
    access_log.write_text("".join(json.dumps(record) + "\n" for record in records))

    summary = summarize_daily_usage(access_log, period="2026-06-02", excluded_models=["MarkItDown"])

    assert summary.requests_total == 2
    assert summary.requests_by_model == {"memory": 1}
    assert summary.consumed_ms_by_model == {"memory": 5}
    assert summary.requests_by_node == {"msm1": 2}


def test_summary_counts_a_record_without_a_timestamp_in_the_unknown_hour(tmp_path: Path) -> None:
    """The hour breakdowns reconcile even for a row whose timestamp cannot be parsed."""
    access_log = tmp_path / "access.jsonl"
    records = [
        {"timestamp": "2026-06-02T10:00:00+00:00", "client_id": "alice", "model": "memory", "latency_ms": 5,
         "olla_endpoint": "msm1-omlx-live", "status_code": 200},
        {"timestamp": "not-a-timestamp", "client_id": "alice", "model": "memory", "latency_ms": 5,
         "olla_endpoint": "msm1-omlx-live", "status_code": 200},
    ]
    access_log.write_text("".join(json.dumps(record) + "\n" for record in records))

    summary = summarize_daily_usage(access_log, period="all", excluded_models=[])

    assert summary.requests_total == 2
    assert sum(bucket["requests"] for bucket in summary.requests_by_hour.values()) == 2
    assert "unknown" in summary.requests_by_hour
    assert sum(sum(node.values()) for node in summary.requests_by_node_hour.values()) == 2
    assert summary.requests_by_node_hour["msm1"]["unknown"] == 1




def test_summary_flags_a_period_older_than_the_retained_log(tmp_path: Path) -> None:
    """A day entirely outside retention is missing, not a quiet day with zero traffic."""
    access_log = tmp_path / "access.jsonl"
    access_log.write_text(
        json.dumps({"timestamp": "2026-06-02T00:00:10+00:00", "client_id": "alice", "model": "memory",
                    "latency_ms": 5, "olla_endpoint": "msm1-omlx-live", "status_code": 200}) + "\n"
    )

    stale = summarize_daily_usage(access_log, period="2026-05-01", excluded_models=[])
    present = summarize_daily_usage(access_log, period="2026-06-02", excluded_models=[])

    assert stale.requests_total == 0
    assert stale.partial is True
    assert stale.coverage_first_record_at is None
    assert present.partial is False


def test_summary_counts_a_stream_abort_but_not_a_client_abort(tmp_path: Path) -> None:
    """A stream that died is a cluster failure; a client that hung up is not."""
    access_log = tmp_path / "access.jsonl"
    records = [
        {"timestamp": "2026-06-02T10:00:00+00:00", "client_id": "alice", "model": "memory", "latency_ms": 5,
         "olla_endpoint": "msm1-omlx-live", "status_code": 200, "error_kind": ""},
        {"timestamp": "2026-06-02T10:01:00+00:00", "client_id": "alice", "model": "memory", "latency_ms": 5,
         "olla_endpoint": "msm1-omlx-live", "status_code": 200, "error_kind": "stream_aborted"},
        {"timestamp": "2026-06-02T10:02:00+00:00", "client_id": "alice", "model": "memory", "latency_ms": 5,
         "olla_endpoint": "msm1-omlx-live", "status_code": 502},
        {"timestamp": "2026-06-02T10:03:00+00:00", "client_id": "alice", "model": "memory", "latency_ms": 5,
         "olla_endpoint": "msm1-omlx-live", "status_code": 200, "error_kind": "client_aborted"},
    ]
    access_log.write_text("".join(json.dumps(record) + "\n" for record in records))

    summary = summarize_daily_usage(access_log, period="2026-06-02", excluded_models=[])

    assert summary.requests_total == 4
    assert summary.requests_by_status == {"200": 3, "502": 1}
    assert summary.failures_total == 2


def test_summary_counts_unauthenticated_rows_the_filter_excludes(tmp_path: Path) -> None:
    """A scanner run must stay visible even when the config drops those rows from the breakdowns."""
    access_log = tmp_path / "access.jsonl"
    records = [
        {"timestamp": "2026-06-02T10:00:00+00:00", "client_id": "unauthenticated", "model": "", "latency_ms": 1,
         "olla_endpoint": "", "status_code": 401},
        {"timestamp": "2026-06-02T10:01:00+00:00", "client_id": "alice", "model": "memory", "latency_ms": 5,
         "olla_endpoint": "msm1-omlx-live", "status_code": 200},
    ]
    access_log.write_text("".join(json.dumps(record) + "\n" for record in records))

    kept = summarize_daily_usage(access_log, period="2026-06-02", excluded_models=[],
                                 exclude_unauthenticated=True)

    assert kept.requests_total == 1
    assert kept.requests_unauthenticated == 1


def test_summary_marks_an_undated_log_as_partial_for_a_dated_period(tmp_path: Path) -> None:
    """An empty log covers no period; reporting `partial: false` would read as a quiet day."""
    access_log = tmp_path / "access.jsonl"
    access_log.write_text("")
    period = (datetime.now(UTC) - timedelta(days=2)).date().isoformat()

    summary = summarize_daily_usage(access_log, period=period, excluded_models=[])

    assert summary.requests_total == 0
    assert summary.partial is True


def test_peak_concurrency_counts_a_zero_latency_request() -> None:
    """A request that starts and ends at the same instant still overlaps itself."""
    moment = datetime(2026, 6, 2, 10, tzinfo=UTC)

    assert peak_concurrency([(moment, moment)]) == 1
    assert peak_concurrency([(moment, moment), (moment, moment)]) == 2


def test_summarize_daily_usage_counts_a_cold_cache_on_the_first_session_turn(tmp_path: Path) -> None:
    access_log = _access_log(
        tmp_path,
        [
            # No session id: least-connections can send each turn to another node.
            _turn("2026-06-02T08:00:00+00:00", endpoint="msm1-omlx-live", session="", latency_ms=5000),
            # First turn of a session pays the prefill.
            _turn("2026-06-02T08:01:00+00:00", endpoint="msm1-omlx-live", latency_ms=60000),
            # Same session, same node: the turn reuses the node's prefix.
            _turn("2026-06-02T08:06:00+00:00", endpoint="msm1-omlx-live", latency_ms=8000),
            # A second session starts in another hour.
            _turn("2026-06-02T09:00:00+00:00", endpoint="msm1-omlx-live", session="s2", latency_ms=7000),
        ],
    )

    summary = summarize_daily_usage(access_log, period="2026-06-02")
    payload = summary.to_json_dict()

    assert payload["cache"]["ttl_seconds"] == DEFAULT_STICKY_IDLE_TTL_SECONDS
    assert payload["cache"]["total"] == {"cold": 3, "warm": 1, "cold_share": 0.75}
    # Why the cold turns are cold, so a tuning decision has evidence and not a share.
    assert payload["cache"]["cold_reasons"] == {"no_session_id": 1, "first_turn": 2}
    assert payload["cache"]["by_hour"] == {
        "08": {"cold": 2, "warm": 1, "cold_share": 0.6667},
        "09": {"cold": 1, "warm": 0, "cold_share": 1.0},
    }
    assert payload["cache"]["by_client"] == {"alice": {"cold": 3, "warm": 1, "cold_share": 0.75}}
    # The point of the metric: cold turns are read against their own tail, not the overall one.
    assert payload["cache"]["latency"]["total"] == {
        "cold": {"count": 3, "p50": 7000, "p95": 60000},
        "warm": {"count": 1, "p50": 8000, "p95": 8000},
    }
    assert payload["cache"]["latency"]["hour"]["08"] == {
        "cold": {"count": 2, "p50": 5000, "p95": 60000},
        "warm": {"count": 1, "p50": 8000, "p95": 8000},
    }


def _turn(
    timestamp: str,
    *,
    endpoint: str | None,
    session: str = "s1",
    latency_ms: int = 2000,
    client: str = "alice",
    status: int | None = None,
) -> dict[str, object]:
    record: dict[str, object] = {
        "timestamp": timestamp,
        "client_id": client,
        "sticky_id": session,
        "latency_ms": latency_ms,
        # An inference turn names a model; a catalogue listing does not.
        "model": "agent",
    }
    if endpoint is not None:
        record["olla_endpoint"] = endpoint
    if status is not None:
        record["status_code"] = status
    return record


def test_summarize_daily_usage_marks_a_turn_on_another_node_cold(tmp_path: Path) -> None:
    access_log = _access_log(
        tmp_path,
        [
            _turn("2026-06-02T08:00:00+00:00", endpoint="msm1-omlx-live"),
            _turn("2026-06-02T08:00:05+00:00", endpoint="msm1-omlx-live"),
            # Affinity lost: the next turn landed on another node, so its prefix is not there.
            _turn("2026-06-02T08:00:10+00:00", endpoint="msm3-omlx-live"),
            _turn("2026-06-02T08:00:15+00:00", endpoint="msm3-omlx-live"),
        ],
    )

    summary = summarize_daily_usage(access_log, period="2026-06-02")
    payload = summary.to_json_dict()

    assert payload["cache"]["total"] == {"cold": 2, "warm": 2, "cold_share": 0.5}
    assert payload["cache"]["cold_reasons"] == {"first_turn": 1, "node_changed": 1}


def test_summarize_daily_usage_keeps_a_paused_turn_warm_when_the_node_did_not_change(tmp_path: Path) -> None:
    ttl = DEFAULT_STICKY_IDLE_TTL_SECONDS
    base = datetime(2026, 6, 2, 8, 0, 0, tzinfo=UTC)
    access_log = _access_log(
        tmp_path,
        [
            # A pause longer than the configured window no longer decides the split on its own: the
            # node attribution says this turn really did land where the prefix was.
            _turn((base).isoformat(), endpoint="msm2-omlx-live"),
            _turn((base + timedelta(seconds=ttl + 60)).isoformat(), endpoint="msm2-omlx-live"),
        ],
    )

    summary = summarize_daily_usage(access_log, period="all")

    assert summary.cache_total.to_json_dict() == {"cold": 1, "warm": 1, "cold_share": 0.5}
    assert summary.cache_cold_reasons == {"first_turn": 1}


def test_summarize_daily_usage_counts_an_unattributed_node_cold(tmp_path: Path) -> None:
    access_log = _access_log(
        tmp_path,
        [
            _turn("2026-06-02T08:00:00+00:00", endpoint="msm1-omlx-live"),
            # A refusal never reached a node, so the edge recorded no attribution: reuse is unproven.
            _turn("2026-06-02T08:00:05+00:00", endpoint=None),
            # The next turn returns to the node of the last attributed turn.
            _turn("2026-06-02T08:00:10+00:00", endpoint="msm1-omlx-live"),
        ],
    )

    summary = summarize_daily_usage(access_log, period="2026-06-02")

    assert summary.cache_total.to_json_dict() == {"cold": 2, "warm": 1, "cold_share": 0.6667}
    assert summary.cache_cold_reasons == {"first_turn": 1, "unknown_node": 1}


def test_summarize_daily_usage_opens_an_unattributed_session_once(tmp_path: Path) -> None:
    access_log = _access_log(
        tmp_path,
        [
            # The session opens on a turn the edge could not attribute; it is still the opening turn.
            _turn("2026-06-02T08:00:00+00:00", endpoint=None),
            # The session now has a history, but still nothing to compare.
            _turn("2026-06-02T08:00:05+00:00", endpoint=None),
            # First attributed turn: no node to compare against yet.
            _turn("2026-06-02T08:00:10+00:00", endpoint="msm2-omlx-live"),
            _turn("2026-06-02T08:00:15+00:00", endpoint="msm2-omlx-live"),
        ],
    )

    summary = summarize_daily_usage(access_log, period="2026-06-02")

    # `first_turn` counts sessions opened, not turns that happened to arrive before an attribution.
    assert summary.cache_cold_reasons == {"first_turn": 1, "unknown_node": 2}
    assert summary.cache_total.to_json_dict() == {"cold": 3, "warm": 1, "cold_share": 0.75}


def test_summarize_daily_usage_classifies_an_out_of_order_log_in_start_order(tmp_path: Path) -> None:
    access_log = _access_log(
        tmp_path,
        [
            _turn("2026-06-02T08:10:00+00:00", endpoint="msm1-omlx-live", latency_ms=1000),
            # An older line arriving later must not take the cold turn away from the real first request.
            _turn("2026-06-02T08:00:00+00:00", endpoint="msm1-omlx-live", latency_ms=1000),
            _turn("2026-06-02T08:11:00+00:00", endpoint="msm1-omlx-live", latency_ms=1000),
        ],
    )

    summary = summarize_daily_usage(access_log, period="2026-06-02")

    # In file order the 08:10 line would look first; in start order it follows the 08:00 turn.
    assert summary.cache_total.to_json_dict() == {"cold": 1, "warm": 2, "cold_share": 0.3333}
    assert summary.cache_by_hour["08"].to_json_dict() == {"cold": 1, "warm": 2, "cold_share": 0.3333}


def test_summarize_daily_usage_classifies_overlapping_requests_by_start(tmp_path: Path) -> None:
    access_log = _access_log(
        tmp_path,
        [
            # The edge logs at completion, so the 54 s cold prefill lands *after* its own follow-up.
            _turn("2026-06-02T08:00:02+00:00", endpoint="msm1-omlx-live", latency_ms=1000),
            _turn("2026-06-02T08:00:54+00:00", endpoint="msm1-omlx-live", latency_ms=54000),
        ],
    )

    summary = summarize_daily_usage(access_log, period="2026-06-02")

    # Classified in start order: the prefill is the session's cold turn, the answer is warm.
    assert summary.cache_total.to_json_dict() == {"cold": 1, "warm": 1, "cold_share": 0.5}
    assert summary.cache_latency_total.cold["p50"] == 54000
    assert summary.cache_latency_total.warm["p50"] == 1000


def test_summarize_daily_usage_leaves_a_record_without_a_start_outside_the_split(tmp_path: Path) -> None:
    access_log = _access_log(
        tmp_path,
        [
            # Only reachable with period=all: a day period drops the record earlier.
            {"timestamp": "not-a-timestamp", "client_id": "alice", "sticky_id": "s1", "latency_ms": 100},
            # A session-less turn with the same handicap is outside the split too.
            {"timestamp": "not-a-timestamp", "client_id": "alice", "sticky_id": "", "latency_ms": 300},
            {
                "timestamp": "2026-06-02T08:00:00+00:00",
                "client_id": "alice",
                "sticky_id": "s1",
                "latency_ms": 200,
                "model": "agent",
            },
        ],
    )

    summary = summarize_daily_usage(access_log, period="all")

    # Rules that need a start time leave the unreadable turn counted but unclassified.
    assert summary.requests_total == 3
    assert summary.cache_total.to_json_dict() == {"cold": 1, "warm": 0, "cold_share": 1.0}
    assert "unknown" not in summary.cache_by_hour
    assert "unknown" not in summary.cache_latency_by_hour
    # Both unreadable turns still land in the plain latency aggregate.
    assert summary.latency_ms_by_hour["unknown"]["count"] == 2


def test_summarize_daily_usage_counts_cache_inside_the_client_filter(tmp_path: Path) -> None:
    access_log = _access_log(
        tmp_path,
        [
            _turn("2026-06-02T08:00:00+00:00", endpoint="msm1-omlx-live", latency_ms=1000),
            _turn("2026-06-02T08:01:00+00:00", endpoint="msm1-omlx-live", client="bob"),
            _turn("2026-06-02T08:02:00+00:00", endpoint="msm1-omlx-live", client="bob", latency_ms=3000),
        ],
    )

    everything = summarize_daily_usage(access_log, period="2026-06-02")
    only_bob = summarize_daily_usage(access_log, period="2026-06-02", client_ids=["bob"])

    assert everything.cache_total.to_json_dict() == {"cold": 1, "warm": 2, "cold_share": 0.3333}
    # The filter runs before counting, so bob's first kept turn is the cold one.
    assert only_bob.cache_total.to_json_dict() == {"cold": 1, "warm": 1, "cold_share": 0.5}
    assert only_bob.cache_by_client["bob"].to_json_dict() == {"cold": 1, "warm": 1, "cold_share": 0.5}
    assert only_bob.cache_by_hour["08"].to_json_dict() == {"cold": 1, "warm": 1, "cold_share": 0.5}


def test_summarize_daily_usage_cold_reasons_partition_the_cold_turns(tmp_path: Path) -> None:
    access_log = _access_log(
        tmp_path,
        [
            # One turn of every kind the report knows, so the partition is checked against all of them.
            _turn("2026-06-02T08:00:00+00:00", endpoint="msm1-omlx-live", session=""),  # no session id
            _turn("2026-06-02T08:01:00+00:00", endpoint="msm1-omlx-live"),  # first turn
            _turn("2026-06-02T08:02:00+00:00", endpoint="msm1-omlx-live"),  # warm
            _turn("2026-06-02T08:03:00+00:00", endpoint="msm3-omlx-live"),  # node changed
            _turn("2026-06-02T08:04:00+00:00", endpoint=None),  # unattributed
            _turn("2026-06-02T08:05:00+00:00", endpoint="msm3-omlx-live"),  # warm again
        ],
    )

    payload = summarize_daily_usage(access_log, period="2026-06-02").to_json_dict()
    cache = payload["cache"]
    reasons = cache["cold_reasons"]

    assert reasons == {"no_session_id": 1, "first_turn": 1, "node_changed": 1, "unknown_node": 1}
    # Published invariant: every cold turn carries exactly one reason, so the counts partition them.
    assert sum(reasons.values()) == cache["total"]["cold"] == 4
    assert cache["total"]["warm"] == 2


def test_summarize_daily_usage_shares_one_session_between_two_clients(tmp_path: Path) -> None:
    access_log = _access_log(
        tmp_path,
        [
            _turn("2026-06-02T08:00:00+00:00", endpoint="msm1-omlx-live", client="alice"),
            # Same session id from another caller: the history belongs to the session, not the client.
            _turn("2026-06-02T08:01:00+00:00", endpoint="msm1-omlx-live", client="bob"),
        ],
    )

    payload = summarize_daily_usage(access_log, period="2026-06-02").to_json_dict()

    assert payload["cache"]["total"] == {"cold": 1, "warm": 1, "cold_share": 0.5}
    assert payload["cache"]["by_client"] == {
        "alice": {"cold": 1, "warm": 0, "cold_share": 1.0},
        "bob": {"cold": 0, "warm": 1, "cold_share": 0.0},
    }


def test_summarize_daily_usage_leaves_a_catalogue_listing_outside_the_split(tmp_path: Path) -> None:
    access_log = _access_log(
        tmp_path,
        [
            # The edge answers a catalogue listing itself: no model, no node, nothing to cache.
            {
                "timestamp": "2026-06-02T08:00:00+00:00",
                "client_id": "alice",
                "sticky_id": "s1",
                "latency_ms": 3,
                "model": "",
                "olla_endpoint": "",
            },
            _turn("2026-06-02T08:00:01+00:00", endpoint="msm1-omlx-live"),
            _turn("2026-06-02T08:01:00+00:00", endpoint="msm1-omlx-live"),
        ],
    )

    summary = summarize_daily_usage(access_log, period="2026-06-02")

    # Counted as a request, never as a cache turn, and it does not open the session either.
    assert summary.requests_total == 3
    assert summary.cache_total.to_json_dict() == {"cold": 1, "warm": 1, "cold_share": 0.5}
    assert summary.cache_cold_reasons == {"first_turn": 1}


def test_summarize_daily_usage_leaves_a_refused_request_outside_the_split(tmp_path: Path) -> None:
    access_log = _access_log(
        tmp_path,
        [
            # A mistyped alias: the request names a model, but the edge answers it and no node runs it.
            _turn("2026-06-02T08:00:00+00:00", endpoint=None, status=400),
            _turn("2026-06-02T08:00:05+00:00", endpoint="msm1-omlx-live"),
            _turn("2026-06-02T08:00:10+00:00", endpoint="msm1-omlx-live"),
        ],
    )

    summary = summarize_daily_usage(access_log, period="2026-06-02")

    # The refusal is a request, not a turn: it neither takes `first_turn` nor costs a second cold turn.
    assert summary.requests_total == 3
    assert summary.cache_total.to_json_dict() == {"cold": 1, "warm": 1, "cold_share": 0.5}
    assert summary.cache_cold_reasons == {"first_turn": 1}


def test_summarize_daily_usage_counts_a_failure_that_reached_a_node(tmp_path: Path) -> None:
    access_log = _access_log(
        tmp_path,
        [
            # A prefill-guard 507 comes back from the node with an endpoint: it paid for a prefill, so it
            # is a turn, unlike a failure the edge refused before routing.
            _turn("2026-06-02T08:00:00+00:00", endpoint="msm1-omlx-live", status=507),
            _turn("2026-06-02T08:00:05+00:00", endpoint="msm1-omlx-live"),
        ],
    )

    summary = summarize_daily_usage(access_log, period="2026-06-02")

    assert summary.cache_total.to_json_dict() == {"cold": 1, "warm": 1, "cold_share": 0.5}
    assert summary.cache_cold_reasons == {"first_turn": 1}

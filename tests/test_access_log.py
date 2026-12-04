"""The access record has one owner: what the edge writes is what the usage side reads."""

from __future__ import annotations

import json
import re
from pathlib import Path

from thunder_forge.cluster.access_log import (
    build_record,
    is_failure,
    node_id_from_endpoint,
    read_jsonl_records,
)


def test_written_record_reads_back_to_the_node_it_landed_on() -> None:
    record = build_record(
        request_id="req-1",
        client_id="client-a",
        sticky_id="session-123",
        path="/v1/chat/completions",
        model="qwen3-1.7b",
        status_code=200,
        latency_ms=42,
        olla_endpoint="infer-03-omlx-live",
    )

    payload = json.loads(record.to_json_line())

    assert node_id_from_endpoint(payload["olla_endpoint"]) == "infer-03"
    assert payload["sticky_id"] == "session-123"
    assert is_failure(payload) is False


def test_failure_covers_an_error_status_and_a_cluster_kind() -> None:
    def record(status_code: int, error_kind: str = "") -> dict[str, object]:
        return {"status_code": status_code, "error_kind": error_kind}

    assert is_failure(record(500)) is True
    assert is_failure(record(401)) is True
    assert is_failure(record(502, "stream_aborted")) is True
    assert is_failure(record(200, "stream_aborted")) is True
    assert is_failure(record(200, "edge_timeout")) is True
    # A client hanging up drops the kind only: on a 2xx answer it is no failure, on an error
    # response the status still counts it.
    assert is_failure(record(200, "client_aborted")) is False
    assert is_failure({"status_code": 200, "error_kind": None}) is False
    assert is_failure(record(502, "client_aborted")) is True
    assert is_failure(record(200)) is False
    assert is_failure({}) is False


def test_status_tolerance_is_the_one_the_report_already_had() -> None:
    """A history re-export can carry 500.0; a bool or a negative status is not a status."""
    assert is_failure({"status_code": 500.0}) is True
    # `json.loads` accepts bare NaN/Infinity, and `int()` raises on both.
    assert is_failure({"status_code": float("nan")}) is False
    assert is_failure({"status_code": float("inf")}) is False
    assert is_failure({"status_code": True}) is False
    assert is_failure({"status_code": -1}) is False
    assert is_failure({"status_code": "500"}) is False


def test_endpoint_without_a_lane_marker_speaks_for_itself() -> None:
    assert node_id_from_endpoint("msm1-omlx-live") == "msm1"
    assert node_id_from_endpoint(" msm1 ") == "msm1"
    assert node_id_from_endpoint("msm1 -omlx-live") == "msm1"
    assert node_id_from_endpoint("") == ""
    assert node_id_from_endpoint(None) == ""


def test_reader_counts_the_lines_that_are_not_a_record(tmp_path: Path) -> None:
    log_path = tmp_path / "tf-edge-access.jsonl"
    log_path.write_text('{"client_id": "client-a"}\n\nnot json\n[1, 2]\n')

    records, invalid_lines = read_jsonl_records(log_path)

    assert [record["client_id"] for record in records] == ["client-a"]
    assert invalid_lines == 2


def test_absent_log_reads_as_empty_rather_than_raising(tmp_path: Path) -> None:
    """The reader answers `([], 0)`; the CLI refuses a mistyped path before calling it."""
    assert read_jsonl_records(tmp_path / "absent.jsonl") == ([], 0)


def test_a_byte_that_is_not_utf8_costs_one_line(tmp_path: Path) -> None:
    log_path = tmp_path / "tf-edge-access.jsonl"
    log_path.write_bytes(b'{"client_id": "client-a"}\n\xff\xfe\n')

    records, invalid_lines = read_jsonl_records(log_path)

    assert len(records) == 1
    assert invalid_lines == 1



def test_the_duckdb_recipes_derive_the_node_like_the_code() -> None:
    """The recipes cannot import the rule, so a drift there is silent: `infer-03` rows vanish."""
    recipes = Path(__file__).resolve().parents[1] / "docs" / "operations" / "daily-usage-duckdb.sql"
    text = recipes.read_text()
    # One nesting level is enough here: every call wraps `trim(olla_endpoint)`.
    calls = re.findall(r"regexp_extract\((?:[^()]|\([^()]*\))*\)", text)

    assert calls, "no node derivation left in the recipes"
    for call in calls:
        # Every recipe must read the label the code's way: trimmed in, trimmed out.
        assert call.startswith("regexp_extract(trim(olla_endpoint), '^(.+?)-omlx-', 1)"), call
    for endpoint in ("infer-03-omlx-live", "msm1-omlx-live", "msm1 -omlx-live"):
        match = re.match("^(.+?)-omlx-", endpoint.strip())
        assert match is not None, endpoint
        # `trim(...)` outside the capture makes this the same string the code derives.
        assert match.group(1).strip() == node_id_from_endpoint(endpoint), endpoint
    # A label with no marker is its own node in the code and no node in the recipes, on purpose:
    # the per-node recipes leave that row out instead of inventing a node name.
    assert re.match("^(.+?)-omlx-", "msm1") is None

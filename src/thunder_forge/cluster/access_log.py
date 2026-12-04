"""The single owner of a TF edge access record.

The edge writes these records; `edge usage` and `usage report` read the same file back. The field
set, the JSONL reader, the failure rules and the endpoint-to-node label live here so a change cannot
make the writer, the per-client summary and the daily report disagree about one log.

The daily report still walks the mappings field by field; it reads the rules from here, not a copy.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

# Olla routes to a node through a `<node>-omlx-<lane>` endpoint label; the node id is the part before it.
# The DuckDB recipes derive the same node with regexp_extract(trim(olla_endpoint), '^(.+?)-omlx-');
# change one, change the other.
_NODE_LABEL_MARKER = "-omlx-"


@dataclass(frozen=True)
class UsageRecord:
    """Minimal JSONL accounting record.

    Deliberately excludes API keys and request/response bodies. Prompt content is
    private; MVP accounting only needs client/model/path/status/latency and the
    Olla endpoint attribution header when available.

    The failure fields separate what one `status_code` cannot: `stream` marks a request
    that reached the streaming path, `headers_sent` marks a failure that came after the
    response status and headers reached the client, and `error_kind` names the failure
    (`edge_timeout`, `edge_connect`, `upstream_error`, `stream_aborted`, `client_aborted`).
    """

    timestamp: str
    request_id: str
    client_id: str
    path: str
    model: str
    status_code: int
    latency_ms: int
    sticky_id: str = ""
    client_ip: str = ""
    olla_endpoint: str = ""
    stream: bool = False
    headers_sent: bool = False
    error_kind: str = ""

    def to_json_dict(self) -> dict[str, str | int | bool]:
        payload: dict[str, str | int | bool] = {
            "timestamp": self.timestamp,
            "client_id": self.client_id,
            "sticky_id": self.sticky_id,
            "olla_endpoint": self.olla_endpoint,
            "model": self.model,
            "latency_ms": self.latency_ms,
            "status_code": self.status_code,
            "client_ip": self.client_ip,
            "path": self.path,
            "request_id": self.request_id,
            "stream": self.stream,
            "headers_sent": self.headers_sent,
            "error_kind": self.error_kind
        }
        return payload

    def to_json_line(self) -> str:
        return json.dumps(self.to_json_dict(), separators=(",", ":"))


def build_record(
    *,
    request_id: str,
    client_id: str,
    path: str,
    model: str,
    status_code: int,
    latency_ms: int,
    client_ip: str = "",
    sticky_id: str = "",
    olla_endpoint: str = "",
    stream: bool = False,
    headers_sent: bool = False,
    error_kind: str = "",
    api_key: str = "",
) -> UsageRecord:
    """Build a secret-free access/accounting log record."""
    _ = api_key  # Accepted only so callers cannot accidentally include it in the record.
    return UsageRecord(
        timestamp=datetime.now().astimezone().isoformat(),
        request_id=request_id,
        client_id=client_id,
        sticky_id=sticky_id,
        client_ip=client_ip,
        path=path,
        model=model,
        status_code=status_code,
        latency_ms=latency_ms,
        olla_endpoint=olla_endpoint,
        stream=stream,
        headers_sent=headers_sent,
        error_kind=error_kind,
    )


def read_jsonl_records(path: Path) -> tuple[list[dict[str, object]], int]:
    """Read a JSONL log into mappings, counting the lines that are not an object."""
    records: list[dict[str, object]] = []
    invalid_lines = 0
    if not path.exists():
        return records, invalid_lines

    # A log copied off a host can be cut mid-character; a decode error must not exit as a breach.
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            invalid_lines += 1
            continue
        if not isinstance(payload, dict):
            invalid_lines += 1
            continue
        records.append(payload)
    return records, invalid_lines


def is_cluster_failure(record: Mapping[str, object]) -> bool:
    """True when the edge, not the client, failed the exchange.

    A failure that came after the headers keeps the status the edge classified (502 or 504) and is
    marked `stream_aborted` instead of the transport kind, so the status cannot say whether the
    exchange completed. `client_aborted` drops the kind only: a client that hung up on a 2xx answer is
    no failure, one that hung up on an error response is counted by that status.
    """
    error_kind = record.get("error_kind")
    return isinstance(error_kind, str) and error_kind not in ("", "client_aborted")


def is_failure(record: Mapping[str, object], *, status_floor: int = 400) -> bool:
    """True when a record is a failure on either side: an error status, or a cluster failure.

    This is the number `edge usage` and `usage report` publish. `status_floor` is the threshold
    `usage check` alerts on: it raises the floor to 500 unless a caller asks to count client errors,
    and a cluster failure is counted whatever the status.
    """
    status_code = as_non_negative_int(record.get("status_code"))
    return is_cluster_failure(record) or (status_code is not None and status_code >= status_floor)


def as_non_negative_int(raw: object) -> int | None:
    """Coerce a JSON field to a finite non-negative int, or None; a JSON bool is not a number."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if isinstance(raw, float) and not math.isfinite(raw):
        return None
    value = int(raw)
    return value if value >= 0 else None


def node_id_from_endpoint(raw: object) -> str:
    """Derive the TF node id from a routed Olla endpoint label, or '' when there is none."""
    if not isinstance(raw, str):
        return ""
    endpoint = raw.strip()
    if not endpoint:
        return ""
    if _NODE_LABEL_MARKER in endpoint:
        return endpoint.split(_NODE_LABEL_MARKER, 1)[0]
    return endpoint

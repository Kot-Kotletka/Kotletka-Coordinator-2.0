#!/usr/bin/env python3
from __future__ import annotations

import json
from pathlib import Path

from watchman_coordinator2_log import CoordinatorAuditLog, _new_identifier


def test_diagnostic_log_uses_bounded_local_identifiers(tmp_path: Path) -> None:
    first = _new_identifier()
    second = _new_identifier()
    assert first != second
    assert len(first) == 32
    assert int(first, 16) >= 0

    audit = CoordinatorAuditLog(
        app_version="test",
        firmware_abi=0x0001030F,
        directory=tmp_path,
        flush_seconds=0.01,
    )
    audit.event("test.record")
    audit.close(timeout=2.0)

    records = [
        json.loads(line)
        for path in tmp_path.glob("coordinator_*.jsonl")
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    startup = next(record for record in records if record["event"] == "session.start")
    process = startup["process"]
    assert process["python"]
    assert process["platform"].startswith("Windows-")
    assert process["machine"]
    assert any(record["event"] == "test.record" for record in records)
    assert records[-1]["event"] == "session.end"

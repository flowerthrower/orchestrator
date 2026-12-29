# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

"""Validate the study traces without installing the chemistry stack or the QDMI devices."""

import json
from importlib import import_module
from pathlib import Path

import pytest

STUDY = Path(__file__).parents[1] / "demos/qc-afqmc/study"


def test_trace_requires_histogram_data_and_matching_attempts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A size query or transfer from another worker cannot stand in for the missing record."""
    monkeypatch.syspath_prepend(STUDY)
    audit = import_module("audit")
    rows: list[dict] = [
        {"event": "session_init"},
        {"event": "job_submit", "job": 5, "end_ns": 4},
        {"event": "accepted", "job": 5, "remote_id": "id"},
        {"event": "job_wait", "job": 5, "start_ns": 4, "end_ns": 7, "arguments": {"timeout": 0}},
        {"event": "provider_timing", "remote_id": "id", "status": "ready", "timeline": [{"timestamp": "t"}]},
    ]
    for kind in (1, 2):
        rows.extend(
            {
                "event": "job_get_results",
                "job": 5,
                "start_ns": 7,
                "end_ns": 10,
                "arguments": {"programIndex": 0, "result": kind, "sizeOnly": size},
            }
            for size in (True, False)
        )
    payload = rows[-1]["arguments"]
    for start in (2, 5, 8):
        rows.extend((
            {"event": "http_attempt", "start_ns": start, "end_ns": start + 1},
            {"event": "http_transfer", "attempt_start_ns": start, "server_date": "date"},
        ))

    def check() -> dict:
        trace = "\n".join(json.dumps({"start_ns": 1, "thread": 1, "value": 0, **row}) for row in rows)
        (tmp_path / "native.jsonl").write_text(trace, encoding="utf-8")
        native = audit.read_trace(tmp_path, "eqe")
        return audit.check_trace(native, "eqe", ["id"], [1], 0, 4, 11)

    assert check()["http"]["calls"] == 3
    payload["sizeOnly"] = True
    with pytest.raises(ValueError, match="histogram"):
        check()
    payload["sizeOnly"] = False
    rows[-1]["thread"] = 2
    with pytest.raises(ValueError, match="transfer"):
        check()
    rows[-2]["thread"] = 2
    with pytest.raises(ValueError, match="HTTP"):
        check()


def test_parallel_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Attribute retries to the right task and count overlap once despite out-of-order completion."""
    monkeypatch.syspath_prepend(STUDY)
    audit = import_module("audit")
    rows = [
        {"event": "braket.GetQuantumTask", "thread": 1, "job": 10, "start_ns": 0, "end_ns": 9},
        {"event": "braket.GetQuantumTask", "thread": 2, "job": 20, "start_ns": 1, "end_ns": 6},
        {"event": "curl_easy_perform", "thread": 1, "start_ns": 2, "end_ns": 4},
        {"event": "curl_easy_perform", "thread": 2, "start_ns": 3, "end_ns": 5},
        {"event": "curl_easy_perform", "thread": 1, "start_ns": 5, "end_ns": 8},
    ]
    requests, unmatched = audit.http_by_job(rows, "emerald")
    assert unmatched == 0
    assert requests[10]["braket.GetQuantumTask"] == [rows[2], rows[4]]
    assert requests[20]["braket.GetQuantumTask"] == [rows[3]]
    with pytest.raises(ValueError, match="HTTP"):
        audit.http_by_job(rows[:3] + rows[4:], "emerald")
    assert audit.coverage(rows[2:]) == {"calls": 3, "active_s": 6e-9, "peak": 2}


def test_braket_checks_the_linked_sdk_before_submission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reject the old SDK even though it advertises the same trace version."""
    monkeypatch.syspath_prepend(STUDY)
    programs = import_module("programs")
    trace = tmp_path / "aws-sdk.jsonl"
    marker = {"event": "aws_sdk_trace_version", "value": 1, "build": programs.AWS_SDK_TRACE_BUILD}
    request = {"event": "curl_easy_perform", "thread": 1, "end_ns": 2}
    for end in (2, 3):
        transfer = {"event": "curl_transfer_info", "thread": 1, "start_ns": end, "server_date": "date"}
        trace.write_text("\n".join(map(json.dumps, (marker, request, transfer))), encoding="utf-8")
        if end == request["end_ns"]:
            programs.verify_aws_sdk_trace(trace)
        else:
            with pytest.raises(ValueError, match="transfer"):
                programs.verify_aws_sdk_trace(trace)


def test_iqm_wire_capture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Catch incorrect request settings even when the compiled circuit matches."""
    monkeypatch.syspath_prepend(STUDY)
    wire = import_module("verify_wire")
    manifest = {"calibration_id": "id", "artifacts": [{"payload": "{}"}]}
    request = {"circuits": [{}], "shots": wire.SHOTS, "calibration_set_id": "id"}
    capture = tmp_path / "wire-programs.jsonl"
    capture.write_text(json.dumps(request), encoding="utf-8")
    assert wire.verify(tmp_path, "eqe", manifest, [1])["verified_circuits"] == 1
    for change in ({"shots": 1}, {"calibration_set_id": "other"}, {"circuits": []}):
        capture.write_text(json.dumps(request | change), encoding="utf-8")
        with pytest.raises(ValueError, match="IQM"):
            wire.verify(tmp_path, "eqe", manifest, [1])

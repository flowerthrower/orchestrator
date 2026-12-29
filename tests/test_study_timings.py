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
    transfer = {"event": "http_transfer", "thread": 1, "attempt_start_ns": 1, "server_date": "date"}
    data = {"programIndex": 0, "result": 2, "sizeOnly": False}
    rows = [
        {"event": "session_init"},
        {"event": "http_attempt", "thread": 1},
        transfer,
        {"event": "job_submit", "job": 5, "end_ns": 2},
        {"event": "accepted", "job": 5, "remote_id": "id"},
        {"event": "job_wait", "job": 5, "start_ns": 2},
        {"event": "provider_timing", "remote_id": "id", "status": "ready", "timeline": [{"timestamp": "t"}]},
        {"event": "job_get_results", "job": 5, "arguments": {**data, "result": 1}},
        {"event": "job_get_results", "job": 5, "arguments": data},
    ]

    def check() -> dict:
        trace = "\n".join(json.dumps({"start_ns": 1, **row}) for row in rows)
        (tmp_path / "native.jsonl").write_text(trace, encoding="utf-8")
        native = audit.read_trace(tmp_path, "eqe")
        return audit.check_trace(native, "eqe", ["id"], [1], 0, 3)

    assert check()["histograms"] == 1
    data["sizeOnly"] = True
    with pytest.raises(ValueError, match="histogram"):
        check()
    data["sizeOnly"] = False
    transfer["thread"] = 2
    with pytest.raises(ValueError, match="transfer"):
        check()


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

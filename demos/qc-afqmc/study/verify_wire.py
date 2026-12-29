# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

"""Check the compiler payloads and compare the smoke run's outbound requests."""

from __future__ import annotations

import json
from itertools import accumulate, pairwise
from typing import TYPE_CHECKING

from programs import (
    CORE,
    DEVICES,
    FORMATS,
    SEED,
    SHOTS,
    artifact,
    compiler_options,
    digest,
    offline_target,
    shadow_circuits,
)

if TYPE_CHECKING:
    from pathlib import Path


def unbox_emerald(submitted: object) -> list[str]:
    """Return the physical OpenQASM lines after checking the verbatim scope.

    Raises:
        ValueError: The OpenQASM source is missing or the verbatim scope is invalid.
    """
    if not isinstance(submitted, str) or not submitted:
        msg = "Expected an OpenQASM program"
        raise ValueError(msg)
    header, marker, body = submitted.partition("\n#pragma braket verbatim\nbox {\n")
    gates, closing, readout = body.partition("\n}\n")
    if (
        not marker
        or not closing
        or not gates
        or not all(line.startswith(("prx(", "cz $")) for line in gates.splitlines())
    ):
        msg = "Missing or invalid Braket verbatim gate box"
        raise ValueError(msg)
    if any(line.startswith(("prx(", "cz $")) for line in (header + "\n" + readout).splitlines()):
        msg = "Native gate outside Braket verbatim box"
        raise ValueError(msg)
    return header.splitlines() + gates.splitlines() + readout.splitlines()


def verify_emerald(prepared: list[list[str]], submitted: list[list[str]]) -> None:
    """Check circuit order within each program set, allowing workers to submit sets in any order.

    Raises:
        ValueError: The submitted instructions or order within a set changed.
    """

    def instructions(source: str) -> list[str]:
        return [line for line in source.splitlines() if line and line != 'include "stdgates.inc";']

    expected = [[instructions(source) for source in batch] for batch in prepared]
    actual = [[unbox_emerald(source) for source in batch] for batch in submitted]
    if sorted(actual) != sorted(expected):
        msg = "Braket changed compiled gates, physical operands or terminal readout"
        raise ValueError(msg)


def verify(run: Path, backend: str, manifest: dict, sizes: list[int]) -> dict:
    """Return the capture digest and circuit count after checking each accepted group.

    Raises:
        ValueError: An outbound request is missing, malformed or differs from its group.
    """
    data = (run / "wire-programs.jsonl").read_bytes()
    requests = [json.loads(line) for line in data.splitlines()]
    payloads = [entry["payload"] for entry in manifest["artifacts"]]
    groups = [payloads[i:j] for i, j in pairwise(accumulate(sizes, initial=0))]
    if sum(sizes) != len(payloads) or len(requests) != len(groups) or not all(isinstance(r, dict) for r in requests):
        msg = "Expected one captured request per accepted batch"
        raise ValueError(msg)
    if backend == "emerald":
        try:
            submitted = [[p["source"] for p in r.get("programs", [r])] for r in requests]
        except (KeyError, TypeError) as error:
            msg = "Invalid Braket program capture"
            raise ValueError(msg) from error
        verify_emerald(groups, submitted)
    else:
        for group, request in zip(groups, requests, strict=True):
            if (
                request["shots"] != SHOTS
                or request["calibration_set_id"] != manifest["calibration_id"]
                or request["circuits"] != [json.loads(source) for source in group]
            ):
                msg = "IQM changed the compiled circuits, shot count or calibration"
                raise ValueError(msg)
    return {"capture_sha256": digest(data), "verified_circuits": len(payloads)}


def validate_prepared(corpus: Path, manifest: dict, label: str) -> dict[str, int]:
    """Return circuit and site counts after reproducing the device-specific compilation.

    Raises:
        ValueError: A source, timestamp, payload or readout layout differs from the recorded preparation.
    """
    from mqt.core.mlir import compile_program

    data = (corpus / "snapshot.json").read_bytes()
    if digest(data) != manifest["snapshot_sha256"]:
        msg = "Device snapshot differs from the preparation"
        raise ValueError(msg)
    snapshot = json.loads(data)
    if (
        snapshot["device_id"] != DEVICES[label]
        or manifest["device_id"] != DEVICES[label]
        or snapshot["calibration_id"] != manifest["calibration_id"]
        or snapshot["formats"] != [FORMATS[label]]
        or manifest["core_revision"] != CORE
        or manifest["shots"] != SHOTS
        or manifest["seed"] != SEED
    ):
        msg = "Unexpected device, compiler or measurement settings"
        raise ValueError(msg)
    target = offline_target(snapshot)
    options = compiler_options()
    inputs = shadow_circuits(manifest["trial"]["angles"], manifest["shadows"])
    for index, (record, entry, permutation, (expected, source)) in enumerate(
        zip(manifest["native_circuits"], manifest["artifacts"], manifest["Q_save"], inputs, strict=True)
    ):
        if (
            record["index"] != index
            or permutation != expected
            or digest(source.ir.encode()) != record["source_ir_sha256"]
        ):
            msg = f"Different compiler input for shadow {index}"
            raise ValueError(msg)
        if not (
            record["generation_start_ns"]
            <= record["generation_end_ns"]
            <= record["compile_start_ns"]
            <= record["end_ns"]
        ):
            msg = f"Invalid preparation timings for shadow {index}"
            raise ValueError(msg)
        program = compile_program(source, target=target, options=options)
        if entry != artifact(program) or program.result_width != 6:
            msg = f"Different {label} payload or readout layout for shadow {index}"
            raise ValueError(msg)
        if label == "eqe":
            record["cz"] = sum(op["name"] == "cz" for op in json.loads(program.payload)["instructions"])
        else:
            record["cz"] = sum(line.startswith("cz ") for line in program.payload.splitlines())
    return {"verified_circuits": manifest["shadows"], "placeable_sites": len(target.target.placeable_sites)}

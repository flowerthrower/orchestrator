# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

"""Measure the H₃⁺ shadows and reuse the EQE1 programs for a fixed-size replay."""

from __future__ import annotations

import argparse
import json
import os
import socket
import time
from contextlib import contextmanager
from itertools import batched
from pathlib import Path
from typing import TYPE_CHECKING

from programs import (
    DEVICES,
    SEED,
    SHOTS,
    artifact,
    availability,
    check_sources,
    digest,
    open_backend,
    prepare,
    verify_aws_sdk_trace,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from mqt.core.mlir import CompiledProgram
    from mqt.core.plugins.qiskit import QDMIBackend, QDMIJob

# (number of shadows, EQE1 replay batch size)
SMOKE_SHADOWS = 16
PROTOCOLS = {"h3plus-queued-smoke": (SMOKE_SHADOWS, 4), "h3plus-queued-full": (2000, 100)}


def write_json(path: Path, value: object) -> str:
    """Return the digest of a measurement or manifest published by atomic rename."""
    temporary = path.with_suffix(".tmp")
    data = (json.dumps(value, allow_nan=False) + "\n").encode()
    temporary.write_bytes(data)
    temporary.replace(path)
    return digest(data)


def submit(
    backend: QDMIBackend, programs: list[CompiledProgram], replay_size: int | None, event: Callable[..., None]
) -> QDMIJob:
    """Return the submitted job without waiting for remote IDs or results."""
    from mqt.core.plugins.qiskit import QDMIJob

    job = QDMIJob(backend, programs, shots=SHOTS, memory=False)
    event("submission_start", programs=len(programs))
    if replay_size:
        for indices in batched(range(len(programs)), replay_size, strict=True):
            job.submit(indices)
    else:
        job.submit()
    event("submission_return")
    return job


def record_jobs(job: QDMIJob, run: Path) -> list[int]:
    """Return group sizes and record IDs after collection, since reading an ID can block."""
    sizes = []
    with (run / "accepted-jobs.jsonl").open("x") as stream:
        for entry in job.entries:
            attempt = entry.attempts[-1]
            if attempt.program_index == 0:
                receipt = {
                    "job_id": attempt.handle.id,
                    "first_program": entry.input_index,
                    "programs": attempt.program_count,
                }
                print(json.dumps(receipt), file=stream)
                sizes.append(attempt.program_count)
    return sizes


def simulate(programs: list[CompiledProgram], replay_size: int | None) -> tuple[list[dict[str, int]], list[int]]:
    """Return local counts and batch sizes for the exact IQM payloads."""
    import numpy as np
    from offline_device import sample

    output = []
    for i, program in enumerate(programs):
        raw = sample(program.payload, SHOTS, np.random.default_rng([SEED, i]))
        output.append({bits[::-1]: n for bits, n in program.decode_counts(raw, SHOTS).items()})
    size = replay_size or len(programs)
    return output, [size] * (len(programs) // size)


def validate_counts(output: list[dict[str, int]], count: int) -> None:
    """Check the H₃⁺ histograms before saving them.

    Raises:
        ValueError: A result is missing, malformed or has the wrong shot count.
    """
    if len(output) != count or any(
        sum(row.values()) != SHOTS
        or any(len(k) != 6 or set(k) - {"0", "1"} or type(v) is not int or v < 0 for k, v in row.items())
        for row in output
    ):
        msg = "Incomplete or invalid H₃⁺ counts"
        raise ValueError(msg)


def check_limits(label: str, count: int, *, rehearsal: bool) -> None:
    """Check the workload before opening the device.

    Raises:
        ValueError: The protocol, site limits or results destination are invalid.
    """
    if rehearsal:
        if label != "eqe" or count != SMOKE_SHADOWS:
            msg = "Rehearsal requires the EQE1 smoke protocol"
            raise ValueError(msg)
        return
    if label == "eqe":
        if (
            count > int(os.environ["EQE_MAX_CIRCUITS"])
            or int(os.environ["EQE_MAX_SHOTS_PER_CIRCUIT"]) < SHOTS
            or count * SHOTS > int(os.environ["EQE_MAX_SHOTS_PER_JOB"])
        ):
            msg = "The complete EQE1 workload exceeds the site limits"
            raise ValueError(msg)
    else:
        uri = os.environ["AMZN_BRAKET_TASK_RESULTS_S3_URI"]
        bucket, _, prefix = uri.removeprefix("s3://").partition("/")
        if not uri.startswith("s3://") or not bucket.strip() or not prefix.strip():
            msg = "Expected a writable s3://bucket/prefix"
            raise ValueError(msg)
        os.environ["QDMI_STUDY_REQUIRE_VERBATIM"] = "1"


@contextmanager
def timeline(run: Path, *, simulated: bool) -> Generator[Callable[..., None]]:
    """Yield the event writer for one measurement window."""
    with (run / "measure.jsonl").open("x", buffering=1) as log:

        def event(name: str, **fields: object) -> None:
            print(
                json.dumps({
                    "event": name,
                    "monotonic_ns": time.perf_counter_ns(),
                    "unix_ns": time.time_ns(),
                    **fields,
                }),
                file=log,
            )

        event(
            "stage_start",
            hostname=socket.gethostname(),
            pid=os.getpid(),
            slurm_job_id=os.getenv("SLURM_JOB_ID"),
            arm=run.name,
            simulated=simulated,
        )
        yield event


def execute(
    run: Path,
    backend: QDMIBackend | None,
    programs: list[CompiledProgram],
    event: Callable[..., None],
    replay_size: int | None = None,
) -> dict:
    """Return ordered histograms and group sizes, timing submission through the last decoded histogram."""
    if backend is None:
        event("submission_start", programs=len(programs))
        output, sizes = simulate(programs, replay_size)
    else:
        if len(programs) == SMOKE_SHADOWS:
            os.environ["QDMI_STUDY_WIRE_PROGRAMS"] = str(run / "wire-programs.jsonl")
        else:
            os.environ.pop("QDMI_STUDY_WIRE_PROGRAMS", None)
        event("device_availability", **availability(backend.device))
        job = submit(backend, programs, replay_size, event)
        counts = job.result(max_workers=8).get_counts()
        # Qiskit displays bit zero last. AFQMC expects wire zero first.
        output = [{bits[::-1]: value for bits, value in row.items()} for row in counts]
    event("batch_counts_received", programs=len(output))
    if backend is not None:
        sizes = record_jobs(job, run)
    validate_counts(output, len(programs))
    return {"output": output, "qdmi_jobs": len(sizes) if backend else 0, "batch_sizes": sizes}


def archive(corpus: Path, manifest: dict, snapshot: dict, programs: list[CompiledProgram]) -> str:
    """Return the manifest digest after archiving inputs and layouts outside the measurement window."""
    manifest["snapshot_sha256"] = write_json(corpus / "snapshot.json", snapshot)
    manifest["artifacts"] = [artifact(p) for p in programs]
    return write_json(corpus / "manifest.json", manifest)


def measure(pair: Path, label: str, protocol: str, *, rehearsal: bool) -> None:
    """Run the primary comparison and, on EQE1, replay the same programs and session.

    Raises:
        RuntimeError: The device did not produce the required timing trace.
    """
    count, batch = PROTOCOLS[protocol]
    check_limits(label, count, rehearsal=rehearsal)
    corpus = pair / f"corpus-{label}"
    primary = pair / ("eqe-single" if label == "eqe" else "emerald")
    corpus.mkdir()
    primary.mkdir()
    if label == "eqe":
        (pair / "eqe").mkdir()
    if not rehearsal:
        os.environ["QDMI_STUDY_TRACE"] = str(primary / "native.jsonl")
        if label == "emerald":
            os.environ["QDMI_STUDY_AWS_SDK_TRACE"] = str(primary / "aws-sdk.jsonl")

    with timeline(primary, simulated=rehearsal) as event:
        revision = check_sources()
        event("device_open_start")
        backend = None if rehearsal else open_backend(label)
        if not rehearsal and not (primary / "native.jsonl").is_file():
            msg = "Missing native trace. Rebuild the instrumented QDMI device."
            raise RuntimeError(msg)
        if label == "emerald":
            verify_aws_sdk_trace(primary / "aws-sdk.jsonl")
        event("device_open_end")
        programs, manifest, snapshot = prepare(label, backend, count, event)
        results = execute(primary, backend, programs, event)
        manifest["upstream_revision"] = revision
        manifest_hash = archive(corpus, manifest, snapshot, programs)
        # Keep the standalone propagation input compatible with run.py.
        steps = 2 if count == SMOKE_SHADOWS else 600
        metadata = {
            "device": "study.offline.iqm" if rehearsal else DEVICES[label],
            "simulated": rehearsal,
            "compilation": label,
            "manifest_sha256": manifest_hash,
            "upstream_revision": revision,
            "seed": SEED,
            "molecule": manifest["molecule"],
            "workload": {
                "name": "study",
                "shadows": count,
                "shots": SHOTS,
                "walkers": 4 if count == SMOKE_SHADOWS else 1200,
                "quantum_steps": steps,
                "classical_steps": steps,
            },
            "Q_save": manifest["Q_save"],
        }
        write_json(primary / "measurements.json", metadata | results)
        event("measurement_end")
    if label == "eqe":
        replay = pair / "eqe"
        with timeline(replay, simulated=rehearsal) as event:
            results = execute(replay, backend, programs, event, batch)
            write_json(replay / "measurements.json", metadata | results)
            event("measurement_end")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pair", type=Path)
    parser.add_argument("label", choices=DEVICES)
    parser.add_argument("protocol", choices=PROTOCOLS)
    parser.add_argument("--rehearsal", action="store_true")
    args = parser.parse_args()
    measure(args.pair.resolve(), args.label, args.protocol, rehearsal=args.rehearsal)

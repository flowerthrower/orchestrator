# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

"""Build the H₃⁺ shadow programs for one QDMI device."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from importlib.metadata import distribution, version
from pathlib import Path
from time import perf_counter_ns
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from mqt.core.mlir import CompilationOptions, CompiledProgram, QCProgram, TargetEnvironment
    from mqt.core.plugins.qiskit import QDMIBackend
    from mqt.core.qdmi import Device, ProgramFormat

DEMO = Path(__file__).resolve().parent.parent
UPSTREAM = DEMO / "upstream"
SEED = 7
SHOTS = 100
QDMI_VERSION = "1.4.1"
DEVICES = {"eqe": "iqm.default", "emerald": "amazon.braket.iqm.emerald"}
FORMATS = {"eqe": "IQM_JSON", "emerald": "QASM3"}
PROVIDERS = {"eqe": "iqm-qdmi", "emerald": "amazon-braket-qdmi"}


def locked_sources() -> dict[str, tuple[str, str]]:
    """Return package versions and revisions from the installer's lock file."""
    sources = {}
    for line in Path(__file__).with_name("sources.lock").read_text().splitlines():
        if line.strip() and not line.startswith("#"):
            package, version, revision, _ = line.split()
            sources[package] = (version, revision)
    return sources


SOURCES = locked_sources()
AWS_SDK_TRACE_BUILD = f"aws-sdk-cpp/{SOURCES['aws-sdk-cpp'][0]} curl timing v3"
CORE = SOURCES["mqt-core"][1]


def check_build(package: str) -> None:
    """Match the installation to the exact source revision in sources.lock.

    Raises:
        RuntimeError: The package version or commit differs from the lock file.
    """
    expected, revision = SOURCES[package]
    installed = distribution(package)
    source = json.loads(installed.read_text("direct_url.json") or "{}")
    actual = source.get("vcs_info", {}).get("commit_id")
    if installed.version != expected or actual != revision:
        msg = f"Expected {package} {expected} at {revision}, found {installed.version} at {actual}"
        raise RuntimeError(msg)


def open_backend(label: str) -> QDMIBackend:
    """Return the pinned backend for preflight, compilation and execution.

    Raises:
        ValueError: The device lacks the required QDMI version or program format.
    """
    from mqt.core.plugins.qiskit import QDMIBackend
    from mqt.core.qdmi import ProgramFormat

    check_build(PROVIDERS[label])
    parameters = None
    if label == "eqe":
        parameters = {
            "base_url": os.environ["IQM_SERVER_URL"],
            "backend": os.environ["IQM_QUANTUM_COMPUTER"],
            "token": os.getenv("IQM_TOKEN"),
            "auth_file": os.getenv("IQM_TOKENS_FILE"),
        }
    backend = QDMIBackend.from_device_id(DEVICES[label], session_parameters=parameters)
    device = backend.device
    if (
        device.library_version() != QDMI_VERSION
        or ProgramFormat[FORMATS[label]] not in device.supported_program_formats()
    ):
        msg = f"{device.id} needs QDMI {QDMI_VERSION} and {FORMATS[label]}"
        raise ValueError(msg)
    return backend


def availability(device: Device) -> dict[str, str | int | None]:
    """Return device status and queue length when available."""
    values = {}
    for query in ("status", "queue_length"):
        try:
            value = getattr(device, query)()
            values[query] = getattr(value, "name", value)
        except RuntimeError, ValueError:
            values[query] = None
    return values


def check_transfers(rows: list[dict], label: str) -> None:
    """Match each HTTP attempt to its transfer, including concurrent requests and retries.

    Raises:
        ValueError: The trace lacks matching transfers or a server clock sample.
    """
    if label == "emerald":
        request, sent, transfer, linked = "curl_easy_perform", "end_ns", "curl_transfer_info", "start_ns"
    else:
        request, sent, transfer, linked = "http_attempt", "start_ns", "http_transfer", "attempt_start_ns"
    attempts = Counter((r["thread"], r[sent]) for r in rows if r["event"] == request)
    transfers = [r for r in rows if r["event"] == transfer]
    if not attempts or attempts != Counter((r["thread"], r.get(linked)) for r in transfers):
        msg = f"Incomplete {label} HTTP transfer timings"
        raise ValueError(msg)
    if not any(r.get("server_date") for r in transfers):
        msg = f"Missing {label} HTTP server date"
        raise ValueError(msg)


def verify_aws_sdk_trace(path: Path) -> None:
    """Check the linked SDK before submitting a paid Braket task.

    Raises:
        RuntimeError: The SDK did not produce the expected timing records.
    """
    try:
        with path.open(encoding="utf-8") as stream:
            marker = json.loads(stream.readline())
            rows = [json.loads(line) for line in stream]
    except FileNotFoundError, json.JSONDecodeError:
        marker = None
    if (
        not isinstance(marker, dict)
        or marker.get("event") != "aws_sdk_trace_version"
        or marker.get("value") != 1
        or marker.get("build") != AWS_SDK_TRACE_BUILD
    ):
        msg = (
            f"Expected {AWS_SDK_TRACE_BUILD} in {path}. "
            "Rebuild the Braket provider with the bundled AWS SDK as described in README.md."
        )
        raise RuntimeError(msg)
    # Older SDK builds have the same version marker but no matching transfer timestamps.
    check_transfers(rows, "emerald")


def digest(data: bytes) -> str:
    """Return the SHA-256 digest of the exact archived bytes."""
    return hashlib.sha256(data).hexdigest()


def snapshot_target(
    environment: TargetEnvironment, device_id: str, fmt: ProgramFormat, calibration_id: str | None
) -> dict:
    """Return the compiler's actual target without repeating its QDMI queries."""
    target = environment.target
    sites = [{"index": s.id, "name": s.name, "t1": s.t1, "t2": s.t2} for s in target.sites]
    operations = []
    for op in target.operations:
        loci = [{"sites": t.sites, "duration": t.duration, "fidelity": t.fidelity} for t in op.site_tuples]
        operations.append({
            "name": op.name,
            "arity": op.arity.value,
            "parameters": op.num_parameters,
            "duration": op.duration,
            "fidelity": op.fidelity,
            "loci": loci,
        })
    unit = target.duration_unit
    return {
        "device_id": device_id,
        "name": target.name,
        "sites": sites,
        "operations": operations,
        "coupling_map": target.couplings,
        "formats": [fmt.name],
        "calibration_id": calibration_id,
        "duration_unit": [unit.unit, unit.scale_factor] if unit else None,
        "retrieved_utc": datetime.now(UTC).isoformat(),
    }


def offline_target(snapshot: dict) -> TargetEnvironment:
    """Return the recorded device target for rehearsal and post-run audit."""
    from mqt.core.mlir import CompilerTarget as Target
    from mqt.core.mlir import PayloadSpecification, TargetEnvironment
    from mqt.core.qdmi import ProgramFormat

    unit = snapshot.get("duration_unit")
    sites = [
        Target.Site(site["index"], site["name"], site["t1"] if unit else None, site["t2"] if unit else None)
        for site in snapshot["sites"]
    ]
    operations = []
    for op in snapshot["operations"]:
        loci = [Target.SiteTuple(t["sites"], t.get("duration"), t["fidelity"]) for t in op["loci"]]
        operations.append(
            Target.OperationCapability(
                op["name"], op["arity"], op["parameters"], loci or None, op.get("duration"), op.get("fidelity")
            )
        )
    target = Target(
        sites,
        connectivity=Target.Connectivity(snapshot["coupling_map"]),
        native_operations=Target.NativeOperations(operations),
        name=snapshot["name"],
        duration_unit=Target.DurationUnit(*unit) if unit else None,
    )
    fmt = ProgramFormat[snapshot["formats"][0]]
    return TargetEnvironment(target, PayloadSpecification.from_program_format(fmt))


def compiler_options() -> CompilationOptions:
    """Return a fixed mapping budget independent of the host CPU count."""
    from mqt.core.mlir import CompilationOptions, MappingOptions

    return CompilationOptions(seed=SEED, mapping=MappingOptions(trials=8))


def artifact(program: CompiledProgram) -> dict:
    """Return the payload and readout layout used for the offline audit."""
    layout = program.result_layout
    return {
        "payload": program.payload,
        "format": program.program_format.name,
        "result_width": program.result_width,
        "result_layout": None if layout is None else {"raw_width": layout.raw_width, "bits": layout.bits},
    }


def shadow_circuits(trial_angles: list[float], count: int) -> Iterator[tuple[list[int], QCProgram]]:
    """Yield each seeded signed permutation and its compiler input in generation order."""
    import numpy as np
    import pennylane as qp
    from afqmc import h3plus
    from afqmc.shadow_collection import random_signed_permutation
    from afqmc.utils.matchgate import apply_gaussian_givens, apply_pauli_layer, compile_gaussian_givens
    from mqt.core.mlir import QCProgram

    rng = np.random.default_rng(np.random.SeedSequence(SEED).spawn(1)[0])
    with qp.tape.QuantumTape() as trial:
        h3plus.prepare_trial(trial_angles)
    (trial,), _ = qp.transforms.decompose(
        trial, stopping_condition=lambda op: op.name != "DoubleExcitation", max_expansion=10
    )
    for _ in range(count):
        rotation, permutation = random_signed_permutation(12, rng)
        schedule, angles, paulis = compile_gaussian_givens(rotation)
        with qp.tape.QuantumTape(shots=SHOTS) as tape:
            apply_gaussian_givens(angles, schedule)
            apply_pauli_layer(paulis)
            qp.counts()
        tape = tape.copy(operations=trial.operations + tape.operations)
        yield permutation.tolist(), QCProgram.from_pennylane(tape, wires=range(6))


def check_sources() -> str:
    """Return the AFQMC revision after checking both it and MQT Core.

    Raises:
        FileNotFoundError: Git is unavailable to verify the checkout.
        ValueError: The AFQMC checkout differs from the pinned submodule.
    """
    check_build("mqt-core")
    git = shutil.which("git")
    if git is None:
        msg = "Git is required to verify the AFQMC sources"
        raise FileNotFoundError(msg)

    def query(repo: Path, *args: str) -> str:
        # The study uses only fixed Git subcommands in its own checkouts.
        return subprocess.check_output([git, *args], cwd=repo, text=True).strip()  # ruff: ignore[subprocess-without-shell-equals-true]

    revision = query(UPSTREAM, "rev-parse", "HEAD")
    expected = query(DEMO, "rev-parse", "HEAD:./upstream")
    if revision != expected or query(UPSTREAM, "status", "--porcelain", "--untracked-files=no"):
        msg = f"Expected clean AFQMC sources at {expected}"
        raise ValueError(msg)
    sys.path.insert(0, str(UPSTREAM / "examples/hybrid_quantum_algorithms/Quantum_Monte_Carlo_Chemistry"))
    return revision


def prepare(
    label: str, backend: QDMIBackend | None, count: int, event: Callable[[str], None]
) -> tuple[list[CompiledProgram], dict, dict]:
    """Return the compiled shadows, preparation manifest and full device snapshot.

    Raises:
        ValueError: The target, payload format or readout width is unexpected.
    """
    from afqmc import h3plus
    from mqt.core.mlir import compile_program
    from mqt.core.qdmi import CustomProperty, ProgramFormat

    fmt = ProgramFormat[FORMATS[label]]
    if backend is None:
        snapshot = json.loads((Path(__file__).parent / "rehearsal/eqe-snapshot.json").read_bytes())
        target = offline_target(snapshot)
    else:
        target = backend.target_environment
        device = backend.device
        calibration = device.query_custom_property(CustomProperty.CUSTOM1, str) if label == "eqe" else None
        snapshot = snapshot_target(target, device.id, fmt, calibration)
    if snapshot["device_id"] != DEVICES[label] or fmt.name not in snapshot["formats"]:
        msg = f"Unexpected target for {label}"
        raise ValueError(msg)
    options = compiler_options()
    event("chemistry_start")
    prop, molecule = h3plus.build_chemistry()
    trial = h3plus.optimize_trial(prop, molecule["reference_energy_hartree"], one_step=True)
    event("generation_start")
    permutations, records = [], []

    def inputs() -> Iterator[tuple[QCProgram, dict]]:
        start = perf_counter_ns()
        for i, (permutation, source) in enumerate(shadow_circuits(trial["angles"], count)):
            record = {
                "index": i,
                "generation_start_ns": start,
                "generation_end_ns": perf_counter_ns(),
                "source_ir_sha256": digest(source.ir.encode()),
            }
            permutations.append(permutation)
            records.append(record)
            yield source, record
            start = perf_counter_ns()

    def compile_shadow(item: tuple[QCProgram, dict]) -> CompiledProgram:
        source, record = item
        record["compile_start_ns"] = perf_counter_ns()
        program = compile_program(source, target=target, options=options)
        record["end_ns"] = perf_counter_ns()
        return program

    with ThreadPoolExecutor(max_workers=4) as pool:
        programs = list(pool.map(compile_shadow, inputs(), buffersize=8))
    if any(p.program_format != fmt or p.result_width != 6 for p in programs):
        msg = f"Expected six readout bits in {fmt.name}"
        raise ValueError(msg)
    event("preparation_end")
    manifest = {
        "seed": SEED,
        "shots": SHOTS,
        "shadows": count,
        "Q_save": permutations,
        "molecule": molecule,
        "trial": trial,
        "core_revision": CORE,
        "versions": {name: version(name) for name in ("mqt-core", "pennylane", "qiskit", "numpy")},
        "native_circuits": records,
        "device_id": snapshot["device_id"],
        "calibration_id": snapshot.get("calibration_id"),
    }
    return programs, manifest, snapshot

# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

"""Checks of the study environment that need Python. Used by preflight.sh and its test jobs.

Only `pause` submits quantum jobs, and only when asked for. No credential is ever printed.

  imports        measurement packages, at the pinned versions
  device ARM     open eqe or emerald the way preparation does and read its target
  pause          four one-circuit jobs to EQE1 over 75 s, to see whether it serves jobs without
                 the ten-minute waits of 2026-12-17 (exit 1: it waits; exit 2: the probe itself failed)
"""

import sys
import time
from importlib.metadata import version
from typing import TYPE_CHECKING

import programs

if TYPE_CHECKING:
    from collections.abc import Callable

    from mqt.core.plugins.qiskit import QDMIBackend


def imports() -> int:
    """Return zero after loading the science and native packages and reporting their versions."""
    programs.check_sources()
    import numba
    import numpy as np
    import openfermion  # ruff: ignore[unused-import]
    import pennylane
    import pyscf
    import qiskit
    import scipy
    from afqmc import h3plus  # ruff: ignore[unused-import]  # the AFQMC submodule
    from afqmc.shadow_collection import random_signed_permutation  # ruff: ignore[unused-import]
    from mqt.core import mlir, qdmi  # ruff: ignore[unused-import]

    found = {
        "python": sys.version.split()[0],
        "mqt-core": version("mqt-core"),
        "qiskit": qiskit.__version__,
        "pennylane": pennylane.__version__,
        "pyscf": pyscf.__version__,
        "numpy": np.__version__,
        "scipy": scipy.__version__,
        "numba": numba.__version__,
    }
    print("imports: " + ", ".join(f"{name} {value}" for name, value in found.items()))
    return 0


def device(arm: str) -> int:
    """Return two for offline or maintenance status after opening the target without submitting."""
    started = time.perf_counter()
    opened = programs.open_backend(arm).device
    elapsed = time.perf_counter() - started
    state = programs.availability(opened)
    print(
        f"device {arm}: {opened.id} opened and target read in {elapsed:.1f} s, {opened.qubits_num()} qubits, "
        f"status {state['status']}, queue length {state['queue_length']}"
    )
    if state["status"] in {"MAINTENANCE", "OFFLINE"}:
        print(f"device {arm}: the device is not accepting jobs now")
        return 2
    return 0


def _probe_jobs(
    jobs: int, spacing: float, limit: float, backend: QDMIBackend | None, sleep: Callable[[float], None]
) -> int:
    from mqt.core.mlir import compile_program
    from mqt.core.qdmi import Job
    from qiskit import QuantumCircuit

    if backend is None:
        backend = programs.open_backend("eqe")
    # A readout alone failed on EQE1. Let Core place one gate and a measurement.
    circuit = QuantumCircuit(1, 1)
    circuit.sx(0)
    circuit.measure(0, 0)
    program = compile_program(circuit, target=backend.target_environment, options=programs.compiler_options())
    began = time.monotonic()
    seconds = []
    for index in range(jobs):
        sleep(max(0.0, began + index * spacing - time.monotonic()))
        start = time.monotonic()
        job = backend.device.submit_job([program.payload], program.program_format, num_shots=10)
        if not job.wait(600):
            print(f"pause: job {index + 1} of {jobs} did not finish within ten minutes: EQE1 is not serving jobs now")
            return 1
        if (status := job.check()) != Job.Status.DONE:
            print(
                f"pause: job {index + 1} of {jobs} ended as {status.name} after "
                f"{time.monotonic() - start:.1f} s: EQE1 did not run it; see its message in this log"
            )
            return 1
        seconds.append(time.monotonic() - start)
    took = ", ".join(f"{value:.1f}" for value in seconds)
    print(f"pause: {jobs} one-circuit jobs over {time.monotonic() - began:.0f} s took {took} s from submission to end")
    if max(seconds) > limit:
        print(f"pause: a job waited more than {limit:.0f} s; a measurement now would hold these waits")
        return 1
    return 0


def pause(
    jobs: int = 4,
    spacing: float = 25.0,
    limit: float = 30.0,
    backend: QDMIBackend | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Test whether EQE1 keeps serving jobs over a full minute.

    Returns:
        Zero for prompt completion, one for a failed or delayed job, two for a failed probe.
    """
    try:
        return _probe_jobs(jobs, spacing, limit, backend, sleep)
    except Exception as error:  # ruff: ignore[catch-exception-or-base-exception] -- Distinguish probe failures from delays.
        print(
            f"pause: the probe could not run ({type(error).__name__}: {str(error)[:200]})"
            "; EQE1 was not tested for waits"
        )
        return 2


if __name__ == "__main__":
    command, *rest = sys.argv[1:] or ["help"]
    if command == "imports":
        sys.exit(imports())
    if command == "device":
        sys.exit(device(rest[0]))
    if command == "pause":
        sys.exit(pause())
    sys.exit(__doc__)

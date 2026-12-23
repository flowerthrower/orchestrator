# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

"""Compile for provider devices without submitting to them, then run the result on DDSIM.

Opening a provider device reads its metadata; this script never submits a job to it.
"""

from __future__ import annotations

import argparse
import logging
import sys

from check_workflows import require_counts

SHOTS = 32


def check(device_id: str) -> None:
    """Compile an asymmetric circuit for one device and check its meaning on DDSIM."""
    from mqt.core import ddsim
    from mqt.core.mlir import (
        CompilationOptions,
        OutputFormat,
        PayloadSpecification,
        TargetEnvironment,
        compile_program,
        serialize_program,
    )
    from mqt.core.qdmi import ProgramFormat
    from qiskit import ClassicalRegister, QuantumCircuit, QuantumRegister

    environment = TargetEnvironment.from_device(device_id)
    circuit = QuantumCircuit(QuantumRegister(4, "q"), ClassicalRegister(2, "a"), ClassicalRegister(2, "b"))
    circuit.x(0)
    circuit.measure(0, 2)
    circuit.measure(1, 0)
    circuit.measure(2, 1)
    circuit.measure(3, 3)  # Base Profile QIR requires every output bit to be measured.
    options = CompilationOptions(seed=17)
    # The exact payload and format that submission to this device would send.
    native = compile_program(circuit, target=environment, options=options, output=OutputFormat.QC)
    compiled = serialize_program(native, target=environment)
    if not compiled.payload:
        msg = f"{device_id}: empty {compiled.program_format.name} payload"
        raise AssertionError(msg)

    # Size DDSIM by physical ID, since the provider's sites may be sparse.
    width = max(site.id for site in environment.target.sites) + 1
    simulator = ddsim.open_device(num_qubits=width)
    executable = compiled
    if compiled.program_format not in simulator.supported_program_formats():
        # Serialize the same placement and use the readout layout of the new payload.
        qir = PayloadSpecification.from_program_format(ProgramFormat.QIR_BASE_STRING)
        executable = serialize_program(native, target=TargetEnvironment(environment.target, qir))

    job = simulator.submit_job(executable.payload, executable.program_format, SHOTS)
    if not job.wait(300):
        msg = f"{device_id}: DDSIM did not finish the compiled program"
        raise TimeoutError(msg)
    # QDMI labels use descending classical-bit indices: c[3] ... c[0].
    require_counts(executable.decode_counts(job.get_counts(), SHOTS), "0100", SHOTS)
    print(
        f"PASS {device_id}: {environment.target.num_sites} sites, {compiled.program_format.name} payload, "
        f"{executable.program_format.name} on DDSIM"
    )


def main() -> None:
    """Check each requested device and fail if any check failed."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("devices", nargs="+", help="QDMI device IDs to compile for")
    failed = []
    for device_id in parser.parse_args().devices:
        try:
            check(device_id)
        except Exception:
            # One unavailable device must not hide the results for the others.
            logging.getLogger(__name__).exception("FAIL %s", device_id)
            failed.append(device_id)
    if failed:
        sys.exit(f"Failed: {', '.join(failed)}")


if __name__ == "__main__":
    main()

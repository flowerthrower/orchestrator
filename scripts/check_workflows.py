# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

"""Check exact serialized payloads and asymmetric results on ideal DDSIM."""

from __future__ import annotations


def require_counts(actual: dict[str, int], expected: str, shots: int) -> None:
    """Reject a changed count or classical-bit destination."""
    if actual != {expected: shots}:
        msg = f"Expected {expected!r} x {shots}, got {actual}"
        raise AssertionError(msg)


def run() -> None:
    """Exercise the DDSIM payload formats and both application frontends."""
    import pennylane as qp
    from mqt.core import ddsim
    from mqt.core.mlir import TargetEnvironment, compile_program
    from mqt.core.plugins.qiskit import QDMIBackend
    from mqt.core.qdmi import ProgramFormat
    from qiskit import ClassicalRegister, QuantumCircuit, QuantumRegister

    shots = 32
    device = ddsim.open_device(num_qubits=4)
    backend = QDMIBackend(device)
    circuit = QuantumCircuit(QuantumRegister(4, "q"), ClassicalRegister(2, "a"), ClassicalRegister(2, "b"))
    circuit.x(0)
    circuit.measure(0, 2)
    circuit.measure(1, 0)
    circuit.measure(2, 1)
    # b[1] remains zero; reversing either wires or register order changes this result.
    expected = "01 00"
    for fmt in (ProgramFormat.QASM3, ProgramFormat.QIR_BASE_STRING):
        source = circuit.copy()
        if fmt == ProgramFormat.QIR_BASE_STRING:
            source.measure(3, 3)  # Base Profile requires every output bit to be measured.
        target = TargetEnvironment.from_device(device, program_format=fmt)
        compiled = compile_program(source, target=target)
        assert compiled.program_format == fmt
        job = device.submit_job(compiled.payload, fmt, shots)
        if not job.wait(60):
            raise TimeoutError(fmt.name)
        require_counts(compiled.decode_counts(job.get_counts(), shots), "0100", shots)
        assert compiled.decode_shots(job.get_shots(), shots) == ["0100"] * shots

    second = circuit.copy()
    second.data = [item for item in second.data if item.operation.name != "x"]
    result = backend.run([circuit, second], shots=shots, memory=True).result()
    for i, bits in enumerate((expected, "00 00")):
        require_counts(result.get_counts(i), bits, shots)
        assert result.get_memory(i) == [bits] * shots

    pl_device = qp.device("mqt.qdmi", device=device, wires=["left", "idle", "right"])

    @qp.qnode(pl_device, shots=shots)
    def asymmetric() -> dict:
        qp.X("left")
        return qp.counts(wires=["right", "left", "idle"])

    require_counts(asymmetric(), "010", shots)


if __name__ == "__main__":
    run()

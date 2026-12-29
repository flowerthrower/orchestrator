# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

"""Sample an IQM payload for the local rehearsal."""

import json

import numpy as np


def sample(payload: str, shots: int, rng: np.random.Generator) -> dict[str, int]:
    """Return raw counts in the bit order that the IQM driver reports for this payload.

    Raises:
        ValueError: The circuit needs more than 20 active sites or contains an unsupported instruction.
    """
    # Routing may use additional qubits. Allocate only the sites touched by this circuit.
    instructions = json.loads(payload)["instructions"]
    names = sorted({q for op in instructions for q in op["locus"]})
    width = len(names)
    if width > 20:
        msg = "Rehearsal needs more than 20 active sites"
        raise ValueError(msg)
    wire = {name: index for index, name in enumerate(names)}
    state = np.zeros((2,) * width, dtype=complex)
    state[(0,) * width] = 1
    reads = []
    for item in instructions:
        locus = [wire[q] for q in item["locus"]]
        if item["name"] == "measure":
            reads.extend(locus)
        elif item["name"] == "prx":
            angle, phase = item["args"]["angle"], item["args"]["phase"]
            off = -1j * np.sin(angle / 2)
            gate = np.array([
                [np.cos(angle / 2), off * np.exp(-1j * phase)],
                [off * np.exp(1j * phase), np.cos(angle / 2)],
            ])
            state = np.moveaxis(np.tensordot(gate, state, axes=(1, locus[0])), 0, locus[0])
        elif item["name"] == "cz":
            index = [slice(None)] * width
            index[locus[0]] = index[locus[1]] = 1
            state[tuple(index)] *= -1
        else:
            msg = f"Unexpected native instruction {item['name']}"
            raise ValueError(msg)
    probabilities = np.abs(state.reshape(-1)) ** 2
    draws = rng.multinomial(shots, probabilities / probabilities.sum())
    counts = {}
    for basis, count in enumerate(draws):
        if count:
            bits = format(basis, f"0{width}b")  # bits[w] is the outcome of wire w
            raw = "".join(bits[q] for q in reversed(reads))
            counts[raw] = counts.get(raw, 0) + int(count)
    return counts

# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

"""Walker execution using Amazon Braket AFQMC."""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
from afqmc.qmc.classical import classical_afqmc, full_imag_time_evolution, imag_time_propogator
from afqmc.qmc.quantum_shadow import cqa_afqmc, cqa_imag_time_evolution, cqa_imag_time_propogator

if TYPE_CHECKING:
    from collections.abc import Iterator

    from afqmc.trial_wavefunction.quantum_ovlp import QTrial
    from afqmc.trial_wavefunction.single_slater import SingleSlater
    from afqmc.utils.chemical_preparation import ChemicalProperties
    from mpi4py.MPI import Comm


def local_afqmc(
    num_walkers: int,
    num_steps: int,
    dtau: float,
    trial: QTrial | SingleSlater,
    psi0: np.ndarray,
    *,
    prop: ChemicalProperties | None = None,
    workers: int = 1,
) -> tuple[np.ndarray, np.ndarray]:
    """Run upstream full trajectories with independent OS-entropy initialization.

    Supply ``prop`` for classical propagation. ``workers`` bounds the upstream
    process pool; each trajectory initializes its own random stream.

    Returns:
        Per-walker energies and pre-step weights.
    """
    if prop is None:
        return cqa_afqmc(num_walkers, num_steps, dtau, trial, psi0, max_pool=workers)
    return classical_afqmc(num_walkers, num_steps, dtau, trial, prop, max_pool=workers)


def mpi_afqmc(
    comm: Comm,
    inputs: tuple[int, int, int, float, QTrial, SingleSlater, ChemicalProperties, np.ndarray] | None = None,
    *,
    walker_seed: int | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None:
    """Run upstream full trajectories for this rank's share of the walkers.

    Rank zero supplies ``inputs`` as walker count, quantum steps, classical
    steps, time step, quantum trial, classical trial, chemical properties, and
    initial walker; the other ranks pass only ``comm``. When supplied, the
    root's walker seed selects deterministic streams by ensemble and global walker
    index, so the result does not depend on the number of ranks. A seeded walker
    whose weight turns negative or non-finite stops, and its later weights are
    NaN: the other walkers finish and the caller decides what to do.

    Returns:
        Quantum energies/weights and classical energies/weights on rank zero,
        each with shape ``(num_walkers, steps)``; None on the other ranks.
    """
    timing_path = os.environ.get("AFQMC_WALKER_TIMINGS")
    trace_root = bool(timing_path) and comm.rank == 0
    if trace_root:
        broadcast_utc = time.time_ns()
        broadcast_start = time.perf_counter_ns()
    inputs, walker_seed = comm.bcast((inputs, walker_seed), root=0)
    if trace_root:
        broadcast_elapsed = time.perf_counter_ns() - broadcast_start
    num_walkers, quantum_steps, classical_steps, dtau, quantum_trial, classical_trial, prop, psi0 = inputs
    count = len(range(comm.rank, num_walkers, comm.size))
    classical_shift = classical_trial.compute_trial_energy(prop)
    samples: list[dict[str, int | str]] = []

    def walkers(ensemble: str) -> Iterator[int]:
        if not timing_path:
            yield from range(count)
            return
        for local_index in range(count):
            utc = time.time_ns()
            cpu = time.process_time_ns()
            start = time.perf_counter_ns()
            yield local_index
            samples.append({
                "ensemble": ensemble,
                "rank_local_index": local_index,
                "walker_id": comm.rank + local_index * comm.size,
                "start_unix_ns": utc,
                "elapsed_ns": time.perf_counter_ns() - start,
                "process_cpu_ns": time.process_time_ns() - cpu,
            })

    def seeded_trajectory(ensemble: int, local_index: int) -> tuple[np.ndarray, np.ndarray]:
        # Upstream full-trajectory wrappers reseed from OS entropy on entry.
        index = comm.rank + local_index * comm.size
        seed_words = np.random.SeedSequence([walker_seed, ensemble, index]).generate_state(4)
        np.random.seed(seed_words)  # ruff: ignore[numpy-legacy-random] - Both upstream step kernels draw from this RNG.
        steps = quantum_steps if ensemble == 0 else classical_steps
        energies = np.zeros(steps, dtype=complex)
        weights = np.zeros(steps)
        walker, weight = psi0.copy(), 1.0
        for step in range(steps):
            weights[step] = weight
            if ensemble == 0:
                energy, walker, weight = cqa_imag_time_propogator(
                    dtau, quantum_trial, walker, weight, quantum_trial.E_shift
                )
            else:
                energy, walker, weight = imag_time_propogator(
                    dtau, classical_trial, walker, weight, prop, float(classical_shift.real)
                )
            energies[step] = energy
            if not np.isfinite(weight) or weight < 0:
                # Stopping here would end every rank and lose a day of propagation. Mark the rest
                # of this walker instead: the caller saves all walkers and then rejects the run.
                sys.stderr.write(f"Invalid weight for walker {index} of ensemble {ensemble} at step {step}\n")
                weights[step + 1 :] = np.nan
                break
            if weight == 0:
                break
        return energies, weights

    trajectories = (
        [
            cqa_imag_time_evolution(quantum_steps, dtau, quantum_trial, quantum_trial.E_shift, psi0, 1.0)
            if walker_seed is None
            else seeded_trajectory(0, i)
            for i in walkers("shadow")
        ],
        [
            full_imag_time_evolution(
                classical_steps, dtau, classical_trial, prop, classical_shift, classical_trial.psi0, 1.0
            )
            if walker_seed is None
            else seeded_trajectory(1, i)
            for i in walkers("classical")
        ],
    )
    rank_timing = {"rank": comm.rank, "host": socket.gethostname(), "samples": samples} if timing_path else None
    if trace_root:
        gather_utc = time.time_ns()
        gather_start = time.perf_counter_ns()
    gathered = comm.gather((trajectories, rank_timing), root=0)
    if trace_root:
        gather_elapsed = time.perf_counter_ns() - gather_start
        gathered[0][1]["collectives"] = [
            {"name": "comm.bcast()", "start_unix_ns": broadcast_utc, "elapsed_ns": broadcast_elapsed},
            {"name": "comm.gather()", "start_unix_ns": gather_utc, "elapsed_ns": gather_elapsed},
        ]
    if comm.rank != 0:
        return None
    if timing_path:
        Path(timing_path).write_text(json.dumps([timing for _, timing in gathered]) + "\n", encoding="utf-8")
    arrays = []
    for ensemble in range(2):
        energies, weights = zip(*(trajectory for rank, _ in gathered for trajectory in rank[ensemble]), strict=True)
        e, w = np.array(energies), np.array(weights)
        if walker_seed is not None:
            order = np.argsort([i for rank in range(comm.size) for i in range(rank, num_walkers, comm.size)])
            e, w = e[order], w[order]
        arrays.extend((e, w))
    return tuple(arrays)

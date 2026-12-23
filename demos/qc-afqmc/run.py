# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

"""Run the matchgate-shadow H2 experiment with MQT Core and a QDMI device."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import multiprocessing as mp
import os
import sys
import time
from contextlib import suppress
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING

sys.path.insert(
    0,
    str(Path(__file__).resolve().parent / "upstream/examples/hybrid_quantum_algorithms/Quantum_Monte_Carlo_Chemistry"),
)

import numpy as np
from afqmc.shadow_collection import run as collect_shadows
from afqmc.trial_wavefunction.quantum_ovlp import QTrial
from afqmc.trial_wavefunction.single_slater import SingleSlater
from afqmc.utils.chemical_preparation import chemistry_preparation
from afqmc.utils.shadow import shadow_from_json
from matplotlib.figure import Figure
from mqt.core.mlir import CompilationOptions
from mqt.core.plugins.pennylane import DDSIMDevice, QDMIDevice
from mqt.core.qdmi import builtin_driver
from pyscf import fci, gto, lib

from allocated_device import resolve_device
from qmc import local_afqmc, mpi_afqmc

if TYPE_CHECKING:
    from mpi4py.MPI import Comm

DEFAULT_DEVICE_ID = "mqt.ddsim.default"
WORKLOADS = {
    "smoke": {"shadows": 4, "shots": 16, "walkers": 4, "quantum_steps": 3, "classical_steps": 3},
    "default": {"shadows": 128, "shots": 100, "walkers": 4, "quantum_steps": 8, "classical_steps": 8},
    "full": {"shadows": 4000, "shots": 100, "walkers": 1440, "quantum_steps": 100, "classical_steps": 600},
}
DTAU = 0.005


def shadow_device(device_id: str, seed: int) -> QDMIDevice:
    """Open the selected device for four-wire shadows with seeded compilation.

    Returns:
        Core's PennyLane device, compiling for and executing on the same QDMI device.
    """
    options = CompilationOptions(seed=seed)
    if device_id == DEFAULT_DEVICE_ID:
        os.environ.setdefault("MQT_CORE_DD_WORKER_BUDGET", os.environ.get("SLURM_CPUS_PER_TASK", "1"))
        return DDSIMDevice(wires=4, seed=seed, compile_options=options)
    return QDMIDevice(device_id, wires=4, compile_options=options)


def measure(args: argparse.Namespace) -> None:
    """Sample the trial-state shadows on the allocated device and save them.

    Raises:
        ValueError: If the returned shadows, permutations or shot totals are incomplete.
    """
    workload = WORKLOADS[args.workload]
    device_id = resolve_device(args.device, builtin_driver.registered_device_ids(), default=DEFAULT_DEVICE_ID)
    device = shadow_device(device_id, args.seed)
    os.environ["SEED"] = str(args.seed)  # Upstream seeds its single shadow-generation call from SEED.
    args.output.mkdir(parents=True, exist_ok=True)
    try:
        counts, permutations = collect_shadows(workload["shadows"], workload["shots"], device)
    finally:
        # Report each shared handle once, even when collection fails.
        entries = device.last_job.entries if device.last_job else ()
        for attempt in (a for entry in entries for a in entry.attempts):
            if attempt.handle is not None and attempt.program_index == 0:
                with suppress(Exception):
                    sys.stderr.write(f"QDMI job ID: {attempt.handle.id}\n")
    if (
        len(counts) != workload["shadows"]
        or len(permutations) != len(counts)
        or any(sum(snapshot.values()) != workload["shots"] for snapshot in counts)
    ):
        msg = "Incomplete shadow measurements or signed permutations"
        raise ValueError(msg)
    measurements = {
        "molecule": {"bond_length_angstrom": args.bond_length, "basis": "sto-3g", "trial_angle_radians": 0.12},
        "workload": {"name": args.workload, **workload},
        "device": device_id,
        "seed": args.seed,
        "qdmi_jobs": device.submitted_jobs,
        "output": counts,
        "Q_save": permutations,
    }
    path = args.output / "measurements.json"
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(measurements) + "\n", encoding="utf-8")
    temporary.replace(path)


def propagate(args: argparse.Namespace, comm: Comm | None = None) -> None:
    """Reconstruct the trial from saved shadows, propagate walkers, and save results.

    Raises:
        ValueError: If the reconstructed H₃⁺ chemistry differs from the measurement.
    """
    start_unix_ns = time.time_ns()
    start = time.perf_counter_ns()
    saved_measurements = (args.output / "measurements.json").read_bytes()
    measurements = json.loads(saved_measurements)
    molecule, workload = measurements["molecule"], measurements["workload"]
    num_walkers, quantum_steps, classical_steps = (
        workload[key] for key in ("walkers", "quantum_steps", "classical_steps")
    )
    lib.num_threads(1)
    shadow = shadow_from_json(measurements["output"], measurements["Q_save"])
    is_h3plus = molecule.get("molecule") == "H3+"
    if is_h3plus:
        from afqmc.h3plus import build_chemistry  # ruff: ignore[import-outside-top-level] - H₃⁺ only.

        prop, rebuilt = build_chemistry(mo_coeff=molecule["mo_coeff"])
        for key in (
            "basis",
            "geometry_angstrom",
            "active_orbitals_1based",
            "active_electrons",
            "num_qubits",
            "mo_coeff_sha256",
        ):
            if molecule[key] != rebuilt[key]:
                msg = f"H3+ measurement chemistry differs at {key}"
                raise ValueError(msg)
        hf_energy, fci_energy = rebuilt["hartree_fock_energy_hartree"], rebuilt["reference_energy_hartree"]
    else:
        mol = gto.M(
            atom=f"H 0 0 0; H 0 0 {molecule['bond_length_angstrom']}",
            basis=molecule["basis"],
            unit="Angstrom",
            verbose=0,
        )
        hf = mol.RHF().run()
        assert hf.converged, "Hartree-Fock did not converge."
        hf_energy = hf.e_tot
        fci_energy, _ = fci.FCI(hf).kernel()
        prop = chemistry_preparation(mol, hf)
    assert np.isfinite(fci_energy)
    assert fci_energy <= hf_energy + 1e-8, "FCI reference exceeds the variational Hartree-Fock energy."
    psi0 = np.eye(2 * prop.nbasis, prop.nup + prop.ndown)
    quantum_trial = QTrial(prop, shadow)
    classical_trial = SingleSlater(prop, psi0)

    prepared = time.perf_counter_ns()
    if comm is not None:
        workers = comm.size
        results = mpi_afqmc(
            comm,
            (num_walkers, quantum_steps, classical_steps, DTAU, quantum_trial, classical_trial, prop, psi0),
            walker_seed=measurements["seed"],
            # A checkpoint continues only the propagation of these very measurements.
            checkpoints=args.checkpoints,
            checkpoint_tag=hashlib.sha256(saved_measurements).hexdigest(),
        )
        assert results is not None
        quantum_local, quantum_weights, classical_local, classical_weights = results
        # Keep the walkers before any check below can discard hours of propagation.
        np.savez_compressed(
            args.output / "walkers.npz",
            quantum_local_energies=quantum_local,
            quantum_weights=quantum_weights,
            classical_local_energies=classical_local,
            classical_weights=classical_weights,
        )
    else:
        workers = min(args.workers, num_walkers)
        quantum_local, quantum_weights = local_afqmc(
            num_walkers, quantum_steps, DTAU, quantum_trial, psi0, workers=workers
        )
        classical_local, classical_weights = local_afqmc(
            num_walkers, classical_steps, DTAU, classical_trial, classical_trial.psi0, prop=prop, workers=workers
        )

    propagated = time.perf_counter_ns()
    for energies, weights, steps in (
        (quantum_local, quantum_weights, quantum_steps),
        (classical_local, classical_weights, classical_steps),
    ):
        assert energies.shape == weights.shape == (num_walkers, steps)
        assert np.isfinite(energies).all(), "AFQMC produced non-finite local energies."
        assert np.isfinite(weights).all()
        assert (weights >= 0).all()
        assert (weights.sum(axis=0) > 0).all(), "All walkers lost their weight."
    quantum_energy = np.real(np.average(quantum_local, weights=quantum_weights, axis=0))
    classical_energy = np.real(np.average(classical_local, weights=classical_weights, axis=0))
    quantum_time = DTAU * np.arange(quantum_steps)
    classical_time = DTAU * np.arange(classical_steps)
    if workload["name"] == "smoke":
        # A loose small-system sanity bound, not a confidence interval or convergence claim.
        assert abs(quantum_energy[-1] - fci_energy) < 0.25
        assert abs(classical_energy[-1] - fci_energy) < 0.25

    np.savez_compressed(
        args.output / "results.npz",
        quantum_local_energies=quantum_local,
        quantum_weights=quantum_weights,
        quantum_energy=quantum_energy,
        quantum_time=quantum_time,
        classical_local_energies=classical_local,
        classical_weights=classical_weights,
        classical_energy=classical_energy,
        classical_time=classical_time,
        **{f"shadow_{key}": value for key, value in shadow.items()},
    )
    summary = {
        "molecule": molecule,
        "workload": workload,
        "device": measurements["device"],
        "seed": measurements["seed"],
        "qdmi_jobs": measurements["qdmi_jobs"],
        "dtau": DTAU,
        "workers": workers,
        "hartree_fock_energy": float(hf_energy),
        "fci_energy": float(fci_energy),
        "final_quantum_energy": float(quantum_energy[-1]),
        "final_classical_energy": float(classical_energy[-1]),
        "versions": {name: version(name) for name in ("mqt-core", "pennylane", "pyscf")},
    }
    if comm is not None:
        summary["walker_seed"] = measurements["seed"]
        summary["walker_rng"] = (
            "np.random.seed(SeedSequence([walker_seed, ensemble, walker_id]).generate_state(4)); shadow=0 classical=1"
        )
    if "upstream_revision" in measurements:
        summary["upstream_revision"] = measurements["upstream_revision"]
    if os.environ.get("AFQMC_WALKER_TIMINGS"):
        summary["propagation_start_unix_ns"] = start_unix_ns
        summary["rank_zero_elapsed_ns"] = {
            "load_shadows_chemistry_and_trials": prepared - start,
            "propagation_call_including_collectives": propagated - prepared,
            "validation_reduction_and_save_arrays": time.perf_counter_ns() - propagated,
        }
    (args.output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    figure = Figure(figsize=(7, 4))
    axis = figure.subplots()
    axis.plot(quantum_time, quantum_energy, ".-", label="Quantum-assisted AFQMC")
    axis.plot(classical_time, classical_energy, ".-", label="Classical AFQMC")
    axis.axhline(fci_energy, color="black", linestyle="--", label="FCI")
    axis.axhline(hf_energy, color="gray", linestyle=":", label="Hartree-Fock")
    axis.set(
        xlabel="Imaginary time (1/hartree)",
        ylabel="Energy (hartree)",
        title=f"{molecule.get('molecule', 'H2')} matchgate-shadow AFQMC",
    )
    axis.legend()
    figure.tight_layout()
    figure.savefig(args.output / "energies.png", dpi=160)


def main() -> None:
    """Prepare H2, measure its trial state, propagate walkers, and save results."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--stage", choices=("all", "measure", "propagate"), default="all", help="Run the full workflow or one stage."
    )
    parser.add_argument("--device", help=f"QDMI device ID (allocated device in Slurm; locally {DEFAULT_DEVICE_ID}).")
    workload = parser.add_mutually_exclusive_group()
    workload.add_argument(
        "--full", dest="workload", action="store_const", const="full", help="Use the upstream notebook workload."
    )
    workload.add_argument(
        "--smoke", dest="workload", action="store_const", const="smoke", help="Use a minimal integration workload."
    )
    parser.set_defaults(workload="default")
    parser.add_argument("--bond-length", type=float, default=0.75, help="H2 bond length in angstrom (STO-3G).")
    parser.add_argument(
        "--seed",
        type=int,
        default=7,
        help="Quantum preparation and sampling seed (default: 7); it also seeds MPI walkers, local ones use OS entropy.",
    )
    parser.add_argument(
        "--workers", type=int, default=1, help="Local AFQMC worker processes (default: 1; ignored with MPI)."
    )
    parser.add_argument("--mpi", action="store_true", help="Distribute propagation over the launched MPI ranks.")
    parser.add_argument(
        "--checkpoints",
        type=Path,
        help="With --mpi: directory shared by all ranks in which walkers save their state and continue from it.",
    )
    parser.add_argument("--output", type=Path, default=Path("results"), help="Output directory (default: results).")
    args = parser.parse_args()
    if not math.isfinite(args.bond_length) or args.bond_length <= 0:
        parser.error("--bond-length must be positive and finite")
    if args.workers < 1 or args.seed not in range(2**32):
        parser.error("--workers must be positive and --seed must be an unsigned 32-bit integer")
    if args.mpi and args.stage != "propagate":
        parser.error("--mpi requires --stage propagate")
    if args.checkpoints and not args.mpi:
        parser.error("--checkpoints requires --mpi")

    if args.mpi:
        from mpi4py import MPI  # ruff: ignore[import-outside-top-level] - Only the distributed stage initializes MPI.

        if MPI.COMM_WORLD.rank == 0:
            propagate(args, MPI.COMM_WORLD)
        else:
            mpi_afqmc(MPI.COMM_WORLD)
        return
    if args.stage in {"all", "measure"}:
        measure(args)
    if args.stage in {"all", "propagate"}:
        propagate(args)


if __name__ == "__main__":
    mp.set_start_method("spawn")
    main()

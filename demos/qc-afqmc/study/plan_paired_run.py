"""Plan the study's hardware jobs within the selected devices' limits."""

import argparse
import hashlib
import json
from pathlib import Path

STUDY_BATCH_LIMIT = 100


def batch_sizes(circuits, maximum):
    """Split an ordered corpus once, truncating the last job to the remaining circuits."""
    if circuits < 1 or maximum < 1:
        raise ValueError("Circuit count and maximum batch size must be positive")
    sizes = []
    size = 1
    while size < maximum and size <= circuits:
        sizes.append(size)
        circuits -= size
        size *= 2
    full, tail = divmod(circuits, maximum)
    sizes.extend([maximum] * full)
    if tail:
        sizes.append(tail)
    return sizes


def choose_workload(circuits, eqe, shots_per_circuit=None, fixed_batch_size=None):
    """Batches and shots within the EQE1 limits you confirmed and the study's own batch limit.

    Emerald's limits are not asked for: its driver refuses a job outside them before sending it.
    """
    if min(eqe.values()) < 1:
        raise ValueError("Confirmed device limits must be positive")

    largest_batch = min(circuits, STUDY_BATCH_LIMIT, eqe["max_circuits"])
    per_circuit = eqe["max_shots_per_circuit"]
    if shots_per_circuit is not None:
        if not 1 <= shots_per_circuit <= per_circuit:
            raise ValueError("Requested shots per circuit outside the EQE1 limit")
        per_circuit = shots_per_circuit
    per_job = eqe["max_shots_per_job"]
    if fixed_batch_size is not None:
        if not 1 <= fixed_batch_size <= largest_batch or circuits % fixed_batch_size:
            raise ValueError("Fixed batch size must divide the corpus and fit both devices' circuit limits")
        candidates = [fixed_batch_size]
    else:
        candidates = range(max(batch_sizes(circuits, largest_batch)), 0, -1)
    for batch in candidates:
        sizes = [batch] * (circuits // batch) if fixed_batch_size is not None else batch_sizes(circuits, batch)
        shots = min(per_circuit, per_job // batch)
        if shots >= 1 and (shots_per_circuit is None or shots == shots_per_circuit):
            return {"batch_size": batch, "batch_sizes": sizes, "shots_per_circuit": shots,
                    "common_batch_limit": min(largest_batch, per_job // shots),
                    "jobs_per_device": len(sizes), "last_batch_size": sizes[-1],
                    "shots_per_device": circuits * shots}
    raise ValueError("No common positive batch and shot count satisfies the supplied limits")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", required=True, type=Path, help="Output directory from live hardware compilation")
    parser.add_argument("--eqe-max-circuits", default=STUDY_BATCH_LIMIT, type=int,
                        help="Confirmed EQE1 circuit limit per job")
    parser.add_argument("--fixed-batch-size", type=int, help="Use exactly this many circuits in every paired job")
    parser.add_argument("--eqe-max-shots-per-circuit", required=True, type=int)
    parser.add_argument("--eqe-max-shots-per-job", required=True, type=int)
    parser.add_argument("--shots-per-circuit", type=int, help="Use exactly this many shots in every job")
    parser.add_argument("--offline", action="store_true",
                        help="Plan a corpus compiled from saved targets, for the simulator rehearsal only")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        manifest_bytes = (args.corpus / "manifest.json").read_bytes()
        manifest = json.loads(manifest_bytes)
        circuits = len(manifest["native_circuits"])
        eqe_limits = {"max_circuits": args.eqe_max_circuits, "max_shots_per_circuit": args.eqe_max_shots_per_circuit,
                      "max_shots_per_job": args.eqe_max_shots_per_job}
        limits = {"eqe": eqe_limits}
        devices = set(manifest["devices"])
        compilation = manifest.get("compilation")
        if args.offline and compilation is None:
            compilation = f"live-qdmi-{next(iter(devices))}" if len(devices) == 1 else "live-qdmi-paired"
        if compilation == "live-qdmi-eqe" and devices == {"eqe"}:
            batch, shots = args.fixed_batch_size, args.shots_per_circuit
            if not batch or not 1 <= batch <= min(STUDY_BATCH_LIMIT, circuits) or circuits % batch:
                raise ValueError("EQE1 requires a fixed batch size dividing the corpus")
            if (not shots or not 1 <= shots <= args.eqe_max_shots_per_circuit
                    or circuits > args.eqe_max_circuits or circuits * shots > args.eqe_max_shots_per_job):
                raise ValueError("The complete EQE1 corpus must fit in one job at the requested shots per circuit")
            workload = dict(batch_size=batch, batch_sizes=[batch] * (circuits // batch), shots_per_circuit=shots,
                            jobs_per_device=circuits // batch, last_batch_size=batch, shots_per_device=circuits * shots)
        elif ((compilation == "live-qdmi-paired" and devices == {"eqe", "emerald"})
              or (compilation == "live-qdmi-emerald" and devices == {"emerald"})):
            # An Emerald arm that prepared for itself keeps the batches of the EQE1 arm it is compared with.
            workload = choose_workload(circuits, eqe_limits, args.shots_per_circuit, args.fixed_batch_size)
        else:
            raise ValueError("Expected a live EQE1, Emerald or EQE1/Emerald corpus")
        if args.fixed_batch_size is not None:
            workload["batch_schedule_kind"] = "fixed"
        if args.offline:
            workload["offline_rehearsal"] = True
        plan = {"manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(), "circuits": circuits, **workload,
                "limits": limits}
        with args.output.open("x", encoding="utf-8") as output:
            print(json.dumps(plan, indent=2), file=output)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(f"Wrote {args.output}: up to {workload['batch_size']} circuits per batch, {workload['shots_per_circuit']} shots per "
          f"circuit, {workload['jobs_per_device']} jobs and {workload['shots_per_device']:,} shots per device.")


if __name__ == "__main__":
    main()

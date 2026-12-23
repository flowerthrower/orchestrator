"""Plan the study's hardware jobs within the selected devices' limits."""

import argparse
import hashlib
import json
from pathlib import Path

STUDY_BATCH_LIMIT = 100


def read_emerald_limits(path):
    """Read the capability records of a rehearsal corpus, which has only placeholder limits."""
    limits, capabilities = {}, {}
    with path.open("rb") as stream:
        for line in stream:
            record = json.loads(line)
            name = record["event"]
            if name in {"shots_minimum", "shots_maximum", "maximum_executables", "minimum_total_shots", "maximum_total_shots"}:
                limits[name] = record["value"]
            elif name in {"physical_qubits", "verbatim"}:
                capabilities[name] = record["value"]
    if capabilities != {"physical_qubits": 1, "verbatim": 1}:
        raise ValueError(f"{path}: Emerald must advertise physical qubits and verbatim execution")
    return limits


def corpus_limits(corpus, manifest):
    directory = corpus / "compile" / "emerald"
    expected = manifest["devices"]["emerald"].get("braket_capabilities_sha256")
    if expected is None:  # compiled from saved targets, without the device
        return read_emerald_limits(directory / "native.jsonl")
    raw = (directory / "capabilities.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("Emerald capabilities do not match the compiled corpus")
    limits = json.loads(raw)
    if limits.pop("physical_qubits", None) is not True or limits.pop("verbatim", None) is not True:
        raise ValueError("Emerald must advertise physical qubits and verbatim execution")
    return limits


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


def choose_workload(circuits, emerald, eqe, emerald_max_shots_per_job=None, shots_per_circuit=None,
                    fixed_batch_size=None):
    keys = ("shots_minimum", "shots_maximum", "maximum_executables", "minimum_total_shots", "maximum_total_shots")
    if not isinstance(emerald, dict) or any(type(emerald.get(k)) is not int or emerald[k] < 0 for k in keys):
        raise ValueError("Emerald capabilities must contain the shot range and all three ProgramSet limits")
    if (emerald["shots_minimum"] > emerald["shots_maximum"]
            or emerald["minimum_total_shots"] > emerald["maximum_total_shots"]):
        raise ValueError("Inconsistent Emerald shot range")
    if min(eqe.values()) < 1 or (emerald_max_shots_per_job is not None and emerald_max_shots_per_job < 1):
        raise ValueError("Confirmed device limits must be positive")

    largest_batch = min(circuits, STUDY_BATCH_LIMIT, eqe["max_circuits"], emerald["maximum_executables"])
    per_circuit = min(eqe["max_shots_per_circuit"], emerald["shots_maximum"])
    if shots_per_circuit is not None:
        if not max(1, emerald["shots_minimum"]) <= shots_per_circuit <= per_circuit:
            raise ValueError("Requested shots per circuit outside the common device limits")
        per_circuit = shots_per_circuit
    per_job = min(eqe["max_shots_per_job"], emerald["maximum_total_shots"])
    if emerald_max_shots_per_job is not None:
        per_job = min(per_job, emerald_max_shots_per_job)
    if fixed_batch_size is not None:
        if not 1 <= fixed_batch_size <= largest_batch or circuits % fixed_batch_size:
            raise ValueError("Fixed batch size must divide the corpus and fit both devices' circuit limits")
        candidates = [fixed_batch_size]
    else:
        candidates = range(max(batch_sizes(circuits, largest_batch)), 0, -1)
    for batch in candidates:
        sizes = [batch] * (circuits // batch) if fixed_batch_size is not None else batch_sizes(circuits, batch)
        shots = min(per_circuit, per_job // batch)
        if (shots >= max(1, emerald["shots_minimum"]) and min(sizes) * shots >= emerald["minimum_total_shots"]
                and (shots_per_circuit is None or shots == shots_per_circuit)):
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
    parser.add_argument("--emerald-max-shots-per-job", type=int,
                        help="Additional total-shot ceiling for this AWS account or reservation")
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
            compilation = "live-qdmi-eqe" if devices == {"eqe"} else "live-qdmi-paired"
        if compilation == "live-qdmi-eqe" and devices == {"eqe"}:
            batch, shots = args.fixed_batch_size, args.shots_per_circuit
            if not batch or not 1 <= batch <= min(STUDY_BATCH_LIMIT, circuits) or circuits % batch:
                raise ValueError("EQE1 requires a fixed batch size dividing the corpus")
            if (not shots or not 1 <= shots <= args.eqe_max_shots_per_circuit
                    or circuits > args.eqe_max_circuits or circuits * shots > args.eqe_max_shots_per_job):
                raise ValueError("The complete EQE1 corpus must fit in one job at the requested shots per circuit")
            workload = dict(batch_size=batch, batch_sizes=[batch] * (circuits // batch), shots_per_circuit=shots,
                            jobs_per_device=circuits // batch, last_batch_size=batch, shots_per_device=circuits * shots)
        elif compilation == "live-qdmi-paired" and devices == {"eqe", "emerald"}:
            advertised = corpus_limits(args.corpus, manifest)
            limits["emerald"] = {"advertised": advertised, "max_shots_per_job": args.emerald_max_shots_per_job}
            workload = choose_workload(circuits, advertised, eqe_limits, args.emerald_max_shots_per_job,
                                       args.shots_per_circuit, args.fixed_batch_size)
        else:
            raise ValueError("Expected a live EQE1 or EQE1/Emerald corpus")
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

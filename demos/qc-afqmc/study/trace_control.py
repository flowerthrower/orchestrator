"""Compare traced and baseline preparation or submission of the same two circuits."""

import argparse
import json
import os
from pathlib import Path
import socket
from statistics import median
import subprocess
import sys
from time import perf_counter_ns

from plot_timings import read_records

# Two circuits, so that a control job is a batch like every job of a measurement: Braket takes
# a single circuit as a task of another kind. Controls from before 2026-12-23 hold one circuit.
CIRCUITS = 2


def observation(run, device, traced):
    events = {row["event"]: row for row in read_records(run / "measure.jsonl")}
    receipt, = read_records(run / "accepted-jobs.jsonl")
    circuits = receipt["circuits"]
    stage, workload = events["stage_start"], events["measurement_start"]
    counts = json.loads((run / "measurements.json").read_text())
    histograms = counts["output"]
    if ("measurement_end" not in events or len(circuits) not in {1, CIRCUITS}
            or workload["shadows"] != len(circuits) or workload["batch_size"] != len(circuits)
            or workload["timing_baseline"] != (not traced) or workload["native_trace"] != traced
            or receipt["device"] != device or workload["execution_device"] != device
            or [circuit["corpus_index"] for circuit in circuits] != list(range(len(circuits)))
            or len(histograms) != len(circuits)
            or any(sum(histogram.values()) != workload["shots"] for histogram in histograms)
            or not stage["slurm_job_id"]):
        raise ValueError(f"{run}: expected a completed control job of {CIRCUITS} circuits on {device}")
    traces = ["native.jsonl"] + (["aws-sdk.jsonl"] if device.startswith("amazon.braket.") else [])
    for filename in traces:
        path = run / filename
        if (path.is_file() and path.stat().st_size > 0) != traced:
            raise ValueError(f"{run}: unexpected or missing {filename} for this timing mode")
    returned, read = events["submission_return"], events["batch_counts_received"]
    start = returned["submit_start_ns"]
    metrics = {
        "device_open_ms": (events["device_open_end"]["monotonic_ns"] - events["device_open_start"]["monotonic_ns"]) / 1e6,
        "submit_call_ms": (returned["submit_end_ns"] - start) / 1e6,
        "submit_to_id_ms": (events["submission_accepted"]["id_return_ns"] - start) / 1e6,
        "wait_to_terminal_ms": (events["terminal_observed"]["monotonic_ns"] - events["collection_start"]["monotonic_ns"]) / 1e6,
        "retrieval_ms": (read["retrieval_end_ns"] - read["retrieval_start_ns"]) / 1e6,
        "submit_to_counts_ms": (read["retrieval_end_ns"] - start) / 1e6,
        "submit_to_counts_process_cpu_ms": read["submit_to_counts_process_cpu_ns"] / 1e6,
        "verify_and_archive_ms": (events["collection_end"]["monotonic_ns"] - read["retrieval_end_ns"]) / 1e6,
    }
    return {
        "device": device, "hostname": stage["hostname"], "slurm_job_id": stage["slurm_job_id"],
        "manifest_sha256": receipt["manifest_sha256"],
        "payload_sha256": [circuit["payload_sha256"] for circuit in circuits],
        "shots": workload["shots"], "provider_revision": workload["provider_revision"],
        "poll_interval_seconds": workload["poll_interval_seconds"], "polling_policy": workload["polling_policy"],
    }, {
        "job_id": receipt["job_id"], "calibration_id": workload.get("calibration_id"),
        "polls": events["terminal_observed"]["poll_count"], "start_unix_ns": stage["unix_ns"], "metrics": metrics,
    }


def preparation_control(corpus, arguments):
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--shadows", type=int)
    parser.add_argument("--live-qdmi", action="store_true")
    parser.add_argument("--molecule")
    parser.add_argument("--aws-backend")
    args, _ = parser.parse_known_args(arguments)
    if not (args.shadows == CIRCUITS and args.live_qdmi and args.molecule == "h3plus" and args.aws_backend == "emerald"):
        raise ValueError(f"Preparation control requires {CIRCUITS} H3+ shadows on live EQE and Emerald targets.")
    dest = corpus.parent / "control" / "preparation.json"
    result = {"observations_per_mode": 1, "order": ["traced", "baseline"],
              "hostname": socket.gethostname(), "slurm_job_id": os.getenv("SLURM_JOB_ID"),
              "scope": "Process launch through paired preparation exit, including live discovery, chemistry, compilation, validation and output.",
              "interpretation": "The difference also includes service response variability and OS/filesystem cache warming."}
    manifests = {}
    baseline_dir = corpus.with_name(corpus.name + "-baseline")
    try:
        for mode, directory in (("traced", corpus), ("baseline", baseline_dir)):
            command = [sys.executable, "-u", Path(__file__).with_name("prepare_paired.py"), *arguments, "--output", directory]
            if mode == "baseline":
                command.append("--timing-baseline")
            start = perf_counter_ns()
            status = subprocess.run(command).returncode
            result[mode] = {"elapsed_ms": (perf_counter_ns() - start) / 1e6, "exit_code": status}
            if status:
                raise RuntimeError(f"{mode} preparation exited with {status}")
            manifest = json.loads((directory / "manifest.json").read_text())
            if manifest["shadows"] != CIRCUITS or any(len(entries) != CIRCUITS for entries in manifest["artifacts"].values()):
                raise ValueError(f"{mode} preparation requires {CIRCUITS} compiled shadows per target")
            manifests[mode] = manifest
            result[mode]["calibration_ids"] = {k: v["calibration_id"] for k, v in manifest["devices"].items()}
            for label, files in (("shared", ["compile.jsonl"]), ("eqe", ["compile.jsonl", "native.jsonl"]),
                                 ("emerald", ["compile.jsonl", "native.jsonl", "aws-sdk.jsonl"])):
                for filename in files:
                    path = directory / "compile" / label / filename
                    if (path.exists() and path.stat().st_size > 0) != (mode == "traced"):
                        raise ValueError(f"{mode} preparation produced unexpected trace state for {path}")
        traced, baseline = manifests["traced"], manifests["baseline"]
        for key in ("provenance", "versions", "core_revision", "upstream_revision", "molecule", "trial", "seed", "shots", "Q_save",
                    "common_connectivity", "mapping_trials", "native_circuits", "artifacts"):
            if traced[key] != baseline[key]:
                raise ValueError(f"Traced and baseline preparation differ at {key}")
        for label in ("eqe", "emerald"):
            for key in ("device_id", "mapping", "mapping_names"):
                if traced["devices"][label][key] != baseline["devices"][label][key]:
                    raise ValueError(f"Traced and baseline {label} preparation differ at {key}")
            for artifact in traced["artifacts"][label]:
                if (corpus / artifact["file"]).read_bytes() != (baseline_dir / artifact["file"]).read_bytes():
                    raise ValueError(f"Traced and baseline payload bytes differ for {label}")
        result["payload_sha256"] = {arm: [entry["sha256"] for entry in entries]
                                    for arm, entries in traced["artifacts"].items()}
        result["calibration_ids_changed"] = result["traced"]["calibration_ids"] != result["baseline"]["calibration_ids"]
        result["traced_minus_baseline_ms"] = result["traced"]["elapsed_ms"] - result["baseline"]["elapsed_ms"]
    except Exception as error:
        result["error"] = str(error)
        raise
    finally:
        dest.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
        print(dest.resolve())


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--preparation":
        preparation_control(Path(sys.argv[2]), sys.argv[3:])
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Contains eqe/ and emerald/, each with traced/ and baseline/")
    root = parser.parse_args().directory
    result = {"interpretation": "Each repetition is one traced and one baseline job on the same circuits; which runs first "
                                "alternates. A single difference includes provider queue, transport and execution "
                                "variability, so read the median and the range over the repetitions."}
    prep = root / "preparation.json"
    if prep.is_file():
        result["preparation"] = json.loads(prep.read_text())
        if "error" in result["preparation"]:
            raise ValueError(f"{prep}: {result['preparation']['error']}")
    shown = {}
    for arm, device in (("eqe", "iqm.default"), ("emerald", "amazon.braket.iqm.emerald")):
        pair = root / arm
        # Numbered repetitions; a control from before repetitions holds one pair directly.
        repeats = sorted(path for path in pair.iterdir() if path.is_dir() and path.name.isdecimal()) or [pair]
        workload, rows, incomplete = None, [], []
        for repeat in repeats:
            if not all((repeat / mode / "measurements.json").is_file() for mode in ("traced", "baseline")):
                incomplete.append(repeat.name)
                continue
            current, traced = observation(repeat / "traced", device, True)
            other, baseline = observation(repeat / "baseline", device, False)
            if current != other or (workload is not None and current != workload):
                raise ValueError(f"{arm}: controls must use matching input, host and configuration")
            workload = current
            shown.setdefault(arm, repeat)
            rows.append({"repetition": repeat.name, "traced": traced, "baseline": baseline,
                         "first": "traced" if traced["start_unix_ns"] < baseline["start_unix_ns"] else "baseline",
                         "traced_minus_baseline_ms": {k: v - baseline["metrics"][k] for k, v in traced["metrics"].items()}})
        if not rows:
            raise ValueError(f"{arm}: no repetition finished both its traced and its baseline job")
        jobs = [row[mode]["job_id"] for row in rows for mode in ("traced", "baseline")]
        if len(set(jobs)) != len(jobs):
            raise ValueError(f"{arm}: every control job must be a provider job of its own")

        def spread(values):
            return {"median": median(values), "min": min(values), "max": max(values)}

        result[arm] = {
            "workload": workload, "observations_per_mode": len(rows), "incomplete_repetitions": incomplete,
            "repetitions": rows,
            "summary_ms": {metric: {"traced": spread([row["traced"]["metrics"][metric] for row in rows]),
                                    "baseline": spread([row["baseline"]["metrics"][metric] for row in rows]),
                                    "traced_minus_baseline": spread([row["traced_minus_baseline_ms"][metric] for row in rows])}
                           for metric in rows[0]["traced"]["metrics"]}}
    if any(result["eqe"]["workload"][k] != result["emerald"]["workload"][k] for k in ("manifest_sha256", "shots")):
        raise ValueError("Both devices must use the first circuits of the same corpus at the same shot count")
    for arm in ("eqe", "emerald"):
        pair = root / arm
        # The browser shows one pair side by side: the first repetition that finished.
        subprocess.run([sys.executable, Path(__file__).with_name("plot_timings.py"), shown[arm] / "traced",
                        "--compare-with", shown[arm] / "baseline", "-o", pair / "event-browser.html"], check=True)
    dest = root / "trace-control.json"
    dest.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    print(dest.resolve())


if __name__ == "__main__":
    main()

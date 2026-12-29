# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

"""Audit H₃⁺ programs, actual QDMI groups, histograms and timing evidence."""

import argparse
import json
import sys
from itertools import accumulate, chain, pairwise
from pathlib import Path

from measure import PROTOCOLS, validate_counts, write_json
from programs import DEVICES, SHOTS, check_sources, check_transfers, digest
from verify_wire import validate_prepared, verify


def records(path: Path) -> list[dict]:
    """Return the nonblank JSON records in file order."""
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def compilation_summary(manifest: dict, sizes: list[int]) -> dict:
    """Return Core revision, ordered input digest and CZ counts for the submitted groups."""
    circuits = manifest["native_circuits"]
    ordered = digest(b"".join(bytes.fromhex(r["source_ir_sha256"]) for r in circuits))
    cz = [sum(r["cz"] for r in circuits[first:end]) for first, end in pairwise(accumulate(sizes, initial=0))]
    return {
        "core_revision": manifest["core_revision"],
        "ordered_input_sha256": ordered,
        "cz_per_batch": cz,
        "cz_total": sum(cz),
    }


def compare_inputs(eqe: dict, emerald: dict) -> dict[str, int]:
    """Return the number of matching inputs and count device-specific CZ differences.

    Raises:
        ValueError: The workloads or ordered compiler inputs differ.
    """
    if any(eqe[k] != emerald[k] for k in ("seed", "shadows", "shots", "Q_save")):
        msg = "Different shadow permutations or workload"
        raise ValueError(msg)
    differences = 0
    for a, b in zip(eqe["native_circuits"], emerald["native_circuits"], strict=True):
        if a["source_ir_sha256"] != b["source_ir_sha256"]:
            msg = f"Different compiler inputs for shadow {a['index']}"
            raise ValueError(msg)
        differences += a["cz"] != b["cz"]
    return {"matched_inputs": eqe["shadows"], "different_cz_counts": differences}


def check_groups(receipts: list[dict], sizes: list[int], count: int) -> list[str]:
    """Return provider job IDs in submission order after checking contiguous coverage.

    Raises:
        ValueError: Job IDs or circuit ranges are incomplete or inconsistent.
    """
    first = 0
    ids = []
    for row, size in zip(receipts, sizes, strict=True):
        if row["first_program"] != first or row["programs"] != size or not row["job_id"] or row["job_id"] in ids:
            msg = "Invalid job ID, group size or circuit offset"
            raise ValueError(msg)
        ids.append(row["job_id"])
        first += size
    if first != count:
        msg = "Incomplete submission"
        raise ValueError(msg)
    return ids


def slurm_timing(pair: Path, primary: str) -> tuple[str | int, int]:
    """Return the final Slurm job ID and payload start in Unix nanoseconds.

    Raises:
        ValueError: The job failed or the stage, queue or node records are incomplete.
    """
    pipeline = json.loads((pair / f"{primary}-pipeline.json").read_bytes())
    (job,) = pipeline["jobs"]
    if not pipeline["all_batch_scripts_succeeded"] or not job["attempts"]:
        msg = "Slurm measurement has not finished successfully"
        raise ValueError(msg)
    attempt = job["attempts"][-1]
    if (
        "elapsed_ns" not in job["submission"]
        or not attempt["queue_seconds"]
        or not {"batch_start", "payload_start", "payload_exit", "batch_exit"} <= attempt["events"].keys()
    ):
        msg = "Missing Slurm stage or queue timings"
        raise ValueError(msg)
    logs = next((p / "logs" for p in pair.parents if (p / "logs").is_dir()), None)
    if not logs or not all(
        any(logs.glob(f"paired-measure-{job['job_id']}.attempt-*.{kind}.txt"))
        for kind in ("allocation", "host", "slurm-env")
    ):
        msg = "Missing node or scheduler snapshots"
        raise ValueError(msg)
    return job["job_id"], attempt["events"]["payload_start"]["unix_ns"]


def read_trace(primary: Path, label: str) -> list[dict]:
    """Validate the shared device session once before inspecting individual jobs.

    Returns:
        Native events for all measurement windows in this session.

    Raises:
        ValueError: The session is missing or has invalid timestamps.
    """
    native = records(primary / "native.jsonl")
    http = records(primary / "aws-sdk.jsonl") if label == "emerald" else native
    if not any(row["event"] == "session_init" for row in native):
        msg = "Missing device session"
        raise ValueError(msg)
    check_transfers(http, label)
    for row in chain(native, http if label == "emerald" else ()):
        if "end_ns" in row and row["end_ns"] < row["start_ns"]:
            msg = f"Negative duration for {row['event']}"
            raise ValueError(msg)
    return native


def check_trace(
    native: list[dict], label: str, ids: list[str], sizes: list[int], start: int, end: int
) -> dict[str, int]:
    """Check one measurement window because EQE1 can reuse handles in the replay.

    Returns:
        The number of waits and complete histograms.

    Raises:
        ValueError: Timing records are missing or inconsistent with the submitted jobs.
    """
    window = [row for row in native if start <= row["start_ns"] <= end]
    handles = {row["job"]: row["remote_id"] for row in window if row["event"] == "accepted"}
    submitted = [row["job"] for row in window if row["event"] == "job_submit"]
    if [handles.get(h) for h in submitted] != ids:
        msg = "Provider IDs differ from dispatch order"
        raise ValueError(msg)
    timings = {r["remote_id"]: r for r in window if r["event"] == "provider_timing"}
    if label == "emerald":
        timed = {
            key
            for key, r in timings.items()
            if r.get("status") == "COMPLETED" and 0 < r.get("created_at_unix_ms", 0) <= r.get("ended_at_unix_ms", 0)
        }
    else:
        timed = {
            key
            for key, r in timings.items()
            if r.get("status") in {"ready", "completed"} and any(e.get("timestamp") for e in r.get("timeline", []))
        }
    if not set(ids) <= timed:
        msg = "Missing provider timestamps"
        raise ValueError(msg)
    waits = [row for row in window if row["event"] == "job_wait"]
    if {r["job"] for r in waits} != set(submitted) or min(r["start_ns"] for r in waits) < max(
        row["end_ns"] for row in window if row["event"] == "job_submit"
    ):
        msg = "Expected complete dispatch before waiting"
        raise ValueError(msg)
    # QDMI histogram keys (1) and values (2) each need a data call after the size query.
    reads = {
        (r["job"], r["arguments"]["programIndex"], r["arguments"]["result"])
        for r in window
        if r["event"] == "job_get_results" and not r["arguments"]["sizeOnly"]
    }
    if not reads.issuperset(
        (h, i, kind) for h, n in zip(submitted, sizes, strict=True) for i in range(n) for kind in (1, 2)
    ):
        msg = "Incomplete native histogram timings"
        raise ValueError(msg)
    return {"wait_calls": len(waits), "histograms": sum(sizes)}


def audit_arm(
    pair: Path,
    arm: str,
    manifest: dict,
    manifest_hash: str,
    protocol: str,
    native: list[dict] | None,
    slurm: tuple[str | int, int],
) -> dict:
    """Return verified workload, timing and provider evidence for one arm.

    Raises:
        ValueError: Measurements, grouping or timings do not match the run.
    """
    count, batch = PROTOCOLS[protocol]
    label = "emerald" if arm == "emerald" else "eqe"
    simulated = native is None
    run = pair / arm
    result = json.loads((run / "measurements.json").read_bytes())
    if (
        result["workload"]["shadows"] != count
        or result["workload"]["shots"] != SHOTS
        or result["qdmi_jobs"] != (0 if simulated else len(result["batch_sizes"]))
        or result["compilation"] != label
        or result["manifest_sha256"] != manifest_hash
        or result["simulated"] != simulated
        or result["device"] != ("study.offline.iqm" if simulated else DEVICES[label])
        or result["Q_save"] != manifest["Q_save"]
        or result["molecule"] != manifest["molecule"]
        or result["seed"] != manifest["seed"]
        or result["upstream_revision"] != manifest["upstream_revision"]
    ):
        msg = "Measurements do not match the compiler corpus"
        raise ValueError(msg)
    validate_counts(result["output"], count)
    sizes = result["batch_sizes"]
    if arm == "emerald":
        if sum(sizes) != count or not all(1 <= n <= 100 for n in sizes):
            msg = "Invalid Emerald program sets"
            raise ValueError(msg)
    elif sizes != ([count] if arm == "eqe-single" else [batch] * (count // batch)):
        msg = "Unexpected EQE1 job sizes"
        raise ValueError(msg)
    slurm_id, launched = slurm
    by_name = {r["event"]: r for r in records(run / "measure.jsonl")}
    started, sent, received = (by_name[k] for k in ("stage_start", "submission_start", "batch_counts_received"))
    if (
        not started["monotonic_ns"] <= sent["monotonic_ns"] <= received["monotonic_ns"]
        or started["simulated"] != simulated
        or str(started["slurm_job_id"]) != str(slurm_id)
        or started["arm"] != arm
        or by_name["measurement_end"]["monotonic_ns"] < received["monotonic_ns"]
    ):
        msg = "Inconsistent measurement timeline"
        raise ValueError(msg)
    entry = {
        "circuits": count,
        "shots": SHOTS * count,
        "batch_sizes": sizes,
        "compilation": compilation_summary(manifest, sizes),
        "submission_to_counts_s": (received["monotonic_ns"] - sent["monotonic_ns"]) / 1e9,
    }
    if arm != "eqe":
        entry["step_to_counts_s"] = (received["unix_ns"] - launched) / 1e9
        entry["preparation_s"] = (by_name["preparation_end"]["monotonic_ns"] - started["monotonic_ns"]) / 1e9
    if native is not None:
        receipts = records(run / "accepted-jobs.jsonl")
        ids = check_groups(receipts, sizes, count)
        entry["provider_jobs"] = ids
        entry["native"] = check_trace(native, label, ids, sizes, sent["monotonic_ns"], received["monotonic_ns"])
        if protocol.endswith("-smoke"):
            entry["wire"] = verify(run, label, manifest, sizes)
    return entry


def _read_manifest(corpus: Path, count: int, revision: str) -> tuple[dict, str]:
    data = (corpus / "manifest.json").read_bytes()
    manifest = json.loads(data)
    if manifest["shadows"] != count or manifest["upstream_revision"] != revision:
        msg = "Wrong workload or AFQMC revision"
        raise ValueError(msg)
    return manifest, digest(data)


def audit(pair: Path) -> int:
    """Return a nonzero status if the paired audit report records any failures.

    Raises:
        ValueError: A rehearsal requested the full protocol.
    """
    protocol = (pair / "protocol.txt").read_text().strip()
    count, _ = PROTOCOLS[protocol]
    simulated = (pair / "rehearsal").exists()
    if simulated and not protocol.endswith("-smoke"):
        msg = "Rehearsal requires the smoke protocol"
        raise ValueError(msg)
    revision = check_sources()
    report = {"protocol": protocol, "rehearsal": simulated, "arms": {}, "payload_audit": {}}
    corpora = {}
    for label in ["eqe"] if simulated else ["eqe", "emerald"]:
        corpus = pair / f"corpus-{label}"
        try:
            manifest, manifest_hash = _read_manifest(corpus, count, revision)
            report["payload_audit"][label] = validate_prepared(corpus, manifest, label)
            corpora[label] = manifest
        except (OSError, KeyError, ValueError, RuntimeError) as error:
            report["payload_audit"][label] = {"error": str(error)}
            continue
        arms = ("eqe-single", "eqe") if label == "eqe" else ("emerald",)
        try:
            slurm = slurm_timing(pair, arms[0])
            native = None if simulated else read_trace(pair / arms[0], label)
        except (OSError, KeyError, ValueError) as error:
            for arm in arms:
                report["arms"][arm] = {"error": str(error)}
            continue
        for arm in arms:
            try:
                entry = audit_arm(pair, arm, manifest, manifest_hash, protocol, native, slurm)
                report["arms"][arm] = entry
                print(
                    f"{arm}: {count} circuits in {len(entry['batch_sizes'])} groups, "
                    f"{entry['submission_to_counts_s']:.3f} s from submission to counts"
                )
            except (OSError, KeyError, ValueError, RuntimeError) as error:
                report["arms"][arm] = {"error": str(error)}
    if len(corpora) == 2:
        try:
            report["comparison"] = compare_inputs(corpora["eqe"], corpora["emerald"])
        except ValueError as error:
            report["comparison"] = {"error": str(error)}
    write_json(pair / "audit.json", report)
    errors = [
        item["error"]
        for item in [*report["arms"].values(), *report["payload_audit"].values(), report.get("comparison", {})]
        if "error" in item
    ]
    for error in errors:
        print(error, file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pair", type=Path)
    sys.exit(audit(parser.parse_args().pair.resolve()))

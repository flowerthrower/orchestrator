"""Audit a finished study run: provider jobs, payloads, results and timing coverage."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys

from plot_timings import read_records
from prepare_paired import validate_prepared, write_json
from verify_wire import verify

DEVICES = {"eqe": "iqm.default", "emerald": "amazon.braket.iqm.emerald"}
REHEARSAL_DEVICES = {"eqe": "study.offline.iqm", "emerald": "mqt.ddsim.default"}
HTTP_EVENTS = {"eqe": {"cpr::Session::Get", "cpr::Session::Post"},
               "emerald": {"Aws::Http::CurlHttpClient::MakeRequest"}}
# One record per HTTP exchange with its sizes and the server's Date header beside the node's UTC clock.
TRANSFER_EVENTS = {"eqe": "http_transfer", "emerald": "curl_transfer_info"}


def arm_corpus(pair, arm):
    """An arm of a queued run prepared for its own device; the single EQE1 job reuses the EQE1 circuits."""
    own = pair / f"corpus-{'eqe' if arm == 'eqe-single' else arm}"
    return own if own.is_dir() else pair / "corpus"


def same_circuits(corpora):
    """Compare the circuits that separate preparations built from the same seed, in study wires."""
    import numpy as np

    manifests = [json.loads((corpus / "manifest.json").read_text()) for corpus in corpora]
    first, largest = manifests[0], 0.0
    for other in manifests[1:]:
        if any(other[key] != first[key] for key in ("seed", "shadows", "shots", "Q_save", "common_connectivity")):
            raise ValueError("the preparations differ in seed, circuit count, shots or shadow permutations")
        for a, b in zip(first["native_circuits"], other["native_circuits"], strict=True):
            if (a["measured"] != b["measured"] or len(a["gates"]) != len(b["gates"])
                    or any(x[:2] != y[:2] for x, y in zip(a["gates"], b["gates"]))):
                raise ValueError(f"the preparations compiled shadow {a['index']} to different gates")
            for x, y in zip(a["gates"], b["gates"]):
                if x[2]:
                    largest = max(largest, float(np.max(np.abs(np.subtract(x[2], y[2])))))
    if largest > 1e-9:
        raise ValueError(f"gate angles of the preparations differ by up to {largest:.3g} rad")
    return {"corpora": [corpus.name for corpus in corpora], "circuits": first["shadows"],
            "largest_angle_difference_rad": largest}


def audit_arm(pair, arm, manifest, manifest_hash, plan, shots, propagated=True):
    """Check that the accepted provider jobs cover the planned circuits exactly once."""
    backend = "eqe" if arm == "eqe-single" else arm
    pipeline = json.loads((pair / f"{arm}-pipeline.json").read_text())
    if not pipeline["all_batch_scripts_succeeded"]:
        raise ValueError(f"partial report. Check the job IDs in {pair / 'jobs.tsv'} and rerun report after completion.")
    run = pair / arm
    receipts = [json.loads(line) for line in (run / "accepted-jobs.jsonl").read_text().splitlines()]
    result = json.loads((run / "measurements.json").read_text())
    groups = [[c["corpus_index"] for c in receipt["circuits"]] for receipt in receipts]
    ids = [receipt["job_id"] for receipt in receipts]
    sizes = [manifest["shadows"]] if arm == "eqe-single" else plan["batch_sizes"]
    total = sum(sizes)
    device = REHEARSAL_DEVICES[backend] if result["simulated"] else DEVICES[backend]
    if ([len(group) for group in groups] != sizes or [i for group in groups for i in group] != list(range(total))
            or result["device"] != device or any(r["device"] != device for r in receipts)
            or len(set(ids)) != len(ids) or not all(ids)
            or len(result["output"]) != total or any(sum(counts.values()) != shots for counts in result["output"])):
        raise ValueError("unexpected device, provider jobs, circuits or shots")
    payload_hashes = [c["payload_sha256"] for receipt in receipts for c in receipt["circuits"]]
    if (result["manifest_sha256"] != manifest_hash or any(r["manifest_sha256"] != manifest_hash for r in receipts)
            or payload_hashes != [a["sha256"] for a in manifest["artifacts"][backend]]):
        raise ValueError("submission receipts do not match the saved compiler corpus")
    facts = {"backend": backend, "run": run, "pipeline": pipeline, "ids": ids, "total": total, "result": result}
    if not propagated:
        return facts
    summary = json.loads((run / "summary.json").read_text())
    if summary["manifest_sha256"] != manifest_hash or summary.get("walker_seed") != manifest["seed"]:
        raise ValueError("propagation used other measurements or an unexpected walker seed")
    for name in ("results.npz", "walkers.npz", "energies.png", summary["walker_timing_file"]):
        if not (run / name).is_file() or not (run / name).stat().st_size:
            raise ValueError(f"missing propagation output {name}")
    return {**facts, "summary": summary}


def recovery_checks(facts, rehearsal):
    """Name what the interrupted measurement and its resumption did not do as planned."""
    run, ids = facts["run"], facts["ids"]
    first = list(read_records(run / "measure.jsonl"))
    second = list(read_records(run / "measure.resume-1.jsonl"))
    names = [row["event"] for row in second]
    accepted = [row["job_id"] for row in first if row["event"] == "submission_accepted"]
    reattached = [row["job_id"] for row in second if row["event"] == "reattach_start"]
    checks = {
        "the first process stopped with two jobs accepted and one collected": (
            accepted == ids and len(ids) == 2
            and [row["event"] for row in first].count("collection_end") == 1
            and any(row["event"] == "measurement_failed" and row["error_type"] == "SystemExit" for row in first)),
        "the second process restored the collected batch from disk": names.count("batch_restored") == 1,
        "the second process found the accepted job again and sent nothing": (
            reattached == ids[1:] and "submission_start" not in names
            and any(row.get("name") == "device.retrieve_job_by_id()" for row in second)),
        "every histogram arrived once": (
            all((run / f"raw-counts-batch-{row['first_program']:04d}.json").is_file()
                for row in first + second if row["event"] == "submission_accepted")
            and facts["result"].get("resumed_attempts") == 1 and "measurement_end" in names),
    }
    if not rehearsal:
        native = [list(read_records(run / name)) for name in ("native.jsonl", "native.resume-1.jsonl")]
        checks["native traces of both processes"] = (
            {row["remote_id"] for row in native[0] if row["event"] == "accepted"} == set(ids)
            and any(row["event"] == "session_init" for row in native[1])
            and ids[1] in {row["remote_id"] for row in native[1] if row["event"] == "provider_timing"})
    return [name for name, passed in checks.items() if not passed], sorted(checks)


def timing_coverage(pair, arm, facts, layout, rehearsal, wire):
    """Name every timing source the evaluation relies on and that this run did not produce.

    A smoke run also captures the programs as sent and compares them with the corpus (wire).
    A run without propagation has no layout and no walker timings to check.
    """
    backend, run, pipeline, ids, total = (facts[key] for key in ("backend", "run", "pipeline", "ids", "total"))
    summary, result = facts.get("summary"), facts["result"]
    corpus = arm_corpus(pair, arm)
    measure_events = list(read_records(run / "measure.jsonl"))
    labels = {row.get("name", row["event"]) for row in measure_events}
    counts = [row["program_index"] for row in measure_events if row.get("name") == "job.get_counts()"]
    sizes = [receipt_size for receipt_size in
             (len(json.loads(line)["circuits"]) for line in (run / "accepted-jobs.jsonl").read_text().splitlines())]
    logs = pair.parent
    while not (logs / "logs").is_dir() and logs != logs.parent:
        logs = logs.parent
    logs = logs / "logs"
    checks = {
        "Slurm submission and queue": all(
            "elapsed_ns" in job["submission"] and job["attempts"]
            and {"submit_to_start", "sbatch_ack_to_batch_start"} & job["attempts"][-1]["queue_seconds"].keys()
            for job in pipeline["jobs"]),
        "Slurm stage marks": all(
            {"batch_start", "payload_start", "payload_exit", "batch_exit"} <= job["attempts"][-1]["events"].keys()
            for job in pipeline["jobs"] if job["attempts"]),
        "node and scheduler snapshots": all(
            any(logs.glob(f"paired-*-{job['job_id']}.attempt-*.{kind}.txt")) for job in pipeline["jobs"]
            for kind in ("allocation", "host", "slurm-env")),
        "submission, waiting and archiving": {
            "device.submit_job()", "job.id", "submission_accepted", "job.check()", "terminal_observed",
            "collection_end", "measurement_end"} <= labels,
        "individual histogram timings": counts == [i for size in sizes for i in range(size)] and any(
            "first_counts_ns" in row and "retrieval_end_ns" in row for row in measure_events),
    }
    if summary is not None:
        ranks = json.loads((run / summary["walker_timing_file"]).read_text())
        collectives = {call["name"] for rank in ranks for call in rank.get("collectives", [])}
        samples = [sample for rank in ranks for sample in rank["samples"]]
        walkers = result["workload"]["walkers"]
        checks.update({
            "MPI ranks, nodes and collectives": (
                len(ranks) == layout["ntasks"] and len({rank["host"] for rank in ranks}) == layout["nodes"]
                and collectives == {"comm.bcast()", "comm.gather()"}),
            "one timing per walker and ensemble": (
                sorted((s["ensemble"], s["walker_id"]) for s in samples)
                == sorted((ensemble, i) for ensemble in ("classical", "shadow") for i in range(walkers))),
            "rank-zero phases": {"load_shadows_chemistry_and_trials", "propagation_call_including_collectives",
                                 "validation_reduction_and_save_arrays"} <= summary.get("rank_zero_elapsed_ns", {}).keys(),
        })
    if corpus.name == f"corpus-{arm}":
        # An arm that prepares for itself: its timeline must hold every stage, in one job.
        checks["preparation, compilation and measurement in one job"] = len(pipeline["jobs"]) == 1 and [
            payload["label"] for payload in pipeline["jobs"][0]["attempts"][-1]["payloads"]] == ["compile", "plan", "srun"]
    sent = {row["first_program"] for row in measure_events if row["event"] == "submission_start"}
    checks["device state before every batch"] = sent <= {
        row.get("first_program") for row in measure_events if row["event"] == "device_availability"}
    if any(run.glob("raw-counts-batch-*.json")):
        # Runs with one count file per batch time that write apart from the download.
        checks["saving the counts of every batch"] = sent == {
            row["first_program"] for row in measure_events if row["event"] == "batch_counts_saved"}
    started = next(row for row in measure_events if row["event"] == "measurement_start")
    if started.get("submission") == "all-first":
        accepted = [row["monotonic_ns"] for row in measure_events if row["event"] == "submission_accepted"]
        collecting = [row["monotonic_ns"] for row in measure_events if row["event"] == "collection_start"]
        checks["every batch queued before the first collection"] = (
            len(accepted) == len(sizes) and bool(collecting) and max(accepted) < min(collecting)
            and any(row["event"] == "submission_phase_end" for row in measure_events))
    if not rehearsal:
        compiler = corpus / "compile" / backend
        compile_events = list(read_records(compiler / "compile.jsonl"))
        compile_calls = [row.get("name", row["event"]) for row in compile_events]
        checks["compiler dispatch and serialization"] = all(
            compile_calls.count(name) == total for name in ("worker_round_trip", "compile_program()", "serialize_program()"))
        if len(json.loads((corpus / "manifest.json").read_text())["devices"]) == 2:
            checks["pinned parallel compilation"] = "compiler_placement" in compile_calls
        if wire:
            sent_programs = verify(corpus, run, backend)
            checks["wire verification"] = sent_programs["verified_circuits"] == total and sent_programs["job_ids"] == ids
            write_json(run / "wire-verification.json", sent_programs)
        for directory in (compiler, run):
            native = list(read_records(directory / "native.jsonl"))
            http_file = "native.jsonl" if backend == "eqe" else "aws-sdk.jsonl"
            checks[f"QDMI and HTTP traces in {directory.name} {directory.parent.name}"] = (
                any(row["event"] == "session_init" for row in native)
                and any(row["event"] in HTTP_EVENTS[backend] for row in read_records(directory / http_file)))
        checks["transfer sizes and server time of HTTP requests"] = any(
            row["event"] == TRANSFER_EVENTS[backend] and row.get("server_date")
            for row in read_records(run / ("native.jsonl" if backend == "eqe" else "aws-sdk.jsonl")))
        native = list(read_records(run / "native.jsonl"))
        checks["native record of every accepted job"] = (
            {row["remote_id"] for row in native if row["event"] == "accepted"} == set(ids))
        checks["provider timestamps of every job"] = (
            {row["remote_id"] for row in native if row["event"] == "provider_timing"} >= set(ids))
    return [name for name, passed in checks.items() if not passed], sorted(checks)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pair", type=Path)
    parser.add_argument("arms", nargs="+")
    args = parser.parse_args()
    pair = args.pair
    protocol = (pair / "protocol.txt").read_text().strip()
    smoke = protocol.endswith("-smoke")
    recovery = protocol.endswith("-recovery")
    # One corpus for the run, or one per device where every arm prepared for itself.
    corpora = {}
    for arm in args.arms:
        corpus = arm_corpus(pair, arm)
        if corpus not in corpora:
            manifest_bytes = (corpus / "manifest.json").read_bytes()
            corpora[corpus] = (json.loads(manifest_bytes), sha256(manifest_bytes).hexdigest(),
                               json.loads((corpus / "paired-plan.json").read_text()))
    rehearsal = any(plan.get("offline_rehearsal") for _, _, plan in corpora.values())
    layout = None
    # The paired protocols propagate and record their layout at submission; the others end with the measurement.
    propagated = (pair / "walker-layout.txt").is_file()
    if propagated:
        layout = dict(flag.lstrip("-").split("=") for flag in (pair / "walker-layout.txt").read_text().split())
        layout = {"nodes": int(layout["nodes"]), "ntasks": int(layout["ntasks"])}
    hashes = {corpus.name: manifest_hash for corpus, (_, manifest_hash, _) in corpora.items()}
    report = {"protocol": protocol, "rehearsal": rehearsal,
              "manifest_sha256": next(iter(hashes.values())) if len(hashes) == 1 else hashes, "arms": {}}
    failed = False
    for arm in args.arms:
        manifest, manifest_hash, plan = corpora[arm_corpus(pair, arm)]
        try:
            facts = audit_arm(pair, arm, manifest, manifest_hash, plan, plan["shots_per_circuit"], propagated)
            entry = {"circuits": facts["total"], "shots": plan["shots_per_circuit"] * facts["total"],
                     "provider_jobs": facts["ids"], "resumed_attempts": facts["result"].get("resumed_attempts", 0)}
            if propagated:
                entry.update({key: facts["summary"][key] for key in
                              ("final_quantum_energy", "final_classical_energy", "fci_energy", "hartree_fock_energy")})
            if recovery:
                missing, checked = recovery_checks(facts, rehearsal)
                entry["recovery_checks"] = checked
                if missing:
                    raise ValueError(f"the recovery drill failed: {'; '.join(missing)}")
                print(f"{arm}: recovery verified: {'; '.join(checked)}")
            elif entry["resumed_attempts"] or any(job["superseded"] for job in facts["pipeline"]["jobs"]):
                entry["timing_checks"] = "skipped: timing coverage is checked on an uninterrupted run only"
                print(f"{arm}: results verified. Timing coverage is not checked after a resume or a repeated stage.")
            else:
                try:
                    missing, checked = timing_coverage(pair, arm, facts, layout, rehearsal, wire=smoke)
                except (OSError, KeyError, ValueError) as error:
                    if smoke:
                        raise
                    missing, checked = [f"the coverage check stopped at {type(error).__name__}: {error}"], []
                entry["timing_checks"] = checked
                if missing and smoke:
                    raise ValueError(f"missing smoke timing coverage: {', '.join(missing)}")
                if missing:
                    # A full run keeps its results in the report: this names what the evaluation will lack.
                    failed = True
                    entry["missing_timing_sources"] = missing
                    print(f"{arm}: missing timing coverage: {', '.join(missing)}", file=sys.stderr)
                else:
                    print(f"{arm}: verified {len(checked)} timing sources: {'; '.join(checked)}")
            if entry["resumed_attempts"] and not recovery:
                print(f"{arm}: resumed {entry['resumed_attempts']} time(s); the timeline shows the first attempt, "
                      "later ones are in measure.resume-N.jsonl")
            print(f"{arm}: {entry['circuits']} circuits, {entry['shots']} shots across {len(facts['ids'])} provider job(s)")
            report["arms"][arm] = entry
        except (OSError, KeyError, ValueError) as error:
            failed = True
            report["arms"][arm] = {"error": f"{type(error).__name__}: {error}"}
            print(f"{arm}: {type(error).__name__}: {error}", file=sys.stderr)
    audits = {}
    for corpus, (manifest, _, _) in corpora.items():
        if manifest.get("validation") != "post-run":
            continue
        try:
            audits[corpus.name] = validate_prepared(corpus)
            write_json(corpus / "validation.json", audits[corpus.name])
            print(f"Post-run audit verified payloads and readout mappings for "
                  f"{audits[corpus.name]['verified_circuits']} circuits in {corpus.name}.")
        except (OSError, KeyError, ValueError) as error:
            failed = True
            audits[corpus.name] = {"error": f"{type(error).__name__}: {error}"}
            print(f"payload audit of {corpus.name}: {error}", file=sys.stderr)
    if audits:
        report["payload_audit"] = next(iter(audits.values())) if len(corpora) == 1 else audits
    if len(corpora) > 1:
        try:
            report["same_circuits"] = same_circuits(list(corpora))
            print(f"The separate preparations built the same {report['same_circuits']['circuits']} circuits "
                  f"(largest angle difference {report['same_circuits']['largest_angle_difference_rad']:.1e} rad).")
        except (OSError, KeyError, ValueError) as error:
            failed = True
            report["same_circuits"] = {"error": f"{type(error).__name__}: {error}"}
            print(f"circuit comparison: {error}", file=sys.stderr)
    write_json(pair / "audit.json", report)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

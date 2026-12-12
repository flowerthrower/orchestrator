"""Collect Slurm and batch timings after the named study jobs have stopped."""

import argparse
import csv
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess


def accounting(job_ids, earliest_submit):
    fields = ("JobIDRaw JobName State ExitCode Restarts Submit Eligible Start End ElapsedRaw Planned Reserved "
              "PlannedCPURAW ResvCPURAW Suspended TimelimitRaw TotalCPU UserCPU SystemCPU CPUTimeRAW AveCPU "
              "MinCPU AllocCPUS NNodes NodeList MaxRSS")
    env = {**os.environ, "TZ": "UTC", "SLURM_TIME_FORMAT": "standard"}
    try:
        supported = subprocess.run(["sacct", "--helpformat"], text=True, capture_output=True, timeout=10, env=env)
        if supported.returncode:
            return [], supported.stderr.strip() or "sacct --helpformat failed"
        available = set(supported.stdout.lower().split())
        columns = [f for f in fields.split() if f.lower() in available]
        if "JobIDRaw" not in columns:
            return [], "sacct does not advertise JobIDRaw"
        command = ["sacct", "--parsable2", "--duplicates", "-j", ",".join(job_ids), "--format=" + ",".join(columns)]
        if earliest_submit is not None:
            command.extend(["--starttime", datetime.fromtimestamp(earliest_submit / 1e9, timezone.utc).strftime("%Y-%m-%d")])
        result = subprocess.run(command, text=True, capture_output=True, timeout=20, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [], str(exc)
    if result.returncode:
        return [], result.stderr.strip() or f"sacct exited {result.returncode}"
    return list(csv.DictReader(result.stdout.splitlines(), delimiter="|")), None


def stage_record(logs, job_id):
    receipt = next(logs.glob(f"paired-*-{job_id}.submit.tsv"), None)
    submission = dict((k, int(v)) for k, v in (line.split() for line in receipt.read_text().splitlines())) if receipt else {}
    attempts = []
    for path in logs.glob(f"paired-*-{job_id}.attempt-*.events.tsv"):
        stage = path.name.split("-")[1]
        attempt = int(path.name.split(".attempt-")[1].split(".")[0])
        events = {}
        payloads = []
        for line in path.read_text().splitlines():
            try:
                event, utc, uptime, code, *label = line.split("\t")
                stamp = {"unix_ns": int(utc), "node_uptime_s": float(uptime) if uptime else None,
                         "exit_code": int(code) if code else None}
            except ValueError:
                continue  # A killed batch shell can leave one cut-off mark.
            if event == "payload_start":
                events.setdefault(event, stamp)
                payloads.append({"label": label[0] if label else None, "start": stamp})
            else:
                events[event] = stamp
                if event == "payload_exit" and payloads:
                    payloads[-1]["exit"] = stamp
                    start = payloads[-1]["start"]["node_uptime_s"]
                    if start is not None and stamp["node_uptime_s"] is not None:
                        payloads[-1]["node_elapsed_seconds"] = round(stamp["node_uptime_s"] - start, 2)
        allocation = path.with_suffix("").with_suffix(".allocation.txt")
        snapshot = allocation.read_text() if allocation.exists() else ""
        hosts = dict(re.findall(r"\b(NodeList|BatchHost)=(\S+)", snapshot))
        timestamps = dict(re.findall(r"\b(SubmitTime|EligibleTime|AccrueTime|StartTime|LastSchedEval)=(\S+)", snapshot))
        queue = {}
        for start, end, label in (("SubmitTime","EligibleTime","submit_to_eligible"),
                                  ("EligibleTime","StartTime","eligible_to_start"),
                                  ("SubmitTime","StartTime","submit_to_start")):
            try:
                queue[label] = (datetime.fromisoformat(timestamps[end]) -
                                datetime.fromisoformat(timestamps[start])).total_seconds()
            except (KeyError, ValueError):
                pass
        # Our own marks always exist: the login node's sbatch acknowledgement and the batch shell's first line.
        if "ack_ns" in submission and "batch_start" in events:
            queue["sbatch_ack_to_batch_start"] = (events["batch_start"]["unix_ns"] - submission["ack_ns"]) / 1e9
        local = {}
        for start, end, label in (("batch_start","payload_start","batch_setup"),
                                  ("payload_start","payload_exit","payload"),
                                  ("batch_start","batch_exit","batch_shell")):
            if all(events.get(k, {}).get("node_uptime_s") is not None for k in (start, end)):
                local[label] = round(events[end]["node_uptime_s"] - events[start]["node_uptime_s"], 2)
        attempts.append({"restart": attempt, "stage": stage, "events": events, "payloads": payloads,
                         "node_list": hosts.get("NodeList"), "batch_host": hosts.get("BatchHost"),
                         "controller_times_utc": timestamps, "queue_seconds": queue, "node_elapsed_seconds": local})
    attempts.sort(key=lambda a: a["restart"])
    stage = attempts[-1]["stage"] if attempts else receipt.name.split("-")[1] if receipt else None
    return {"job_id": job_id, "stage": stage, "submission": submission, "attempts": attempts}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job_ids", nargs="+", help="Numeric job IDs for one arm, including its preparation job")
    parser.add_argument("--logs", type=Path, default=Path("logs"))
    parser.add_argument("--output", type=Path, help="Write the JSON here once it is complete (default: standard output)")
    args = parser.parse_args()
    if not all(re.fullmatch(r"[0-9]+", j) for j in args.job_ids):
        parser.error("Expected numeric Slurm job IDs")
    jobs = [stage_record(args.logs, j) for j in args.job_ids]
    earliest = min((j["submission"]["submit_ns"] for j in jobs if "submit_ns" in j["submission"]), default=None)
    rows, error = accounting(args.job_ids, earliest)
    for job in jobs:
        job["accounting"] = [r for r in rows if r["JobIDRaw"].split(".")[0] == job["job_id"]]
        # Where the controller snapshot was unavailable on the node, accounting supplies the queue time.
        allocation = next((r for r in job["accounting"] if r["JobIDRaw"] == job["job_id"]), None)
        if allocation and job["attempts"] and "submit_to_start" not in job["attempts"][-1]["queue_seconds"]:
            try:
                job["attempts"][-1]["queue_seconds"]["submit_to_start"] = (
                    datetime.fromisoformat(allocation["Start"]) - datetime.fromisoformat(allocation["Submit"])).total_seconds()
                job["attempts"][-1]["queue_seconds"]["source"] = "sacct"
            except (KeyError, ValueError):
                pass
    if any(not (j["attempts"] or j["submission"] or j["accounting"]) for j in jobs):
        parser.error("No receipt, stage events or accounting for one or more job IDs")
    # A stage that was submitted again, to resume or repeat it, is judged by its newest job.
    latest = {}
    for job in jobs:
        latest[job["stage"]] = job
    for job in jobs:
        job["superseded"] = latest[job["stage"]] is not job
    successful = all(j["attempts"] and j["attempts"][-1]["events"].get("batch_exit", {}).get("exit_code") == 0
                     for j in latest.values())
    elapsed_ns = None
    if successful and all("submit_ns" in j["submission"] for j in jobs):
        elapsed_ns = (max(j["attempts"][-1]["events"]["batch_exit"]["unix_ns"] for j in latest.values()) -
                      min(j["submission"]["submit_ns"] for j in jobs))
    report = json.dumps({"jobs": jobs, "sacct_error": error, "all_batch_scripts_succeeded": successful,
                         "first_sbatch_to_last_batch_exit_ns": elapsed_ns}, indent=2)
    if args.output is None:
        print(report)
    else:
        temporary = args.output.with_name(args.output.name + ".tmp")
        temporary.write_text(report + "\n")
        temporary.replace(args.output)


if __name__ == "__main__":
    main()

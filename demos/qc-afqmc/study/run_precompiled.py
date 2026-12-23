"""Execute a precompiled paired AFQMC corpus through raw QDMI."""

import argparse
from collections import Counter
from contextlib import contextmanager
import fcntl
import hashlib
from importlib.metadata import distribution, version
from itertools import accumulate, pairwise
import json
import os
from pathlib import Path
import re
import resource
import shutil
import signal
import socket
import subprocess
import sys
import time

from plan_paired_run import STUDY_BATCH_LIMIT

CORE_VERSION = "4.3.0.dev0"
QDMI_VERSION = "1.4.1"
POLL_INTERVAL_SECONDS = 1
# A status query may fail for this long before the batch is given up. The job stays accepted.
POLL_ERROR_TOLERANCE_SECONDS = 1800
RETRIEVAL_ATTEMPTS = 5
RETRIEVAL_BACKOFF_SECONDS = float(os.environ.get("STUDY_RETRIEVAL_BACKOFF_SECONDS", 5))
AWS_SDK_TRACE_BUILD = "aws-sdk-cpp/1.11.946 curl timing v3"
SOURCES_LOCK = Path(__file__).with_name("sources.lock")


def locked_sources(path=SOURCES_LOCK):
    """Read the provider commits this study revision was validated with."""
    sources = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            package, package_version, revision, repository = line.split()
            sources[package] = (package, package_version, revision, repository)
    return sources


BRAKET_PROVIDER = locked_sources()["amazon-braket-qdmi"][:3]
PROVIDERS = {
    "eqe": locked_sources()["iqm-qdmi"][:3],
    "emerald": BRAKET_PROVIDER,
    "sv1": BRAKET_PROVIDER,
}


class MeasurementCapture:
    """Keep the benchmark's measurement stream independent of the demo."""

    def __init__(self, output, workload, *, stage="measure", record_calls=True, suffix=""):
        self.stage = stage
        self.record_calls = record_calls
        self.path = output / f"{stage}{suffix}.jsonl"
        self._stream = self.path.open("x", encoding="utf-8")
        try:
            job_id = os.environ.get("SLURM_JOB_ID")
            if job_id is not None and stage == "measure":
                if not job_id.isascii() or not job_id.isdecimal():
                    raise ValueError("Invalid Slurm job identifier")
                dest = output / "allocation-measure.txt"
                captured = os.getenv("STUDY_SLURM_ALLOCATION")
                if captured:
                    if Path(captured).is_file():
                        shutil.copyfile(captured, dest)
                else:
                    allocation = subprocess.run(["scontrol", "--details", "show", "job", job_id],
                                                capture_output=True, text=True, timeout=10)
                    if allocation.returncode == 0:
                        dest.write_text(allocation.stdout, encoding="utf-8")
            self.event(
                "stage_start", hostname=socket.gethostname(), pid=os.getpid(),
                slurm_job_id=job_id, frontend="raw-qdmi-precompiled" if stage == "measure" else "mqt-compiler", workload=workload,
                dd_worker_budget=os.environ.get("MQT_CORE_DD_WORKER_BUDGET"),
                cpu_affinity=sorted(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else None,
            )
        except BaseException:
            self.close()
            raise

    def close(self):
        self._stream.close()

    def event(self, event, **fields):
        record = {"schema_version": 1, "stage": self.stage, "event": event, **fields}
        if event in {"python_call", "worker_round_trip"}:
            record["monotonic_ns"] = fields["end_ns"]
        else:
            before = time.perf_counter_ns()
            utc = time.time_ns()
            after = time.perf_counter_ns()
            record.update(unix_ns=utc, monotonic_ns=(before + after) // 2, clock_read_window_ns=after - before)
            record["process_peak_rss_bytes"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == "darwin" else 1024)
        self._stream.write(json.dumps(record, allow_nan=False) + "\n")
        if event not in {"python_call", "worker_round_trip", "program_collected"}:
            self._stream.flush()

    @contextmanager
    def call(self, name, *, program_index=None, circuit_id=None):
        if not self.record_calls:
            yield
            return
        start = time.perf_counter_ns()
        try:
            yield
        finally:
            end = time.perf_counter_ns()
            self.event("python_call", name=name, start_ns=start, end_ns=end, program_index=program_index,
                       **({"circuit_id": circuit_id} if circuit_id is not None else {}))
            if sys.exc_info()[0] is not None:
                self._stream.flush()


def write_json(path, value, indent=2):
    """Show the file complete or not at all: the job can be killed at any instant."""
    temporary = path.with_name(path.name + ".tmp")
    size = temporary.write_text(json.dumps(value, indent=indent, allow_nan=False) + "\n")
    temporary.replace(path)
    return size


def verify_aws_sdk_trace(path):
    """Check the linked SDK before submitting a paid Braket task."""
    try:
        with path.open(encoding="utf-8") as stream:
            marker = json.loads(stream.readline())
    except (FileNotFoundError, json.JSONDecodeError):
        marker = None
    if (not isinstance(marker, dict) or marker.get("event") != "aws_sdk_trace_version"
            or marker.get("value") != 1 or marker.get("build") != AWS_SDK_TRACE_BUILD):
        raise RuntimeError(f"Expected {AWS_SDK_TRACE_BUILD} in {path}. "
                           "Rebuild the Braket provider with the bundled AWS SDK as described in README.md.")
    return marker["build"]


def decode_counts(raw_counts, layout, shots, width=4):
    """Restore AFQMC wire order from the retained LSB-first layout."""
    output = Counter()
    raw_width = layout["raw_width"] if layout else width
    for raw, count in raw_counts.items():
        if len(raw) != raw_width or set(raw) - {"0", "1"} or count < 0:
            raise ValueError("Invalid raw measurement counts")
        bits = ("".join("0" if i is None else raw[-1-i] for i in layout["bits"])
                if layout else raw[::-1])
        if len(bits) != width:
            raise ValueError(f"Expected {width} logical result bits")
        output[bits] += count
    if sum(output.values()) != shots:
        raise ValueError("Returned shot count differs from the requested count")
    return dict(output)


def circuit_size(record):
    """Count native PRX/CZ gates and their dependency layers before readout."""
    layers = {}
    cz = 0
    for gate, sites, _ in record["gates"]:
        layer = 1 + max(layers.get(site, 0) for site in sites)
        layers.update(dict.fromkeys(sites, layer))
        cz += gate == "cz"
    return {"corpus_index": record["index"], "gates": len(record["gates"]),
            "cz": cz, "depth": max(layers.values(), default=0)}


def poll_until_terminal(job, job_id, capture, timeout):
    """Check immediately, then pause the same duration after each pending response.

    A failed status query leaves the accepted job untouched, so it is recorded and
    repeated at the same cadence until POLL_ERROR_TOLERANCE_SECONDS have passed
    without one answer.
    """
    deadline = time.monotonic() + timeout
    polls = 0
    failing_since = None
    while time.monotonic() < deadline:
        status = None
        try:
            with capture.call("job.check()"):
                status = job.check()
        except Exception as error:  # noqa: BLE001 - every driver error here is a failed query, not a failed job
            now = time.monotonic()
            failing_since = now if failing_since is None else failing_since
            capture.event("poll_error", job_id=job_id, error_type=type(error).__name__, error=str(error)[:500],
                          failing_seconds=now - failing_since)
            if now - failing_since > POLL_ERROR_TOLERANCE_SECONDS:
                raise
        polls += 1
        if status is not None:
            failing_since = None
            if status in (job.Status.DONE, job.Status.FAILED, job.Status.CANCELED):
                return status, polls
            if status not in (job.Status.SUBMITTED, job.Status.QUEUED, job.Status.RUNNING):
                raise RuntimeError(f"Job {job_id} returned unexpected status {status.name} after acceptance")
        remaining = deadline - time.monotonic()
        if remaining > 0:
            with capture.call("time.sleep()"):
                time.sleep(min(POLL_INTERVAL_SECONDS, remaining))
    raise TimeoutError(f"Job {job_id} has not finished; resume this run instead of resubmitting")


def wait_until_terminal(job, job_id, capture, timeout):
    """Let the driver wait in its own way, and repeat a failed wait as poll_until_terminal repeats a failed query."""
    deadline = time.monotonic() + timeout
    failing_since = None
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            with capture.call("job.wait()"):
                finished = job.wait(max(1, int(remaining)))
            if not finished:
                break
            with capture.call("job.check()"):
                return job.check()
        except Exception as error:  # noqa: BLE001 - every driver error here is a failed query, not a failed job
            now = time.monotonic()
            failing_since = now if failing_since is None else failing_since
            capture.event("poll_error", job_id=job_id, error_type=type(error).__name__, error=str(error)[:500],
                          failing_seconds=now - failing_since)
            if now - failing_since > POLL_ERROR_TOLERANCE_SECONDS:
                raise
            with capture.call("time.sleep()"):
                time.sleep(POLL_INTERVAL_SECONDS)
    raise TimeoutError(f"Job {job_id} has not finished; resume this run instead of resubmitting")


def counts_file(output, first):
    """All histograms of the batch that starts at this circuit: one file, so one write on the shared file system."""
    return output / f"raw-counts-batch-{first:04d}.json"


def saved_counts(output, first, end):
    """The histograms of a collected batch, or None. Runs before the batch files kept one file per circuit."""
    path = counts_file(output, first)
    if path.is_file():
        saved = json.loads(path.read_text())
        if saved.get("first_program") != first or len(saved.get("counts", ())) != end - first:
            raise ValueError(f"{path.name} does not hold circuits {first} to {end - 1}")
        return saved["counts"]
    files = [output / f"raw-counts-{index:04d}.json" for index in range(first, end)]
    if all(file.is_file() for file in files):
        return [json.loads(file.read_text()) for file in files]
    return None


def read_counts(job, offset, capture, job_id):
    """Read one histogram, repeating a failed download of the finished job."""
    for attempt in range(1, RETRIEVAL_ATTEMPTS + 1):
        try:
            return job.get_counts(program_index=offset)
        except Exception as error:  # noqa: BLE001 - the job is DONE; only its download failed
            capture.event("retrieval_error", job_id=job_id, program_index=offset, attempt=attempt,
                          error_type=type(error).__name__, error=str(error)[:500])
            if attempt == RETRIEVAL_ATTEMPTS:
                raise
            time.sleep(min(60, RETRIEVAL_BACKOFF_SECONDS * attempt))


def terminate(signum, _frame):
    """Let Slurm's SIGTERM unwind through the handlers that close the timing streams."""
    raise SystemExit(128 + signum)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--orchestrator", required=True, type=Path)
    parser.add_argument("--corpus", required=True, type=Path)
    parser.add_argument("--backend", required=True, choices=PROVIDERS)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--walkers", type=int, default=1200)
    parser.add_argument("--steps", type=int, default=600)
    parser.add_argument("--limit", type=int, help="Execute only the first N circuits for a smoke test")
    parser.add_argument("--shots", type=int, help="Override the manifest shots per circuit")
    parser.add_argument("--batch-size", type=int, help="Circuits per QDMI job (default 1)")
    parser.add_argument("--paired-plan", nargs=2, metavar=("FILE", "SHA256"),
                        help="Run the full corpus with the batch size and shots from the verified common plan")
    parser.add_argument("--eqe-single-batch", action="store_true",
                        help="Run the entire paired corpus as one EQE1 job at the paired shot count")
    parser.add_argument("--depth-range", nargs=2, type=int, metavar=("MIN", "MAX"),
                        help="Select circuits by inclusive native gate depth before applying --limit")
    parser.add_argument("--wait-seconds", type=int, default=3600, help="Longest wait for one batch (default 3600)")
    parser.add_argument("--submit-first", action="store_true",
                        help="Submit every batch before collecting the first, so the device's queue holds them all")
    parser.add_argument("--waiting", choices=("poll", "device"), default="poll",
                        help="poll: one status query per second from here, the same on every device (default). "
                             "device: the driver's own wait, and Braket's background result download")
    parser.add_argument("--resume", action="store_true",
                        help="Continue in an existing output directory: keep collected batches, re-attach to the "
                             "accepted job that was not collected, and submit only the remaining batches")
    parser.add_argument("--stop-after-accept", type=int, metavar="BATCH",
                        help="Recovery drill: leave with exit code 75 once this batch (from zero) is accepted, "
                             "as a killed job would; --resume then has to find the job again")
    parser.add_argument("--simulate", action="store_true", help="Execute the exact payloads on local DDSIM only")
    parser.add_argument("--native-trace", action="store_true", help="Capture provider C++ timings and Braket's AWS SDK timings")
    parser.add_argument("--capture-wire", action="store_true", help="Verify the outgoing programs from one H3+ hardware smoke batch")
    parser.add_argument("--timing-baseline", action="store_true",
                        help="Keep workflow events and results with Python-call, native and SDK timers disabled")
    args = parser.parse_args()
    if args.backend == "sv1" and (args.paired_plan or (args.batch_size or 1) > 1):
        parser.error("SV1 accepts one circuit per QuantumTask; use --batch-size 1 and omit the paired hardware plan")
    if args.eqe_single_batch and (args.backend != "eqe" or not args.paired_plan):
        parser.error("--eqe-single-batch requires --backend eqe and --paired-plan")
    if args.timing_baseline and args.native_trace:
        parser.error("--timing-baseline is for measurement without --native-trace")
    if any(value < 1 for value in (args.walkers, args.steps, args.wait_seconds)):
        parser.error("workload and timeout must be positive")
    if any(value is not None and value < 1 for value in (args.limit, args.shots, args.batch_size)):
        parser.error("limit, shots and batch size must be positive")
    if args.paired_plan and any(v is not None for v in (args.batch_size, args.shots, args.limit, args.depth_range)):
        parser.error("--paired-plan fixes the full corpus, batch size and shots; omit their overrides")

    corpus = args.corpus.resolve()
    manifest_bytes = (corpus / "manifest.json").read_bytes()
    manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
    manifest = json.loads(manifest_bytes)
    deferred_audit = manifest.get("validation") == "post-run"
    if args.capture_wire and (args.simulate or args.backend not in {"eqe", "emerald"} or
                              args.timing_baseline or args.depth_range or args.resume
                              or args.stop_after_accept is not None):
        parser.error("--capture-wire requires a fresh traced hardware run")
    if args.backend == "sv1" and manifest["devices"].get("sv1", {}).get("device_id") != "amazon.braket.sv1":
        parser.error("SV1 requires a corpus prepared for amazon.braket.sv1")
    plan_metadata = {}
    batch_sizes = None
    if args.paired_plan:
        plan_file, digest = args.paired_plan
        raw = Path(plan_file).read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            parser.error("paired plan SHA256 mismatch")
        plan = json.loads(raw)
        if plan["manifest_sha256"] != manifest_hash or plan["circuits"] != len(manifest["native_circuits"]):
            parser.error("paired plan is for a different corpus")
        args.batch_size, args.shots = plan["batch_size"], plan["shots_per_circuit"]
        if any(type(v) is not int or v < 1 for v in (args.batch_size, args.shots)):
            parser.error("paired plan requires positive integer batch size and shots per circuit")
        plan_metadata = {"paired_plan_sha256": digest}
        if "batch_schedule_kind" in plan:
            plan_metadata["batch_schedule_kind"] = plan["batch_schedule_kind"]
        if "batch_sizes" in plan:
            batch_sizes = plan["batch_sizes"]
            if (not isinstance(batch_sizes, list)
                    or any(type(n) is not int or not 1 <= n <= args.batch_size for n in batch_sizes)
                    or sum(batch_sizes) != plan["circuits"]):
                parser.error("paired batch sizes must respect the batch limit and cover the corpus exactly")
            plan_metadata["batch_sizes"] = batch_sizes
        if args.eqe_single_batch:
            limits = plan["limits"]["eqe"]
            n = plan["circuits"]
            if (n > limits["max_circuits"] or args.shots > limits["max_shots_per_circuit"]
                    or n * args.shots > limits["max_shots_per_job"]):
                parser.error(f"One EQE1 batch of {n} circuits at {args.shots} shots exceeds the confirmed EQE1 limits")
            args.batch_size = n
            batch_sizes = [n]
            plan_metadata.update(batch_schedule_kind="eqe-single-batch", batch_sizes=batch_sizes)
    elif args.batch_size is None:
        args.batch_size = 1
    if args.batch_size > STUDY_BATCH_LIMIT and not args.eqe_single_batch:
        parser.error(f"The paired study uses a maximum batch size of {STUDY_BATCH_LIMIT}")
    if args.backend == "sv1":
        sizes = [dict(corpus_index=record["index"], gates=artifact["gates"], cz=artifact["cz"], depth=artifact["depth"])
                 for record, artifact in zip(manifest["native_circuits"], manifest["artifacts"]["sv1"], strict=True)]
    else:
        sizes = [circuit_size(record) for record in manifest["native_circuits"]]
    if args.backend in {"sv1", "emerald"} and not args.simulate:
        uri = os.getenv("AMZN_BRAKET_TASK_RESULTS_S3_URI", "")
        bucket, _, prefix = uri.removeprefix("s3://").partition("/")
        if not uri.startswith("s3://") or not bucket.strip() or not prefix.strip():
            parser.error("Set AMZN_BRAKET_TASK_RESULTS_S3_URI to your existing writable s3://bucket/prefix")
    if args.depth_range:
        low, high = args.depth_range
        if not 0 <= low <= high:
            parser.error("depth range must satisfy 0 <= MIN <= MAX")
        sizes = [size for size in sizes if low <= size["depth"] <= high]
        if not sizes:
            parser.error("no circuits in the requested depth range")
    if args.limit is not None:
        if args.limit > len(sizes):
            parser.error("limit exceeds the selected corpus")
        sizes = sizes[:args.limit]
    entries = [manifest["artifacts"][args.backend][size["corpus_index"]] for size in sizes]
    if batch_sizes is None:
        batch_sizes = [min(args.batch_size, len(entries) - i) for i in range(0, len(entries), args.batch_size)]
    batches = list(pairwise(accumulate(batch_sizes, initial=0)))
    shots = args.shots or manifest["shots"]
    payloads = []
    payload_sizes = []
    for entry in entries:
        data = (corpus / entry["file"]).read_bytes()
        if hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise ValueError(f"Payload hash mismatch: {entry['file']}")
        payload_sizes.append(len(data))
        payloads.append(data.decode("utf-8"))
    formats = {entry["format"] for entry in entries}
    if len(formats) != 1:
        raise ValueError("The selected corpus must use one program format")

    versions = {"mqt-core": version("mqt-core")}
    if versions["mqt-core"] != CORE_VERSION:
        raise RuntimeError(f"Expected mqt-core {CORE_VERSION}; found {versions['mqt-core']}")
    provider_revision = None
    if not args.simulate:
        package, expected, revision = PROVIDERS[args.backend]
        provider = distribution(package)
        if provider.version != expected:
            raise RuntimeError(f"Expected {package} {expected}; found {provider.version}")
        versions[package] = provider.version
        source = json.loads(provider.read_text("direct_url.json") or "{}")
        provider_revision = source.get("vcs_info", {}).get("commit_id")
        if provider_revision != revision:
            raise RuntimeError(f"Expected {package} commit {revision}; found {provider_revision}")
    attempt = ""
    previous = []
    cut_off_receipt = None
    if args.resume:
        if not (args.output / "measure.jsonl").is_file():
            parser.error("--resume requires the output directory of an interrupted run")
        if (args.output / "measurements.json").exists():
            parser.error("This run already saved measurements.json; there is nothing to resume")
        attempt = f".resume-{len(list(args.output.glob('measure.resume-*.jsonl'))) + 1}"
        receipts = args.output / "accepted-jobs.jsonl"
        if receipts.is_file():
            lines = [line for line in receipts.read_text().splitlines() if line.strip()]
            for number, line in enumerate(lines, 1):
                try:
                    previous.append(json.loads(line))
                except json.JSONDecodeError:
                    if number != len(lines):
                        parser.error(f"{receipts} is damaged at line {number}; it cannot be resumed")
                    cut_off_receipt = line  # the earlier process was killed while it wrote this line
    else:
        # An attempt that ended before its first record leaves only these two; it may start again.
        if args.output.is_dir() and {path.name for path in args.output.iterdir()} - {"measure.lock", "circuits"}:
            parser.error(f"{args.output} already holds a measurement; continue it with --resume or choose a new directory")
        args.output.mkdir(parents=True, exist_ok=True)
    # Two processes on one arm would both collect, and both submit what is missing.
    lock = (args.output / "measure.lock").open("a+")  # noqa: SIM115 - held until the process ends
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock.truncate(0)
        lock.write(f"Slurm job {os.getenv('SLURM_JOB_ID', 'none')} on {socket.gethostname()}, process {os.getpid()}\n")
        lock.flush()
    except BlockingIOError:
        lock.seek(0)
        parser.error(f"Another measurement process is using {args.output} ({lock.read().strip() or 'holder unknown'}). "
                     f"Wait for it to end. If squeue no longer lists that job, delete {args.output / 'measure.lock'} and resume again")
    except OSError as error:
        print(f"No lock on {args.output} ({error}); make sure that no other job measures this arm", file=sys.stderr)
    trace_path = args.output.resolve() / f"native{attempt}.jsonl"
    os.environ.pop("QDMI_STUDY_CAPABILITIES_FILE", None)
    if args.capture_wire:
        os.environ["QDMI_STUDY_WIRE_PROGRAMS"] = str(args.output.resolve() / "wire-programs.jsonl")
    else:
        os.environ.pop("QDMI_STUDY_WIRE_PROGRAMS", None)
    sdk_path = None
    manual_poll = args.backend in {"eqe", "emerald"} and args.waiting == "poll"
    # The local simulator reads OpenQASM only. A rehearsal samples EQE1's IQM JSON payloads itself.
    offline = args.simulate and formats == {"IQM_JSON"}
    if args.backend == "emerald" and not args.simulate:
        os.environ["QDMI_STUDY_REQUIRE_PROGRAM_SET"] = "1"
        os.environ["QDMI_STUDY_REQUIRE_VERBATIM"] = "1"
        # Polling from here would run beside the driver's background polls and downloads, so it turns them off.
        if manual_poll:
            os.environ["QDMI_STUDY_MANUAL_POLL"] = "1"
        else:
            os.environ.pop("QDMI_STUDY_MANUAL_POLL", None)
    elif args.backend == "sv1":
        os.environ.pop("QDMI_STUDY_REQUIRE_VERBATIM", None)
        os.environ.pop("QDMI_STUDY_REQUIRE_PROGRAM_SET", None)
        os.environ.pop("QDMI_STUDY_MANUAL_POLL", None)
    if args.timing_baseline:
        os.environ.pop("QDMI_STUDY_TRACE", None)
        os.environ.pop("QDMI_STUDY_AWS_SDK_TRACE", None)
    if args.native_trace:
        os.environ["QDMI_STUDY_TRACE"] = str(trace_path)
    if args.backend in {"emerald", "sv1"} and not args.simulate and os.getenv("QDMI_STUDY_TRACE"):
        sdk_path = trace_path.with_name(f"aws-sdk{attempt}.jsonl")
        os.environ["QDMI_STUDY_AWS_SDK_TRACE"] = str(sdk_path)
    from mqt.core.qdmi import CustomProperty, Job, ProgramFormat, builtin_driver

    circuits = args.output / "circuits"
    if not args.resume:
        circuits.mkdir(exist_ok=True)
        for entry in entries:
            link = circuits / Path(entry["file"]).name
            if not link.is_symlink():
                link.symlink_to(corpus / entry["file"])
    if args.simulate:
        os.environ.setdefault("MQT_CORE_DD_WORKER_BUDGET", "1")
    target_id = manifest["devices"][args.backend]["device_id"]
    width = len(manifest["devices"][args.backend]["mapping_names"])
    if width != manifest["molecule"].get("num_qubits", 4):
        raise ValueError("Mapped qubit count differs from the molecule")
    execution_id = "mqt.ddsim.default" if args.simulate else target_id
    if offline:
        from offline_device import DEVICE_ID, OfflineDevice

        execution_id = DEVICE_ID
    compilation = manifest.get("compilation", "offline-precompiled")
    workload = dict(shadows=len(entries), shots=shots, batch_size=args.batch_size, timing_baseline=args.timing_baseline,
                    polling_policy="foreground-fixed-delay" if manual_poll else "device-wait",
                    submission="all-first" if args.submit_first else "one-at-a-time",
                    poll_interval_seconds=POLL_INTERVAL_SECONDS if manual_poll else None,
                    depth_range=args.depth_range, native_depth_mean=sum(s["depth"] for s in sizes) / len(sizes),
                    compilation_target=target_id, execution_device=execution_id, native_trace=bool(os.getenv("QDMI_STUDY_TRACE")),
                    molecule=manifest["molecule"].get("molecule", "H2"), wait_seconds=args.wait_seconds,
                    resumed_attempt=len(list(args.output.glob("measure.resume-*.jsonl"))) + 1 if args.resume else 0,
                    manifest_sha256=manifest_hash, provider_revision=provider_revision, **plan_metadata)
    counts = []
    receipts = {}  # batch position -> the receipt of its accepted job
    receipts_path = args.output / "accepted-jobs.jsonl"

    def expected_receipt(first, batch):
        return {"first_program": first, "programs": len(batch), "manifest_sha256": manifest_hash,
                "circuits": [{"program_index": offset, "corpus_index": sizes[first+offset]["corpus_index"],
                              "payload_sha256": entry["sha256"]} for offset, entry in enumerate(batch)]}

    def write_receipts():
        """The whole list in batch order, as the audit reads it."""
        temporary = receipts_path.with_name("accepted-jobs.jsonl.tmp")
        temporary.write_text("".join(json.dumps(receipts[position]) + "\n" for position in sorted(receipts)))
        temporary.replace(receipts_path)

    positions = {first: position for position, (first, _) in enumerate(batches)}
    for receipt in previous:
        position = positions.get(receipt.get("first_program"))
        expected = None if position is None else expected_receipt(batches[position][0], entries[slice(*batches[position])])
        if expected is None or position in receipts or any(receipt.get(key) != value for key, value in expected.items()):
            parser.error(f"{receipts_path} was written for a different batch schedule; it cannot be resumed with these options")
        receipts[position] = receipt
    if cut_off_receipt is not None:
        # A receipt starts with the job ID. If that much was written, the job is found again; if not,
        # its batch is sent once more and the fragment stays on disk for whoever looks for the stray job.
        # Batches are submitted in order, so the fragment belongs to the first batch without a receipt.
        (args.output / f"cut-off-receipt{attempt}.txt").write_text(cut_off_receipt + "\n")
        found = re.match(r'\{"job_id": "([^"\\]+)"', cut_off_receipt)
        missing = [position for position in range(len(batches)) if position not in receipts]
        if found and missing:
            first, end = batches[missing[0]]
            receipts[missing[0]] = {"job_id": found[1], **expected_receipt(first, entries[first:end]),
                                    "device": None, "slurm_job_id": None, "recovered_from_cut_off_receipt": True}
        print(f"The last receipt in {receipts_path} was cut off; "
              + (f"job {found[1]} is collected again." if found else "its batch is sent again."), file=sys.stderr)
        write_receipts()
    signal.signal(signal.SIGTERM, terminate)
    capture = MeasurementCapture(args.output, workload, record_calls=not args.timing_baseline, suffix=attempt)
    try:
        started = time.monotonic()
        if cut_off_receipt is not None:
            capture.event("cut_off_receipt", fragment=cut_off_receipt[:200],
                          recovered_job_id=next((receipt["job_id"] for receipt in receipts.values()
                                                 if receipt.get("recovered_from_cut_off_receipt")), None))
        capture.event("device_open_start", execution_device=execution_id)
        session_options = {}
        if args.backend == "eqe" and not args.simulate:
            session_options = dict(base_url=os.environ["IQM_SERVER_URL"], backend=os.environ["IQM_QUANTUM_COMPUTER"],
                                   token=os.environ.get("IQM_TOKEN"), auth_file=os.environ.get("IQM_TOKENS_FILE"))
        with capture.call("builtin_driver.open_device()"):
            if offline:
                device = OfflineDevice(manifest["devices"][args.backend]["mapping_names"],
                                       args.output / "offline-jobs", QDMI_VERSION)
            else:
                device = builtin_driver.open_device(execution_id, **session_options)
        with capture.call("device.library_version()"):
            qdmi_version = device.library_version()
        if qdmi_version != QDMI_VERSION:
            raise RuntimeError(f"Expected QDMI {QDMI_VERSION}; device reports {qdmi_version}")
        program_format = ProgramFormat[formats.pop()]
        with capture.call("device.supported_program_formats()"):
            supported_formats = device.supported_program_formats()
        if program_format not in supported_formats:
            raise ValueError("Execution device does not support the prepared format")
        with capture.call("device.id"):
            device_id = device.id
        with capture.call("device.name()"):
            name = device.name()
        with capture.call("device.version()"):
            provider_version = device.version()
        sdk_metadata = {"aws_sdk_trace_build": verify_aws_sdk_trace(sdk_path)} if sdk_path else {}
        capture.event("device_open_end", execution_device=device_id, name=name,
                      provider_version=provider_version, provider_revision=provider_revision,
                      qdmi_version=qdmi_version, **sdk_metadata)
        calibration_id = None
        if args.backend == "eqe" and not args.simulate:
            with capture.call("device.query_custom_property()"):
                calibration_id = device.query_custom_property(CustomProperty.CUSTOM1, str)
        def record_availability(**where):
            """Device status and queue length, for the analysis only: BUSY is routine and no reason to stop."""
            availability = {}
            for query in ("status", "queue_length"):
                try:
                    with capture.call(f"device.{query}()"):
                        value = getattr(device, query)()
                    availability[query] = getattr(value, "name", value)
                except Exception as error:  # noqa: BLE001 - a missing property must not stop a paid run
                    availability[query] = f"unavailable: {type(error).__name__}: {str(error)[:200]}"
            capture.event("device_availability", **where, **availability)

        record_availability()
        capture.event(
            "measurement_start", **workload, **sdk_metadata, compilation=compilation,
            preparation_seed=manifest["seed"], sampling_seed=manifest["seed"] if args.simulate else None,
            corpus=str(corpus),
            calibration_id=calibration_id, mapping=manifest["devices"][args.backend]["mapping_names"],
            versions=versions,
            orchestrator_revision=subprocess.check_output(
                ["git", "-C", str(args.orchestrator), "rev-parse", "HEAD"], text=True).strip(),
        )
        def wait_for(job, job_id, first):
            if manual_poll:
                status, polls = poll_until_terminal(job, job_id, capture, args.wait_seconds)
            else:
                status, polls = wait_until_terminal(job, job_id, capture, args.wait_seconds), None
            capture.event("terminal_observed", first_program=first, job_id=job_id, status=status.name, poll_count=polls)
            return status

        open_jobs = {}  # batch position -> the handle of a job this process submitted and has not collected yet
        cpu_start_ns = {}

        def submit(position):
            first, end = batches[position]
            batch, programs = entries[first:end], payloads[first:end]
            # Before each batch, outside the timed submission, so a slow batch can be set against the queue.
            record_availability(first_program=first)
            capture.event("submission_start", first_program=first, programs=len(batch),
                          circuits=[dict(size, input_bytes=n) for size, n in
                                    zip(sizes[first:first + len(batch)], payload_sizes[first:first + len(batch)], strict=True)],
                          payload_sha256=[entry["sha256"] for entry in batch])
            cpu_start_ns[position] = time.process_time_ns()
            with capture.call("device.submit_job()"):
                submit_start_ns = time.perf_counter_ns()
                job = device.submit_job(programs, program_format, num_shots=shots,
                                        seed=manifest["seed"] + first if args.simulate else None)
                submit_end_ns = time.perf_counter_ns()
            capture.event("submission_return", first_program=first, programs=len(batch),
                          submit_start_ns=submit_start_ns, submit_end_ns=submit_end_ns)
            # Braket returns a local handle before AWS acceptance; querying its ID can block.
            with capture.call("job.id"):
                job_id = job.id
                id_return_ns = time.perf_counter_ns()
            receipts[position] = {"job_id": job_id, **expected_receipt(first, batch),
                                  "device": device_id, "slurm_job_id": os.getenv("SLURM_JOB_ID")}
            if position == max(receipts):
                with receipts_path.open("a") as stream:
                    stream.write(json.dumps(receipts[position]) + "\n")
            else:
                # A batch sent again after its first job was given up: keep the file in batch order.
                write_receipts()
            capture.event("submission_accepted", first_program=first, programs=len(batch), job_id=job_id,
                          id_return_ns=id_return_ns)
            open_jobs[position] = job
            if args.stop_after_accept == position:
                raise SystemExit(75)

        def collect(position):
            first, end = batches[position]
            batch, programs = entries[first:end], payloads[first:end]
            receipt = receipts.get(position)
            job = open_jobs.pop(position, None)
            fresh = job is not None
            status = None
            if job is None and receipt is not None:
                saved = None
                try:
                    saved = saved_counts(args.output, first, end)
                except ValueError as error:
                    # Not a complete batch after all: ask the provider for the job again.
                    capture.event("saved_counts_unreadable", first_program=first, job_id=receipt["job_id"], error=str(error)[:200])
                if saved is not None:
                    for entry, raw in zip(batch, saved, strict=True):
                        counts.append(decode_counts(raw, entry["result_layout"], shots, width))
                    capture.event("batch_restored", first_program=first, programs=len(batch), job_id=receipt["job_id"])
                    return
                # Accepted by an earlier attempt, never collected: ask the provider for it again.
                job_id = receipt["job_id"]
                cpu_start_ns[position] = time.process_time_ns()
                capture.event("reattach_start", first_program=first, programs=len(batch), job_id=job_id)
                with capture.call("device.retrieve_job_by_id()"):
                    job = device.retrieve_job_by_id(job_id)
                capture.event("collection_start", first_program=first, job_id=job_id, reattached=True)
                status = wait_for(job, job_id, first)
                if status != Job.Status.DONE:
                    # The provider gave this job up. Keep its receipt apart and send the batch once more.
                    del receipts[position]
                    with (args.output / "failed-jobs.jsonl").open("a") as stream:
                        stream.write(json.dumps({**receipt, "status": status.name}) + "\n")
                    write_receipts()
                    capture.event("reattached_job_failed", first_program=first, job_id=job_id, status=status.name)
                    job = status = None
            if job is None:
                submit(position)
                job = open_jobs.pop(position)
                fresh = True
            job_id = receipts[position]["job_id"]
            if status is None:
                capture.event("collection_start", first_program=first, job_id=job_id)
                status = wait_for(job, job_id, first)
            if status != Job.Status.DONE:
                raise RuntimeError(f"Job {job_id} ended with status {status.name}")
            raw_batch = []
            for offset in range(len(batch)):
                with capture.call("job.get_counts()", program_index=offset):
                    if offset == 0:
                        retrieval_start_ns = time.perf_counter_ns()
                    raw = read_counts(job, offset, capture, job_id)
                    if offset == 0:
                        first_counts_ns = time.perf_counter_ns()
                    if offset == len(batch) - 1:
                        retrieval_end_ns = first_counts_ns if offset == 0 else time.perf_counter_ns()
                        batch_cpu_ns = time.process_time_ns() - cpu_start_ns[position]
                    raw_batch.append(raw)
            capture.event("batch_counts_received", first_program=first, job_id=job_id,
                          retrieval_start_ns=retrieval_start_ns, first_counts_ns=first_counts_ns, retrieval_end_ns=retrieval_end_ns,
                          submit_to_counts_process_cpu_ns=batch_cpu_ns)
            # Save every histogram before anything below can reject one of them.
            file = counts_file(args.output, first)
            size = write_json(file, {"first_program": first, "job_id": job_id, "counts": raw_batch}, indent=None)
            capture.event("batch_counts_saved", first_program=first, job_id=job_id, file=file.name, bytes=size)
            for offset, (entry, raw) in enumerate(zip(batch, raw_batch, strict=True)):
                if not deferred_audit and fresh:
                    with capture.call("job.get_program()", program_index=offset):
                        retained = job.get_program(offset)
                    if retained != programs[offset]:
                        raise ValueError("QDMI retained payload differs from the prepared payload")
                index = first + offset
                counts.append(decode_counts(raw, entry["result_layout"], shots, width))
                capture.event("program_collected", program=index, job_id=job_id,
                              **({"payload_verified": True} if not deferred_audit and fresh else {}))
            capture.event("collection_end", first_program=first, job_id=job_id)
            with capture.call("del job"):
                del job
            print(f"Collected {len(counts)}/{len(entries)} circuits", flush=True)

        if args.submit_first:
            # Everything goes into the device's queue first. Collection then follows the order of submission.
            for position in range(len(batches)):
                if position not in receipts:
                    submit(position)
            capture.event("submission_phase_end", submitted=len(open_jobs), accepted=len(receipts))
        for position in range(len(batches)):
            collect(position)

        measurements = {
            "molecule": manifest["molecule"], "batch_size": args.batch_size,
            **{key: manifest[key] for key in ("trial", "upstream_revision", "provenance") if key in manifest},
            "simulated": args.simulate,
            "sampling_seed": manifest["seed"] if args.simulate else None, "compilation_target": target_id,
            "compilation": compilation, "manifest_sha256": manifest_hash, **plan_metadata,
            "workload": {"name": "study", "shadows": len(entries), "shots": shots, "walkers": args.walkers,
                         "quantum_steps": args.steps, "classical_steps": args.steps},
            "output": counts, "Q_save": [manifest["Q_save"][s["corpus_index"]] for s in sizes], "device": device_id,
            "seed": manifest["seed"], "full": False, "smoke": False,
            "qdmi_jobs": len(receipts), "elapsed_seconds": time.monotonic() - started,
            "resumed_attempts": workload["resumed_attempt"],
        }
        write_json(args.output / "measurements.json", measurements)
        capture.event("measurement_end", counts_file="measurements.json")
    except BaseException as error:
        capture.event("measurement_failed", error_type=type(error).__name__, error=str(error)[:500],
                      accepted_job_ids=[receipts[position]["job_id"] for position in sorted(receipts)])
        raise
    finally:
        capture.close()


if __name__ == "__main__":
    main()

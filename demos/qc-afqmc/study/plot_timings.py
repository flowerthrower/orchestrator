#!/usr/bin/env python3
"""Turn a BEAST measurement run into a standalone, expandable timeline."""

import argparse
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from itertools import chain, groupby
import json
from pathlib import Path
import re
import sys


@dataclass
class Span:
    name: str
    start: int
    end: int
    lane: str = "Python"
    detail: str = ""
    children: list["Span"] = field(default_factory=list)
    batch: int | None = None
    program_index: int | None = None
    call: str | None = None
    job_handle: int = 0
    asynchronous: bool = False
    region: bool = False
    native_caller_lane: str | None = None
    argument_context: str = ""

    def contains(self, other):
        return self.start <= other.start <= other.end <= self.end

    def to_plot(self, origin, batch=None):
        def visible_children(span, batch):
            for child in span.children:
                owner = child.batch if child.batch is not None else batch
                if child.call or child.region or child.lane == "Service":
                    yield child, owner
                else:
                    yield from visible_children(child, owner)

        children = sorted(visible_children(self, batch), key=lambda item: item[0].start)
        uncovered = None
        if (self.call or self.region) and self.name != "submission_executor_delay":
            intervals = [(max(self.start, child.start), min(self.end, child.end)) for child, _ in children
                         if not child.asynchronous and child.lane in (self.lane, self.native_caller_lane)
                         and child.name != "submission_executor_delay" and child.start < self.end
                         and child.end > self.start]
            covered = stage_totals(intervals)[2] if intervals else 0
            uncovered = max(0, (self.end - self.start) / 1e6 - covered)
        return {
            "name": self.call or self.name,
            **({"argument_context": self.argument_context} if self.argument_context else {}),
            "start": (self.start - origin) / 1e6,
            "end": (self.end - origin) / 1e6,
            "lane": self.lane,
            "async": self.asynchronous,
            "batch": batch,
            "region": self.region,
            "uncovered_ms": uncovered,
            "program_index": self.program_index,
            "detail": self.detail if self.program_index is None else
                      f"Circuit {self.program_index + 1} in batch. {self.detail}",
            "children": [child.to_plot(origin, owner) for child, owner in children],
        }


def read_records(path):
    with path.open(encoding="utf-8") as stream:
        for line, record in enumerate(stream, 1):
            if record.strip():
                try:
                    yield json.loads(record)
                except json.JSONDecodeError as error:
                    # A writer that was killed leaves one cut-off record at the end of its file.
                    if not record.endswith("\n") and not stream.readline():
                        print(f"Ignoring the incomplete last record of {path}, line {line}", file=sys.stderr)
                        return
                    raise ValueError(f"Invalid JSON in {path}, line {line}") from error


def frontend_tree(events, native):
    times = {item["event"]: item["monotonic_ns"] for item in events if "first_program" not in item}
    end = events[-1]["monotonic_ns"]
    label = "Python → saved counts" if "measurement_end" in times else "Python → last recorded event"
    if "preflight_end" in times:
        label = "Python → preflight report"
    if events[0].get("stage") == "compile" and "stage_end" in times:
        label = "Paired preparation window"
    root = Span(label, times.get("stage_start", events[0]["monotonic_ns"]), end)
    batches_by_job = {}

    if "device_open_start" in times:
        finished = "device_open_end" in times
        root.children.append(Span(
            "Open device" if finished else "Open device (incomplete)",
            times["device_open_start"], times.get("device_open_end", end),
            detail="Session setup, properties and format check",
        ))
    if "preflight_end" in times:
        root.children.append(Span("Metadata preflight", times["device_open_end"], end))
    if "measurement_start" not in times:
        return root, batches_by_job

    if times["device_open_end"] < times["measurement_start"]:
        root.children.append(Span("Record run metadata", times["device_open_end"], times["measurement_start"]))
    measurement = Span("Measurement loop and output", times["measurement_start"], end)
    root.children.append(measurement)
    batches = defaultdict(dict)
    collected = defaultdict(list)
    for item in events:
        if "first_program" in item:
            batches[item["first_program"]][item["event"]] = item
        if item["event"] == "program_collected":
            collected[item["job_id"]].append(item)

    starts = [item for item in events if item["event"] == "submission_start"]
    frees = [Span("del job", row["start_ns"], row["end_ns"]) for row in events
             if row["event"] == "python_call" and row["name"] == "del job"]
    if not frees:
        frees = sorted((span for span in native if span.name == "job_free"), key=lambda span: span.start)
    exact_calls = any(item["event"] == "python_call" for item in events)
    for index, item in enumerate(starts):
        begin = item["monotonic_ns"]
        marks = batches[item["first_program"]]
        next_batch = starts[index + 1]["monotonic_ns"] if index + 1 < len(starts) else end
        completed = "collection_end" in marks
        collected_at = marks.get("collection_end", {}).get("monotonic_ns", next_batch)
        batch_end = collected_at
        if completed:
            pos = bisect_left(frees, collected_at, key=lambda span: span.start)
            if pos < len(frees) and frees[pos].end <= next_batch:
                batch_end = frees[pos].end
        accepted = marks.get("submission_accepted")
        suffix = "" if completed else " (incomplete)"
        batch = Span(f"Batch {index + 1} · {item['programs']} circuit(s){suffix}", begin, batch_end,
                     detail=accepted["job_id"] if accepted else "Provider job ID not recorded", batch=index)
        measurement.children.append(batch)
        if accepted:
            batches_by_job[accepted["job_id"]] = batch

        accepted_at = accepted["monotonic_ns"] if accepted else batch_end
        submission = Span("Submit and record job ID" if accepted else "Submit (incomplete)", begin, accepted_at)
        batch.children.append(submission)
        if returned := marks.get("submission_return"):
            returned_at = returned["monotonic_ns"]
            if not exact_calls:
                exact_start = returned.get("submit_start_ns")
                submission.children.append(Span("submit_job()", begin if exact_start is None else exact_start,
                                                returned.get("submit_end_ns", returned_at), call="device.submit_job()",
                                                detail="Measured at call entry and return" if exact_start is not None
                                                else "Older trace, measured between submission_start and submission_return"))
            submission.children.append(Span("Wait for ID and save receipt", returned_at, accepted_at))

        if collection := marks.get("collection_start"):
            collection_span = Span("Wait and collect results" + suffix, collection["monotonic_ns"], collected_at)
            batch.children.append(collection_span)
            collection_span.children.extend(
                Span(f"Circuit {record['program'] + 1} collected", record["monotonic_ns"], record["monotonic_ns"],
                     detail="Raw counts saved and logical counts validated")
                for record in collected[collection["job_id"]]
            )

    if measurement.children and "measurement_end" in times:
        last = measurement.children[-1].end
        measurement.children.append(Span("Finish and save measurements.json", last, end))
    return root, batches_by_job


CAPABILITY_EVENTS = {
    "physical_qubits", "verbatim", "shots_minimum", "shots_maximum",
    "maximum_executables", "minimum_total_shots", "maximum_total_shots",
}


QDMI_ENTRY_POINTS = {
    "session_alloc", "session_init", "session_free", "session_set_parameter", "session_query_device_property",
    "session_query_site_property", "session_query_operation_property",
    "session_create_device_job", "job_free", "job_set_parameter", "job_set_programs", "job_get_program",
    "job_query_property", "job_submit", "job_wait", "job_get_results",
}

# Only trace scopes that enclose a specific function or call site belong in the call explorer.
BRAKET_CALLS = {
    "job_check_entry": "AMAZON_BRAKET_QDMI_device_job_check",
    "device_initialize": "AMAZON_BRAKET_QDMI_device_initialize",
    "device_finalize": "AMAZON_BRAKET_QDMI_device_finalize",
    "get_device_architecture": "fetchDeviceArchitecture", "resolve_s3_destination": "resolveS3Destination",
    "await_submission": "awaitSubmission", "job_check": "AMAZON_BRAKET_QDMI_Device_Job_impl_d::check",
    "refresh_status": "AMAZON_BRAKET_QDMI_Device_Job_impl_d::refreshStatus",
    "fetch_result_manifest": "fetchResultManifest",
    "prefetch_results": "fetchResults", "materialize_result": "fetchResultsInternal",
    "parse_input_circuit": "nativeProgram",
    "braket.GetDevice": "Aws::Braket::BraketClient::GetDevice",
    "braket.CreateQuantumTask": "Aws::Braket::BraketClient::CreateQuantumTask",
    "braket.GetQuantumTask": "Aws::Braket::BraketClient::GetQuantumTask",
    "s3.GetObject": "Aws::S3::S3Client::GetObject", "s3.CreateBucket": "Aws::S3::S3Client::CreateBucket",
    "sts.GetCallerIdentity": "Aws::STS::STSClient::GetCallerIdentity",
}
AWS_SDK_CALLS = {
    "Aws::Client::AWSClient::AttemptExhaustively", "Aws::Client::AWSClient::AttemptOneRequest",
    "Aws::Client::AWSClient::BuildHttpRequest", "Aws::Client::AWSAuthSigner::SignRequest",
    "Aws::Http::CurlHttpClient::MakeRequest", "curl_easy_perform", "Aws::Http::HttpClient::RetryRequestSleep",
}
IQM_CALLS = {
    "device_initialize": "IQM_QDMI_device_initialize",
    "device_finalize": "IQM_QDMI_device_finalize",
    "fetch_static_architecture": "Process_static_quantum_architecture",
    "fetch_calibrated_gates": "Process_calibrated_gates", "fetch_calibration_metrics": "Process_calibration_metrics",
    "get_token": "iqm::TokenManager::get_bearer_token", "parse_input_circuit": "nlohmann::json::parse",
    "http_get": "iqm::http::Get", "http_post": "iqm::http::Post", "http_attempt": "perform_attempt",
    "http_retry_sleep": "hooks.sleep", "http_rate_limit_sleep": "hooks.sleep",
    "job_check": "IQM_QDMI_device_job_check", "poll_sleep": "std::this_thread::sleep_for",
}

# Each tag below is an instrumented code region in the provider, rather than a single function.
BRAKET_REGIONS = {
    "parse_device_capabilities": "Parse device properties and cache capability flags and batch limits.",
    "adapt_programs": "Loop calling adaptProgram() for each input circuit.",
    "serialize_request": "Build CreateQuantumTaskRequest, serialize the action and set it on the request.",
    "submission_executor_delay": "From the queuedAt timestamp before packaging the task to its worker callback.",
    "parse_result_json": "Read the S3 response body into JsonValue and check the parsed object.",
}
IQM_REGIONS = {
    "serialize_request": "Build the IQM circuit array, recover output layouts and serialize the batch.",
    "decode_result_artifact": "Parse the IQM result artifact and populate the result cache for the batch.",
}


def native_call(row, device_id):
    event = row["event"]
    if device_id.startswith("amazon.braket."):
        if event in AWS_SDK_CALLS:
            return event
        if event == "poll_sleep":
            # Only startPrefetch passes the session and job handles to this timer.
            if row.get("session") == 0 and row.get("job") == 0:
                return "std::this_thread::sleep_for"
            if row.get("session") and row.get("job"):
                return "prefetchChanged_.wait_for"
            return None
        prefix, methods = "AMAZON_BRAKET_QDMI_device_", BRAKET_CALLS
    elif device_id.startswith("iqm."):
        if event in {"IQM_QDMI_device_job_submit_circuit", "IQM_QDMI_device_job_get_results_hist",
                     "Submit_circuit", "Get_histogram_results", "Check_job", "std::this_thread::sleep_until",
                     "iqm::http::internal::Perform_with_retries", "cpr::Session::Get", "cpr::Session::Post"}:
            return event
        prefix, methods = "IQM_QDMI_device_", IQM_CALLS
    else:
        return None
    return prefix + event if event in QDMI_ENTRY_POINTS else methods.get(event)


# QDMI 1.4.1 constants.h. None marks an explicitly reserved enum value.
QDMI_SELECTORS = {
    "session_query_device_property": ("prop", "DEVICE_PROPERTY", (
        "NAME", "VERSION", "STATUS", "LIBRARYVERSION", "QUBITSNUM", "SITES", "OPERATIONS", "COUPLINGMAP", None, None,
        "LENGTHUNIT", "LENGTHSCALEFACTOR", "DURATIONUNIT", "DURATIONSCALEFACTOR", "MINATOMDISTANCE",
        "SUPPORTEDPROGRAMFORMATS", "CHILDDEVICES", "QUEUELENGTH", "ID", "ISFULLYCONNECTED")),
    "session_query_site_property": ("prop", "SITE_PROPERTY", (
        "INDEX", "T1", "T2", "NAME", "XCOORDINATE", "YCOORDINATE", "ZCOORDINATE", "ISZONE", "XEXTENT", "YEXTENT",
        "ZEXTENT", "MODULEINDEX", "SUBMODULEINDEX")),
    "session_query_operation_property": ("prop", "OPERATION_PROPERTY", (
        "NAME", "QUBITSNUM", "PARAMETERSNUM", "DURATION", "FIDELITY", "INTERACTIONRADIUS", "BLOCKINGRADIUS",
        "IDLINGFIDELITY", "ISZONED", "SITES", "MEANSHUTTLINGSPEED", "PARAMETERDOMAIN", "ISAPPLICABLEEVERYWHERE")),
    "session_set_parameter": ("param", "DEVICE_SESSION_PARAMETER", (
        "BASEURL", "TOKEN", "AUTHFILE", "AUTHURL", "USERNAME", "PASSWORD", "CHILDDEVICE", "REQUESTTIMEOUT")),
    "job_set_parameter": ("param", "DEVICE_JOB_PARAMETER", (None, None, "SHOTSNUM")),
    "job_query_property": ("prop", "DEVICE_JOB_PROPERTY", (
        "ID", "PROGRAMFORMAT", None, "SHOTSNUM", "QUEUEPOSITION", "PROGRAMSNUM")),
    "job_set_programs": ("format", "PROGRAM_FORMAT", (
        "QASM2", "QASM3", "QIRBASESTRING", "QIRBASEMODULE", "QIRADAPTIVESTRING", "QIRADAPTIVEMODULE", None, "QPY", "IQMJSON")),
    "job_get_results": ("result", "JOB_RESULT", (
        "SHOTS", "HIST_KEYS", "HIST_VALUES", "STATEVECTOR_DENSE", "PROBABILITIES_DENSE", "STATEVECTOR_SPARSE_KEYS",
        "STATEVECTOR_SPARSE_VALUES", "PROBABILITIES_SPARSE_KEYS", "PROBABILITIES_SPARSE_VALUES")),
}


def recorded_arguments(event, arguments):
    parts = []
    selector = QDMI_SELECTORS.get(
        "job_get_results" if event in {"IQM_QDMI_device_job_get_results_hist", "Get_histogram_results"} else event
    )
    for key, value in arguments.items():
        if type(value) not in (int, bool):
            continue
        if selector and key == selector[0]:
            _, prefix, names = selector
            label = names[value] if 0 <= value < len(names) else None
            if 999999995 <= value <= 999999999:
                label = f"CUSTOM{value - 999999994}"
            parts.append(f"{key}=QDMI_{prefix}_{label}" if label else f"{key}={value}")
        elif key in ("size", "count", "programIndex", "numSites", "numParams", "timeout", "sizeOnly", "cached", "queuePosition"):
            parts.append(f"{key}={value}")
    return "Recorded · " + " · ".join(parts) if parts else ""


def native_forest(records, device_id):
    spans = []
    stacks = defaultdict(list)
    threads = {}
    regions = (BRAKET_REGIONS if device_id.startswith("amazon.braket.") else
               IQM_REGIONS if device_id.startswith("iqm.") else {})
    for row in sorted(records, key=lambda r: (r["start_ns"], -r.get("end_ns", r["start_ns"]))):
        name = row["event"]
        if name in CAPABILITY_EVENTS:
            continue
        start = row["start_ns"]
        end = row.get("end_ns", start)
        detail = row.get("remote_id", "")
        if name in regions:
            detail = regions[name]
        if name == "submission_executor_delay":
            start = end - row["value"]
        elif name == "serialize_request":
            detail += f" {row['value']:,} payload bytes."
        elif name == "http_retry_sleep":
            detail = "Backoff after HTTP 429 (Retry-After)."
        elif name == "http_rate_limit_sleep":
            detail = "Wait for the rate-limit window before attempting the request."
        elif name in {"http_attempt", "cpr::Session::Get", "cpr::Session::Post"}:
            detail = f"HTTP status {row['value']}"
            if row.get("endpoint"):
                detail += f" · {row['endpoint']}"
        thread = row.get("thread")
        if thread is None:
            lane = "Client marker"
        else:
            thread_number = threads.setdefault(thread, len(threads) + 1)
            lane = f"C++ T{thread_number}"
        program = row.get("program_index", -1)
        symbol = native_call(row, device_id)
        if name == "Aws::Http::CurlHttpClient::MakeRequest":
            status = row["value"]
            detail = f"HTTP status {status}" if status > 0 else "No HTTP response code recorded."
        elif name == "curl_easy_perform":
            detail = f"libcurl transfer returned CURLcode {row['value']}."
        elif name == "Aws::Http::HttpClient::RetryRequestSleep":
            detail = f"AWS SDK requested {row['value']} ms of retry delay."
        elif name == "Aws::Client::AWSAuthSigner::SignRequest":
            detail = "Virtual signing call in AWSClient::AttemptOneRequest."
        elif name in BRAKET_CALLS and symbol and symbol.startswith("Aws::"):
            detail = "Timed at the QDMI call site from SDK invocation through return."
        elif name == "http_attempt":
            detail += " · Client request attempt using CPR/libcurl."
        elif name == "fetch_result_manifest":
            detail = "Shared Braket result manifest for the entire job. A cache hit can return locally."
        if name == "poll_sleep" and symbol:
            if device_id.startswith("iqm."):
                detail = "iqm_device.cpp · IQM_QDMI_device_job_wait · std::chrono::seconds(sleep_duration)"
            elif symbol == "prefetchChanged_.wait_for":
                detail = "Device.cpp · startPrefetch · std::chrono::milliseconds{500}, interruptible"
            else:
                detail = "Device.hpp · wait · functions.sleepFor requests 100 ms. Device.cpp calls std::this_thread::sleep_for(duration)."
        span = Span(name, start, end, lane, detail, program_index=program if program >= 0 else None,
                    call=f"{symbol}()" if symbol else None, job_handle=row.get("job", 0), region=name in regions)
        if "arguments" in row:
            span.argument_context = recorded_arguments(name, row["arguments"])
        if name == "submission_executor_delay":
            # The queue interval spans threads and cannot enclose calls made on its worker.
            spans.append(span)
            continue
        stack = stacks[thread]
        while stack and (not stack[-1].contains(span) or (stack[-1].start, stack[-1].end) == (start, end)):
            stack.pop()
        if stack:
            stack[-1].children.append(span)
        else:
            spans.append(span)
        if end > start:
            stack.append(span)
    return spans


# Both historical capture scripts checked mqt-core 4.2.1 before tracing.
# These getters call a single property in that revision's QDMI.cpp.
_LEGACY_GETTERS = {
    "device": {"library_version", "supported_program_formats", "name", "version", "status",
               "sites", "operations", "qubits_num", "coupling_map", "duration_unit", "duration_scale_factor"},
    "site": {"index", "name", "t1", "t2"},
    "operation": {"name", "parameters_num", "qubits_num", "sites", "fidelity"},
}


def annotate_legacy_arguments(call):
    def label(span, text):
        if not span.argument_context:
            span.argument_context = "From source · " + text

    children = sorted((s for s in call.children if s.lane.startswith("C++")), key=lambda s: s.start)
    if not children:
        return
    owner, _, method = call.name.removesuffix("()").partition(".")
    if method in _LEGACY_GETTERS.get(owner, ()):
        query = f"session_query_{owner}_property"
        prop = f"QDMI_{owner.upper()}_PROPERTY_{method.replace('_', '').upper()}"
    elif call.name == "device.query_custom_property()" and (children[0].call or "").startswith("IQM_QDMI_"):
        query, prop = "session_query_device_property", "QDMI_DEVICE_PROPERTY_CUSTOM1"
    elif call.name == "builtin_driver.open_device()":
        query, prop = "session_query_device_property", "QDMI_DEVICE_PROPERTY_CHILDDEVICES"
    elif call.name in {"job.id", "job.get_program()"}:
        query = "job_query_property"
        prop = "QDMI_DEVICE_JOB_PROPERTY_ID" if call.name == "job.id" else "QDMI_DEVICE_JOB_PROPERTY_PROGRAMFORMAT"
    else:
        query, prop = None, None
    queries = [s for s in children if s.name == query]
    for i, s in enumerate(queries):
        access = (" · size query", " · value read")[i] if len(queries) == 2 else ""
        if call.name == "builtin_driver.open_device()" and len(queries) == 1:
            access = " · size query"
        label(s, f"prop = {prop}{access}")

    if call.name == "TargetEnvironment.from_device()":
        # In these two device revisions, CUSTOM3 and CUSTOM2 are unsupported on
        # these QPUs. Verify the complete fixed prefix before the first site.
        prefix = children[:10]
        if (len(children) > 10 and children[10].name == "session_query_site_property"
                and all(s.name == "session_query_device_property" for s in prefix)):
            for s, (prop, mode) in zip(prefix, (
                ("SUPPORTEDPROGRAMFORMATS", "size query"), ("SUPPORTEDPROGRAMFORMATS", "value read"),
                ("SUPPORTEDPROGRAMFORMATS", "size query"), ("SUPPORTEDPROGRAMFORMATS", "value read"),
                ("CUSTOM3", "size query"), ("NAME", "size query"), ("NAME", "value read"),
                ("CUSTOM2", "size query"), ("SITES", "size query"), ("SITES", "value read"),
            ), strict=True):
                label(s, f"prop = QDMI_DEVICE_PROPERTY_{prop} · {mode}")
            # snapshotCompilerTarget checks every site for ISZONE, reads the
            # qubit count, then snapshots index, name, T1 and T2 for each site.
            groups = (list(spans) for _, spans in groupby(children[10:], key=lambda span: span.name))
            zones, qubits, sites, after = (next(groups, []) for _ in range(4))
            if len(qubits) == 1 and qubits[0].name == "session_query_device_property":
                for s in zones:
                    label(s, "prop = QDMI_SITE_PROPERTY_ISZONE · value read")
                label(qubits[0], "prop = QDMI_DEVICE_PROPERTY_QUBITSNUM · value read")
                if (len(sites) == 5 * len(zones) and sites[0].name == "session_query_site_property"
                        and after and after[0].name == "session_query_device_property"):
                    fields = (("INDEX", "value read"), ("NAME", "size query"), ("NAME", "value read"),
                              ("T1", "value read"), ("T2", "value read"))
                    for s, (prop, mode) in zip(sites, fields * len(zones), strict=True):
                        label(s, f"prop = QDMI_SITE_PROPERTY_{prop} · {mode}")
    elif call.name == "job.get_counts()" and call.program_index is not None:
        results = [s for s in children if s.name == "job_get_results"]
        if len(results) == 4:
            for s, result, mode in zip(results, ("KEYS", "KEYS", "VALUES", "VALUES"),
                                       ("size query", "value read") * 2, strict=True):
                label(s, f"result = QDMI_JOB_RESULT_HIST_{result} · programIndex = {call.program_index} · {mode}")
    elif call.name == "job.get_program()" and call.program_index is not None:
        reads = [s for s in children if s.name == "job_get_program"]
        if len(reads) == 2:
            for s, mode in zip(reads, ("size query", "value read"), strict=True):
                label(s, f"programIndex = {call.program_index} · {mode}")


def attach_native(root, spans, events):
    def index(span):
        children = [index(child) for child in span.children if child.end > child.start]
        return span, sorted(children, key=lambda child: child[0].start)

    def locate(branch, span):
        parent, children = branch
        offset = bisect_right(children, span.start, key=lambda child: child[0].start) - 1
        if offset >= 0 and children[offset][0].contains(span):
            return locate(children[offset], span)
        return parent

    phases = index(root)
    calls = [Span(row["name"], row["start_ns"], row["end_ns"], call=row["name"],
                  detail=f"Corpus circuit {row['circuit_id']}" if "circuit_id" in row else "",
                  program_index=row.get("program_index")) for row in events if row["event"] == "python_call"]
    calls.extend(Span("ProcessPoolExecutor.submit() → completed future", row["start_ns"], row["end_ns"], region=True,
                      detail=f"Corpus circuit {row['circuit_id']} · dispatch through result delivery in the parent, including worker startup on the first circuit and IPC.")
                 for row in events if row["event"] == "worker_round_trip")
    calls.sort(key=lambda call: (call.start, -call.end))
    outer_calls = []
    stack = []
    for call in calls:
        while stack and not stack[-1].contains(call):
            stack.pop()
        if stack:
            stack[-1].children.append(call)
        else:
            locate(phases, call).children.append(call)
            outer_calls.append(call)
        stack.append(call)

    # The runner uses one Python thread. These QDMI entry points execute
    # synchronously and identify that thread in the provider's thread numbering.
    legacy = not calls
    if legacy:
        def collect(branch):
            node, children = branch
            if node.call:
                calls.append(node)
            for child in children:
                collect(child)
        collect(phases)
    call_index = root, [index(call) for call in (sorted(calls, key=lambda call: call.start) if legacy else outer_calls)]

    def enclosing_call(span):
        owner = locate(call_index, span)
        return owner if owner is not root else None

    anchors = {"session_alloc": "builtin_driver.open_device()", "job_submit": "device.submit_job()",
               "job_wait": "job.wait()", "job_get_results": "job.get_counts()", "job_free": "del job"}
    caller_lanes = set()
    submissions = defaultdict(list)
    releases = defaultdict(list)
    for span in spans:
        if span.name == "job_free":
            releases[span.job_handle].append(span.end)
        if span.name in anchors:
            call = enclosing_call(span)
            if call and call.call == anchors[span.name]:
                caller_lanes.add(span.lane)
                if span.name == "job_submit" and span.job_handle:
                    submissions[span.job_handle].append(span)

    for span in spans:
        parent = locate(phases, span)
        if len(caller_lanes) == 1 and span.lane in caller_lanes:
            parent = enclosing_call(span) or parent
            if parent.call:
                parent.native_caller_lane = span.lane
        elif len(caller_lanes) == 1 and span.lane.startswith("C++") and span.job_handle:
            owners = submissions[span.job_handle]
            pos = bisect_right(owners, span.start, key=lambda call: call.start) - 1
            if pos >= 0:
                owner = owners[pos]
                freed = releases[span.job_handle]
                release = bisect_left(freed, owner.start)
                if release == len(freed) or span.end <= freed[release]:
                    parent = owner
                    span.asynchronous = True
        # Phase intervals may include the approximate submit call in older traces.
        if legacy and parent.call and span.lane not in caller_lanes and not span.asynchronous:
            parent = root
        parent.children.append(span)
    opened = next((r for r in events if r["event"] == "device_open_end"), {})
    historical_builds = {
        "amazon.braket.iqm.emerald": "dd22a737f6c7b3d7a7a19d4dff7dba77906e9d3a",
        "iqm.default": "9d15f7dc80377631ce0d73e0929fba084751256e",
    }
    if (events and events[0].get("frontend") in {"raw-qdmi-precompiled", "mqt-compiler"}
            and opened.get("provider_revision") and not events[0].get("synthetic")
            and historical_builds.get(opened.get("execution_device")) == opened["provider_revision"]):
        for call in calls:
            annotate_legacy_arguments(call)
    return [call for call in calls if call.call == "device.submit_job()"]


def scheduler_metrics(run, submit_path, job_id, counts_unix_ns=None, retrieved_unix_ns=None, *, phase="measure"):
    cards = []
    if submit_path is None and (run / "submit.tsv").is_file():
        submit_path = run / "submit.tsv"
    if submit_path is None and job_id:
        receipt = f"paired-{phase}-{job_id}.submit.tsv"
        submit_path = next((p / "logs" / receipt for p in run.resolve().parents if (p / "logs" / receipt).is_file()), None)
    if submit_path is not None:
        fields = dict(line.split() for line in submit_path.read_text().splitlines() if line.strip())
        if {"submit_ns", "ack_ns"} <= fields.keys():
            submit_ns = int(fields["submit_ns"])
            elapsed = int(fields["elapsed_ns"]) if "elapsed_ns" in fields else int(fields["ack_ns"]) - submit_ns
            cards.append(("sbatch round trip", elapsed / 1e6))
            for label, end in (("sbatch → last get_counts() return", retrieved_unix_ns), ("sbatch → saved counts", counts_unix_ns)):
                if end is not None and end >= submit_ns:
                    cards.append((label, (end - submit_ns) / 1e6))
    path = run / "allocation-measure.txt"
    if path.is_file():
        dates = {}
        for key, value in re.findall(r"\b(SubmitTime|EligibleTime|StartTime)=(\S+)", path.read_text()):
            if re.match(r"\d{4}-\d{2}-\d{2}T", value):
                dates[key] = datetime.fromisoformat(value)
        if "StartTime" in dates:
            for key, label in (("SubmitTime", "Slurm pending"), ("EligibleTime", "Eligible queue wait")):
                if key in dates and dates["StartTime"] >= dates[key]:
                    cards.append((label, (dates["StartTime"] - dates[key]).total_seconds() * 1000))
    return cards


def provider_unix_ns(value):
    """Read an offset-bearing provider timestamp without losing fractional nanoseconds."""
    if not isinstance(value, str):
        raise ValueError("Provider timestamps must be ISO 8601 strings")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError(f"Provider timestamp must include a UTC offset: {value}")
    fraction = re.search(r"[Tt ]\d{2}:\d{2}:\d{2}[.,](\d+)", value)
    digits = fraction[1] if fraction else ""
    if len(digits) > 9:
        raise ValueError(f"Unsupported provider precision: {value}")
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return ((parsed - epoch) // timedelta(microseconds=1)) * 1000 + int(digits.ljust(9, "0")[6:])


def read_braket_task_timestamps(path, stage, batches_by_job, recorded):
    """Import the Braket team's task-ARN keyed Markdown or TSV export."""
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    required = {"Task ARN", "Status", "Marker 2 (CloudTrail eventTime)", "Marker 3 createdAt", "Marker 3 endedAt"}
    tsv = path.suffix.lower() == ".tsv"
    first_row = 1 if tsv else 2
    if len(lines) < first_row:
        raise ValueError(f"{path}: expected the Braket task timestamps table")

    def columns(line):
        if tsv:
            return line.split("\t")
        return [c.strip() for c in re.split(r"(?<!\\)\|", line.strip().removeprefix("|").removesuffix("|"))]

    headers = columns(lines[0])
    if not required.issubset(headers) or len(headers) != len(set(headers)):
        raise ValueError(f"{path}: missing or duplicate Braket timestamp columns")

    offset = stage["monotonic_ns"] - stage["unix_ns"]
    existing = {(job, span.name): span for span, job in recorded}
    spans, matched = [], set()
    for line in lines[first_row:]:
        if not line.strip():
            continue
        cells = columns(line)
        if len(cells) != len(headers):
            raise ValueError(f"{path}: invalid Braket timestamp table row")
        row = dict(zip(headers, cells, strict=True))
        job = row["Task ARN"]
        if job not in batches_by_job:
            continue
        if job in matched:
            raise ValueError(f"{path}: duplicate row for {job}")
        matched.add(job)

        lifecycle = []
        for field, name in (("Marker 3 createdAt", "Braket task created"), ("Marker 3 endedAt", "Braket task ended")):
            native = existing.get((job, name))
            if value := row[field]:
                ts = provider_unix_ns(value) + offset
                detail = f"{field} · exported UTC timestamp {value}."
                if native is None:
                    spans.append((Span(name, ts, ts, "Service", detail), job))
                else:
                    if native.start != ts:
                        detail += f" Export differs from the plotted SDK timestamp by {(ts - native.start) / 1e6:+g} ms."
                    native.detail = f"{native.detail} {detail}".strip()
            elif native is None:
                continue
            lifecycle.append(native.start if native is not None else ts)
        if len(lifecycle) == 2 and (job, "Braket task lifetime") not in existing:
            start, end = lifecycle
            if end < start:
                raise ValueError(f"{path}: endedAt precedes createdAt for {job}")
            spans.append((Span("Braket task lifetime", start, end, "Service", "Task createdAt to endedAt."), job))

        if value := row["Marker 2 (CloudTrail eventTime)"]:
            ts = provider_unix_ns(value) + offset
            spans.append((Span("CloudTrail · CreateQuantumTask", ts, ts, "Service",
                               f"CreateQuantumTask eventTime · 1 s precision · {value}"), job))
        states = {}
        for field, value in row.items():
            if not value or not field.startswith("Marker 4 "):
                continue
            state = field.removeprefix("Marker 4 ")
            ts = states[state] = provider_unix_ns(value) + offset
            spans.append((Span(f"EventBridge · {state}", ts, ts, "Service",
                               f"Task state-change event time · 1 s precision · {value}"), job))
        for a, b in (("QUEUED", "RUNNING"), ("RUNNING", "COMPLETED")):
            if a in states and b in states and states[a] < states[b]:
                spans.append((Span(f"EventBridge · {a} → {b}", states[a], states[b], "Service",
                                   "Elapsed between task state-change events, each with 1 s precision."), job))
    if not matched:
        raise ValueError(f"{path}: no task ARN matches this measurement run")
    return spans


def recorded_provider_spans(records, stage):
    spans, unaligned = [], 0
    offset = stage["monotonic_ns"] - stage["unix_ns"] if records else 0

    def iqm_interval(name, begin, end, job):
        if begin.start <= end.start:
            detail = f"IQM job status response · {begin.name} {begin.detail} → {end.name} {end.detail}"
            spans.append((Span(name, begin.start, end.start, "Service", detail), job))

    for row in records:
        job = row["remote_id"]
        for key, label in (("created_at_unix_ms", "Braket task created"), ("ended_at_unix_ms", "Braket task ended")):
            if key in row:
                ts = row[key] * 1_000_000 + offset
                spans.append((Span(label, ts, ts, "Service",
                                   f"Braket GetQuantumTask · {key} = {row[key]} · 1 ms precision"), job))
        if "created_at_unix_ms" in row and "ended_at_unix_ms" in row:
            a, b = (row[key] * 1_000_000 + offset for key in ("created_at_unix_ms", "ended_at_unix_ms"))
            if b >= a:
                spans.append((Span("Braket task lifetime", a, b, "Service", "Braket GetQuantumTask · createdAt → endedAt"), job))
        started = {}
        pending = {}
        boundaries = {}
        for event in row.get("timeline", []):
            try:
                ts = provider_unix_ns(event.get("timestamp")) + offset
            except (ValueError, TypeError):
                unaligned += 1
                continue
            status, source = event["status"], event.get("source") or "IQM"
            marker = Span(f"{source} · {status}", ts, ts, "Service", event["timestamp"])
            spans.append((marker, job))
            if status in {"created", "compilation_ended"}:
                boundaries[source, status] = marker
            elif status == "completed" and (source, "created") in boundaries:
                iqm_interval(f"{source} · job lifetime", boundaries.pop((source, "created")), marker, job)
            elif status == "execution_started" and (source, "compilation_ended") in boundaries:
                iqm_interval(f"{source} · compilation ended → execution started",
                             boundaries.pop((source, "compilation_ended")), marker, job)
            if status.startswith("pending_"):
                pending[source, status.removeprefix("pending_")] = marker
            phase, _, edge = status.rpartition("_")
            key = source, phase
            if edge == "started":
                if key in pending:
                    iqm_interval(f"{source} · pending_{phase} → {status}", pending.pop(key), marker, job)
                started.setdefault(key, []).append(marker)
            elif edge == "ended" and started.get(key):
                iqm_interval(f"{source} · {phase}", started[key].pop(0), marker, job)
    return spans, unaligned


def read_service_spans(path, stage):
    """Convert provider UTC intervals to the run's monotonic timeline."""
    rows = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        raise ValueError(f"{path} must contain a JSON array of spans")
    if not rows:
        return []
    if "unix_ns" not in stage:
        raise ValueError("Provider spans require unix_ns in the stage_start event")
    offset = stage["monotonic_ns"] - stage["unix_ns"]

    def parse(row):
        if not isinstance(row, dict):
            raise ValueError("Each provider span must be a JSON object")
        if row.get("synthetic") and not stage.get("synthetic"):
            raise ValueError("Synthetic provider spans require a synthetic run")
        name = row["name"]
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Each provider span must have a name")
        children = row.get("children", [])
        if not isinstance(children, list):
            raise ValueError(f"Provider span '{name}' must have a children array")
        program = row.get("program_index")
        if program is not None and (type(program) is not int or program < 0):
            raise ValueError(f"Invalid zero-based program_index on '{name}'")
        span = Span(name, provider_unix_ns(row["start_utc"]) + offset, provider_unix_ns(row["end_utc"]) + offset, "Service",
                    row.get("detail", ""), program_index=program)
        if span.end < span.start:
            raise ValueError(f"Provider span '{name}' ends before it starts")
        for child in map(parse, children):
            if not span.contains(child):
                raise ValueError(f"Provider span '{child.name}' falls outside its parent '{name}'")
            span.children.append(child)
        return span

    return [(parse(row), row.get("job_id")) for row in rows]


def stage_totals(intervals):
    """Return calls, summed inclusive duration and interval-union duration in milliseconds."""
    intervals = sorted(intervals)
    active = total = 0
    last_end = intervals[0][0]
    for start, end in intervals:
        total += end - start
        active += max(0, end - max(start, last_end))
        last_end = max(last_end, end)
    return [len(intervals), total / 1e6, active / 1e6]


def summarize_stages(root, starts, summary_only):
    run_calls = defaultdict(list)
    indexed = defaultdict(set)
    batches = [{"stages": defaultdict(list), "circuits": defaultdict(lambda: defaultdict(list)),
                "size": event["programs"], "inputs": event.get("circuits", [])} for event in starts]

    def visit(span, batch):
        if span.batch is not None:
            batch = span.batch
        program = span.program_index
        if program is not None and (batch is None or not 0 <= program < batches[batch]["size"]):
            raise ValueError(f"Cannot associate '{span.name}' program_index {program} with a batch")
        source = "C++" if span.lane.startswith("C++") else span.lane
        name = span.name if span.lane == "Service" or span.region else span.call
        if span.region:
            source += " region"
        if summary_only and span.lane == "Python" and not name:
            source = "Interval"
            name = "Batch elapsed" if span.batch is not None else span.name
        if name and (span.end > span.start or span.program_index is not None) and span.lane != "Run":
            key = f"{source} · {name}"
            interval = span.start, span.end
            run_calls[key].append(interval)
            # One outer transport call per client attempt. The nested transfer/retry
            # spans remain visible in the waterfall and do not enter this metric.
            if span.name in {"Aws::Http::CurlHttpClient::MakeRequest", "cpr::Session::Get", "cpr::Session::Post"}:
                transport = "Interval · HTTP transport (AWS MakeRequest / IQM CPR Get or Post)"
                run_calls[transport].append(interval)
                if batch is not None:
                    batches[batch]["stages"][transport].append(interval)
            if program is not None:
                indexed[key].add((batch, program))
            if batch is not None and (not summary_only or source != "Interval"):
                batches[batch]["stages"][key].append(interval)
                if program is not None and not summary_only:
                    batches[batch]["circuits"][key][program].append(interval)
        for child in span.children:
            visit(child, batch)

    visit(root, None)
    for batch in batches:
        batch["stages"] = {key: stage_totals(v) for key, v in batch["stages"].items()}
        batch["circuits"] = {key: {idx: stage_totals(v) for idx, v in programs.items()}
                             for key, programs in batch["circuits"].items()}
    return {key: stage_totals(v) for key, v in run_calls.items()}, batches, {k: len(v) for k, v in indexed.items()}


def preparation_trace(path, phase, arm, job_id, measurement):
    records = list(read_records(path))
    anchor = next((r for r in records if r["event"] == "stage_start"), {})
    expected_stage = "compile" if phase == "compile" else "measure"
    if anchor.get("stage") != expected_stage or str(anchor.get("slurm_job_id")) != job_id:
        raise ValueError(f"{path}: unexpected preparation job or stage")
    if bool(anchor.get("synthetic")) != bool(measurement.get("synthetic")):
        raise ValueError(f"{path}: preparation and measurement disagree on synthetic data")
    workload = anchor.get("workload", {})
    if workload.get("backend", arm) != arm:
        raise ValueError(f"{path}: unexpected compiler backend")
    if phase == "preflight":
        expected_hash = measurement.get("workload", {}).get("manifest_sha256")
        if expected_hash and workload.get("manifest_sha256") and expected_hash != workload["manifest_sha256"]:
            raise ValueError(f"{path}: preflight and measurement used different circuit manifests")
        if any(r["event"] == "measurement_start" for r in records):
            raise ValueError(f"{path}: expected a preflight trace")
    device_id = next((r["execution_device"] for r in records if r.get("execution_device")),
                     workload.get("execution_device", ""))
    native = read_native_trace(path.parent, device_id, [])
    origin = anchor["monotonic_ns"]
    # The final native destructor may run after Python closes its stage log.
    end = max([r.get("monotonic_ns", origin) for r in records] + [s.end for s in native])
    root = Span(phase, origin, end)
    attach_native(root, native, records)
    return {"phase": phase, "arm": arm, "job_id": job_id, "host": anchor.get("hostname"),
            "file": "prepare_paired.py" if phase == "compile" else "run_precompiled.py",
            "unix_ns": anchor["unix_ns"], "native": bool(native), "tree": root.to_plot(origin)}


def pipeline_view(run, stage, provider_spans, batches, retrieved_utc, counts_utc, *, measurement_native):
    path = run.parent / f"{run.name}-pipeline.json"
    if not path.is_file():
        return None
    pipeline = json.loads(path.read_text())
    if bool(stage.get("synthetic")) != bool(pipeline.get("synthetic")):
        raise ValueError(f"{path}: pipeline and measurement disagree on synthetic data")
    jobs = pipeline["jobs"]
    measure_job = str(stage.get("slurm_job_id"))
    if not any(job["job_id"] == measure_job for job in jobs):
        raise ValueError(f"{path}: missing measurement job {measure_job}")

    summary_path = run / "summary.json"
    summary = json.loads(summary_path.read_text()) if summary_path.is_file() else {}
    if summary.get("propagation_slurm_job_id") is None:
        summary = {}  # A terminated batch can leave the upstream summary before job provenance is written.
    elif str(summary["propagation_slurm_job_id"]) not in {job["job_id"] for job in jobs}:
        raise ValueError(f"{summary_path}: propagation job does not match {path.name}")
    groups = []
    traces = []
    for job in jobs:
        job_id = job["job_id"]
        rows = []
        def add(name, lane, start, end, *, detail="", cpu_ns=None, elapsed_ns=None, payload=False):
            if start is not None and end is not None and end >= start:
                rows.append(dict(name=name, lane=lane, start=start, end=end, detail=detail, payload=payload,
                                 cpu_ms=None if cpu_ns is None else cpu_ns / 1e6,
                                 elapsed_ms=((end - start) if elapsed_ns is None else elapsed_ns) / 1e6))

        receipt = job["submission"]
        add("sbatch", "Login", receipt.get("submit_ns"), receipt.get("ack_ns"), elapsed_ns=receipt.get("elapsed_ns"))
        for attempt in job["attempts"]:
            marks = attempt["events"]
            times = attempt["controller_times_utc"]
            def controller(key):
                value = times.get(key, "")
                return provider_unix_ns(value + "Z") if re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d", value) else None
            def compute_span(name, first, last, detail, payload=False):
                if not first or not last:
                    return
                a, b = first.get("node_uptime_s"), last.get("node_uptime_s")
                elapsed = round((b - a) * 100) * 10_000_000 if a is not None and b is not None else None
                start, end = first["unix_ns"], last["unix_ns"]
                if elapsed is not None:
                    detail += " · node uptime (10 ms resolution)"
                    if end < start:
                        end = start + elapsed
                        detail += " · wall clock stepped backwards"
                add(name, "Compute", start, end, detail=detail, elapsed_ns=elapsed, payload=payload)
            attempt_note = f"Attempt {attempt['restart'] + 1}"
            nodes = attempt.get("node_list") or attempt.get("batch_host") or ""
            host = " · ".join(filter(None, [attempt_note, nodes]))
            add("Submitted → eligible", "Slurm", controller("SubmitTime"), controller("EligibleTime"), detail=attempt_note)
            add("Eligible queue", "Slurm", controller("EligibleTime"), controller("StartTime"), detail=attempt_note)
            for key, name in (("StartTime", "Allocation start"), ("AccrueTime", "Priority accrual starts"),
                              ("LastSchedEval", "Last scheduling evaluation")):
                stamp = controller(key)
                add(name, "Slurm", stamp, stamp, detail=f"{attempt_note} · scontrol {key} · whole seconds")
            code = marks.get("batch_exit", {}).get("exit_code")
            compute_span("Batch script", marks.get("batch_start"), marks.get("batch_exit"), f"{host} · exit {code}")
            compute_span("Batch setup", marks.get("batch_start"), marks.get("payload_start"), host)
            for payload in attempt["payloads"]:
                compute_span(payload.get("label") or "Payload", payload["start"], payload.get("exit"), host, payload=True)

        if any(a["stage"] == "prepare" for a in job["attempts"]):
            corpus = run.parent / "corpus"
            compile_arm = "eqe" if run.name == "eqe-single" else run.name
            for arm in ("shared", compile_arm):
                path = corpus / "compile" / arm / "compile.jsonl"
                if path.is_file():
                    traces.append(preparation_trace(path, "compile", arm, job_id, stage))
            path = corpus / f"{run.name}-limits" / "measure.jsonl"
            if path.is_file():
                traces.append(preparation_trace(path, "preflight", run.name, job_id, stage))

        if job_id == measure_job:
            # The complete measurement call tree is already stored in report.tree.
            traces.append({"phase": "measure", "arm": run.name, "job_id": job_id, "host": stage.get("hostname"),
                           "file": "run_precompiled.py", "unix_ns": stage["unix_ns"], "native": measurement_native})
            add("Measurement sbatch → last job.get_counts() return", "Login → compute", receipt.get("submit_ns"), retrieved_utc)
            add("Counts saved", "Compute", counts_utc, counts_utc, detail="measurements.json")
            offset = stage["unix_ns"] - stage["monotonic_ns"]
            for remote_id, batch in batches.items():
                # A partial batch's synthesized end is useful in the call waterfall only.
                if "(incomplete)" not in batch.name:
                    add(batch.name, "Compute", offset + batch.start, offset + batch.end,
                        detail=f"{stage.get('hostname', '')} · {remote_id}")
            for span, remote_id in provider_spans:
                add(span.name, "Provider", offset + span.start, offset + span.end, detail=remote_id or "")

        if str(summary.get("propagation_slurm_job_id")) == job_id:
            start = summary.get("propagation_start_unix_ns")
            for phase in ("load_shadows_chemistry_and_trials", "propagation_call_including_collectives",
                          "validation_reduction_and_save_arrays"):
                elapsed = summary.get("rank_zero_elapsed_ns", {}).get(phase)
                if start is None or elapsed is None:
                    break
                add(phase.replace("_", " "), "MPI rank 0", start, start + elapsed)
                start += elapsed
            if filename := summary.get("walker_timing_file"):
                if Path(filename).name != filename:
                    raise ValueError(f"Invalid walker timing filename in {summary_path}")
                for rank in json.loads((run / filename).read_text()):
                    for call in rank.get("collectives", ()):
                        start = call["start_unix_ns"]
                        add(call["name"], "MPI rank 0", start, start + call["elapsed_ns"],
                            detail=f"{rank['host']} · rank-zero call, included in propagation · may include waiting for other ranks")
                    for walker in rank["samples"]:
                        start = walker["start_unix_ns"]
                        add(f"{walker['ensemble']} walker {walker['rank_local_index']}", "Walker", start,
                            start + walker["elapsed_ns"], cpu_ns=walker["process_cpu_ns"],
                            detail=f"{rank['host']} · MPI rank {rank['rank']} · rank-local index")
        attempts = job["attempts"]
        groups.append({"id": job_id, "stage": attempts[-1]["stage"] if attempts else "Slurm job",
                       "nodes": list(dict.fromkeys(a["node_list"] for a in attempts if a.get("node_list"))),
                       "rows": sorted(rows, key=lambda row: row["start"]), "accounting": job["accounting"]})
    rows = [row for group in groups for row in group["rows"]]
    origin = min([r["start"] for r in rows] + [trace["unix_ns"] for trace in traces])
    traces.sort(key=lambda trace: trace["unix_ns"])
    for trace in traces:
        trace["offset_ms"] = (trace.pop("unix_ns") - origin) / 1e6
    for row in rows:
        row["start"] = (row["start"] - origin) / 1e6
        row["end"] = (row["end"] - origin) / 1e6
    ns = pipeline.get("first_sbatch_to_last_batch_exit_ns")
    return {"jobs": groups, "traces": traces, "origin_utc": datetime.fromtimestamp(origin // 10**9, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            + f".{origin % 10**9:09d} UTC", "duration_ms": ns / 1e6 if ns is not None else None,
            "accounting_error": pipeline.get("sacct_error"), "succeeded": pipeline.get("all_batch_scripts_succeeded"),
            "energies": {k: summary[k] for k in ("final_quantum_energy", "final_classical_energy") if k in summary}}


def read_native_trace(run, device_id, provider_records):
    native_path = run / "native.jsonl"
    def driver_records():
        if native_path.is_file():
            for row in read_records(native_path):
                if row["event"] == "provider_timing":
                    provider_records.append(row)
                elif row["event"] != "http_transfer":  # sizes and server time, kept in the file for the analysis
                    yield row
    records = driver_records()
    sdk_path = run / "aws-sdk.jsonl"
    if device_id.startswith("amazon.braket.") and sdk_path.is_file():
        records = chain(records, (row for row in read_records(sdk_path) if row["event"] in AWS_SDK_CALLS))
    return native_forest(records, device_id)


def make_report(run, submit_path, service_path=None, *, summary_only=False, braket_timestamps=None):
    stage_path = run / "measure.jsonl" if (run / "measure.jsonl").exists() else run / "compile.jsonl"
    events = sorted(read_records(stage_path), key=lambda row: row["monotonic_ns"])
    if not events:
        raise ValueError(f"{stage_path} has no timing events")
    stage = next(row for row in events if row["event"] == "stage_start")
    device_id = next((row["execution_device"] for row in events if row.get("execution_device")),
                     stage.get("workload", {}).get("execution_device", ""))
    provider_records = []
    native = read_native_trace(run, device_id, provider_records)
    frontend, batches_by_job = frontend_tree(events, native)
    origin = frontend.start
    root = Span("Recorded run", min([origin, *(span.start for span in native)]),
                max([frontend.end, *(span.end for span in native)]), "Run", children=[frontend])
    attach_native(root, native, events)
    recorded_ms = (root.end - root.start) / 1e6
    if service_path is None:
        candidate = run / "provider-spans.json"
        service_path = candidate if candidate.is_file() else None
    imported = read_service_spans(service_path, stage) if service_path is not None else []
    for span, job_id in imported:
        if job_id is not None and (not isinstance(job_id, str) or job_id not in batches_by_job):
            raise ValueError(f"Provider span '{span.name}' refers to an unknown job ID: {job_id}")
    recorded, unaligned = recorded_provider_spans(provider_records, stage)
    if device_id.startswith("amazon.braket.") and stage.get("stage") == "measure":
        if braket_timestamps is None:
            braket_timestamps = next((p for p in (run / "braket-task-timestamps.md", run / "braket-task-timestamps.tsv")
                                      if p.is_file()), None)
        if braket_timestamps is not None:
            imported.extend(read_braket_task_timestamps(braket_timestamps, stage, batches_by_job, recorded))
    service_spans = recorded + imported
    for span, job_id in service_spans:
        batch = batches_by_job.get(job_id)
        # A provider's clock can put the span outside the client interval.
        span.batch = batch.batch if batch else None
        parent = batch if batch is not None and batch.contains(span) else root
        if job_id:
            span.detail = f"Provider job {job_id}. {span.detail}".rstrip()
        parent.children.append(span)
        if not root.contains(span):
            root.name = "Timeline"
            root.start = min(root.start, span.start)
            root.end = max(root.end, span.end)
    opened = next((row for row in events if row["event"] == "device_open_end"), {})
    device = opened.get("name") or device_id or stage.get("frontend", "QDMI")
    status = {"measurement_end": "Counts saved", "preflight_end": "Preflight complete",
              "measurement_failed": "Failed"}.get(events[-1]["event"], "Incomplete trace")
    if stage.get("stage") == "compile" and events[-1]["event"] == "stage_end":
        status = "Compilation complete"
    workload = dict(stage.get("workload", {}))
    if "aws_sdk_trace_build" in opened:
        workload["aws_sdk_trace_build"] = opened["aws_sdk_trace_build"]
    workload.update(next((row for row in events if row["event"] == "measurement_start"), {}))
    schedule = workload.get("batch_sizes")
    if schedule and workload.get("batch_schedule_kind") != "fixed" and len(set(schedule)) > 1:
        pieces = []
        for size, group in groupby(schedule):
            repeats = sum(1 for _ in group)
            pieces.append(str(size) if repeats == 1 else f"{repeats}×{size}")
        workload["batch_schedule"] = "Mixed: " + ", ".join(pieces)
    starts = [e for e in events if e["event"] == "submission_start"]
    inputs = [c for event in starts for c in event.get("circuits", [])]
    if inputs and len(inputs) == workload.get("shadows"):
        workload["input_bytes"] = sum(c["input_bytes"] for c in inputs)
        workload["native_gates"] = sum(c["gates"] for c in inputs)
    totals, batches, indexed_counts = summarize_stages(root, starts, summary_only)
    finished = {e["first_program"]: e["monotonic_ns"] for e in events if e["event"] == "collection_end"}
    accepted = {e["first_program"]: e for e in events if e["event"] == "submission_accepted"}
    received = {e["first_program"]: e for e in events if e["event"] == "batch_counts_received"}
    submit_ns = {e["first_program"]: e["monotonic_ns"] for e in starts}
    submit_ns.update((e["first_program"], e["submit_start_ns"]) for e in events
                     if e["event"] == "submission_return" and "submit_start_ns" in e)
    for event, batch in zip(starts, batches):
        first = event["first_program"]
        receipt = accepted.get(first, {})
        batch["job_id"] = receipt.get("job_id")
        if "id_return_ns" in receipt:
            batch["id_ms"] = (receipt["id_return_ns"] - submit_ns[first]) / 1e6
        if first in received:
            read = received[first]
            batch["retrieval_ms"] = (read["retrieval_end_ns"] - read["retrieval_start_ns"]) / 1e6
            batch["in_memory_ms"] = (read["retrieval_end_ns"] - submit_ns[first]) / 1e6
            if "first_counts_ns" in read:
                batch["first_in_memory_ms"] = (read["first_counts_ns"] - submit_ns[first]) / 1e6
        end = finished.get(first)
        batch["collection_ms"] = None if end is None else (end - submit_ns[first]) / 1e6
        if end is not None and first in received:
            batch["archive_ms"] = (end - received[first]["retrieval_end_ns"]) / 1e6
        if summary_only:
            del batch["inputs"], batch["circuits"]
    counts_utc = events[-1].get("unix_ns") if status == "Counts saved" else None
    wall_anchor = next((e for e in reversed(events) if "unix_ns" in e), None)
    clock_change = None
    if "unix_ns" in stage and wall_anchor:
        clock_change = ((wall_anchor["unix_ns"] - stage["unix_ns"]) -
                        (wall_anchor["monotonic_ns"] - stage["monotonic_ns"]))
    retrieved_utc = None
    if received and counts_utc is not None:
        last_return = max(e["retrieval_end_ns"] for e in received.values())
        retrieved_utc = counts_utc + last_return - events[-1]["monotonic_ns"]
    elif status == "Counts saved":
        last = next((e for e in reversed(events) if e["event"] == "python_call" and e["name"] == "job.get_counts()"), None)
        if last and counts_utc is not None:
            anchor = last if "unix_ns" in last else events[-1]
            retrieved_utc = anchor["unix_ns"] + last["end_ns"] - anchor["monotonic_ns"]
    cards = scheduler_metrics(run, submit_path, stage.get("slurm_job_id"), counts_utc, retrieved_utc,
                              phase="prepare" if stage.get("stage") == "compile" else "measure")
    if stage.get("stage") == "compile":
        if metric := totals.get("Python region · ProcessPoolExecutor.submit() → completed future"):
            cards.append(("Compiler worker round trip", metric[2]))
        for key in ("TargetEnvironment.from_device()", "compile_program()", "serialize_program()", "serialize_sv1_program()"):
            if metric := totals.get(f"Python · {key}"):
                cards.append((key, metric[2]))
    if summary_only:
        completed_reads = [(submit_ns[e["first_program"]], received[e["first_program"]]["retrieval_end_ns"])
                           for e in starts if e["first_program"] in received]
        if completed_reads:
            totals["Interval · Submission to all histograms in memory"] = stage_totals(completed_reads)
            totals["Interval · Batch histogram retrieval"] = stage_totals(
                [(e["retrieval_start_ns"], e["retrieval_end_ns"]) for e in received.values()])
        first_reads = [(submit_ns[first], row["first_counts_ns"]) for first, row in received.items()
                       if "first_counts_ns" in row]
        if first_reads:
            totals["Interval · Submission to first histogram in memory"] = stage_totals(first_reads)
        archive = [(received[first]["retrieval_end_ns"], end) for first, end in finished.items() if first in received]
        if archive:
            totals["Interval · Verify and archive batch results"] = stage_totals(archive)
        collected = defaultdict(list)
        for event in events:
            if event["event"] == "program_collected":
                collected[event["job_id"]].append(event["monotonic_ns"])
        for key, first_result in (("Batch to first saved circuit", True), ("Batch to all saved circuits", False)):
            intervals = []
            for job_id, batch_span in batches_by_job.items():
                times = collected[job_id]
                if times and (first_result or len(times) == batches[batch_span.batch]["size"]):
                    intervals.append((submit_ns[starts[batch_span.batch]["first_program"]], times[0] if first_result else times[-1]))
            if intervals:
                totals[f"Interval · {key}"] = stage_totals(intervals)
        for label, ms in cards:
            totals[f"Slurm · {label}"] = [1, ms, ms]
    return {
        "title": run.name, "device": device, "stage": stage.get("stage"), "host": stage.get("hostname"), "job": stage.get("slurm_job_id"),
        "status": "Dummy data" if stage.get("synthetic") else status,
        "scenario": stage.get("scenario") if stage.get("synthetic") else None,
        "recorded_ms": recorded_ms, "complete": status in {"Counts saved", "Compilation complete"}, "synthetic": bool(stage.get("synthetic")),
        "unaligned": unaligned, "client_clock_anchor_change_ns": clock_change,
        "workload": {key: workload.get(key) for key in ("molecule", "shadows", "shots", "batch_size", "batch_schedule", "depth_range",
                     "native_depth_mean", "manifest_sha256", "compilation_target", "execution_device", "provider_revision",
                     "native_trace", "timing_baseline", "aws_sdk_trace_build", "input_bytes", "native_gates",
                     "polling_policy", "poll_interval_seconds")},
        "stages": totals, "indexed_counts": indexed_counts, "batches": batches,
        "cards": cards,
        "native": bool(native), "service": bool(service_spans), "python_calls": any(e["event"] == "python_call" for e in events),
        "tree": None if summary_only else root.to_plot(origin),
        "pipeline": pipeline_view(run, stage, service_spans, batches_by_job, retrieved_utc, counts_utc, measurement_native=bool(native))
                    if not summary_only and stage_path.name == "measure.jsonl" else None,
    }


HTML = r"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>QDMI timing explorer</title>
<style>
  :root{color-scheme:light;--ink:#152840;--muted:#51617a;--line:#d9e1ed;--surface:#fff;--bg:#ecf2f9;--track:#edf2f8}
  *{box-sizing:border-box} body{margin:0;background:var(--bg);color:var(--ink);font:15px system-ui,sans-serif}
  main{max-width:1440px;margin:auto;padding:clamp(16px,4vw,50px)}
  header{display:flex;align-items:flex-start;justify-content:space-between;gap:16px;flex-wrap:wrap}
  h1{font-size:clamp(26px,4vw,43px);letter-spacing:-.045em;margin:0;overflow-wrap:anywhere}
  p{margin:5px 0;color:var(--muted)} .status{background:#dce9f8;border-radius:100px;padding:7px 13px;font-weight:650}
  .report-controls{display:grid;justify-items:end;gap:5px;margin-left:auto}
  #devices:not([hidden]){display:inline-flex;padding:3px;border:1px solid #bdccdc;border-radius:10px;background:#fff}
  #devices button{border:0;border-radius:7px;padding:7px 13px;background:transparent;font-weight:650}
  #devices button[aria-pressed=true]{background:#234e88;color:white}
  #devices:not([hidden]) + .status{background:none;padding:0 3px;color:var(--muted);font-size:12px}
  #cards{display:flex;flex-wrap:wrap;gap:10px;margin:22px 0}
  .card{display:grid;gap:5px;min-width:142px;border:1px solid var(--line);border-radius:13px;background:var(--surface);padding:10px 14px}
  .card span,.legend,.duration,#range{font-size:12px;color:var(--muted)}
  .card strong,.duration,#range{font-variant-numeric:tabular-nums} .card strong{font-size:18px}
  .panel{background:var(--surface);border:1px solid var(--line);border-radius:16px;overflow:hidden}
  .tools{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;padding:13px 15px;border-bottom:1px solid var(--line)}
  button{font:inherit;color:inherit;cursor:pointer} .reset{background:#fff;border:1px solid var(--line);border-radius:7px;padding:5px 10px}
  .reset:disabled{opacity:.48;cursor:default} .legend{display:flex;gap:14px;flex-wrap:wrap;align-items:center}
  .dot{width:8px;height:8px;display:inline-block;margin-right:4px;border-radius:50%;background:#4e7ac2}
  .dot.native,.native .bar{background:#137f82}.dot.worker,.worker .bar{background:#98601b}
  .dot.service,.service .bar{background:#7951a6}.dot.sdk,.sdk .bar{background:#9a581b}
  .dot.http,.http .bar{background:#3b6982}.dot.region,.region .bar{background:#74603c}
  .extra{margin:8px 16px;border:0;background:none;color:var(--muted);padding:4px 0}
  .scroll{overflow:auto;max-height:74vh}.grid{min-width:730px}
  .row,.axis{display:grid;grid-template-columns:minmax(300px,42%) 85px minmax(0,1fr) 80px 80px;gap:12px;align-items:center;padding:0 16px}
  .axis{position:sticky;top:0;z-index:2;background:var(--surface);font-size:12px;color:var(--muted);height:40px;border-bottom:1px solid var(--line)}
  #ticks{display:flex;justify-content:space-between;gap:6px;font-variant-numeric:tabular-nums}
  .row{min-height:32px;border-bottom:1px solid #f0f3f7}.row:hover{background:#f4f8ff}
  .label{display:flex;align-items:center;min-width:0;padding-left:calc(var(--depth) * 13px);gap:5px}
  .toggle{width:19px;flex:none;padding:0;border:0;background:none;color:#3d628e;font-size:15px}.toggle:disabled{cursor:default}
  .name{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-size:13px}.parent .name{font-weight:650}
  .lane{margin-left:auto;font-size:10px;white-space:nowrap;color:var(--muted)}
  .track{position:relative;height:20px;background:repeating-linear-gradient(to right,var(--track) 0,var(--track) calc(25% - 1px),var(--line) calc(25% - 1px),var(--line) 25%);border-radius:4px;overflow:hidden}
  .bar{position:absolute;top:4px;height:12px;min-width:2px;background:#4e7ac2;border:0;border-radius:3px;padding:0}
  .measurement .bar{background:#234e88}.marker .bar{width:3px;border-radius:0;cursor:default}
  .duration{text-align:right;white-space:nowrap}.note{padding:0 15px 12px;font-size:12px}
  :focus-visible{outline:2px solid #184898;outline-offset:2px}
  .summary{margin:20px 0;padding:16px;background:white;border:1px solid var(--line);border-radius:16px;overflow:auto}
  h2{margin:0 0 10px;font-size:21px}
  .controls{display:flex;flex-wrap:wrap;gap:12px;margin:12px 0}.controls label{display:grid;gap:4px;font-size:12px;color:var(--muted)}
  .controls [hidden]{display:none}.controls select{max-width:min(100%,76vw)}
  .controls #show-backend{align-self:end}
  select{font:inherit;max-width:100%;padding:5px;color:var(--ink)}table{border-collapse:collapse;width:100%;font-size:13px}
  td,th{border-bottom:1px solid var(--line);padding:7px 9px;text-align:left;font-variant-numeric:tabular-nums}
  .cell{display:grid;gap:3px;padding:8px;border-radius:4px;min-width:94px}.cell small{color:var(--muted)}
  #pipeline .tools{padding:0 0 12px}#pipeline summary{cursor:pointer;font-weight:650;padding:9px 0}
  #pipeline td:first-child{max-width:320px;overflow-wrap:anywhere}#pipeline td small{display:block;color:var(--muted);font-size:11px}
  #pipeline .track{min-width:110px}#pipeline td:nth-child(2){width:37%}
  #pipeline td details{padding-left:1em}#pipeline td>details{padding-left:0}
  #pipeline .bar{min-width:3px}.pipe-slurm{background:#8d631e}.pipe-compute{background:#137f82}.pipe-provider{background:#7951a6}
  .fun{min-width:0;padding:5px 0}.fun .name{display:block;white-space:normal;overflow-wrap:anywhere}
  .fun small{display:block;font-size:11px;color:var(--muted);margin-top:2px}
  .fun small.qdmi-arguments{color:#62666d;overflow-wrap:anywhere}
  .parent .label{cursor:pointer}.resource-table th:first-child{width:24%}.resource-table td:nth-child(2){width:55%!important}
  #coverage:empty{display:none}#coverage{font-size:12px;margin-bottom:10px}
  .summary>summary{cursor:pointer;font-weight:650}
</style>
<main>
  <header><div><h1 id="title"></h1><p id="context"></p></div><div class="report-controls">
    <div id="devices" role="group" aria-label="Device" hidden></div><div id="status" class="status"></div>
  </div></header>
  <section class="summary" id="scaling" hidden>
    <h2>Batch size × circuit depth</h2>
    <div class="controls"><label>Stage<select id="scale-stage"></select></label><label>Metric<select id="scale-metric"></select></label></div>
    <table id="matrix"></table><p id="matrix-note"></p>
  </section>
  <div id="single">
  <section id="pipeline" class="summary" hidden>
    <div class="tools"><h2>Slurm resources</h2><strong id="pipeline-elapsed"></strong></div>
    <p id="pipeline-axis"></p><div id="pipeline-jobs"></div>
  </section>
  <h2>Experiment timeline</h2>
  <p id="coverage"></p>
  <div class="controls"><label>Show calls for<select id="waterfall-batch"></select></label>
    <button id="show-backend" class="reset" type="button" hidden>Backend timings</button>
    <label id="backend-job-label" hidden>Provider task<select id="backend-job"></select></label>
    <a href="#size-panel" id="show-size-panel">Compare batch sizes</a></div>
  <p id="backend-note" hidden>Provider timestamps are aligned to the client’s UTC anchor. Points mark reported events. Bars connect named endpoints and can overlap client HTTPS requests. <span id="backend-coverage"></span></p>
  <section class="panel" aria-label="Interactive timing timeline">
    <div class="tools">
      <div class="legend"><span><i class="dot"></i>Python API</span><span><i class="dot native"></i>QDMI driver</span><span id="client-legend"></span><span id="service-legend" hidden><i class="dot service"></i>Provider measurements</span></div>
      <span id="range"></span><button class="reset" id="reset" type="button">Reset zoom</button>
    </div>
    <div class="scroll"><div class="grid">
      <div class="axis"><span>Call / event</span><span class="duration">Start</span><div id="ticks"></div><span class="duration">Duration</span><span class="duration">Unattributed</span></div>
      <div id="rows"></div>
    </div></div>
    <p class="note" id="note">Expand a Python call to follow it into the driver. Unattributed time is the part of its duration outside measured children on the calling thread. It can include waiting and tracing overhead. Async rows use the worker’s clock on the same host and can extend past the Python return. Click a bar to zoom.</p>
  </section>
  <details class="summary">
    <summary id="totals-heading">Time by function or code region</summary>
    <section id="cards" aria-label="Timing summary"></section>
    <p id="pipeline-results"></p>
    <div class="controls"><label>Scope<select id="scope"></select></label><label>Function or region<select id="stage"></select></label></div>
    <table id="totals"></table><p>Summed time adds all calls to a function. Active time counts overlapping intervals for that function once. Both include time in nested calls.</p>
  </details>
  </div>
  <details class="summary" id="size-panel">
    <summary>Compare batches by circuit count</summary>
    <div class="controls"><label>Measurement<select id="size-stage"></select></label>
      <label>Time per batch<select id="size-time"></select></label></div>
    <table id="size-table"></table>
    <p>One observation per batch. The first get_counts() can include shared work for the whole batch.
    Archiving begins after all histograms are in memory and includes verification, logical readout decoding, file writes and measurement logging. Function totals use completed batches.
    HTTP transport counts calls to AWS CurlHttpClient::MakeRequest or IQM cpr::Session::Get/Post. Each library includes its own request handling in that time.
    Summed time adds calls within a batch. Active time counts overlaps once.</p>
  </details>
</main>
<script id="data" type="application/json">__TRACE_DATA__</script>
<script>
  const data = JSON.parse(document.getElementById('data').textContent);
  const element = (id) => document.getElementById(id);
  const make = (tag, cls, text) => {
    const node = document.createElement(tag);
    node.className = cls;
    node.textContent = text ?? '';
    return node;
  };
  const format = (ms) => {
    const abs = Math.abs(ms);
    if (abs >= 60000) return `${(ms / 60000).toFixed(2)} min`;
    if (abs >= 1000) return `${(ms / 1000).toFixed(3)} s`;
    if (abs > 0 && abs < .001) return `${(ms * 1e6).toFixed(0)} ns`;
    if (abs > 0 && abs < 1) return `${(ms * 1000).toFixed(1)} µs`;
    return `${ms.toFixed(2)} ms`;
  };
  function options(id, items) {
    element(id).replaceChildren(...items.map(([value, label]) => new Option(label, value)));
  }
  function tableRow(table, values, heading = false) {
    const row = table.insertRow();
    for (const value of values) row.append(make(heading ? 'th' : 'td', '', value));
    return row;
  }
  const orderedStages = (keys) => [...new Set(keys)].sort();
  function compareBatchSizes(runs) {
    const boundaries = [
      ['in_memory_ms','Submission start → all histograms in memory'],
      ['first_in_memory_ms','Submission start → first histogram in memory'],
      ['retrieval_ms','Batch histogram retrieval'],
      ['archive_ms','All histograms in memory → verified and archived'],
      ['id_ms','Submission start → provider ID in memory'],
      ['collection_ms','Submission start → validated and saved counts'],
    ].filter(([key]) => runs.some(run => run.batches.some(batch => batch[key] != null)));
    const groups = runs.flatMap(run => {
      const bySize = new Map();
      for (const batch of run.batches) {
        if (!bySize.has(batch.size)) bySize.set(batch.size, []);
        bySize.get(batch.size).push(batch);
      }
      return [...bySize].sort(([a],[b]) => a-b).map(([size,batches]) => ({run,size,batches}));
    });
    const stages = orderedStages(groups.flatMap(g => g.batches.flatMap(b => Object.keys(b.stages))));
    element('size-panel').open = runs.some(run => run.workload.batch_schedule);
    options('size-stage', [...boundaries, ...stages.map(key => [key,key])]);
    options('size-time', [['1','Summed'],['2','Active']]);
    function draw() {
      const stage = element('size-stage').value;
      const metric = element('size-time');
      metric.disabled = boundaries.some(([key]) => key === stage);
      const table = element('size-table');
      table.replaceChildren();
      tableRow(table,['Device / run','Circuits per batch','Measured / started','Median','Min – max','Total measured'],true);
      for (const {run,size,batches} of groups) {
        const values = batches.filter(b => metric.disabled || b.collection_ms != null)
          .map(b => metric.disabled ? b[stage] : b.stages[stage]?.[metric.value])
          .filter(v => v != null).sort((a,b) => a-b);
        const n = values.length;
        tableRow(table,[run.device+' · '+run.title,size,n+' / '+batches.length,
          n ? format((values[(n-1)>>1]+values[n>>1])/2) : '—',
          n ? format(values[0])+' – '+format(values[n-1]) : '—',
          n ? format(values.reduce((a,b) => a+b,0)) : '—']);
      }
    }
    element('size-stage').onchange = draw;
    element('size-time').onchange = draw;
    draw();
  }
  let lastWaterfallScope;
  function showPipeline(report) {
    const p=report.pipeline;
    if (!p) return;
    element('pipeline').hidden=false;
    element('pipeline-elapsed').textContent=p.duration_ms==null?'Partial run':format(p.duration_ms)+' end to end';
    element('pipeline-axis').textContent='Time from '+p.origin_utc+'. Controller timestamps have one-second precision. Node clocks use UTC for cross-host alignment.';
    const jobs=element('pipeline-jobs'), phases={prepare:'Preparation',measure:'Measurement',propagate:'Propagation'};
    const resources=[];
    for (const j of p.jobs) {
      for (const r of j.rows) {
        if (['Slurm','Login'].includes(r.lane) || r.payload || ['Batch script','Batch setup'].includes(r.name))
          resources.push({...r,job:j});
      }
    }
    resources.sort((a,b)=>a.start-b.start);
    const right=p.jobs.reduce((max,j)=>j.rows.reduce((v,r)=>Math.max(v,r.end),max),0)||1;
    const overview=make('table','resource-table');
    tableRow(overview,['Job / compute node','Dependency and queue (amber) · batch script (teal)','Batch wall time'],true);
    for (const j of p.jobs) {
      const row=tableRow(overview,[phases[j.stage]||j.stage,'','—']);
      row.cells[0].append(make('small','',[j.id,...j.nodes].join(' · ')));
      const track=make('div','track');
      const batch=j.rows.filter(r=>r.name==='Batch script');
      const events=j.rows.filter(r=>['Submitted → eligible','Eligible queue','Batch script'].includes(r.name));
      for(const r of events) {
        const bar=make('span','bar '+(r.name==='Batch script'?'pipe-compute':'pipe-slurm'));
        bar.style.left='min(calc(100% - 2px),'+100*r.start/right+'%)';
        bar.style.width=100*(r.end-r.start)/right+'%';
        bar.title=r.name+' · '+format(r.start)+' → '+format(r.end);track.append(bar);
      }
      row.cells[1].append(track);
      if(batch.length) row.cells[2].textContent=format(batch.reduce((n,r)=>n+r.elapsed_ms,0));
    }
    jobs.append(overview);
    const details=make('details',''), table=make('table','');
    details.append(make('summary','','Slurm events in start order'));
    tableRow(table,['Start','Event','Job / node','Duration'],true);
    for (const r of resources) {
      const row=tableRow(table,[format(r.start),r.name,[r.job.id,...r.job.nodes].join(' · '),format(r.elapsed_ms)]);
      if(r.detail) row.cells[1].append(make('small','',r.detail));
    }
    details.append(table);
    for(const j of p.jobs) if(j.accounting?.length) {
      const raw=make('table',''), cols=Object.keys(j.accounting[0]);
      details.append(make('h3','','Slurm accounting · '+j.id),raw);tableRow(raw,cols,true);
      for(const r of j.accounting) tableRow(raw,cols.map(k=>r[k]));
    }
    details.append(make('p','','The batch setup interval includes the scontrol allocation query. Its individual duration was not recorded.'));
    if(p.accounting_error) details.append(make('p','','Slurm accounting unavailable: '+p.accounting_error));
    jobs.append(details);
  }

  function experimentTimeline(report) {
    const p=report.pipeline;
    if(!p) return report.tree;
    const entries=[], rows=p.jobs.flatMap(j=>j.rows), notes=[];
    const copy=(s,offset)=>({...s,start:s.start+offset,end:s.end+offset,
      children:s.children.map(c=>copy(c,offset))});
    function phase(s,stage) {
      if(stage==='compile' && s.name.endsWith(' · warm-up')) return 'Compiler warm-up';
      if(stage==='compile' && s.name==='validate_prepared()') return 'Study validation';
      if(stage==='compile') return s.name==='live_target()'?'QPU discovery':(s.name==='compile_program()'||s.name.startsWith('ProcessPoolExecutor.submit()'))?'Compilation':s.name.startsWith('serialize')?'Serialization':'Circuit preparation';
      if(stage==='preflight') return 'Preflight queries';
      if(s.lane==='Service') return 'Backend timings';
      if(s.name==='device.submit_job()' || s.name==='job.id') return 'Submission';
      if(s.name==='job.wait()' || s.name==='job.check()' || s.name==='time.sleep()') return 'Wait and status';
      if(s.name==='job.get_program()' || s.name==='job.get_counts()') return 'Result retrieval';
      if(s.name.includes('_free()') || s.name==='del job') return 'Cleanup';
      return 'Measurement session';
    }
    function addTree(tree,offset,stage,file,arm) {
      for(const item of tree.children) {
        const s=copy(item,offset);
        s.phase=phase(s,stage);s.file=file;s.arm=arm;s.measure=stage==='measure';entries.push(s);
      }
    }
    function asRow(r,lane,phase,file) {
      return {...r,lane,phase,file,children:[],uncovered_ms:null};
    }
    const traces=p.traces||[];
    for(const trace of traces) {
      const tree=trace.phase==='measure'?report.tree:trace.tree;
      if(tree) addTree(tree,trace.offset_ms,trace.phase,trace.file,trace.arm);
      if(!trace.native && trace.arm!=='shared') notes.push(trace.phase+' · '+trace.arm+' has no native trace');
    }
    if (!traces.some(t=>t.phase==='compile')) {
      const calls=rows.filter(r=>r.lane==='Compiler');
      const discovery=calls.find(r=>r.name==='live_target()');
      for(const c of calls) {
        const parent=discovery && c!==discovery && c.detail===discovery.detail && c.start>=discovery.start && c.end<=discovery.end;
        if(parent) continue;
        const s=asRow(c,'Python',phase(c,'compile'),'prepare_paired.py');
        if(c===discovery) s.children=c.calls?c.calls.map(ch=>copy(ch,c.start)):calls
          .filter(k=>k!==c && k.detail===c.detail && k.start>=c.start && k.end<=c.end)
          .map(k=>asRow(k,'Python',s.phase,s.file));
        entries.push(s);
      }
      if(discovery && !discovery.calls) notes.push('Compilation contains Python timings only in this export');
      if(!calls.length) {
        const payload=rows.find(r=>r.name==='compile' && r.lane==='Compute');
        if(payload) entries.push(asRow(payload,'Compute','Circuit preparation','prepare.sbatch'));
        notes.push('Compiler call trace unavailable');
      }
    }
    if(!traces.some(t=>t.phase==='preflight')) {
      const selected=rows.find(r=>r.name==='preflight-'+report.title);
      if(selected) {
        entries.push(asRow(selected,'Compute','Preflight queries','prepare.sbatch'));
        notes.push('Preflight contains only the batch-script interval in this export');
      }
    }
    if(!traces.some(t=>t.phase==='measure')) {
      const end=rows.find(r=>r.name==='Measurement sbatch → last job.get_counts() return');
      const last=report.tree.children.filter(s=>s.name==='job.get_counts()').at(-1);
      const marker=report.tree.children.find(s=>s.lane==='Service' && rows.some(r=>r.lane==='Provider' && r.name===s.name));
      const offset=marker?rows.find(r=>r.lane==='Provider' && r.name===marker.name).start-marker.start:
        end && last?end.end-last.end:null;
      if(offset!=null) addTree(report.tree,offset,'measure','run_precompiled.py',report.title);
      else notes.push('Measurement has no common clock anchor in this export; select Measurement calls to inspect it');
    }
    for(const r of rows) {
      if(r.name==='Counts saved') entries.push(asRow(r,'Compute','Result retrieval','run_precompiled.py'));
      if(r.lane==='MPI rank 0' || r.lane==='Walker') entries.push(asRow(r,r.lane,'Classical propagation',r.detail));
    }
    if(notes.length) element('coverage').textContent=[...new Set(notes)].join('. ')+'.';
    return {name:'Experiment',start:0,end:p.jobs.reduce((m,j)=>j.rows.reduce((n,r)=>Math.max(n,r.end),m),0),
      children:entries.sort((a,b)=>a.start-b.start),lane:'Run'};
  }
  function timeline(report) {
  const root = experimentTimeline(report);
  const molecule = ({'H2':'H₂','H3+':'H₃⁺'}[report.workload.molecule]??report.workload.molecule??'H₂');
  element('title').textContent = report.pipeline?molecule+' experiment · '+({'emerald':'Braket Emerald','eqe':'Euro-Q-Exa EQE1','sv1':'Braket SV1'}[report.title]??report.device):report.title;
  element('context').textContent = [report.device, report.host, report.job && `Slurm ${report.job}`].filter(Boolean).join(' · ');
  element('status').textContent = report.status;
  if (report.synthetic) element('context').textContent += ' · Illustrative client trace with synthetic durations';
  if (report.scenario) element('context').textContent += '. '+report.scenario;
  showPipeline(report);
  if(report.pipeline) {
    element('totals-heading').textContent='Measurement timings and run summary';
    const e=report.pipeline.energies;
    if(e?.final_quantum_energy!=null) element('pipeline-results').textContent='Shadow-assisted energy '+e.final_quantum_energy+' Ha · classical energy '+e.final_classical_energy+' Ha';
  }
  element('show-size-panel').onclick = () => { element('size-panel').open=true; };
  for (const [label, ms] of [[report.stage==='compile'?'Paired preparation window':'Recorded run', report.recorded_ms], ...report.cards]) {
    const card = make('div', 'card');
    card.append(make('span', '', label), make('strong', '', format(ms)));
    element('cards').append(card);
  }
  if (!report.native) element('note').textContent += ' This run has no C++ trace.';
  if (!report.python_calls) element('note').textContent += report.workload.timing_baseline?' Individual Python call timers are disabled for the baseline.':' This trace has no individual Python call timers.';
  if (report.service) {
    element('service-legend').hidden = false;
    element('note').textContent += ' Provider events use their own wall clocks, aligned to the client UTC anchor. Clock synchronization limits comparisons across hosts.';
    if (report.client_clock_anchor_change_ns != null) element('note').textContent += ' Client UTC–monotonic offset change: '+(report.client_clock_anchor_change_ns/1e6).toFixed(3)+' ms.';
  }
  if (report.unaligned) element('note').textContent += ' '+report.unaligned+' provider timestamps could not be aligned. See native.jsonl.';

  const expanded = new Set();
  let view, focus;
  const visibleCount=new WeakMap();
  function openPath(node, target) {
    if (node.name===target) return node;
    for (const [i,child] of node.children.entries()) {
      const match=openPath(child,target);
      if (match) {
        expanded.add(node);
        if (i >= (visibleCount.get(node)??100)) visibleCount.set(node,i+1);
        return match;
      }
    }
  }
  function expandCall(span) {
    expanded.add(span);
    if (span.name==='live_target()') {
      if (!openPath(span,'curl_easy_perform()')) openPath(span,'cpr::Session::Get()');
    }
  }
  function layer(span) {
    if (['Compute','MPI rank 0','Walker'].includes(span.lane)) return ['worker',span.lane];
    if (span.lane === 'Python') return ['python','Python'];
    if (span.lane === 'Service') return ['service','Backend'];
    if (span.region) return ['region','Code region'];
    if (span.name === 'Aws::Http::CurlHttpClient::MakeRequest()') return ['http','AWS HTTP transport'];
    if (span.name === 'curl_easy_perform()') return ['http','libcurl transfer'];
    if (span.name.startsWith('Aws::')) return ['sdk','AWS SDK'];
    if (span.name.startsWith('cpr::Session::')) return ['sdk','CPR transport'];
    if (span.name === 'perform_attempt()') return ['http','HTTPS attempt'];
    if (span.name.startsWith('iqm::http::')) return ['http','IQM HTTP'];
    return ['native','QDMI'];
  }
  const clientLayers = new Map();
  function visit(span) {
    const [kind,label]=layer(span);
    if (kind==='sdk' || kind==='http' || kind==='region') clientLayers.set(label,kind);
    span.windowStart=span.start;
    span.windowEnd=span.end;
    for (const child of span.children) {
      visit(child);
      span.windowStart=Math.min(span.windowStart,child.windowStart);
      span.windowEnd=Math.max(span.windowEnd,child.windowEnd);
    }
  }
  visit(root);
  for (const [label,kind] of clientLayers) {
    const item=make('span','');
    item.append(make('i', 'dot '+kind), document.createTextNode(label+' '));
    element('client-legend').append(item);
  }
  function render() {
    const left = focus.windowStart;
    const right = focus.windowEnd;
    const scale = right - left || 1;
    const percent = (time) => `${100 * (time - left) / scale}%`;
    element('range').textContent = `${focus.name} · ${format(right - left)}${right>focus.end||left<focus.start?' window including linked work':''}`;
    element('reset').disabled = focus === view;
    element('ticks').replaceChildren(...Array.from({length: 5}, (_, index) =>
      make('span', '', format(left + (right - left) * index / 4))));
    const rows = document.createDocumentFragment();
    function add(span, depth) {
      if (span.end < left || span.start > right) return;
      const instant = span.start === span.end;
      const [kind, layerName] = layer(span);
      const row = make('div', `row ${kind}${span.children.length ? ' parent' : ''}${instant ? ' marker' : ''}`);
      const label = make('div', 'label');
      label.style.setProperty('--depth', Math.min(depth, 10));
      const toggle = make('button', 'toggle', span.children.length ? (expanded.has(span) ? '▾' : '▸') : '');
      toggle.type = 'button';
      toggle.disabled = !span.children.length;
      toggle.setAttribute('aria-label', `${expanded.has(span) ? 'Collapse' : 'Expand'} ${span.name}`);
      toggle.setAttribute('aria-expanded', expanded.has(span));
      toggle.onclick = () => {
        if (expanded.has(span)) expanded.delete(span); else expandCall(span);
        render();
      };
      const circuit = span.lane === 'Python' && span.program_index != null ? ` · circuit ${span.program_index+1}` : '';
      const fun=make('span','fun'), name=make('span','name',span.name+circuit);
      fun.append(name);
      if(span.argument_context) fun.append(make('small','qdmi-arguments',span.argument_context));
      else if (/_QDMI_device_(session_query_\w+_property|job_query_property|job_get_results|(?:session|job)_set_parameter)\(\)$/.test(span.name))
        fun.append(make('small','qdmi-arguments','Argument selector not recorded'));
      if(span.lane==='Service' && span.detail) fun.append(make('small','qdmi-arguments',span.detail));
      else if(span.phase) fun.append(make('small','',[span.phase,span.file,span.arm,span.batch!=null?'batch '+(span.batch+1):'',span.detail?.startsWith('Corpus circuit ')?span.detail:''].filter(Boolean).join(' · ')));
      label.append(toggle,fun,make('span','lane',(span.async?'async · ':'')+layerName));
      if(span.children.length) label.onclick=e=>{if(e.target!==toggle) toggle.click();};
      const track = make('div', 'track');
      const bar = make(instant ? 'span' : 'button', 'bar');
      const barStart=percent(Math.max(span.start, left));
      bar.style.left = instant ? 'min(calc(100% - 3px), '+barStart+')' : barStart;
      if (!instant) {
        bar.style.width = `${100 * (Math.min(span.end, right) - Math.max(span.start, left)) / scale}%`;
        bar.type = 'button';
        bar.setAttribute('aria-label', `Zoom to ${span.name}`);
        bar.onclick = () => { focus = span; expandCall(span); render(); };
      }
      row.title = [span.name, span.lane, `${format(span.start)} → ${format(span.end)}`, span.detail].filter(Boolean).join('\n');
      track.append(bar);
      row.append(label, make('span','duration',format(span.start)), track, make('span', 'duration', instant ? 'event' : format(span.end - span.start)),
                 make('span', 'duration', span.uncovered_ms == null ? '—' : format(span.uncovered_ms)));
      rows.append(row);
      if (expanded.has(span)) addChildren(span, depth+1);
    }
    function addChildren(parent,depth) {
      const count=visibleCount.get(parent)??100;
      for(const child of parent.children.slice(0,count)) add(child,depth);
      if(parent.children.length>count) {
        const next=make('button','extra','Show next '+Math.min(100,parent.children.length-count)+' calls · '+(parent.children.length-count)+' remaining');
        next.onclick=()=>{visibleCount.set(parent,count+100);render();};rows.append(next);
      }
    }
    if(focus===view) addChildren(view,0); else add(focus,0);
    if (!rows.childNodes.length) rows.append(make('p', 'note', 'This trace contains no timed function calls.'));
    element('rows').replaceChildren(rows);
  }
  const scope = element('waterfall-batch');
  const backendRows=root.children.filter(s=>s.lane==='Service');
  const phases=[...new Set(root.children.filter(s=>s.lane!=='Service').map(s=>s.phase).filter(Boolean))];
  options('waterfall-batch', [['run',report.pipeline?'Entire experiment':'Whole run'], ...(backendRows.length?[['backend','Backend timings']]:[]), ...phases.map(p=>['phase/'+p,p]), ...(report.pipeline?[['measure','Measurement calls']]:[]), ...report.batches.map((batch,i) =>
    [String(i), `Batch ${i+1} · ${batch.size} circuit${batch.size===1?'':'s'}`])]);
  const backendButton=element('show-backend'), backendJob=element('backend-job');
  backendButton.hidden=!backendRows.length;
  backendButton.onclick=()=>{scope.value='backend';selectWaterfall();};
  const batchIds=new Set(backendRows.map(s=>s.batch));
  options('backend-job',[['all','All recorded tasks'], ...report.batches.flatMap((b,i)=>
    batchIds.has(i)?[[String(i),`Batch ${i+1} · ${b.job_id??'ID unavailable'}`]]:[])]);
  backendJob.onchange=selectWaterfall;
  scope.value = Array.from(scope.options).some(o => o.value===lastWaterfallScope)
    ? lastWaterfallScope : 'run';
  function selectWaterfall() {
    lastWaterfallScope = scope.value;
    const measured=root.children.filter(s=>s.measure);
    const measurement=measured.length?measured:report.tree.children;
    if(report.pipeline && !measured.length && scope.value!=='run') visit(report.tree);
    let selected=root.children;
    const backendMode=scope.value==='backend';
    element('backend-job-label').hidden=!backendMode;
    element('backend-note').hidden=!backendMode;
    if(backendMode) {
      selected=backendJob.value==='all'?backendRows:backendRows.filter(s=>s.batch===Number(backendJob.value));
      if(!report.synthetic && report.workload.execution_device?.startsWith('amazon.braket.')) {
        const n=backendJob.value==='all'?report.batches.filter(b=>b.job_id).length:1;
        const covered=source=>new Set(selected.filter(s=>s.batch!=null && s.name.startsWith(source+' · ')).map(s=>s.batch)).size;
        element('backend-coverage').textContent=`CloudTrail covers ${covered('CloudTrail')}/${n} tasks. EventBridge covers ${covered('EventBridge')}/${n}. Both record events at 1 s resolution.`+
          (report.workload.execution_device==='amazon.braket.sv1'?'':' QPU execution time requires a separate hardware measurement.');
      }
    }
    else if(scope.value.startsWith('phase/')) selected=root.children.filter(s=>s.phase===scope.value.slice(6));
    else if(scope.value==='measure') selected=measurement;
    else if(scope.value!=='run') selected=measurement.filter(s=>s.batch===Number(scope.value));
    view = root;
    if (scope.value!=='run') {
      const batch = report.batches[Number(scope.value)];
      view = {children:selected,name:[scope.selectedOptions[0].text,backendMode?backendJob.selectedOptions[0].text:batch?.job_id].filter(Boolean).join(' · '), windowStart:selected.length ? selected[0].windowStart : 0, windowEnd:selected.length ? selected[0].windowEnd : 0};
      for (const s of selected) {
        view.windowStart=Math.min(view.windowStart,s.windowStart);
        view.windowEnd=Math.max(view.windowEnd,s.windowEnd);
      }
      view.end=view.windowEnd;
    }
    focus=view;
    if (scope.value==='phase/QPU discovery') selected.filter(s=>s.name==='live_target()').forEach(expandCall);
    const submit=scope.value==='run' && report.pipeline?null:selected.find(s => s.name==='device.submit_job()');
    if (submit) {
      expanded.add(submit);
      const dispatch=submit.children.find(s => s.name.endsWith('_QDMI_device_job_submit()'));
      if (dispatch) {
        expanded.add(dispatch);
        const create=openPath(dispatch,'Aws::Braket::BraketClient::CreateQuantumTask()');
        if (create) openPath(create,'curl_easy_perform()');
        else openPath(dispatch,'cpr::Session::Post()');
      }
    }
    render();
  }
  element('reset').onclick = () => { focus = view; render(); };
  scope.onchange=selectWaterfall;
  selectWaterfall();
  options('scope', [['run','Whole run'], ...report.batches.map((batch,i) =>
    [i, `Batch ${i+1} · ${batch.size} circuits`])]);
  function showTotals() {
    const batch = report.batches[element('scope').value];
    const stages = batch ? batch.stages : report.stages;
    const stage = element('stage').value;
    const table = element('totals');
    table.replaceChildren();
    tableRow(table,['Function, region or circuit','Calls','Summed time','Active time','Mean per call'],true);
    function show(name,[n,sum,active]) {
      tableRow(table,[name,n,format(sum),format(active),format(sum/n)]);
    }
    if (!stage) for (const key of orderedStages(Object.keys(stages))) show(key,stages[key]);
    else if (stages[stage]) {
      show(stage,stages[stage]);
      const circuits=batch?.circuits[stage];
      if (circuits) tableRow(table,[`Tagged circuits: ${Object.keys(circuits).length} / ${batch.size}`,'','','','']);
      if (batch) for (const [i, stats] of Object.entries(circuits ?? {})) {
        const input = batch.inputs[i];
        const detail = input ? ` · corpus #${input.corpus_index} · depth ${input.depth} · ${input.gates} gates · ${input.cz} CZ · ${input.input_bytes} B` : '';
        show(`Circuit ${Number(i)+1}${detail}`, stats);
      }
    }
  }
  function changeScope() {
    const selected = element('stage').value;
    const stages = report.batches[element('scope').value]?.stages ?? report.stages;
    options('stage', [['','All functions'], ...orderedStages(Object.keys(stages)).map(key=>[key,key])]);
    if (Object.hasOwn(stages, selected)) element('stage').value = selected;
    showTotals();
  }
  element('scope').onchange = changeScope;
  element('stage').onchange = showTotals;
  if (report.batches.length===1) element('scope').value='0';
  changeScope();
  }

  function scaling(runs) {
    element('single').hidden = true;
    element('scaling').hidden = false;
    element('title').textContent = 'QDMI scaling study';
    const completed = runs.filter(run => run.complete);
    element('context').textContent = `${completed.length} of ${runs.length} runs saved counts. Each cell summarizes independent runs.`;
    element('status').textContent = runs.every(r=>r.synthetic) ? 'Dummy data' : 'Run comparison';
    const keys = orderedStages(completed.flatMap(run => Object.keys(run.stages)));
    const parsers = ['C++ · nativeProgram()', 'C++ · nlohmann::json::parse()'];
    const choices = keys.map(key=>[key,key]);
    if (parsers.every(key=>keys.includes(key))) choices.push(['both-parsers', 'nativeProgram() / nlohmann::json::parse()']);
    options('scale-stage', choices);
    const loop = 'Interval · Measurement loop and output';
    if (keys.includes(loop)) element('scale-stage').value=loop;
    options('scale-metric',[['sum','Summed time / run'],['active','Active time / run'],['per','Summed time / input circuit'],['mean','Mean time / observed call'],['gates','Summed time / 100 native gates'],['bytes','Summed time / KiB of circuit input'],['calls','Calls / run'],['rate','Completed circuits / second (measurement loop)']]);
    const median = ordered => (ordered[(ordered.length-1)>>1] + ordered[ordered.length>>1])/2;
    function draw() {
      const metric = element('scale-metric').value;
      if (metric==='rate') element('scale-stage').value=loop;
      element('scale-stage').disabled=metric==='rate';
      const stage = element('scale-stage').value;
      const table = element('matrix'); table.replaceChildren();
      const batchColumn = w => w.batch_schedule ?? (Number.isInteger(w.batch_size) ? `Batch ${w.batch_size}` : null);
      const columns = [...new Set(runs.map(r=>batchColumn(r.workload)).filter(Boolean))]
        .sort((a,b)=>a.localeCompare(b, undefined, {numeric:true}));
      tableRow(table,['Device / workload','Native depth',...columns],true);
      const groups = new Map();
      for (const run of runs) {
        const w = run.workload;
        const column = batchColumn(w);
        if (column === null) continue;
        const depth = w.depth_range?.join('–') ?? (w.native_depth_mean == null ? 'Unrecorded' : `Mixed · mean ${w.native_depth_mean.toFixed(1)}`);
        const group = JSON.stringify([w.execution_device??run.device,w.compilation_target,run.synthetic,w.native_trace??run.native,Boolean(w.timing_baseline),w.polling_policy,w.poll_interval_seconds,w.manifest_sha256,w.provider_revision,w.aws_sdk_trace_build,w.shots,w.shadows,w.depth_range,w.native_depth_mean]);
        if (!groups.has(group)) groups.set(group,{device:run.device, depth, workload:w, dummy:run.synthetic, native:run.native, cells:new Map()});
        const cells=groups.get(group).cells;
        if (!cells.has(column)) cells.set(column,[]);
        cells.get(column).push(run);
      }
      const bars=[];
      const ordered=[...groups.values()].sort((a,b)=>a.device.localeCompare(b.device)||(a.workload.native_depth_mean??0)-(b.workload.native_depth_mean??0));
      for (const {device,depth,workload:w,dummy,native,cells} of ordered) {
        const row=tableRow(table,[`${device}${dummy?' (dummy)':''} · ${w.shadows} circuits × ${w.shots} shots`,depth]);
        row.title=[w.compilation_target,w.manifest_sha256,w.provider_revision,w.aws_sdk_trace_build,native?'Native trace on':'No native trace'].filter(Boolean).join('\n');
        for (const size of columns) {
          const cell=row.insertCell(), group=cells.get(size)??[], values=[];
          for (const run of group) {
            const key=stage==='both-parsers' ? parsers.find(key=>Object.hasOwn(run.stages,key)) : stage;
            const stats=run.stages[key];
            if (!run.complete || !stats) continue;
            if ((parsers.includes(key) || key==='Python · job.get_counts()' || key==='Python · job.get_program()')
                && run.indexed_counts[key]!==w.shadows) continue;
            const [n,sum,active]=stats;
            const value={sum,active,per:sum/w.shadows,mean:sum/n,gates:100*sum/w.native_gates,
                         bytes:1024*sum/w.input_bytes,calls:n,rate:active>0 ? 1000*w.shadows/active : NaN}[metric];
            if (Number.isFinite(value)) values.push(value);
          }
          if (!values.length) {cell.textContent=group.length?'Unobserved':'—'; continue;}
          values.sort((a,b)=>a-b);
          const value=median(values), fmt=v=>metric==='rate'?v.toFixed(2)+' /s':metric==='calls'?String(v):format(v);
          const mark=make('div','cell'); mark.append(make('strong','',fmt(value)),make('small','',`n = ${values.length} / ${group.length}`));
          mark.title=`Run range ${fmt(values[0])} – ${fmt(values.at(-1))}\n${group.map(run=>run.title).join('\n')}`;
          cell.append(mark); bars.push([mark,value]);
        }
      }
      const max=bars.reduce((m,[,v])=>Math.max(m,v),0);
      for (const [mark,v] of bars) mark.style.background=`rgba(47,144,150,${.07+(max ? .34*v/max : 0)})`;
      element('matrix-note').textContent='Cell values are medians across runs. Hover for the range. n counts completed runs with this stage out of all runs in the cell. Input parsing and Python program/count retrieval require a recorded call for every circuit.';
    }
    element('scale-stage').onchange=draw; element('scale-metric').onchange=draw; draw();
  }
  compareBatchSizes(data.timelines ?? (Array.isArray(data) ? data : [data]));
  if (data.timelines) {
    const panel = element('single').cloneNode(true);
    const devices = element('devices');
    const labels = {'amazon.braket.iqm.emerald':'AWS Emerald', 'amazon.braket.sv1':'AWS SV1', 'iqm.default':'EQE1'};
    for (const run of data.timelines) {
      const label = labels[run.workload.execution_device] ?? run.device;
      const sameDevice = data.timelines.every(r=>r.workload.execution_device===run.workload.execution_device);
      const button = make('button', '', sameDevice?label+' · '+run.title:label);
      button.type = 'button';
      button.onclick = () => {
        if (button.getAttribute('aria-pressed') === 'true') return;
        for (const option of devices.children) option.setAttribute('aria-pressed', option === button);
        element('single').replaceWith(panel.cloneNode(true));
        timeline(run);
      };
      devices.append(button);
    }
    devices.hidden = false;
    devices.firstElementChild.click();
  } else if (Array.isArray(data)) scaling(data);
  else timeline(data);
</script>
</html>
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", nargs="+", type=Path, help="One run for a timeline, or several runs for a scaling matrix")
    parser.add_argument("-o", "--output", type=Path, help="HTML destination, default RUN/timings.html")
    parser.add_argument("--submit-log", type=Path, help="Optional sbatch submit/ack TSV from a copied run")
    parser.add_argument("--provider-spans", type=Path, help="Optional nested UTC spans, default RUN/provider-spans.json if present")
    parser.add_argument("--braket-timestamps", type=Path, help="Braket task timestamp export (.md or .tsv), matched by task ARN")
    parser.add_argument("--compare-with", type=Path, metavar="RUN", help="Embed a second run and switch between the two timelines")
    args = parser.parse_args()
    try:
        multi = len(args.run) > 1
        if multi and (args.submit_log or args.provider_spans or args.braket_timestamps or not args.output):
            parser.error("for several runs use -o OUTPUT and put optional traces in each run's own directory")
        if args.compare_with and multi:
            parser.error("--compare-with takes one primary run and one comparison run")
        paths = args.run + ([args.compare_with] if args.compare_with else [])
        if len({p.resolve() for p in paths}) != len(paths):
            parser.error("the same run directory appears more than once")
        reports = [make_report(path, args.submit_log if i < len(args.run) else None,
                               args.provider_spans if i < len(args.run) else None,
                               summary_only=multi, braket_timestamps=args.braket_timestamps) for i, path in enumerate(paths)]
        if args.braket_timestamps and not any(r["stage"] == "measure" and
                                              str(r["workload"]["execution_device"]).startswith("amazon.braket.")
                                              for r in reports):
            parser.error("--braket-timestamps requires a Braket measurement run")
        report = reports if multi else reports[0]
        if args.compare_with:
            report = {"timelines": reports}
        # Keep trace strings inside the inert JSON script element.
        data = json.dumps(report, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
        output = args.output or args.run[0] / "timings.html"
        output.write_text(HTML.replace("__TRACE_DATA__", data), encoding="utf-8")
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"{error}\n")
    print(output.resolve())


if __name__ == "__main__":
    main()

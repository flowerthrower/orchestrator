"""Prepare paired H2 or H3+ shadow payloads using saved or live QDMI compiler targets."""

import argparse
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack, nullcontext
from datetime import datetime, timezone
from functools import cache
import hashlib
from importlib.metadata import distribution, version
import itertools
import json
import math
from multiprocessing import get_context
import os
from pathlib import Path
from queue import SimpleQueue
import signal
import subprocess
import sys
from time import perf_counter_ns
from urllib.parse import unquote, urlparse

DEMO = Path(__file__).resolve().parent.parent
# The release is installed from PyPI. The commit is the release tag, for a build from source.
CORE = "95c0816a2a7c016f144bbbe5dc893be3de513a67"
CORE_VERSION = "4.3.0"
CYCLE = ((0, 1), (1, 2), (2, 3), (0, 3))
EQE_SITES = ("QB48", "QB49", "QB53", "QB52")
EMERALD_SITES = (1, 2, 6, 5)
H3_LADDER = ((0, 1), (1, 2), (2, 3), (3, 4), (4, 5), (0, 5), (1, 4))
H3_EQE_SITES = ("QB48", "QB49", "QB50", "QB54", "QB53", "QB52")
H3_EMERALD_SITES = (12, 13, 14, 22, 21, 20)
SV1_ID = "amazon.braket.sv1"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")


def fixed_mapping(snapshot, label, molecule="h2"):
    sites = {site["name"]: site["index"] for site in snapshot["sites"]}
    if label == "eqe":
        names = H3_EQE_SITES if molecule == "h3plus" else EQE_SITES
        if not set(names) <= sites.keys():
            raise ValueError("Snapshot does not contain the fixed EQE sites")
        mapping = tuple(sites[name] for name in names)
    else:
        mapping = H3_EMERALD_SITES if molecule == "h3plus" else EMERALD_SITES
    if not set(mapping) <= set(sites.values()):
        raise ValueError(f"Snapshot does not contain the fixed {label} sites")
    operations = {item["name"]: item["loci"] for item in snapshot["operations"]}
    singles = {name: {item["sites"][0]: item for item in operations[name]} for name in ("prx", "measure")}
    pairs = {}
    for item in operations["cz"]:
        pairs.setdefault(tuple(sorted(item["sites"])), item)
    topology = H3_LADDER if molecule == "h3plus" else CYCLE
    edges = [tuple(sorted(mapping[q] for q in edge)) for edge in topology]
    if (any(not set(mapping) <= loci.keys() for loci in singles.values())
            or any(edge not in pairs for edge in edges)):
        raise ValueError(f"Fixed {label} subgraph lacks a required native operation")
    metrics = {name: [singles[name][q] for q in mapping] for name in singles}
    metrics["cz"] = [pairs[edge] for edge in edges]
    return mapping, pairs, metrics


def snapshot_target(environment, device_id, fmt, calibration_id):
    """Record the compiler's actual target without repeating its QDMI queries."""
    target = environment.target
    sites = [{"index": s.id, "name": s.name, "t1": s.t1, "t2": s.t2} for s in target.sites]
    operations = []
    for op in target.operations:
        if op.name not in ({"rx", "rz", "cz", "measure"} if device_id == SV1_ID else {"prx", "cz", "measure"}):
            continue
        loci = [{"sites": t.sites, "fidelity": t.fidelity if t.fidelity is not None else op.fidelity}
                for t in op.site_tuples]
        if not loci:
            candidates = ([[s["index"]] for s in sites] if op.name != "cz" else
                          CYCLE if device_id == SV1_ID else target.couplings)
            loci = [{"sites": list(c), "fidelity": op.fidelity} for c in candidates
                    if target.supports_operation(op.name, len(c), op.num_parameters, c)]
        operations.append({"name": op.name, "arity": op.arity.value, "parameters": op.num_parameters, "loci": loci})
    return {"device_id": device_id, "name": target.name, "sites": sites, "operations": operations,
            "coupling_map": target.couplings, "formats": [fmt.name], "calibration_id": calibration_id,
            "snapshot_kind": "selected_qdmi_compiler_environment", "retrieved_utc": datetime.now(timezone.utc).isoformat()}


def live_target(label, device_id, fmt, directory, capture):
    from mqt.core.mlir import TargetEnvironment
    from mqt.core.qdmi import CustomProperty, builtin_driver
    from run_precompiled import PROVIDERS, QDMI_VERSION, verify_aws_sdk_trace

    package, required_version, required_revision = PROVIDERS[label]
    installed = distribution(package)
    metadata = json.loads(installed.read_text("direct_url.json") or "{}")
    if installed.version != required_version or metadata.get("vcs_info", {}).get("commit_id") != required_revision:
        raise ValueError(f"Expected instrumented {package} {required_version} at {required_revision}")
    call = capture.call if capture else nullcontext
    if capture:
        os.environ["QDMI_STUDY_TRACE"] = str(directory / "native.jsonl")
        if label != "eqe":
            os.environ["QDMI_STUDY_AWS_SDK_TRACE"] = str(directory / "aws-sdk.jsonl")
    parameters = {}
    if label == "eqe":
        parameters = dict(base_url=os.environ["IQM_SERVER_URL"], backend=os.environ["IQM_QUANTUM_COMPUTER"],
                          token=os.getenv("IQM_TOKEN"), auth_file=os.getenv("IQM_TOKENS_FILE"))
    if capture:
        capture.event("device_open_start", execution_device=device_id)
    with call("builtin_driver.open_device()"):
        device = builtin_driver.open_device(device_id, **parameters)
    with call("device.library_version()"):
        if device.library_version() != QDMI_VERSION:
            raise ValueError(f"Expected QDMI {QDMI_VERSION} on {device_id}")
    if capture:
        capture.event("device_open_end", execution_device=device_id, provider_revision=required_revision)
    with call("TargetEnvironment.from_device()"):
        environment = TargetEnvironment.from_device(device, program_format=fmt)
    calibration_id = None
    if label == "eqe":
        with call("device.query_custom_property()"):
            calibration_id = device.query_custom_property(CustomProperty.CUSTOM1, str)
    elif capture:
        verify_aws_sdk_trace(directory / "aws-sdk.jsonl")
    if capture and not (directory / "native.jsonl").is_file():
        raise RuntimeError(f"{device_id} did not open its compiler QDMI trace in {directory}")
    return environment, snapshot_target(environment, device_id, fmt, calibration_id)


@cache
def compiler_settings(sites, edges, fmt, seed):
    from mqt.core.mlir import CompilationOptions, CompilerTarget as Target, MappingOptions, PayloadSpecification, TargetEnvironment
    from mqt.core.qdmi import ProgramFormat

    target = Target([Target.Site(site, name) for site, name in sites],
                    connectivity=Target.Connectivity(edges), native_operations=Target.NativeOperations([
                        Target.OperationCapability("prx", 1, 2), Target.OperationCapability("cz", 2, 0, edges),
                        Target.OperationCapability("measure", 1, 0)]),
                    name="study-six-ladder" if len(sites) == 6 else "study-four-cycle")
    environment = TargetEnvironment(target, PayloadSpecification.from_program_format(ProgramFormat[fmt]))
    return environment, CompilationOptions(seed=seed, mapping=MappingOptions(trials=8))


def compile_in_worker(source_ir, settings, archive, trace=True):
    from mqt.core.mlir import OutputFormat, QCProgram, compile_program, serialize_program

    environment, options = compiler_settings(*settings)
    source = QCProgram.from_mlir_str(source_ir)
    spans = []
    phase = "compile_program()"
    start = perf_counter_ns() if trace else None
    try:
        native = compile_program(source, target=environment, output=OutputFormat.QC, options=options)
        if trace:
            spans.append((phase, start, perf_counter_ns()))
        phase = "serialize_program()"
        start = perf_counter_ns() if trace else None
        program = serialize_program(native, target=environment)
    except Exception as error:
        if trace:
            spans.append((phase, start, perf_counter_ns()))
        return spans, os.getpid(), error
    if trace:
        spans.append((phase, start, perf_counter_ns()))
    layout = program.result_layout
    metadata = {"result_width": program.result_width,
                "result_layout": None if layout is None else {"raw_width": layout.raw_width, "bits": layout.bits}}
    return spans, os.getpid(), (program.payload, metadata, native.ir if archive else None)


def submit_compilation(pool, task, trace):
    """Observe results as the parent receives them, independently of collection order."""
    completed = SimpleQueue() if trace else None
    start = perf_counter_ns() if trace else None
    future = pool.submit(compile_in_worker, *task)
    if trace:
        future.add_done_callback(lambda _: completed.put(perf_counter_ns()))
    return future, start, completed


def instructions(circuit, site_ids, width):
    """Read native Qiskit gates and terminal c-bit assignments, rejecting extras."""
    gates, measured = [], {}
    for item in circuit.data:
        name = item.operation.name
        locus = tuple(site_ids[circuit.find_bit(q).index] for q in item.qubits)
        if name == "store" and not gates and not measured:
            continue  # Initial output zeros are overwritten by the terminal reads.
        if name == "measure":
            bit = circuit.find_bit(item.clbits[0]).index
            if bit in measured or locus[0] in measured.values():
                raise ValueError("Repeated terminal measurement")
            measured[bit] = locus[0]
        elif set(locus) & set(measured.values()) or name not in {"r", "prx", "cz"}:
            raise ValueError(f"Unexpected native instruction: {name}")
        else:
            args = tuple(float(value) for value in item.operation.params)
            if not all(math.isfinite(value) for value in args):
                raise ValueError("Nonfinite gate parameter")
            gates.append(("prx" if name == "r" else name, tuple(sorted(locus)) if name == "cz" else locus, args))
    if set(measured) != set(range(width)) or len(set(measured.values())) != width:
        raise ValueError(f"Expected {width} distinct terminal measurements")
    return gates, [measured[bit] for bit in range(width)]


def wire_archive(physical, mapping):
    """Express the compiler's physical circuit and layout on the study wires for QPY."""
    from qiskit import QuantumCircuit, QuantumRegister
    from qiskit.transpiler import Layout, TranspileLayout

    compact = QuantumCircuit(QuantumRegister(len(mapping), "q"), *physical.cregs, name=physical.name,
                             global_phase=physical.global_phase)
    for item in physical.data:
        compact.append(item.operation, [mapping.index(physical.find_bit(q).index) for q in item.qubits], item.clbits)
    layout = physical.layout
    initial = [mapping.index(q) for q in layout.initial_index_layout(filter_ancillas=True)]
    routing = layout.routing_permutation()
    compact._layout = TranspileLayout(
        Layout.from_intlist(initial, *compact.qregs), {q: i for i, q in enumerate(compact.qubits)},
        Layout.from_intlist([mapping.index(routing[q]) for q in mapping], *compact.qregs) if layout.final_layout else None,
        len(mapping), compact.qubits)
    return compact


def archive_native(output, reference_ir, records, target, mapping):
    from mqt.core.mlir import QCProgram
    from qiskit import qpy

    environment, _ = compiler_settings(*target)
    width = len(mapping)
    circuits = []
    for record, ir in zip(records, reference_ir, strict=True):
        physical = QCProgram.from_mlir_str(ir).to_qiskit(target=environment.target)
        native = wire_archive(physical, mapping)
        gates, measured = instructions(native, range(width), width)
        circuits.append(native)
        record.update(gates=gates, measured=measured)
    with (output / "native.qpy").open("wb") as stream:
        qpy.dump(circuits, stream)


def validate_prepared(output):
    """Audit the saved target payloads and readout mappings against the native circuit archive."""
    import numpy as np
    from mqt.core.mlir import QCProgram
    from qiskit import qpy
    from run_precompiled import decode_counts

    manifest_bytes = (output / "manifest.json").read_bytes()
    manifest = json.loads(manifest_bytes)
    archive = output / "native.qpy"
    if digest(archive.read_bytes()) != manifest["native_qpy_sha256"]:
        raise ValueError(f"{archive}: native circuit archive hash mismatch")
    with archive.open("rb") as stream:
        circuits = qpy.load(stream)
    width = len(manifest["devices"]["eqe"]["mapping"])
    topology = {tuple(edge) for edge in manifest["common_connectivity"]}
    labels = [label for label in ("eqe", "emerald") if label in manifest["devices"]]
    for record, native in zip(manifest["native_circuits"], circuits, strict=True):
        index = record["index"]
        gates, measured = instructions(native, range(width), width)
        if any(name == "cz" and locus not in topology for name, locus, _ in gates):
            raise ValueError("Compilation escaped the shared connectivity")
        if measured != native.layout.final_index_layout():
            raise ValueError(f"Compiler readout mapping differs from its layout for shadow {index}")
        for label in labels:
            entry = manifest["artifacts"][label][index]
            payload = (output / entry["file"]).read_bytes()
            if digest(payload) != entry["sha256"]:
                raise ValueError(f"Payload hash mismatch: {entry['file']}")
            mapping = manifest["devices"][label]["mapping"]
            if label == "emerald":
                parsed = QCProgram.from_openqasm_str(payload.decode()).to_qiskit()
                decoded, reads = instructions(parsed, range(parsed.num_qubits), width)
            else:
                names = dict(zip(manifest["devices"][label]["mapping_names"], mapping, strict=True))
                decoded, reads = [], []
                for item in json.loads(payload)["instructions"]:
                    name, locus = item["name"], tuple(names[q] for q in item["locus"])
                    if name == "measure":
                        reads.extend(locus)
                    else:
                        params = tuple(item["args"][key] for key in ("angle", "phase")) if name == "prx" else ()
                        decoded.append((name, locus, params))
            if len(decoded) != len(gates):
                raise ValueError(f"{label} gate count differs for shadow {index}")
            for (name, sites, params), expected in zip(decoded, gates, strict=True):
                wires = tuple(mapping.index(q) for q in sites)
                if ((name, tuple(sorted(wires)) if name == "cz" else wires) != expected[:2]
                        or not np.allclose(params, expected[2], atol=1e-13, rtol=1e-13)):
                    raise ValueError(f"{label} native gate differs for shadow {index}")
            for state in itertools.product("01", repeat=width):
                raw = "".join(state[mapping.index(q)] for q in reversed(reads))
                if decode_counts({raw: 1}, entry["result_layout"], 1, width) != {"".join(state[q] for q in measured): 1}:
                    raise ValueError(f"{label} logical measurement differs for shadow {index}")
    return {"manifest_sha256": digest(manifest_bytes), "verified_circuits": len(circuits), "targets": labels,
            "readout_states_per_circuit": 2**width}


def serialize_sv1_program(record):
    """Expand the reference PRX circuit into SV1 gates on four virtual wires."""
    from mqt.core.mlir import QCProgram
    from qiskit import QuantumCircuit, qasm3

    circuit = QuantumCircuit(4, 4)
    for name, sites, params in record["gates"]:
        if name == "cz":
            circuit.cz(*sites)
        elif name == "prx":
            angle, phase = params
            circuit.rz(-phase, sites[0])
            circuit.rx(angle, sites[0])
            circuit.rz(phase, sites[0])
        else:
            raise ValueError(f"Unexpected shared gate {name}")
    counts = circuit.count_ops()
    metadata = {"gates": circuit.size(), "cz": counts.get("cz", 0), "depth": circuit.depth(),
                "result_layout": {"raw_width": 4, "bits": record["measured"]}, "result_width": 4}
    circuit.measure(range(4), range(4))
    source = qasm3.dumps(circuit, includes=(), basis_gates=("rx", "rz", "cz"), disable_constants=True)
    restored = QCProgram.from_openqasm_str(source).to_qiskit()
    readout = sorted((restored.find_bit(op.qubits[0]).index, restored.find_bit(op.clbits[0]).index)
                     for op in restored.data if op.operation.name == "measure")
    if readout != [(i, i) for i in range(4)]:
        raise ValueError(f"SV1 payload changed readout for shadow {record['index']}")
    return source.encode(), metadata


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--molecule", choices=("h2", "h3plus"), default="h2")
    parser.add_argument("--one-step-trial", action="store_true", help="Freeze the H3+ trial after one BFGS iteration")
    parser.add_argument("--defer-validation", action="store_true", help="Verify saved hardware payloads after the timed run")
    parser.add_argument("--upstream", type=Path, default=DEMO / "upstream",
                        help="AFQMC sources at the revision this Orchestrator commit records (default: the submodule)")
    parser.add_argument("--core-source", type=Path)
    parser.add_argument("--eqe-snapshot", type=Path)
    parser.add_argument("--aws-backend", choices=("emerald", "sv1", "none"), default="emerald",
                        help="Use none to prepare only the EQE1 H2 corpus")
    parser.add_argument("--aws-snapshot", "--emerald-snapshot", type=Path)
    parser.add_argument("--live-qdmi", action="store_true", help="Read each live QDMI target and time paired compilations")
    parser.add_argument("--timing-baseline", action="store_true", help="Use the same live compiler path without detailed timers")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--shadows", type=int, default=4000)
    parser.add_argument("--shots", type=int, default=100)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()
    if args.one_step_trial and args.molecule != "h3plus":
        parser.error("--one-step-trial requires H3+")
    if args.defer_validation and (not args.live_qdmi or (args.molecule != "h3plus" and args.aws_backend != "none")):
        parser.error("--defer-validation requires live H3+ or EQE-only H2 preparation")
    if args.timing_baseline:
        if not args.live_qdmi:
            parser.error("--timing-baseline requires --live-qdmi")
        os.environ.pop("QDMI_STUDY_TRACE", None)
        os.environ.pop("QDMI_STUDY_AWS_SDK_TRACE", None)
    if args.molecule == "h3plus" and args.aws_backend != "emerald":
        parser.error("The H3+ study uses the paired EQE and Emerald hardware targets")
    if min(args.shadows, args.shots) < 1 or args.seed < 0:
        parser.error("shadows/shots must be positive and seed nonnegative")
    if args.live_qdmi and (args.eqe_snapshot or args.aws_snapshot):
        parser.error("--live-qdmi reads the selected compiler targets from their providers")
    if args.aws_backend == "none" and args.aws_snapshot:
        parser.error("--aws-snapshot requires an AWS backend")
    if not args.live_qdmi and (not args.eqe_snapshot or (args.aws_backend != "none" and not args.aws_snapshot)):
        parser.error("provide snapshots for the selected devices or --live-qdmi")
    from run_precompiled import terminate

    signal.signal(signal.SIGTERM, terminate)
    with ExitStack() as stack:
        prepare(args, stack)


def prepare(args, stack):
    upstream = args.upstream.resolve()
    revision = subprocess.check_output(["git", "-C", str(upstream), "rev-parse", "HEAD"], text=True).strip()
    h3 = args.molecule == "h3plus"
    # Both molecules use the AFQMC revision that this Orchestrator commit records for its submodule.
    expected_revision = subprocess.check_output(
        ["git", "-C", str(DEMO), "rev-parse", "HEAD:./upstream"], text=True).strip()
    if revision != expected_revision:
        raise ValueError(f"Expected upstream {expected_revision}; got {revision}")
    if subprocess.check_output(["git", "-C", str(upstream), "status", "--porcelain", "--untracked-files=no"]):
        raise ValueError(f"Tracked AFQMC sources differ from {expected_revision} in {upstream}")
    sys.path.insert(0, str(upstream / "examples/hybrid_quantum_algorithms/Quantum_Monte_Carlo_Chemistry"))
    import numpy as np
    import pennylane as qml
    from afqmc.shadow_collection import random_signed_permutation
    from afqmc.utils.matchgate import apply_gaussian_givens, apply_pauli_layer, compile_gaussian_givens, givens_schedule
    from mqt.core.mlir import QCProgram
    from mqt.core.qdmi import ProgramFormat

    provenance = json.loads(distribution("mqt-core").read_text("direct_url.json") or "{}")
    core_revision = provenance.get("vcs_info", {}).get("commit_id")
    if version("mqt-core") != CORE_VERSION:
        raise ValueError(f"Expected mqt-core {CORE_VERSION}")
    if core_revision != CORE and args.core_source is not None:
        source_url = urlparse(provenance.get("url", ""))
        core_source = args.core_source.resolve()
        if (source_url.scheme != "file" or source_url.netloc not in {"", "localhost"}
                or Path(unquote(source_url.path)).resolve() != core_source):
            raise ValueError("Installed Core provenance does not match --core-source")
        core_revision = subprocess.check_output(
            ["git", "-C", str(core_source), "rev-parse", "HEAD"], text=True).strip()
    if provenance and core_revision != CORE:
        raise ValueError(f"Expected Core source at {CORE}; provenance reports {core_revision!r}")

    topology = H3_LADDER if h3 else CYCLE
    width = 6 if h3 else 4
    snapshots, mappings, compile_targets, captures = {}, {}, {}, {}
    def call(label, name, index=None):
        return captures[label].call(name, circuit_id=index) if label in captures else nullcontext()

    targets = {"eqe": (args.eqe_snapshot, "iqm.default", ProgramFormat.IQM_JSON)}
    if args.aws_backend != "none":
        aws_id = SV1_ID if args.aws_backend == "sv1" else "amazon.braket.iqm.emerald"
        targets[args.aws_backend] = (args.aws_snapshot, aws_id, ProgramFormat.QASM3)
    args.output.mkdir(parents=True, exist_ok=False)
    if args.live_qdmi and not args.timing_baseline:
        from run_precompiled import MeasurementCapture
        for label in ("shared", *targets):
            directory = args.output.resolve() / "compile" / label
            directory.mkdir(parents=True)
            capture = MeasurementCapture(directory, {"backend": label, "shadows": args.shadows, "seed": args.seed,
                                         "timing_scope": "preparation wall window; provider call intervals identify active work"},
                                         stage="compile")
            stack.callback(capture.close)
            captures[label] = capture
    for label, (path, expected, fmt) in targets.items():
        if args.live_qdmi:
            directory = args.output.resolve() / "compile" / label
            if label == "emerald":
                directory.mkdir(parents=True, exist_ok=True)
                capabilities_path = directory / "capabilities.json"
                os.environ["QDMI_STUDY_CAPABILITIES_FILE"] = str(capabilities_path)
            try:
                with call(label, "live_target()"):
                    environment, snapshot = live_target(label, expected, fmt, directory, captures.get(label))
            finally:
                if label == "emerald":
                    os.environ.pop("QDMI_STUDY_CAPABILITIES_FILE", None)
            if label == "emerald":
                snapshot["braket_capabilities_sha256"] = digest(capabilities_path.read_bytes())
            data = (json.dumps(snapshot, indent=2, allow_nan=False) + "\n").encode()
        else:
            data = path.read_bytes()
            snapshot = json.loads(data)
        if snapshot["device_id"] != expected or fmt.name not in snapshot["formats"]:
            raise ValueError(f"Wrong device or unsupported format in {path}")
        if any(op["loci"] is None for op in snapshot["operations"]):
            raise ValueError(f"Snapshot needs explicit native operation loci: {path}")
        snapshots[label] = (snapshot, data, fmt)
        if label == "sv1":
            names = {op["name"] for op in snapshot["operations"]}
            if (not set(range(4)) <= {s["index"] for s in snapshot["sites"]}
                    or not {"rx", "rz", "cz", "measure"} <= names):
                raise ValueError("SV1 must support RX, RZ, CZ and readout on four virtual wires")
            mappings[label] = (tuple(range(4)), {}, {})
            continue
        mappings[label] = fixed_mapping(snapshot, label, args.molecule)
        mapping, pairs, _ = mappings[label]
        if args.live_qdmi:
            target = environment.target
            inverse = {site: wire for wire, site in enumerate(mapping)}
            edges = {tuple(sorted(inverse[q] for q in edge)) for edge in target.couplings if set(edge) <= inverse.keys()}
            # IQM advertises specific operand orders for each undirected CZ edge.
            selected = [edge for edge in topology if edge in edges and target.supports_operation(
                "cz", 2, 0, pairs[tuple(sorted(mapping[q] for q in edge))]["sites"])]
            if len(selected) != len(topology) or not all(
                    target.supports_operation(name, 1, params, [site])
                    for name, params in (("prx", 2), ("measure", 0)) for site in mapping):
                raise ValueError(f"Live {label} target does not support native PRX/CZ/readout on the selected sites")
        names = {site["index"]: site["name"] for site in snapshot["sites"]}
        edges = tuple(tuple(item["sites"]) for op in snapshot["operations"] if op["name"] == "cz"
                      for item in op["loci"] if all(q in mapping for q in item["sites"])
                      and tuple(sorted(mapping.index(q) for q in item["sites"])) in topology)
        if h3:
            if label == "eqe":
                edges = tuple(tuple(pairs[tuple(sorted(mapping[q] for q in edge))]["sites"]) for edge in topology)
            else:
                eqe = mappings["eqe"][0]
                matched = tuple(tuple(mapping[eqe.index(q)] for q in edge) for edge in compile_targets["eqe"][1])
                if not set(matched) <= set(edges):
                    raise ValueError("Emerald lacks a matching directed CZ locus")
                edges = matched
        compile_targets[label] = (tuple((q, names[q]) for q in mapping), edges, fmt.name, args.seed)

    compiler_cpus = {}
    if args.live_qdmi:
        if h3 and int(os.environ.get("SLURM_CPUS_PER_TASK", 1)) >= 2:
            physical = {}
            for cpu in sorted(os.sched_getaffinity(0)):
                siblings = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list").read_text().strip()
                physical.setdefault(siblings, cpu)
            if len(physical) >= len(compile_targets):
                compiler_cpus = dict(zip(compile_targets, physical.values()))
        workers = {}
        for label in compile_targets:
            affinity = ({"initializer": os.sched_setaffinity, "initargs": (0, {compiler_cpus[label]})}
                        if compiler_cpus else {})
            workers[label] = stack.enter_context(ProcessPoolExecutor(1, mp_context=get_context("spawn"), **affinity))
            if compiler_cpus and label in captures:
                captures[label].event("compiler_placement", cpu=compiler_cpus[label])
    molecule = {"bond_length_angstrom": 0.75, "basis": "sto-3g", "trial_angle_radians": 0.12}
    if args.aws_backend == "none":
        molecule["molecule"] = "H2"
    if h3:
        from afqmc import h3plus

        with call("shared", "h3plus.build_chemistry()"):
            prop, molecule = h3plus.build_chemistry()
        with call("shared", "h3plus.optimize_trial()"):
            trial = h3plus.optimize_trial(prop, molecule["reference_energy_hartree"], one_step=args.one_step_trial)
    rng = np.random.default_rng(np.random.SeedSequence(args.seed).spawn(1)[0] if h3 else args.seed)
    schedule = givens_schedule(width)
    def prepare_shadow():
        rotation, signed_permutation = random_signed_permutation(2 * width, rng)
        _, angles, paulis = compile_gaussian_givens(rotation)
        with qml.tape.QuantumTape(shots=args.shots) as tape:
            if h3:
                h3plus.prepare_trial(trial["angles"])
            else:
                qml.Hadamard(wires=0)
                qml.CNOT(wires=[0, 1])
                qml.DoubleExcitation(0.12, wires=[0, 1, 2, 3])
            apply_gaussian_givens(angles, schedule)
            apply_pauli_layer(paulis)
            qml.counts()
        tape = tape.expand(depth=10, stop_at=lambda op: op.name != "DoubleExcitation")
        return signed_permutation, QCProgram.from_pennylane(tape, wires=range(width))

    records, reference_ir = [], []
    devices, artifacts = {}, {label: [] for label in snapshots}
    for label in snapshots:
        (args.output / label).mkdir()
    for index in range(args.shadows):
        with call("shared", "prepare_shadow()", index):
            signed_permutation, source = prepare_shadow()
        source_ir = source.ir
        records.append({"index": index, "Q": signed_permutation.tolist()})
        tasks = {label: (source_ir, settings, label == "eqe", not args.timing_baseline)
                 for label, settings in compile_targets.items()}
        futures = {label: submit_compilation(workers[label], task, label in captures)
                   for label, task in tasks.items()} if compiler_cpus else {}
        for label, task in tasks.items():
            if args.live_qdmi:
                future, submitted, completed = futures[label] if futures else submit_compilation(workers[label], task, label in captures)
                try:
                    spans, pid, result = future.result()
                finally:
                    if completed is not None:
                        captures[label].event("worker_round_trip", circuit_id=index, start_ns=submitted, end_ns=completed.get())
                for name, start, end in spans:
                    captures[label].event("python_call", name=name, circuit_id=index, pid=pid, start_ns=start, end_ns=end)
            else:
                _, _, result = compile_in_worker(*task)
            if isinstance(result, Exception):
                raise result
            payload, metadata, ir = result
            if ir is not None:
                reference_ir.append(ir)
            data = payload.encode()
            filename = f"{label}/shadow_{index:04d}.{'json' if label == 'eqe' else 'qasm'}"
            (args.output / filename).write_bytes(data)
            artifacts[label].append({"file": filename, "sha256": digest(data), "format": snapshots[label][2].name, **metadata})
        if (index + 1) % 100 == 0 or index + 1 == args.shadows:
            print(f"Compiled {index + 1}/{args.shadows}", flush=True)

    with call("shared", "archive_native()"):
        archive_native(args.output, reference_ir, records, compile_targets["eqe"], mappings["eqe"][0])
    for label, (snapshot, snapshot_bytes, fmt) in snapshots.items():
        mapping, _, metrics = mappings[label]
        sites = [site for site in snapshot["sites"] if site["index"] in mapping]
        directory = args.output / label
        if label == "sv1":
            for record in records:
                with call(label, "serialize_sv1_program()", record["index"]):
                    payload, metadata = serialize_sv1_program(record)
                filename = f"shadow_{record['index']:04d}.qasm"
                (directory / filename).write_bytes(payload)
                artifacts[label].append({"file": f"{label}/{filename}", "sha256": digest(payload),
                                         "format": fmt.name, **metadata})
        (directory / "snapshot.json").write_bytes(snapshot_bytes)
        devices[label] = {"device_id": snapshot["device_id"], "name": snapshot["name"],
                          **({"braket_capabilities_sha256": snapshot["braket_capabilities_sha256"]}
                             if args.live_qdmi and label == "emerald" else {}),
                          "mapping": list(mapping), "snapshot_sha256": digest(snapshot_bytes),
                          "mapping_names": [next(site["name"] for site in sites if site["index"] == q) for q in mapping],
                          "snapshot_retrieved_utc": snapshot["retrieved_utc"], "calibration_id": snapshot["calibration_id"],
                          "metrics": metrics}
    study_dir = Path(__file__).resolve().parent
    core_metadata = distribution("mqt-core")
    core_record = core_metadata.read_text("RECORD")
    source_lock = os.getenv("STUDY_SOURCE_LOCK")
    write_json(args.output / "manifest.json", {
        "provenance": {
            "study_revision": subprocess.check_output(["git", "-C", str(study_dir), "rev-parse", "HEAD"], text=True).strip(),
            "study_tracked_dirty": bool(subprocess.check_output(
                ["git", "-C", str(study_dir), "status", "--porcelain", "--untracked-files=no"])),
            "python": sys.version, "core_distribution_record_sha256": digest(core_record.encode()) if core_record else None,
            "source_lock": Path(source_lock).read_text().splitlines() if source_lock else None,
        },
        **({"compilation": "live-qdmi-eqe" if args.aws_backend == "none" else "live-qdmi-paired"} if args.live_qdmi else {}),
        "shadows": args.shadows, "shots": args.shots, "seed": args.seed, "Q_save": [r["Q"] for r in records],
        "upstream_revision": revision, "core_revision": core_revision,
        "versions": {name: version(name) for name in ("mqt-core", "pennylane", "qiskit", "numpy")},
        "molecule": molecule, **({"trial": trial} if h3 else {}),
        "common_connectivity": topology, "mapping_trials": 8, "native_circuits": records,
        "mapping_policy": "Fixed physical mappings in devices.mapping_names, in shared wire order; no reranking",
        "mapping_semantics": "Each hardware compilation targets its selected physical sites in shared wire order. native.qpy and measured/result_layout retain the logical placement.",
        "native_qpy_sha256": digest((args.output / "native.qpy").read_bytes()), "devices": devices, "artifacts": artifacts,
        "logical_counts_order": "Use the result layout to return bits in increasing PennyLane/AFQMC wire order",
        "validation": "post-run" if args.defer_validation else
                      f"parsed native gate sequences and parameters; compiler layout and exhaustive {2**width}-state readout mapping; no full-unitary verification",
    })
    if not args.defer_validation:
        with call("shared", "validate_prepared()"):
            validate_prepared(args.output)
    for capture in captures.values():
        capture.event("stage_end", circuits=args.shadows, manifest="manifest.json")
    print(f"Prepared {args.shadows} circuits for {', '.join(devices)} in {args.output.resolve()}; no quantum jobs submitted.")


if __name__ == "__main__":
    main()

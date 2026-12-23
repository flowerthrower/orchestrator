"""Checks of the study environment that need Python. Used by preflight.sh and its test jobs.

Only `pause` submits quantum jobs, and only when asked for. No credential is ever printed.

  token HOURS    how long the EQE1 credentials stay valid (exit 2: warning)
  imports        every package the three stages import, at the pinned versions
  cores          the physical cores of this step, which H3+ preparation pins its two compilers to
  device ARM     open eqe or emerald the way preparation does and read its target;
                 for emerald also check its limits against every schedule of the study
  pause          four one-circuit jobs to EQE1 over 75 s, to see whether it serves jobs without
                 the ten-minute waits of 2026-12-17 (exit 1: it waits; exit 2: the probe itself failed)
  mpi NODES      one MPI program on every rank: propagation's imports, hosts, collectives, pinning,
                 and data between every two ranks
  pair NODES     only the data between every two ranks, to find the node that breaks a larger set
"""

import base64
import json
import os
import socket
import sys
import time
from importlib.metadata import distribution, version
from pathlib import Path

STUDY = Path(__file__).resolve().parent
DEMO = STUDY.parent


def expiry(token):
    """Return the expiry time of a JSON web token, or None for any other token."""
    try:
        body = token.split(".")[1]
        return float(json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))["exp"])
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return None


def hours(seconds):
    return f"{seconds / 3600:.1f} h" if seconds >= 5400 else f"{seconds / 60:.0f} min"


def token(need_hours):
    now, need = time.time(), need_hours * 3600
    path = os.environ.get("IQM_TOKENS_FILE")
    if path:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        access, refresh = expiry(data.get("access_token")), expiry(data.get("refresh_token"))
        if access is None:
            print("IQM tokens file: no readable expiry; ask the site how long it stays valid")
            return 2
        if access <= now and (refresh is None or refresh <= now):
            print("IQM tokens file: expired; log in again")
            return 1
        # The device driver re-reads this file but never refreshes it.
        text = f"IQM tokens file: access token {'expired' if access <= now else 'valid ' + hours(access - now)}"
        if refresh is not None:
            text += f", refresh token valid {hours(refresh - now)}"
        if access - now >= need:
            print(text)
            return 0
        print(text + f". A measurement may need {need_hours} h: the driver only re-reads the file, so the IQM "
              "client that wrote it must keep refreshing it on a node that shares this file system"
              + ("" if refresh is None or refresh - now >= need else ", and the refresh token ends too early"))
        return 2
    static = os.environ.get("IQM_TOKEN")
    if not static:
        print("neither IQM_TOKENS_FILE nor IQM_TOKEN is set")
        return 1
    end = expiry(static)
    if end is None:
        print("IQM_TOKEN: no readable expiry; ask the site how long it stays valid. sbatch copies it into each job")
        return 2
    if end <= now:
        print("IQM_TOKEN: expired")
        return 1
    if end - now < need:
        print(f"IQM_TOKEN: valid {hours(end - now)}, but a queued measurement may need {need_hours} h and "
              "the copy inside a job cannot be renewed. Prefer IQM_TOKENS_FILE")
        return 2
    print(f"IQM_TOKEN: valid {hours(end - now)}")
    return 0


def imports():
    sys.path[:0] = [str(STUDY), str(DEMO / "upstream/examples/hybrid_quantum_algorithms/Quantum_Monte_Carlo_Chemistry")]
    import mpi4py
    import numba
    import numpy
    import openfermion  # noqa: F401
    import pennylane
    import pyscf
    import qiskit
    import scipy
    from mqt.core import mlir, qdmi  # noqa: F401

    import run_precompiled
    from afqmc import h3plus  # noqa: F401  # the AFQMC submodule
    from afqmc.shadow_collection import run  # noqa: F401
    if version("mqt-core") != run_precompiled.CORE_VERSION:
        raise RuntimeError(f"Expected mqt-core {run_precompiled.CORE_VERSION}; found {version('mqt-core')}")
    found = {"python": sys.version.split()[0], "mqt-core": version("mqt-core"), "qiskit": qiskit.__version__,
             "pennylane": pennylane.__version__, "pyscf": pyscf.__version__, "numpy": numpy.__version__,
             "scipy": scipy.__version__, "numba": numba.__version__, "mpi4py": mpi4py.__version__}
    print("imports: " + ", ".join(f"{name} {value}" for name, value in found.items()))
    return 0


def cores():
    """Mirror prepare_paired.py: one compiler per device, each on a physical core of its own."""
    if not hasattr(os, "sched_getaffinity"):
        print("cores: this system does not report CPU affinity")
        return 2
    physical = {}
    for cpu in sorted(os.sched_getaffinity(0)):
        siblings = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list").read_text().strip()
        physical.setdefault(siblings, cpu)
    requested = int(os.environ.get("SLURM_CPUS_PER_TASK", 1))
    print(f"cores: {len(physical)} physical core(s) for this step (hardware threads {', '.join(physical)}), "
          f"{requested} CPU(s) per task requested")
    if requested >= 2 and len(physical) < 2:
        raise RuntimeError("Two CPUs per task gave this step one physical core. H3+ preparation would compile "
                           "both devices unpinned, and the smoke audit would miss 'pinned parallel compilation'")
    return 0


# circuits, batch size: the paired schedules of study.sh (full, smoke, recovery), all at 100 shots per circuit
PAIRED_SCHEDULES = ((2000, 100), (16, 4), (8, 4))


def emerald_schedules(limits, environ):
    """Plan every paired schedule against Emerald's limits now; a run does it only after compiling."""
    from plan_paired_run import choose_workload

    limits = dict(limits)
    if limits.pop("physical_qubits", None) is not True or limits.pop("verbatim", None) is not True:
        raise RuntimeError("Emerald must advertise physical qubits and verbatim execution")
    # Limits that are not set yet are checked by preflight.sh; here they must not hide Emerald's own.
    eqe = {"max_circuits": int(environ.get("EQE_MAX_CIRCUITS") or 2000),
           "max_shots_per_circuit": int(environ.get("EQE_MAX_SHOTS_PER_CIRCUIT") or 100),
           "max_shots_per_job": int(environ.get("EQE_MAX_SHOTS_PER_JOB") or 200000)}
    ceiling = int(environ["EMERALD_MAX_SHOTS_PER_JOB"]) if environ.get("EMERALD_MAX_SHOTS_PER_JOB") else None
    for circuits, batch in PAIRED_SCHEDULES:
        try:
            choose_workload(circuits, limits, eqe, ceiling, shots_per_circuit=100, fixed_batch_size=batch)
        except ValueError as error:
            raise RuntimeError(f"The limits of both devices do not admit {circuits} circuits in batches of {batch} "
                               f"at 100 shots: {error}") from error
    return "limits admit " + ", ".join(f"{circuits // batch} batches of {batch}" for circuits, batch in PAIRED_SCHEDULES)


def device(arm):
    sys.path.insert(0, str(STUDY))
    from run_precompiled import PROVIDERS, QDMI_VERSION

    package, required_version, required_revision = PROVIDERS[arm]
    installed = distribution(package)
    metadata = json.loads(installed.read_text("direct_url.json") or "{}")
    revision = metadata.get("vcs_info", {}).get("commit_id")
    if installed.version != required_version or revision != required_revision:
        raise RuntimeError(f"Expected {package} {required_version} at {required_revision}; "
                           f"found {installed.version} at {revision}. Run install.sh again")
    capabilities = None
    if arm == "eqe":
        device_id, fmt = "iqm.default", "IQM_JSON"
        parameters = dict(base_url=os.environ["IQM_SERVER_URL"], backend=os.environ["IQM_QUANTUM_COMPUTER"],
                          token=os.getenv("IQM_TOKEN"), auth_file=os.getenv("IQM_TOKENS_FILE"))
    else:
        device_id, fmt, parameters = "amazon.braket.iqm.emerald", "QASM3", {}
        capabilities = Path(os.environ["STUDY_PREFLIGHT_CAPABILITIES"])
        os.environ["QDMI_STUDY_CAPABILITIES_FILE"] = str(capabilities)
    from mqt.core.mlir import TargetEnvironment
    from mqt.core.qdmi import ProgramFormat, builtin_driver

    started = time.perf_counter()
    opened = builtin_driver.open_device(device_id, **parameters)
    if opened.library_version() != QDMI_VERSION:
        raise RuntimeError(f"Expected QDMI {QDMI_VERSION} on {device_id}; it reports {opened.library_version()}")
    if ProgramFormat[fmt] not in opened.supported_program_formats():
        raise RuntimeError(f"{device_id} does not accept {fmt}")
    TargetEnvironment.from_device(opened, program_format=ProgramFormat[fmt])
    elapsed = time.perf_counter() - started
    facts = [f"{device_id} opened and target read in {elapsed:.1f} s", f"{opened.qubits_num()} qubits"]
    stop = False
    for query in ("status", "queue_length"):
        try:
            value = getattr(opened, query)()
            value = getattr(value, "name", value)
            facts.append(f"{query} {value}")
            stop = stop or value in {"MAINTENANCE", "OFFLINE"}
        except Exception as error:  # noqa: BLE001 - optional property
            facts.append(f"{query} unavailable ({type(error).__name__})")
    print(f"device {arm}: " + ", ".join(facts))
    if capabilities is not None:
        reported = capabilities.read_text(encoding="utf-8").strip()
        print(f"device {arm}: limits reported by Braket: {reported}")
        print(f"device {arm}: {emerald_schedules(json.loads(reported), os.environ)}")
    if stop:
        print(f"device {arm}: the device is not accepting jobs now; BUSY would be routine, this is not")
        return 2
    return 0


def pause(jobs=4, spacing=25.0, limit=30.0, device=None, sleep=time.sleep):
    """Time one-circuit jobs from submission to their end.

    On 2026-12-17 EQE1 served jobs for about a minute and then started none for about ten.
    Jobs spread over more than a minute meet such a wait if there is one.
    """
    try:
        from mqt.core.qdmi import Job, ProgramFormat, builtin_driver

        if device is None:
            device = builtin_driver.open_device(
                "iqm.default", base_url=os.environ["IQM_SERVER_URL"], backend=os.environ["IQM_QUANTUM_COMPUTER"],
                token=os.getenv("IQM_TOKEN"), auth_file=os.getenv("IQM_TOKENS_FILE"))
        qubit = next(name for name in (site.name() for site in device.sites()) if name)
        program = json.dumps({"name": "main", "instructions": [
            {"name": "measure", "locus": [qubit], "args": {"key": "c_1_0_0"}}]})
        began = time.monotonic()
        seconds = []
        for index in range(jobs):
            sleep(max(0.0, began + index * spacing - time.monotonic()))
            start = time.monotonic()
            job = device.submit_job([program], ProgramFormat.IQM_JSON, num_shots=10)
            if not job.wait(600) or job.check() != Job.Status.DONE:
                print(f"pause: job {index + 1} of {jobs} did not finish within ten minutes: EQE1 is not serving jobs now")
                return 1
            seconds.append(time.monotonic() - start)
    except Exception as error:  # noqa: BLE001 - a probe that cannot run says nothing about the device
        print(f"pause: the probe could not run ({type(error).__name__}: {str(error)[:200]}); EQE1 was not tested for waits")
        return 2
    took = ", ".join(f"{value:.1f}" for value in seconds)
    print(f"pause: {jobs} one-circuit jobs on {qubit} over {time.monotonic() - began:.0f} s took {took} s from submission to end")
    if max(seconds) > limit:
        print(f"pause: a job waited more than {limit:.0f} s; a measurement now would hold these waits")
        return 1
    return 0


def exchange(comm):
    """Send a megabyte from every rank to every other rank. True where all of it arrived intact.

    A collective over a tree can pass while two nodes cannot reach each other; this uses every link.
    """
    import numpy as np

    rank, size = comm.Get_rank(), comm.Get_size()
    received = comm.alltoall([np.full(125_000, sender_block, dtype=float)
                              for sender_block in range(rank * size, (rank + 1) * size)])
    return all(block.size == 125_000 and block[0] == block[-1] == peer * size + rank
               for peer, block in enumerate(received))


def pair(nodes):
    from mpi4py import MPI

    comm = MPI.COMM_WORLD
    hosts = sorted(set(comm.gather(socket.gethostname()) or []))
    intact = comm.allreduce(int(exchange(comm)))
    if comm.Get_rank():
        return 0
    if intact != comm.Get_size() or len(hosts) != nodes:
        raise RuntimeError(f"{intact}/{comm.Get_size()} ranks received all data, on {hosts}")
    return 0


def mpi(nodes):
    from mpi4py import MPI
    import numpy as np

    # What every propagation rank imports, under the library path of the MPI stage.
    sys.path.insert(0, str(DEMO))
    import run  # noqa: F401, I001  # first: it puts the AFQMC submodule on the path, as in propagation
    import qmc  # noqa: F401

    comm = MPI.COMM_WORLD
    rank, size = comm.Get_rank(), comm.Get_size()
    seed = comm.bcast(20261212 if rank == 0 else None)
    cores = sorted(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else []
    rows = comm.gather((rank, socket.gethostname(), cores, time.time_ns()))
    total = comm.allreduce(np.random.default_rng([seed, rank]).integers(1 << 30) % 7 + 1)
    intact = comm.allreduce(int(exchange(comm)))
    if rank:
        return 0
    hosts = sorted({host for _, host, _, _ in rows})
    clocks = [stamp for *_, stamp in rows]
    expected = sum(int(np.random.default_rng([seed, r]).integers(1 << 30) % 7 + 1) for r in range(size))
    # A core may show as two hardware threads. What matters is that no two ranks share one.
    taken, shared = {}, False
    for _, host, cpus, _ in rows:
        shared = shared or bool(taken.setdefault(host, set()) & set(cpus))
        taken[host] |= set(cpus)
    print(f"mpi: {size} ranks on {len(hosts)} node(s) {hosts}, data between every two ranks intact on "
          f"{intact}/{size}, {MPI.Get_library_version().splitlines()[0]}, "
          f"clock spread across ranks {(max(clocks) - min(clocks)) / 1e6:.1f} ms")
    if intact != size:
        raise RuntimeError("Data between ranks arrived incomplete or changed")
    if total != expected:
        raise RuntimeError("MPI collectives returned a wrong sum")
    if len(hosts) != nodes:
        raise RuntimeError(f"Expected ranks on {nodes} nodes; the MPI launcher started them on {len(hosts)}")
    if shared:
        raise RuntimeError(f"Ranks share cores instead of being pinned: {[(r, h, c) for r, h, c, _ in rows]}")
    return 0


if __name__ == "__main__":
    command, *rest = sys.argv[1:] or ["help"]
    if command == "token":
        sys.exit(token(float(rest[0])))
    if command == "imports":
        sys.exit(imports())
    if command == "cores":
        sys.exit(cores())
    if command == "device":
        sys.exit(device(rest[0]))
    if command == "pause":
        sys.exit(pause())
    if command == "mpi":
        sys.exit(mpi(int(rest[0])))
    if command == "pair":
        sys.exit(pair(int(rest[0])))
    sys.exit(__doc__)

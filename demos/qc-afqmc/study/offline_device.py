"""Local stand-in for EQE1 in the simulator rehearsal and in the tests.

It samples IQM JSON payloads from an exact state vector, keeps every submitted job on
disk so that a later process can ask for it again, and fails where STUDY_OFFLINE_FAULTS
says so. No hardware run imports this module.

STUDY_OFFLINE_FAULTS is a comma-separated list of KIND:JOB[:COUNT], JOB counting this
directory's submissions from zero:
  check:JOB:COUNT   the first COUNT status queries of the job raise
  counts:JOB:COUNT  the first COUNT histogram downloads of the job raise (omit COUNT: all)
  failed:JOB        the job ends FAILED
"""

import json
import os
from pathlib import Path

import numpy as np
from mqt.core.qdmi import Job, ProgramFormat

DEVICE_ID = "study.offline.iqm"


def sample(payload, names, shots, rng):
    """Return raw counts in the bit order that the IQM driver reports for this payload."""
    width = len(names)
    wire = {name: index for index, name in enumerate(names)}
    state = np.zeros((2,) * width, dtype=complex)
    state[(0,) * width] = 1
    reads = []
    for item in json.loads(payload)["instructions"]:
        locus = [wire[q] for q in item["locus"]]
        if item["name"] == "measure":
            reads.extend(locus)
        elif item["name"] == "prx":
            angle, phase = item["args"]["angle"], item["args"]["phase"]
            off = -1j * np.sin(angle / 2)
            gate = np.array([[np.cos(angle / 2), off * np.exp(-1j * phase)],
                             [off * np.exp(1j * phase), np.cos(angle / 2)]])
            state = np.moveaxis(np.tensordot(gate, state, axes=(1, locus[0])), 0, locus[0])
        elif item["name"] == "cz":
            index = [slice(None)] * width
            index[locus[0]] = index[locus[1]] = 1
            state[tuple(index)] *= -1
        else:
            raise ValueError(f"Unexpected native instruction {item['name']}")
    probabilities = np.abs(state.reshape(-1)) ** 2
    draws = rng.multinomial(shots, probabilities / probabilities.sum())
    counts = {}
    for basis, count in enumerate(draws):
        if count:
            bits = format(basis, f"0{width}b")  # bits[w] is the outcome of wire w
            raw = "".join(bits[q] for q in reversed(reads))
            counts[raw] = counts.get(raw, 0) + int(count)
    return counts


class OfflineJob:
    Status = Job.Status

    def __init__(self, device, record):
        self._device, self._record = device, record
        self._checks = self._downloads = 0

    @property
    def id(self):
        return self._record["id"]

    def _fault(self, kind):
        return self._device.faults.get((kind, self._record["ordinal"]))

    def check(self):
        self._checks += 1
        limit = self._fault("check")
        if limit is not None and self._checks <= limit:
            raise RuntimeError("offline device: injected status query failure")
        if ("failed", self._record["ordinal"]) in self._device.faults:
            return Job.Status.FAILED
        # One pending answer first, so that the polling pause is exercised too.
        return Job.Status.RUNNING if self._checks == 1 + (limit or 0) else Job.Status.DONE

    def wait(self, _timeout=0):
        """Ask until the job has ended, as a driver's own wait does. An injected query failure leaves through here."""
        while self.check() not in (Job.Status.DONE, Job.Status.FAILED, Job.Status.CANCELED):
            pass
        return True

    def get_counts(self, program_index=0):
        self._downloads += 1
        limit = self._fault("counts")
        if ("counts", self._record["ordinal"]) in self._device.faults and (limit is None or self._downloads <= limit):
            raise RuntimeError("offline device: injected download failure")
        rng = np.random.default_rng([self._record["seed"], program_index])
        return sample(self._record["programs"][program_index], self._device.names, self._record["shots"], rng)

    def get_program(self, index):
        return self._record["programs"][index]


class OfflineDevice:
    id = DEVICE_ID

    def __init__(self, names, directory, qdmi_version):
        self.names, self._directory, self._qdmi_version = list(names), Path(directory), qdmi_version
        self._directory.mkdir(exist_ok=True)
        self.faults = {}
        for token in filter(None, os.environ.get("STUDY_OFFLINE_FAULTS", "").split(",")):
            kind, job, *count = token.split(":")
            self.faults[kind, int(job)] = int(count[0]) if count else None

    def name(self):
        return "Offline IQM sampler"

    def version(self):
        return "rehearsal"

    def library_version(self):
        return self._qdmi_version

    def supported_program_formats(self):
        return [ProgramFormat.IQM_JSON]

    def submit_job(self, programs, program_format, num_shots, seed=None):
        if program_format != ProgramFormat.IQM_JSON:
            raise ValueError("The offline device samples IQM JSON payloads only")
        ordinal = len(list(self._directory.glob("*.json")))
        record = {"id": f"offline-{ordinal:04d}", "ordinal": ordinal, "programs": list(programs),
                  "shots": num_shots, "seed": 0 if seed is None else seed}
        (self._directory / f"{record['id']}.json").write_text(json.dumps(record))
        return OfflineJob(self, record)

    def retrieve_job_by_id(self, job_id):
        return OfflineJob(self, json.loads((self._directory / f"{job_id}.json").read_text()))

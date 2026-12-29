# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

"""Exercise the study driver with local Slurm and provider fixtures."""

import io
import json
import os
import signal
import subprocess
import time
import unittest
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from braket_timestamps import arms, match, plain
from mqt.core.qdmi import Job
from preflight_probe import pause
from programs import offline_target

STUDY = Path(__file__).resolve().parent
SITE = """STUDY_PARTITION=test
STUDY_EQE_GRES=qpu:test:1
STUDY_NODE_CORES=72
STUDY_NODE_MEMORY_GB=160
STUDY_MAX_WALLTIME_MINUTES=10080
STUDY_MODULE_INIT=
STUDY_EMERALD_REGION=eu-north-1
"""


def _plan(tmp: str, protocol: str, **settings: str) -> tuple[dict[str, str], str]:
    """Return the driver's plan for a protocol as {stage: sbatch line} plus its full text."""
    root = Path(tmp) / "site"
    if not root.exists():
        root.mkdir()
        (root / "site.env").write_text(SITE)
        (root / "orchestrator").symlink_to(STUDY.parents[2])
    env = {**os.environ, "STUDY_ROOT": str(root), "STUDY_REHEARSAL": "0", **settings}
    text = subprocess.check_output(  # ruff: ignore[subprocess-without-shell-equals-true] -- Fixed script and test inputs.
        ["/bin/bash", str(STUDY / "study.sh"), "plan", "runs/new", protocol], env=env, text=True
    )
    # Bash quotes the brackets and commas of host lists.
    text = text.replace("\\,", ",").replace("\\[", "[").replace("\\]", "]")
    assert not (root / "runs").exists()
    return dict(line.split(": ", 1) for line in text.splitlines() if ": sbatch " in line), text


def _quota_tools(tmp: str, ranks: int) -> Path:
    tools = Path(tmp) / f"tools-{ranks}"
    tools.mkdir()
    (tools / "sinfo").write_text(
        "#!/bin/sh\nprintf '%s\\n' 'n1 idle 2 36 200000' 'n2 idle 2 36 200000' "
        "'n3 allocated 2 36 200000' 'n4 allocated 2 36 200000' 'n5 mixed 2 36 200000' "
        "'n6 mixed 2 36 200000' 'n7 drained 2 36 200000' 'n8 idle 2 24 200000'\n"
    )
    # Expands the host lists the tests use: "n1" and "n[1-2]".
    (tools / "scontrol").write_text(
        '#!/bin/sh\n[ "$1 $2" = "show hostnames" ] || exit 99\n'
        'case "$3" in "n[1-2]") printf "n1\\nn2\\n";; *) printf "%s\\n" "$3";; esac\n'
    )
    (tools / "sbatch").write_text(
        '#!/bin/sh\n[ "$1" = --test-only ] || exit 99\n'
        f'for arg do case "$arg" in --ntasks=*) [ "${{arg#*=}}" -le {ranks} ]; exit $?;; esac; done\nexit 1\n'
    )
    for path in tools.iterdir():
        path.chmod(0o755)
    return tools


class StudyDriverTests(unittest.TestCase):
    """Exercise the plans, timing evidence and signal handling used on BEAST."""

    def test_independent_primary_jobs(self) -> None:
        """Submit independent primary jobs with an EQE1 allocation only on the local arm."""
        self.assertIn("#SBATCH --cpus-per-task=8", (STUDY / "measure.sbatch").read_text().splitlines())
        with TemporaryDirectory() as tmp:
            for scale, replay in (("smoke", "4 x 4"), ("full", "20 x 100")):
                protocol = f"h3plus-queued-{scale}"
                jobs, text = _plan(tmp, protocol, STUDY_EXCLUDE_NODES="n[1-2]")
                self.assertEqual(list(jobs), ["eqe-single-measure", "emerald-measure"])
                self.assertIn(replay, text)
                self.assertNotIn("--dependency", text)
                self.assertIn("--gres=qpu:test:1", jobs["eqe-single-measure"])
                self.assertNotIn("--gres", jobs["emerald-measure"])
                for stage, label in (("eqe-single-measure", "eqe"), ("emerald-measure", "emerald")):
                    self.assertTrue(jobs[stage].endswith(f" {label} {protocol}"))
                    self.assertIn("--partition=test --exclude=n[1-2]", jobs[stage])
                    self.assertIn("/measure.sbatch ", jobs[stage])
                    self.assertNotIn("--cpus-per-task", jobs[stage])

    def test_rehearsal_never_requests_a_qpu(self) -> None:
        """Restrict rehearsals to a local smoke run."""
        with TemporaryDirectory() as tmp:
            jobs, text = _plan(tmp, "h3plus-queued-smoke", STUDY_REHEARSAL="1")
            self.assertEqual(list(jobs), ["eqe-single-measure"])
            self.assertIn("--rehearsal", text)
            self.assertNotIn("--gres", text)
            for protocol in ("h3plus-queued-full", "h3plus-full", "h2-eqe-full"):
                with self.assertRaises(subprocess.CalledProcessError):
                    _plan(tmp, protocol, STUDY_REHEARSAL="1")

    def test_standalone_walker_layout(self) -> None:
        """Respect the site quota when choosing the propagation layout."""
        with TemporaryDirectory() as tmp:
            tools = _quota_tools(tmp, 180)
            (Path(tmp) / "site.env").write_text(SITE)
            (Path(tmp) / "orchestrator").symlink_to(STUDY.parents[2])
            flags = subprocess.check_output(  # ruff: ignore[subprocess-without-shell-equals-true] -- Local quota fixture.
                ["/bin/bash", str(STUDY / "walker-layout.sh"), tmp, "1200"],
                text=True,
                env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"},
            )
            self.assertEqual(flags.strip(), "--nodes=3 --ntasks=172 --ntasks-per-node=72 --mem=160G --time=3840")

    def test_aws_task_events_are_matched_by_task_arn_or_uuid(self) -> None:
        """Match provider events only to accepted Emerald tasks."""
        first = "arn:aws:braket:eu-north-1:1:quantum-task/aaaa-1111"
        second = "arn:aws:braket:eu-north-1:1:quantum-task/bbbb-2222"
        rows = [
            {"taskArn": first, "status": "QUEUED", "time": Decimal(1797268618739)},
            {"id": "aaaa-1111", "status": "COMPLETED"},
            {"event": {"detail": f'{{"quantumTaskArn": "{second}"}}'}, "status": "CREATED"},
            {"taskArn": "arn:aws:braket:eu-north-1:1:quantum-task/other", "status": "QUEUED"},
        ]
        found = match([plain(row) for row in rows], [first, second])
        self.assertEqual([row["status"] for row in found[first]], ["QUEUED", "COMPLETED"])
        self.assertEqual([row["status"] for row in found[second]], ["CREATED"])
        self.assertEqual(found[first][0]["time"], 1797268618739)
        with TemporaryDirectory() as tmp:
            for arm in ("emerald", "eqe", "eqe-single"):
                (Path(tmp) / arm).mkdir()
                (Path(tmp) / arm / "accepted-jobs.jsonl").touch()
            self.assertEqual(list(arms(Path(tmp))), [Path(tmp) / "emerald"])

    def test_pause_probe_tells_a_waiting_device_from_a_probe_that_cannot_run(self) -> None:
        """Distinguish slow, failed and unavailable probes."""
        target = offline_target(json.loads((STUDY / "rehearsal/eqe-snapshot.json").read_bytes()))

        def probe(waits: list[int], status: Job.Status = Job.Status.DONE) -> tuple[int, str]:
            backend = Mock(target_environment=target)
            submit = backend.device.submit_job
            job = submit.return_value
            job.check.return_value = status
            durations = iter(waits)
            elapsed = 0.0

            def advance(seconds: float) -> None:
                nonlocal elapsed
                elapsed += seconds

            def wait(_timeout: float) -> bool:
                advance(next(durations))
                return True

            job.wait.side_effect = wait
            with patch("preflight_probe.time") as clock, redirect_stdout(io.StringIO()) as text:
                clock.monotonic.side_effect = lambda: elapsed
                result = pause(backend=backend, sleep=advance)
            self.assertEqual(submit.call_count, len(waits))
            call = submit.call_args_list[0]
            self.assertEqual(call.kwargs["num_shots"], 10)
            gate, read = json.loads(call.args[0][0])["instructions"]
            self.assertEqual((gate["name"], read["name"]), ("prx", "measure"))
            self.assertEqual(gate["locus"], read["locus"])
            return result, text.getvalue()

        code, report = probe([4, 5, 6, 4])
        self.assertEqual(code, 0, report)
        self.assertIn("took 4.0, 5.0, 6.0, 4.0 s", report)
        code, report = probe([4, 5, 400, 4])
        self.assertEqual(code, 1, report)
        self.assertIn("waited more than 30 s", report)
        code, report = probe([3], Job.Status.FAILED)
        self.assertEqual(code, 1, report)
        self.assertIn("ended as FAILED after 3.0 s", report)
        self.assertNotIn("ten minutes", report)

        text = io.StringIO()
        with redirect_stdout(text):
            self.assertEqual(pause(backend=object()), 2)
        self.assertIn("was not tested for waits", text.getvalue())

    def test_terminated_batch_shell_records_the_status_of_its_payload(self) -> None:
        """Keep the payload exit status when Slurm signals the whole process group."""
        script = """set -euo pipefail
study=$1; export SLURM_JOB_ID=7
source "$2/slurm-stage.sh"
study_stage_start measure
study_stage_command --label first true
study_stage_command --label srun bash -c '
    trap "sleep 0.2; exit $1" TERM
    echo ready > "$2/ready"
    sleep 30 & wait $!
' x "$3" "$1"
study_stage_command --label later true
"""
        for payload_status, batch_status in ((7, 7), (0, 143)):
            with self.subTest(payload_status=payload_status), TemporaryDirectory() as tmp:
                (Path(tmp) / "logs").mkdir()
                # Slurm signals the batch shell together with its payload.
                process = subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] -- Fixed signal-handling fixture.
                    ["/bin/bash", "-c", script, "stage", tmp, str(STUDY), str(payload_status)],
                    start_new_session=True,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                deadline = time.monotonic() + 20
                while not (Path(tmp) / "ready").exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                os.killpg(process.pid, signal.SIGTERM)
                _, stderr = process.communicate(timeout=20)
                marks = [
                    line.split("\t")
                    for line in (Path(tmp) / "logs/paired-measure-7.attempt-0.events.tsv").read_text().splitlines()
                ]
                self.assertEqual(
                    [(m[0], m[3], m[4]) for m in marks],
                    [
                        ("batch_start", "", ""),
                        ("payload_start", "", "first"),
                        ("payload_exit", "0", "first"),
                        ("payload_start", "", "srun"),
                        ("batch_signal", "", "TERM"),
                        ("payload_exit", str(payload_status), "srun"),
                        ("batch_exit", str(batch_status), ""),
                    ],
                )
                self.assertEqual(process.returncode, batch_status)
                self.assertEqual("Not starting later" in stderr, payload_status == 0)

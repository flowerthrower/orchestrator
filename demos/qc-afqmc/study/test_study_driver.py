from hashlib import sha256
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest

from plot_timings import pipeline_view

STUDY = Path(__file__).resolve().parent
SITE = """STUDY_PARTITION=test
STUDY_EQE_GRES=qpu:test:1
STUDY_NODE_CORES=72
STUDY_NODE_MEMORY_GB=160
STUDY_MAX_WALLTIME_MINUTES=10080
STUDY_MODULE_INIT=
STUDY_EMERALD_REGION=eu-north-1
"""


def plan(tmp, protocol, tools=None, **settings):
    """Return the driver's plan for a protocol as {stage: sbatch line} plus its full text."""
    root = Path(tmp) / "site"
    if not root.exists():
        root.mkdir()
        (root / "site.env").write_text(SITE)
        (root / "orchestrator").symlink_to(STUDY.parents[2])
    path = os.environ["PATH"] if tools is None else str(tools) + os.pathsep + os.environ["PATH"]
    env = {**os.environ, "STUDY_ROOT": str(root), "PATH": path, "STUDY_REHEARSAL": "0", **settings}
    text = subprocess.check_output(["bash", str(STUDY / "study.sh"), "plan", "runs/new", protocol], env=env, text=True)
    # bash quotes the comma of a dependency list and the brackets of a host list
    text = text.replace("\\,", ",").replace("\\[", "[").replace("\\]", "]")
    assert not (root / "runs").exists()
    return dict(line.split(": ", 1) for line in text.splitlines() if ": sbatch " in line), text


def quota_tools(tmp, ranks):
    """A partition of six 72-core nodes on which the account may use at most `ranks` cores."""
    tools = Path(tmp) / f"tools-{ranks}"
    tools.mkdir()
    (tools / "sinfo").write_text("#!/bin/sh\nprintf '%s\\n' 'n1 idle 2 36 200000' 'n2 idle 2 36 200000' "
                                 "'n3 allocated 2 36 200000' 'n4 allocated 2 36 200000' 'n5 mixed 2 36 200000' "
                                 "'n6 mixed 2 36 200000' 'n7 drained 2 36 200000' 'n8 idle 2 24 200000'\n")
    # Expands the host lists the tests use: "n1" and "n[1-2]".
    (tools / "scontrol").write_text('#!/bin/sh\n[ "$1 $2" = "show hostnames" ] || exit 99\n'
                                    'case "$3" in "n[1-2]") printf "n1\\nn2\\n";; *) printf "%s\\n" "$3";; esac\n')
    (tools / "sbatch").write_text(
        '#!/bin/sh\n[ "$1" = --test-only ] || exit 99\n'
        f'for arg do case "$arg" in --ntasks=*) [ "${{arg#*=}}" -le {ranks} ]; exit $?;; esac; done\nexit 1\n')
    for path in tools.iterdir():
        path.chmod(0o755)
    return tools


class StudyDriverTests(unittest.TestCase):
    def test_h2_single_device_plan_checks_both_eqe_batch_sizes(self):
        with TemporaryDirectory() as tmp:
            corpus = Path(tmp)
            manifest = json.dumps(dict(compilation="live-qdmi-eqe", devices={"eqe": {}},
                                       molecule={"molecule": "H2"}, native_circuits=[{}] * 2000)).encode()
            (corpus / "manifest.json").write_bytes(manifest)
            output = corpus / "paired-plan.json"
            command = [sys.executable, STUDY / "plan_paired_run.py", "--corpus", corpus, "--output", output,
                       "--fixed-batch-size", "100", "--shots-per-circuit", "100",
                       "--eqe-max-shots-per-circuit", "100", "--eqe-max-circuits", "2000",
                       "--eqe-max-shots-per-job"]
            rejected = subprocess.run([*command, "199999"], capture_output=True, text=True)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("must fit in one job", rejected.stderr)
            self.assertFalse(output.exists())
            subprocess.run([*command, "200000"], check=True, capture_output=True)
            plan = json.loads(output.read_text())
            self.assertEqual(plan["manifest_sha256"], sha256(manifest).hexdigest())
            self.assertEqual((plan["batch_sizes"], plan["shots_per_device"]), ([100] * 20, 200000))
            self.assertEqual(plan["limits"], {"eqe": dict(max_circuits=2000, max_shots_per_circuit=100,
                                                          max_shots_per_job=200000)})
            self.assertNotIn("offline_rehearsal", plan)

    def test_smoke_runs_the_stages_of_the_full_protocol_with_small_numbers(self):
        with TemporaryDirectory() as tmp:
            jobs, _ = plan(tmp, "h3plus-smoke")
            self.assertEqual(list(jobs), ["prepare", "eqe-measure", "emerald-measure", "eqe-propagate", "emerald-propagate"])
            self.assertIn("--partition=test --gres=qpu:test:1 --cpus-per-task=2", jobs["prepare"])
            self.assertIn("--shadows 16 --shots 100 --defer-validation --one-step-trial", jobs["prepare"])
            for arm in ("eqe", "emerald"):
                self.assertIn("--dependency=afterok:prepare --kill-on-invalid-dep=yes", jobs[arm + "-measure"])
                self.assertIn(f"--backend {arm} ", jobs[arm + "-measure"])
                self.assertIn("--walkers 4 --steps 2 --wait-seconds", jobs[arm + "-measure"])
                self.assertTrue(jobs[arm + "-measure"].endswith("--native-trace --capture-wire"))
                self.assertIn(f"--dependency=afterok:{arm}-measure --kill-on-invalid-dep=yes --nodes=2 --ntasks=4 "
                              "--ntasks-per-node=2", jobs[arm + "-propagate"])
            self.assertIn("--gres=qpu:test:1", jobs["eqe-measure"])
            self.assertNotIn("--gres", jobs["emerald-measure"] + jobs["eqe-propagate"])
            full, text = plan(tmp, "h3plus-full", quota_tools(tmp, 500))
            self.assertEqual(list(full), list(jobs))
            self.assertIn("20 batches of 100 circuits", text)
            # Smoke and full differ in numbers and in the wire capture of the smoke run only.
            strip = lambda line: " ".join(word for word in line.split() if not any(c.isdigit() for c in word)
                                          and word != "--capture-wire")
            for stage in ("prepare", "eqe-measure", "emerald-measure"):
                self.assertEqual(strip(jobs[stage]), strip(full[stage]))

    def test_h2_replay_waits_for_the_batches_and_propagation_for_the_qpu(self):
        with TemporaryDirectory() as tmp:
            jobs, text = plan(tmp, "h2-eqe-smoke")
            self.assertEqual(list(jobs), ["prepare", "eqe-measure", "eqe-single-measure", "eqe-propagate",
                                          "eqe-single-propagate"])
            self.assertNotIn("emerald", text.replace("STUDY_EMERALD", ""))
            self.assertIn("STUDY_AWS_BACKEND=none STUDY_MOLECULE=h2", text)
            self.assertNotIn("--one-step-trial", jobs["prepare"])
            self.assertIn("--cpus-per-task=1", jobs["prepare"])
            self.assertIn("--dependency=afterok:eqe-measure", jobs["eqe-single-measure"])
            self.assertIn("--backend eqe ", jobs["eqe-single-measure"])
            self.assertIn("--eqe-single-batch", jobs["eqe-single-measure"])
            self.assertNotIn("--eqe-single-batch", jobs["eqe-measure"])
            self.assertIn("--dependency=afterok:eqe-measure,afterany:eqe-single-measure", jobs["eqe-propagate"])
            self.assertIn("--dependency=afterok:eqe-single-measure --", jobs["eqe-single-propagate"])

    def test_queued_protocol_measures_three_arms_and_does_not_propagate(self):
        with TemporaryDirectory() as tmp:
            for protocol, circuits in (("h3plus-queued-smoke", 16), ("h3plus-queued-full", 2000)):
                with self.subTest(protocol=protocol):
                    jobs, text = plan(tmp, protocol)
                    # No shared preparation: each paired arm prepares for its own device in its own job.
                    self.assertEqual(list(jobs), ["eqe-measure", "emerald-measure", "eqe-single-measure"])
                    self.assertNotIn("Propagation", text)
                    self.assertIn("submitted before its first is collected", text)
                    for arm in ("eqe", "emerald"):
                        self.assertNotIn("--dependency", jobs[arm + "-measure"])
                        self.assertIn("--cpus-per-task=2", jobs[arm + "-measure"])
                        self.assertIn(f"{arm}-measure settings: STUDY_CORPUS={Path(tmp).resolve()}/site/runs/new/corpus-{arm} "
                                      f"STUDY_PREPARE_DEVICE={arm} STUDY_PREPARE_ARGS=--shadows {circuits} --shots 100 "
                                      "--defer-validation --one-step-trial\n", text)
                    # The single job reuses the circuits of the EQE1 arm and prepares nothing.
                    self.assertIn(f"eqe-single-measure settings: STUDY_CORPUS={Path(tmp).resolve()}/site/runs/new/corpus-eqe\n", text)
                    self.assertNotIn("--cpus-per-task", jobs["eqe-single-measure"])
                    # The single job waits for the EQE1 batches alone, not for Emerald.
                    self.assertIn("--dependency=afterok:eqe-measure --kill-on-invalid-dep=yes", jobs["eqe-single-measure"])
                    self.assertIn("--eqe-single-batch", jobs["eqe-single-measure"])
                    self.assertNotIn("--eqe-single-batch", jobs["eqe-measure"] + jobs["emerald-measure"])
                    for stage in ("eqe-measure", "emerald-measure", "eqe-single-measure"):
                        self.assertIn("--submit-first --waiting device --wait-seconds", jobs[stage])
                    self.assertNotIn("--gres", jobs["emerald-measure"])
                    self.assertIn("--gres=qpu:test:1", jobs["eqe-single-measure"])
            # The paired protocols keep submitting one batch at a time and polling from the study.
            jobs, _ = plan(tmp, "h3plus-smoke")
            self.assertNotIn("--submit-first", "".join(jobs.values()))
            self.assertNotIn("--waiting", "".join(jobs.values()))
            jobs, text = plan(tmp, "h3plus-queued-smoke", STUDY_REHEARSAL="1")
            self.assertEqual(list(jobs), ["eqe-measure", "eqe-single-measure"])
            # The paired protocols keep their shared preparation job.
            jobs, text = plan(tmp, "h3plus-smoke")
            self.assertEqual(list(jobs)[:3], ["prepare", "eqe-measure", "emerald-measure"])
            self.assertNotIn("settings:", text)
            self.assertIn("--dependency=afterok:prepare --kill-on-invalid-dep=yes", jobs["eqe-measure"])

    def test_production_layout_uses_the_fewest_nodes_for_the_fewest_waves(self):
        with TemporaryDirectory() as tmp:
            tools = quota_tools(tmp, 180)
            for protocol, other in (("h3plus-full", "emerald"), ("h2-eqe-full", "eqe-single")):
                with self.subTest(protocol=protocol):
                    jobs, text = plan(tmp, protocol, tools)
                    self.assertIn("--shadows 2000 --shots 100 --defer-validation", jobs["prepare"])
                    self.assertIn("--time=1-00:00:00", jobs["prepare"])
                    # 180 cores allow seven waves of walkers. 172 ranks need as many waves and leave cores free.
                    for arm in ("eqe", other):
                        self.assertIn("--nodes=3 --ntasks=172 --ntasks-per-node=72 --mem=160G --time=3840",
                                      jobs[arm + "-propagate"])
                        self.assertIn("--walkers 1200 --steps 600", jobs[arm + "-measure"])
                        self.assertIn("--time=2-00:00:00", jobs[arm + "-measure"])
                        self.assertNotIn("--capture-wire", jobs[arm + "-measure"])
                    self.assertIn("--wait-seconds 21600 --native-trace", jobs["eqe-measure"])
                    self.assertIn("--wait-seconds 86400 --native-trace", jobs[other + "-measure"])
            # With every core available one wave per walker ensemble is not reachable on six nodes:
            # three waves on 400 ranks need six nodes, and no more ranks than that are requested.
            jobs, _ = plan(tmp, "h3plus-full", quota_tools(tmp, 10000))
            self.assertIn("--nodes=6 --ntasks=400 --ntasks-per-node=72 --mem=160G --time=1680", jobs["eqe-propagate"])

    def test_excluded_nodes_leave_the_layout_and_every_job(self):
        with TemporaryDirectory() as tmp:
            tools = quota_tools(tmp, 10000)
            # Six usable nodes allow three waves on 400 ranks. Without n1 and n2 four nodes (288 cores)
            # remain: five waves, for which 240 ranks suffice.
            jobs, _ = plan(tmp, "h3plus-full", tools, STUDY_EXCLUDE_NODES="n[1-2]")
            self.assertIn("--nodes=4 --ntasks=240 --ntasks-per-node=72 --mem=160G --time=2760", jobs["eqe-propagate"])
            for stage, line in jobs.items():
                with self.subTest(stage=stage):
                    self.assertIn("--partition=test --exclude=n[1-2] ", line)
            jobs, _ = plan(tmp, "h3plus-smoke")
            self.assertTrue(all("--exclude" not in line for line in jobs.values()))

    def test_aws_task_events_are_matched_by_task_arn_or_uuid(self):
        from braket_timestamps import arms, match, plain
        from decimal import Decimal

        first = "arn:aws:braket:eu-north-1:1:quantum-task/aaaa-1111"
        second = "arn:aws:braket:eu-north-1:1:quantum-task/bbbb-2222"
        rows = [{"taskArn": first, "status": "QUEUED", "time": Decimal("1797268618739")},
                {"id": "aaaa-1111", "status": "COMPLETED"},
                {"event": {"detail": f'{{"quantumTaskArn": "{second}"}}'}, "status": "CREATED"},
                {"taskArn": "arn:aws:braket:eu-north-1:1:quantum-task/other", "status": "QUEUED"}]
        found = match([plain(row) for row in rows], [first, second])
        self.assertEqual([row["status"] for row in found[first]], ["QUEUED", "COMPLETED"])
        self.assertEqual([row["status"] for row in found[second]], ["CREATED"])
        self.assertEqual(found[first][0]["time"], 1797268618739)
        with TemporaryDirectory() as tmp:
            for arm in ("h3plus-smoke/emerald", "h3plus-smoke/eqe", "h3plus-control/control/emerald/01/traced",
                        "h3plus-control/control/eqe/01/traced"):
                (Path(tmp) / arm).mkdir(parents=True)
                (Path(tmp) / arm / "accepted-jobs.jsonl").write_text("")
            self.assertEqual([str(path.relative_to(tmp)) for path in arms(Path(tmp))],
                             ["h3plus-control/control/emerald/01/traced", "h3plus-smoke/emerald"])

    def test_control_job_holds_two_circuits(self):
        # One circuit would reach Braket as a task of another kind than the batches of a measurement.
        with TemporaryDirectory() as tmp:
            jobs, _ = plan(tmp, "h3plus-control")
            self.assertEqual(list(jobs), ["prepare", "eqe-control", "emerald-control"])
            self.assertIn("--shadows 2 --shots 100", jobs["prepare"])
        self.assertIn("--limit 2 --batch-size 2", (STUDY / "measure.sbatch").read_text())

    def test_rehearsal_and_recovery_drill(self):
        with TemporaryDirectory() as tmp:
            jobs, text = plan(tmp, "h3plus-recovery")
            self.assertEqual(list(jobs), ["prepare", "eqe-measure", "emerald-measure"])
            self.assertIn("2 batches of 4 circuits", text)
            self.assertNotIn("--capture-wire", text)
            jobs, text = plan(tmp, "smoke", STUDY_REHEARSAL="1")
            self.assertNotIn("--gres", text)
            self.assertNotIn("--native-trace", text)
            self.assertNotIn("--trace-control", text)
            self.assertNotIn("--defer-validation", text)
            self.assertEqual(text.count("prepare: sbatch"), 3)
            # The simulator behind the Emerald arm keeps no job to find again.
            self.assertEqual(text.count("emerald-measure: sbatch"), 1)
            refused = subprocess.run(["bash", str(STUDY / "study.sh"), "plan", "runs/new", "h3plus-full"],
                                     env={**os.environ, "STUDY_ROOT": tmp + "/site", "STUDY_REHEARSAL": "1"},
                                     capture_output=True, text=True)
            self.assertEqual(refused.returncode, 2)

    def test_pause_probe_tells_a_waiting_device_from_a_probe_that_cannot_run(self):
        from mqt.core.qdmi import Job

        from preflight_probe import pause

        class Site:
            name = staticmethod(lambda: "QB48")

        class Device:
            def __init__(self, clock, waits, status=Job.Status.DONE):
                self.clock, self.waits, self.programs, self.status = clock, list(waits), [], status

            sites = staticmethod(lambda: [Site])

            def submit_job(self, programs, _format, num_shots):
                device = self
                device.programs.append((json.loads(programs[0]), num_shots))

                class Sent:
                    @staticmethod
                    def wait(_timeout):
                        device.clock[0] += device.waits.pop(0)
                        return True

                    check = staticmethod(lambda: device.status)
                return Sent

        import io
        from contextlib import redirect_stdout
        from unittest import mock

        for waits, code, words in (([4, 5, 6, 4], 0, "took 4.0, 5.0, 6.0, 4.0 s"), ([4, 5, 400, 4], 1, "waited more than 30 s")):
            with self.subTest(waits=waits):
                clock = [0.0]
                device = Device(clock, waits)
                text = io.StringIO()
                with mock.patch("preflight_probe.time.monotonic", lambda: clock[0]), redirect_stdout(text):
                    result = pause(device=device, sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
                self.assertEqual(result, code, text.getvalue())
                self.assertIn(words, text.getvalue())
                self.assertEqual(len(device.programs), 4)
                self.assertEqual(device.programs[0], ({"name": "main", "instructions": [
                    {"name": "prx", "locus": ["QB48"], "args": {"angle": math.pi / 2, "phase": 0.0}},
                    {"name": "measure", "locus": ["QB48"], "args": {"key": "c_1_0_0"}}]}, 10))

        # A job that the device ends as failed is not reported as a ten-minute wait.
        clock, text = [0.0], io.StringIO()
        device = Device(clock, [3], Job.Status.FAILED)
        with mock.patch("preflight_probe.time.monotonic", lambda: clock[0]), redirect_stdout(text):
            self.assertEqual(pause(device=device, sleep=lambda seconds: None), 1)
        self.assertIn("ended as FAILED after 3.0 s", text.getvalue())
        self.assertNotIn("ten minutes", text.getvalue())

        class Broken:
            sites = staticmethod(lambda: (_ for _ in ()).throw(RuntimeError("no session")))

        text = io.StringIO()
        with redirect_stdout(text):
            self.assertEqual(pause(device=Broken), 2)
        self.assertIn("was not tested for waits", text.getvalue())

    def test_terminated_batch_shell_records_the_status_of_its_payload(self):
        script = """set -euo pipefail
study=$1; export SLURM_JOB_ID=7
source "$2/slurm-stage.sh"
study_stage_start measure
study_stage_command --label first true
study_stage_command --label srun bash -c 'trap "sleep 0.2; exit $1" TERM; echo ready > "$2/ready"; sleep 30 & wait $!' x "$3" "$1"
study_stage_command --label later true
"""
        for payload_status, batch_status in ((7, 7), (0, 143)):
            with self.subTest(payload_status=payload_status), TemporaryDirectory() as tmp:
                (Path(tmp) / "logs").mkdir()
                # Slurm signals the batch shell together with its payload.
                process = subprocess.Popen(["bash", "-c", script, "stage", tmp, str(STUDY), str(payload_status)],
                                           start_new_session=True, stderr=subprocess.PIPE, text=True)
                deadline = time.monotonic() + 20
                while not (Path(tmp) / "ready").exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                os.killpg(process.pid, signal.SIGTERM)
                _, stderr = process.communicate(timeout=20)
                marks = [line.split("\t") for line in (Path(tmp) / "logs/paired-measure-7.attempt-0.events.tsv").read_text().splitlines()]
                self.assertEqual([(m[0], m[3], m[4]) for m in marks],
                                 [("batch_start", "", ""), ("payload_start", "", "first"), ("payload_exit", "0", "first"),
                                  ("payload_start", "", "srun"), ("batch_signal", "", "TERM"),
                                  ("payload_exit", str(payload_status), "srun"), ("batch_exit", str(batch_status), "")])
                self.assertEqual(process.returncode, batch_status)
                self.assertEqual("Not starting later" in stderr, payload_status == 0)

    def test_batch_display_uses_node_elapsed_time_when_wall_clock_moves(self):
        with TemporaryDirectory() as tmp:
            pair = Path(tmp)
            first = dict(unix_ns=3_000_000_000, node_uptime_s=1.00)
            last = dict(unix_ns=2_000_000_000, node_uptime_s=1.25, exit_code=0)
            attempt = dict(stage="measure", restart=0, controller_times_utc={}, payloads=[],
                           events=dict(batch_start=first, batch_exit=last))
            job = dict(job_id="1", accounting=[], submission={}, attempts=[attempt])
            (pair / "eqe-pipeline.json").write_text(json.dumps({"jobs": [job]}))
            stage = dict(slurm_job_id="1", unix_ns=3_000_000_000, monotonic_ns=1_000_000_000)
            data = pipeline_view(pair / "eqe", stage, [], {}, None, None, measurement_native=False)
            batch, = data["jobs"][0]["rows"]
            self.assertEqual((batch["name"], batch["elapsed_ms"], batch["end"] - batch["start"]),
                             ("Batch script", 250, 250))


if __name__ == "__main__":
    unittest.main()

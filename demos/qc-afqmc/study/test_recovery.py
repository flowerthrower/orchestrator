from hashlib import sha256
import json
from math import pi
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import numpy as np

from offline_device import sample

STUDY = Path(__file__).resolve().parent
sys.path[:0] = [str(STUDY.parent), str(STUDY.parent / "upstream/examples/hybrid_quantum_algorithms/Quantum_Monte_Carlo_Chemistry")]


def corpus(root, circuits=6):
    """Write IQM JSON payloads in which circuit i flips QB1 when i is odd and QB2 when i is a multiple of 3."""
    root.mkdir()
    artifacts, records = [], []
    for index in range(circuits):
        flips = [name for name, on in (("QB1", index % 2), ("QB2", index % 3 == 0)) if on]
        instructions = [{"name": "prx", "locus": [name], "args": {"angle": pi, "phase": 0.0}} for name in flips]
        instructions.append({"name": "measure", "locus": ["QB1", "QB2"], "args": {"key": "m"}})
        raw = json.dumps({"name": f"shadow_{index}", "instructions": instructions}).encode()
        (root / f"shadow_{index}.json").write_bytes(raw)
        artifacts.append(dict(file=f"shadow_{index}.json", sha256=sha256(raw).hexdigest(), format="IQM_JSON",
                              result_layout=None))
        records.append(dict(index=index, gates=[["prx", [0], [pi, 0.0]]] * len(flips)))
    manifest = dict(molecule={"molecule": "H2", "num_qubits": 2}, shots=20, seed=11, Q_save=[None] * circuits,
                    validation="post-run", native_circuits=records, artifacts={"eqe": artifacts},
                    devices={"eqe": dict(device_id="iqm.default", mapping_names=["QB1", "QB2"])})
    (root / "manifest.json").write_text(json.dumps(manifest))
    return ["".join(str(int(bit)) for bit in (index % 2, index % 3 == 0)) for index in range(circuits)]


def measure(root, output, *options, faults="", expect=0):
    env = {**os.environ, "STUDY_OFFLINE_FAULTS": faults, "STUDY_RETRIEVAL_BACKOFF_SECONDS": "0.01"}
    done = subprocess.run([sys.executable, str(STUDY / "run_precompiled.py"), "--simulate", "--backend", "eqe",
                           "--corpus", str(root), "--output", str(output), "--orchestrator", str(STUDY),
                           "--batch-size", "2", "--walkers", "2", "--steps", "2", "--wait-seconds", "60", *options],
                          env=env, capture_output=True, text=True)
    if done.returncode != expect:
        raise AssertionError(f"exit {done.returncode}, expected {expect}:\n{done.stderr[-2000:]}")
    return done


def events(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def names(path):
    return [row.get("name", row["event"]) for row in events(path)]


class RecoveryTests(unittest.TestCase):
    def test_offline_sampler_returns_the_drivers_bit_order(self):
        rng = np.random.default_rng(0)
        flip = lambda *locus: {"name": "prx", "locus": list(locus), "args": {"angle": pi, "phase": 0.3}}
        read = {"name": "measure", "locus": ["QB1", "QB2", "QB3"], "args": {}}
        payload = json.dumps({"instructions": [flip("QB1"), flip("QB3"), read]})
        # The driver's strings end with the first measured qubit.
        self.assertEqual(sample(payload, ["QB1", "QB2", "QB3"], 9, rng), {"101": 9})
        payload = json.dumps({"instructions": [flip("QB2"), {"name": "measure", "locus": ["QB2", "QB3"], "args": {}}]})
        self.assertEqual(sample(payload, ["QB1", "QB2", "QB3"], 9, rng), {"01": 9})
        half = {"name": "prx", "locus": ["QB1"], "args": {"angle": pi / 2, "phase": 0.0}}
        back = {"name": "prx", "locus": ["QB1"], "args": {"angle": pi / 2, "phase": pi}}
        entangle = [half, {"name": "cz", "locus": ["QB1", "QB2"], "args": {}}, back]
        payload = json.dumps({"instructions": [flip("QB2"), *entangle, {"name": "measure", "locus": ["QB1", "QB2"], "args": {}}]})
        # With QB2 set, the CZ turns the two opposite half rotations of QB1 into a full flip.
        self.assertEqual(sample(payload, ["QB1", "QB2"], 9, rng), {"11": 9})

    def test_invalid_walker_weight_keeps_the_other_walkers(self):
        import qmc

        class Trial:
            E_shift = 0.0

            @staticmethod
            def compute_trial_energy(_prop):
                return 0j

        class Comm:
            rank, size = 0, 1
            bcast = staticmethod(lambda value, root=0: value)
            gather = staticmethod(lambda value, root=0: [value])

        def step(_dtau, _trial, walker, weight, *_):
            draw = np.random.random()
            # The second walker of the shadow ensemble breaks at its third step.
            return draw, walker, float("nan") if walker[0] == 1 and weight < 0.3 else weight / 2

        original = qmc.cqa_imag_time_propogator, qmc.imag_time_propogator
        qmc.imag_time_propogator = lambda dtau, trial, walker, weight, prop, shift: step(dtau, trial, np.array([0]), weight)
        try:
            results = []
            for _ in range(2):
                Comm.calls = -1

                def shadow(dtau, trial, walker, weight, shift):
                    if weight == 1.0:
                        Comm.calls += 1
                    return step(dtau, trial, np.array([Comm.calls]), weight)

                qmc.cqa_imag_time_propogator = shadow
                results.append(qmc.mpi_afqmc(Comm, (3, 5, 4, 0.005, Trial, Trial, None, np.zeros(1)), walker_seed=7))
        finally:
            qmc.cqa_imag_time_propogator, qmc.imag_time_propogator = original
        energies, weights, classical_energies, classical_weights = results[0]
        self.assertEqual((energies.shape, classical_weights.shape), ((3, 5), (3, 4)))
        self.assertTrue(np.isfinite(weights[[0, 2]]).all() and np.isfinite(classical_weights).all())
        self.assertEqual(weights[1].tolist()[:3], [1.0, 0.5, 0.25])
        self.assertTrue(np.isnan(weights[1, 3:]).all())
        # Seeded per walker: a second run draws the same numbers.
        np.testing.assert_array_equal(energies, results[1][0])
        np.testing.assert_array_equal(classical_energies, results[1][2])

    def test_stopped_propagation_continues_from_its_checkpoints_with_the_same_numbers(self):
        from contextlib import redirect_stdout
        from io import StringIO

        import qmc

        class Trial:
            E_shift = 0.0

            @staticmethod
            def compute_trial_energy(_prop):
                return 0j

        class Comm:
            rank, size = 0, 1
            bcast = staticmethod(lambda value, root=0: value)
            gather = staticmethod(lambda value, root=0: [value])

        class Stopped(Exception):
            pass

        calls = dict(made=0, stop_at=None)

        def step(_dtau, _trial, walker, weight, *_):
            calls["made"] += 1
            if calls["made"] == calls["stop_at"]:
                raise Stopped
            # One normal draw per step: NumPy keeps a second, unused one that a checkpoint must carry.
            draw = np.random.normal()
            return draw + walker[0], walker + draw, weight * (0.9 + 0.1 * np.random.random())

        def run(stop_at=None, **options):
            calls.update(made=0, stop_at=stop_at)
            with redirect_stdout(StringIO()) as printed:
                result = qmc.mpi_afqmc(Comm, (3, 5, 4, 0.005, Trial, Trial, None, np.zeros(1)), walker_seed=7, **options)
            return result, printed.getvalue()

        original = qmc.cqa_imag_time_propogator, qmc.imag_time_propogator
        qmc.cqa_imag_time_propogator = step
        qmc.imag_time_propogator = step
        timings = os.environ.pop("AFQMC_WALKER_TIMINGS", None)
        try:
            with TemporaryDirectory() as tmp:
                straight, _ = run()
                self.assertEqual(calls["made"], 3 * 5 + 3 * 4)
                saved = dict(checkpoints=Path(tmp) / "checkpoints", checkpoint_tag="measurements", checkpoint_seconds=0)
                # The first call stops in the second shadow walker, the next in the first classical one.
                self.assertRaises(Stopped, run, 8, **saved)
                self.assertRaises(Stopped, run, 12, **saved)
                os.environ["AFQMC_WALKER_TIMINGS"] = str(Path(tmp) / "walkers.json")
                resumed, printed = run(**saved)
                # 7 and 11 steps were kept; the last call computes only the rest.
                self.assertEqual(calls["made"], 27 - 7 - 11)
                for expected, actual in zip(straight, resumed, strict=True):
                    np.testing.assert_array_equal(expected, actual)
                self.assertIn("Rank 0: shadow walker 2 of 3 is finished from its checkpoint", printed)
                self.assertIn("Rank 0: classical walker 1 of 3 continues at step 4 of 4 from its checkpoint", printed)
                self.assertIn("Rank 0: classical walker 1 of 3, finished after", printed)
                samples = json.loads((Path(tmp) / "walkers.json").read_text())[0]["samples"]
                earlier = {name: [s["earlier_calls"] for s in samples if s["ensemble"] == name]
                           for name in ("shadow", "classical")}
                self.assertEqual(earlier, {"shadow": [1, 2, 1], "classical": [1, 0, 0]})
                self.assertTrue(all(s["earlier_elapsed_ns"] > 0 for s in samples if s["earlier_calls"]))
                # Finished walkers come back from disk: nothing is computed, nothing differs.
                again, _ = run(**saved)
                self.assertEqual(calls["made"], 0)
                np.testing.assert_array_equal(straight[0], again[0])
                with self.assertRaisesRegex(ValueError, "belongs to another propagation"):
                    run(**{**saved, "checkpoint_tag": "other measurements"})
                with self.assertRaisesRegex(ValueError, "need a walker seed"):
                    qmc.mpi_afqmc(Comm, (3, 5, 4, 0.005, Trial, Trial, None, np.zeros(1)), checkpoints=Path(tmp) / "x")
        finally:
            qmc.cqa_imag_time_propogator, qmc.imag_time_propogator = original
            os.environ.pop("AFQMC_WALKER_TIMINGS", None)
            if timings is not None:
                os.environ["AFQMC_WALKER_TIMINGS"] = timings

    def test_interrupted_run_restores_reattaches_and_submits_only_what_is_missing(self):
        with TemporaryDirectory() as tmp:
            root, run = Path(tmp) / "corpus", Path(tmp) / "run"
            expected = corpus(root)
            measure(root, run, "--stop-after-accept", "1", expect=75)
            # One file per collected batch, not one per circuit.
            self.assertEqual(sorted(p.name for p in run.glob("raw-counts-*")), ["raw-counts-batch-0000.json"])
            saved = json.loads((run / "raw-counts-batch-0000.json").read_text())
            self.assertEqual((saved["first_program"], saved["job_id"], len(saved["counts"])), (0, "offline-0000", 2))
            self.assertFalse((run / "measurements.json").exists())
            first = events(run / "measure.jsonl")
            self.assertEqual([row["error_type"] for row in first if row["event"] == "measurement_failed"], ["SystemExit"])
            refused = measure(root, run, expect=2)
            self.assertIn("already holds a measurement", refused.stderr)
            self.assertIn("different batch schedule", measure(root, run, "--resume", "--batch-size", "3", expect=2).stderr)
            measure(root, run, "--resume")
            second = names(run / "measure.resume-1.jsonl")
            self.assertEqual((second.count("batch_restored"), second.count("reattach_start"), second.count("submission_start")),
                             (1, 1, 1))
            result = json.loads((run / "measurements.json").read_text())
            self.assertEqual(result["output"], [{bits: 20} for bits in expected])
            self.assertEqual((result["qdmi_jobs"], result["resumed_attempts"]), (3, 1))
            receipts = events(run / "accepted-jobs.jsonl")
            self.assertEqual([r["job_id"] for r in receipts], ["offline-0000", "offline-0001", "offline-0002"])
            self.assertEqual([r["first_program"] for r in receipts], [0, 2, 4])
            self.assertIn("nothing to resume", measure(root, run, "--resume", expect=2).stderr)

    def test_cut_off_receipt_finds_its_job_or_sends_the_batch_again(self):
        for keep, jobs in ((40, 2), (12, 3)):  # with and without the complete job ID
            with self.subTest(kept_characters=keep), TemporaryDirectory() as tmp:
                root, run = Path(tmp) / "corpus", Path(tmp) / "run"
                corpus(root, 6)
                measure(root, run, "--batch-size", "2", "--stop-after-accept", "1", expect=75)
                receipts = run / "accepted-jobs.jsonl"
                first, second = receipts.read_text().splitlines()
                self.assertTrue(second.startswith('{"job_id": "offline-0001"'))
                receipts.write_text(first + "\n" + second[:keep])
                resumed = measure(root, run, "--batch-size", "2", "--resume")
                self.assertIn("was cut off", resumed.stderr)
                self.assertEqual((run / "cut-off-receipt.resume-1.txt").read_text(), second[:keep] + "\n")
                self.assertEqual(len(list((run / "offline-jobs").glob("offline-*.json"))), jobs + 1)
                self.assertEqual(len(events(receipts)), 3)
                self.assertEqual(json.loads((run / "measurements.json").read_text())["qdmi_jobs"], 3)
                self.assertFalse(list(run.glob("*.tmp")))

    def test_unreadable_saved_histogram_is_collected_again(self):
        with TemporaryDirectory() as tmp:
            root, run = Path(tmp) / "corpus", Path(tmp) / "run"
            corpus(root, 6)
            measure(root, run, "--batch-size", "2", "--stop-after-accept", "1", expect=75)
            intact = (run / "raw-counts-batch-0000.json").read_text()
            (run / "raw-counts-batch-0000.json").write_text(intact[: len(intact) // 2])
            measure(root, run, "--batch-size", "2", "--resume")
            self.assertEqual((run / "raw-counts-batch-0000.json").read_text(), intact)
            names = [event["event"] for event in events(run / "measure.resume-1.jsonl")]
            self.assertIn("saved_counts_unreadable", names)
            self.assertEqual(names.count("reattach_start"), 2)
            self.assertEqual(len(events(run / "accepted-jobs.jsonl")), 3)

    def test_batch_saved_by_an_earlier_version_is_restored_from_its_circuit_files(self):
        with TemporaryDirectory() as tmp:
            root, run = Path(tmp) / "corpus", Path(tmp) / "run"
            expected = corpus(root, 4)
            measure(root, run, "--stop-after-accept", "1", expect=75)
            batch = run / "raw-counts-batch-0000.json"
            for index, raw in enumerate(json.loads(batch.read_text())["counts"]):
                (run / f"raw-counts-{index:04d}.json").write_text(json.dumps(raw))
            batch.unlink()
            measure(root, run, "--resume")
            self.assertEqual(names(run / "measure.resume-1.jsonl").count("batch_restored"), 1)
            self.assertEqual(json.loads((run / "measurements.json").read_text())["output"], [{bits: 20} for bits in expected])

    def test_every_batch_is_queued_before_the_first_is_collected(self):
        with TemporaryDirectory() as tmp:
            root, run = Path(tmp) / "corpus", Path(tmp) / "run"
            expected = corpus(root)
            measure(root, run, "--submit-first", "--waiting", "device")
            rows = events(run / "measure.jsonl")
            order = [row["event"] for row in rows if row["event"] in (
                "submission_accepted", "submission_phase_end", "collection_start", "collection_end")]
            self.assertEqual(order, ["submission_accepted"] * 3 + ["submission_phase_end"] + ["collection_start", "collection_end"] * 3)
            # Every record of the one-at-a-time run is still written for every batch, and the save has its own.
            per_batch = ("device_availability", "submission_start", "submission_return", "submission_accepted", "collection_start",
                         "terminal_observed", "batch_counts_received", "batch_counts_saved", "collection_end")
            for name in per_batch:
                self.assertEqual([row["first_program"] for row in rows if row["event"] == name and "first_program" in row],
                                 [0, 2, 4], name)
            start = next(row for row in rows if row["event"] == "measurement_start")
            self.assertEqual((start["submission"], start["polling_policy"], start["poll_interval_seconds"]),
                             ("all-first", "device-wait", None))
            seen = names(run / "measure.jsonl")
            self.assertEqual((seen.count("job.wait()"), seen.count("time.sleep()")), (3, 0))
            self.assertEqual([row["poll_count"] for row in rows if row["event"] == "terminal_observed"], [None] * 3)
            self.assertEqual(json.loads((run / "measurements.json").read_text())["output"], [{bits: 20} for bits in expected])
            self.assertEqual([r["first_program"] for r in events(run / "accepted-jobs.jsonl")], [0, 2, 4])
            sequential = Path(tmp) / "sequential"
            measure(root, sequential)
            start = next(row for row in events(sequential / "measure.jsonl") if row["event"] == "measurement_start")
            self.assertEqual((start["submission"], start["polling_policy"]), ("one-at-a-time", "foreground-fixed-delay"))
            self.assertNotIn("submission_phase_end", names(sequential / "measure.jsonl"))

    def test_audit_covers_a_queued_run_without_propagation(self):
        import audit

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            corpus(root / "corpus")
            for name, options in (("queued", ("--submit-first", "--waiting", "device")), ("one-at-a-time", ())):
                with self.subTest(run=name):
                    measure(root / "corpus", root / name, *options)
                    ids = [row["job_id"] for row in events(root / name / "accepted-jobs.jsonl")]
                    facts = {"backend": "eqe", "run": root / name, "pipeline": {"jobs": []}, "ids": ids, "total": 6,
                             "result": json.loads((root / name / "measurements.json").read_text())}
                    missing, checked = audit.timing_coverage(root, name, facts, None, True, False)
                    self.assertEqual(missing, [])
                    self.assertIn("saving the counts of every batch", checked)
                    self.assertEqual("every batch queued before the first collection" in checked, name == "queued")
                    self.assertNotIn("MPI ranks, nodes and collectives", checked)

    def test_queued_run_stopped_between_submissions_finds_its_jobs_and_sends_the_rest(self):
        with TemporaryDirectory() as tmp:
            root, run = Path(tmp) / "corpus", Path(tmp) / "run"
            expected = corpus(root)
            queued = ("--submit-first", "--waiting", "device")
            measure(root, run, *queued, "--stop-after-accept", "1", expect=75)
            # Two jobs are accepted and nothing is collected.
            self.assertEqual(len(events(run / "accepted-jobs.jsonl")), 2)
            self.assertFalse(list(run.glob("raw-counts-*")))
            measure(root, run, *queued, "--resume")
            second = events(run / "measure.resume-1.jsonl")
            order = [(row["event"], row.get("first_program")) for row in second if row["event"] in (
                "submission_accepted", "submission_phase_end", "reattach_start", "collection_end")]
            self.assertEqual(order, [("submission_accepted", 4), ("submission_phase_end", None), ("reattach_start", 0),
                                     ("collection_end", 0), ("reattach_start", 2), ("collection_end", 2), ("collection_end", 4)])
            self.assertEqual([r["job_id"] for r in events(run / "accepted-jobs.jsonl")],
                             ["offline-0000", "offline-0001", "offline-0002"])
            self.assertEqual(json.loads((run / "measurements.json").read_text())["output"], [{bits: 20} for bits in expected])

    def test_queued_job_given_up_by_the_provider_is_sent_again_and_keeps_the_receipts_in_batch_order(self):
        with TemporaryDirectory() as tmp:
            root, run = Path(tmp) / "corpus", Path(tmp) / "run"
            expected = corpus(root)
            queued = ("--submit-first", "--waiting", "device")
            failed = measure(root, run, *queued, faults="failed:1", expect=1)
            self.assertIn("offline-0001 ended with status FAILED", failed.stderr)
            self.assertEqual(len(events(run / "accepted-jobs.jsonl")), 3)
            measure(root, run, *queued, "--resume", faults="failed:1")
            self.assertEqual([(r["first_program"], r["job_id"]) for r in events(run / "accepted-jobs.jsonl")],
                             [(0, "offline-0000"), (2, "offline-0003"), (4, "offline-0002")])
            self.assertEqual([r["job_id"] for r in events(run / "failed-jobs.jsonl")], ["offline-0001"])
            self.assertEqual(json.loads((run / "measurements.json").read_text())["output"], [{bits: 20} for bits in expected])

    def test_failed_driver_wait_is_repeated(self):
        with TemporaryDirectory() as tmp:
            root, run = Path(tmp) / "corpus", Path(tmp) / "run"
            expected = corpus(root, 2)
            measure(root, run, "--waiting", "device", faults="check:0:2")
            seen = names(run / "measure.jsonl")
            self.assertEqual((seen.count("poll_error"), seen.count("job.wait()")), (2, 3))
            self.assertEqual(json.loads((run / "measurements.json").read_text())["output"], [{bits: 20} for bits in expected])

    def test_attempt_that_recorded_nothing_can_start_again(self):
        with TemporaryDirectory() as tmp:
            root, run = Path(tmp) / "corpus", Path(tmp) / "run"
            corpus(root, 4)
            (run / "circuits").mkdir(parents=True)
            (run / "measure.lock").write_text("Slurm job 1 on node, process 2\n")
            (run / "circuits" / "stale").symlink_to(root / "missing")
            measure(root, run)
            self.assertTrue((run / "measurements.json").is_file())

    def test_second_process_on_one_arm_is_refused(self):
        import fcntl

        with TemporaryDirectory() as tmp:
            root, run = Path(tmp) / "corpus", Path(tmp) / "run"
            corpus(root, 4)
            measure(root, run, "--stop-after-accept", "0", expect=75)
            self.assertIn("process", (run / "measure.lock").read_text())
            with (run / "measure.lock").open("a+") as held:
                fcntl.flock(held, fcntl.LOCK_EX)
                refused = measure(root, run, "--resume", expect=2)
                self.assertIn("Another measurement process", refused.stderr)
                self.assertIn("Slurm job none on", refused.stderr)
                self.assertFalse((run / "measure.resume-1.jsonl").exists())
            measure(root, run, "--resume")
            self.assertEqual(len(events(run / "accepted-jobs.jsonl")), 2)

    def test_job_given_up_by_the_provider_is_set_aside_and_sent_once_more(self):
        with TemporaryDirectory() as tmp:
            root, run = Path(tmp) / "corpus", Path(tmp) / "run"
            expected = corpus(root, 4)
            failed = measure(root, run, faults="failed:1", expect=1)
            self.assertIn("offline-0001 ended with status FAILED", failed.stderr)
            measure(root, run, "--resume", faults="failed:1")
            self.assertEqual([r["job_id"] for r in events(run / "accepted-jobs.jsonl")], ["offline-0000", "offline-0002"])
            self.assertEqual([(r["job_id"], r["status"]) for r in events(run / "failed-jobs.jsonl")], [("offline-0001", "FAILED")])
            self.assertIn("reattached_job_failed", names(run / "measure.resume-1.jsonl"))
            self.assertEqual(json.loads((run / "measurements.json").read_text())["output"], [{bits: 20} for bits in expected])

    def test_transient_status_and_download_errors_do_not_end_the_run(self):
        with TemporaryDirectory() as tmp:
            root, run = Path(tmp) / "corpus", Path(tmp) / "run"
            expected = corpus(root, 2)
            measure(root, run, faults="check:0:2,counts:0:3")
            seen = names(run / "measure.jsonl")
            self.assertEqual((seen.count("poll_error"), seen.count("retrieval_error")), (2, 3))
            self.assertEqual(json.loads((run / "measurements.json").read_text())["output"], [{bits: 20} for bits in expected])
            again = Path(tmp) / "again"
            lost = measure(root, again, faults="counts:0", expect=1)
            self.assertIn("injected download failure", lost.stderr)
            self.assertEqual(len(events(again / "accepted-jobs.jsonl")), 1)
            measure(root, again, "--resume")
            self.assertEqual(names(again / "measure.resume-1.jsonl").count("submission_start"), 0)


if __name__ == "__main__":
    unittest.main()

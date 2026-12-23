import json
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import unittest
from unittest import mock
from unittest.mock import patch
from subprocess import CompletedProcess

from plot_timings import Span, make_report, native_forest, summarize_stages
from run_precompiled import decode_counts
from trace_control import observation, preparation_control


class TraceControlTests(unittest.TestCase):
    def test_histogram_trace_names_resolve_for_both_iqm_driver_versions(self):
        for event in ("IQM_QDMI_device_job_get_results_hist", "Get_histogram_results"):
            record = dict(event=event, start_ns=1, end_ns=2, thread=1, arguments={"result": 2})
            span, = native_forest([record], "iqm.default")
            self.assertEqual(span.call, f"{event}()")
            self.assertIn("result=QDMI_JOB_RESULT_HIST_VALUES", span.argument_context)

    def test_transport_comparison_counts_only_the_outer_calls(self):
        for device, calls, nested in (
            ("iqm.default", ["cpr::Session::Get", "cpr::Session::Post"], "http_attempt"),
            ("amazon.braket.iqm.emerald", ["Aws::Http::CurlHttpClient::MakeRequest"] * 2, "curl_easy_perform"),
        ):
            records = [dict(event=kind, start_ns=start*10**6, end_ns=end*10**6, thread=thread, value=200)
                       for kind, start, end, thread in [(calls[0], 1, 5, 1), (calls[1], 4, 6, 2), (nested, 2, 3, 1)]]
            root = Span("Batch", 0, 7*10**6, "Run", batch=0, children=native_forest(records, device))
            summary, batches, _ = summarize_stages(root, [{"programs": 2}], False)
            key = "Interval · HTTP transport (AWS MakeRequest / IQM CPR Get or Post)"
            self.assertEqual(summary[key], [2, 6, 5])
            self.assertEqual(batches[0]["stages"][key], summary[key])

    def test_preparation_failure_keeps_exit_code_and_skips_baseline(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "control").mkdir()
            with patch("trace_control.subprocess.run", return_value=CompletedProcess([], 17)) as child:
                with self.assertRaisesRegex(RuntimeError, "traced preparation exited with 17"):
                    preparation_control(root / "corpus", ["--shadows", "2", "--live-qdmi",
                                        "--molecule", "h3plus", "--aws-backend", "emerald"])
            child.assert_called_once()
            summary = json.loads((root / "control/preparation.json").read_text())
            self.assertEqual(summary["traced"]["exit_code"], 17)
            self.assertNotIn("baseline", summary)

    def test_six_logical_bits_and_sparse_physical_readout(self):
        layout = {"raw_width": 8, "bits": [7, 0, 2, 4, 6, 1]}
        self.assertEqual(decode_counts({"11010000": 3}, layout, 3, 6), {"100110": 3})
        self.assertEqual(decode_counts({"110100": 3}, None, 3, 6), {"001011": 3})
        with self.assertRaises(ValueError):
            decode_counts({"1101": 3}, None, 3, 6)

    def test_control_uses_call_entry_even_without_native_trace(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            rows = []
            def mark(event, ms, **kwargs):
                rows.append(dict(event=event, stage="measure", unix_ns=ms*10**6, monotonic_ns=ms*10**6, **kwargs))

            mark("stage_start", 0, hostname="wolpy", slurm_job_id="11")
            mark("device_open_start", 1, execution_device="iqm.default")
            mark("device_open_end", 2)
            mark("measurement_start", 3, execution_device="iqm.default", shadows=2, batch_size=2, shots=1,
                 timing_baseline=True, native_trace=False, provider_revision="test", poll_interval_seconds=1,
                 polling_policy="foreground-fixed-delay", manifest_sha256="test")
            mark("submission_start", 4, first_program=0, programs=1)
            mark("submission_return", 12, first_program=0, submit_start_ns=9_000_000, submit_end_ns=11_000_000)
            mark("submission_accepted", 14, first_program=0, job_id="test", id_return_ns=13_000_000)
            mark("collection_start", 15, first_program=0, job_id="test")
            mark("terminal_observed", 16, first_program=0, poll_count=1)
            mark("batch_counts_received", 20, first_program=0, retrieval_start_ns=17_000_000, retrieval_end_ns=19_000_000,
                 submit_to_counts_process_cpu_ns=1_000_000)
            mark("program_collected", 21, job_id="test", program=0)
            mark("collection_end", 22, first_program=0)
            mark("measurement_end", 23)
            (path / "measure.jsonl").write_text("\n".join(map(json.dumps, rows)))
            (path / "accepted-jobs.jsonl").write_text(json.dumps(dict(device="iqm.default", manifest_sha256="test",
                job_id="test", circuits=[dict(corpus_index=index, payload_sha256="payload") for index in range(2)])))
            (path / "measurements.json").write_text('{"output":[{"100000":1},{"000001":1}]}')
            metrics = observation(path, "iqm.default", False)[1]["metrics"]
            report = make_report(path, None, summary_only=True)
            self.assertEqual(metrics["submit_to_id_ms"], report["batches"][0]["id_ms"])
            self.assertEqual(metrics["submit_to_counts_ms"], 10)
            self.assertEqual(report["stages"]["Interval · Submission to all histograms in memory"], [1, 10, 10])
            self.assertNotIn("first_in_memory_ms", report["batches"][0])
            with self.assertRaises(ValueError):
                observation(path, "iqm.default", True)

            next(r for r in rows if r["event"] == "submission_start")["programs"] = 2
            next(r for r in rows if r["event"] == "batch_counts_received")["first_counts_ns"] = 18_000_000
            (path / "measure.jsonl").write_text("\n".join(map(json.dumps, rows)))
            report = make_report(path, None, summary_only=True)
            batch, = report["batches"]
            self.assertEqual((batch["first_in_memory_ms"], batch["in_memory_ms"], batch["archive_ms"]), (9, 10, 3))
            self.assertEqual(report["stages"]["Interval · Submission to first histogram in memory"], [1, 9, 9])

    def test_control_summarises_repetitions_in_alternating_order(self):
        import trace_control

        def job(path, device, traced, number, start, submit_ms):
            path.mkdir(parents=True)
            rows = []
            def mark(event, ms, **kwargs):
                rows.append(dict(event=event, stage="measure", unix_ns=(start + ms) * 10**6,
                                 monotonic_ns=(start + ms) * 10**6, **kwargs))

            mark("stage_start", 0, hostname="wolpy", slurm_job_id="11")
            mark("device_open_start", 1, execution_device=device)
            mark("device_open_end", 2)
            mark("measurement_start", 3, execution_device=device, shadows=2, batch_size=2, shots=1,
                 timing_baseline=not traced, native_trace=traced, provider_revision="test", poll_interval_seconds=1,
                 polling_policy="foreground-fixed-delay", manifest_sha256="test")
            mark("submission_start", 4, first_program=0, programs=2)
            begin = (start + 9) * 10**6
            mark("submission_return", 12, first_program=0, submit_start_ns=begin, submit_end_ns=begin + submit_ms * 10**6)
            mark("submission_accepted", 14, first_program=0, job_id=f"job-{number}", id_return_ns=begin + 4 * 10**6)
            mark("collection_start", 15, first_program=0, job_id=f"job-{number}")
            mark("terminal_observed", 16, first_program=0, poll_count=1)
            mark("batch_counts_received", 20, first_program=0, retrieval_start_ns=begin + 8 * 10**6,
                 retrieval_end_ns=begin + 10 * 10**6, submit_to_counts_process_cpu_ns=1_000_000)
            mark("program_collected", 21, job_id=f"job-{number}", program=0)
            mark("collection_end", 22, first_program=0)
            mark("measurement_end", 23)
            (path / "measure.jsonl").write_text("\n".join(map(json.dumps, rows)))
            (path / "accepted-jobs.jsonl").write_text(json.dumps(dict(
                device=device, manifest_sha256="test", job_id=f"job-{number}",
                circuits=[dict(corpus_index=index, payload_sha256=f"payload-{index}") for index in range(2)])))
            (path / "measurements.json").write_text('{"output":[{"100000":1},{"000001":1}]}')
            if traced:
                for name in ["native.jsonl"] + (["aws-sdk.jsonl"] if device.startswith("amazon.") else []):
                    (path / name).write_text('{"event": "session_init", "start_ns": 1}\n')

        with TemporaryDirectory() as tmp:
            root, number = Path(tmp), 0
            for arm, device in (("eqe", "iqm.default"), ("emerald", "amazon.braket.iqm.emerald")):
                # Tracing costs 2, 4 and 9 ms in the submit call; which mode starts first alternates.
                for repeat, extra in enumerate((2, 4, 9), start=1):
                    traced_first = repeat % 2 == 1
                    for traced in (True, False):
                        number += 1
                        job(root / arm / f"{repeat:02d}" / ("traced" if traced else "baseline"), device, traced, number,
                            start=1000 * repeat + (0 if traced == traced_first else 100), submit_ms=2 + (extra if traced else 0))
                (root / arm / "04" / "traced").mkdir(parents=True)  # a repetition that the time limit cut off
            with mock.patch.object(sys, "argv", ["trace_control.py", str(root)]), \
                    mock.patch.object(trace_control.subprocess, "run"):
                trace_control.main()
            result = json.loads((root / "trace-control.json").read_text())
            for arm in ("eqe", "emerald"):
                self.assertEqual((result[arm]["observations_per_mode"], result[arm]["incomplete_repetitions"]), (3, ["04"]))
                self.assertEqual([row["first"] for row in result[arm]["repetitions"]], ["traced", "baseline", "traced"])
                self.assertEqual(result[arm]["summary_ms"]["submit_call_ms"]["traced_minus_baseline"],
                                 {"median": 4, "min": 2, "max": 9})
                self.assertEqual(result[arm]["summary_ms"]["submit_call_ms"]["baseline"], {"median": 2, "min": 2, "max": 2})


if __name__ == "__main__":
    unittest.main()

# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

"""Check the seeded study with local compilation, DDSIM and recorded targets."""

import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

import pennylane as qp
from audit import check_groups, compare_inputs, records
from measure import archive, check_limits, execute, validate_counts
from mqt.core.mlir import CompiledProgram, QCProgram, compile_program
from mqt.core.plugins.qiskit import DDSIMBackend
from programs import CORE, SHOTS, UPSTREAM, check_build, offline_target, prepare
from verify_wire import validate_prepared, verify_emerald


class H3CompilationTests(unittest.TestCase):
    """Check independent compilation and result collection without network access."""

    def test_provider_limits_and_build_revision(self) -> None:
        """Reject invalid workloads and unexpected Core builds before submission."""
        with (
            patch.dict(
                "os.environ", EQE_MAX_CIRCUITS="2000", EQE_MAX_SHOTS_PER_CIRCUIT="100", EQE_MAX_SHOTS_PER_JOB="199999"
            ),
            self.assertRaisesRegex(ValueError, "site limits"),
        ):
            check_limits("eqe", 2000, rehearsal=False)
        with self.assertRaisesRegex(ValueError, "Rehearsal"):
            check_limits("emerald", 16, rehearsal=True)
        with patch("programs.distribution") as installed, self.assertRaisesRegex(RuntimeError, CORE):
            installed.return_value.read_text.return_value = "{}"
            check_build("mqt-core")

    def test_full_device_targets(self) -> None:
        """Preserve the device topology, including inactive sites."""
        for label, placeable in (("eqe", 52), ("emerald", 54)):
            snapshot = json.loads((Path(__file__).parent / "rehearsal" / f"{label}-snapshot.json").read_bytes())
            target = offline_target(snapshot).target
            self.assertEqual(len(target.sites), 54)
            self.assertEqual(len(target.placeable_sites), placeable)
            self.assertEqual(len(target.couplings), len(snapshot["coupling_map"]))

    def test_match_inputs_across_devices_allow_different_routes(self) -> None:
        """Compare compiler inputs independently of the chosen routes."""
        first = {
            "seed": 7,
            "shadows": 1,
            "shots": SHOTS,
            "Q_save": [[1]],
            "native_circuits": [{"index": 0, "source_ir_sha256": "same", "cz": 41}],
        }
        other = {**first, "native_circuits": [{"index": 0, "source_ir_sha256": "same", "cz": 62}]}
        self.assertEqual(compare_inputs(first, other), {"matched_inputs": 1, "different_cz_counts": 1})
        other["native_circuits"][0]["source_ir_sha256"] = "different"
        with self.assertRaisesRegex(ValueError, "compiler inputs"):
            compare_inputs(first, other)

    def test_readout_and_input_order_for_every_basis_state(self) -> None:
        """Restore wire and input order across both single and grouped submissions."""
        backend = DDSIMBackend(6)
        programs = []
        expected = []
        for n in range(64):
            with qp.tape.QuantumTape(shots=SHOTS) as tape:
                for wire in range(6):
                    if (n >> wire) & 1:
                        qp.X(wire)
                qp.counts()
            source = QCProgram.from_pennylane(tape, wires=range(6))
            programs.append(compile_program(source, target=backend.target_environment))
            expected.append({format(n, "06b")[::-1]: SHOTS})

        for group, sizes in ((None, [64]), (16, [16] * 4)):
            with TemporaryDirectory() as tmp:
                run = Path(tmp)

                def event(name: str, *, run: Path = run, **_kwargs: object) -> None:
                    if name == "batch_counts_received":
                        self.assertFalse((run / "accepted-jobs.jsonl").exists())

                result = execute(run, backend, programs, event, group)
                counts = result["output"]
                self.assertEqual(counts, expected)
                self.assertEqual(result["batch_sizes"], sizes)
                receipts = records(run / "accepted-jobs.jsonl")
                self.assertEqual([r["first_program"] for r in receipts], list(range(0, 64, group or 64)))
                validate_counts(counts, 64)
                counts[-1]["111111"] -= 1
                with self.assertRaises(ValueError):
                    validate_counts(counts, 64)

    def test_report_rejects_missing_or_duplicate_submissions(self) -> None:
        """Require exactly one receipt per contiguous group."""
        rows = [{"job_id": name, "first_program": i * 100, "programs": 100} for i, name in enumerate("ab")]
        self.assertEqual(check_groups(rows, [100, 100], 200), ["a", "b"])
        for bad in (rows[:1], rows[::-1], [rows[0], {**rows[1], "job_id": "a"}]):
            with self.assertRaises(ValueError):
                check_groups(bad, [100, 100], 200)

    def test_offline_audit_rechecks_the_layout_and_source(self) -> None:
        """Check overlapping compilation and audit the ordered payloads against a serial replay."""
        example = UPSTREAM / "examples/hybrid_quantum_algorithms/Quantum_Monte_Carlo_Chemistry"
        with TemporaryDirectory() as tmp, patch.object(sys, "path", [str(example), *sys.path]):
            corpus = Path(tmp)
            ready = Barrier(2, timeout=10)

            def compile_together(source: QCProgram, **kwargs: object) -> CompiledProgram:
                ready.wait()
                return compile_program(source, **kwargs)

            with patch("mqt.core.mlir.compile_program", compile_together):
                programs, manifest, snapshot = prepare("eqe", None, 2, lambda *_: None)
            first, second = manifest["native_circuits"]
            self.assertLessEqual(first["generation_end_ns"], second["generation_start_ns"])
            self.assertLessEqual(
                max(first["compile_start_ns"], second["compile_start_ns"]), min(first["end_ns"], second["end_ns"])
            )
            archive(corpus, manifest, snapshot, programs)
            saved = json.loads((corpus / "manifest.json").read_bytes())
            report = validate_prepared(corpus, saved, "eqe")
            self.assertEqual(report, {"verified_circuits": 2, "placeable_sites": 52})
            bits = saved["artifacts"][0]["result_layout"]["bits"]
            bits[0], bits[1] = bits[1], bits[0]
            with self.assertRaisesRegex(ValueError, "readout layout"):
                validate_prepared(corpus, saved, "eqe")
            saved["native_circuits"][0]["source_ir_sha256"] = ""
            with self.assertRaisesRegex(ValueError, "compiler input"):
                validate_prepared(corpus, saved, "eqe")

    def test_braket_verbatim_scope_and_physical_readout(self) -> None:
        """Check the verbatim boundary and the final physical measurements."""
        source = 'OPENQASM 3;\ninclude "stdgates.inc";\nbit[2] c;\nprx(1.0, 0.0) $1;\ncz $1, $2;\n'
        readout = "c[0] = measure $1;\nc[1] = measure $2;\n"
        # Native output form from the provider's WrapsSingleAndBatchedNativePrograms test.
        wrapped = "OPENQASM 3;\nbit[2] c;\n#pragma braket verbatim\nbox {\nprx(1.0, 0.0) $1;\ncz $1, $2;\n}\n"
        first, second = source + readout, (source + readout).replace("1.0", "2.0")
        a, b = wrapped + readout, (wrapped + readout).replace("1.0", "2.0")
        verify_emerald([[first, second], [second]], [[b], [a, b]])
        with self.assertRaisesRegex(ValueError, "changed"):
            verify_emerald([[first, second], [second]], [[b], [b, a]])
        with self.assertRaisesRegex(ValueError, "outside"):
            verify_emerald([[first]], [[a.replace("cz $1, $2;\n}", "}\ncz $1, $2;")]])
        with self.assertRaisesRegex(ValueError, "terminal readout"):
            verify_emerald([[first]], [[a.replace("measure $2;", "measure $1;")]])

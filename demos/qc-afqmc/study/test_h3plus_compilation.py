import json
from concurrent.futures import ProcessPoolExecutor
from hashlib import sha256
from multiprocessing import get_context
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns
import unittest

from mqt.core.mlir import QCProgram
from qiskit import QuantumCircuit

from plan_paired_run import choose_workload, corpus_limits
from prepare_paired import H3_EQE_SITES, H3_EMERALD_SITES, H3_LADDER, archive_native, compile_in_worker, submit_compilation, validate_prepared
from verify_wire import verify, verify_emerald


class H3CompilationTests(unittest.TestCase):
    def test_worker_round_trip_contains_compile_and_serializer(self):
        source = QuantumCircuit(1, 1)
        source.x(0)
        source.measure(0, 0)
        sites = tuple((q, str(q)) for q in H3_EMERALD_SITES)
        edges = tuple(tuple(H3_EMERALD_SITES[i] for i in edge) for edge in H3_LADDER)
        task = (QCProgram.from_qiskit(source).ir, (sites, edges, "QASM3", 7), False, True)
        with ProcessPoolExecutor(1, mp_context=get_context("spawn")) as workers:
            future, start, ready = submit_compilation(workers, task, True)
            workers.submit(os.getpid).result()
            collected = perf_counter_ns()
            spans, _, payload = future.result()
            end = ready.get_nowait()
        self.assertNotIsInstance(payload, Exception)
        self.assertLessEqual(start, spans[0][1])
        self.assertLessEqual(spans[-1][2], end)
        self.assertLessEqual(end, collected)

    def test_plan_from_discovery_snapshot_without_trace(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            metadata = root / "compile/emerald/capabilities.json"
            metadata.parent.mkdir(parents=True)
            capabilities = dict(physical_qubits=True, verbatim=True, shots_minimum=1, shots_maximum=1000,
                                maximum_executables=2, minimum_total_shots=1, maximum_total_shots=200)
            raw = json.dumps(capabilities).encode()
            metadata.write_bytes(raw)
            manifest = {"devices": {"emerald": {"braket_capabilities_sha256": sha256(raw).hexdigest()}}}
            eqe = dict(max_circuits=2, max_shots_per_job=200, max_shots_per_circuit=100)
            result = choose_workload(3, corpus_limits(root, manifest), eqe, shots_per_circuit=100)
            self.assertEqual(result["batch_sizes"], [1, 2])
            metadata.write_bytes(raw + b"\n")
            with self.assertRaisesRegex(ValueError, "do not match"):
                corpus_limits(root, manifest)

    def test_fixed_plan_keeps_batch_and_shot_counts(self):
        capabilities = dict(shots_minimum=1, shots_maximum=1000, maximum_executables=100,
                            minimum_total_shots=200, maximum_total_shots=200000)
        eqe = dict(max_circuits=2000, max_shots_per_job=200000, max_shots_per_circuit=100)
        result = choose_workload(2000, capabilities, eqe, shots_per_circuit=100, fixed_batch_size=100)
        self.assertEqual(result["batch_sizes"], [100] * 20)
        self.assertEqual(result["shots_per_device"], 200000)
        with self.assertRaises(ValueError):
            choose_workload(2000, capabilities, eqe, 9999, shots_per_circuit=100, fixed_batch_size=100)
        with self.assertRaises(ValueError):
            choose_workload(2001, capabilities, eqe, shots_per_circuit=100, fixed_batch_size=100)

    def test_braket_verbatim_scope_and_physical_readout(self):
        source = 'OPENQASM 3;\ninclude "stdgates.inc";\nbit[2] c;\nprx(1.0, 0.0) $1;\ncz $1, $2;\n'
        readout = 'c[0] = measure $1;\nc[1] = measure $2;\n'
        # Native output form from the provider's WrapsSingleAndBatchedNativePrograms test.
        wrapped = 'OPENQASM 3;\nbit[2] c;\n#pragma braket verbatim\nbox {\nprx(1.0, 0.0) $1;\ncz $1, $2;\n}\n'
        verify_emerald(source + readout, wrapped + readout)
        with self.assertRaisesRegex(ValueError, "outside"):
            verify_emerald(source + readout, wrapped.replace('cz $1, $2;\n}', '}\ncz $1, $2;') + readout)
        with self.assertRaisesRegex(ValueError, "terminal readout"):
            verify_emerald(source + readout, wrapped + readout.replace('measure $2;', 'measure $1;'))

    def test_wire_verification_covers_every_program_of_every_batch(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            artifacts, submitted = [], []
            for index in range(3):
                instructions = [{"name": "measure", "locus": [H3_EQE_SITES[index]]}]
                filename = f"shadow_{index}.json"
                raw = json.dumps({"instructions": instructions}).encode()
                (path / filename).write_bytes(raw)
                artifacts.append(dict(file=filename, sha256=sha256(raw).hexdigest()))
                submitted.append(instructions)
            manifest = dict(molecule={"molecule": "H3+"}, artifacts={"eqe": artifacts},
                            devices={"eqe": {"device_id": "iqm.default"}})
            raw = json.dumps(manifest).encode()
            (path / "manifest.json").write_bytes(raw)

            def receipt(job, first, programs):
                items = [dict(program_index=offset, corpus_index=first + offset,
                              payload_sha256=artifacts[first + offset]["sha256"]) for offset in range(programs)]
                return json.dumps(dict(manifest_sha256=sha256(raw).hexdigest(), device="iqm.default", job_id=job,
                                       first_program=first, programs=programs, circuits=items)) + "\n"

            receipts, wire = path / "accepted-jobs.jsonl", path / "wire-programs.jsonl"
            receipts.write_text(receipt("a", 0, 2) + receipt("b", 2, 1))
            wire.write_text(json.dumps(submitted[:2]) + "\n" + json.dumps(submitted[2:]) + "\n")
            checked = verify(path, path, "eqe")
            self.assertEqual((checked["verified_circuits"], checked["job_ids"]), (3, ["a", "b"]))
            wire.write_text(json.dumps(submitted[:2]) + "\n")
            with self.assertRaisesRegex(ValueError, "one captured request for every accepted batch"):
                verify(path, path, "eqe")
            wire.write_text(json.dumps(submitted[:1]) + "\n" + json.dumps(submitted[2:]) + "\n")
            with self.assertRaisesRegex(ValueError, "matching size"):
                verify(path, path, "eqe")
            wire.write_text(json.dumps(submitted[1::-1]) + "\n" + json.dumps(submitted[2:]) + "\n")
            with self.assertRaisesRegex(ValueError, "IQM changed compiled circuit"):
                verify(path, path, "eqe")

    def test_six_wire_payloads_match_and_swapped_readout_is_rejected(self):
        source = QuantumCircuit(6, 6)
        source.h(0)
        source.cx(0, 3)
        source.x(5)
        source.measure(range(6), range(6))
        ir = QCProgram.from_qiskit(source).ir
        eqe = tuple((int(name[2:]) - 1, name) for name in H3_EQE_SITES)
        emerald = tuple((site, str(site)) for site in H3_EMERALD_SITES)
        targets, mappings, artifacts = {}, {}, {}
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for label, sites, fmt in (("eqe", eqe, "IQM_JSON"), ("emerald", emerald, "QASM3")):
                mapping = tuple(index for index, _ in sites)
                edges = tuple(tuple(mapping[q] for q in edge) for edge in H3_LADDER)
                mappings[label] = (mapping, {}, {})
                targets[label] = (sites, edges, fmt, 7)
                spans, _, compiled = compile_in_worker(ir, targets[label], label == "eqe")
                baseline_spans, _, baseline = compile_in_worker(ir, targets[label], label == "eqe", trace=False)
                self.assertEqual([name for name, _, _ in spans], ["compile_program()", "serialize_program()"])
                self.assertEqual(baseline_spans, [])
                self.assertEqual(baseline, compiled)
                payload, metadata, native_ir = compiled
                if label == "eqe":
                    reference_ir = native_ir
                (root / label).write_text(payload)
                artifacts[label] = [dict(metadata, file=label, format=fmt)]
            records = [{"index": 0}]
            archive_native(root, [reference_ir], records, targets["eqe"], mappings["eqe"][0])
            manifest = {
                "molecule": {"molecule": "H3+", "num_qubits": 6}, "shots": 128, "seed": 7, "Q_save": [None],
                "validation": "post-run",
                "native_circuits": records,
                "native_qpy_sha256": sha256((root / "native.qpy").read_bytes()).hexdigest(),
                "common_connectivity": H3_LADDER,
                "devices": {label: dict(mapping=mappings[label][0], mapping_names=[name for _, name in settings[0]])
                            for label, settings in targets.items()},
                "artifacts": artifacts,
            }
            manifest["devices"]["emerald"]["device_id"] = "amazon.braket.iqm.emerald"
            for label, entries in artifacts.items():
                entries[0]["sha256"] = sha256((root / label).read_bytes()).hexdigest()
            manifest_path = root / "manifest.json"
            manifest_path.write_text(json.dumps(manifest))
            audit = validate_prepared(root)
            self.assertEqual((audit["verified_circuits"], audit["readout_states_per_circuit"]), (1, 64))
            study = Path(__file__).resolve().parent
            samples = []
            for attempt in ("first", "repeat"):
                result = root / attempt
                subprocess.run([sys.executable, str(study / "run_precompiled.py"), "--simulate",
                                "--backend", "emerald", "--corpus", str(root), "--output", str(result),
                                "--orchestrator", str(study)], check=True)
                samples.append(json.loads((result / "measurements.json").read_text())["output"])
            self.assertEqual(samples[0], samples[1])
            circuit = json.loads((root / "eqe").read_text())
            readouts = [op for op in circuit["instructions"] if op["name"] == "measure"]
            loci = [op["locus"] for op in readouts]
            loci[0][0], loci[-1][-1] = loci[-1][-1], loci[0][0]
            (root / "eqe").write_text(json.dumps(circuit))
            with self.assertRaisesRegex(ValueError, "Payload hash mismatch"):
                validate_prepared(root)
            artifacts["eqe"][0]["sha256"] = sha256((root / "eqe").read_bytes()).hexdigest()
            manifest_path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, "logical measurement differs"):
                validate_prepared(root)

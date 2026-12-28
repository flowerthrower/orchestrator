# BEAST paired AFQMC study

Everything the paired hardware study adds to the AFQMC demo. A site bundle pins one
commit of this repository, supplies `site.env` (partition, QPU resource, modules, node
shape, device addresses) and starts `study.sh`; nothing in this directory names a site.

| File | Purpose |
| --- | --- |
| `install.sh` | Fetch the providers of `sources.lock` and build the environment; phases are timed |
| `study.sh` | Driver: `preflight`, `plan`, `submit`, `report`, `resume` for every protocol |
| `preflight.sh`, `preflight.sbatch`, `preflight_probe.py` | Site checks and two short test jobs; no quantum job unless `STUDY_PREFLIGHT_EQE_JOBS=1` asks whether EQE1 waits between jobs |
| `prepare.sbatch`, `prepare_paired.py`, `plan_paired_run.py` | Compile one corpus for both devices, or for one device inside an arm of a queued run, and fix the batch plan |
| `measure.sbatch`, `run_precompiled.py`, `submit_stage.py` | Submit the prepared payloads, wait, save the raw counts of each batch in one file, resume. One batch at a time with a status query per second, or (`h3plus-queued-*`) every batch first and the driver's own wait |
| `propagate.sbatch`, `walker-layout.sh`, `propagation_progress.py` | MPI propagation with `../run.py`, its walker checkpoints and its node layout; progress and speed per node of a running job |
| `trace_control.py`, `verify_wire.py` | Traced-against-untraced control and the outgoing-payload check |
| `pipeline_timings.py`, `plot_timings.py`, `audit.py` | Slurm timings, the event browser and the audit of a finished run |
| `slurm-stage.sh` | Stage marks, node snapshots and the source pins shared by all batch scripts |
| `sources.lock` | Provider packages, versions, commits and repositories this revision was validated with |
| `offline_device.py`, `rehearsal/` | Simulator stand-ins for `STUDY_REHEARSAL=1` and the tests |

The H3+ model and trial optimiser live in the AFQMC examples submodule
(`../upstream`, `afqmc/h3plus.py`). The provider traces live in the provider
repositories named in `sources.lock`.

Tests: `python -m pytest demos/qc-afqmc/study` in the demo environment.

## Changes

Commit `78fab454` of this branch is the last one before these changes. Check it out
to resume, report or audit the runs of 17 to 21 December 2026: this revision no
longer reads their count files and controls.

23 December 2026, for the queued rerun:

- **Versions.** MQT Core 4.3.0 from its wheel, QDMI-on-IQM 1.7.0, Amazon Braket QDMI
  1.5.0, AWS SDK for C++ 1.11.949, on Orchestrator main of that day.

28 December 2026:

- **MQT Core from main.** `sources.lock` names a commit of MQT Core's main branch
  (4.3.1.dev0, after release 4.3.0). The installer builds it from source against
  the compiler SDK 23.1.8 and puts it in place of the release the lock file names.
  Preparation and measurement refuse any other build.
- **Queued arms run end to end.** In `h3plus-queued-smoke` and `h3plus-queued-full`
  the EQE1 arm and the Emerald arm no longer share a preparation job. Each builds
  the circuits, compiles them for its own device (`prepare_paired.py --device`),
  fixes the batch plan, submits and collects in one job, with the stages `compile`,
  `plan` and `srun` in its stage marks. The circuits are in `corpus-eqe` and
  `corpus-emerald`. The single EQE1 job reuses `corpus-eqe`. The audit checks that
  both preparations built the same circuits (`same_circuits` in `audit.json`).
- **CZ operand order.** The order of the operands of each CZ of the H₃⁺ ladder is
  now a constant (`H3_DIRECTED`). Before, a paired preparation read it from the
  EQE1 target and gave Emerald the same. The constant is the order EQE1 advertised
  in every run so far; preparation stops if EQE1 advertises another.
- **Versions.** Orchestrator main of that day (newer locked Python packages) and
  Amazon Braket QDMI main after 1.5.0 (1.5.1.dev0), which reads a program set's
  results from S3 while the task still runs. The driver records the listing
  (`s3.ListObjectsV2`), each early read (`s3.GetObject.early`) and each reuse at
  collection (`early_result_reused`). The other versions are unchanged: they are
  the newest releases.
- **Installer.** The environment installs the demo's `runtime` dependency group,
  which upstream introduced.
- **PennyLane.** Upstream's lock file now holds 0.46.0.dev46, which removed
  `QuantumTape.expand`. The preparation uses `qml.transforms.decompose` in its
  place; the circuits are byte-identical to those from 0.45.1.
- **Report.** A report lists only the arms that were submitted.
- **Preflight.** The EQE1 wait probe sends a gate and a measurement and names a
  failed job as failed. The check of the IQM token's expiry is gone: the device
  test opens EQE1 with the token anyway. A new check warns unless two nodes are
  idle, which the EQE1 and Emerald arms need to start together.
- **Protocols added.** `h3plus-queued-smoke` and `h3plus-queued-full`: every batch
  of an arm is submitted before the first is collected, the drivers wait in their
  own way, EQE1 runs the corpus once more as one job, and nothing is propagated.
- **Counts.** One file per batch (`raw-counts-batch-NNNN.json`) and the event
  `batch_counts_saved` for it. The reader of one file per circuit is gone.
- **Control.** A control job holds two circuits. The reader of one-circuit controls
  and of controls without numbered repetitions is gone.
- **Drivers as released.** Removed from the Braket driver branch:
  `QDMI_STUDY_MANUAL_POLL`, which switched off its background polls and downloads,
  `QDMI_STUDY_REQUIRE_PROGRAM_SET`, which sent one circuit as a program set, and
  `QDMI_STUDY_CAPABILITIES_FILE`, which wrote the job limits Braket reports to a file.
  An Emerald arm of the older protocols therefore polls and downloads in the
  background now, which the December runs did not.
- **Batch plan.** Batch size and shots are the protocol's own numbers, checked against
  the EQE1 limits you set. Emerald's reported limits are no longer read, in preflight,
  preparation or the plan; the driver refuses a job outside them before sending it.
  `EMERALD_MAX_SHOTS_PER_JOB` is gone.
- **Preflight.** `STUDY_PREFLIGHT_EQE_JOBS=1` asks EQE1 with four small jobs whether
  it waits between jobs.
- **Removed as unused.** The Braket SV1 simulator as a backend of preparation and
  measurement; in the event browser, the handling of traces from before this study
  and of illustrative dummy data.

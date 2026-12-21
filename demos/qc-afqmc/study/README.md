# BEAST paired AFQMC study

Everything the paired hardware study adds to the AFQMC demo. A site bundle pins one
commit of this repository, supplies `site.env` (partition, QPU resource, modules, node
shape, device addresses) and starts `study.sh`; nothing in this directory names a site.

| File | Purpose |
| --- | --- |
| `install.sh` | Fetch the providers of `sources.lock` and build the environment; phases are timed |
| `study.sh` | Driver: `preflight`, `plan`, `submit`, `report`, `resume` for every protocol |
| `preflight.sh`, `preflight.sbatch`, `preflight_probe.py` | Site checks and two short test jobs; no quantum job |
| `prepare.sbatch`, `prepare_paired.py`, `plan_paired_run.py` | Compile one corpus for both devices and fix the batch plan |
| `measure.sbatch`, `run_precompiled.py`, `submit_stage.py` | Submit the prepared payloads, wait, save raw counts, resume |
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

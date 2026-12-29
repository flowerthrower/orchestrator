# H₃⁺ measurement study on BEAST

How long does it take to go from the H₃⁺ model to all the shadow counts for
QC-AFQMC? Two independent Slurm jobs run the same seeded workload. Each builds
the trial state, generates the shadows, compiles for the device it opened and
submits all programs through MQT Core. Neither job waits for the other.

| Run                                      | Full study        | Smoke test      | Timer starts at         |
| ---------------------------------------- | ----------------- | --------------- | ----------------------- |
| EQE1 at LRZ (`eqe-single`)               | 1 × 2,000         | 1 × 16          | Start of the Slurm step |
| IQM Emerald on Amazon Braket (`emerald`) | Expected 20 × 100 | Expected 1 × 16 | Start of the Slurm step |
| EQE1 replay (`eqe`)                      | 20 × 100          | 4 × 4           | First submission        |

Every circuit gets 100 shots. The full study therefore uses 400,000 shots on
EQE1 including the replay and 200,000 on Emerald. All timers stop once the last
histogram is available in AFQMC wire order. Compare batching strategies using
the submission-to-counts times. The replay reuses the EQE1 programs and session.

## Run the study

Use the site bundle's directory with `site.env`, its launchers and the pinned
`orchestrator/` checkout, including the AFQMC examples submodule. Update the
checkout and `orchestrator.rev` together if the site pins the revision.
`install.sh` fetches the commits in [sources.lock](sources.lock) and builds MQT
Core, the instrumented QDMI devices and the bundled AWS SDK for C++. Rerun both
install steps on an existing site bundle. Run the build inside a CPU allocation.

```bash
bash install.sh sources
bash install.sh build
bash study.sh preflight
bash study.sh plan runs/h3-test h3plus-queued-smoke
```

Preflight checks the site, credentials and devices. Only the optional
`STUDY_PREFLIGHT_EQE_JOBS=1` probe submits four small EQE1 jobs. For a Slurm
rehearsal without provider access, set `STUDY_REHEARSAL=1` for preflight and the
smoke run. This exercises the two EQE1 windows with local sampling.

**Hardware submissions consume QPU time and incur charges.** Check the smoke
report before submitting the full run. Run each report after both jobs exit.

```bash
bash study.sh submit runs/h3-test h3plus-queued-smoke
bash study.sh report runs/h3-test h3plus-queued-smoke

bash study.sh plan runs/h3 h3plus-queued-full
bash study.sh submit runs/h3 h3plus-queued-full
bash study.sh report runs/h3 h3plus-queued-full
```

Use a fresh directory per submission. An interrupted submission can leave remote
jobs running before their IDs reach disk. Check the provider before repeating a
run. Use the original checkout to inspect historical protocols.

## Read the results

Start with `audit.json`. The two preparations must agree on shadow permutations
and ordered compiler inputs. A seed fixes the search on a given target. MQT Core
chooses sites and routes on each full device independently, so the number of CZ
gates can differ. The report shows how often this happens, the totals and the CZ
counts per actual job.

- Each measurement job reserves eight CPUs. One generator produces seeded
  shadows in order while four workers compile them with eight mapping trials per
  circuit. The bounded queue keeps only a few inputs in memory. The study
  submits all compiled programs together in generation order. Generation and
  compilation timestamps in the manifest can overlap. Use `preparation_s` for
  elapsed preparation time. The interval from the first generation event to the
  last compilation is reported as `generation_through_compilation_s`.
- Each primary run uses one `QDMIJob.submit()`. MQT Core splits the workload
  according to the device limits. Only the EQE1 replay supplies explicit groups.
  `job.result(max_workers=8)` waits for and reads up to eight jobs at once. A
  single EQE1 job needs no worker pool. MQT Core returns the histograms in
  circuit order even when jobs finish out of order. The driver traces show
  dispatch, waiting and downloads, including background work.
- `native.groups` maps each contiguous circuit range to its remote ID, HTTP
  attempts by operation and the times of acceptance, observed completion, waits
  and the last read relative to submission. Dispatch can return before Braket
  accepts a task. Each HTTP attempt belongs to the enclosing call on its thread,
  including retries. `active_s` counts overlapping intervals once and `peak`
  counts simultaneous calls. Use the arm totals instead of adding individual job
  durations.
- Each result directory contains `measure.jsonl` and `measurements.json`.
  Hardware runs write `accepted-jobs.jsonl` after the counts arrive so reading
  task IDs cannot delay the first wait. Both EQE1 windows share
  `eqe-single/native.jsonl`. Emerald has its own native and AWS SDK traces.
  [braket_timestamps.py](braket_timestamps.py) can attach task events
  separately.
- Archives in `corpus-eqe/` and `corpus-emerald/` are written after collection.
  The report regenerates each input, recompiles against the saved target and
  checks the exact payload and readout layout. Hardware smoke tests also check
  the outgoing IQM instructions and Braket verbatim programs.

## Run classical propagation separately

The study ends at measurement. To propagate one set of results later, use the
same AFQMC revision and pass the result directory to the demo.

```bash
python orchestrator/demos/qc-afqmc/run.py --stage propagate \
    --workers 1 --output runs/h3-test/eqe-single
```

For MPI, use `walker-layout.sh` and `propagate.sbatch` separately.
`propagation_progress.py` reads walker checkpoints. The measurement jobs and
their preflight have no walker allocation.

Run the offline tests in the installed environment from this directory with
`python -m unittest discover`.

# Rehearsal targets

`STUDY_REHEARSAL=1` runs a smoke protocol through Slurm, the compiler, MPI and the
reports without any quantum device. Preparation then compiles for these saved
targets instead of asking the providers. Measurement samples the same payloads
locally: the OpenQASM payloads of Emerald on the DDSIM simulator, the IQM JSON
payloads of EQE1 with `../offline_device.py`, which also keeps its jobs on disk so
that an interrupted run can ask for them again.

- `eqe-snapshot.json`, `emerald-snapshot.json`: compiler targets recorded from EQE1
  and Emerald on 27 November 2026. They only need to contain the study's fixed sites.
- `emerald-capabilities.jsonl`: placeholder job limits for the planner.

Nothing here is read by a hardware run.

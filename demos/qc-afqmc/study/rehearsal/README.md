# Offline device snapshots

The two snapshots record EQE1 and Emerald on 27 November 2026. Tests use them to
check the full compiler targets, including unavailable sites and CZ edges. Both
snapshots have CZ fidelities. Only EQE1 has PRX and readout fidelities in these
recordings. The pinned Braket device now exposes those fields when Emerald
reports them. The post-run audit uses each run's own target snapshot.

With `STUDY_REHEARSAL=1`, the smoke protocol compiles for the EQE1 snapshot and
samples the emitted IQM programs locally. It marks both the primary and replay
results as simulated. Hardware runs query the live devices.

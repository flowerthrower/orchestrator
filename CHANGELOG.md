# Changelog

All notable changes to this project will be documented in this file.

The format is based on a mixture of [Keep a Changelog] and [Common Changelog].
This project adheres to [Semantic Versioning].

## [Unreleased]

### Changed

- 🔬 Run the H₃⁺ study independently on EQE1 and Emerald, collect results from
  up to eight jobs in parallel and replay EQE1 in 20 batches of 100. Separate
  classical propagation and retire the sequential H₂ and H₃⁺ protocols.
  ([study PR #1](https://github.com/flowerthrower/orchestrator/pull/1))
  ([**@burgholzer**])
- ⬆️ Deploy [Slurm 26.11.2] with security fixes for job launches, accounting,
  and Lua. QC-AFQMC requests no automatic requeue for measurement jobs to avoid
  duplicate submissions after node failures. ([#51]) ([**@burgholzer**])

## [0.2.0] - 2026-12-23

### Added

- Record MPI trajectory times and rank-zero broadcast and gather durations when
  the
  [AFQMC demo](https://github.com/flowerthrower/orchestrator/blob/72fceb0995113dab67f534e6bb40ac4810228d07/demos/qc-afqmc/qmc.py)
  runs with `AFQMC_WALKER_TIMINGS`.
- Replay the H₃⁺ study's measured shadows in their saved molecular-orbital basis
  with MPI walker streams indexed independently of the rank count.

### Changed

- ⬆️ Deploy [MQT Core 4.3.0], [QDMI-on-IQM 1.7.0], [IBM QDMI 1.2.0],
  [Amazon Braket QDMI 1.5.0], and [Pasqal QDMI 1.3.0]. QC-AFQMC reduces
  measurement startup time and publishes complete measurements atomically.
  ([#38]) ([**@burgholzer**])
- ⬆️ Deploy [Slurm 26.11.1] with fixes for recreated dynamic nodes, priority
  accrual for jobs waiting on dependencies, and accounting rollups. ([#34])
  ([**@burgholzer**])
- ⬆️ Deploy [Slurm 26.11.0] with upstream fixes for job completion and
  reservation accounting. ([#16]) ([**@burgholzer**])
- ⬆️ Run Slurm accounting on MariaDB 13.1 and upgrade system tables when reusing
  an accounting volume. ([#10], [#29]) ([**@burgholzer**])

### Fixed

- 🐛 Fix compilation for paused Amazon Braket devices and for IQM Garnet when
  its topology exposes fewer qubits than advertised. ([#15]) ([**@burgholzer**])
- 🐛 Build Slurm and MQT Core for baseline x86-64 so the amd64 image can run on
  workers with different CPU features. ([#14], [#15]) ([**@burgholzer**])

## [0.1.0] - 2026-11-16

✨This is the initial release of the MQSC Orchestrator. ([**@burgholzer**],
[**@flowerthrower**])

<!-- Version links -->

[unreleased]: https://github.com/munich-quantum-software/orchestrator/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/munich-quantum-software/orchestrator/releases/tag/v0.2.0
[0.1.0]: https://github.com/munich-quantum-software/orchestrator/releases/tag/v0.1.0

<!-- PR links (sorted by PR number in descending order) -->

[#51]: https://github.com/munich-quantum-software/orchestrator/pull/51
[#38]: https://github.com/munich-quantum-software/orchestrator/pull/38
[#34]: https://github.com/munich-quantum-software/orchestrator/pull/34
[#29]: https://github.com/munich-quantum-software/orchestrator/pull/29
[#16]: https://github.com/munich-quantum-software/orchestrator/pull/16
[#15]: https://github.com/munich-quantum-software/orchestrator/pull/15
[#14]: https://github.com/munich-quantum-software/orchestrator/pull/14
[#10]: https://github.com/munich-quantum-software/orchestrator/pull/10

<!-- Contributor -->

[**@burgholzer**]: https://github.com/burgholzer
[**@flowerthrower**]: https://github.com/flowerthrower

<!-- External version links -->

[MQT Core 4.3.0]: https://github.com/munich-quantum-toolkit/core/releases/tag/v4.3.0
[QDMI-on-IQM 1.7.0]: https://github.com/iqm-finland/QDMI-on-IQM/releases/tag/v1.7.0
[IBM QDMI 1.2.0]: https://github.com/munich-quantum-software/ibm-qdmi-device/releases/tag/v1.2.0
[Amazon Braket QDMI 1.5.0]: https://github.com/munich-quantum-software/amazon-braket-qdmi-device/releases/tag/v1.5.0
[Pasqal QDMI 1.3.0]: https://github.com/munich-quantum-software/pasqal-qdmi-device/releases/tag/v1.3.0
[Slurm 26.11.2]: https://github.com/SchedMD/slurm/releases/tag/slurm-26-11-2-1
[Slurm 26.11.1]: https://github.com/SchedMD/slurm/releases/tag/slurm-26-11-1-1
[Slurm 26.11.0]: https://github.com/SchedMD/slurm/releases/tag/slurm-26-11-0-1

<!-- General links -->

[Keep a Changelog]: https://keepachangelog.com/en/1.1.0/
[Common Changelog]: https://common-changelog.org/
[Semantic Versioning]: https://semver.org/

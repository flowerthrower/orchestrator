#!/bin/bash -l
# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

#SBATCH --job-name=paired-measure
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=8
#SBATCH --hint=nomultithread
#SBATCH --mem=8G
#SBATCH --time=24:00:00
#SBATCH --output=logs/%x-%j.out
#SBATCH --no-requeue
# The driver adds the site's partition and, for EQE1, the QPU resource on the command line.

set -euo pipefail
study=${1:?Pass the absolute study directory, followed by runner arguments}
shift
cd "$study"
# shellcheck source=/dev/null
source "$study/site.env"
# shellcheck source=slurm-stage.sh
source "$study/orchestrator/demos/qc-afqmc/study/slurm-stage.sh"
study_stage_start measure
study_runtime
study_stage_snapshot

export SRUN_CPUS_PER_TASK="${SLURM_CPUS_PER_TASK:-1}"
export EQE_MAX_CIRCUITS EQE_MAX_SHOTS_PER_JOB EQE_MAX_SHOTS_PER_CIRCUIT
study_stage_command srun --cpu-bind=cores python -u "$study_code/measure.py" "$@"

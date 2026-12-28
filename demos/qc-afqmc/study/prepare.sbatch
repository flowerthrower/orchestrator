#!/bin/bash -l
#SBATCH --job-name=paired-prepare
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=1
#SBATCH --hint=nomultithread
#SBATCH --mem=8G
#SBATCH --time=24:00:00
#SBATCH --output=logs/%x-%j.out
#SBATCH --no-requeue
# The driver adds the site's partition and QPU resource on the command line.

set -euo pipefail
study=${1:?Pass the absolute study directory and a fresh corpus directory}
shift
corpus=${1:?Pass a fresh output corpus directory}
shift
cd "$study"
source "$study/site.env"
source "$study/orchestrator/demos/qc-afqmc/study/slurm-stage.sh"
study_stage_start prepare
study_runtime
study_stage_snapshot
study_prepare "$corpus" "$@"

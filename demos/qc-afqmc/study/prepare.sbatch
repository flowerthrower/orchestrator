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
# Slurm 22.05 and later no longer pass the job's CPUs per task on to srun.
export SRUN_CPUS_PER_TASK="${SLURM_CPUS_PER_TASK:-1}"
aws_backend=${STUDY_AWS_BACKEND:-emerald}
molecule=${STUDY_MOLECULE:-h2}

plan_limits=()
if [[ ${STUDY_BUILD_PLAN:-0} == 1 ]]; then
    if [[ $aws_backend == emerald ]]; then
        if [[ ${STUDY_REHEARSAL:-0} != 1 ]]; then
            : "${AMZN_BRAKET_TASK_RESULTS_S3_URI:?Set your existing writable Stockholm s3://bucket/prefix}"
        fi
    elif [[ $aws_backend != none || $molecule != h2 ]]; then
        echo 'A hardware plan requires EQE1 plus Emerald, or H2 on EQE1 alone.' >&2; exit 1
    fi
    plan_limits=(--eqe-max-shots-per-circuit "${EQE_MAX_SHOTS_PER_CIRCUIT:?}"
                 --eqe-max-shots-per-job "${EQE_MAX_SHOTS_PER_JOB:?}")
    if [[ -n ${EQE_MAX_CIRCUITS:-} ]]; then plan_limits+=(--eqe-max-circuits "$EQE_MAX_CIRCUITS"); fi
    if [[ $aws_backend == emerald && -n ${EMERALD_MAX_SHOTS_PER_JOB:-} ]]; then plan_limits+=(--emerald-max-shots-per-job "$EMERALD_MAX_SHOTS_PER_JOB"); fi
    if [[ -n ${STUDY_SHOTS_PER_CIRCUIT:-} ]]; then plan_limits+=(--shots-per-circuit "$STUDY_SHOTS_PER_CIRCUIT"); fi
    if [[ -n ${STUDY_PAIRED_BATCH_SIZE:-} ]]; then plan_limits+=(--fixed-batch-size "$STUDY_PAIRED_BATCH_SIZE"); fi
fi

entry=("$study_code/prepare_paired.py" --output "$corpus")
if [[ ${STUDY_PREP_TRACE_CONTROL:-0} == 1 ]]; then
    entry=("$study_code/trace_control.py" --preparation "$corpus")
fi
targets=(--live-qdmi)
if [[ ${STUDY_REHEARSAL:-0} == 1 ]]; then
    # No hardware: compile for saved targets of both devices.
    targets=(--eqe-snapshot "$study_code/rehearsal/eqe-snapshot.json")
    if [[ $aws_backend != none ]]; then targets+=(--aws-snapshot "$study_code/rehearsal/emerald-snapshot.json"); fi
fi
study_stage_command --label compile srun --cpu-bind=cores uv run --no-project --active python -u \
    "${entry[@]}" --molecule "$molecule" "${targets[@]}" --aws-backend "$aws_backend" "$@"

if [[ ${STUDY_BUILD_PLAN:-0} == 1 ]]; then
    plan="$corpus/paired-plan.json"
    if [[ ${STUDY_REHEARSAL:-0} == 1 ]]; then
        plan_limits+=(--offline)
        if [[ $aws_backend == emerald ]]; then
            mkdir -p "$corpus/compile/emerald"
            cp "$study_code/rehearsal/emerald-capabilities.jsonl" "$corpus/compile/emerald/native.jsonl"
        fi
    fi
    study_stage_command --label plan uv run --no-project --active python "$study_code/plan_paired_run.py" \
        --corpus "$corpus" "${plan_limits[@]}" --output "$plan"
    sha256sum "$plan" > "$plan.sha256"
fi

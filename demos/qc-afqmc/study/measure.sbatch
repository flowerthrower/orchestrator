#!/bin/bash -l
#SBATCH --job-name=paired-measure
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=1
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
source "$study/site.env"
source "$study/orchestrator/demos/qc-afqmc/study/slurm-stage.sh"
study_stage_start measure
study_runtime
study_stage_snapshot

corpus=${STUDY_CORPUS:-$study/corpus}
if [[ -n ${STUDY_PREPARE_DEVICE:-} && ! -s $corpus/paired-plan.json ]]; then
    # An end-to-end arm: this job first builds the circuits and compiles them for its own
    # device. A resumed arm already has them.
    read -ra prepare_args <<< "${STUDY_PREPARE_ARGS:-}"
    study_prepare "$corpus" --device "$STUDY_PREPARE_DEVICE" "${prepare_args[@]}"
fi
runner=(srun --cpu-bind=cores uv run --no-project --active python -u
        "$study_code/run_precompiled.py" --orchestrator "$study/orchestrator" --corpus "$corpus")
if [[ ${STUDY_REHEARSAL:-0} == 1 ]]; then runner+=(--simulate); fi
if [[ ${1:-} == --trace-control ]]; then
    backend=${2:?Pass eqe or emerald}
    out=${3:?Pass a fresh control directory}
    shift 3
    if [[ $# != 0 && ( $# != 2 || $1 != --shots ) ]]; then
        echo 'Only --shots N may be overridden for the control.' >&2; exit 2
    fi
    case "$backend" in
        eqe) modes=(baseline traced) ;;
        emerald) modes=(traced baseline) ;;
        *) echo "Unsupported control backend: $backend" >&2; exit 2 ;;
    esac
    if [[ $# == 0 && ${STUDY_BUILD_PLAN:-0} == 1 ]]; then
        sha256sum --check "$corpus/paired-plan.json.sha256"
        shots=$(uv run --no-project --active python -c \
            'import json, sys; print(json.load(open(sys.argv[1]))["shots_per_circuit"])' "$corpus/paired-plan.json")
        set -- --shots "$shots"
    fi
    mkdir "$out"
    # One pair of jobs cannot tell the cost of tracing from the scatter between two jobs.
    # Repeat the pair, and swap which mode goes first so that drift does not favour one.
    for ((repeat = 1; repeat <= ${STUDY_CONTROL_REPEATS:-10}; repeat++)); do
        dir=$(printf '%s/%02d' "$out" "$repeat")
        mkdir "$dir"
        order=("${modes[@]}")
        if ((repeat % 2 == 0)); then order=("${modes[1]}" "${modes[0]}"); fi
        for mode in "${order[@]}"; do
            flag=--timing-baseline
            if [[ $mode == traced ]]; then flag=--native-trace; fi
            study_stage_command --label "$mode" "${runner[@]}" --backend "$backend" --limit 2 --batch-size 2 \
                --wait-seconds "${STUDY_CONTROL_WAIT_SECONDS:-10800}" --output "$dir/$mode" "$flag" "$@"
        done
    done
    exit 0
fi
if [[ ${STUDY_BUILD_PLAN:-0} == 1 ]]; then
    plan="$corpus/paired-plan.json"
    sha256sum --check "$plan.sha256"
    read -r digest _ < "$plan.sha256"
    set -- "$@" --paired-plan "$plan" "$digest"
fi
if [[ ${STUDY_RECOVERY_DRILL:-0} == 1 ]]; then
    # Leave the first process the way a killed job would, with its second batch accepted
    # and not collected. The second process must find that job again at the provider.
    code=0
    study_stage_command --label interrupted "${runner[@]}" "$@" --stop-after-accept 1 || code=$?
    if [[ $code != 75 ]]; then echo "The interrupted attempt ended with $code instead of 75." >&2; exit 1; fi
    set -- "$@" --resume
fi
study_stage_command --label srun "${runner[@]}" "$@"

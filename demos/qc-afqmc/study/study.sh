#!/usr/bin/env bash
# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

# The two primary jobs start independently. EQE1 reuses its open session for the replay.
set -euo pipefail

usage() {
    echo 'Usage: study.sh preflight
       study.sh {plan|submit|report} runs/NAME {h3plus-queued-smoke|h3plus-queued-full}
Use STUDY_REHEARSAL=1 with the smoke protocol for a local EQE1 rehearsal.' >&2
    exit 2
}

mode=${1:-}
code=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
study=${STUDY_ROOT:?Start this through study.sh in the site directory}
study=$(cd "$study" && pwd -P)
cd "$study"
# shellcheck source=/dev/null
source "$study/site.env"
source "$code/slurm-stage.sh"
py="$study/orchestrator/.venv/bin/python"
rehearsal=${STUDY_REHEARSAL:-0}

if [[ $mode == preflight ]]; then
    [[ $# == 1 ]] || usage
    exec bash "$code/preflight.sh" "$study"
fi
[[ $# == 3 ]] || usage
pair=$2
protocol=$3
if [[ $pair != /* ]]; then pair="$study/$pair"; fi
case "$protocol" in
    h3plus-queued-smoke) circuits=16; batch=4; duration=04:00:00 ;;
    h3plus-queued-full) circuits=2000; batch=100; duration=${STUDY_MEASURE_TIME:-2-00:00:00} ;;
    *) usage ;;
esac
jobs="$pair/jobs.tsv"

if [[ $mode == report ]]; then
    [[ -s $jobs && $(cat "$pair/protocol.txt") == "$protocol" ]] || usage
    study_runtime
    status=0
    while read -r stage reply; do
        python "$code/pipeline_timings.py" --logs "$study/logs" --output "$pair/${stage%-measure}-pipeline.json" \
            "${reply%%;*}" || status=1
    done < "$jobs"
    python "$code/audit.py" "$pair" || status=1
    exit "$status"
fi

[[ $mode == submit || $mode == plan ]] || usage
[[ $rehearsal == 0 || ( $rehearsal == 1 && $circuits == 16 ) ]] || usage
export STUDY_REHEARSAL=$rehearsal STUDY_SOURCE_LOCK="$pair/sources.tsv"

check_inputs() {
    local name
    [[ -x $py ]] || { echo 'Run install.sh first.' >&2; exit 1; }
    if [[ $rehearsal == 1 ]]; then return; fi
    if ((circuits > ${EQE_MAX_CIRCUITS:?} || circuits * 100 > ${EQE_MAX_SHOTS_PER_JOB:?} || 100 > ${EQE_MAX_SHOTS_PER_CIRCUIT:?})); then
        echo "The EQE1 job of $circuits circuits at 100 shots exceeds the site limits." >&2; exit 1
    fi
    for name in IQM_SERVER_URL IQM_QUANTUM_COMPUTER; do
        [[ -n ${!name:-} ]] || { echo "Set $name (site.env normally does)." >&2; exit 1; }
    done
    if [[ -n ${IQM_TOKENS_FILE:-} ]]; then
        [[ -r $IQM_TOKENS_FILE ]] || { echo "IQM_TOKENS_FILE is not readable: $IQM_TOKENS_FILE" >&2; exit 1; }
    elif [[ -z ${IQM_TOKEN:-} ]]; then
        echo 'Set IQM_TOKENS_FILE (preferred) or IQM_TOKEN for EQE1.' >&2; exit 1
    fi
    : "${AMZN_BRAKET_TASK_RESULTS_S3_URI:?Set your existing writable regional s3://bucket/prefix}"
    if [[ $AMZN_BRAKET_TASK_RESULTS_S3_URI != s3://?*/?* ]]; then
        echo 'AMZN_BRAKET_TASK_RESULTS_S3_URI must look like s3://bucket/prefix.' >&2; exit 1
    fi
    if [[ -z ${AWS_ACCESS_KEY_ID:-}${AWS_PROFILE:-}${AWS_WEB_IDENTITY_TOKEN_FILE:-} && ! -r ${AWS_SHARED_CREDENTIALS_FILE:-$HOME/.aws/credentials} ]]; then
        echo 'No AWS credentials found: set AWS_PROFILE or the AWS_* key variables.' >&2; exit 1
    fi
}

cancel_chain() {
    if ((${#submitted[@]})); then
        echo "Submission failed; cancelling the jobs already queued for this run: ${submitted[*]}" >&2
        scancel "${submitted[@]}" || echo "Cancel them yourself: scancel ${submitted[*]}" >&2
    fi
}

submitted=()
submit() {
    local stage=$1 reply
    shift
    # Nodes the site keeps out (site.env), as for every other job of the study.
    set -- ${STUDY_EXCLUDE_NODES:+--exclude="$STUDY_EXCLUDE_NODES"} --time="$duration" "$@"
    if [[ $mode == plan ]]; then
        printf '%s: sbatch --parsable --export=ALL --partition=%s' "$stage" "$STUDY_PARTITION"
        printf ' %q' "$@"
        printf '\n'
        return
    fi
    reply=$("$py" "$code/submit_stage.py" --export=ALL --partition="$STUDY_PARTITION" "$@") || return
    submitted+=("${reply%%;*}")
    printf '%s\t%s\n' "$stage" "$reply" >> "$jobs"
    printf '%s: %s\n' "$stage" "$reply" >&2
}

if [[ $mode == plan ]]; then
    echo "$protocol: $circuits circuits at 100 shots each. EQE1 single job, then $((circuits / batch)) x $batch."
else
    check_inputs
    mkdir -p "$study/logs" "$(dirname "$pair")"
    mkdir "$pair"  # Never reuse a directory that may already contain paid submissions.
    printf '%s\n' "$protocol" > "$pair/protocol.txt"
    study_source_lock > "$STUDY_SOURCE_LOCK"
    if [[ $rehearsal == 1 ]]; then touch "$pair/rehearsal"; fi
    trap cancel_chain ERR
fi

if [[ $rehearsal == 1 ]]; then
    submit eqe-single-measure "$code/measure.sbatch" "$study" "$pair" eqe "$protocol" --rehearsal
else
    export AWS_REGION="${STUDY_EMERALD_REGION:?}"
    submit eqe-single-measure --gres="${STUDY_EQE_GRES:?}" "$code/measure.sbatch" "$study" "$pair" eqe "$protocol"
    submit emerald-measure "$code/measure.sbatch" "$study" "$pair" emerald "$protocol"
fi

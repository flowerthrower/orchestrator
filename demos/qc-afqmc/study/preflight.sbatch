#!/bin/bash -l
# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

#SBATCH --job-name=paired-preflight
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=1
#SBATCH --hint=nomultithread
#SBATCH --mem=4G
#SBATCH --time=00:20:00
#SBATCH --no-requeue
#SBATCH --output=logs/%x-%j.out
# Test jobs of study.sh preflight. They start the stages' own launch lines with a probe
# instead of the payload and submit nothing to a quantum device, unless
# STUDY_PREFLIGHT_EQE_JOBS=1 asks for four one-circuit jobs that show whether EQE1 waits between jobs.
set -uo pipefail
study=${1:?Pass the absolute study directory}
cd "$study" || exit 1
# shellcheck source=/dev/null
source "$study/site.env"
# shellcheck source=slurm-stage.sh
source "$study/orchestrator/demos/qc-afqmc/study/slurm-stage.sh"
failed=0
# With the pins that the login node wrote, this compares them on the compute node as every stage does.
study_stage_start preflight || { echo 'preflight-job FAIL pinned sources on this node (git, sha256sum or a checkout; see above)'; failed=1; }
step() {
    local label=$1
    shift
    if study_stage_command --label "$label" "$@"; then echo "preflight-job PASS $label"; else
        local code=$?
        if [[ $code == 2 ]]; then echo "preflight-job WARN $label"; else echo "preflight-job FAIL $label (exit $code)"; failed=1; fi
    fi
}
probe="$study_code/preflight_probe.py"
study_runtime || { echo 'preflight-job FAIL modules and environment'; exit 1; }
study_stage_snapshot
export SRUN_CPUS_PER_TASK="${SLURM_CPUS_PER_TASK:-1}"
launch=(srun --cpu-bind=cores python -u "$probe")
step imports "${launch[@]}" imports
# shellcheck disable=SC2329  # Called by step through study_stage_command.
reach() {
    # Any HTTP answer shows that the node can reach the service; nothing is sent but the request line.
    local url=$1 reply
    reply=$(curl --silent --show-error --output /dev/null --max-time 20 \
        --write-out '%{http_code} connect %{time_connect}s tls %{time_appconnect}s total %{time_total}s' "$url") || return 1
    echo "network: $url answered $reply"
}
if [[ ${STUDY_REHEARSAL:-0} != 1 ]]; then
    step "network ${IQM_SERVER_URL:-EQE1}" reach "${IQM_SERVER_URL:?}"
    step 'device eqe' "${launch[@]}" device eqe
    if [[ ${STUDY_PREFLIGHT_EQE_JOBS:-0} == 1 ]]; then step 'EQE1 serves jobs without waits' "${launch[@]}" pause; fi
    export AWS_REGION="${STUDY_EMERALD_REGION:?}"
    for service in braket s3 sts; do
        step "network $service.$AWS_REGION" reach "https://$service.$AWS_REGION.amazonaws.com"
    done
    step 'device emerald' "${launch[@]}" device emerald
fi
exit "$failed"

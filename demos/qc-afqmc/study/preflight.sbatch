#!/bin/bash -l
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
#   qpu: next to EQE1, as preparation and measurement run
#   mpi: on several nodes, as propagation runs. If the nodes fail together, each is tried
#        with the first one, to name the node to keep out (STUDY_EXCLUDE_NODES).

set -uo pipefail
study=${1:?Pass the absolute study directory}
kind=${2:?Pass qpu or mpi}
cd "$study"
source "$study/site.env"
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
if [[ $kind == mpi ]]; then
    study_runtime mpi || { echo 'preflight-job FAIL modules and environment for MPI'; exit 1; }
    study_stage_snapshot
    study_mpi_launch
    # A broken link can hang a launcher instead of failing it.
    step mpirun timeout "${STUDY_PREFLIGHT_MPI_SECONDS:-300}" uv run --no-project --active "${mpi_launch[@]}" \
        "$VIRTUAL_ENV/bin/python" -u -m mpi4py "$probe" mpi "$SLURM_NNODES"
    if ((failed && SLURM_NNODES > 2)); then
        mapfile -t hosts < <(scontrol show hostnames "$SLURM_JOB_NODELIST")
        bad=() good=()
        for host in "${hosts[@]:1}"; do
            if [[ ${STUDY_MPI_LAUNCH:-mpirun} == srun ]]; then
                two=(srun --mpi=pmix --cpu-bind=cores --nodes=2 --ntasks=4 --ntasks-per-node=2 --nodelist="${hosts[0]},$host")
            else
                two=(mpirun --bind-to core -np 4 --host "${hosts[0]}:2,$host:2")
            fi
            if timeout 60 "${two[@]}" "$VIRTUAL_ENV/bin/python" -u -m mpi4py "$probe" pair 2 > /dev/null 2>&1; then
                good+=("$host")
            else
                bad+=("$host")
            fi
        done
        if ((${#bad[@]} == 0)); then
            echo "mpi: every node works with ${hosts[0]}, but not all together; see the launcher's message above"
        elif ((${#good[@]} == 0)); then
            echo "mpi: no node works with ${hosts[0]}: keep ${hosts[0]} out (STUDY_EXCLUDE_NODES) and run preflight again"
        else
            echo "mpi: fail with ${hosts[0]}: ${bad[*]}. Keep them out (STUDY_EXCLUDE_NODES) and run preflight again"
        fi
    fi
    exit "$failed"
fi
study_runtime || { echo 'preflight-job FAIL modules and environment'; exit 1; }
study_stage_snapshot
export SRUN_CPUS_PER_TASK="${SLURM_CPUS_PER_TASK:-1}"
launch=(srun --cpu-bind=cores uv run --no-project --active python -u "$probe")
step imports "${launch[@]}" imports
step 'compile cores' "${launch[@]}" cores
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
    if [[ ${STUDY_PREFLIGHT_EMERALD:-1} == 1 ]]; then
        export AWS_REGION="${STUDY_EMERALD_REGION:?}"
        for service in braket s3 sts; do
            step "network $service.$AWS_REGION" reach "https://$service.$AWS_REGION.amazonaws.com"
        done
        export STUDY_PREFLIGHT_CAPABILITIES="$study_stage_prefix.emerald-capabilities.json"
        step 'device emerald' "${launch[@]}" device emerald
    fi
fi
exit "$failed"

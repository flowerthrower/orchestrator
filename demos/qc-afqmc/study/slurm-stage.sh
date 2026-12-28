# Shared by the study driver and its batch scripts. The caller sets $study to the site
# directory (site.env, orchestrator/, providers/, runs/, logs/) and sources site.env first.
study_code="$study/orchestrator/demos/qc-afqmc/study"

# Load modules of this site and make sure that each one is really there: some module
# systems report success for a name they do not know, and their shell functions do not
# survive "set -u".
study_modules() {
    local name nounset=0 status=0 loaded
    case $- in *u*) nounset=1; set +u ;; esac
    { source "$STUDY_MODULE_INIT" && module use -p "$STUDY_MODULE_PATH" && module load "$@"; } || status=$?
    loaded=$(module -t list 2>&1) || true
    if ((nounset)); then set -u; fi
    if ((status)); then echo "Loading the modules failed: $*" >&2; return 1; fi
    for name in "$@"; do
        if [[ $loaded != *"$name"* ]]; then echo "Module $name did not load. Check STUDY_MODULE_PATH in site.env." >&2; return 1; fi
    done
}

# Load the site's libraries and the study environment. Pass "mpi" for propagation.
# Every failure returns non-zero, also where the caller's "set -e" is not in effect.
study_runtime() {
    local mpi=${1:-} cxx ssl curl http2 mpi_lib
    if [[ -n ${STUDY_MODULE_INIT:-} ]]; then
        # shellcheck disable=SC2086  # module names are a space-separated list
        if [[ $mpi == mpi ]]; then
            study_modules $STUDY_MODULES_MPI $STUDY_MODULES_RUN || return 1
        else
            study_modules $STUDY_MODULES_RUN || return 1
        fi
        cxx=$(dirname "$(readlink -f "$(g++ -print-file-name=libstdc++.so.6)")") || return 1
        if [[ $mpi == mpi ]]; then
            mpi_lib=$(ompi_info --parsable --path libdir | sed -n 's/^path:libdir://p') || return 1
            [[ -n $mpi_lib ]] || { echo 'ompi_info did not name the MPI library directory.' >&2; return 1; }
            export LD_LIBRARY_PATH="$mpi_lib:$cxx${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
        else
            ssl=$(pkg-config --variable=libdir openssl) || return 1
            curl=$(pkg-config --variable=libdir libcurl) || return 1
            http2=$(pkg-config --variable=libdir libnghttp2) || return 1
            export LD_LIBRARY_PATH="$cxx:$ssl:$curl:$http2${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
        fi
    fi
    export PATH="$HOME/.local/bin:$PATH"
    if [[ ! -r $study/orchestrator/.venv/bin/activate ]]; then
        echo 'orchestrator/.venv is missing: run install.sh build.' >&2; return 1
    fi
    source "$study/orchestrator/.venv/bin/activate" || return 1
    export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
}

# The checkout directory of a provider package named in sources.lock.
study_provider_dir() {
    case "$1" in
        mqt-core) echo providers/core ;;
        iqm-qdmi) echo providers/iqm ;;
        amazon-braket-qdmi) echo providers/braket ;;
        aws-sdk-cpp) echo providers/aws-sdk-cpp ;;
        *) echo "Unknown package in sources.lock: $1" >&2; return 1 ;;
    esac
}

# Fail when a checkout has tracked changes, and say so apart from a git that does not work here.
study_clean_checkout() {
    local directory=$1 status=0
    shift
    git -C "$study/$directory" diff --quiet "$@" HEAD -- || status=$?
    if ((status == 1)); then echo "Tracked sources differ from HEAD in $directory" >&2; fi
    if ((status > 1)); then echo "git could not compare $directory with its HEAD on $(hostname) (exit $status)" >&2; fi
    return "$status"
}

# Pin the sources used by jobs that can spend hours waiting in the queue.
study_source_lock() {
    local repo revision expected package version url directory
    for repo in orchestrator orchestrator/demos/qc-afqmc/upstream; do
        study_clean_checkout "$repo" --ignore-submodules=untracked || return 1
        revision=$(git -C "$study/$repo" rev-parse HEAD) || return 1
        printf '%s\t%s\n' "$repo" "$revision"
    done
    expected=$(git -C "$study/orchestrator" rev-parse HEAD:demos/qc-afqmc/upstream) || return 1
    [[ $revision == "$expected" ]] || { echo "Wrong AFQMC submodule revision" >&2; return 1; }
    if [[ -f $study/orchestrator.rev ]]; then
        read -r expected _ < "$study/orchestrator.rev"
        revision=$(git -C "$study/orchestrator" rev-parse HEAD)
        [[ $revision == "$expected" ]] || { echo "orchestrator is not at the revision in orchestrator.rev" >&2; return 1; }
    fi
    if [[ ${STUDY_REHEARSAL:-0} != 1 ]]; then
        while read -r package version expected url <&3; do
            if [[ -z $package || $package == \#* ]]; then continue; fi
            directory=$(study_provider_dir "$package") || return 1
            study_clean_checkout "$directory" || return 1
            revision=$(git -C "$study/$directory" rev-parse HEAD) || return 1
            [[ $revision == "$expected" ]] || { echo "$directory is not at the locked revision $expected" >&2; return 1; }
            printf '%s\t%s\t%s\n' "$directory" "$revision" "$version"
        done 3< "$study_code/sources.lock"
    fi
    (cd "$study/orchestrator" && sha256sum uv.lock) || return 1
    (cd "$study" && sha256sum site.env)
}

# Source this file in the batch shell. Only stage boundaries write to disk.
study_stage_mark() {
    local uptime=''
    if [[ -r /proc/uptime ]]; then read -r uptime _ < /proc/uptime; fi
    printf '%s\t%s\t%s\t%s\t%s\n' "$1" "$(date -u +%s%N)" "$uptime" "${2:-}" "${3:-}" >> "$study_stage_events"
}

# Record what the scheduler and the node looked like. Call it after study_runtime and
# before the first timed payload; nothing in here may stop the job.
study_stage_snapshot() {
    local prefix=$study_stage_prefix submit eligible start
    # Some BEAST controllers do not have the JSON serializer or slurmdbd.
    if ! TZ=UTC SLURM_TIME_FORMAT=standard timeout 10s scontrol --details show job "$SLURM_JOB_ID" > "$STUDY_SLURM_ALLOCATION"; then
        printf 'Slurm allocation snapshot unavailable for job %s\n' "$SLURM_JOB_ID" >&2
        printf 'NodeList=%s BatchHost=%s\n' "${SLURM_JOB_NODELIST:-}" "${SLURMD_NODENAME:-${HOSTNAME:-}}" > "$STUDY_SLURM_ALLOCATION"
        if read -r submit eligible start < <(TZ=UTC SLURM_TIME_FORMAT=standard timeout 10s squeue --noheader -j "$SLURM_JOB_ID" \
                -O 'SubmitTime:30,EligibleTime:30,StartTime:30' 2>/dev/null) && [[ -n $start ]]; then
            printf 'SubmitTime=%s EligibleTime=%s StartTime=%s\n' "$submit" "$eligible" "$start" >> "$STUDY_SLURM_ALLOCATION"
        fi
    fi
    # Names starting with SLURM_ or SBATCH_ only: credentials never reach this file.
    # The subshell keeps a failing or unset-variable probe away from the job itself.
    (
        set +eu
        env | grep -E '^(SLURM|SBATCH)_' | sort > "$prefix.slurm-env.txt"
        {
            printf 'utc\t%s\n' "$(date -u +%Y-%m-%dT%H:%M:%S.%NZ)"
            printf 'host\t%s\n' "$(hostname)"
            printf 'kernel\t%s\n' "$(uname -srm)"
            printf 'uv\t%s\n' "$(uv --version 2>&1)"
            printf 'python\t%s\n' "$(python -VV 2>&1 | tr '\n' ' ')"
            printf 'ld_library_path\t%s\n' "$LD_LIBRARY_PATH"
            echo '--- cpu'; lscpu 2>&1
            echo '--- clock'; timeout 5s chronyc -n tracking 2>&1 || timeout 5s timedatectl show 2>&1
            echo '--- modules'; module list 2>&1
        } > "$prefix.host.txt" 2>&1
    ) || true
}

study_stage_start() {
    study_stage_prefix="$study/logs/paired-$1-${SLURM_JOB_ID:?}.attempt-${SLURM_RESTART_COUNT:-0}"
    study_stage_events="$study_stage_prefix.events.tsv"
    export STUDY_SLURM_ALLOCATION="$study_stage_prefix.allocation.txt"
    study_stage_signal=''
    study_stage_mark batch_start
    trap 'study_stage_mark batch_exit "$?"' EXIT
    # Slurm sends SIGTERM at the time limit and on scancel, and SIGKILL after KillWait. Without this
    # trap bash stops at once and the exit mark carries the status of an earlier command. With it
    # the running payload ends first, and its own status reaches the marks and Slurm.
    trap 'study_stage_signal=TERM; study_stage_mark batch_signal "" TERM' TERM
    if [[ -n ${STUDY_SOURCE_LOCK:-} ]]; then
        study_source_lock | diff -u "$STUDY_SOURCE_LOCK" -
    fi
}

study_stage_command() {
    local status=0
    local label=$1
    if [[ $1 == --label ]]; then label=$2; shift 2; fi
    if [[ -n ${study_stage_signal:-} ]]; then
        echo "Not starting $label: the job received SIG$study_stage_signal." >&2
        return 143
    fi
    study_stage_mark payload_start '' "$label"
    "$@" || status=$?
    study_stage_mark payload_exit "$status" "$label"
    return "$status"
}

# Build the circuits, compile them for the selected devices into a fresh corpus and fix the
# batch plan. The preparation job calls this, and so does an arm that prepares for itself.
study_prepare() {
    local corpus=$1 aws_backend=${STUDY_AWS_BACKEND:-emerald} molecule=${STUDY_MOLECULE:-h2} plan
    local -a plan_limits=() entry targets
    shift
    if [[ ${STUDY_BUILD_PLAN:-0} == 1 ]]; then
        if [[ $aws_backend == emerald ]]; then
            if [[ ${STUDY_REHEARSAL:-0} != 1 ]]; then
                : "${AMZN_BRAKET_TASK_RESULTS_S3_URI:?Set your existing writable Stockholm s3://bucket/prefix}"
            fi
        elif [[ $aws_backend != none || $molecule != h2 ]]; then
            echo 'A hardware plan requires EQE1 plus Emerald, or H2 on EQE1 alone.' >&2; return 1
        fi
        plan_limits=(--eqe-max-shots-per-circuit "${EQE_MAX_SHOTS_PER_CIRCUIT:?}"
                     --eqe-max-shots-per-job "${EQE_MAX_SHOTS_PER_JOB:?}")
        if [[ -n ${EQE_MAX_CIRCUITS:-} ]]; then plan_limits+=(--eqe-max-circuits "$EQE_MAX_CIRCUITS"); fi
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
    # Slurm 22.05 and later no longer pass the job's CPUs per task on to srun.
    study_stage_command --label compile env SRUN_CPUS_PER_TASK="${SLURM_CPUS_PER_TASK:-1}" \
        srun --cpu-bind=cores uv run --no-project --active python -u \
        "${entry[@]}" --molecule "$molecule" "${targets[@]}" --aws-backend "$aws_backend" "$@"

    if [[ ${STUDY_BUILD_PLAN:-0} == 1 ]]; then
        plan="$corpus/paired-plan.json"
        if [[ ${STUDY_REHEARSAL:-0} == 1 ]]; then
            plan_limits+=(--offline)
        fi
        study_stage_command --label plan uv run --no-project --active python "$study_code/plan_paired_run.py" \
            --corpus "$corpus" "${plan_limits[@]}" --output "$plan"
        sha256sum "$plan" > "$plan.sha256"
    fi
}

# The command that starts one process per Slurm task for MPI. Open MPI's mpirun needs
# Slurm support or ssh between nodes; a site with neither sets STUDY_MPI_LAUNCH=srun,
# and Slurm starts the ranks through PMIx.
study_mpi_launch() {
    if [[ ${STUDY_MPI_LAUNCH:-mpirun} == srun ]]; then
        mpi_launch=(srun --mpi=pmix --cpu-bind=cores --ntasks="$SLURM_NTASKS")
    else
        mpi_launch=(mpirun --bind-to core --map-by slot:PE=1 -np "$SLURM_NTASKS")
    fi
}

# Count the partition's nodes that can host propagation ranks: responsive, of the site's node
# shape, and not in STUDY_EXCLUDE_NODES. Every job also gets that list as --exclude, so a
# node with a broken network stays out of the layout and out of the jobs.
study_usable_nodes() {
    local rows
    rows=$(study_nodes) || return 1
    awk 'NF {n++} END {print n + 0}' <<< "$rows"
}

# The same nodes, one "NAME STATE" per line.
study_nodes() {
    local skip=' ' hosts
    if [[ -n ${STUDY_EXCLUDE_NODES:-} ]]; then
        hosts=$(scontrol show hostnames "$STUDY_EXCLUDE_NODES") || return 1
        skip=" $(tr '\n' ' ' <<< "$hosts")"
    fi
    sinfo --noheader --exact -N -p "$STUDY_PARTITION" -o '%N %T %X %Y %m' |
        awk -v cores="$STUDY_NODE_CORES" -v memory="$((STUDY_NODE_MEMORY_GB * 1024))" -v skip="$skip" '
            index(skip, " " $1 " ") == 0 && $2 ~ /^(idle|allocated|mixed|completing|planned)[+-]?$/ &&
            $3 * $4 == cores && $5 >= memory && !seen[$1]++ {print $1, $2}'
}

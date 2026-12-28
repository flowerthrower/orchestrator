#!/usr/bin/env bash
# Check what a run needs from this site before anything waits in a queue for hours.
# Every check runs and is timed; the summary says what to fix. Usage: study.sh preflight
#   STUDY_PREFLIGHT_JOBS=0       login-node checks only, no test jobs
#   STUDY_PREFLIGHT_EMERALD=0    skip Emerald (H2 on EQE1 only)
#   STUDY_PREFLIGHT_WAIT_SECONDS how long to wait for the test jobs (default 1800)
set -uo pipefail
study=$(cd "${1:?Pass the study directory}" && pwd -P)
cd "$study"
source "$study/site.env"
source "$study/orchestrator/demos/qc-afqmc/study/slurm-stage.sh"
export PATH="$HOME/.local/bin:$PATH"
rehearsal=${STUDY_REHEARSAL:-0}
emerald=${STUDY_PREFLIGHT_EMERALD:-1}
mkdir -p "$study/logs"
stamp=$(date -u +%Y%m%dT%H%M%SZ)
report="$study/logs/preflight-$stamp.tsv"
detail="$study/logs/preflight-$stamp.log"
failed=0
warned=0
python="$study/orchestrator/.venv/bin/python"
source_lock="$study/logs/preflight-$stamp.sources.tsv"

# check LABEL COMMAND...: the command prints one line. Exit 0 passes, 2 warns, anything else fails.
check() {
    local label=$1 start status=0 text word=PASS
    shift
    start=$(date -u +%s%N)
    printf '\n== %s\n' "$label" >> "$detail"
    text=$("$@" 2>> "$detail") || status=$?
    if [[ $status == 2 ]]; then word=WARN; warned=$((warned + 1)); elif [[ $status != 0 ]]; then word=FAIL; failed=$((failed + 1)); fi
    printf '%s\t%s\t%s\t%s\t%s\n' "$label" "$start" "$(date -u +%s%N)" "$status" "$text" >> "$report"
    printf '%s  %s%s\n' "$word" "$label" "${text:+: $text}"
}

tools() {
    local missing=() tool have
    for tool in git uv sbatch srun scontrol sinfo squeue scancel sha256sum timeout flock tar zstd curl awk diff; do
        command -v "$tool" > /dev/null || missing+=("$tool")
    done
    if ((${#missing[@]})); then echo "not on PATH: ${missing[*]}"; return 1; fi
    have=$(uv --version | awk '{print $2}')
    if [[ $(printf '%s\n' 0.13.5 "$have" | sort -V | head -n 1) != 0.13.5 ]]; then
        echo "uv $have is older than 0.13.5, which the dependency lock needs: run 'uv self update'"; return 1
    fi
    echo "uv $have, $(git --version), $(sbatch --version)"
}

site() {
    local name missing=()
    for name in STUDY_PARTITION STUDY_NODE_CORES STUDY_NODE_MEMORY_GB STUDY_MAX_WALLTIME_MINUTES; do
        [[ -n ${!name:-} ]] || missing+=("$name")
    done
    if [[ $rehearsal != 1 ]]; then
        for name in STUDY_EQE_GRES STUDY_EMERALD_REGION IQM_SERVER_URL IQM_QUANTUM_COMPUTER; do
            [[ -n ${!name:-} ]] || missing+=("$name")
        done
    fi
    if [[ -n ${STUDY_MODULE_INIT:-} ]]; then
        for name in STUDY_MODULE_PATH STUDY_MODULES_RUN STUDY_MODULES_MPI; do [[ -n ${!name:-} ]] || missing+=("$name"); done
        [[ -r $STUDY_MODULE_INIT ]] || { echo "STUDY_MODULE_INIT is not readable: $STUDY_MODULE_INIT"; return 1; }
        [[ -d $STUDY_MODULE_PATH ]] || { echo "STUDY_MODULE_PATH is not a directory: $STUDY_MODULE_PATH"; return 1; }
    fi
    if ((${#missing[@]})); then echo "site.env leaves unset: ${missing[*]}"; return 1; fi
    echo "partition $STUDY_PARTITION, ${STUDY_NODE_CORES}-core nodes with $STUDY_NODE_MEMORY_GB GiB${STUDY_EXCLUDE_NODES:+, never on $STUDY_EXCLUDE_NODES}"
}

partition() {
    local rows usable limit
    rows=$(sinfo --noheader --exact -N -p "$STUDY_PARTITION" -o '%T %X %Y %m %l') || return 1
    [[ -n $rows ]] || { echo "sinfo lists no nodes in partition $STUDY_PARTITION"; return 1; }
    usable=$(study_usable_nodes) || { echo "scontrol does not read STUDY_EXCLUDE_NODES=$STUDY_EXCLUDE_NODES as a host list"; return 1; }
    limit=$(awk 'NR == 1 {print $5}' <<< "$rows")
    if ((usable == 0)); then echo "no responsive ${STUDY_NODE_CORES}-core node with $STUDY_NODE_MEMORY_GB GiB outside STUDY_EXCLUDE_NODES; sinfo shows: $(sort -u <<< "$rows" | head -n 3 | tr '\n' ';')"; return 1; fi
    echo "$usable responsive node(s) of the expected shape, partition time limit ${limit:-unknown}"
}

resource() {
    local rows name=${STUDY_EQE_GRES%:*}
    rows=$(sinfo --noheader -N -p "$STUDY_PARTITION" -o '%N %T %G' | sort -u | grep -F "$name") || {
        echo "no node of $STUDY_PARTITION offers $name; sinfo -o '%N %G' shows what it calls the QPU"; return 1; }
    if [[ -n ${STUDY_EXCLUDE_NODES:-} ]]; then
        local skip
        skip=$(scontrol show hostnames "$STUDY_EXCLUDE_NODES" | tr '\n' ' ')
        rows=$(awk -v skip=" $skip" 'index(skip, " " $1 " ") == 0' <<< "$rows")
        [[ -n $rows ]] || { echo "STUDY_EXCLUDE_NODES=$STUDY_EXCLUDE_NODES excludes every node that offers $name"; return 1; }
    fi
    echo "$STUDY_EQE_GRES on: $(tr '\n' ';' <<< "$rows")"
}

environment() {
    (
        study_runtime mpi > /dev/null || exit 1
        study_runtime > /dev/null || exit 1
        # The MPI library may load on compute nodes only; the test job with MPI reports it.
        echo "modules load, $(python -VV 2>&1 | head -n 1); MPI ranks started by ${STUDY_MPI_LAUNCH:-mpirun}"
    )
}

sources() {
    local lock
    [[ -x $python ]] || { echo 'orchestrator/.venv is missing: run install.sh'; return 1; }
    lock=$(STUDY_REHEARSAL=$rehearsal study_source_lock) || { echo 'checkouts differ from the pinned revisions (details in the log)'; return 1; }
    # The test jobs compare their node's view of the sources with this, as every stage of a run does.
    printf '%s\n' "$lock" > "$source_lock"
    echo "Orchestrator $(awk '$1 == "orchestrator" {print substr($2, 1, 12)}' <<< "$lock"), AFQMC $(awk '$1 ~ /upstream$/ {print substr($2, 1, 12)}' <<< "$lock"), $(grep -c '^providers/' <<< "$lock") provider checkouts at their locked commits"
}

space() {
    local free
    free=$(df -Pk "$study" | awk 'NR == 2 {print int($4 / 1048576)}')
    [[ -n $free ]] || { echo "df reports nothing for $study"; return 2; }
    if ((free < 20)); then echo "$free GiB free in $study; traces and results of a full run need up to 20 GiB"; return 2; fi
    echo "$free GiB free in $study"
}

limits() {
    local name missing=()
    for name in EQE_MAX_CIRCUITS EQE_MAX_SHOTS_PER_JOB EQE_MAX_SHOTS_PER_CIRCUIT; do [[ -n ${!name:-} ]] || missing+=("$name"); done
    if ((${#missing[@]})); then echo "set before submitting (confirmed EQE1 limits): ${missing[*]}"; return 2; fi
    if ((EQE_MAX_CIRCUITS < 2000 || EQE_MAX_SHOTS_PER_JOB < 200000 || EQE_MAX_SHOTS_PER_CIRCUIT < 100)); then
        echo "the limits you set do not admit the single EQE1 job of h2-eqe-full (2,000 circuits, 200,000 shots)"; return 2
    fi
    echo "EQE1 limits admit every protocol: $EQE_MAX_CIRCUITS circuits and $EQE_MAX_SHOTS_PER_JOB shots per job"
}

# Names of credential sources only. No value is read into a variable that is printed.
aws_credentials() {
    [[ -n ${AMZN_BRAKET_TASK_RESULTS_S3_URI:-} ]] || { echo 'AMZN_BRAKET_TASK_RESULTS_S3_URI is not set'; return 1; }
    [[ $AMZN_BRAKET_TASK_RESULTS_S3_URI == s3://*/* ]] || { echo 'AMZN_BRAKET_TASK_RESULTS_S3_URI must look like s3://bucket/prefix'; return 1; }
    if [[ -n ${AWS_SESSION_TOKEN:-} ]]; then
        echo 'temporary AWS keys in the environment: sbatch copies them into each job, where they cannot be renewed. They must outlive queue plus measurement; a profile in ~/.aws is re-read instead'
        return 2
    fi
    if [[ -n ${AWS_ACCESS_KEY_ID:-} ]]; then echo 'long-term AWS keys from the environment'; return 0; fi
    if [[ -n ${AWS_PROFILE:-} ]]; then
        # Key names of the profile only. A sign-in session ends after hours; a measurement can last days.
        if awk -v want="$AWS_PROFILE" '
                /^[[:space:]]*\[/ {
                    name = $0
                    sub(/^[[:space:]]*\[[[:space:]]*/, "", name); sub(/[[:space:]]*\].*$/, "", name); sub(/^profile[[:space:]]+/, "", name)
                    inside = (name == want)
                }
                inside && /^[[:space:]]*sso_/ { found = 1 }
                END { exit !found }' "${AWS_CONFIG_FILE:-$HOME/.aws/config}" 2> /dev/null; then
            echo "AWS profile $AWS_PROFILE signs in through IAM Identity Center. The sign-in lasts only the hours your administrator set and must outlive queue plus measurement (check: aws configure export-credentials --profile $AWS_PROFILE --format env-no-export | grep EXPIRATION), or use a profile with access keys"
            return 2
        fi
        # A session token beside the keys marks temporary credentials, e.g. copied from the access portal.
        if awk -v want="$AWS_PROFILE" '
                /^[[:space:]]*\[/ { name = $0; sub(/^[[:space:]]*\[[[:space:]]*/, "", name); sub(/[[:space:]]*\].*$/, "", name); inside = (name == want) }
                inside && /^[[:space:]]*aws_session_token[[:space:]]*=/ { found = 1 }
                END { exit !found }' "${AWS_SHARED_CREDENTIALS_FILE:-$HOME/.aws/credentials}" 2> /dev/null; then
            echo "AWS profile $AWS_PROFILE holds temporary keys (aws_session_token). They expire after hours and must outlive queue plus measurement: renew them right before a short run, and use long-term access keys for a full one"
            return 2
        fi
        echo "AWS profile $AWS_PROFILE; its credentials are read on the compute node"; return 0
    fi
    if [[ -n ${AWS_WEB_IDENTITY_TOKEN_FILE:-} ]]; then echo 'AWS web identity token file'; return 0; fi
    if [[ -r ${AWS_SHARED_CREDENTIALS_FILE:-$HOME/.aws/credentials} ]]; then echo 'default profile of the shared AWS credentials file'; return 0; fi
    echo 'no AWS credentials found: set AWS_PROFILE or the AWS key variables'; return 1
}

admits() {
    local what=$1
    shift
    sbatch --test-only --partition="$STUDY_PARTITION" ${STUDY_EXCLUDE_NODES:+--exclude="$STUDY_EXCLUDE_NODES"} "$@" 2>&1 | tail -n 1 | sed "s/^/$what: /"
    return "${PIPESTATUS[0]}"
}

layout() {
    local flags
    flags=$(bash "$study_code/walker-layout.sh" "$study" 1200) || { echo 'Slurm validated no layout for 1,200 walkers (details in the log)'; return 1; }
    echo "1,200 walkers: $flags (minutes)"
}

# Submit a test job, wait for it, and print what its steps reported.
job() {
    local id deadline log events lines rows
    id=$(sbatch --parsable --export=ALL --partition="$STUDY_PARTITION" ${STUDY_EXCLUDE_NODES:+--exclude="$STUDY_EXCLUDE_NODES"} "$@") || { echo 'sbatch refused the test job (details in the log)'; return 1; }
    id=${id%%;*}
    echo "queued as job $id" >&2
    deadline=$(( $(date +%s) + ${STUDY_PREFLIGHT_WAIT_SECONDS:-1800} ))
    log="$study/logs/paired-preflight-$id.out"
    events="$study/logs/paired-preflight-$id.attempt-0.events.tsv"
    while ! grep -q '^batch_exit' "$events" 2> /dev/null; do
        # A job that Slurm no longer lists has ended. No answer from Slurm says nothing: ask again.
        if rows=$(squeue --noheader -o '%i' 2>> "$detail") && ! awk '{print $1}' <<< "$rows" | grep -qx "$id"; then break; fi
        if (($(date +%s) > deadline)); then echo "job $id is still queued or running; read $log when it has finished"; return 2; fi
        sleep 10
    done
    for _ in 1 2 3 4 5 6; do if grep -q '^batch_exit' "$events" 2> /dev/null; then break; fi; sleep 5; done
    # -a: a stray NUL byte from a launcher makes grep treat the log as binary and print nothing.
    lines=$(grep -ah '^preflight-job\|^imports:\|^cores:\|^device \|^pause:\|^mpi:\|^network:' "$log" 2> /dev/null | tr -d '\0' | tr '\n' ';')
    cat "$log" >> "$detail" 2> /dev/null
    if ! grep -q '^batch_exit' "$events" 2> /dev/null; then echo "job $id left no exit mark; see $log. $lines"; return 1; fi
    if [[ $(awk -F '\t' '$1 == "batch_exit" {print $4}' "$events") != 0 ]]; then echo "job $id failed; see $log. $lines"; return 1; fi
    # A job that exits cleanly but reports no passed step has shown nothing.
    if ! grep -aq '^preflight-job PASS' "$log"; then echo "job $id ended without reporting a passed step; see $log. $lines"; return 1; fi
    if grep -aq '^preflight-job WARN' "$log"; then echo "job $id: $lines"; return 2; fi
    echo "job $id: $lines"
}

# Propagation may land on any allowed node, and nodes of one partition can differ. Test every
# allowed node that is free now in one MPI job, and say which ones stayed untested.
# The EQE1 and Emerald arms of a paired run take one whole node each. They start together only
# if two nodes are idle; with one, Slurm runs them one after the other.
parallel_nodes() {
    local rows idle count
    rows=$(study_nodes) || { echo 'sinfo or scontrol failed'; return 1; }
    idle=$(awk '$2 ~ /^idle/ {print $1}' <<< "$rows" | paste -sd, -)
    count=$(awk -F, '{print NF}' <<< "$idle")
    if ((count >= 2)); then echo "$count idle nodes ($idle): both arms can start together"; return 0; fi
    echo "${count} idle node(s)${idle:+ ($idle)}: the EQE1 and Emerald arms would run one after the other. Submit a paired run when two nodes are idle (sinfo -N -p $STUDY_PARTITION)"
    return 2
}

mpi_nodes() {
    local rows free busy count need text status=0  # need: nodes of the full propagation layout
    rows=$(study_nodes) || { echo 'sinfo or scontrol failed'; return 1; }
    free=$(awk '$2 ~ /^(idle|mixed)/ {print $1}' <<< "$rows" | paste -sd, -)
    busy=$(awk '$2 !~ /^(idle|mixed)/ {print $1}' <<< "$rows" | paste -sd, -)
    count=$(awk -F, '{print NF}' <<< "$free")
    if ((count < 2)); then
        # Nothing to choose from: let Slurm pick two nodes when they come free.
        job --nodes=2 --ntasks=4 --ntasks-per-node=2 "$study_code/preflight.sbatch" "$study" mpi
        return
    fi
    text=$(job --nodes="$count" --ntasks=$((2 * count)) --ntasks-per-node=2 --nodelist="$free" --time=00:30:00 \
        "$study_code/preflight.sbatch" "$study" mpi) || status=$?
    need=$(awk -F '\t' '$1 == "Slurm admits propagation"' "$report" | grep -o -- '--nodes=[0-9]*' | cut -d= -f2)
    if [[ $status == 0 && -n $busy ]]; then
        text+=" Not tested, in use by other jobs: $busy."
        if [[ -n $need ]] && ((count < need)); then
            text+=" The full propagation takes $need nodes and only $count are tested: run preflight again when more are free, or add the untested ones to STUDY_EXCLUDE_NODES"
            status=2
        fi
    fi
    echo "$text"
    return "$status"
}

echo "Preflight of $study ($(date -u +%Y-%m-%dT%H:%M:%SZ)); details in $detail"
check 'tools' tools
check 'site.env' site
check 'partition and nodes' partition
if [[ $rehearsal != 1 ]]; then check 'QPU resource' resource; fi
check 'modules and environment' environment
check 'pinned sources' sources
if [[ -s $source_lock ]]; then export STUDY_SOURCE_LOCK="$source_lock"; fi
check 'disk space' space
gres=()
if [[ $rehearsal != 1 ]]; then
    gres=(--gres="${STUDY_EQE_GRES:-}")
    check 'EQE1 limits' limits
    if [[ $emerald == 1 ]]; then check 'AWS credentials and bucket' aws_credentials; fi
fi
check 'Slurm admits preparation' admits prepare ${gres[@]+"${gres[@]}"} --cpus-per-task=2 --time="${STUDY_PREP_TIME:-1-00:00:00}" \
    "$study_code/prepare.sbatch" "$study" "$study/runs"
check 'Slurm admits measurement' admits measure ${gres[@]+"${gres[@]}"} --time="${STUDY_MEASURE_TIME:-2-00:00:00}" \
    "$study_code/measure.sbatch" "$study"
if [[ $rehearsal != 1 && $emerald == 1 ]]; then check 'two idle nodes for the paired arms' parallel_nodes; fi
check 'Slurm admits propagation' layout
if [[ ${STUDY_PREFLIGHT_JOBS:-1} == 1 ]]; then
    STUDY_PREFLIGHT_EMERALD=$emerald check 'test job next to the QPU' job ${gres[@]+"${gres[@]}"} --cpus-per-task=2 \
        "$study_code/preflight.sbatch" "$study" qpu
    check 'test job with MPI on every free node' mpi_nodes
fi
echo
if ((failed)); then
    echo "$failed check(s) failed, $warned warning(s). Fix the failures before submitting anything; see $detail"
    exit 1
fi
echo "All checks passed with $warned warning(s). Timings are in $report"

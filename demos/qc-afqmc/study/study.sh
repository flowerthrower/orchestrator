#!/usr/bin/env bash
# Plan, submit, resume or report one protocol of the paired AFQMC study.
# Site names come from $STUDY_ROOT/site.env; this file holds the study logic only.
set -euo pipefail

usage() {
    cat >&2 <<'EOF'
Usage: study.sh preflight
       study.sh {plan|submit|report} runs/NAME PROTOCOL
       study.sh resume runs/NAME PROTOCOL ARM
Protocols:
  h3plus-control   two H3+ circuits in one job, ten times traced and ten times untraced, on EQE1 and Emerald
  h3plus-smoke     16 H3+ circuits in batches of 4 on EQE1 and Emerald
  h3plus-full      2,000 H3+ circuits in batches of 100 on EQE1 and Emerald
  h2-eqe-smoke     16 H2 circuits on EQE1: batches of 4, then all in one job
  h3plus-recovery  8 H3+ circuits per device; the measurement is interrupted after its
                   second job is accepted and has to find that job again
  h2-eqe-full      2,000 H2 circuits on EQE1: batches of 100, then all in one job
  h3plus-queued-smoke  16 H3+ circuits, run as h3plus-queued-full runs
  h3plus-queued-full   2,000 H3+ circuits, no propagation. The EQE1 arm and the Emerald arm
                   each run end to end in one job: build the circuits, compile them for
                   that device, submit all 20 batches of 100, then collect them. EQE1
                   then runs its circuits once more as one job. The drivers wait in
                   their own way.
  smoke            the control, both smoke protocols and the recovery drill, each in
                   its own subdirectory
A smoke protocol runs the code of its full protocol with small numbers.
STUDY_REHEARSAL=1 runs a smoke protocol on the local simulator: no QPU, no AWS.
EOF
    exit 2
}

mode=${1:-}
code=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
study=${STUDY_ROOT:?Start this through study.sh in the site directory}
study=$(cd "$study" && pwd -P)
cd "$study"
source "$study/site.env"
source "$code/slurm-stage.sh"
py=(uv run --no-project --python 3.14 python)
if [[ -x $study/orchestrator/.venv/bin/python ]]; then
    py=("$study/orchestrator/.venv/bin/python")
fi
rehearsal=${STUDY_REHEARSAL:-0}

if [[ $mode == preflight ]]; then
    [[ $# == 1 ]] || usage
    exec bash "$code/preflight.sh" "$study"
fi
case "$mode" in
    plan|submit|report) [[ $# == 3 ]] || usage ;;
    resume) [[ $# == 4 ]] || usage ;;
    *) usage ;;
esac
pair=$2
protocol=$3
resume_arm=${4:-}
if [[ $pair != /* ]]; then pair="$study/$pair"; fi

if [[ $protocol == smoke ]]; then
    [[ $mode != resume ]] || { echo 'Resume one protocol in its own directory, for example runs/NAME/h3plus-smoke.' >&2; exit 2; }
    status=0
    # A rehearsal has no control part. Its report must not need the variable a second time.
    if [[ $mode == report && ! -e $pair/h3plus-control ]] && grep -qs offline_rehearsal "$pair"/*/corpus/paired-plan.json; then
        rehearsal=1
    fi
    for part in h3plus-control h3plus-smoke h2-eqe-smoke h3plus-recovery; do
        if [[ $rehearsal == 1 && $part == h3plus-control ]]; then continue; fi
        if ! bash "$code/study.sh" "$mode" "$pair/$part" "$part"; then
            status=1
            # A failed submission must not leave half of the smoke chain behind unnoticed.
            if [[ $mode == submit ]]; then
                echo "Submission of $part failed. Earlier parts stay queued: see $pair/*/jobs.tsv." >&2
                exit 1
            fi
        fi
    done
    exit "$status"
fi

case "$protocol" in
    h3plus-control|h3plus-smoke|h3plus-full|h3plus-recovery) molecule=h3plus; aws_backend=emerald; arms=(eqe emerald) ;;
    h2-eqe-smoke|h2-eqe-full) molecule=h2; aws_backend=none; arms=(eqe eqe-single) ;;
    h3plus-queued-smoke|h3plus-queued-full) molecule=h3plus; aws_backend=emerald; arms=(eqe emerald eqe-single); queued=1 ;;
    *) echo "Unknown protocol: $protocol" >&2; usage ;;
esac
scale=${protocol##*-}
queued=${queued:-0}
# The control and the recovery drill end with their measurements, and so does a queued
# run: the propagation of the paired run already gives the classical part.
propagation=1
if [[ $scale == control || $scale == recovery || $queued == 1 ]]; then propagation=0; fi
single=0
if [[ " ${arms[*]} " == *' eqe-single '* ]]; then single=1; fi
# The simulator behind the Emerald arm of a rehearsal keeps no job to find again.
# Nor does it take more than one circuit per job, so a queued rehearsal runs on the EQE1 stand-in alone.
drill_arms() {
    if [[ $rehearsal == 1 && $scale == recovery ]]; then arms=(eqe); fi
    if [[ $rehearsal == 1 && $queued == 1 ]]; then arms=(eqe eqe-single); fi
}
drill_arms
if [[ $rehearsal == 1 && $scale != smoke && $scale != recovery ]]; then
    echo 'STUDY_REHEARSAL=1 supports the smoke protocols and the recovery drill only.' >&2; exit 2
fi

jobs="$pair/jobs.tsv"
shots=100
prep_cpus=1
if [[ $molecule == h3plus ]]; then prep_cpus=2; fi
case "$scale" in
    full)
        circuits=2000; batch=100; walkers=1200; steps=600
        prep_time=${STUDY_PREP_TIME:-1-00:00:00}
        measure_time=${STUDY_MEASURE_TIME:-2-00:00:00}
        eqe_wait=${STUDY_EQE_WAIT_SECONDS:-21600}
        emerald_wait=${STUDY_EMERALD_WAIT_SECONDS:-86400}
        single_wait=${STUDY_EQE_SINGLE_WAIT_SECONDS:-86400}
        ;;
    smoke)
        circuits=16; batch=4; walkers=4; steps=2
        prep_time=00:30:00
        measure_time=04:00:00
        eqe_wait=3600; emerald_wait=10800; single_wait=3600
        ;;
    recovery)
        # No propagation follows; the runner only records these two numbers.
        circuits=8; batch=4; walkers=4; steps=2
        prep_time=00:30:00
        measure_time=04:00:00
        eqe_wait=3600; emerald_wait=10800
        ;;
    control)
        # Ten traced and ten untraced jobs per device, one after the other, each behind the device's queue.
        circuits=2; batch=2; walkers=0; steps=0
        prep_time=00:30:00
        measure_time=1-00:00:00
        ;;
esac

# Where an arm's circuits are. An arm of a queued run prepares for its own device; the
# single EQE1 job reuses what the EQE1 arm compiled.
arm_corpus() {
    if [[ $queued == 1 ]]; then echo "$pair/corpus-${1%-single}"; else echo "$pair/corpus"; fi
}

# The newest job submitted for a stage, and every job submitted for it.
job_id() {
    awk -v stage="$1" '$1 == stage {split($2,id,";"); last=id[1]} END {if (last == "") exit 1; print last}' "$jobs"
}
job_ids() {
    awk -v stage="$1" '$1 == stage {split($2,id,";"); printf "%s ", id[1]}' "$jobs"
}

submitted=()
submit() {
    local stage=$1 reply
    shift
    # Nodes the site keeps out (site.env), as for every other job of the study.
    set -- ${STUDY_EXCLUDE_NODES:+--exclude="$STUDY_EXCLUDE_NODES"} "$@"
    if [[ $mode == plan ]]; then
        printf '%s: sbatch --parsable --export=ALL --partition=%s' "$stage" "$STUDY_PARTITION" >&3
        printf ' %q' "$@" >&3
        printf '\n' >&3
        printf '%s\n' "$stage"
        return
    fi
    reply=$("${py[@]}" "$code/submit_stage.py" --export=ALL --partition="$STUDY_PARTITION" "$@") || return
    printf '%s\t%s\n' "$stage" "$reply" >> "$jobs"
    printf '%s: %s\n' "$stage" "$reply" >&2
    printf '%s\n' "${reply%%;*}"
}

# Runner arguments for one arm. Smoke and full differ in numbers only.
measurement_args() {
    local arm=$1 wait=$eqe_wait
    if [[ $arm == emerald ]]; then wait=$emerald_wait; fi
    measurement=(--backend "${arm%-single}" --output "$pair/$arm" --walkers "$walkers" --steps "$steps")
    if [[ $arm == eqe-single ]]; then
        wait=$single_wait
        measurement+=(--eqe-single-batch)
    fi
    if [[ $queued == 1 ]]; then measurement+=(--submit-first --waiting device); fi
    measurement+=(--wait-seconds "$wait")
    if [[ $rehearsal != 1 ]]; then
        measurement+=(--native-trace)
        # Wire capture needs every request of the arm in one file, so only a fresh measurement has it.
        if [[ $scale == smoke && ! -f $pair/$arm/measure.jsonl ]]; then measurement+=(--capture-wire); fi
    fi
}

walker_layout() {
    if [[ $scale == full ]]; then
        layout=$(bash "$code/walker-layout.sh" "$study" "$walkers")
    else
        # Two nodes and two ranks on each: the smallest job that crosses a node boundary.
        layout="--nodes=${STUDY_SMOKE_NODES:-2} --ntasks=4 --ntasks-per-node=$((4 / ${STUDY_SMOKE_NODES:-2})) --mem=8G --time=30"
    fi
    read -ra walker_args <<< "$layout"
}

export_settings() {
    export STUDY_CORPUS="$pair/corpus" STUDY_AWS_BACKEND=$aws_backend STUDY_MOLECULE=$molecule
    export STUDY_SOURCE_LOCK="$pair/sources.tsv" STUDY_REHEARSAL=$rehearsal
    export STUDY_BUILD_PLAN=1 STUDY_PREP_TRACE_CONTROL=0 STUDY_RECOVERY_DRILL=0
    unset STUDY_PREPARE_DEVICE STUDY_PREPARE_ARGS
    if [[ $scale == recovery ]]; then export STUDY_RECOVERY_DRILL=1; fi
    if [[ $rehearsal == 1 ]]; then
        # No device is asked, so the planner gets limits that admit every smoke schedule.
        export EQE_MAX_CIRCUITS="${EQE_MAX_CIRCUITS:-2000}" EQE_MAX_SHOTS_PER_JOB="${EQE_MAX_SHOTS_PER_JOB:-200000}" \
               EQE_MAX_SHOTS_PER_CIRCUIT="${EQE_MAX_SHOTS_PER_CIRCUIT:-100}"
    fi
    export STUDY_SHOTS_PER_CIRCUIT=$shots STUDY_PAIRED_BATCH_SIZE=$batch
    if [[ $scale == control ]]; then export STUDY_BUILD_PLAN=0 STUDY_PREP_TRACE_CONTROL=1; fi
    if [[ $aws_backend == emerald ]]; then export AWS_REGION="${STUDY_EMERALD_REGION:?}"; fi
}

# Everything that would stop a job after it has waited in the queue is checked here first.
check_inputs() {
    local name
    [[ -x $study/orchestrator/.venv/bin/python ]] || { echo 'Run install.sh first: orchestrator/.venv is missing.' >&2; exit 1; }
    if [[ $scale != control ]]; then
        : "${EQE_MAX_CIRCUITS:?Set the confirmed EQE1 circuit limit per job}" \
          "${EQE_MAX_SHOTS_PER_JOB:?Set the confirmed EQE1 shot limit per job}" \
          "${EQE_MAX_SHOTS_PER_CIRCUIT:?Set the confirmed EQE1 shot limit per circuit}"
        if ((batch > EQE_MAX_CIRCUITS || batch * shots > EQE_MAX_SHOTS_PER_JOB || shots > EQE_MAX_SHOTS_PER_CIRCUIT)); then
            echo "A batch of $batch circuits at $shots shots exceeds the EQE1 limits you set." >&2; exit 1
        fi
        if [[ $single == 1 ]] && ((circuits > EQE_MAX_CIRCUITS || circuits * shots > EQE_MAX_SHOTS_PER_JOB)); then
            echo "The single EQE1 job of $circuits circuits at $shots shots exceeds the EQE1 limits you set." >&2; exit 1
        fi
    fi
    if [[ $rehearsal == 1 ]]; then return; fi
    for name in IQM_SERVER_URL IQM_QUANTUM_COMPUTER; do
        [[ -n ${!name:-} ]] || { echo "Set $name (site.env normally does)." >&2; exit 1; }
    done
    if [[ -n ${IQM_TOKENS_FILE:-} ]]; then
        [[ -r $IQM_TOKENS_FILE ]] || { echo "IQM_TOKENS_FILE is not readable: $IQM_TOKENS_FILE" >&2; exit 1; }
    elif [[ -z ${IQM_TOKEN:-} ]]; then
        echo 'Set IQM_TOKENS_FILE (preferred) or IQM_TOKEN for EQE1.' >&2; exit 1
    fi
    if [[ $aws_backend == emerald ]]; then
        : "${AMZN_BRAKET_TASK_RESULTS_S3_URI:?Set your existing writable regional s3://bucket/prefix}"
        if [[ $AMZN_BRAKET_TASK_RESULTS_S3_URI != s3://*/* ]]; then
            echo 'AMZN_BRAKET_TASK_RESULTS_S3_URI must look like s3://bucket/prefix.' >&2; exit 1
        fi
        if [[ -z ${AWS_ACCESS_KEY_ID:-}${AWS_PROFILE:-}${AWS_WEB_IDENTITY_TOKEN_FILE:-} && ! -r ${AWS_SHARED_CREDENTIALS_FILE:-$HOME/.aws/credentials} ]]; then
            echo 'No AWS credentials found: set AWS_PROFILE or the AWS_* key variables.' >&2; exit 1
        fi
    fi
}

cancel_chain() {
    if ((${#submitted[@]})); then
        echo "Submission failed; cancelling the jobs already queued for this run: ${submitted[*]}" >&2
        scancel "${submitted[@]}" || echo "Cancel them yourself: scancel ${submitted[*]}" >&2
    fi
}

if [[ $mode == plan || $mode == submit ]]; then
    if [[ $mode == plan ]]; then exec 3>&1; fi
    export_settings
    if [[ $propagation == 1 ]]; then walker_layout; fi
    if [[ $mode == submit ]]; then
        check_inputs
        if [[ -e $pair ]]; then
            echo "$pair exists. Every submission needs a new directory; an interrupted arm continues with: study.sh resume" >&2
            exit 1
        fi
        mkdir -p "$study/logs" "$(dirname "$pair")"
        mkdir "$pair"
        printf '%s\n' "$protocol" > "$pair/protocol.txt"
        study_source_lock > "$STUDY_SOURCE_LOCK"
        if [[ $propagation == 1 ]]; then printf '%s\n' "$layout" > "$pair/walker-layout.txt"; fi
        if [[ $scale == control ]]; then mkdir "$pair/control"; fi
        trap cancel_chain ERR
    else
        printf 'STUDY_CORPUS=%q STUDY_BUILD_PLAN=%s STUDY_AWS_BACKEND=%s STUDY_MOLECULE=%s STUDY_REHEARSAL=%s\n' \
            "$(arm_corpus ARM)" "$STUDY_BUILD_PLAN" "$STUDY_AWS_BACKEND" "$STUDY_MOLECULE" "$STUDY_REHEARSAL"
        if [[ $scale != control ]]; then
            printf '%s: %s batches of %s circuits, %s shots per circuit, per device.\n' "$protocol" "$((circuits / batch))" "$batch" "$shots"
            if [[ $single == 1 ]]; then printf 'EQE1 replay: one batch of %s circuits.\n' "$circuits"; fi
            if [[ $queued == 1 ]]; then
                printf 'Each paired arm builds its circuits and compiles them for its own device in its measurement job.\n'
                printf 'Every batch of an arm is submitted before its first is collected; the drivers wait in their own way.\n'
            fi
            if [[ $propagation == 1 ]]; then printf 'Propagation: %s walkers, %s steps, %s\n' "$walkers" "$steps" "$layout"; fi
        fi
    fi

    gres=()
    if [[ $rehearsal != 1 ]]; then gres=(--gres="${STUDY_EQE_GRES:?}"); fi
    prep_args=(--shadows "$circuits" --shots "$shots")
    if [[ $scale != control && $rehearsal != 1 ]]; then prep_args+=(--defer-validation); fi
    if [[ $molecule == h3plus && $scale != control ]]; then prep_args+=(--one-step-trial); fi
    if [[ $scale == control ]]; then prep_args+=(--live-qdmi --molecule "$molecule" --aws-backend "$aws_backend"); fi
    prep=''
    if [[ $queued != 1 ]]; then
        prep=$(submit prepare ${gres[@]+"${gres[@]}"} --cpus-per-task="$prep_cpus" --time="$prep_time" \
            "$code/prepare.sbatch" "$study" "$STUDY_CORPUS" "${prep_args[@]}")
        submitted+=("$prep")
    fi

    previous=$prep
    for arm in "${arms[@]}"; do
        backend=${arm%-single}
        # Each paired arm follows preparation, or prepares for itself in a queued run.
        # The single EQE1 job follows the EQE1 batches.
        after=$prep
        if [[ $arm == eqe-single ]]; then after=$measure_eqe; fi
        options=()
        if [[ -n $after ]]; then options=(--dependency="afterok:$after" --kill-on-invalid-dep=yes); fi
        if [[ $backend == eqe && $rehearsal != 1 ]]; then options+=("${gres[@]}"); fi
        arm_settings=(STUDY_CORPUS="$(arm_corpus "$arm")")
        if [[ $queued == 1 && $arm != eqe-single ]]; then
            # One compiler process beside the one that drives it.
            options+=(--cpus-per-task=2)
            arm_settings+=(STUDY_PREPARE_DEVICE="$backend" STUDY_PREPARE_ARGS="${prep_args[*]}")
        fi
        if [[ $scale == control ]]; then
            id=$(submit "$backend-control" ${options[@]+"${options[@]}"} --time="$measure_time" "$code/measure.sbatch" "$study" \
                --trace-control "$backend" "$pair/control/$backend")
            submitted+=("$id")
            continue
        fi
        measurement_args "$arm"
        # The command substitution is a subshell: these settings reach this job alone.
        measure=$(export "${arm_settings[@]}"
                  if [[ $mode == plan && $queued == 1 ]]; then printf '%s settings: %s\n' "$arm-measure" "${arm_settings[*]}" >&3; fi
                  submit "$arm-measure" ${options[@]+"${options[@]}"} --time="$measure_time" "$code/measure.sbatch" "$study" "${measurement[@]}")
        submitted+=("$measure")
        previous=$measure
        eval "measure_${arm//-/_}=\$measure"
    done
    if [[ $propagation == 1 ]]; then
        for arm in "${arms[@]}"; do
            eval "measure=\$measure_${arm//-/_}"
            dependency="afterok:$measure"
            # Propagation fills whole nodes for a day or more. It must not start while the
            # single EQE1 job still waits for a core next to the QPU.
            if [[ $aws_backend == none && $previous != "$measure" ]]; then dependency+=",afterany:$previous"; fi
            id=$(submit "$arm-propagate" --dependency="$dependency" --kill-on-invalid-dep=yes \
                "${walker_args[@]}" "$code/propagate.sbatch" "$study" "$pair/$arm")
            submitted+=("$id")
        done
    fi
    trap - ERR
    exit 0
fi

[[ -f $jobs ]] || { echo "No submitted run in $pair" >&2; exit 1; }
recorded=$(cat "$pair/protocol.txt")
[[ $recorded == "$protocol" ]] || { echo "$pair was submitted as $recorded, not $protocol." >&2; exit 1; }
if grep -qs offline_rehearsal "$pair"/corpus*/paired-plan.json; then rehearsal=1; fi
drill_arms
# Only the arms that were submitted. A rehearsal whose preparation failed leaves no plan to tell it by.
submitted=()
for arm in "${arms[@]}"; do
    if grep -q "^$arm-measure[[:space:]]" "$jobs"; then submitted+=("$arm"); fi
done
if ((${#submitted[@]})); then arms=("${submitted[@]}"); fi

if [[ $mode == resume ]]; then
    [[ $scale != control && $scale != recovery ]] || { echo "$protocol is a short test: submit it again as a new run instead." >&2; exit 2; }
    found=0
    for arm in "${arms[@]}"; do if [[ $arm == "$resume_arm" ]]; then found=1; fi; done
    ((found)) || { echo "$protocol has the arms: ${arms[*]}" >&2; exit 2; }
    [[ -s $(arm_corpus "$resume_arm")/paired-plan.json ]] || { echo "Preparation did not finish in $pair; submit a new run instead." >&2; exit 1; }
    # What the arm still needs: nothing but propagation, the rest of an interrupted
    # measurement, or its whole measurement because an earlier job never let it start.
    need=measure
    if [[ -s $pair/$resume_arm/measurements.json ]]; then
        [[ $propagation == 1 ]] || { echo "$resume_arm has its measurements, and $protocol ends there: nothing is left to do." >&2; exit 0; }
        need=propagate
    elif [[ -f $pair/$resume_arm/measure.jsonl ]]; then
        need=resume
    fi
    # Two processes on one arm would each collect and submit. The earlier jobs must be gone.
    earlier="$(job_ids "$resume_arm-measure")$(job_ids "$resume_arm-propagate")"
    earlier=${earlier% }
    active=''
    if [[ -n $earlier ]]; then
        # The whole queue, filtered here: asking for single job IDs fails once Slurm has forgotten them.
        queue=$(squeue --noheader -o '%i %T' 2> /dev/null) || { echo 'Slurm did not answer squeue; try the resume again.' >&2; exit 1; }
        active=$(awk -v ids=" $earlier " 'index(ids, " " $1 " ") {printf "%s %s;", $1, $2}' <<< "$queue")
    fi
    if [[ -n $active ]]; then
        echo "$resume_arm still has jobs in the queue ($active). Wait for them or scancel them first." >&2
        exit 1
    fi
    echo "$resume_arm: submitting ${need/resume/the rest of the measurement} $([[ $need == propagate || $propagation == 0 ]] || echo 'and propagation')" >&2
    export_settings
    export STUDY_CORPUS="$(arm_corpus "$resume_arm")"
    check_inputs
    # The jobs compare the sources with the record of the first submission; find a difference now.
    lock=$(study_source_lock) || { echo 'The sources are not at their pinned revisions.' >&2; exit 1; }
    if ! diff -u "$STUDY_SOURCE_LOCK" - <<< "$lock" >&2; then
        # A finished measurement stays what it is when the Orchestrator commit moved, for example
        # to a fix of propagation, or when site.env changed, for example to keep a slow node out.
        # The AFQMC code, the providers and the Python packages must be the ones that measured.
        measured() { awk -F'\t' '$1 != "orchestrator" && $0 !~ /  site\.env$/' "$@"; }
        if [[ $need != propagate ]] || ! diff <(measured "$STUDY_SOURCE_LOCK") <(measured <<< "$lock") > /dev/null; then
            echo 'The sources changed since this run was submitted.' >&2; exit 1
        fi
        export STUDY_SOURCE_LOCK="$pair/$resume_arm/propagation-sources.tsv"
        printf '%s\n' "$lock" > "$STUDY_SOURCE_LOCK"
        echo "$resume_arm: propagating with another Orchestrator commit or site.env than the measurement used (see above); recorded in $STUDY_SOURCE_LOCK" >&2
    fi
    if [[ $propagation == 1 ]]; then walker_layout; fi
    backend=${resume_arm%-single}
    options=()
    if [[ $backend == eqe && $rehearsal != 1 ]]; then options=(--gres="${STUDY_EQE_GRES:?}"); fi
    trap cancel_chain ERR
    dependency=()
    if [[ $need != propagate ]]; then
        measurement_args "$resume_arm"
        if [[ $need == resume ]]; then measurement+=(--resume); fi
        measure=$(submit "$resume_arm-measure" ${options[@]+"${options[@]}"} --time="$measure_time" "$code/measure.sbatch" "$study" \
            "${measurement[@]}")
        submitted+=("$measure")
        dependency=(--dependency="afterok:$measure" --kill-on-invalid-dep=yes)
    fi
    if [[ $propagation == 1 ]]; then
        submit "$resume_arm-propagate" ${dependency[@]+"${dependency[@]}"} "${walker_args[@]}" \
            "$code/propagate.sbatch" "$study" "$pair/$resume_arm" >/dev/null
    fi
    trap - ERR
    exit 0
fi

# Report. Every step writes its own file; a failing step does not hide the others.
status=0
study_runtime || { echo 'Could not load the study environment for the report; run it inside an srun shell.' >&2; exit 1; }
report_log="$pair/report-$(date -u +%Y%m%dT%H%M%SZ).tsv"
timed() {
    local label=$1 start code=0
    shift
    start=$(date -u +%s%N)
    "$@" || code=$?
    printf '%s\t%s\t%s\t%s\n' "$label" "$start" "$(date -u +%s%N)" "$code" >> "$report_log"
    return "$code"
}
if ! python -c 'import mqt.core.mlir, mqt.core.qdmi, qiskit' 2>"$pair/report-import-error.txt"; then
    echo "This node cannot load the study environment (see $pair/report-import-error.txt)." >&2
    echo "Run the report on a compute node: srun -p $STUDY_PARTITION -n1 --mem=8G -t 01:00:00 bash study.sh report ..." >&2
    exit 1
fi
rm -f "$pair/report-import-error.txt"
if [[ $scale == control ]]; then
    timed trace-control python "$code/trace_control.py" "$pair/control" || status=1
    exit "$status"
fi
complete=()
for arm in "${arms[@]}"; do
    # shellcheck disable=SC2046
    if timed "pipeline-$arm" python "$code/pipeline_timings.py" --logs "$study/logs" --output "$pair/$arm-pipeline.json" \
            $(job_ids prepare) $(job_ids "$arm-measure") $(job_ids "$arm-propagate"); then
        :
    else
        echo "$arm: no Slurm timings yet; see the message above." >&2; status=1
    fi
    if [[ ! -s $pair/$arm/measurements.json ]]; then
        echo "$arm: no measurements yet. Check squeue -j $(job_id "$arm-measure") and logs/paired-measure-$(job_id "$arm-measure").out;" \
             "an interrupted arm continues with: study.sh resume $2 $protocol $arm" >&2
        if [[ -s $pair/$arm/accepted-jobs.jsonl ]]; then
            echo "$arm: $(grep -c . "$pair/$arm/accepted-jobs.jsonl") provider job(s) were accepted; their results are kept and are not requested twice." >&2
        fi
        status=1
        continue
    fi
    complete+=("$arm")
done
if ((${#complete[@]} == 0)); then exit 1; fi
if [[ $scale == recovery ]]; then
    :   # two measurement processes per arm: their records are read from the event files directly
elif [[ $queued == 1 ]]; then
    # The event browser draws one batch after the other. Batches that wait in the queue together
    # overlap, and it would assign their driver calls to the wrong batch.
    echo 'No event browser for a queued run; its records are in ARM/measure.jsonl and ARM/native.jsonl.' >&2
elif ((${#complete[@]} == ${#arms[@]})); then
    timed timeline python "$code/plot_timings.py" "$pair/${arms[1]}" --compare-with "$pair/eqe" -o "$pair/event-browser.html" || status=1
else
    timed timeline python "$code/plot_timings.py" "$pair/${complete[0]}" -o "$pair/event-browser-${complete[0]}.html" || status=1
fi
timed audit python "$code/audit.py" "$pair" "${complete[@]}" || status=1
if ((${#complete[@]} != ${#arms[@]})); then status=1; fi
exit "$status"

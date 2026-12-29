#!/usr/bin/env bash
# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

# Print propagation flags for the fewest nodes that finish in the fewest walker waves
# Slurm accepts on this site. Usage: walker-layout.sh STUDY_DIR WALKERS
set -euo pipefail
study=${1:?Pass the absolute study directory}
walkers=${2:?Pass the number of walkers}
# shellcheck source=/dev/null
source "$study/site.env"
code="$study/orchestrator/demos/qc-afqmc/study"
cores=${STUDY_NODE_CORES:?} memory=${STUDY_NODE_MEMORY_GB:?}
# One wave is one walker per rank and ensemble: the concurrency pilot took 6.8 h for
# 600 steps. Allow STUDY_WAVE_MINUTES per wave and one hour for setup.
wave=${STUDY_WAVE_MINUTES:-540}
limit=${STUDY_MAX_WALLTIME_MINUTES:?}
source "$code/slurm-stage.sh"
nodes=$(study_usable_nodes)
((nodes > 0)) || { echo "No responsive $cores-core $STUDY_PARTITION nodes with $memory GiB outside STUDY_EXCLUDE_NODES." >&2; exit 1; }
waves_for() { echo $(( (walkers + $1 - 1) / $1 )); }
minutes_for() { echo $(( 60 + wave * $(waves_for "$1") )); }
flags_for() {
    echo "--nodes=$(( ($1 + cores - 1) / cores )) --ntasks=$1 --ntasks-per-node=$cores --mem=${memory}G --time=$(minutes_for "$1")"
}
probe() {
    local args
    read -ra args <<< "$(flags_for "$1")"
    sbatch --test-only --partition="$STUDY_PARTITION" ${STUDY_EXCLUDE_NODES:+--exclude="$STUDY_EXCLUDE_NODES"} "${args[@]}" "$code/propagate.sbatch" "$study" "$study/runs" >&2
}
# Fewer ranks than this would exceed the site's wall limit.
floor=$(( (walkers + (limit - 60) / wave - 1) / ((limit - 60) / wave) ))
best=0
high=$((nodes * cores))
if ((high > walkers)); then high=$walkers; fi
while ((high >= floor)); do
    if probe "$high"; then best=$high; break; fi
    # Within one wave count the walltime stays fixed. Look for an account
    # limit between fully occupied nodes without testing every rank count.
    waves=$(waves_for "$high")
    low=$(( (walkers + waves - 1) / waves ))
    if ((low < high)) && probe "$low"; then
        best=$low
        while ((best + 1 < high)); do
            mid=$(( (best + high) / 2 ))
            if probe "$mid"; then best=$mid; else high=$mid; fi
        done
        break
    fi
    high=$((low - 1))
done
((best > 0)) || { echo 'Slurm did not validate a production layout. See its diagnostics above.' >&2; exit 1; }
# More ranks only help when they save a whole wave: keep the wave count, free the other nodes.
waves=$(waves_for "$best")
ranks=$(( (walkers + waves - 1) / waves ))
if ((ranks < best)) && ! probe "$ranks"; then ranks=$best; fi
flags_for "$ranks"

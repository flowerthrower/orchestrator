#!/bin/bash -l
#SBATCH --job-name=paired-propagate
#SBATCH --nodes=2
#SBATCH --ntasks=64
#SBATCH --ntasks-per-node=32
#SBATCH --cpus-per-task=1
#SBATCH --hint=nomultithread
#SBATCH --mem=64G
#SBATCH --time=24:00:00
#SBATCH --output=logs/%x-%j.out
#SBATCH --open-mode=append
#SBATCH --requeue
# The driver adds the site's partition and the walker layout on the command line.

set -euo pipefail
study=${1:?Pass the absolute study directory}
output=${2:?Pass the absolute run output directory}
cd "$study"
source "$study/site.env"
source "$study/orchestrator/demos/qc-afqmc/study/slurm-stage.sh"
study_stage_start propagate
study_runtime mpi
study_stage_snapshot

revision=$(uv run --no-project --active python - "$output/measurements.json" <<'PY'
import json
import sys
with open(sys.argv[1]) as stream:
    print(json.load(stream).get("upstream_revision", ""))
PY
)
upstream="$study/orchestrator/demos/qc-afqmc/upstream"
if [[ $(git -C "$upstream" rev-parse HEAD) != "$revision" ]]; then
    echo "Propagation needs the AFQMC revision that prepared these measurements ($revision)." >&2
    exit 1
fi
git -C "$upstream" diff --quiet HEAD -- examples/hybrid_quantum_algorithms/Quantum_Monte_Carlo_Chemistry/afqmc

# A repeated propagation of the same measurements keeps the earlier result. It continues
# from the walker checkpoints of an earlier job that a time limit or a node failure stopped.
attempt="${SLURM_JOB_ID}-${SLURM_RESTART_COUNT:-0}"
for file in summary.json results.npz walkers.npz energies.png; do
    if [[ -e $output/$file ]]; then mv "$output/$file" "$output/$file.before-$attempt"; fi
done

export AFQMC_WALKER_TIMINGS="$output/walkers-$attempt.json"
study_mpi_launch
study_stage_command --label mpirun uv run --no-project --active "${mpi_launch[@]}" \
    "$VIRTUAL_ENV/bin/python" -u -m mpi4py \
    "$study/orchestrator/demos/qc-afqmc/run.py" \
    --stage propagate --mpi --output "$output" --checkpoints "$output/checkpoints"

uv run --no-project --active python - "$output" <<'PY'
import json
import os
import sys
from pathlib import Path

output = Path(sys.argv[1])
path = output / "summary.json"
summary = json.loads(path.read_text())
measurements = json.loads((output / "measurements.json").read_text())
summary["deployment"] = "beast-slurm-direct-qdmi"
summary["compilation"] = measurements["compilation"]
summary["manifest_sha256"] = measurements["manifest_sha256"]
summary["propagation_slurm_job_id"] = os.environ["SLURM_JOB_ID"]
walker_timings = Path(os.environ["AFQMC_WALKER_TIMINGS"])
if not walker_timings.is_file():
    raise FileNotFoundError(f"Missing MPI walker timings. Check the Orchestrator study revision: {walker_timings}")
summary["walker_timing_file"] = walker_timings.name
path.write_text(json.dumps(summary, indent=2) + "\n")
PY

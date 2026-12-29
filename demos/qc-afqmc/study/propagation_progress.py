# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

"""Show how far a propagation is and how fast each node works, from the walker checkpoints.

Usage: propagation_progress.py RUN/ARM

Every process works through its walkers one after the other, so the job ends when the
slowest process does. The estimate assumes that each process keeps its present pace.
"""

import json
import sys
from collections import defaultdict
from pathlib import Path
from statistics import median

import numpy as np


def main() -> None:
    """Estimate time to completion from the most recent walker checkpoints."""
    arm = Path(sys.argv[1])
    workload = json.loads((arm / "measurements.json").read_text())["workload"]
    walkers, steps = workload["walkers"], workload["quantum_steps"]
    done_steps, pace, host_of, ranks, newest = {}, defaultdict(list), {}, 0, 0.0
    files = sorted((arm / "checkpoints").glob("shadow-*.npz"))
    for path in files:
        try:
            with np.load(path) as saved:
                index = int(path.stem.rpartition("-")[2])
                step, elapsed, rank = int(saved["next_step"]), int(saved["elapsed_ns"]), int(saved["rank"])
                finished, host, size = bool(saved["done"]), str(saved["host"]), int(saved["ranks"])
        except (OSError, ValueError, KeyError, EOFError):
            continue  # being replaced right now
        done_steps[index] = steps if finished else step
        if step:
            pace[rank].append(elapsed / step / 1e9)
        # The layout of the job that wrote last: an earlier job may have had other ranks.
        if path.stat().st_mtime >= newest:
            newest, ranks = path.stat().st_mtime, size
        host_of[rank] = host
    if not ranks:
        sys.exit(
            f"No readable walker checkpoints in {arm / 'checkpoints'} yet: the first appear ten minutes into the job."
        )
    total = sum(done_steps.values())
    finished = sum(1 for count in done_steps.values() if count == steps)
    print(
        f"Shadow walkers: {finished} of {walkers} finished, "
        f"{total:,} of {walkers * steps:,} steps ({100 * total / (walkers * steps):.1f} %)"
    )
    hosts = defaultdict(list)
    for rank, host in host_of.items():
        left = sum(steps - done_steps.get(index, 0) for index in range(rank, walkers, ranks))
        if left and pace[rank]:
            hosts[host].append((median(pace[rank]), left * median(pace[rank]) / 3600))
    if not hosts:
        print("Every shadow walker is finished; the classical walkers take seconds.")
        return
    print(f"{'node':<12}{'processes':>10}{'s per step':>12}{'hours left':>12}")
    for host, rows in sorted(hosts.items()):
        print(f"{host:<12}{len(rows):>10}{median(row[0] for row in rows):>12.1f}{max(row[1] for row in rows):>12.1f}")
    slowest = max(hosts, key=lambda host: max(row[1] for row in hosts[host]))
    print(f"The job needs about {max(row[1] for row in hosts[slowest]):.1f} h more, set by {slowest}.")


if __name__ == "__main__":
    main()

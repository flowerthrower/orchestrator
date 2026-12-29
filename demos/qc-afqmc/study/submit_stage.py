# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

"""Submit one study stage and save its login-node timing receipt."""

import shutil
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory


def main() -> int:
    """Return the sbatch exit code and save a timing receipt for an accepted job."""
    sbatch = shutil.which("sbatch")
    if sbatch is None:
        sys.exit("sbatch is required to submit a study stage")
    logs = Path("logs")
    logs.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=logs) as directory:
        submit_ns = time.time_ns()
        start = time.perf_counter_ns()
        result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] -- Arguments from study.sh, no shell.
            [sbatch, "--parsable", *sys.argv[1:]], check=False, stdout=subprocess.PIPE, text=True
        )
        elapsed_ns = time.perf_counter_ns() - start
        ack_ns = time.time_ns()
        if result.returncode:
            return result.returncode
        reply = result.stdout.strip()
        job_id = reply.partition(";")[0]
        if not job_id.isascii() or not job_id.isdecimal():
            sys.exit(f"Unexpected sbatch response {reply!r}. Check squeue before resubmitting.")
        receipt = Path(directory) / "submit.tsv"
        try:
            receipt.write_text(f"submit_ns\t{submit_ns}\nack_ns\t{ack_ns}\nelapsed_ns\t{elapsed_ns}\n")
            # Renaming shows the receipt complete or not at all, on every file system.
            receipt.replace(logs / f"paired-measure-{job_id}.submit.tsv")
        except OSError as error:
            # The job is queued. Losing its receipt must not make the caller treat the submission as failed.
            sys.stderr.write(f"Slurm accepted job {reply}, but its timing receipt was not saved: {error}\n")
        print(reply)
    return 0


if __name__ == "__main__":
    sys.exit(main())

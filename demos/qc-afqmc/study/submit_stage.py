"""Submit one study stage and save its login-node timing receipt."""

from pathlib import Path
import subprocess
import sys
import time
from tempfile import TemporaryDirectory


def main():
    logs = Path("logs")
    logs.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=logs) as directory:
        submit_ns = time.time_ns()
        start = time.perf_counter_ns()
        result = subprocess.run(["sbatch", "--parsable", *sys.argv[1:]], stdout=subprocess.PIPE, text=True)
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
            stage = next((Path(arg).stem for arg in sys.argv[1:]
                          if Path(arg).name in {"prepare.sbatch", "measure.sbatch", "propagate.sbatch"}), "measure")
            # Renaming shows the receipt complete or not at all, on every file system.
            receipt.replace(logs / f"paired-{stage}-{job_id}.submit.tsv")
        except OSError as error:
            # The job is queued. Losing its receipt must not make the caller treat the submission as failed.
            sys.stderr.write(f"Slurm accepted job {reply}, but its timing receipt was not saved: {error}\n")
        print(reply)
    return 0


if __name__ == "__main__":
    sys.exit(main())

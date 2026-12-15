"""Attach AWS's own task timestamps to the Emerald arms of finished study runs.

An EventBridge rule in the AWS account writes a row per Braket task event to a DynamoDB
table. This reads the rows of every task a run accepted and stores them beside the arm as
aws-task-events.json. Run it where AWS credentials with read access to the table exist,
after copying the run directory there:

    uv run --no-project --with boto3 python braket_timestamps.py runs/smoke-01 \
        --table Braket-Logging-TimestampTable-18SN4XA56MO30 --region eu-north-1 --profile NAME

The table's columns are not part of the study, so rows are matched by any string value
that names the task (its ARN or the UUID at the end of it) and stored as they are.
Exit status 2: some accepted task has no row yet, so its events are incomplete.
"""

import argparse
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys


def plain(value):
    """DynamoDB numbers arrive as Decimal; keep integers exact and the rest as float."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, (list, set, tuple)):
        return [plain(item) for item in value]
    return value


def strings(value):
    """Every string inside a row, at any depth."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from strings(item)


def match(rows, tasks):
    """Rows per task ARN. A row belongs to a task if it holds the ARN or its trailing UUID."""
    keys = {}
    for arn in tasks:
        keys[arn] = arn
        keys[arn.rsplit("/", 1)[-1]] = arn
    found = {arn: [] for arn in tasks}
    for row in rows:
        owners = {keys[text] for text in strings(row) if text in keys}
        owners |= {arn for text in strings(row) for arn in tasks if arn in text and arn not in owners}
        for arn in owners:
            found[arn].append(row)
    return found


def arms(run):
    """Directories below a run that hold Emerald receipts: an arm, or each job of the tracing control."""
    return sorted(path.parent for path in run.glob("**/accepted-jobs.jsonl")
                  if "emerald" in path.parent.relative_to(run).parts or run.name == "emerald")


def scan(table):
    rows, start = [], {}
    while True:
        page = table.scan(**start)
        rows += [plain(item) for item in page["Items"]]
        if "LastEvaluatedKey" not in page:
            return rows
        start = {"ExclusiveStartKey": page["LastEvaluatedKey"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("run", type=Path, help="A copied run directory, runs/NAME or runs/NAME/PROTOCOL")
    parser.add_argument("--table", required=True, help="DynamoDB table the Braket-Logging stack writes")
    parser.add_argument("--region", default="eu-north-1")
    parser.add_argument("--profile", help="AWS profile with dynamodb:Scan on the table")
    args = parser.parse_args()

    found_arms = arms(args.run)
    if not found_arms:
        sys.exit(f"No Emerald arm with accepted-jobs.jsonl below {args.run}")
    import boto3  # noqa: PLC0415 - only this step needs it; the study environment does not

    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    rows = scan(session.resource("dynamodb").Table(args.table))
    fetched = datetime.now(timezone.utc).isoformat()
    missing = 0
    for arm in found_arms:
        receipts = [json.loads(line) for line in (arm / "accepted-jobs.jsonl").read_text().splitlines() if line.strip()]
        tasks = [receipt["job_id"] for receipt in receipts]
        per_task = match(rows, tasks)
        record = {"table": args.table, "region": args.region, "fetched_utc": fetched, "rows_in_table": len(rows),
                  "tasks": [{"task_arn": arn, "first_program": receipt["first_program"],
                             "programs": receipt["programs"], "rows": per_task[arn]}
                            for arn, receipt in zip(tasks, receipts)]}
        (arm / "aws-task-events.json").write_text(json.dumps(record, indent=1, sort_keys=True) + "\n")
        empty = [arn for arn in tasks if not per_task[arn]]
        missing += len(empty)
        print(f"{arm}: {len(tasks)} task(s), {sum(map(len, per_task.values()))} row(s)"
              + (f"; no row for {len(empty)}: {', '.join(empty[:3])}" if empty else ""))
    return 2 if missing else 0


if __name__ == "__main__":
    sys.exit(main())

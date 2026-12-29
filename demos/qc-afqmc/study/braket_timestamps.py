# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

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

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


def plain(value: object) -> object:
    """Return JSON values, preserving integral DynamoDB decimals as exact integers."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, (list, set, tuple)):
        return [plain(item) for item in value]
    return value


def strings(value: object) -> Iterator[str]:
    """Yield the string values at every depth of a nested event row."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from strings(item)


def match(rows: list[dict], tasks: list[str]) -> dict[str, list[dict]]:
    """Return the matching rows for each task ARN, including matches by trailing UUID."""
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


def arms(run: Path) -> list[Path]:
    """Return the sorted Emerald directories with receipts, including earlier runs."""
    return sorted(
        path.parent
        for path in run.glob("**/accepted-jobs.jsonl")
        if "emerald" in path.parent.relative_to(run).parts or run.name == "emerald"
    )


def _scan(scan: Callable[..., dict]) -> list[dict]:
    rows, start = [], {}
    while True:
        page = scan(**start)
        rows.extend({key: plain(value) for key, value in item.items()} for item in page["Items"])
        if "LastEvaluatedKey" not in page:
            return rows
        start = {"ExclusiveStartKey": page["LastEvaluatedKey"]}


def main() -> int:
    """Return two if any task lacks an event after saving the Braket events beside the receipts."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("run", type=Path, help="A copied run directory, runs/NAME or runs/NAME/PROTOCOL")
    parser.add_argument("--table", required=True, help="DynamoDB table the Braket-Logging stack writes")
    parser.add_argument("--region", default="eu-north-1")
    parser.add_argument("--profile", help="AWS profile with dynamodb:Scan on the table")
    args = parser.parse_args()

    found_arms = arms(args.run)
    if not found_arms:
        sys.exit(f"No Emerald arm with accepted-jobs.jsonl below {args.run}")
    import boto3  # ruff: ignore[import-outside-top-level] - only this step needs it; the study environment does not

    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    rows = _scan(session.resource("dynamodb").Table(args.table).scan)
    fetched = datetime.now(UTC).isoformat()
    missing = 0
    for arm in found_arms:
        receipts = [json.loads(line) for line in (arm / "accepted-jobs.jsonl").read_text().splitlines() if line.strip()]
        tasks = [receipt["job_id"] for receipt in receipts]
        per_task = match(rows, tasks)
        record = {
            "table": args.table,
            "region": args.region,
            "fetched_utc": fetched,
            "rows_in_table": len(rows),
            "tasks": [
                {
                    "task_arn": arn,
                    "first_program": receipt["first_program"],
                    "programs": receipt["programs"],
                    "rows": per_task[arn],
                }
                for arn, receipt in zip(tasks, receipts, strict=True)
            ],
        }
        (arm / "aws-task-events.json").write_text(json.dumps(record, indent=1, sort_keys=True) + "\n")
        empty = [arn for arn in tasks if not per_task[arn]]
        missing += len(empty)
        print(
            f"{arm}: {len(tasks)} task(s), {sum(map(len, per_task.values()))} row(s)"
            + (f"; no row for {len(empty)}: {', '.join(empty[:3])}" if empty else "")
        )
    return 2 if missing else 0


if __name__ == "__main__":
    sys.exit(main())

"""Verify the programs a smoke run sent to the provider against its saved compiler payloads."""

import argparse
from hashlib import sha256
import json
from pathlib import Path


def verify_emerald(prepared, submitted):
    """Compare this compiler's physical OpenQASM with Braket's verbatim box and terminal readout."""
    header, marker, body = submitted.partition("\n#pragma braket verbatim\nbox {\n")
    gates, closing, readout = body.partition("\n}\n")
    if not marker or not closing or not gates or not all(
        line.startswith(("prx(", "cz $")) for line in gates.splitlines()
    ):
        raise ValueError("Missing or invalid Braket verbatim gate box")
    if any(line.startswith(("prx(", "cz $")) for line in (header + "\n" + readout).splitlines()):
        raise ValueError("Native gate outside Braket verbatim box")
    expected = [line for line in prepared.splitlines() if line and line != 'include "stdgates.inc";']
    if header.splitlines() + gates.splitlines() + readout.splitlines() != expected:
        raise ValueError("Braket changed compiled gates, physical operands or terminal readout")


def verify(corpus, run, backend):
    manifest_bytes = (corpus / "manifest.json").read_bytes()
    manifest = json.loads(manifest_bytes)
    receipts = [json.loads(row) for row in (run / "accepted-jobs.jsonl").read_text().splitlines()]
    batches = [json.loads(row) for row in (run / "wire-programs.jsonl").read_text().splitlines()]
    if not receipts or len(receipts) != len(batches):
        raise ValueError("Expected one captured request for every accepted batch")
    verified = 0
    for receipt, batch in zip(receipts, batches, strict=True):
        if (receipt["manifest_sha256"] != sha256(manifest_bytes).hexdigest()
                or receipt["device"] != manifest["devices"][backend]["device_id"] or not receipt["job_id"]
                or not 1 <= receipt["programs"] <= len(manifest["artifacts"][backend])
                or receipt["programs"] != len(batch) or len(batch) != len(receipt["circuits"])):
            raise ValueError("Expected accepted batches with the matching size, device and manifest")
        for offset, (wire, item) in enumerate(zip(batch, receipt["circuits"], strict=True)):
            index = receipt["first_program"] + offset
            if (item["program_index"], item["corpus_index"]) != (offset, index):
                raise ValueError("Unexpected smoke circuit order")
            artifact = manifest["artifacts"][backend][index]
            payload = (corpus / artifact["file"]).read_bytes()
            if sha256(payload).hexdigest() != artifact["sha256"] or artifact["sha256"] != item["payload_sha256"]:
                raise ValueError("Compiled artifact does not match the submission receipt")
            if backend == "emerald":
                verify_emerald(payload.decode(), wire)
            elif json.loads(payload)["instructions"] != wire:
                raise ValueError("IQM changed compiled circuit instructions or readout")
            verified += 1
    return {"device": receipts[0]["device"], "job_id": receipts[0]["job_id"],
            "job_ids": [receipt["job_id"] for receipt in receipts], "manifest_sha256": receipts[0]["manifest_sha256"],
            "capture_sha256": sha256((run / "wire-programs.jsonl").read_bytes()).hexdigest(),
            "verified_circuits": verified}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--backend", choices=("eqe", "emerald"), required=True)
    args = parser.parse_args()
    result = verify(args.corpus, args.run, args.backend)
    (args.run / "wire-verification.json").write_text(json.dumps(result, indent=2) + "\n")
    print(f"Verified final gates and readout for {result['verified_circuits']} programs in {len(result['job_ids'])} job(s)")

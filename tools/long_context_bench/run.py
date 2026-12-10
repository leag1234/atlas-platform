"""Run long-context cases against an OpenAI-compatible chat endpoint."""

from __future__ import annotations

import argparse
import json
import os
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

try:
    from .checks import all_passed, check_answer
    from .generate import BenchCase, estimate_tokens, generate_cases
except ImportError:  # pragma: no cover - direct script execution
    from checks import all_passed, check_answer
    from generate import BenchCase, estimate_tokens, generate_cases


def _request(
    case: BenchCase, base_url: str, api_key: str, model: str
) -> dict[str, Any]:
    payload = {"model": model, "messages": case.messages}
    request = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            # Experiment switches (honoured for experiment accounts only), e.g. NAME=on.
            **(
                {"X-Atlas-Experiment": os.environ["ATLAS_BENCH_EXPERIMENT"]}
                if os.environ.get("ATLAS_BENCH_EXPERIMENT")
                else {}
            ),
        },
        method="POST",
    )
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=600) as response:
            body = json.loads(response.read().decode("utf-8"))
            status = response.status
            error_type = None
    except urllib.error.HTTPError as error:
        status = error.code
        body = {}
        try:
            body = json.loads(error.read().decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass
        error_type = body.get("error", {}).get("type", "http_error")
    latency = time.monotonic() - started
    usage = body.get("usage", {})
    answer = ""
    choices = body.get("choices", [])
    if choices:
        answer = choices[0].get("message", {}).get("content", "") or ""
    return {
        "status": status,
        "error_type": error_type,
        "latency_seconds": latency,
        "usage": usage,
        "cost": body.get("cost") or (body.get("atlas") or {}).get("cost_eur"),
        "answer": answer,
    }


def run_case(
    case: BenchCase, base_url: str, api_key: str, model: str
) -> dict[str, Any]:
    result = _request(case, base_url, api_key, model)
    result.update(
        {
            "case_id": case.case_id,
            "target_tokens": case.target_tokens,
            "message_count": len(case.messages),
            "checker_results": check_answer(result["answer"], case.checker)
            if result["answer"]
            else {},
            "passed": bool(result["answer"])
            and all_passed(check_answer(result["answer"], case.checker)),
        }
    )
    return result


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        size = record["target_tokens"]
        bucket = (
            "20k-50k" if size < 100_000 else "100k-200k" if size < 250_000 else "250k+"
        )
        buckets[bucket].append(record)
    summary: dict[str, Any] = {}
    for bucket, bucket_records in sorted(buckets.items()):
        checks = Counter()
        statuses = Counter(str(record["status"]) for record in bucket_records)
        for record in bucket_records:
            checks.update(record.get("checker_results", {}))
        summary[bucket] = {
            "cases": len(bucket_records),
            "statuses": dict(statuses),
            "passed": sum(record.get("passed", False) for record in bucket_records),
            "checker_pass_rate": {
                name: round(passes / len(bucket_records), 3)
                for name, passes in sorted(checks.items())
            },
            "median_latency_seconds": sorted(
                record["latency_seconds"] for record in bucket_records
            )[len(bucket_records) // 2],
        }
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", default="20000,50000,100000,200000,300000")
    parser.add_argument("--cases-per-size", type=int, default=1)
    parser.add_argument("--parallel", type=int, default=1)
    parser.add_argument("--seed", type=int, default=1337)
    parser.add_argument("--model", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    sizes = [int(value) for value in args.sizes.split(",") if value]
    cases = generate_cases(sizes, args.cases_per_size, args.seed)
    if args.dry_run:
        for case in cases:
            estimate = sum(
                estimate_tokens(message["content"]) for message in case.messages
            )
            print(
                json.dumps(
                    {
                        "case_id": case.case_id,
                        "messages": len(case.messages),
                        "estimated_tokens": estimate,
                    }
                )
            )
        return

    base_url = os.environ.get("ATLAS_BENCH_BASE_URL")
    api_key = os.environ.get("ATLAS_BENCH_API_KEY")
    if not base_url or not api_key:
        parser.error("ATLAS_BENCH_BASE_URL and ATLAS_BENCH_API_KEY are required")

    records: list[dict[str, Any]] = []
    with args.output.open("w", encoding="utf-8") as output:
        with ThreadPoolExecutor(max_workers=args.parallel) as executor:
            futures = [
                executor.submit(run_case, case, base_url, api_key, args.model)
                for case in cases
            ]
            for future in as_completed(futures):
                record = future.result()
                records.append(record)
                output.write(json.dumps(record) + "\n")
                output.flush()
                if record["status"] == 402:
                    raise SystemExit("HTTP 402: benchmark budget exhausted")
    print(json.dumps(summarize(records), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()

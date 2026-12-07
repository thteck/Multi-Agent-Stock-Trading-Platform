"""Compare paid single and team reviews on identical dated evidence."""
import argparse
import csv
from datetime import date
import json
import sys

from openai_review import InvalidReview, generate
from review_cases import cases, stamp
from review_config import settings
from signal_selection import RULES
from strategy_review import compare


def historical(path, dates):
    with open(path, encoding="utf-8-sig", newline="") as source:
        bars = [(stamp(date.fromisoformat(row["time"])),
                 *(float(row[k]) for k in ("low", "high", "open", "close")),
                 float(row.get("volume") or 0)) for row in csv.DictReader(source)]
    for day in dates:
        cutoff = stamp(day)
        yield str(day), compare("REPLAY", [b for b in bars if b[0] < cutoff], cutoff, selection=RULES)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", help="Single ticker daily OHLC bars with ISO date in time, oldest first")
    parser.add_argument("--as-of", type=date.fromisoformat, action="append", help="UTC cutoff date, repeatable")
    parser.add_argument("--limit", type=int, choices=range(1, 21), default=4)
    parser.add_argument("--paid", action="store_true", help="Up to eight billable calls per case, bypassing cache")
    parser.add_argument("--rates", type=float, nargs=2, metavar=("INPUT", "OUTPUT"),
                        help="USD per million tokens for an uncached cost estimate")
    args = parser.parse_args()
    if bool(args.csv) != bool(args.as_of):
        parser.error("--csv and --as-of must be supplied together")
    samples = historical(args.csv, args.as_of[:args.limit]) if args.csv else cases()
    key, model = settings()
    if args.paid and not key:
        parser.error("Missing or invalid OpenAI settings")
    failed = False
    for _, (name, result) in zip(range(args.limit), samples):
        evidence = result["evidence"]
        print(json.dumps(dict(case=name, evidence=evidence)), flush=True)
        if not args.paid:
            continue
        for mode in ("team", "single"):
            try:
                review = generate(evidence, key, model, mode)
            except InvalidReview as error:
                print(json.dumps(dict(case=name, mode=mode, rejected=error.code,
                                      **getattr(error, "trace_info", {}))))
                failed = True
                continue
            except RuntimeError as error:
                print(json.dumps(dict(error="OpenAI unavailable", http_status=getattr(error, "http_status", None),
                                      **getattr(error, "trace_info", {}))))
                return 1
            if args.rates:
                review["estimated_usd"] = (review["input_tokens"] * args.rates[0]
                                           + review["output_tokens"] * args.rates[1]) / 1e6
            print(json.dumps(dict(case=name, mode=mode, **review)), flush=True)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())

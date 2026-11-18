#!/usr/bin/env python3
"""Summarise face-check scores from A12 log files, optionally before/after a moment.

Used to compare resident match scores across a camera change (for example a move
to a higher resolution): run it on the logs, give --split with the time of the
change, and read the two columns side by side.

    python3 face_score_report.py a12.log a12.log.1 --split "2026-11-19 09:00"
"""
import argparse
import re
import statistics
from datetime import datetime

LINE = re.compile(
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) .*Face check: outcome=(\w+) lead=(\S+) score=(\S+)"
)


def parse(paths):
    rows = []
    for path in paths:
        with open(path, "r", errors="replace") as fh:
            for line in fh:
                m = LINE.match(line)
                if not m:
                    continue
                stamp, outcome, lead, score = m.groups()
                try:
                    value = float(score)
                except ValueError:
                    continue  # score=- : nothing was matched
                rows.append((datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S"), outcome, lead, value))
    return rows


def summarise(rows, floor):
    by_lead = {}
    for _, _, lead, value in rows:
        by_lead.setdefault(lead, []).append(value)
    out = []
    for lead, values in sorted(by_lead.items()):
        values.sort()
        n = len(values)
        out.append(
            f"  {lead:<12} n={n:<5} mean={statistics.fmean(values):.3f} "
            f"p10={values[int(0.1 * (n - 1))]:.3f} median={values[n // 2]:.3f} "
            f"min={values[0]:.3f} >={floor}: {100 * sum(v >= floor for v in values) / n:.0f}%"
        )
    return out or ["  (no scored checks)"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("logs", nargs="+")
    ap.add_argument("--split", help="'YYYY-MM-DD HH:MM' of the change; report before and after")
    ap.add_argument("--floor", type=float, default=0.45, help="unlock score threshold to count against")
    args = ap.parse_args()
    rows = parse(args.logs)
    if not rows:
        print("no scored face checks found")
        return
    if args.split:
        cut = datetime.strptime(args.split, "%Y-%m-%d %H:%M")
        for name, part in (("before", [r for r in rows if r[0] < cut]), ("after", [r for r in rows if r[0] >= cut])):
            print(f"{name} {args.split}: {len(part)} scored checks")
            print("\n".join(summarise(part, args.floor)))
    else:
        print(f"{len(rows)} scored checks, {rows[0][0]} .. {rows[-1][0]}")
        print("\n".join(summarise(rows, args.floor)))


if __name__ == "__main__":
    main()

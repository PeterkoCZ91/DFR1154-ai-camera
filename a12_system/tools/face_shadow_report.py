#!/usr/bin/env python3
"""Summarise the sharpest-frame shadow ("Face shadow:" lines in a12.log).

With FACE_UNLOCK_SHARPEST_FRAME_MODE=shadow, every real face check that had an
earlier, sharper frame since the previous check is followed by one line that
compares the two: the newest frame (what the real check used) and the
sharpest candidate (re-checked in a background thread, log only). This prints
whether the sharpest frame would have scored better, and whether it would have
crossed the unlock threshold where the newest frame did not, or the reverse.

    python3 face_shadow_report.py a12.log a12.log.1 [--min-score 0.60]
"""
import argparse
import os
import re
import statistics
import sys

FIELD = re.compile(r"(\w+)=(\S+)")


def default_min_score() -> float:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    try:
        from a12_system.config import DEFAULT_CONFIG

        return float(DEFAULT_CONFIG["face_unlock"]["min_score"])
    except Exception:
        return 0.60


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_line(line: str):
    """{"newest": {...}, "best": {...} | None, "extra": {...}} or None."""
    marker = line.find("Face shadow: ")
    if marker == -1:
        return None
    body = line[marker + len("Face shadow: "):].strip()
    if " | " not in body:
        return None
    left, right = body.split(" | ", 1)
    newest = dict(FIELD.findall(left))
    if "outcome" not in newest:
        return None
    right_fields = dict(FIELD.findall(right))
    best = None
    if right_fields.get("best") != "newest":
        best = {k: right_fields[k] for k in ("score", "outcome", "lead", "sharp") if k in right_fields}
        if "outcome" not in best:
            return None
    extra = {k: v for k, v in right_fields.items() if k not in ("score", "outcome", "lead", "sharp", "best")}
    return {"newest": newest, "best": best, "extra": extra}


def parse(paths):
    rows = []
    for path in paths:
        with open(path, "r", errors="replace") as handle:
            for line in handle:
                row = parse_line(line)
                if row is not None:
                    rows.append(row)
    return rows


def passes(side: dict, min_score: float) -> bool:
    """Would this check count towards an unlock on score alone?"""
    score = _number(side.get("score"))
    return side.get("outcome") == "resident" and side.get("lead", "-") != "-" and score is not None and score >= min_score


def summarise(rows, min_score: float) -> dict:
    compared = [r for r in rows if r["best"] is not None]
    deltas, best_higher, sharp_ratio, took = [], 0, [], []
    best_only = newest_only = 0
    face_found_by_best = face_lost_by_best = 0
    for row in compared:
        new, best = row["newest"], row["best"]
        a, b = _number(new.get("score")), _number(best.get("score"))
        if a is not None and b is not None:
            deltas.append(b - a)
            best_higher += b > a
        elif b is not None:
            best_higher += 1
        sa, sb = _number(new.get("sharp")), _number(best.get("sharp"))
        if sa and sb is not None:
            sharp_ratio.append(sb / sa)
        if passes(best, min_score) and not passes(new, min_score):
            best_only += 1
        if passes(new, min_score) and not passes(best, min_score):
            newest_only += 1
        if new.get("outcome") == "no_face" and best.get("outcome") in ("resident", "stranger"):
            face_found_by_best += 1
        if best.get("outcome") == "no_face" and new.get("outcome") in ("resident", "stranger"):
            face_lost_by_best += 1
        t = _number(row["extra"].get("took_ms"))
        if t is not None:
            took.append(t)
    return {
        "lines": len(rows),
        "best_was_newest": len(rows) - len(compared),
        "compared": len(compared),
        "best_outscored_newest": best_higher,
        "score_pairs": len(deltas),
        "delta_mean": statistics.fmean(deltas) if deltas else None,
        "delta_median": statistics.median(deltas) if deltas else None,
        "sharp_ratio_median": statistics.median(sharp_ratio) if sharp_ratio else None,
        "best_passes_newest_not": best_only,
        "newest_passes_best_not": newest_only,
        "face_only_in_best": face_found_by_best,
        "face_only_in_newest": face_lost_by_best,
        "took_ms_median": statistics.median(took) if took else None,
        "min_score": min_score,
    }


def _fmt(value, spec="+.3f"):
    return "-" if value is None else format(value, spec)


def _pct(part, whole):
    return f"{part} ({100.0 * part / whole:.0f} %)" if whole else str(part)


def render(s: dict) -> str:
    return "\n".join([
        f"Face shadow lines:                 {s['lines']}",
        f"  newest frame was the sharpest:   {_pct(s['best_was_newest'], s['lines'])}",
        f"  sharper earlier frame re-checked:{s['compared']:>4}",
        f"Best outscored newest:             {_pct(s['best_outscored_newest'], s['compared'])}",
        f"Score delta best-newest (n={s['score_pairs']}):   mean {_fmt(s['delta_mean'])}"
        f"  median {_fmt(s['delta_median'])}",
        f"Sharpness ratio best/newest:       median {_fmt(s['sharp_ratio_median'], '.2f')}",
        f"Best passes min_score {s['min_score']:.2f}, newest not: {_pct(s['best_passes_newest_not'], s['compared'])}",
        f"Newest passes, best not:           {_pct(s['newest_passes_best_not'], s['compared'])}",
        f"Face found only in best:           {s['face_only_in_best']}",
        f"Face found only in newest:         {s['face_only_in_newest']}",
        f"Shadow check time (median ms):     {_fmt(s['took_ms_median'], '.0f')}",
    ])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("logs", nargs="+", help="a12.log files")
    parser.add_argument("--min-score", type=float, default=None,
                        help="unlock threshold (default: face_unlock.min_score from config defaults)")
    args = parser.parse_args(argv)
    min_score = args.min_score if args.min_score is not None else default_min_score()
    print(render(summarise(parse(args.logs), min_score)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

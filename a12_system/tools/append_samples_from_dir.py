#!/usr/bin/env python3
"""Append face samples of ONE enrolled person from a folder of images.

Companion to append_face_samples.py (which captures live from the camera): the same
frontal gate and the same judge_sample() refusals, but the frames come from files the
user has already checked by eye. Run it where the models are (inside the container):

    cd /app && python3 /tmp/append_samples_from_dir.py --data-dir /data \
        --name alice --dir /tmp/samples/alice --dry-run

Without --dry-run it backs up the gallery, appends the embeddings atomically and saves
the accepted images under known_faces/<name>/added_*.jpg. Restart A12 afterwards.
"""

import argparse
import glob
import os
import pickle
import sys
from datetime import datetime

import cv2
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from append_face_samples import (  # noqa: E402
    append_to_gallery,
    build_backend,
    enrolment_quality_problem,
    face_pose,
    is_frontal,
    judge_sample,
    read_gallery,
    SFACE_BACKEND,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", default=os.environ.get("A12_DATA_DIR", "/data"))
    parser.add_argument("--name", required=True)
    parser.add_argument("--dir", required=True, help="folder with the images the user approved")
    parser.add_argument("--max-samples", type=int, default=30)
    parser.add_argument("--detector-score", type=float, default=0.6)
    parser.add_argument("--min-eye-ratio", type=float, default=0.35)
    parser.add_argument("--max-nose-offset", type=float, default=0.30)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    gallery_path = os.path.join(args.data_dir, "known_faces_sface.pkl")
    with open(gallery_path, "rb") as handle:
        encodings, names = read_gallery(pickle.load(handle), SFACE_BACKEND)
    if args.name not in set(names):
        raise SystemExit(f"{args.name!r} is not in the gallery (has {sorted(set(names))})")
    print("gallery now: " + ", ".join(f"{p} {names.count(p)}" for p in sorted(set(names))))

    backend = build_backend(args.data_dir, args.detector_score)
    kept, frames = [], []
    files = sorted(glob.glob(os.path.join(args.dir, "*.jpg")))
    for path in files:
        if len(kept) >= args.max_samples:
            break
        label = os.path.basename(path)
        image = cv2.imread(path)
        if image is None:
            print(f"  {label}: unreadable")
            continue
        found = backend.detect_and_embed(image)
        if len(found) != 1:
            print(f"  {label}: {len(found)} faces, skipped")
            continue
        face, embedding = found[0]
        problem = enrolment_quality_problem(int(face[2]), float(face[14]))
        if problem:
            print(f"  {label}: {problem}")
            continue
        pose = face_pose(face)
        if not is_frontal(pose, args.min_eye_ratio, args.max_nose_offset):
            shown = "unmeasurable" if pose is None else f"eye {pose.eye_ratio:.2f}, nose {pose.nose_offset:+.2f}"
            print(f"  {label}: not frontal ({shown})")
            continue
        ok, why = judge_sample(embedding, encodings, names, args.name, kept)
        if not ok:
            print(f"  {label}: refused: {why}")
            continue
        kept.append(np.asarray(embedding, dtype=np.float32).ravel())
        frames.append(image)
        print(f"  {label}: kept sample {len(kept)} ({why})")

    print(f"\n{len(files)} images, {len(kept)} samples kept")
    if not kept:
        raise SystemExit("nothing usable, nothing written")
    if args.dry_run:
        print(f"dry run: would add {len(kept)} samples for {args.name}")
        return 0

    person_dir = os.path.join(args.data_dir, "known_faces", args.name)
    os.makedirs(person_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    for i, image in enumerate(frames):
        cv2.imwrite(os.path.join(person_dir, f"added_{stamp}_{i:02d}.jpg"), image)
    before, after, backup = append_to_gallery(gallery_path, kept, args.name)
    print(f"{args.name}: {before} -> {after} samples; previous gallery kept as {backup}")
    print("restart A12 to reload the gallery (docker restart <container>)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

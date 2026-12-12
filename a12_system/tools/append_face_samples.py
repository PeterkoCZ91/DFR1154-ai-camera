#!/usr/bin/env python3
"""Add more face samples of ONE enrolled person to the live SFace gallery.

    python3 -m a12_system.tools.append_face_samples --data-dir /data --name alice

Collects frames from the door camera for a while, keeps only straight-on views of
exactly one face, and APPENDS their embeddings to the existing gallery.

Why not `enroll_sface --capture`: that tool re-embeds every photo in
`known_faces/` and rewrites the whole gallery. A gallery that was cleaned up
after enrolment (bad samples removed from the pickle but not from the photo
folder) then gets those samples back, and two people who were told apart become
too close to tell apart. This tool never re-reads the photo folder: it loads the
current pickle, adds a few embeddings and writes it back atomically, after
keeping a timestamped backup next to it.

A sample is refused when
  * it is not frontal (same eye-ratio / nose-offset rule the door unlock uses),
  * the face is small or the detector is unsure,
  * it is nearly identical to a sample taken a moment ago (holding still
    collects nothing),
  * another enrolled person is as close to it as the target, or it is too
    similar to anyone else's samples (it would let that person match as the
    target), or it is nowhere near the target at all (somebody else is in frame).

Run it where the models are, e.g. inside the container, with nobody but the
person being enrolled in front of the camera. Restart A12 afterwards so it
reloads the gallery.
"""

import argparse
import os
import pickle
import shutil
import sys
import time
from datetime import datetime

import cv2
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

# The container ships the package as A12_System_v2, the repo calls it a12_system.
try:
    from A12_System_v2.face_backend import (  # noqa: E402
        SFACE_BACKEND,
        cosine_similarity,
        enrolment_quality_problem,
        is_distinct_enough,
        read_gallery,
    )
    from A12_System_v2.face_liveness import face_pose, is_frontal  # noqa: E402
    from A12_System_v2.tools.enroll_sface import (  # noqa: E402
        build_backend,
        camera_auth_from_config,
        camera_url_from_config,
    )
    from A12_System_v2.tools.sanitize_gallery import write_gallery  # noqa: E402
except ModuleNotFoundError:
    from a12_system.face_backend import (  # noqa: E402
        SFACE_BACKEND,
        cosine_similarity,
        enrolment_quality_problem,
        is_distinct_enough,
        read_gallery,
    )
    from a12_system.face_liveness import face_pose, is_frontal  # noqa: E402
    from a12_system.tools.enroll_sface import (  # noqa: E402
        build_backend,
        camera_auth_from_config,
        camera_url_from_config,
    )
    from a12_system.tools.sanitize_gallery import write_gallery  # noqa: E402

# A sample whose best match among the OTHER people is at least this similar is
# refused: it would pull that person towards the target. 0.45 is the unlock score.
OTHER_PERSON_MAX = 0.45
# Below this the face is not the target at all (a stranger, a poster, a bad crop).
MIN_SELF_SIMILARITY = 0.30


def judge_sample(
    embedding,
    gallery_encodings: list,
    gallery_names: list,
    target: str,
    kept: list,
    min_self: float = MIN_SELF_SIMILARITY,
    other_max: float = OTHER_PERSON_MAX,
    max_similarity: float = 0.92,
) -> tuple[bool, str]:
    """Decide whether one embedding may be added for `target`; returns (ok, why)."""
    best = {}
    for enc, name in zip(gallery_encodings, gallery_names):
        score = cosine_similarity(embedding, enc)
        if score > best.get(name, -1.0):
            best[name] = score
    own = best.get(target, -1.0)
    others = {n: s for n, s in best.items() if n != target}
    if own < min_self:
        return False, f"not clearly {target} (best match {own:.2f} < {min_self:.2f})"
    for name, score in others.items():
        if score >= own:
            return False, f"{name} matches as well as {target} ({score:.2f} >= {own:.2f})"
        if score >= other_max:
            return False, f"too close to {name} ({score:.2f} >= {other_max:.2f})"
    if not is_distinct_enough(embedding, kept, max_similarity):
        return False, "same pose as a sample just taken"
    return True, f"{target} {own:.2f}"


def append_to_gallery(path: str, new_embeddings: list, target: str) -> tuple[int, int, str]:
    """Back up `path`, append `new_embeddings` for `target`, write atomically.

    Returns (samples_before, samples_after, backup_path). Refuses a gallery that
    is not an SFace gallery or does not already know `target`: this tool adds
    samples, it never creates people.
    """
    with open(path, "rb") as handle:
        data = pickle.load(handle)
    encodings, names = read_gallery(data, SFACE_BACKEND)
    if target not in set(names):
        raise SystemExit(f"{target!r} is not in the gallery (has {sorted(set(names))}); nothing written")
    before = names.count(target)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = f"{path}.bak-before-append-{stamp}"
    shutil.copy2(path, backup)
    new_data = dict(data)
    new_data["encodings"] = list(encodings) + [np.asarray(e, dtype=np.float32).ravel() for e in new_embeddings]
    new_data["names"] = list(names) + [target] * len(new_embeddings)
    write_gallery(path, new_data)
    return before, before + len(new_embeddings), backup


def collect(
    backend,
    frame_url: str,
    auth,
    target: str,
    encodings: list,
    names: list,
    seconds: float,
    max_samples: int,
    min_eye_ratio: float,
    max_nose_offset: float,
) -> tuple[list, list]:
    """Grab frames and return (embeddings, frames) that pass every check."""
    import requests

    kept, frames_kept = [], []
    started, seen = time.time(), 0
    print(f"capturing up to {seconds:.0f}s from {frame_url}; look straight at the lens")
    while time.time() - started < seconds and len(kept) < max_samples:
        try:
            response = requests.get(frame_url, auth=auth, timeout=5)
            response.raise_for_status()
            image = cv2.imdecode(np.frombuffer(response.content, np.uint8), cv2.IMREAD_COLOR)
        except Exception as e:
            print(f"  camera unreachable: {e}")
            time.sleep(1.0)
            continue
        if image is None:
            continue
        seen += 1
        t = time.time() - started
        found = backend.detect_and_embed(image)
        if len(found) != 1:
            print(f"  [{t:4.0f}s] {len(found)} faces, skipped")
            continue
        face, embedding = found[0]
        problem = enrolment_quality_problem(int(face[2]), float(face[14]))
        if problem:
            print(f"  [{t:4.0f}s] {problem}")
            continue
        pose = face_pose(face)
        if not is_frontal(pose, min_eye_ratio, max_nose_offset):
            shown = "unmeasurable" if pose is None else f"eye {pose.eye_ratio:.2f}, nose {pose.nose_offset:+.2f}"
            print(f"  [{t:4.0f}s] not frontal ({shown})")
            continue
        ok, why = judge_sample(embedding, encodings, names, target, kept)
        if not ok:
            print(f"  [{t:4.0f}s] refused: {why}")
            continue
        kept.append(np.asarray(embedding, dtype=np.float32).ravel())
        frames_kept.append(image)
        print(f"  [{t:4.0f}s] kept sample {len(kept)} ({why})")
    print(f"\n{seen} frames seen, {len(kept)} samples kept")
    return kept, frames_kept


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", default=os.environ.get("A12_DATA_DIR", "/data"))
    parser.add_argument("--name", required=True, help="an already enrolled person")
    parser.add_argument("--seconds", type=float, default=60.0)
    parser.add_argument("--max-samples", type=int, default=20)
    parser.add_argument("--detector-score", type=float, default=0.6)
    parser.add_argument("--min-eye-ratio", type=float, default=0.35)
    parser.add_argument("--max-nose-offset", type=float, default=0.30)
    parser.add_argument("--camera", default=None, help="camera base URL; default ESP32_IP from config.env")
    parser.add_argument("--auth", metavar="USER:PASS", default=None)
    parser.add_argument("--dry-run", action="store_true", help="capture and judge, write nothing")
    args = parser.parse_args()

    gallery_path = os.path.join(args.data_dir, "known_faces_sface.pkl")
    with open(gallery_path, "rb") as handle:
        encodings, names = read_gallery(pickle.load(handle), SFACE_BACKEND)
    if args.name not in set(names):
        raise SystemExit(f"{args.name!r} is not in the gallery (has {sorted(set(names))})")
    print("gallery now: " + ", ".join(f"{p} {names.count(p)}" for p in sorted(set(names))))

    camera = args.camera or camera_url_from_config(args.data_dir)
    if not camera:
        raise SystemExit("no camera URL: pass --camera or set ESP32_IP in config.env")
    if args.auth:
        user, _, password = args.auth.partition(":")
        auth = (user, password) if user else None
    else:
        auth = camera_auth_from_config(args.data_dir)

    backend = build_backend(args.data_dir, args.detector_score)
    kept, frames = collect(
        backend, camera.rstrip("/") + "/frame", auth, args.name, encodings, names,
        args.seconds, args.max_samples, args.min_eye_ratio, args.max_nose_offset,
    )
    if not kept:
        raise SystemExit("nothing usable captured, nothing written")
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

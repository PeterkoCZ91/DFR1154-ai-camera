#!/usr/bin/env python3
"""Triage screenshots/{misses,candidates}: find hard-angle resident faces.

Read-only on the source images and on the gallery pickle. Set TRIAGE_NAMES to the resident names. Meant to run inside
the a12 container (single thread, under `nice`):

    docker exec -e TRIAGE_NAMES=a,b a12-system-v2 nice -n 19 python3 /data/triage_screenshots.py scan
    docker exec -e TRIAGE_NAMES=a,b a12-system-v2 python3 /data/triage_screenshots.py select

`scan` is resumable (appends to a JSONL), `select` picks diverse samples with
a mid-range resident score, copies them aside and builds a contact sheet.
Nothing is ever deleted or moved.
"""
import argparse
import glob
import json
import os
import pickle
import re
import shutil
import sys
import time
import numpy as np
import cv2

cv2.setNumThreads(1)
D = os.environ.get("A12_DATA_DIR", "/data")
SUBS = ("misses", "candidates")
HOST_RE = re.compile(r"_20261120_(155[3-9]|16[01]\d)")  # guest window, not a resident
# resident names in the gallery, comma separated (env, e.g. TRIAGE_NAMES=a,b)
NAMES = os.environ.get("TRIAGE_NAMES", "").split(",")
OUT = D + "/gal_work/triage_scores.jsonl"


def nrm(x):
    return x / np.linalg.norm(x, axis=-1, keepdims=True)


def scan(args):
    sys.path.insert(0, "/app")
    from A12_System_v2.face_backend import SFaceBackend
    be = SFaceBackend.from_paths(D + "/face_detection_yunet_2023mar.onnx",
                                 D + "/face_recognition_sface_2021dec.onnx",
                                 score_threshold=0.6)
    g = pickle.load(open(D + "/known_faces_sface.pkl", "rb"))
    E = nrm(np.array(g["encodings"], dtype=np.float32))
    names = np.array(g["names"])
    files = sorted(f for s in SUBS for f in glob.glob(f"{D}/screenshots/{s}/*.jpg"))
    os.makedirs(D + "/gal_work", exist_ok=True)
    done = set()
    if os.path.exists(OUT):
        for line in open(OUT):
            try:
                done.add(json.loads(line)["f"])
            except Exception:
                pass
    # pass 1: guest embeddings
    hostf = [f for f in files if HOST_RE.search(f)]
    hemb = []
    for f in hostf:
        im = cv2.imread(f)
        if im is None:
            continue
        for face, e in be.detect_and_embed(im):
            hemb.append(nrm(np.asarray(e, dtype=np.float32)))
    H = np.array(hemb) if hemb else np.zeros((0, 128), np.float32)
    print("host frames", len(hostf), "host faces", len(H), flush=True)
    t0 = time.time()
    n = 0
    with open(OUT, "a") as out:
        for f in files:
            if f in done:
                continue
            t1 = time.time()
            im = cv2.imread(f)
            row = dict(f=f, size=os.path.getsize(f), host_frame=bool(HOST_RE.search(f)), faces=[])
            if im is not None:
                for face, e in be.detect_and_embed(im):
                    e = nrm(np.asarray(e, dtype=np.float32))
                    s = E @ e
                    row["faces"].append(dict(
                        box=[float(v) for v in face[:4]], q=float(face[14]),
                        sc=[float(s[names == n].max()) for n in NAMES],
                        host=float((H @ e).max()) if len(H) else 0.0,
                        e=[round(float(v), 5) for v in e]))
            out.write(json.dumps(row) + "\n")
            n += 1
            if n % 200 == 0:
                out.flush()
                print(n, len(files) - len(done), f"{time.time()-t0:.0f}s", flush=True)
            time.sleep((time.time() - t1) * args.idle)  # leave CPU to the stream
    print("scan done", n, f"{time.time()-t0:.0f}s")


def select(args):
    rows = [json.loads(line) for line in open(OUT)]
    cands = {n: [] for n in NAMES}
    hist = {n: np.zeros(12, int) for n in NAMES}
    for r in rows:
        for fc in r["faces"]:
            sc = dict(zip(NAMES, fc["sc"])) if "sc" in fc else {n: fc[n] for n in NAMES}  # old rows: per-name keys
            for k in hist:
                hist[k][min(int(sc[k] / 0.05), 11)] += 1
            if r["host_frame"] or fc["host"] > args.max_host or fc["box"][2] < args.min_w or fc["q"] < args.min_q:
                continue
            k = max(sc, key=sc.get)
            if args.lo <= sc[k] < args.hi:
                cands[k].append((sc[k], r["f"], fc))
    total_bytes = sum(r["size"] for r in rows)
    print("frames", len(rows), "faces", sum(len(r["faces"]) for r in rows),
          "no-face frames", sum(not r["faces"] for r in rows), f"{total_bytes/1e9:.2f} GB")
    for k in hist:
        print("hist", k, " ".join(f"{i*0.05:.2f}:{c}" for i, c in enumerate(hist[k])))
    dest = D + "/face_samples_aside/hard_20261125"
    chosen = {}
    for k, lst in cands.items():
        lst.sort(key=lambda x: -x[0])
        sel = []
        for sc, f, fc in lst:
            e = np.array(fc["e"])
            if all(float(e @ np.array(o[2]["e"])) <= args.max_sim for o in sel):
                sel.append((sc, f, fc))
            if len(sel) >= args.cap:
                break
        chosen[k] = sel
        os.makedirs(f"{dest}/{k}", exist_ok=True)
        for sc, f, fc in sel:
            shutil.copy2(f, f"{dest}/{k}/{sc:.3f}_{os.path.basename(f)}")
        print(k, "eligible", len(lst), "selected", len(sel))
    # contact sheet
    tiles = []
    for k, sel in chosen.items():
        for sc, f, fc in sel:
            im = cv2.imread(f)
            x, y, w, h = [int(v) for v in fc["box"]]
            m = int(0.4 * w)
            c = im[max(0, y - m):y + h + m, max(0, x - m):x + w + m]
            c = cv2.resize(c, (160, 160))
            cv2.putText(c, f"{k} {sc:.2f}", (3, 14), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 255, 255), 1)
            tiles.append(c)
    if tiles:
        cols = 10
        while len(tiles) % cols:
            tiles.append(np.zeros((160, 160, 3), np.uint8))
        sheet = np.vstack([np.hstack(tiles[i:i + cols]) for i in range(0, len(tiles), cols)])
        cv2.imwrite(dest + "/contact_sheet.jpg", sheet, [cv2.IMWRITE_JPEG_QUALITY, 85])
    print("would free (everything outside face_samples_aside):", f"{total_bytes/1e9:.2f} GB (nothing deleted)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("scan", "select"))
    ap.add_argument("--idle", type=float, default=0.5, help="sleep = idle * work time")
    ap.add_argument("--lo", type=float, default=0.38)
    ap.add_argument("--hi", type=float, default=0.45)
    ap.add_argument("--max-host", type=float, default=0.35)
    ap.add_argument("--min-w", type=float, default=70)
    ap.add_argument("--min-q", type=float, default=0.8)
    ap.add_argument("--max-sim", type=float, default=0.75)
    ap.add_argument("--cap", type=int, default=40)
    a = ap.parse_args()
    scan(a) if a.cmd == "scan" else select(a)

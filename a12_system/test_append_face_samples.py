import os
import pickle
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from a12_system.face_backend import SFACE_BACKEND
from a12_system.tools import append_face_samples as afs


def unit(seed):
    v = np.random.RandomState(seed).randn(128).astype(np.float32)
    return v / np.linalg.norm(v)


def near(base, other_seed, weight):
    """A vector at roughly cosine `weight` from `base`."""
    mix = weight * base + np.sqrt(1 - weight**2) * unit(other_seed)
    return (mix / np.linalg.norm(mix)).astype(np.float32)


ALICE, BOB = unit(1), unit(2)
GALLERY = ([ALICE, near(ALICE, 10, 0.8), BOB, near(BOB, 11, 0.8)], ["alice", "alice", "bob", "bob"])


def judge(embedding, kept=()):
    return afs.judge_sample(embedding, *GALLERY, "alice", list(kept))


def test_accepts_a_new_pose_of_the_target():
    ok, why = judge(near(ALICE, 20, 0.6))
    assert ok, why


def test_refuses_somebody_unknown():
    ok, why = judge(unit(99))
    assert not ok and "not clearly alice" in why


def test_refuses_when_the_other_person_matches_as_well():
    ok, why = judge(near(BOB, 21, 0.95))
    assert not ok


def test_refuses_a_sample_that_would_pull_the_other_person_in():
    # Closer to alice than to bob, but still at 0.5 from bob: refused.
    mix = (0.7 * ALICE + 0.6 * BOB)
    ok, why = judge((mix / np.linalg.norm(mix)).astype(np.float32))
    assert not ok and "too close to bob" in why


def test_refuses_the_same_pose_twice():
    first = near(ALICE, 22, 0.6)
    assert judge(first)[0]
    ok, why = judge(first, kept=[first])
    assert not ok and "same pose" in why


def _write(path, backend=SFACE_BACKEND, names=None):
    enc, nm = GALLERY
    with open(path, "wb") as handle:
        pickle.dump({"backend": backend, "encodings": list(enc), "names": names or list(nm)}, handle)


def test_append_adds_samples_keeps_the_rest_and_backs_up(tmp_path):
    path = str(tmp_path / "gallery.pkl")
    _write(path)
    before, after, backup = afs.append_to_gallery(path, [near(ALICE, 30, 0.6)], "alice")
    assert (before, after) == (2, 3)
    assert os.path.exists(backup)
    with open(path, "rb") as handle:
        data = pickle.load(handle)
    assert data["backend"] == SFACE_BACKEND
    assert data["names"] == ["alice", "alice", "bob", "bob", "alice"]
    assert len(data["encodings"]) == 5
    with open(backup, "rb") as handle:
        assert len(pickle.load(handle)["encodings"]) == 4


def test_append_refuses_people_who_are_not_enrolled(tmp_path):
    path = str(tmp_path / "gallery.pkl")
    _write(path)
    with pytest.raises(SystemExit):
        afs.append_to_gallery(path, [unit(5)], "carol")
    with open(path, "rb") as handle:
        assert len(pickle.load(handle)["encodings"]) == 4


def test_append_refuses_a_gallery_from_another_backend(tmp_path):
    path = str(tmp_path / "gallery.pkl")
    _write(path, backend="dlib")
    with pytest.raises(SystemExit):
        afs.append_to_gallery(path, [unit(5)], "alice")

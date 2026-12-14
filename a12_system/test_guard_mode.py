import pytest

from a12_system.guard_mode import GuardMode


class FakeResp:
    def __init__(self, status_code):
        self.status_code = status_code


class FakePost:
    def __init__(self, status=202, exc=None):
        self.status = status
        self.exc = exc
        self.calls = []

    def __call__(self, url, **kw):
        self.calls.append((url, kw))
        if self.exc:
            raise self.exc
        return FakeResp(self.status)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def wav(tmp_path):
    p = tmp_path / "warn.wav"
    p.write_bytes(b"RIFFfakewavdata")
    return str(p)


def make(tmp_path, wav, post=None, clock=None, url="http://speaker.invalid", **kw):
    return GuardMode(
        str(tmp_path / "guard.json"), url, "user", "pw", wav,
        post=post or FakePost(), clock=clock or Clock(), **kw,
    )


def test_default_is_disarmed_without_state_file(tmp_path, wav):
    assert make(tmp_path, wav).armed is False


def test_corrupt_state_file_means_disarmed(tmp_path, wav):
    (tmp_path / "guard.json").write_text("{not json")
    assert make(tmp_path, wav).armed is False


def test_toggle_persists_and_reloads(tmp_path, wav):
    g = make(tmp_path, wav)
    assert g.toggle() is True
    assert make(tmp_path, wav).armed is True
    assert g.set_armed(True) is False
    assert g.set_armed(False, "test") is True
    assert make(tmp_path, wav).armed is False


def test_play_warning_posts_wav_with_auth_and_volume(tmp_path, wav):
    post = FakePost()
    g = make(tmp_path, wav, post=post)
    assert g.speaker_configured is True
    assert g.play_warning() == "played"
    url, kw = post.calls[0]
    assert url == "http://speaker.invalid/speaker-play?volume=80"
    assert kw["data"] == b"RIFFfakewavdata"
    assert kw["auth"] == ("user", "pw")
    assert kw["timeout"] == 3


def test_cooldown_blocks_second_play_but_not_after_expiry(tmp_path, wav):
    post, clock = FakePost(), Clock()
    g = make(tmp_path, wav, post=post, clock=clock, cooldown_seconds=300)
    assert g.play_warning() == "played"
    clock.t += 10
    assert g.play_warning() == "cooldown"
    assert len(post.calls) == 1
    clock.t += 300
    assert g.play_warning() == "played"
    assert len(post.calls) == 2


def test_busy_409_does_not_start_cooldown(tmp_path, wav):
    post = FakePost(status=409)
    g = make(tmp_path, wav, post=post)
    assert g.play_warning() == "busy"
    post.status = 202
    assert g.play_warning() == "played"


def test_other_status_fails_without_cooldown(tmp_path, wav):
    post = FakePost(status=500)
    g = make(tmp_path, wav, post=post)
    assert g.play_warning() == "failed"
    post.status = 202
    assert g.play_warning() == "played"


def test_exception_from_post_returns_failed_and_does_not_raise(tmp_path, wav):
    g = make(tmp_path, wav, post=FakePost(exc=RuntimeError("boom")))
    assert g.play_warning() == "failed"


def test_missing_wav_returns_failed(tmp_path):
    g = make(tmp_path, str(tmp_path / "nope.wav"))
    assert g.play_warning() == "failed"


def test_not_configured_when_url_empty(tmp_path, wav):
    post = FakePost()
    g = make(tmp_path, wav, post=post, url="")
    assert g.speaker_configured is False
    assert g.play_warning() == "not_configured"
    assert post.calls == []


def test_not_configured_when_wav_path_empty(tmp_path, wav):
    post = FakePost()
    g = GuardMode(str(tmp_path / "guard.json"), "http://speaker.invalid", "u", "p", "",
                  post=post, clock=Clock())
    assert g.speaker_configured is False
    assert g.play_warning() == "not_configured"
    assert post.calls == []


def test_concurrent_play_second_caller_gets_busy(tmp_path, wav):
    import threading

    started, release = threading.Event(), threading.Event()
    calls = []

    def slow_post(url, **kw):
        calls.append(url)
        started.set()
        release.wait(5)
        return FakeResp(202)

    g = make(tmp_path, wav, post=slow_post)
    result = []
    t = threading.Thread(target=lambda: result.append(g.play_warning()))
    t.start()
    assert started.wait(5)
    assert g.play_warning() == "busy"
    release.set()
    t.join(5)
    assert result == ["played"]
    assert len(calls) == 1


def test_armed_not_blocked_while_post_in_flight(tmp_path, wav):
    import threading

    started, release = threading.Event(), threading.Event()

    def slow_post(url, **kw):
        started.set()
        release.wait(5)
        return FakeResp(202)

    g = make(tmp_path, wav, post=slow_post)
    t = threading.Thread(target=g.play_warning)
    t.start()
    assert started.wait(5)
    done = []
    t2 = threading.Thread(target=lambda: done.append((g.armed, g.toggle())))
    t2.start()
    t2.join(2)
    release.set()
    t.join(5)
    assert done == [(False, True)]


def test_non_object_json_state_means_disarmed(tmp_path, wav):
    (tmp_path / "guard.json").write_text("[]")
    assert make(tmp_path, wav).armed is False


def test_bad_volume_and_cooldown_fall_back_to_defaults(tmp_path, wav):
    g = make(tmp_path, wav, volume="abc", cooldown_seconds="x")
    assert g.volume == 80 and g.cooldown_seconds == 300.0
    assert make(tmp_path, wav, volume=500).volume == 100
    assert make(tmp_path, wav, volume=-5).volume == 0
    assert make(tmp_path, wav, cooldown_seconds=-1).cooldown_seconds == 300.0


def test_empty_credentials_send_no_auth(tmp_path, wav):
    post = FakePost()
    g = GuardMode(
        str(tmp_path / "g.json"), "http://speaker.invalid", "", "", wav,
        post=post, clock=Clock(),
    )
    assert g.play_warning() == "played"
    assert post.calls[0][1]["auth"] is None


def test_read_timeout_counts_as_played_and_starts_cooldown(tmp_path, wav):
    from requests.exceptions import ConnectTimeout, ReadTimeout

    def slow(*a, **k):
        raise ReadTimeout()

    g = make(tmp_path, wav, post=slow, cooldown_seconds=300)
    assert g.play_warning() == "played"
    assert g.play_warning() == "cooldown"

    def dead(*a, **k):
        raise ConnectTimeout()

    g2 = make(tmp_path, wav, post=dead)
    assert g2.play_warning() == "failed"
    assert g2.play_warning() == "failed"


def test_disarm_only_changes_when_armed(tmp_path, wav):
    g = make(tmp_path, wav)
    assert g.disarm("x") is False
    g.set_armed(True, "t")
    assert g.disarm("x") is True
    assert g.disarm("x") is False

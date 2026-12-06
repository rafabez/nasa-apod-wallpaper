from apod_wallpaper import cli


def _setup(monkeypatch, tmp_path, failures):
    calls = {"fetch": 0, "applied": [], "sleeps": []}

    def fetch(api_key, day, log):
        calls["fetch"] += 1
        if calls["fetch"] <= failures:
            raise TimeoutError("read timed out")
        return {"date": "2026-12-05", "title": "T", "media_type": "image", "url": "u"}

    monkeypatch.setattr(cli, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.source, "fetch_apod", fetch)
    monkeypatch.setattr(cli, "apply_wallpaper", lambda apod, d, log: calls["applied"].append(apod["date"]))
    monkeypatch.setattr(cli.time, "sleep", lambda s: calls["sleeps"].append(s))
    return calls


def test_scheduled_run_retries_then_applies(monkeypatch, tmp_path):
    calls = _setup(monkeypatch, tmp_path, failures=2)
    assert cli.main(["--scheduled", "--no-window"]) == 0
    assert calls["sleeps"] == cli.RETRY_WAITS[:2]
    assert calls["applied"] == ["2026-12-05"]
    assert (tmp_path / "last_applied").read_text() == "2026-12-05"


def test_scheduled_run_gives_up_after_all_retries(monkeypatch, tmp_path):
    calls = _setup(monkeypatch, tmp_path, failures=99)
    assert cli.main(["--scheduled", "--no-window"]) == 1
    assert calls["sleeps"] == cli.RETRY_WAITS
    assert calls["applied"] == []


def test_manual_run_does_not_wait(monkeypatch, tmp_path):
    calls = _setup(monkeypatch, tmp_path, failures=1)
    assert cli.main(["--no-window", "--no-schedule"]) == 1
    assert calls["sleeps"] == []

import pytest

from opentapovac import __version__
from opentapovac.cli import build_parser, main, request_from_args
from opentapovac.client import NoDaemon
from opentapovac.config import Config, load_config, load_daemon_credentials


def parse(*argv):
    return build_parser().parse_args(list(argv))


def test_version(capsys):
    with pytest.raises(SystemExit):
        main(["--version"])
    assert __version__ in capsys.readouterr().out


@pytest.mark.parametrize(
    ("flag", "mode"),
    [
        ("--vac", "vac"),
        ("--mop", "mop"),
        ("--vac-and-mop", "vac_and_mop"),
        ("--vac-then-mop", "vac_then_mop"),
        (None, None),
    ],
)
def test_mode_flags(flag, mode):
    args = parse("clean", *([flag] if flag else []), "kitchen")
    assert request_from_args(args).mode == mode


def test_clean_request():
    req = request_from_args(parse("clean", "--suction", "3", "--sequential", "--force", "kitchen", "outer hall"))
    assert req.rooms == ["kitchen", "outer hall"]
    assert req.suction == 3
    assert req.sequential
    assert req.force


def test_modes_exclusive():
    with pytest.raises(SystemExit):
        parse("clean", "--vac", "--mop", "kitchen")


def test_thorough():
    assert request_from_args(parse("clean", "--thorough", "kitchen")).thorough
    assert not request_from_args(parse("clean", "kitchen")).thorough


def test_no_idle_wait():
    assert request_from_args(parse("clean", "--no-idle-wait", "kitchen")).no_idle_wait
    assert not request_from_args(parse("clean", "kitchen")).no_idle_wait


def test_render_map(tmp_path, capsys):
    import json

    from tests.conftest import make_map

    dump = tmp_path / "map.json"
    dump.write_text("WARNING: x\n" + json.dumps({"getMapData": make_map()}))
    out = tmp_path / "map.png"
    assert main(["render-map", str(dump), str(out)]) == 0
    assert out.read_bytes().startswith(b"\x89PNG")


def test_log_standalone(tmp_path, capsys, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"state_dir: {tmp_path}\ncache_dir: {tmp_path}\ntimezone: UTC\ndaemon_url: http://127.0.0.1:9\n")
    (tmp_path / "events.jsonl").write_text('{"t": "2026-09-24T19:09:03+00:00", "level": "alert", "msg": "stuck"}\n')
    assert main(["--config", str(cfg), "log"]) == 0
    assert "19:09:03 alert  stuck" in capsys.readouterr().out


def test_room_completer(tmp_path, monkeypatch):
    from opentapovac.cli import room_completer

    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"cache_dir: {tmp_path}\n")
    (tmp_path / "rooms.json").write_text('[{"id": 1, "name": "kjøkken"}, {"id": 6, "name": null}]')
    monkeypatch.setenv("OPENTAPOVAC_CONFIG", str(cfg))
    assert sorted(room_completer("", parse("clean"))) == ["6", "kjøkken"]


def test_completion_hook():
    from hatch_build import completion_snippet

    assert "opentapovac" in completion_snippet()


@pytest.mark.parametrize(
    ("line", "choice"), [("done", "done"), ("D\n", "done"), (" can ", "cancel"), ("x", None), ("", None)]
)
def test_parse_choice(line, choice):
    from opentapovac.cli import parse_choice

    assert parse_choice(line, ["done", "cancel"]) == choice


def test_answer_parser():
    assert parse("answer", "done").choice == "done"
    assert parse("answer").choice is None


async def test_terminal_asker(monkeypatch, capsys):
    import asyncio
    import os

    from opentapovac.cli import TerminalAsker

    r, w = os.pipe()
    monkeypatch.setattr("sys.stdin", stdin := os.fdopen(r))
    os.write(w, b"x\ncan\n")
    sent = []

    async def fetch(job_id):
        return {"text": "carry it in", "choices": ["done", "cancel"]}

    async def send(job_id, choice):
        sent.append((job_id, choice))

    asker = TerminalAsker(fetch, send)
    asker.feed({"code": "ask", "job": "j1"})
    for _ in range(100):
        if sent:
            break
        await asyncio.sleep(0.01)
    assert sent == [("j1", "cancel")]
    assert capsys.readouterr().out.count("carry it in [done/cancel]") == 2
    os.close(w)
    stdin.close()


@pytest.mark.parametrize("code", ["answered", "going_on", "room_done"])
async def test_terminal_asker_cancelled_by_answer_elsewhere(monkeypatch, code):
    import asyncio
    import os

    from opentapovac.cli import TerminalAsker

    r, w = os.pipe()
    monkeypatch.setattr("sys.stdin", stdin := os.fdopen(r))

    async def fetch(job_id):
        return {"text": "q", "choices": ["done"]}

    async def send(job_id, choice):
        raise AssertionError("must not send")

    asker = TerminalAsker(fetch, send)
    asker.feed({"code": "ask", "job": "j1"})
    await asyncio.sleep(0.01)
    task = asker._task
    asker.feed({"code": code, "job": "j1"})
    await asyncio.sleep(0.01)
    assert task.cancelled()
    os.close(w)
    stdin.close()


def test_goto_target():
    from opentapovac.cli import goto_target

    assert goto_target(["4100", "-300"]) == ((4100, -300), None)
    assert goto_target(["outer", "hall"]) == (None, "outer hall")
    assert goto_target(["kitchen"]) == (None, "kitchen")


def test_goto_target_odd_numbers():
    from opentapovac.cli import goto_target

    assert goto_target(["--5", "3"]) == (None, "--5 3")


def test_print_status_shows_the_robot_clock(capsys):
    from opentapovac.cli import print_status

    clock = {
        "time_diff": 60,
        "skew": -60,
        "quiet_hours": "22:00–08:00",
        "quiet_hours_local": "23:00–09:00",
        "quiet_now": True,
        "quiet_starts_in": None,
        "quiet_ends_in": 143,
    }
    print_status({"status_text": "docked", "errors": [], "clock": clock})
    out = capsys.readouterr().out
    assert "robot clock: 60 min behind (time_diff 60)" in out
    assert "quiet hours: 22:00–08:00 robot time (23:00–09:00 here) — now, for 2 h 23 min more" in out


def test_print_status_quiet_hours_ahead(capsys):
    from opentapovac.cli import print_status

    clock = {
        "time_diff": 60,
        "skew": 0,
        "quiet_hours": "22:00–08:00",
        "quiet_hours_local": "22:00–08:00",
        "quiet_now": False,
        "quiet_starts_in": 45,
        "quiet_ends_in": None,
    }
    print_status({"status_text": "docked", "errors": [], "clock": clock})
    out = capsys.readouterr().out
    assert "robot clock" not in out
    assert "quiet hours: 22:00–08:00 — in 45 min\n" in out


def test_daemon_credentials(tmp_path, capsys):
    creds = tmp_path / "daemon.yaml"
    cfg = tmp_path / "config.yaml"
    base = f"state_dir: {tmp_path}\ncache_dir: {tmp_path}\ndaemon_credentials: {creds}\n"
    cfg.write_text(base + "daemon_url: https://vacuum.example.com\n")
    assert main(["--config", str(cfg), "status"]) == 2
    assert f"no daemon credentials: {creds}" in capsys.readouterr().err
    creds.write_text("user: ann\n")
    assert main(["--config", str(cfg), "status"]) == 2
    assert "`user:` and `pass:`" in capsys.readouterr().err
    creds.write_text("user: ann\npass: 1234\n")
    config = load_config(cfg)
    assert load_daemon_credentials(config) == ("ann", "1234")
    cfg.write_text(base + "daemon_url: http://vacuum.example.com\n")
    assert main(["--config", str(cfg), "status"]) == 2
    err = capsys.readouterr().err
    assert "https" in err
    assert "1234" not in err


def test_no_daemon_credentials_by_default():
    assert load_daemon_credentials(Config()) is None


@pytest.fixture
def remote(tmp_path):
    """A config with a login for a daemon elsewhere, and a robot the CLI could drive itself."""
    creds = tmp_path / "daemon.yaml"
    creds.write_text("user: ann\npass: s3cret\n")
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        f"state_dir: {tmp_path}\ncache_dir: {tmp_path}\ndaemon_credentials: {creds}\n"
        "daemon_url: https://vacuum.example.com\nrobot: {host: robot.invalid}\n"
    )
    return cfg, creds


@pytest.fixture
def started(monkeypatch):
    """The commands that got an engine of their own."""
    out = []

    async def standalone(args, config):
        out.append(args.command)
        return 0

    monkeypatch.setattr("opentapovac.cli.standalone", standalone)
    return out


@pytest.fixture
def pinged(monkeypatch):
    """The clients made; each finds no daemon."""
    out = []

    async def ping(self):
        out.append(self)
        raise NoDaemon("no answer")

    monkeypatch.setattr("opentapovac.client.DaemonClient.ping", ping)
    return out


@pytest.mark.parametrize("command", ["status", "serve"])
def test_no_second_engine_when_a_daemon_elsewhere_does_not_answer(remote, started, pinged, capsys, command):
    """It may be there all the same, behind a proxy that says 502."""
    cfg, _ = remote
    assert main(["--config", str(cfg), command]) == 2
    err = capsys.readouterr().err
    assert "no answer" in err
    assert "--no-daemon" in err
    assert started == []
    assert main(["--config", str(cfg), "--no-daemon", command]) == 0
    assert started == [command]


@pytest.mark.parametrize(
    "conf",
    ["", "daemon_url: http://localhost:9", "listen: 10.0.0.5:8765", "listen: 0.0.0.0:8765"],
)
def test_own_engine_when_no_daemon_answers_on_this_host(tmp_path, started, pinged, conf):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"state_dir: {tmp_path}\ncache_dir: {tmp_path}\n{conf}\n")
    assert main(["--config", str(cfg), "status"]) == 0
    assert started == ["status"]


def test_password_goes_to_the_configured_daemon_only(remote, started, pinged):
    cfg, _ = remote
    for url in ("https://other.example.com", "http://vacuum.example.com:8765", "http://192.168.0.7:8765"):
        assert main(["--config", str(cfg), "--daemon", url, "status"]) == 2
    assert [dc._auth for dc in pinged] == [{}, {}, {}]
    for url in ("https://vacuum.example.com/", "https://VACUUM.example.com:443"):
        main(["--config", str(cfg), "--daemon", url, "status"])
    assert all(dc._auth for dc in pinged[3:])
    assert len(pinged) == 5


@pytest.mark.parametrize("line", ["pass: @s3cret", "pass: %s3cret", "pass: s3: cret"])
def test_a_broken_credentials_file_does_not_show_the_password(remote, capsys, line):
    cfg, creds = remote
    creds.write_text(f"user: ann\n{line}\n")
    assert main(["--config", str(cfg), "status"]) == 2
    err = capsys.readouterr().err
    assert str(creds) in err
    assert "quote" in err
    assert "cret" not in err


def test_unreadable_daemon_credentials(remote, tmp_path, capsys):
    cfg, creds = remote
    creds.unlink()
    creds.mkdir()  # an OSError for root too, unlike mode 000
    assert main(["--config", str(cfg), "status"]) == 2
    assert str(creds) in capsys.readouterr().err


def test_a_login_in_the_url_is_refused(remote, capsys):
    cfg, _ = remote
    for url in ("http://bob:pw123@vacuum.example.com", "https://bob:pw123@vacuum.example.com"):
        assert main(["--config", str(cfg), "--daemon", url, "status"]) == 2
        err = capsys.readouterr().err
        assert "daemon_credentials" in err
        assert "pw123" not in err


def test_a_broken_tapo_credentials_file_does_not_show_the_password(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("KASA_USERNAME", raising=False)
    monkeypatch.delenv("KASA_PASSWORD", raising=False)
    creds = tmp_path / "tapo.yaml"
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        f"state_dir: {tmp_path}\ncache_dir: {tmp_path}\nrobot: {{host: robot.invalid, credentials: {creds}}}\n"
    )
    creds.write_text("user: ann\npass: @s3cret\n")
    assert main(["--config", str(cfg), "--no-daemon", "status"]) == 2
    err = capsys.readouterr().err
    assert str(creds) in err
    assert "cret" not in err

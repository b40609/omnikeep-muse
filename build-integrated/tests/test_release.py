"""No network. Live checks require explicit invocation of release_trial.py."""

import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from typing import Any

import pytest

import installer
from bundle import ASSETS, build
from integrated import cli, dispatch, recovery
from integrated.storage import open_vm
from keepcore import db
from lab import edit, on_card
from release_trial import swipe_replay
from samples import CHANNEL, TARGETS, xml
from subfeed.parser import Rejected, parse
from subfeed.policy import source
from subfeed.transport import Reply


@pytest.fixture(autouse=True)
def local(monkeypatch):
    def offline(*args, **kwargs):
        pytest.fail("unexpected network")

    monkeypatch.setattr(socket, "getaddrinfo", offline)
    monkeypatch.setattr(socket.socket, "connect", offline)
    mask = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(mask)


def call(folder, *args, data=b"") -> dict[str, Any]:
    return cli.run(folder, cli.parser().parse_args([str(arg) for arg in args]), data)


@pytest.fixture
def tmp_path():
    with TemporaryDirectory(dir=Path(__file__).resolve().parent) as folder:
        yield Path(folder)


@pytest.fixture
def store(tmp_path):
    folder = tmp_path / "vm"
    assert call(folder, "init") == {"tables": 30, "blank": True, "space_bound": False}
    return folder


def test_no_network_raw_link_and_replay(store):
    url = "https://x.com/example/status/123?name=測試#b"
    saved = call(store, "save", data=url.encode())
    assert saved["status"] == "saved" and saved["replayed"] is False
    assert call(store, "save", data=(url + "\r\n").encode()) == dict(saved, replayed=True)
    (card,) = call(store, "library")["items"]
    assert card["url"] == url and card["evidence_level"] == "L0"
    assert call(store, "status")["change_cursor"] == 1
    with pytest.raises(db.Invalid, match="not_blank"):
        call(store, "blank")


@pytest.mark.parametrize(
    "raw",
    [b"", b"file:///tmp", b"https://a.example\nhttps://b.example", b"z" * 1048577],
    ids=["empty", "scheme", "multiple", "oversize"],
)
def test_reject_before_queue(store, raw):
    with pytest.raises(ValueError):
        call(store, "save", data=raw)
    assert call(store, "blank")["blank"]


def test_receive_recovery_and_collision(store, monkeypatch):
    queued = ("receive", "--destination", call(store, "status")["sync_generation"])
    data = json.dumps({"request_id": "one", "url": "https://example.org/A", "title": "甲", "note": "乙"}).encode()

    def stop(*args):
        raise OSError("interrupted before readback")

    with monkeypatch.context() as m:
        m.setattr(dispatch, "readback", stop)
        with pytest.raises(OSError):
            call(store, *queued, data=data)
    receipt = call(store, *queued, data=data)
    assert receipt["replayed"] and receipt["seq"] == 1
    assert call(store, *queued, data=data) == receipt
    with pytest.raises(db.Invalid, match="intent_collision"):
        call(store, *queued, data=data.replace(b"/A", b"/B"))
    for extra in (b'"owner":1', b'"scope":{}', b'"url":"https://other.example"'):
        with pytest.raises(db.Invalid):
            call(store, *queued, data=data[:-1] + b"," + extra + b"}")
    assert call(store, "status")["library"] == 1


@pytest.mark.parametrize("pause_at", [0, 1, 2])
def test_refill_rechecks_permission_on_permanent_move(store, pause_at):
    sid = call(store, "subscribe", "rss", TARGETS["rss"])["source_id"]
    calls = []

    def inflight(src, *_):
        calls.append(src.url)
        if len(calls) == pause_at:
            assert not call(store, "pause", sid)["active"]
        if len(calls) == 1:
            return Reply(301, {"Location": "/moved/rss"})
        return Reply(200, {}, xml("rss"))

    result = cli.refill(store, cli.bound(store), inflight)["attempts"][0]
    assert calls == [TARGETS["rss"], "https://bulletin.example/moved/rss"][: pause_at or 2]
    assert result["status"] == ("stale_lease" if pause_at else "ok")
    assert call(store, "status")["candidates"] == (0 if pause_at else 2)
    assert call(store, "status")["library"] == 0


def test_refill_releases_vm_and_fences_revocation(store):
    sid = call(store, "subscribe", "rss", TARGETS["rss"])["source_id"]
    scope = cli.bound(store)

    def inflight(*args):
        assert call(store, "save", data=b"https://example.org")["status"] == "saved"
        assert not call(store, "pause", sid)["active"]
        return Reply(200, {}, xml("rss"))

    assert cli.refill(store, scope, inflight)["attempts"][0]["status"] == "stale_lease"
    assert call(store, "status")["candidates"] == 0
    assert call(store, "resume", sid)["active"]
    assert cli.refill(store, scope, lambda *_: Reply(200, {}, xml("rss")))["attempts"][0]["added"] == 2
    assert call(store, "refill")["attempts"] == []
    assert call(store, "status")["library"] == 1
    assert call(store, "status")["candidates"] == 2
    call(store, "pause", sid)
    assert call(store, "status")["candidates"] == 0
    call(store, "resume", sid)
    assert call(store, "status")["candidates"] == 2


def test_swipe_replay_from_feed_inventory(store, tmp_path):
    call(store, "save", data=b"https://example.org/0")
    for kind, target in TARGETS.items():
        call(store, "subscribe", kind, target)
    cli.refill(store, cli.bound(store), lambda src, *_: Reply(200, {}, xml(src.kind, range(1, 5))))
    restored = tmp_path / "restored"
    activate(restored, cut(store, tmp_path / "inventory.okvm"))
    result = swipe_replay(restored, tmp_path)
    assert result["old_destination_refused"]
    assert result["eligible"] == 16 and result["cards"] == 8 and result["max_per_source"] == 2
    assert result["before"] == result["after_replay"]
    assert result["next_arm"] == "personal" and result["next_cards"] > 0 and result["repeats"] == 0


def test_wrong_account_cannot_read_or_restore(store, tmp_path):
    other = tmp_path / "other"
    target = tmp_path / "restore"
    call(store, "save", data=b"https://example.org")
    call(other, "init")
    with pytest.raises(db.Invalid, match="unbound"), open_vm(store, cli.bound(other)):
        pytest.fail("wrong binding")
    path = str(tmp_path / "test.okvm")
    before = call(store, "backup", path)
    sha = before["sha256"]
    with pytest.raises(db.Invalid, match="wrong_restore_binding"):
        call(target, "restore", path, "--identity", str(other / "local.json"), "--sha256", sha)
    assert not target.exists()
    assert not call(target, "restore", path, "--identity", str(store / "local.json"), "--sha256", sha)["bound"]
    with pytest.raises(db.Invalid, match="unbound"):
        call(target, "refill")
    with pytest.raises(db.Invalid, match="unverified_restore"):
        call(target, "activate", "--sha256", "incorrect")
    call(target, "activate", "--sha256", sha)
    assert before == call(target, "backup", str(tmp_path / "second.okvm"))
    assert call(other, "blank")["blank"]
    with pytest.raises(FileExistsError):
        call(target, "init")


def test_only_okvm_survives_disaster(store, tmp_path):
    call(store, "save", data=b"https://example.org/private")
    call(store, "subscribe", "rss", TARGETS["rss"])
    old = call(store, "status")["sync_generation"]
    call(store, "receive", "--destination", old, "--defer", data=BODY)
    path, target = tmp_path / "only.okvm", tmp_path / "fresh"
    call(store, "backup", path)
    (store / "local.json").unlink()
    info = call(target, "inspect-backup", path)
    assert set(info) == {"scope", "sha256", "cut", "warning"}
    assert not target.exists()
    instance, sha = info["scope"]["instance"], info["sha256"]
    args = ("restore", path, "--confirm-instance", instance, "--sha256", sha)
    with pytest.raises(db.Invalid, match="wrong_restore_binding"):
        call(target, "restore", path, "--confirm-instance", "other", "--sha256", sha)
    with pytest.raises(db.Invalid, match="damaged_backup"):
        call(target, *args[:-1], "0" * 64)
    assert not target.exists()
    assert call(target, *args) == call(target, *args)
    activate(target, args)
    assert call(target, "status")["sync_generation"] != old
    assert call(target, "backup", tmp_path / "copy.okvm")["sha256"] == sha
    assert list(call(target, "recover")["results"].values()) == ["applied"]
    assert call(target, "status")["library"] == 2
    with pytest.raises(FileExistsError):
        call(target, *args)


def test_disaster_requires_explicit_local_confirmation(store, tmp_path):
    target, path = tmp_path / "target", tmp_path / "only.okvm"
    sha = call(store, "backup", path)["sha256"]
    for flags in ([], ["--identity", "anything", "--confirm-instance", "x"]):
        with pytest.raises(SystemExit):
            call(target, "restore", path, "--sha256", sha, *flags)
    data = db.decode(path.read_bytes())
    row = data["payload"]["authority"]["tables"]["binding"][0]
    row[1] = db.encode(dict(db.decode(row[1]), owner="external-account"))
    path.write_bytes(db.encode(data).encode())
    with pytest.raises(db.Invalid, match="damaged_backup"):
        call(target, "inspect-backup", path)
    data["sha256"] = recovery.checksum(data["payload"])
    path.write_bytes(db.encode(data).encode())
    with pytest.raises(db.Invalid, match="local_only"):
        call(target, "inspect-backup", path)
    with pytest.raises(db.Invalid, match="local_only"):
        call(target, "restore", path, "--confirm-instance", db.decode(row[1])["instance"], "--sha256", data["sha256"])
    assert not target.exists()


@pytest.mark.parametrize("command", ["backup", "handoff"])
@pytest.mark.parametrize("fault", ["disk_full", "truncated", "race"])
def test_backup_publication_refuses_damage_and_overwrite(store, tmp_path, monkeypatch, fault, command):
    path = tmp_path / "retry.okvm"
    write = recovery.write_private

    def interrupt(staged, raw):
        assert staged != path and not path.exists()
        write(staged, raw if fault == "race" else raw[:17])
        if fault == "disk_full":
            raise OSError(28, "disk full")
        if fault == "race":
            path.write_bytes(b"other writer")

    with monkeypatch.context() as m:
        m.setattr(recovery, "write_private", interrupt)
        expected = {"disk_full": OSError, "truncated": db.Invalid, "race": FileExistsError}
        with pytest.raises(expected[fault]):
            call(store, command, path)
    assert not list(tmp_path.glob(f".omnikeep-{command}-*"))
    frozen = call(store, "status")["handoff_id"] is not None
    assert frozen == (command == "handoff" and fault == "race")
    if fault == "race":
        assert path.read_bytes() == b"other writer"
        path = tmp_path / "reexport.okvm"
    assert not path.exists()
    meta = call(store, "backup" if frozen else command, path)
    assert call(store, "inspect-backup", path)["sha256"] == meta["sha256"]
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600


def test_native_youtube_feed_short_channel_requires_corroboration():
    kind = "youtube-channel"
    src = source(kind, CHANNEL)
    short = CHANNEL[2:]
    body = xml(kind).decode().replace(f"<yt:channelId>{CHANNEL}", f"<yt:channelId>{short}", 1)
    body = body.replace(
        "<id>urn:news</id>",
        f'<id>yt:channel:{short}</id><link rel="alternate" href="https://www.youtube.com/channel/{CHANNEL}"/>',
    )
    assert len(parse(src, body.encode(), 500)[0]) == 2
    for before, after, reason in [
        ("yt:channel:", "other:", "wrong_channel"),
        ("/channel/UC", "/channel/XX", "wrong_channel"),
        (f"<yt:channelId>{CHANNEL}", f"<yt:channelId>{short}", "wrong_source"),
    ]:
        with pytest.raises(Rejected, match=reason):
            parse(src, body.replace(before, after).encode(), 500)


def test_capture_timer_without_login_skips_registration(monkeypatch, tmp_path):
    def unknown(uid):
        raise KeyError(uid)

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(os, "getuid", lambda: 12345, raising=False)
    monkeypatch.setitem(sys.modules, "pwd", SimpleNamespace(getpwuid=unknown))
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected systemctl call"))
    assert installer.capture_timer(tmp_path / ".omnikeep-cli") is False


def test_capture_timer_only_for_login_home(monkeypatch, tmp_path):
    root = tmp_path / ".omnikeep-cli"
    calls = []
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "getuid", lambda: 12345, raising=False)
    login = SimpleNamespace(pw_dir=str(tmp_path))
    monkeypatch.setitem(sys.modules, "pwd", SimpleNamespace(getpwuid=lambda uid: login))
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: calls.append(args))
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    assert not installer.capture_timer(root)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    assert not installer.capture_timer(tmp_path / "temporary" / ".omnikeep-cli")
    assert not installer._stop_capture(tmp_path / "temporary" / ".omnikeep-cli")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert not installer._stop_capture(root)
    assert not calls
    assert installer.capture_timer(root)
    assert calls == [
        ["systemctl", "--user", "link", str(root / "omnikeep-capture.service"), str(root / "omnikeep-capture.timer")],
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", "omnikeep-capture.timer"],
    ]


@pytest.mark.parametrize("failure", ["unregistered", "other_home", "no_session", "is-enabled", "is-active"])
def test_linger_requires_verified_login_timer(monkeypatch, tmp_path, failure):
    monkeypatch.setattr(installer, "_login_home", lambda root: failure != "other_home")
    monkeypatch.setattr(installer, "_user_session", lambda: failure != "no_session")
    calls = []

    def check(*args):
        calls.append(args)
        if args[0] == failure:
            raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(installer, "_systemctl", check)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected loginctl"))
    status = installer._capture_status(tmp_path, registered=failure != "unregistered", enable_linger=True)
    assert not status["capture_timer"] and not status["capture_after_logout"] and status["linger"] == "unchecked"
    assert "omnikeep-capture.timer" in status["capture_warning"]
    assert bool(calls) == failure.startswith("is-")


@pytest.mark.parametrize(
    "enable,before,after,expected",
    [
        (True, b"no", b"yes", "yes"),
        (True, b"yes", None, "yes"),
        (False, b"no", None, "no"),
        (False, b"yes", None, "yes"),
        (True, b"no", b"no", "no"),
        (True, b"no", "denied", "no"),
        (True, b"no", "timeout", "unknown"),
        (True, b"unexpected", None, "unknown"),
        (True, "missing", None, "unknown"),
    ],
)
def test_linger_is_noninteractive_and_verified(monkeypatch, tmp_path, enable, before, after, expected):
    monkeypatch.setattr(os, "getuid", lambda: 12345, raising=False)
    monkeypatch.setattr(installer, "_timer_active", lambda root: True)
    calls = []
    query = ["loginctl", "--no-ask-password", "show-user", "12345", "--property=Linger", "--value"]
    change = ["loginctl", "--no-ask-password", "enable-linger", "12345"]

    def run(args, **kwargs):
        calls.append(args)
        assert kwargs["check"] and kwargs["stdin"] == subprocess.DEVNULL and kwargs["timeout"] > 0
        if args == change:
            if after == "denied":
                raise subprocess.CalledProcessError(1, args)
            return SimpleNamespace(stdout=b"")
        assert args == query
        if before == "missing":
            raise FileNotFoundError()
        if len(calls) > 1 and after == "timeout":
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        value = before if len(calls) == 1 or after == "denied" else after
        return SimpleNamespace(stdout=value + b"\n")

    monkeypatch.setattr(subprocess, "run", run)
    status = installer._capture_status(tmp_path, enable_linger=enable)
    assert calls == ([query, change, query] if after is not None else [query])
    assert status["capture_timer"] and status["linger"] == expected
    assert status["capture_after_logout"] == (expected == "yes")
    if expected == "yes":
        assert "capture_warning" not in status
    else:
        assert "loginctl enable-linger 12345" in status["capture_warning"]


@pytest.mark.parametrize("failure", ["venv", "pip", "smoke", "race"])
def test_first_install_is_retryable_and_never_removes_an_existing_root(tmp_path, monkeypatch, failure):
    root = tmp_path / ".omnikeep-cli"
    package = tmp_path / "app.pyz"
    package.write_bytes(build())

    def interrupt(*args, **kwargs):
        raise OSError("interrupted")

    def race(*args):
        root.mkdir()
        (root / "existing").write_bytes(b"mine")

    def make_venv(_builder, path):
        (path / "bin").mkdir()
        (path / "bin/pip").write_bytes(b"#!" + os.fsencode(path / "bin/python"))

    monkeypatch.setattr(installer.venv.EnvBuilder, "create", make_venv)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: None)
    monkeypatch.setattr(installer, "capture_timer", lambda *_: False)
    # Windows may disallow creating symlinks without developer mode.
    if os.name == "nt":
        monkeypatch.setattr(Path, "symlink_to", lambda self, target: self.write_text(target))
    with monkeypatch.context() as m:
        if failure == "venv":
            m.setattr(installer.venv.EnvBuilder, "create", interrupt)
        elif failure == "pip":
            m.setattr(subprocess, "run", interrupt)
        else:
            m.setattr(installer, "smoke", race if failure == "race" else interrupt)
        with pytest.raises(OSError):
            installer.install(package, root, tmp_path)
    assert not list(tmp_path.glob(".omnikeep-install-*"))
    if failure == "race":
        assert (root / "existing").read_bytes() == b"mine"
    else:
        assert not root.exists()
        assert installer.install(package, root, tmp_path)["installed"]
        assert (root / "omnikeep.pyz").read_bytes() == package.read_bytes()
        assert (root / "bin/pip").read_bytes() == b"#!" + os.fsencode(root / "bin/python")
    with pytest.raises(FileExistsError):
        installer.install(package, root, tmp_path)


def test_schema_migration_rolls_back_on_failure_and_preserves_queued_data(store, tmp_path):
    generation = call(store, "status")["sync_generation"]
    queued = call(store, "receive", "--defer", "--destination", generation, data=BODY)
    original = call(store, "backup", tmp_path / "before.okvm")["sha256"]
    with installer.schema_change(store, 1):
        pass
    with pytest.raises(OSError, match="publication"):
        with installer.schema_change(store, 2):
            raise OSError("publication")
    with closing(sqlite3.connect(store / "core" / db.FILE)) as core:
        assert core.execute("PRAGMA user_version").fetchone()[0] == 1
        assert not core.execute("SELECT 1 FROM sqlite_master WHERE name='captures'").fetchone()
    with installer.schema_change(store, 2):
        pass
    assert call(store, "backup", tmp_path / "after.okvm")["sha256"] == original
    assert call(store, "status")["sync_generation"] == generation
    assert call(store, "recover")["results"] == {queued["intent_id"]: "applied"}
    with pytest.raises(SystemExit, match="capture data"), installer.schema_change(store, 1):
        pytest.fail("must not publish incompatible runtime")
    assert call(store, "status")["library"] == 1


def test_rc4_snapshot_is_pinned_to_v1_hash_and_only_accepts_the_exact_v1_schema(store, tmp_path):
    meta = call(store, "backup", tmp_path / "v2.okvm")
    source = db.decode((tmp_path / "v2.okvm").read_bytes())["payload"]
    source["version"] = source["authority"]["version"] = 1
    path = tmp_path / "v1.okvm"
    target = tmp_path / "new"

    def write():
        sha = recovery.checksum(source)
        path.write_bytes(db.encode(dict(payload=source, sha256=sha)).encode())
        return sha

    write()
    with pytest.raises(db.Invalid, match="invalid_fields"):
        call(store, "inspect-backup", path)
    for table in db.CAPTURE_TABLES:
        del source["authority"]["tables"][table]
    sha = write()
    assert sha != meta["sha256"] and call(store, "inspect-backup", path)["sha256"] == sha
    args = ("restore", path, "--identity", store / cli.SCOPE_FILE, "--sha256")
    with pytest.raises(db.Invalid, match="damaged_backup"):
        call(target, *args, meta["sha256"])
    assert not target.exists() and call(target, *args, sha)["bound"] is False
    with db.open_store(target / "core") as core, db.transaction(core):
        core.execute("INSERT INTO capture_sites VALUES('example.org', 1, 0)")
    with pytest.raises(db.Invalid, match="restore_changed"):
        call(target, "activate", "--sha256", sha)


def test_package_allowlist():
    raw = build()
    assert raw == build()
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        assert sorted(z.namelist()) == sorted([*ASSETS, "manifest.json"])
        assert set(json.loads(z.read("manifest.json"))) == set(ASSETS)
        assert z.read("VERSION").decode().strip() == ASSETS["VERSION"].read_text().strip()
        for path in z.namelist():
            assert not Path(path).is_absolute() and ".." not in Path(path).parts
            assert not path.endswith((".sqlite3", ".okvm", ".txt", ".csv", ".db"))
        assert "samples.py" not in z.namelist()
        assert "OnCalendar=*-*-* *:00/5:00" in z.read("omnikeep-refill.timer").decode()
        assert b"omnikeep refill" in z.read("omnikeep-refill.service")
        assert b"omnikeep capture-worker" in z.read("omnikeep-capture.service")
        assert b"Unit=omnikeep-capture.service" in z.read("omnikeep-capture.timer")


@pytest.fixture
def releases(tmp_path, monkeypatch, request):
    root = tmp_path / ".omnikeep-cli"
    root.mkdir()
    app = root / "omnikeep.pyz"
    previous = tmp_path / "previous-version"
    previous.write_text(getattr(request, "param", "0.1.0-rc.2") + "\n", encoding="ascii", newline="\n")
    with monkeypatch.context() as m:
        m.setitem(ASSETS, "VERSION", previous)
        app.write_bytes(build())
    old, runtime = installer.inspect_package(app)
    for name, raw in runtime.items():
        (root / name).write_bytes(raw)
    candidate = tmp_path / "candidate.pyz"
    candidate.write_bytes(build())
    if sys.platform != "linux":
        monkeypatch.setattr(installer, "sync_dir", lambda _: None)

    def smoke(python, staged):
        assert python == root / "bin/python"
        subprocess.run([sys.executable, "-P", "-B", staged, "status", "--help"], cwd=tmp_path, check=True)

    monkeypatch.setattr(installer, "smoke", smoke)
    return root, candidate, old


@pytest.mark.parametrize("committed", [False, True])
def test_retry_interrupted_schema_switch_rechecks_both_sides_of_commit(releases, tmp_path, committed):
    root, package, _ = releases
    app = root / "omnikeep.pyz"
    app.write_bytes(package.read_bytes())
    folder = tmp_path / ".omnikeep-vm"
    call(folder, "init")
    generation = call(folder, "status")["sync_generation"]
    if not committed:
        with installer.schema_change(folder, 1):
            pass
    marker = root / ".schema-pending"
    marker.write_bytes(db.digest(app.read_bytes()).encode())
    assert not installer.switch_package(root, package, rollback=None)["changed"]
    assert not marker.exists()
    assert call(folder, "status")["sync_generation"] == generation
    assert call(folder, "blank")["tables"] == 30


@pytest.mark.parametrize("change", ["upgrade", "rollback", "unknown", "units"])
def test_only_pinned_brotli_runtime_switch_preserves_rc5_schema(tmp_path, monkeypatch, change):
    root = tmp_path / ".omnikeep-cli"
    root.mkdir()
    lock = "requirements-linux.lock"
    previous = tmp_path / "previous.lock"
    previous.write_bytes(ASSETS[lock].read_bytes().split(b"\n", 1)[1])
    current = build()
    with monkeypatch.context() as m:
        if change == "unknown":
            previous.write_bytes(b"unexpected")
        if change == "units":
            m.setitem(ASSETS, installer.CAPTURE_UNITS[0], previous)
        m.setitem(ASSETS, lock, previous)
        old = build()
    app = root / "omnikeep.pyz"
    candidate = tmp_path / "fix5.pyz"
    candidate.write_bytes(current)
    rollback = None
    if change == "rollback":
        app.write_bytes(current)
        rollback = db.digest(old)
        (root / "rollback").mkdir()
        (root / "rollback" / (rollback + ".pyz")).write_bytes(old)
    else:
        app.write_bytes(old)
    for name, data in installer.inspect_package(app)[1].items():
        (root / name).write_bytes(data)
    folder = tmp_path / ".omnikeep-vm"
    call(folder, "init")
    item = call(folder, "save", data=b"https://paper.example/keep")["item_id"]
    before = call(folder, "detail", item)

    def rebuild(root, package, current, candidate, wheels, target, *, same_schema):
        assert same_schema and target == 2
        with installer.schema_change(folder, target, same_schema=same_schema):
            return {"schema": target}

    monkeypatch.setattr(installer, "_change_runtime", rebuild)
    if change in ("unknown", "units"):
        with pytest.raises(SystemExit, match="runtime changed"):
            installer.switch_package(root, candidate, rollback=None)
    else:
        assert installer.switch_package(root, candidate, rollback=rollback) == {"schema": 2}
    assert call(folder, "detail", item) == before


@pytest.mark.parametrize("fault", [None, "blocked", "disable", "exchange", "no_session", "restore"])
def test_rc4_rollback_stops_capture_after_checks_and_before_exchange(releases, tmp_path, monkeypatch, fault):
    root, package, _ = releases
    app = root / "omnikeep.pyz"
    app.write_bytes(package.read_bytes())
    vm = tmp_path / ".omnikeep-vm"
    call(vm, "init")
    if fault == "blocked":
        call(vm, "save", data=b"https://example.org/keep")
    with monkeypatch.context() as m:
        for name in ("integrated/capture.py", *installer.CAPTURE_UNITS):
            m.delitem(ASSETS, name)
        old = build()
    sha = db.digest(old)
    monkeypatch.setattr(installer, "RC4_FIXED_SHA", sha)
    (root / "rollback").mkdir()
    (root / "rollback" / (sha + ".pyz")).write_bytes(old)

    # Model the login's systemctl links even on Windows without symlink privileges.
    config = tmp_path / ("config" if fault is None else ".config")
    units = config / "systemd/user"
    timer, service = installer.CAPTURE_UNITS
    links = {units / timer, units / service, units / "timers.target.wants" / timer}
    original = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda path: path in links or original(path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config) if fault is None else "relative")
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    if fault == "no_session":
        monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    else:
        monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/12345/bus")
    monkeypatch.setattr(installer, "_login_home", lambda path: path == root)
    calls = []

    def systemctl(args, **kwargs):
        assert app.read_bytes() == package.read_bytes()
        assert args[:2] == ["systemctl", "--user"] and kwargs["check"] and kwargs["timeout"]
        calls.append(args[2:])
        if fault == "disable" and args[2] == "disable":
            raise subprocess.CalledProcessError(1, args)
        if fault == "restore" and args[2] == "enable":
            raise subprocess.CalledProcessError(1, args)

    def prepare(source, staged, wheels, final):
        staged.mkdir()
        (staged / "omnikeep.pyz").write_bytes(source.read_bytes())
        return installer.inspect_package(source)

    def exchange(staged, installed, *, exchange):
        assert exchange and calls == [["stop", timer, service], ["disable", timer, service]]
        if fault in {"exchange", "restore"}:
            raise OSError("exchange failed")
        temporary = tmp_path / "old-runtime"
        installed.rename(temporary)
        staged.rename(installed)
        temporary.rename(staged)

    monkeypatch.setattr(subprocess, "run", systemctl)
    monkeypatch.setattr(installer, "_prepare", prepare)
    monkeypatch.setattr("integrated.storage.linux_rename", exchange)
    if fault is None:
        result = installer.switch_package(root, package, rollback=sha)
        assert result["schema"] == 1 and not result["capture_timer"] and app.read_bytes() == old
        assert calls == [["stop", timer, service], ["disable", timer, service]]
    else:
        error = {
            "exchange": "exchange failed",
            "no_session": "no user session",
            "restore": "could not restore RC5 capture timer",
        }.get(fault, "rollback blocked")
        with pytest.raises(OSError if fault == "exchange" else SystemExit, match=error):
            installer.switch_package(root, package, rollback=sha)
        assert app.read_bytes() == package.read_bytes()
        assert call(vm, "status")["library"] == int(fault == "blocked")
        assert not list(tmp_path.glob(".omnikeep-runtime-*"))
        if fault in {"blocked", "no_session"}:
            assert not calls
        else:
            assert calls[:2] == [["stop", timer, service], ["disable", timer, service]]
            assert calls[-1] == ["enable", "--now", timer]


def test_pre_capture_package_cannot_replace_initialized_vm(releases, tmp_path, monkeypatch):
    root, package, _ = releases
    app = root / "omnikeep.pyz"
    app.write_bytes(package.read_bytes())
    vm = tmp_path / ".omnikeep-vm"
    call(vm, "init")
    saved = call(vm, "save", data=b"https://example.org/keep")
    with monkeypatch.context() as m:
        for name in ("integrated/capture.py", *installer.CAPTURE_UNITS):
            m.delitem(ASSETS, name)
        previous = build()
    history = root / "rollback"
    history.mkdir()
    sha = db.digest(previous)
    old = history / (sha + ".pyz")
    old.write_bytes(previous)
    for candidate, rollback in [(old, None), (package, sha)]:
        with pytest.raises(SystemExit, match="rollback blocked: capture schema"):
            installer.switch_package(root, candidate, rollback=rollback)
        assert app.read_bytes() == package.read_bytes()
        assert call(vm, "detail", saved["item_id"])["capture"]["state"] == "pending"


def test_upgrade_rollback_preserves_vm_and_can_repeat(releases, tmp_path):
    root, package, old = releases
    vm = tmp_path / ".omnikeep-vm"
    call(vm, "init")
    call(vm, "save", data=b"https://example.org/before")
    before = call(vm, "status")
    app = root / "omnikeep.pyz"
    new = installer.inspect_package(package)[0]
    report = installer.switch_package(root, package, rollback=None)
    assert report == dict(new, changed=True, previous_sha256=old["sha256"])
    assert not installer.switch_package(root, package, rollback=None)["changed"]
    assert call(vm, "status") == before
    call(vm, "save", data=b"https://example.org/after")
    reverted = installer.switch_package(root, package, rollback=report["previous_sha256"])
    assert reverted == dict(old, changed=True, previous_sha256=new["sha256"])
    assert installer.inspect_package(app)[0] == old
    assert call(vm, "status")["library"] == 2
    assert installer.switch_package(root, package, rollback=None) == report
    assert call(vm, "status")["sync_generation"] == before["sync_generation"]


@pytest.mark.parametrize("fault", ["smoke", "swap", "runtime", "manifest", "rollback"])
def test_failed_switch_keeps_current_package(releases, monkeypatch, fault):
    root, package, old = releases
    app = root / "omnikeep.pyz"
    rollback = None

    def fail(*args):
        raise OSError("interrupted")

    if fault == "smoke":
        monkeypatch.setattr(installer, "smoke", fail)
    elif fault == "swap":
        monkeypatch.setattr(os, "replace", fail)
    elif fault == "runtime":
        (root / "requirements-linux.lock").write_bytes(b"other")
    elif fault == "manifest":
        with zipfile.ZipFile(package, "a") as z:
            z.writestr("unlisted", b"")
    else:
        rollback = installer.switch_package(root, package, rollback=None)["previous_sha256"]
        assert rollback == old["sha256"]
        (root / "rollback" / (rollback + ".pyz")).write_bytes(package.read_bytes())
    before = app.read_bytes()
    with pytest.raises((OSError, SystemExit)):
        installer.switch_package(root, package, rollback=rollback)
    assert app.read_bytes() == before
    assert not list(root.glob(".upgrade-*"))


def test_bootstrap_help_without_site_packages(tmp_path):
    package = tmp_path / "omnikeep.pyz"
    package.write_bytes(build())
    for args in (["--help"], ["-h"], ["install", "--help"], ["--version"]):
        result = subprocess.run(
            [sys.executable, "-I", "-S", package, *args], cwd=tmp_path,
            env={**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)},
            check=True, capture_output=True, text=True,
        )
        if args == ["--version"]:
            assert json.loads(result.stdout) == installer.inspect_package(package)[0]
        elif args[0] == "install":
            assert "--no-enable-linger" in result.stdout
        else:
            assert all(command in result.stdout for command in installer.MANAGEMENT)
            assert "install --help" in result.stdout
    assert list(tmp_path.iterdir()) == [package]


def test_installed_help_lists_library_commands(tmp_path):
    root = tmp_path / ".omnikeep-cli"
    root.mkdir()
    package = root / "omnikeep.pyz"
    package.write_bytes(build())
    # Reuse the test interpreter's wheels while simulating the launcher's venv prefix.
    probe = """
import runpy, sys
sys.prefix = sys.argv[1]
sys.argv = sys.argv[2:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
    result = subprocess.run(
        [sys.executable, "-P", "-B", "-c", probe, root, package, "--help"],
        cwd=tmp_path, check=True, capture_output=True,
    )
    assert b"library" in result.stdout and b"space-call" in result.stdout


def test_smoke_requires_runtime_imports(tmp_path, monkeypatch):
    broken = tmp_path / "omnikeep.pyz"
    monkeypatch.delitem(ASSETS, "integrated/cli.py")
    broken.write_bytes(build())
    with pytest.raises(subprocess.CalledProcessError):
        installer.smoke(Path(sys.executable), broken)


def test_packaged_refill_loads_extractor(tmp_path):
    # --help does not exercise the extractor's lazy imports. Load the archive first
    # in a fresh interpreter so modules from the source checkout cannot mask omissions.
    package = tmp_path / "omnikeep.pyz"
    package.write_bytes(build())
    probe = """
import sys
sys.path.insert(0, sys.argv[1])
from integrated.evidence import prepare_entry
from integrated.vm import public_share_url
assert public_share_url("https://journal.example/article?source=rss")
assert "trafilatura" not in sys.modules
assert public_share_url("https://youtu.be/abcdefghijk?t=90s")
entry = prepare_entry(dict(title="River survey", excerpt="", author="", rights="metadata", kind="article"))
assert entry["title"] == "River survey"
"""
    subprocess.run([sys.executable, "-B", "-P", "-c", probe, str(package)], cwd=tmp_path, check=True)


# Field checks at process, account and restore boundaries.
BODY = b'{"request_id":"one","url":"https://reading.example/story","note":"offline"}'
CRASH = """
import os, sys
from integrated import cli, recovery
from keepcore import db, sync
point = sys.argv.pop(1)
write = db.write_private
stage = recovery.write_private
deliver = sync.deliver
activate = recovery.rebind
publish = recovery.publish

def stop_publish(staged, target):
    if point == "handoff_committed":
        os._exit(86)
    publish(staged, target)

def stop_write(path, data):
    if point == "identity" and path.name == cli.SCOPE_FILE:
        os._exit(86)
    return write(path, data)

def stop_backup(path, data):
    if point == "backup":
        stage(path, data[:10])
        os._exit(86)
    return stage(path, data)

def stop_send(*args):
    if point == "dispatch":
        os._exit(86)
    result = deliver(*args)
    if point == "receipt":
        os._exit(86)
    return result

def stop_activate(*args, **kwargs):
    activate(*args, **kwargs)
    if point == "activated":
        os._exit(86)

db.write_private = stop_write
recovery.write_private = stop_backup
sync.deliver = stop_send
recovery.rebind = stop_activate
recovery.publish = stop_publish
sys.exit(cli.main())
"""


def crash(folder, boundary, *args, data=b""):
    assert folder.name == ".omnikeep-vm"
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", CRASH, boundary, *args],
        input=data,
        capture_output=True,
        env=dict(os.environ, HOME=str(folder.parent), USERPROFILE=str(folder.parent)),
        cwd=Path(__file__).resolve().parents[1],
        timeout=45,
    )
    assert proc.returncode == 86 and not proc.stdout, proc.stderr


def cut(folder, path):
    meta = call(folder, "backup", path)
    return ("restore", path, "--identity", folder / cli.SCOPE_FILE, "--sha256", meta["sha256"])


def test_killed_backup_can_retry_same_name(tmp_path):
    src, path = tmp_path / ".omnikeep-vm", tmp_path / "cut.okvm"
    call(src, "init")
    crash(src, "backup", "backup", path)
    assert not path.exists() and not list(tmp_path.rglob("*.okvm"))
    cut(src, path)
    assert call(src, "inspect-backup", path)["cut"] == 0


def activate(folder, args):
    assert call(folder, *args)["bound"] is False
    with pytest.raises(db.Invalid, match="unbound"):
        call(folder, "status")
    assert call(folder, "activate", *args[-2:])["active"]


def test_handoff_freezes_source_and_moves_pending_once(store, tmp_path):
    path, new = tmp_path / "move.okvm", tmp_path / "new"
    saved = call(store, "save", data=b"https://example.org/first")
    generation = call(store, "status")["sync_generation"]
    receive = ("receive", "--destination", generation)
    queued = call(store, *receive, "--defer", data=BODY)
    meta = call(store, "handoff", path)
    assert meta["handoff_id"] == call(store, "status")["handoff_id"]
    assert meta["cut"] == saved["seq"] == 1
    activate(new, ("restore", path, "--identity", store / cli.SCOPE_FILE, "--sha256", meta["sha256"]))
    assert call(new, "status")["handoff_id"] is None
    assert call(new, "status")["sync_generation"] != generation
    assert call(new, "recover")["results"] == {queued["intent_id"]: "applied"}
    assert call(new, "recover")["results"] == {}
    assert call(new, "save", data=b"https://example.org/new")["status"] == "saved"
    assert call(new, "status")["library"] == 3
    for args in (
        ("save",),
        receive,
        (*receive, "--defer"),
        ("refill",),
        ("recover",),
        ("subscribe", "rss", TARGETS["rss"]),
        ("pause", "source"),
        ("resume", "source"),
        ("handoff", tmp_path / "another.okvm"),
    ):
        with pytest.raises(db.Invalid, match="handoff_read_only"):
            call(store, *args, data=b"https://example.org/late" if args[0] == "save" else BODY)
    assert call(store, "library")["total"] == 1
    assert call(store, "pending")["items"][0]["intent_id"] == queued["intent_id"]
    assert call(store, "backup", tmp_path / "copy.okvm")["sha256"] == meta["sha256"]
    with open_vm(store, cli.bound(store)) as vm:
        assert vm.output("share", id=saved["item_id"], authorized=True)["url"] == "https://example.org/first"
        with pytest.raises(db.Invalid, match="handoff_read_only"):
            vm.submit(edit("late", "other", 0, "save", db.now(), {"note": "late"}))
        with pytest.raises(db.Invalid, match="handoff_read_only"):
            vm.deck("late")
        with pytest.raises(db.Invalid, match="handoff_read_only"):
            vm.tick(lambda *_: pytest.fail("unexpected fetch"))
        for conn, table in ((vm.authority, "items"), (vm.feed, "intents")):
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                conn.execute(f"DELETE FROM {table}")


def test_handoff_preserves_conflict_drafts_and_pending_chain_in_single_file(store, tmp_path):
    path, new = tmp_path / "handoff.okvm", tmp_path / "target"
    with open_vm(store, cli.bound(store)) as vm:
        dest = vm.destination
        at = db.now()
        vm.submit(edit("first", "x", 0, "save", at, {"note": "start"}), destination=dest)
        proof = vm.read("detail", id="x")["base_event"]
        for iid, action, value, expected in [
            ("star", "starred", True, "applied"),
            ("one", "note", "accepted", "applied"),
            ("two", "note", "draft", "conflict"),
        ]:
            result = vm.submit(edit(iid, "x", 1, action, at, value, base_event=proof), destination=dest)
            assert result["status"] == expected
        vm.enqueue(edit("save", "y", 0, "save", at, {"note": "pending"}), destination=dest)
        vm.enqueue(edit("write", "y", 1, "note", at, "next", after_intent="save"), destination=dest)
    meta = call(store, "handoff", path)
    state = call(store, "status")
    assert state["handoff_id"] == meta["handoff_id"] and state["unresolved_failures"] == 1
    assert state["pending"]["total"] == 2
    drafts = call(store, "failures")
    assert drafts["items"][0]["original"]["value"] == "draft"
    ack = ("ack-failure", "two", "--confirm")
    for args in (ack, ("recover",)):
        with pytest.raises(db.Invalid, match="handoff_read_only"):
            call(store, *args)
    instance = call(store, "inspect-backup", path)["scope"]["instance"]
    activate(new, ("restore", path, "--confirm-instance", instance, "--sha256", meta["sha256"]))
    assert call(new, "backup", tmp_path / "again.okvm")["sha256"] == meta["sha256"]
    assert call(new, "failures") == drafts
    assert call(new, "recover")["results"] == {"save": "applied", "write": "applied"}
    assert not call(new, "recover")["results"]
    assert call(new, *ack)["acknowledged"]
    assert call(new, "status")["unresolved_failures"] == 0
    assert call(store, "failures") == drafts and call(store, "status") == state


def test_handoff_while_refill_is_fetching(store, tmp_path):
    call(store, "subscribe", "rss", TARGETS["rss"])
    path = tmp_path / "move.okvm"

    def inflight(*args):
        call(store, "handoff", path)
        return Reply(200, {}, xml("rss"))

    with pytest.raises(db.Invalid, match="handoff_read_only"):
        cli.refill(store, cli.bound(store), inflight)
    assert call(store, "status")["candidates"] == 0
    call(store, "backup", tmp_path / "copy.okvm")
    assert path.read_bytes() == (tmp_path / "copy.okvm").read_bytes()


def test_writer_waiting_for_lease_rechecks_handoff(store, tmp_path):
    waiting = Event()
    scope = cli.bound(store)

    def writer():
        waiting.set()
        return call(store, "save", data=b"https://example.org/late")

    with ThreadPoolExecutor(max_workers=1) as pool:
        with open_vm(store, scope) as vm:
            pending = pool.submit(writer)
            assert waiting.wait(timeout=5)
            meta = recovery.handoff(vm, tmp_path / "move.okvm")
            assert vm.read("state")["handoff_id"] == meta["handoff_id"]
            assert vm.authority.execute("SELECT enabled FROM binding").fetchone()[0] == 0
            with pytest.raises(db.Invalid, match="handoff_read_only"):
                vm.recover()
        with pytest.raises(db.Invalid, match="handoff_read_only"):
            pending.result(timeout=10)
    assert call(store, "blank")["blank"]


def test_cancel_only_current_handoff_and_no_activation_bypass(store, tmp_path):
    restored = tmp_path / "restored"
    args = cut(store, tmp_path / "initial.okvm")
    activate(restored, args)
    generation = call(restored, "status")["sync_generation"]
    first = call(restored, "handoff", tmp_path / "first.okvm")
    cancel = ("cancel-handoff", "--confirm-no-active-copy", first["handoff_id"])
    with pytest.raises(db.Invalid, match="handoff_read_only"):
        call(restored, "activate", *args[-2:])
    with pytest.raises(FileExistsError):
        call(restored, *args)
    assert call(restored, *cancel)["active"]
    assert call(restored, "status")["sync_generation"] == generation
    assert call(restored, "save", data=b"https://example.org/back")["status"] == "saved"
    second = call(restored, "handoff", tmp_path / "second.okvm")
    with pytest.raises(db.Invalid, match="handoff_mismatch"):
        call(restored, *cancel)
    assert call(restored, "status")["handoff_id"] == second["handoff_id"] != first["handoff_id"]
    with pytest.raises(db.Invalid, match="handoff_read_only"):
        call(restored, "refill")


def test_handoff_rollback_before_publication(store, tmp_path, monkeypatch):
    path = tmp_path / "move.okvm"
    original = call(store, "status")

    def full(staged, data):
        staged.write_bytes(data[:10])
        raise OSError("disk full")

    with monkeypatch.context() as m:
        m.setattr(recovery, "write_private", full)
        with pytest.raises(OSError, match="disk full"):
            call(store, "handoff", path)
    assert not path.exists() and not list(tmp_path.glob(".omnikeep-handoff-*"))
    path.write_bytes(b"existing")
    with pytest.raises(FileExistsError):
        call(store, "handoff", path)
    assert path.read_bytes() == b"existing"
    assert call(store, "status") == original
    assert call(store, "save", data=b"https://example.org/retry")["status"] == "saved"


def test_handoff_crash_after_commit_allows_reexport(tmp_path):
    folder = tmp_path / ".omnikeep-vm"
    call(folder, "init")
    call(folder, "save", data=b"https://example.org/first")
    path = tmp_path / "move.okvm"
    crash(folder, "handoff_committed", "handoff", path)
    assert not path.exists() and call(folder, "status")["handoff_id"]
    with pytest.raises(db.Invalid, match="handoff_read_only"):
        call(folder, "save", data=b"https://example.org/late")
    new = tmp_path / "new"
    activate(new, cut(folder, path))
    assert call(new, "library") == call(folder, "library")


def test_switch_accounts_before_delivery(tmp_path):
    a, b = tmp_path / "A", tmp_path / "B"
    call(a, "init")
    call(b, "init")
    destination = call(a, "status")["sync_generation"]
    queued = ("receive", "--destination", destination)
    deferred = call(a, *queued, "--defer", data=BODY)
    assert deferred["status"] == "queued" and call(a, "status")["pending"]["pending_dispatch"] == 1
    assert call(a, "status")["library"] == 0
    assert not call(b, "recover")["results"]
    with pytest.raises(db.Invalid, match="resync_required"):
        call(b, *queued, data=BODY)
    with pytest.raises(db.Invalid, match="invalid_fields"):
        call(
            b,
            "receive",
            "--destination",
            call(b, "status")["sync_generation"],
            data=BODY[:-1] + b',"destination":"self-asserted"}',
        )
    assert call(b, "blank")["blank"]
    assert call(a, "recover")["results"] == {deferred["intent_id"]: "applied"}
    assert not call(a, "recover")["results"]
    first = call(a, *queued, data=BODY)
    assert first["replayed"] and call(a, *queued, data=BODY) == first
    assert call(a, "status")["library"] == 1
    new = tmp_path / "A-restored"
    activate(new, cut(a, tmp_path / "a.okvm"))
    with pytest.raises(db.Invalid, match="resync_required"):
        call(new, *queued, data=BODY)
    assert call(new, "status")["library"] == 1


@pytest.mark.parametrize("boundary", ["dispatch", "receipt"])
def test_recover_without_input_across_cut(tmp_path, boundary):
    src, dst = tmp_path / ".omnikeep-vm", tmp_path / "new"
    call(src, "init")
    generation = call(src, "status")["sync_generation"]
    crash(src, boundary, "receive", "--destination", generation, data=BODY)
    status = call(src, "status")
    assert status["waiting"] == 0 and status["library"] == int(boundary == "receipt")
    assert status["pending"]["total"] == status["pending"]["pending_" + boundary] == 1
    activate(dst, cut(src, tmp_path / "pending.okvm"))
    assert call(dst, "status")["pending"] == status["pending"]
    assert list(call(dst, "recover")["results"].values()) == ["applied"]
    assert not call(dst, "recover")["results"]
    final = call(dst, "status")
    assert final["pending"]["total"] == 0 and final["library"] == final["change_cursor"] == 1
    with open_vm(dst, cli.bound(dst)) as vm:
        assert vm.authority.execute("SELECT count(*) FROM inbox").fetchone()[0] == 1
        assert db.decode(vm.feed.execute("SELECT event FROM dispatch").fetchone()[0])["sync_generation"] == generation


def test_interrupted_publication_and_activation_reply(tmp_path):
    src, dst = tmp_path / "source", tmp_path / ".omnikeep-vm"
    call(src, "init")
    call(src, "save", data=b"https://example.org/one")
    args = cut(src, tmp_path / "cut.okvm")
    crash(dst, "identity", *args)
    assert not dst.exists()
    assert call(dst, *args) == call(dst, *args)
    crash(dst, "activated", "activate", *args[-2:])
    generation = call(dst, "status")["sync_generation"]
    call(dst, "save", data=b"https://example.org/two")
    assert call(dst, "activate", *args[-2:])["active"]
    status = call(dst, "status")
    assert status["sync_generation"] == generation and status["library"] == 2
    with pytest.raises(db.Invalid, match="unverified_restore"):
        call(dst, "activate", "--sha256", "wrong")
    with pytest.raises(FileExistsError):
        call(dst, *args)


def test_verify_staged_identity_and_no_clobber(tmp_path, monkeypatch):
    src, dst = tmp_path / "source", tmp_path / "standby"
    call(src, "init")
    args = cut(src, tmp_path / "cut.okvm")
    write = db.write_private

    def damaged(path, data):
        write(path, b"{}" if path.name == cli.SCOPE_FILE else data)

    with monkeypatch.context() as m:
        m.setattr(db, "write_private", damaged)
        with pytest.raises(db.Invalid, match="unverified_restore"):
            call(dst, *args)
    assert not dst.exists()
    publish = recovery.publish

    def race(staged, target):
        target.mkdir()
        publish(staged, target)

    with monkeypatch.context() as m:
        m.setattr(recovery, "publish", race)
        with pytest.raises(FileExistsError):
            call(dst, *args)
    assert dst.is_dir() and not list(dst.iterdir())


def test_upgrade_legacy_activation_requires_the_original_cut(tmp_path):
    src = tmp_path / "original"
    call(src, "init")
    args = cut(src, tmp_path / "original.okvm")
    for changed in (True, False):
        target = tmp_path / str(changed)
        call(target, *args)
        with db.open_store(target / "core") as authority, db.transaction(authority):
            authority.execute("UPDATE binding SET enabled=1")
            if changed:
                authority.execute("UPDATE profile SET rev=1")
        with pytest.raises(db.Invalid, match="activation_required"):
            call(target, "status")
        if changed:
            with pytest.raises(db.Invalid, match="restore_changed"):
                call(target, "activate", *args[-2:])
        else:
            assert call(target, "activate", *args[-2:])["active"]
            assert call(target, "status")["sync_generation"] != call(src, "status")["sync_generation"]


@pytest.mark.parametrize("reason", ["merged_receipt", "dependent_queue", "handoff", "unresolved_failure", "incomplete"])
def test_rc2_rollback_checks_local_data_before_swap(releases, tmp_path, reason):
    root, package, old = releases
    folder = tmp_path / ".omnikeep-vm"
    call(folder, "init")
    installer.switch_package(root, package, rollback=None)
    with open_vm(folder, cli.bound(folder)) as vm:
        dest = vm.destination
        vm.submit(edit("s", "x", 0, "save", 1, {"url": "https://example.org/1"}), destination=dest)
        proof = vm.read("basis", id="x")["base_event"]
        vm.submit(edit("a", "x", 1, "note", 2, "A", base_event=proof), destination=dest)
        if reason == "merged_receipt":
            vm.submit(edit("b", "x", 1, "starred", 3, True, base_event=proof), destination=dest)
        if reason == "dependent_queue":
            vm.enqueue(edit("b", "x", 2, "starred", 3, True, after_intent="a"), destination=dest)
        if reason == "unresolved_failure":
            vm.submit(edit("b", "x", 1, "note", 3, "B", base_event=proof), destination=dest)
    if reason == "handoff":
        call(folder, "handoff", tmp_path / "transfer.okvm")
    if reason == "incomplete":
        (folder / "READY").unlink()
    app = root / "omnikeep.pyz"
    before = app.read_bytes()
    with pytest.raises(SystemExit, match=reason):
        installer.switch_package(root, package, rollback=old["sha256"])
    assert app.read_bytes() == before and not list(root.glob(".upgrade-*"))
    if reason == "unresolved_failure":
        with open_vm(folder, cli.bound(folder)) as vm:
            vm.acknowledge_failure("b", confirm=True)
        assert installer.switch_package(root, package, rollback=old["sha256"])["changed"]


@pytest.mark.parametrize("releases", ["0.1.0-rc.3"], indirect=True)
def test_rc3_rollback_between_recovery_pages_preserves_unseen_note(releases, tmp_path):
    root, package, old = releases
    folder = tmp_path / ".omnikeep-vm"
    call(folder, "init")
    installer.switch_package(root, package, rollback=None)
    with open_vm(folder, cli.bound(folder)) as vm:
        dest = vm.destination
        proof = vm.submit(edit("s", "x", 0, "save", 1, {"note": "original"}))["receipt"]["sha256"]
        for n in range(98):
            vm.enqueue(edit(f"save-{n}", f"item-{n}", 0, "save", 2, {"note": "page one"}), destination=dest)
        vm.enqueue(edit("first", "x", 1, "note", 3, "offline", base_event=proof), destination=dest)
        vm.enqueue(edit("star", "x", 2, "starred", 4, True, after_intent="first"), destination=dest)
        last = edit("last", "x", 3, "note", 5, "later offline", after_intent="star")
        vm.enqueue(last, destination=dest)
        vm.submit(edit("online", "x", 1, "note", 6, "online", base_event=proof), destination=dest)
        page = vm.recover()
        assert len(page["results"]) == 100 and page["next_row"] is not None
        assert page["results"]["first"]["status"] == "conflict"
        receipt = page["results"]["star"]["receipt"]
        assert receipt["rev"] == last["base_rev"] and receipt["previous_rev"] == 2
        before = vm.read("state")
        assert before["pending"]["total"] == 1

    app = root / "omnikeep.pyz"
    previous = root / "rollback" / (old["sha256"] + ".pyz")
    for candidate, rollback in [(package, old["sha256"]), (previous, None)]:
        with pytest.raises(SystemExit, match="RC3 rollback blocked: dependent_queue"):
            installer.switch_package(root, candidate, rollback=rollback)
        assert app.read_bytes() == package.read_bytes() and not list(root.glob(".upgrade-*"))

    with open_vm(folder, cli.bound(folder)) as vm:
        assert vm.read("state") == before
        assert vm.recover(after_row=page["next_row"]) == {
            "results": {"last": {"status": "conflict", "conflict_base": 1, "conflict_rev": 2}},
            "next_row": None,
        }
        detail = vm.read("detail", id="x")
        assert detail["note"] == "online" and detail["starred"] and detail["rev_seq"] == 3
        failure = vm.failures_page()["items"][-1]
        assert failure["original"] == last and failure["authority"]["value"] == "online"
        assert not vm.resume() and vm.pending()["total"] == 0
        vm.enqueue(edit("other", "y", 0, "save", 7, {"note": "independent"}), destination=dest)
    assert installer.switch_package(root, package, rollback=old["sha256"])["changed"]


@pytest.mark.parametrize("releases", ["0.1.0-rc.2", "0.1.0-rc.3"], indirect=True)
@pytest.mark.parametrize(
    "reason", ["inactive_signal", "before_exposure", "not_planned", "target_required_or_unexpected"]
)
def test_rollback_preserves_terminal_feedback(releases, tmp_path, reason):
    root, package, old = releases
    folder = tmp_path / ".omnikeep-vm"
    call(folder, "init")
    installer.switch_package(root, package, rollback=None)
    with open_vm(folder, cli.bound(folder)) as vm:
        vm.submit(edit("save", "x", 0, "save", 1, {"url": "https://example.org/1", "title": "Test"}))
        card = vm.deck("batch", now=2)["items"][0]
        vm.submit(on_card("view", card, "exposure", 4))
        action = {
            "inactive_signal": edit("feedback", "x", 1, "starred", 5, False, batch_id="batch", target="missing"),
            "before_exposure": edit("feedback", "x", 1, "like", 3, batch_id="batch"),
            "not_planned": edit("feedback", "x", 1, "like", 1, batch_id="batch"),
            "target_required_or_unexpected": edit("feedback", "x", 1, "starred", 5, False, batch_id="batch"),
        }[reason]
        assert vm.submit(action)["reflection"] == reason
    app = root / "omnikeep.pyz"
    before = app.read_bytes()
    with pytest.raises(SystemExit, match="terminal_feedback"):
        installer.switch_package(root, package, rollback=old["sha256"])
    assert app.read_bytes() == before and call(folder, "status")["unresolved_failures"] == 1
    call(folder, "ack-failure", "feedback", "--confirm")
    if reason == "inactive_signal":
        # RC2 and RC3 would requeue the dispatch even after explicit acknowledgement.
        with pytest.raises(SystemExit, match="terminal_feedback"):
            installer.switch_package(root, package, rollback=old["sha256"])
        assert app.read_bytes() == before and call(folder, "status")["unresolved_failures"] == 0
    else:
        assert installer.switch_package(root, package, rollback=old["sha256"])["changed"]


def test_correct_format_and_refill_big5_through_feed_alias(store, monkeypatch):
    scope = cli.bound(store)
    url = "https://journal.example/rss?lang=zh"
    moved = "https://feeds.journal.example/feed.xml?lang=zh"
    data = ('<?xml version="1.0" encoding="big5"?>' + xml("atom", (1,)).decode()).encode("cp950")
    calls = []

    def fetch(src, *_):
        calls.append(src.url)
        return Reply(301, {"Location": moved}) if src.url == url else Reply(200, {}, data)

    monkeypatch.setattr(db, "now", lambda: 1000)
    saved = call(store, "subscribe", "rss", url)
    assert cli.refill(store, scope, fetch)["attempts"][0]["status"] == "wrong_format"
    assert not call(store, "status")["sources"][0]["active"]
    assert cli.refill(store, scope, fetch)["attempts"] == []
    corrected = call(store, "subscribe", "atom", url)
    assert corrected["source_id"] == saved["source_id"] and corrected["active"]
    assert cli.refill(store, scope, fetch)["attempts"][0]["added"] == 1
    assert calls == [url, moved, url, moved]
    status = call(store, "status")
    assert status["candidates"] == 1 and status["library"] == 0


def test_correct_unpolled_subscription_keeps_id_and_refills_immediately(store, monkeypatch):
    scope = cli.bound(store)
    url = "https://journal.example/rss"
    moved = "https://feed.journal.example/atom.xml"
    at = 1000
    monkeypatch.setattr(db, "now", lambda: at)
    monkeypatch.setattr(cli.worker, "clock", lambda: at)
    first = call(store, "subscribe", "rss", url)
    fixed = call(store, "subscribe", "atom", url)
    assert first["source_id"] == fixed["source_id"] and fixed["kind"] == "atom"
    calls = []

    def refill(body):
        def fetch(src, *_):
            calls.append(src.url)
            if src.url == url:
                return Reply(301, {"Location": moved})
            return Reply(200, {"Content-Type": "application/atom+xml; charset=GBK"}, body)

        return cli.refill(store, scope, fetch)["attempts"]

    at -= 5
    (initial,) = refill(xml("atom").decode().encode("gbk"))
    assert initial["added"] == 2
    at = call(store, "status")["sources"][0]["due"]
    (failure,) = refill(b'<html xmlns="http://www.w3.org/1999/xhtml"><body>Maintenance</body></html>')
    assert failure["status"] == "wrong_format"
    status = call(store, "status")
    assert status["sources"][0]["active"] and status["candidates"] == 2
    at = status["sources"][0]["due"] - 1
    assert refill(b"") == []
    at += 1
    (recovered,) = refill(xml("atom", (1, 2, 3)).decode().encode("gbk"))
    assert recovered["added"] == 1 and recovered["edited"] == 0
    assert calls == [url, moved] * 3
    status = call(store, "status")
    assert status["candidates"] == 3 and status["library"] == 0


def test_cli_corrects_encoded_tag_feed_after_interrupted_first_poll(store, monkeypatch):
    scope = cli.bound(store)
    url = "https://journal.example/?feed=rss2&tag=%E6%8A%80%E8%A1%93"
    at = 1000
    monkeypatch.setattr(db, "now", lambda: at)
    monkeypatch.setattr(cli.worker, "clock", lambda: at)
    sid = call(store, "subscribe", "rss", url)["source_id"]
    failure = cli.refill(store, scope, lambda *_: Reply(503, {"Retry-After": "300"}))
    assert failure["attempts"][0]["status"] == "http_503"
    corrected = call(store, "subscribe", "atom", url)
    assert corrected["source_id"] == sid and corrected["due"] == at + 300_000
    assert cli.refill(store, scope, lambda *_: pytest.fail("early retry"))["attempts"] == []
    at = corrected["due"]
    call(store, "pause", sid)
    call(store, "resume", sid)
    assert call(store, "subscribe", "rss", url)["source_id"] == sid

    def fetch(src, *_):
        assert src.kind == "rss" and src.url == url
        return Reply(200, {}, xml("rss"))

    assert cli.refill(store, scope, fetch)["attempts"][0]["added"] == 2
    status = call(store, "status")
    assert len(status["sources"]) == 1 and status["candidates"] == 2 and status["library"] == 0


def test_cli_corrects_expired_poll_and_blocks_redirect_losing_tag(store, monkeypatch):
    scope = cli.bound(store)
    url = "https://journal.example/?feed=atom&tag=rust"
    at = 1000
    monkeypatch.setattr(db, "now", lambda: at)
    monkeypatch.setattr(cli.worker, "clock", lambda: at)
    sid = call(store, "subscribe", "rss", url)["source_id"]
    with open_vm(store, scope) as vm:
        job = cli.worker.claim(vm.feed, at, cli.worker.Limits())
        assert job
    at = job["lease"]
    corrected = call(store, "subscribe", "atom", url)
    assert corrected["source_id"] == sid and corrected["kind"] == "atom"
    requests = []

    def fetch(src, *_):
        requests.append(src.url)
        if src.url == url:
            return Reply(301, {"Location": "/atom.xml"})
        return Reply(200, {}, xml("atom"))

    (result,) = cli.refill(store, scope, fetch)["attempts"]
    assert requests == [url] and result["status"] == "redirect" and not result["added"]
    status = call(store, "status")
    assert status["candidates"] == status["library"] == 0

"""The socket directory and the Slack token file are private to the current user."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from dopflow_pm.config import PmConfig, SocketDirError, check_socket_dir
from dopflow_pm.notifier import PmNotifier
from dopflow_pm.setup_wizard import write_slack_env_file


def _private(path: Path) -> Path:
    path.mkdir(mode=0o700)
    path.chmod(0o700)
    return path


def test_private_dir_accepted(tmp_path: Path) -> None:
    check_socket_dir(_private(tmp_path / "ok"))


def test_symlink_refused(tmp_path: Path) -> None:
    real = _private(tmp_path / "real")
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(SocketDirError, match="symlink"):
        check_socket_dir(link)


@pytest.mark.parametrize("mode", [0o750, 0o705, 0o770])
def test_group_or_other_access_refused(tmp_path: Path, mode: int) -> None:
    d = _private(tmp_path / "open")
    d.chmod(mode)
    with pytest.raises(SocketDirError, match="group or others"):
        check_socket_dir(d)


def test_other_owner_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = _private(tmp_path / "foreign")
    monkeypatch.setattr(os, "getuid", lambda: os.stat(d).st_uid + 1)
    with pytest.raises(SocketDirError, match="belongs to uid"):
        check_socket_dir(d)


def test_default_socket_not_under_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("DOP_PM_SOCKET", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    sock = PmConfig().resolved_socket_path(tmp_path)
    assert sock.parent == tmp_path / ".dopflow-pm" / "run"


def test_notifier_does_not_send_to_unsafe_dir(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    d = _private(tmp_path / "s")
    d.chmod(0o755)
    sock = d / "x.sock"
    sock.touch()
    n = PmNotifier(socket_path=sock, inbox_path=tmp_path / "inbox.jsonl")
    assert n._send_socket(b"{}\n") is False
    assert n._send_socket(b"{}\n") is False
    err = capsys.readouterr().err
    assert "group or others" in err
    assert err.count("group or others") == 1


def test_slack_env_mode_600_and_atomic_replace(tmp_path: Path) -> None:
    path = tmp_path / "state" / "slack.env"
    write_slack_env_file(path, app_token="xapp-1", bot_token="xoxb-1")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    inode = path.stat().st_ino
    write_slack_env_file(path, app_token="xapp-2", bot_token="xoxb-2")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "xapp-2" in path.read_text()
    assert path.stat().st_ino != inode
    assert [p.name for p in path.parent.iterdir()] == ["slack.env"]


def test_slack_env_replaces_loose_existing_file(tmp_path: Path) -> None:
    path = tmp_path / "slack.env"
    path.write_text("old")
    path.chmod(0o644)
    write_slack_env_file(path, app_token="a", bot_token="b")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

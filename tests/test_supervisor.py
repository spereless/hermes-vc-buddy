from __future__ import annotations

import signal
from pathlib import Path

from discord_vc_hermes_bridge.supervisor import BridgeSupervisor, SupervisorResult


class FakePopen:
    def __init__(self, pid: int = 12345):
        self.pid = pid
        self.calls = []

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        return self


class FakeProcessTable:
    def __init__(self, live_pids: set[int] | None = None):
        self.live_pids = set(live_pids or set())
        self.signals: list[tuple[int, int]] = []

    def is_running(self, pid: int) -> bool:
        return pid in self.live_pids

    def send_signal(self, pid: int, sig: int) -> None:
        self.signals.append((pid, sig))
        self.live_pids.discard(pid)


def supervisor(tmp_path: Path, process_table: FakeProcessTable, popen=None) -> BridgeSupervisor:
    return BridgeSupervisor(
        project_dir=tmp_path,
        pid_file=tmp_path / "bridge.pid",
        log_file=tmp_path / "bridge.log",
        python_executable="python-test",
        process_table=process_table,
        popen=popen or FakePopen(),
    )


def test_start_launches_bridge_and_writes_pid_file(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "/foreign/python/site-packages")
    monkeypatch.setenv("PYTHONHOME", "/foreign/python")
    popen = FakePopen(pid=222)
    result = supervisor(tmp_path, FakeProcessTable(), popen=popen).start()

    assert result == SupervisorResult(ok=True, status="started", pid=222, message="Hermes VC Buddy started with pid 222")
    assert (tmp_path / "bridge.pid").read_text() == "222\n"
    command, kwargs = popen.calls[0]
    assert command == ["python-test", "-m", "discord_vc_hermes_bridge"]
    assert kwargs["cwd"] == tmp_path
    assert "PYTHONPATH" not in kwargs["env"]
    assert "PYTHONHOME" not in kwargs["env"]
    assert kwargs["env"]["PYTHONUNBUFFERED"] == "1"


def test_start_marks_absolute_virtualenv_for_child_process(tmp_path):
    popen = FakePopen(pid=223)
    python = tmp_path / ".venv" / "bin" / "python"
    bridge = BridgeSupervisor(
        project_dir=tmp_path,
        pid_file=tmp_path / "bridge.pid",
        log_file=tmp_path / "bridge.log",
        python_executable=str(python),
        process_table=FakeProcessTable(),
        popen=popen,
    )

    bridge.start()

    env = popen.calls[0][1]["env"]
    assert env["VIRTUAL_ENV"] == str(tmp_path / ".venv")
    assert env["PATH"].split(":", 1)[0] == str(tmp_path / ".venv" / "bin")


def test_start_is_idempotent_when_bridge_is_already_running(tmp_path):
    (tmp_path / "bridge.pid").write_text("333\n")

    result = supervisor(tmp_path, FakeProcessTable({333}), popen=FakePopen(pid=444)).start()

    assert result == SupervisorResult(ok=True, status="already_running", pid=333, message="Hermes VC Buddy already running with pid 333")


def test_start_replaces_stale_pid_file(tmp_path):
    popen = FakePopen(pid=555)
    (tmp_path / "bridge.pid").write_text("333\n")

    result = supervisor(tmp_path, FakeProcessTable(), popen=popen).start()

    assert result.status == "started"
    assert result.pid == 555
    assert (tmp_path / "bridge.pid").read_text() == "555\n"


def test_start_rotates_oversized_log(tmp_path):
    bridge = BridgeSupervisor(
        project_dir=tmp_path,
        pid_file=tmp_path / "bridge.pid",
        log_file=tmp_path / "bridge.log",
        python_executable="python-test",
        process_table=FakeProcessTable(),
        popen=FakePopen(pid=556),
        max_log_bytes=8,
        log_backups=2,
    )
    (tmp_path / "bridge.log").write_text("old log data")

    bridge.start()

    assert (tmp_path / "bridge.log.1").read_text() == "old log data"
    assert (tmp_path / "bridge.log").exists()


def test_stop_signals_running_bridge_and_removes_pid_file(tmp_path):
    table = FakeProcessTable({666})
    (tmp_path / "bridge.pid").write_text("666\n")

    result = supervisor(tmp_path, table).stop()

    assert result == SupervisorResult(ok=True, status="stopped", pid=666, message="Hermes VC Buddy stopped pid 666")
    assert table.signals == [(666, signal.SIGTERM)]
    assert not (tmp_path / "bridge.pid").exists()


def test_stop_cleans_stale_pid_file(tmp_path):
    (tmp_path / "bridge.pid").write_text("777\n")

    result = supervisor(tmp_path, FakeProcessTable()).stop()

    assert result == SupervisorResult(ok=True, status="not_running", pid=None, message="Hermes VC Buddy was not running")
    assert not (tmp_path / "bridge.pid").exists()


def test_status_reports_running_pid(tmp_path):
    (tmp_path / "bridge.pid").write_text("888\n")

    result = supervisor(tmp_path, FakeProcessTable({888})).status()

    assert result == SupervisorResult(ok=True, status="running", pid=888, message="Hermes VC Buddy running with pid 888")

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class SupervisorResult:
    ok: bool
    status: str
    pid: int | None
    message: str


class ProcessTable(Protocol):
    def is_running(self, pid: int) -> bool: ...
    def send_signal(self, pid: int, sig: int) -> None: ...


class OsProcessTable:
    def is_running(self, pid: int) -> bool:
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def send_signal(self, pid: int, sig: int) -> None:
        os.kill(pid, sig)


class BridgeSupervisor:
    def __init__(
        self,
        *,
        project_dir: Path,
        pid_file: Path,
        log_file: Path,
        python_executable: str,
        process_table: ProcessTable | None = None,
        popen=None,
        max_log_bytes: int = 5_000_000,
        log_backups: int = 3,
    ) -> None:
        self.project_dir = project_dir
        self.pid_file = pid_file
        self.log_file = log_file
        self.python_executable = python_executable
        self.process_table = process_table or OsProcessTable()
        self.popen = popen or subprocess.Popen
        self.max_log_bytes = max(1, int(max_log_bytes))
        self.log_backups = max(1, int(log_backups))

    @classmethod
    def default(cls) -> "BridgeSupervisor":
        project_dir = Path(__file__).resolve().parents[2]
        return cls(
            project_dir=project_dir,
            pid_file=project_dir / ".bridge.pid",
            log_file=project_dir / "bridge-live.log",
            python_executable=str(project_dir / ".venv" / "bin" / "python"),
        )

    def start(self) -> SupervisorResult:
        existing_pid = self._read_pid()
        if existing_pid and self.process_table.is_running(existing_pid):
            return SupervisorResult(
                ok=True,
                status="already_running",
                pid=existing_pid,
                message=f"Hermes VC Buddy already running with pid {existing_pid}",
            )
        if existing_pid:
            self._remove_pid_file()

        self.project_dir.mkdir(parents=True, exist_ok=True)
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        self._rotate_log_if_needed()
        log_handle = self.log_file.open("ab")
        child_env = dict(os.environ)
        # Hermes Desktop may export its own Python 3.11 paths. Never let those
        # contaminate this bridge's Python 3.12 virtual environment.
        child_env.pop("PYTHONPATH", None)
        child_env.pop("PYTHONHOME", None)
        child_env["PYTHONUNBUFFERED"] = "1"
        executable = Path(self.python_executable)
        if executable.parent.name == "bin":
            virtual_env = executable.parent.parent
            child_env["VIRTUAL_ENV"] = str(virtual_env)
            current_path = child_env.get("PATH", "")
            child_env["PATH"] = f"{executable.parent}{os.pathsep}{current_path}" if current_path else str(executable.parent)
        process = self.popen(
            [self.python_executable, "-m", "discord_vc_hermes_bridge"],
            cwd=self.project_dir,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            env=child_env,
        )
        self.pid_file.write_text(f"{process.pid}\n")
        return SupervisorResult(
            ok=True,
            status="started",
            pid=process.pid,
            message=f"Hermes VC Buddy started with pid {process.pid}",
        )

    def stop(self) -> SupervisorResult:
        pid = self._read_pid()
        if not pid:
            self._remove_pid_file()
            return SupervisorResult(ok=True, status="not_running", pid=None, message="Hermes VC Buddy was not running")
        if not self.process_table.is_running(pid):
            self._remove_pid_file()
            return SupervisorResult(ok=True, status="not_running", pid=None, message="Hermes VC Buddy was not running")

        self.process_table.send_signal(pid, signal.SIGTERM)
        self._remove_pid_file()
        return SupervisorResult(ok=True, status="stopped", pid=pid, message=f"Hermes VC Buddy stopped pid {pid}")

    def status(self) -> SupervisorResult:
        pid = self._read_pid()
        if pid and self.process_table.is_running(pid):
            return SupervisorResult(ok=True, status="running", pid=pid, message=f"Hermes VC Buddy running with pid {pid}")
        if pid:
            self._remove_pid_file()
        return SupervisorResult(ok=True, status="not_running", pid=None, message="Hermes VC Buddy is not running")

    def _read_pid(self) -> int | None:
        try:
            raw = self.pid_file.read_text().strip()
        except FileNotFoundError:
            return None
        if not raw:
            return None
        try:
            return int(raw)
        except ValueError:
            return None

    def _remove_pid_file(self) -> None:
        try:
            self.pid_file.unlink()
        except FileNotFoundError:
            pass

    def _rotate_log_if_needed(self) -> None:
        try:
            if self.log_file.stat().st_size < self.max_log_bytes:
                return
        except FileNotFoundError:
            return
        oldest = self.log_file.with_name(f"{self.log_file.name}.{self.log_backups}")
        oldest.unlink(missing_ok=True)
        for index in range(self.log_backups - 1, 0, -1):
            source = self.log_file.with_name(f"{self.log_file.name}.{index}")
            if source.exists():
                source.replace(self.log_file.with_name(f"{self.log_file.name}.{index + 1}"))
        self.log_file.replace(self.log_file.with_name(f"{self.log_file.name}.1"))


def run_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Control the Discord VC Hermes bridge background process")
    parser.add_argument("action", choices=["start", "stop", "end", "status"])
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of plain text")
    args = parser.parse_args(argv)

    supervisor = BridgeSupervisor.default()
    if args.action == "start":
        result = supervisor.start()
    elif args.action in {"stop", "end"}:
        result = supervisor.stop()
    else:
        result = supervisor.status()

    if args.json:
        print(json.dumps(asdict(result), sort_keys=True))
    else:
        print(result.message)
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(run_cli(sys.argv[1:]))

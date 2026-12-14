from __future__ import annotations

import errno
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

from kitt.daemon import process


def _transport_without_pid() -> MagicMock:
    transport = MagicMock()
    transport.read_pid.return_value = None
    return transport


class DaemonProcessBootstrapTests(unittest.TestCase):
    def test_spawn_cwd_prefers_upgrade_stable_workspace(self) -> None:
        with TemporaryDirectory() as temp:
            self.assertEqual(process._resolve_spawn_cwd(temp), Path(temp).resolve())

    def test_resolve_python_executable_rejects_stale_interpreter(self) -> None:
        with patch.object(process.sys, "executable", "/definitely/missing/kitt-python"):
            self.assertIsNone(process._resolve_python_executable())

    def test_start_daemon_detached_contains_popen_enoent_before_spawn(self) -> None:
        with TemporaryDirectory() as temp:
            transport = _transport_without_pid()
            missing = FileNotFoundError(errno.ENOENT, "No such file or directory")
            with (
                patch.object(process, "IPCTransport", return_value=transport),
                patch.object(process, "_resolve_python_executable", return_value=Path(sys.executable)),
                patch.object(process, "_resolve_spawn_cwd", return_value=Path(temp)),
                patch.object(process.subprocess, "Popen", side_effect=missing),
            ):
                result = process.start_daemon_detached(temp)

        self.assertEqual(result["status"], "error")
        self.assertIs(result["bootstrap_failed"], True)
        self.assertIs(result["spawned"], False)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["errno"], errno.ENOENT)
        self.assertIn("before process creation", result["error"])
        transport.cleanup.assert_not_called()

    def test_start_daemon_detached_replaces_authenticated_incompatible_daemon(self) -> None:
        with TemporaryDirectory() as temp:
            transport = MagicMock()
            transport.read_pid.side_effect = [1234, 4321]
            proc = MagicMock(pid=4321)
            proc.poll.return_value = None

            with (
                patch.object(process, "IPCTransport", return_value=transport),
                patch.object(process, "_pid_alive", side_effect=[True, False, False]),
                patch.object(
                    process,
                    "_probe_daemon",
                    new=AsyncMock(side_effect=[False, True]),
                ),
                patch.object(
                    process,
                    "_stop_daemon_via_ipc",
                    new=AsyncMock(return_value={"status": "ok"}),
                ) as stop,
                patch.object(
                    process,
                    "_resolve_python_executable",
                    return_value=Path(sys.executable),
                ),
                patch.object(process, "_resolve_spawn_cwd", return_value=Path(temp)),
                patch.object(process.subprocess, "Popen", return_value=proc),
            ):
                result = process.start_daemon_detached(temp)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["pid"], 4321)
        self.assertEqual(result["state"], "ready")
        stop.assert_awaited_once_with(temp)
        transport.cleanup.assert_called_once()

    def test_start_daemon_detached_marks_post_spawn_timeout_as_spawned(self) -> None:
        with TemporaryDirectory() as temp:
            transport = _transport_without_pid()
            proc = MagicMock(pid=4321)
            proc.poll.return_value = 1
            with (
                patch.object(process, "IPCTransport", return_value=transport),
                patch.object(process, "_resolve_python_executable", return_value=Path(sys.executable)),
                patch.object(process, "_resolve_spawn_cwd", return_value=Path(temp)),
                patch.object(process.subprocess, "Popen", return_value=proc),
                patch.object(process, "_probe_daemon", new=AsyncMock(return_value=False)),
                patch.object(process, "_pid_alive", return_value=False),
                patch.object(process, "_terminate_spawned"),
            ):
                result = process.start_daemon_detached(temp, timeout_seconds=0)

        self.assertEqual(result["status"], "error")
        self.assertIs(result["spawned"], True)
        self.assertEqual(result["state"], "failed")
        self.assertNotIn("bootstrap_failed", result)
        transport.cleanup.assert_called_once()

    def test_start_daemon_detached_uses_current_interpreter_and_platform_detach(self) -> None:
        with TemporaryDirectory() as temp:
            transport = _transport_without_pid()
            proc = MagicMock(pid=4321)
            proc.poll.return_value = None
            with (
                patch.object(process, "IPCTransport", return_value=transport),
                patch.object(process, "_resolve_python_executable", return_value=Path(sys.executable)),
                patch.object(process, "_resolve_spawn_cwd", return_value=Path(temp)),
                patch.object(process.subprocess, "Popen", return_value=proc) as popen,
                patch.object(process, "_probe_daemon", new=AsyncMock(return_value=True)),
            ):
                result = process.start_daemon_detached(temp)

        cmd = popen.call_args.args[0]
        kwargs = popen.call_args.kwargs
        self.assertEqual(cmd, [
            sys.executable, "-m", "kitt.interface.cli.main", "--root",
            str(Path(temp).resolve()), "daemon", "run",
        ])
        self.assertEqual(kwargs["cwd"], str(Path(temp)))
        if os.name == "nt":
            self.assertIn("creationflags", kwargs)
            self.assertNotIn("start_new_session", kwargs)
        else:
            self.assertIs(kwargs["start_new_session"], True)
        self.assertEqual(result["state"], "ready")

    def test_existing_initializing_daemon_is_not_restarted(self) -> None:
        with TemporaryDirectory() as temp:
            transport = MagicMock()
            transport.read_pid.return_value = 1234
            with (
                patch.object(process, "IPCTransport", return_value=transport),
                patch.object(process, "_pid_alive", return_value=True),
                patch.object(process, "_probe_daemon",
                             new=AsyncMock(side_effect=[False, False, True])),
                patch.object(process, "_probe_daemon_state",
                             new=AsyncMock(return_value="starting")),
                patch.object(process, "_stop_daemon_via_ipc",
                             new=AsyncMock()) as stop,
                patch.object(process.subprocess, "Popen") as popen,
                patch.object(process.time, "sleep"),
            ):
                result = process.start_daemon_detached(temp, timeout_seconds=2)

        self.assertEqual(result["state"], "ready")
        self.assertEqual(result["pid"], 1234)
        stop.assert_not_awaited()
        popen.assert_not_called()

    def test_status_marks_live_unreachable_daemon_degraded(self) -> None:
        with TemporaryDirectory() as temp:
            transport = MagicMock()
            transport.read_pid.return_value = 4321
            transport.read_endpoint_metadata.return_value = None
            transport.socket_path = Path(temp) / "daemon.sock"
            with (
                patch.object(process, "IPCTransport", return_value=transport),
                patch.object(process, "_pid_alive", return_value=True),
                patch.object(process, "_probe_daemon_state", new=AsyncMock(return_value=None)),
            ):
                status = process.get_daemon_status(temp)

        self.assertEqual(status["state"], "degraded")
        self.assertIs(status["running"], True)
        self.assertIs(status["ready"], False)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict

from kitt.daemon.client import DaemonClient
from kitt.daemon.server import DaemonServer
from kitt.daemon.transport import IPCTransport
from kitt.tools.process_runner import sanitized_subprocess_env


_LIFECYCLE_STATES = frozenset(
    {"starting", "ready", "degraded", "stopping", "stopped", "failed"}
)


async def _run_daemon_server(server: DaemonServer) -> None:
    await server.start()
    try:
        # ``stop`` is an authenticated daemon request that flips _running and
        # closes the listener. Do not use loop.run_forever(), otherwise the
        # process can survive after a successful remote stop.
        while server._running:
            await asyncio.sleep(0.1)
    finally:
        if server._running or server._server is not None:
            await server.stop()


def run_daemon_foreground(workspace: str) -> None:
    server = DaemonServer(workspace_root=workspace)
    try:
        asyncio.run(_run_daemon_server(server))
    except (KeyboardInterrupt, SystemExit):
        # asyncio.run() cancels pending tasks and the coroutine's finally block
        # closes the server/runtime.
        pass


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError):
        return False


def _terminate_spawned(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if os.name != "nt":
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=2)
            return
        except Exception:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                pass
    else:
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=sanitized_subprocess_env(),
                timeout=3,
                check=False,
            )
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass


async def _probe_daemon_state(workspace: str) -> str | None:
    client = DaemonClient(workspace_root=workspace)
    try:
        if not await client.connect(require_compatible=False):
            return None
        ping = await client.send_request("ping")
        state = str(ping.get("lifecycle_state") or "")
        return state if state in _LIFECYCLE_STATES else None
    finally:
        await client.close()


async def _probe_daemon(workspace: str) -> bool:
    return await _probe_daemon_state(workspace) == "ready"


async def _stop_daemon_via_ipc(workspace: str) -> Dict[str, Any]:
    client = DaemonClient(workspace_root=workspace)
    try:
        if not await client.connect(require_compatible=False):
            return {"status": "error", "error": "Daemon authentication failed"}
        try:
            response = await client.stop_daemon()
            return {"status": "ok", "response": response}
        except (asyncio.CancelledError, ConnectionError, EOFError, OSError):
            return {"status": "ok", "message": "Daemon stopped"}
    finally:
        await client.close()


def _bootstrap_error(message: str, *, errno_value: int | None = None) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "status": "error",
        "error": message,
        # This marker is intentionally narrow: no child process was created.
        # Callers may safely choose a local execution path without risking two
        # concurrent daemon authorities for the same workspace.
        "bootstrap_failed": True,
        "spawned": False,
        "state": "failed",
    }
    if errno_value is not None:
        result["errno"] = int(errno_value)
    return result


def _resolve_spawn_cwd(workspace: str) -> Path | None:
    """Return an existing directory suitable for starting the daemon."""
    candidates: list[Path] = []
    # Workspace survives atomic package/venv upgrades. Package directories may
    # be renamed into .staging and deleted while a detached daemon still runs.
    try:
        candidates.append(Path(workspace).expanduser().resolve())
    except OSError:
        pass
    try:
        candidates.append(Path(__file__).resolve().parents[2])
    except (OSError, IndexError):
        pass
    try:
        candidates.append(Path.cwd())
    except OSError:
        pass

    seen: set[str] = set()
    for candidate in candidates:
        key = os.path.normcase(os.path.abspath(str(candidate)))
        if key in seen:
            continue
        seen.add(key)
        try:
            if candidate.is_dir():
                return candidate
        except OSError:
            continue
    return None


def _resolve_python_executable() -> Path | None:
    """Return the running interpreter only when it still exists on disk.

    Starting a different Python discovered through PATH would cross the current
    environment boundary and may execute an interpreter without KITT installed,
    so a stale executable is reported as a bootstrap failure instead.
    """
    executable = str(getattr(sys, "executable", "") or "").strip()
    if not executable:
        return None
    path = Path(executable)
    try:
        if path.is_file():
            return path
    except OSError:
        pass
    return None


def start_daemon_detached(workspace: str, timeout_seconds: float = 45.0) -> Dict[str, Any]:
    transport = IPCTransport(workspace)
    existing_pid = transport.read_pid()
    if existing_pid and _pid_alive(existing_pid):
        try:
            if asyncio.run(_probe_daemon(workspace)):
                return {
                    "status": "ok",
                    "message": f"Daemon is already running (PID {existing_pid})",
                    "pid": existing_pid,
                    "state": "ready",
                }
        except Exception:
            pass

        # Do not stop an authenticated daemon that is still initializing MCP
        # plugins. Another frontend may request startup during that window.
        try:
            existing_state = asyncio.run(_probe_daemon_state(workspace))
        except Exception:
            existing_state = None
        if existing_state == "starting":
            deadline = time.monotonic() + max(1.0, float(timeout_seconds))
            while time.monotonic() < deadline and _pid_alive(existing_pid):
                try:
                    if asyncio.run(_probe_daemon(workspace)):
                        return {
                            "status": "ok", "pid": existing_pid,
                            "message": "Existing KITT daemon reached readiness",
                            "state": "ready",
                        }
                except Exception:
                    pass
                time.sleep(0.75)
            return {
                "status": "error", "pid": existing_pid,
                "error": "Existing KITT daemon is still starting; not replacing it",
                "state": "starting", "spawned": False,
            }

        # The PID is live but the compatible probe failed. This can be a daemon
        # from an older Agent release. Authenticate with the workspace token and
        # ask it to stop through IPC; never signal an unverified process.
        try:
            stopped = asyncio.run(_stop_daemon_via_ipc(workspace))
        except Exception:
            stopped = {"status": "error", "error": "Daemon authenticated stop failed"}
        if stopped.get("status") != "ok":
            return {
                "status": "error",
                "error": (
                    f"PID {existing_pid} is alive but KITT daemon authentication "
                    "failed; refusing to replace or signal it"
                ),
                "pid": existing_pid,
                "state": "degraded",
            }

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and _pid_alive(existing_pid):
            time.sleep(0.05)
        if _pid_alive(existing_pid):
            return {
                "status": "error",
                "error": (
                    f"Incompatible KITT daemon PID {existing_pid} accepted an "
                    "authenticated stop request but did not exit"
                ),
                "pid": existing_pid,
                "state": "degraded",
            }
        transport.cleanup()
    elif existing_pid:
        transport.cleanup()

    executable = _resolve_python_executable()
    if executable is None:
        return _bootstrap_error("KITT daemon bootstrap failed: current Python executable is unavailable")

    spawn_cwd = _resolve_spawn_cwd(workspace)
    if spawn_cwd is None:
        return _bootstrap_error("KITT daemon bootstrap failed: no valid working directory is available")

    try:
        root = str(Path(workspace).resolve())
    except OSError as exc:
        return _bootstrap_error(
            f"KITT daemon bootstrap failed while resolving workspace: {exc}",
            errno_value=getattr(exc, "errno", None),
        )

    # Global options precede the subcommand in argparse. The previous launcher
    # used unsupported ``daemon run --workspace`` and could never start.
    cmd = [
        str(executable),
        "-m",
        "kitt.interface.cli.main",
        "--root",
        root,
        "daemon",
        "run",
    ]
    kwargs: Dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        # Prefer the package root, but never pass a stale/deleted cwd to Popen.
        "cwd": str(spawn_cwd),
        "env": sanitized_subprocess_env(),
    }
    if os.name != "nt":
        kwargs["start_new_session"] = True
    else:
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
        )

    try:
        proc = subprocess.Popen(cmd, **kwargs)
    except OSError as exc:
        return _bootstrap_error(
            f"KITT daemon bootstrap failed before process creation: {exc}",
            errno_value=getattr(exc, "errno", None),
        )

    deadline = time.monotonic() + max(1.0, float(timeout_seconds))
    while time.monotonic() < deadline:
        try:
            if asyncio.run(_probe_daemon(workspace)):
                pid = transport.read_pid() or proc.pid
                return {
                    "status": "ok",
                    "message": f"Daemon started successfully in background (PID {pid})",
                    "pid": pid,
                    "state": "ready",
                }
        except Exception:
            pass
        if proc.poll() is not None:
            break
        # Initializing optional MCP plugins can exceed a few seconds. Probe
        # at bounded cadence instead of opening dozens of IPC clients/sec.
        time.sleep(0.75)

    _terminate_spawned(proc)
    if not _pid_alive(proc.pid):
        transport.cleanup()
    return {
        "status": "error",
        "error": f"Daemon failed to report readiness within {timeout_seconds}s",
        "pid": proc.pid,
        "spawned": True,
        "state": "failed",
    }


def stop_daemon(workspace: str) -> Dict[str, Any]:
    """Stop only through authenticated IPC; never signal a PID file blindly."""
    transport = IPCTransport(workspace)
    pid = transport.read_pid()
    try:
        result = asyncio.run(_stop_daemon_via_ipc(workspace))
        if result.get("status") == "ok":
            if pid:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and _pid_alive(pid):
                    time.sleep(0.05)
                if _pid_alive(pid):
                    return {
                        "status": "ok",
                        "message": "Daemon stop requested via authenticated IPC",
                        "pid": pid,
                        "state": "stopping",
                    }
            transport.cleanup()
            return {
                "status": "ok",
                "message": "Daemon stopped via authenticated IPC",
                "response": result.get("response"),
                "state": "stopped",
            }
    except Exception:
        pass

    pid = pid or transport.read_pid()
    if pid and _pid_alive(pid):
        return {
            "status": "error",
            "error": (
                f"Daemon PID {pid} is alive but authenticated IPC stop failed; "
                "refusing to signal an unverified process"
            ),
            "state": "degraded",
        }
    if pid:
        transport.cleanup()
        return {"status": "ok", "message": "Removed stale daemon state", "state": "stopped"}
    return {"status": "error", "error": "Daemon is not running", "state": "stopped"}


def get_daemon_status(workspace: str) -> Dict[str, Any]:
    transport = IPCTransport(workspace)
    pid = transport.read_pid()
    endpoint = transport.read_endpoint_metadata()
    pid_alive = bool(pid and _pid_alive(pid))
    try:
        state = asyncio.run(_probe_daemon_state(workspace))
    except Exception:
        state = None
    if state is None:
        if pid_alive:
            state = "degraded"
        elif pid or endpoint or transport.socket_path.exists():
            state = "failed"
        else:
            state = "stopped"
    return {
        "running": state not in {"stopped", "failed"},
        "ready": state == "ready",
        "state": state,
        "pid": pid,
        "pid_alive": pid_alive,
        "transport": endpoint.transport_type if endpoint else ("unix" if os.name != "nt" else "tcp"),
        "address": endpoint.address if endpoint else str(transport.socket_path),
        "port": endpoint.port if endpoint else None,
    }

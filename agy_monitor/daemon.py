"""Local Antigravity LanguageServer daemon discovery and RPC client."""

from __future__ import annotations

import ctypes
import glob
import json
import os
import ssl
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


@dataclass(frozen=True)
class DaemonHub:
    """Represents a live Antigravity LanguageServer daemon hub."""

    pid: int
    origin: str
    https_origin: str | None
    http_origin: str | None
    csrf_token: str
    file_path: str
    mtime_ms: float


def get_default_daemon_dir() -> Path:
    """Return the default Antigravity daemon directory (~/.gemini/antigravity/daemon)."""
    return Path.home() / ".gemini" / "antigravity" / "daemon"


def is_pid_alive(pid: int) -> bool:
    """Check whether a process ID is currently alive without spawning external commands."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if sys.platform == "win32":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            err = kernel32.GetLastError()
            # ERROR_ACCESS_DENIED (5) means process exists but is protected
            return err == 5
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return False
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _valid_port(val: Any) -> int | None:
    try:
        port = int(val)
    except (TypeError, ValueError):
        return None
    return port if 1 <= port <= 65535 else None


def discover_live_hubs(
    daemon_dir: str | Path | None = None,
    pid_alive_fn: Callable[[int], bool] | None = None,
) -> list[DaemonHub]:
    """Scan daemon/hub_*.json and return live hubs sorted newest-first."""
    root = Path(daemon_dir) if daemon_dir is not None else get_default_daemon_dir()
    if not root.is_dir():
        return []
    check_alive = pid_alive_fn or is_pid_alive
    hubs: list[DaemonHub] = []

    for entry in glob.glob(str(root / "hub_*.json")):
        try:
            st = os.stat(entry)
            with open(entry, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError):
            continue

        try:
            pid = int(raw.get("pid", 0))
        except (TypeError, ValueError):
            continue
        token = str(raw.get("csrfToken") or "").strip()
        if not token or not check_alive(pid):
            continue

        https_port = _valid_port(raw.get("httpsPort"))
        http_port = _valid_port(raw.get("httpPort"))
        https_origin = f"https://127.0.0.1:{https_port}" if https_port else None
        http_origin = f"http://127.0.0.1:{http_port}" if http_port else None
        primary_origin = https_origin or http_origin
        if not primary_origin:
            continue

        hubs.append(
            DaemonHub(
                pid=pid,
                origin=primary_origin,
                https_origin=https_origin,
                http_origin=http_origin,
                csrf_token=token,
                file_path=entry,
                mtime_ms=st.st_mtime * 1000.0,
            )
        )

    hubs.sort(key=lambda h: (h.mtime_ms, h.pid), reverse=True)
    return hubs


class RpcError(RuntimeError):
    """Raised when a LanguageServerService RPC call fails."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class LanguageServerClient:
    """Zero-dependency Connect/JSON RPC client for Antigravity LanguageServerService."""

    def __init__(self, hub: DaemonHub, timeout: float = 4.0) -> None:
        self.hub = hub
        self.timeout = timeout
        # Loopback LanguageServer uses a self-signed certificate on 127.0.0.1.
        self._ssl_ctx = ssl._create_unverified_context()

    def rpc(self, method: str, body: dict[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
        payload = json.dumps(body if body is not None else {}).encode("utf-8")
        origins = [o for o in (self.hub.https_origin, self.hub.http_origin) if o]
        last_err: Exception | None = None

        for origin in origins:
            url = f"{origin}/exa.language_server_pb.LanguageServerService/{method}"
            req = urllib.request.Request(
                url,
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "Connect-Protocol-Version": "1",
                    "x-codeium-csrf-token": self.hub.csrf_token,
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(
                    req,
                    context=self._ssl_ctx if origin.startswith("https:") else None,
                    timeout=timeout or self.timeout,
                ) as resp:
                    raw = resp.read().decode("utf-8")
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as err:
                text = ""
                try:
                    text = err.read().decode("utf-8", errors="replace")[:200]
                except Exception:
                    pass
                last_err = RpcError(f"HTTP {err.code}: {text}", status_code=err.code)
                if err.code in (401, 403):
                    raise last_err
            except Exception as err:
                last_err = RpcError(str(err))

        raise last_err or RpcError("No reachable origin for daemon hub")


def connect_active_hub(
    daemon_dir: str | Path | None = None,
    timeout: float = 2.5,
) -> LanguageServerClient | None:
    """Return a verified LanguageServerClient for the newest responsive daemon hub."""
    hubs = discover_live_hubs(daemon_dir=daemon_dir)
    for hub in hubs:
        client = LanguageServerClient(hub, timeout=timeout)
        try:
            client.rpc("GetAllCascadeTrajectories", {}, timeout=timeout)
            return client
        except Exception:
            continue
    return None

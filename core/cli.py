"""Top-level Tropelex orchestration CLI.

The Trobeook CLI remains available as ``tropelex tropebook ...``; this module
adds the commands that make a local install usable without remembering the
Python module invocation.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_URL = "http://localhost:8766"
LOG_PATH = Path("/tmp/tropelex-server.log")


def _python() -> str:
    """Prefer the project venv so the server sees its declared dependencies."""
    candidate = ROOT / ".venv" / "bin" / "python"
    if candidate.is_file():
        return str(candidate)
    return sys.executable


def _health(url: str = DEFAULT_URL, timeout: float = 2.0) -> dict | None:
    request = urllib.request.Request(
        f"{url.rstrip('/')}/api/health",
        headers={"X-Tropelex-Client": "cli"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode())
    except (OSError, urllib.error.URLError, json.JSONDecodeError):
        return None


def cmd_status(args: list[str]) -> int:
    health = _health()
    if not health:
        print(f"Tropelex: not running at {DEFAULT_URL}")
        return 1

    print(f"Tropelex: running at {DEFAULT_URL}")
    print(f"  status:  {health.get('status', 'unknown')}")
    print(f"  version: {health.get('version', 'unknown')}")
    return 0


def cmd_up(args: list[str]) -> int:
    if _health():
        print(f"Tropelex is already running at {DEFAULT_URL}")
        return 0

    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    log = LOG_PATH.open("ab")
    try:
        process = subprocess.Popen(
            [_python(), "-m", "core.tropebook.web.server"],
            cwd=ROOT,
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    finally:
        log.close()

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        health = _health()
        if health:
            print(f"Tropelex started at {DEFAULT_URL} (pid {process.pid})")
            print(f"  log: {LOG_PATH}")
            return 0
        if process.poll() is not None:
            break
        time.sleep(0.25)

    print("Tropelex failed to start.", file=sys.stderr)
    if LOG_PATH.exists():
        tail = LOG_PATH.read_text(errors="replace").splitlines()[-20:]
        if tail:
            print("\n".join(tail), file=sys.stderr)
    return 1


def _check(label: str, passed: bool, detail: str = "") -> bool:
    icon = "PASS" if passed else "FAIL"
    suffix = f" — {detail}" if detail else ""
    print(f"[{icon}] {label}{suffix}")
    return passed


def cmd_doctor(args: list[str]) -> int:
    checks: list[bool] = []

    checks.append(
        _check(
            "Python >= 3.10",
            sys.version_info >= (3, 10),
            f"{sys.version_info.major}.{sys.version_info.minor}",
        )
    )

    deps = subprocess.run(
        [_python(), "-c", "import fastapi, uvicorn, requests, httpx"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    checks.append(
        _check("Python dependencies", deps.returncode == 0, deps.stderr.strip()[:200])
    )

    health = _health()
    checks.append(
        _check(
            "Server health",
            health is not None,
            f"{DEFAULT_URL} version {health.get('version', '?')}" if health else DEFAULT_URL,
        )
    )

    hooks = subprocess.run(
        ["git", "config", "--get", "core.hooksPath"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    checks.append(
        _check(
            "Git hooks",
            hooks.returncode == 0 and hooks.stdout.strip() == ".githooks",
            hooks.stdout.strip() or "run tropelex hooks install",
        )
    )

    plugin = ROOT / ".opencode" / "plugins" / "tropelex" / "index.ts"
    checks.append(_check("OpenCode V2 plugin", plugin.is_file(), str(plugin)))

    mcp = ROOT / "mcp_server" / "run.sh"
    checks.append(_check("MCP server launcher", mcp.is_file(), str(mcp)))

    return 0 if all(checks) else 1


def cmd_hooks(args: list[str]) -> int:
    if args and args[0] != "install":
        print("usage: tropelex hooks install", file=sys.stderr)
        return 2

    result = subprocess.run(
        ["bash", str(ROOT / "scripts" / "install_hooks.sh")],
        cwd=ROOT,
        text=True,
        check=False,
    )
    return result.returncode


def cmd_tropebook(args: list[str]) -> int:
    from core.tropebook.cli import main as tropebook_main

    result = tropebook_main(args)
    return 0 if result is None else int(result)


def print_help() -> None:
    print(
        """Tropelex CLI

Commands:
  up                 Start the local server if it is not already running
  status             Show server health and version
  doctor             Check dependencies, server, hooks, plugin, and MCP launcher
  hooks install      Install the tracked .githooks into this repository
  tropebook <args>   Use the original Trobeook CLI (add/search/list/import/...)

Examples:
  tropelex up
  tropelex status
  tropelex doctor
  tropelex hooks install
  tropelex tropebook search "agent memory"
"""
    )


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("help", "--help", "-h"):
        print_help()
        return 0

    command, rest = args[0], args[1:]
    if command == "up":
        return cmd_up(rest)
    if command == "status":
        return cmd_status(rest)
    if command == "doctor":
        return cmd_doctor(rest)
    if command == "hooks":
        return cmd_hooks(rest)
    if command == "tropebook":
        return cmd_tropebook(rest)

    # Backward compatibility: the old console script delegated directly to
    # the Trobeook CLI, so existing invocations keep working.
    return cmd_tropebook(args)


if __name__ == "__main__":
    raise SystemExit(main())

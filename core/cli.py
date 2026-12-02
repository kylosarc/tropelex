"""Top-level Tropelex orchestration CLI.

The Trobeook CLI remains available as ``tropelex tropebook ...``; this module
adds the commands that make a local install usable without remembering the
Python module invocation.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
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


def _read_secret() -> str | None:
    secret = os.environ.get("TROPEL_EX_SECRET")
    if secret:
        return secret

    env_path = ROOT / ".env"
    if not env_path.is_file():
        return None

    for line in env_path.read_text(errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip() == "TROPEL_EX_SECRET":
            return value.strip().strip('"').strip("'")
    return None


def _api(method: str, path: str, body: dict | None = None) -> dict:
    """Call the local Tropelex API with the instance secret when available."""
    headers = {"X-Tropelex-Client": "cli"}
    secret = _read_secret()
    if secret:
        headers["Authorization"] = f"Bearer {secret}"
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"

    request = urllib.request.Request(
        f"{DEFAULT_URL}{path}",
        data=data,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode(errors="replace")
        try:
            detail = json.loads(raw).get("detail", raw)
        except json.JSONDecodeError:
            detail = raw
        raise RuntimeError(f"{exc.code}: {detail}") from exc
    except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Tropelex API unavailable: {exc}") from exc


def _resolve_project(override: str | None = None) -> str:
    if override:
        return override
    if os.environ.get("TROPELEX_PROJECT"):
        return os.environ["TROPELEX_PROJECT"]

    cwd = Path.cwd()
    candidate = cwd.name
    try:
        registered = _api(
            "POST",
            "/api/projects/register",
            {"repo_path": str(cwd.resolve()), "display_name": candidate},
        )
        key = registered.get("key")
        if isinstance(key, str) and key:
            return key
    except RuntimeError:
        pass

    try:
        projects = _api("GET", "/api/memory").get("projects", [])
    except RuntimeError:
        return candidate.lower()
    for project in projects:
        name = project.get("name", "")
        display = project.get("display_name", "")
        if name.lower() == candidate.lower() or display.lower() == candidate.lower():
            return name
    return candidate.lower()


def cmd_drafts(args: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="tropelex drafts")
    sub = parser.add_subparsers(dest="action", required=True)

    list_parser = sub.add_parser("list", help="List decision drafts")
    list_parser.add_argument("--project")
    list_parser.add_argument("--status", default="pending")
    list_parser.add_argument("--limit", type=int, default=20)

    promote = sub.add_parser("promote", help="Promote a draft to a decision")
    promote.add_argument("draft_id")
    promote.add_argument("--project")
    promote.add_argument("--category", required=True)
    promote.add_argument("--context")
    promote.add_argument("--agent", default="cli")

    dismiss = sub.add_parser("dismiss", help="Dismiss a draft")
    dismiss.add_argument("draft_id")
    dismiss.add_argument("--project")
    dismiss.add_argument("--agent", default="cli")

    parsed = parser.parse_args(args)
    project = _resolve_project(
        getattr(parsed, "project", None)
    )
    encoded = urllib.parse.quote(project, safe="")

    try:
        if parsed.action == "list":
            response = _api(
                "GET",
                f"/api/memory/{encoded}/decision-drafts?status={urllib.parse.quote(parsed.status)}",
            )
            drafts = response.get("drafts", [])[: parsed.limit]
            if not drafts:
                print(f"No {parsed.status} decision drafts for {project}.")
                return 0
            for draft in drafts:
                print(
                    f"[{draft.get('id', '?')}] "
                    f"({draft.get('confidence', '?')}/{draft.get('detected_type', '?')}) "
                    f"{draft.get('content', '')}"
                )
            print(f"\n{response.get('pending', 0)} pending draft(s) in {project}.")
            return 0

        if parsed.action == "promote":
            body = {
                "safety_category": parsed.category,
                "agent_name": parsed.agent,
            }
            if parsed.context:
                body["context"] = parsed.context
            response = _api(
                "POST",
                f"/api/memory/{encoded}/decision-drafts/{urllib.parse.quote(parsed.draft_id)}/promote",
                body,
            )
            decision = response.get("decision", {})
            print(f"✅ Promoted {parsed.draft_id} → decision {decision.get('id', '?')}")
            return 0

        if parsed.action == "dismiss":
            response = _api(
                "POST",
                f"/api/memory/{encoded}/decision-drafts/{urllib.parse.quote(parsed.draft_id)}/dismiss",
                {"agent_name": parsed.agent},
            )
            print(f"✅ Dismissed {response.get('draft', {}).get('id', parsed.draft_id)}")
            return 0
    except RuntimeError as exc:
        print(f"Tropelex drafts: {exc}", file=sys.stderr)
        return 1

    return 2


def cmd_events(args: list[str]) -> int:
    if args and args[0] == "dispatch":
        parser = argparse.ArgumentParser(prog="tropelex events dispatch")
        parser.add_argument("--max-attempts", type=int, default=3)
        parsed = parser.parse_args(args[1:])
        try:
            result = _api(
                "POST",
                f"/api/events/dispatch?max_attempts={max(1, min(parsed.max_attempts, 10))}",
            )
        except RuntimeError as exc:
            print(f"Tropelex events dispatch: {exc}", file=sys.stderr)
            return 1
        print(
            f"processed={result.get('processed', 0)} "
            f"failed={result.get('failed', 0)} "
            f"dead_lettered={result.get('dead_lettered', 0)}"
        )
        for error in result.get("errors", []):
            print(f"  {error}", file=sys.stderr)
        return 0

    parser = argparse.ArgumentParser(prog="tropelex events")
    parser.add_argument("--project")
    parser.add_argument("--type", dest="event_type")
    parser.add_argument("--limit", type=int, default=20)
    parsed = parser.parse_args(args)

    params = {"limit": max(1, min(parsed.limit, 500))}
    if parsed.project:
        params["project"] = parsed.project
    if parsed.event_type:
        params["type"] = parsed.event_type

    try:
        response = _api(
            "GET",
            "/api/events?" + urllib.parse.urlencode(params),
        )
    except RuntimeError as exc:
        print(f"Tropelex events: {exc}", file=sys.stderr)
        return 1

    events = response.get("events", [])
    if not events:
        print("No events recorded.")
        return 0

    for event in events:
        payload = json.dumps(event.get("payload", {}), sort_keys=True)
        if len(payload) > 180:
            payload = payload[:177] + "..."
        print(
            f"{event.get('timestamp', '')} "
            f"[{event.get('type', '?')}] "
            f"{event.get('project', '') or '-'} "
            f"{payload}"
        )
    return 0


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


def _service_unit() -> str:
    python = _python()
    return f"""[Unit]
Description=Tropelex local memory server
After=network.target

[Service]
Type=simple
WorkingDirectory={ROOT}
EnvironmentFile=-{ROOT / ".env"}
Environment=PYTHONUNBUFFERED=1
ExecStart={python} -m core.tropebook.web.server
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
"""


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["systemctl", "--user", *args],
        text=True,
        capture_output=True,
        check=False,
    )


def cmd_service(args: list[str]) -> int:
    action = args[0] if args else ""
    unit_path = Path.home() / ".config" / "systemd" / "user" / "tropelex.service"

    if action == "install":
        unit_path.parent.mkdir(parents=True, exist_ok=True)
        unit_path.write_text(_service_unit())
        print(f"Wrote {unit_path}")
        if not shutil.which("systemctl"):
            print("systemctl not found; enable the unit manually.")
            return 0
        reload_result = _systemctl("daemon-reload")
        if reload_result.returncode != 0:
            print(reload_result.stderr.strip(), file=sys.stderr)
            return reload_result.returncode
        enable_result = _systemctl("enable", "--now", "tropelex.service")
        if enable_result.returncode != 0:
            print(enable_result.stderr.strip(), file=sys.stderr)
            return enable_result.returncode
        print("Tropelex user service enabled.")
        return 0

    if action == "status":
        result = _systemctl("status", "tropelex.service", "--no-pager")
        print(result.stdout, end="")
        if result.stderr:
            print(result.stderr, end="", file=sys.stderr)
        return result.returncode

    if action == "uninstall":
        if shutil.which("systemctl"):
            _systemctl("disable", "--now", "tropelex.service")
        if unit_path.is_file():
            unit_path.unlink()
        if shutil.which("systemctl"):
            _systemctl("daemon-reload")
        print("Tropelex user service removed.")
        return 0

    print("usage: tropelex service <install|status|uninstall>", file=sys.stderr)
    return 2


def cmd_opencode(args: list[str]) -> int:
    if not args or args[0] != "install":
        print("usage: tropelex opencode install", file=sys.stderr)
        return 2

    source = ROOT / ".opencode" / "plugins" / "tropelex"
    if not source.is_dir():
        print(f"OpenCode plugin source not found: {source}", file=sys.stderr)
        return 1

    config_dir = Path.home() / ".config" / "opencode"
    plugins_dir = config_dir / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    destination = plugins_dir / "tropelex"
    shutil.copytree(source, destination, dirs_exist_ok=True)

    old_v1 = plugins_dir / "tropelex.js"
    if old_v1.is_file():
        backup_dir = (
            config_dir
            / "backups"
            / f"{datetime.now().strftime('%Y-%m-%d')}-tropelex-v2"
        )
        backup_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(old_v1, backup_dir / "tropelex.v1.js")
        old_v1.unlink()
        print(f"Backed up and removed V1 plugin: {backup_dir / 'tropelex.v1.js'}")

    config_path = config_dir / "opencode.json"
    if config_path.is_file():
        try:
            config = json.loads(config_path.read_text())
        except (OSError, json.JSONDecodeError):
            config = None
        if isinstance(config, dict):
            legacy = config.get("plugin")
            if isinstance(legacy, list) and "tropelex" in legacy:
                config["plugin"] = [item for item in legacy if item != "tropelex"]
                config_path.write_text(json.dumps(config, indent=2) + "\n")
                print("Removed 'tropelex' from the legacy plugin array.")

    print(f"Installed OpenCode V2 plugin: {destination}")
    print("Restart OpenCode so it reloads the plugin.")
    return 0


def cmd_init(args: list[str]) -> int:
    """One-command local setup: hooks, server, then a doctor check."""
    print("Initializing Tropelex...")

    git_check = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=Path.cwd(),
        text=True,
        capture_output=True,
        check=False,
    )
    if git_check.returncode == 0:
        print("\n[1/3] Installing git hooks")
        hooks_rc = cmd_hooks(["install"])
    else:
        print("\n[1/3] Git hooks skipped (not a git repository)")
        hooks_rc = 0

    print("\n[2/3] Starting the local server")
    up_rc = cmd_up([])

    print("\n[3/3] Running doctor")
    doctor_rc = cmd_doctor([])

    print("\nNext steps:")
    print("  tropelex drafts list")
    print("  tropelex events")
    print("  Restart OpenCode so it loads the V2 plugin.")

    return 0 if hooks_rc == 0 and up_rc == 0 and doctor_rc == 0 else 1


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
  init               One-command setup: hooks, server, and doctor
  up                 Start the local server if it is not already running
  status             Show server health and version
  doctor             Check dependencies, server, hooks, plugin, and MCP launcher
  hooks install      Install the tracked .githooks into this repository
  service install    Install/start a systemd --user service
  service status     Show systemd service status
  service uninstall  Stop and remove the systemd service
  opencode install   Install the V2 plugin globally for all projects
  drafts list        List passively captured decision drafts
  drafts promote     Promote a draft through the normal safety-gated path
  drafts dismiss     Dismiss a draft
  events             Show the append-only automation event log
  events dispatch    Run pending event handlers once
  tropebook <args>   Use the original Trobeook CLI (add/search/list/import/...)

Examples:
  tropelex init
  tropelex up
  tropelex status
  tropelex doctor
  tropelex hooks install
  tropelex service install
  tropelex service status
  tropelex opencode install
  tropelex drafts list
  tropelex drafts promote ab12cd34ef56 --category general
  tropelex drafts dismiss ab12cd34ef56
  tropelex events --limit 20
  tropelex events dispatch
  tropelex tropebook search "agent memory"
"""
    )


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("help", "--help", "-h"):
        print_help()
        return 0

    command, rest = args[0], args[1:]
    if command == "init":
        return cmd_init(rest)
    if command == "up":
        return cmd_up(rest)
    if command == "status":
        return cmd_status(rest)
    if command == "doctor":
        return cmd_doctor(rest)
    if command == "hooks":
        return cmd_hooks(rest)
    if command == "service":
        return cmd_service(rest)
    if command == "opencode":
        return cmd_opencode(rest)
    if command == "drafts":
        return cmd_drafts(rest)
    if command == "events":
        return cmd_events(rest)
    if command == "tropebook":
        return cmd_tropebook(rest)

    # Backward compatibility: the old console script delegated directly to
    # the Trobeook CLI, so existing invocations keep working.
    return cmd_tropebook(args)


if __name__ == "__main__":
    raise SystemExit(main())

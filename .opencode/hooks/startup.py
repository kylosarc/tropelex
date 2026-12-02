#!/usr/bin/env python3
"""
OpenCode Startup Hook - Tropelex Integration
Automatically loads project context and injects it into the system prompt.
"""

import json
import os
import sys
from pathlib import Path

import httpx

_BASE_URL = "http://localhost:8766"
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _read_secret() -> str | None:
    secret = os.environ.get("TROPEL_EX_SECRET")
    if secret:
        return secret
    for env_path in (_REPO_ROOT / ".env", Path.cwd() / ".env"):
        try:
            for raw in env_path.read_text().splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                if key.strip() == "TROPEL_EX_SECRET":
                    return value.strip().strip('"').strip("'")
        except OSError:
            continue
    return None


def _headers() -> dict[str, str]:
    secret = _read_secret()
    headers = {"X-Tropelex-Client": "opencode-startup"}
    if secret:
        headers["X-Tropelex-Key"] = secret
    return headers


def _register_project() -> str:
    """Resolve this checkout to a stable project key; fall back to the name."""
    cwd = Path.cwd()
    fallback = cwd.name.lower()
    try:
        with httpx.Client(timeout=2.0) as client:
            response = client.post(
                f"{_BASE_URL}/api/projects/register",
                headers=_headers(),
                json={"repo_path": str(cwd.resolve()), "display_name": cwd.name},
            )
            if response.status_code == 200:
                key = response.json().get("key")
                if isinstance(key, str) and key:
                    return key
    except Exception as e:
        print(f"[Tropelex] Project registration failed: {e}", file=sys.stderr)
    return fallback


def get_project_name():
    """Resolve this checkout to a stable project key."""
    return _register_project()


def get_tropelex_context(project_name: str) -> str:
    """Fetch project context from Tropelex server."""
    try:
        with httpx.Client(timeout=2.0) as client:
            response = client.get(
                f"{_BASE_URL}/api/memory/{project_name}/context",
                headers=_headers(),
            )
            if response.status_code == 200:
                data = response.json()
                return data.get("context", "")
    except Exception as e:
        print(f"[Tropelex] Could not load context: {e}", file=sys.stderr)
    return ""


def ensure_project_exists(project_name: str):
    """Create project in Tropelex if it doesn't exist."""
    try:
        with httpx.Client(timeout=2.0) as client:
            # Try to get project
            response = client.get(
                f"{_BASE_URL}/api/memory/{project_name}", headers=_headers()
            )
            if response.status_code == 404:
                # Create it
                client.post(
                    f"{_BASE_URL}/api/memory",
                    headers=_headers(),
                    json={"project_name": project_name},
                )
                print(f"[Tropelex] Created project: {project_name}", file=sys.stderr)
    except Exception as e:
        print(f"[Tropelex] Project check failed: {e}", file=sys.stderr)


def main():
    """Main startup hook - injects Tropelex context."""
    project_name = get_project_name()

    # Ensure project exists
    ensure_project_exists(project_name)

    # Get context
    context = get_tropelex_context(project_name)

    if context:
        # Return context to be injected into system prompt
        print(f"\n# TROPELEX CONTEXT FOR: {project_name}\n", file=sys.stderr)
        print(context, file=sys.stderr)
        print("\n# END TROPELEX CONTEXT\n", file=sys.stderr)

        # Output for OpenCode to capture
        print(
            json.dumps(
                {
                    "action": "inject_context",
                    "project": project_name,
                    "context": context,
                }
            )
        )
    else:
        print(f"[Tropelex] No context available for {project_name}", file=sys.stderr)
        print(json.dumps({"action": "none", "project": project_name}))


if __name__ == "__main__":
    main()

# Tropelex OpenCode Plugin (V2)

This plugin injects the current project's Tropelex memory into OpenCode's
system context before each model request, and records a compact session
summary plus friction scan when the session goes idle.

## Why this replaces the old plugin

The previous `plugins/tropelex.js` used the OpenCode V1 API
(`beforePrompt`, `afterSession`, `onCommand`). Current OpenCode uses the V2
plugin API:

- `Plugin.define({ id, setup })`
- `ctx.session.hook("context", ...)`
- `ctx.event.subscribe(...)`

The old Python startup hook at `.opencode/hooks/startup.py` is also not
auto-run by OpenCode. This plugin is the supported automatic path.

## Load

OpenCode discovers this directory automatically because it lives under:

```text
.opencode/plugins/tropelex/
```

No `opencode.json` entry is required for a project-local plugin.

## Configuration

The plugin reads these environment variables:

| Variable | Default | Purpose |
|---|---|---|
| `TROPELEX_URL` | `http://localhost:8766` | Tropelex server URL |
| `TROPELEX_PROJECT` | working-directory basename | Project memory key |

When the globally installed copy sees a project-local plugin at
`.opencode/plugins/tropelex/index.ts`, it no-ops so context injection and
session capture are not registered twice. Outside that repository, the global
copy runs normally.

It also accepts plugin options when configured through `opencode.json`:

```jsonc
{
  "plugins": [
    {
      "package": "./.opencode/plugins/tropelex",
      "options": {
        "url": "http://localhost:8766",
        "project": "Tropelex",
        "contextTimeoutMs": 2000,
        "captureTimeoutMs": 10000,
        "cacheTtlMs": 30000
      }
    }
  ]
}
```

## Session capture

On `session.idle`, the plugin:

1. Reads the session's active context.
2. Builds a compact user/assistant summary (max 2,000 chars).
3. Posts it to `POST /api/memory/{project}/sessions/record`.
4. Posts the same text to `POST /api/memory/{project}/friction/scan`.

Session capture is idempotent per `sessionID` and skipped for child/subagent
sessions. Set `capture: false` in plugin options to disable it.

Mutating calls need the instance secret. The plugin reads `TROPEL_EX_SECRET`
from the environment first, then from `.env` in `TROPELEX_HOME` or the project
root. If it cannot find the secret, it warns once and skips capture rather
than failing the session.

## Failure behavior

Tropelex is optional infrastructure. If the server is unavailable, the plugin
returns no context and lets the prompt continue normally. It never blocks a
model call because memory could not be loaded. Session capture failures are
logged and swallowed.

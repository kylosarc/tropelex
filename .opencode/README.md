# Tropelex + OpenCode Integration

This directory contains hooks and commands that integrate Tropelex with OpenCode.

## How It Works

### OpenCode V2 plugin (`plugins/tropelex/`)
The supported automatic integration is `.opencode/plugins/tropelex/index.ts`.
It uses the current OpenCode V2 API (`Plugin.define`,
`ctx.session.hook("context", ...)`, `ctx.event.subscribe(...)`) to:

- inject project memory before model requests
- capture a compact session summary and friction scan on `session.idle`

The old `hooks/startup.py` is kept for reference only. OpenCode does not
auto-run a standalone Python file from `.opencode/hooks/`, so it is not part
of the automatic path.

The slash commands below remain available for explicit control, but context
loading no longer requires running `/tropelex-show-context` manually.

### Slash Commands

OpenCode auto-discovers any `.md` file in this directory as a slash command
named after the file: no config needed, nothing to register. The commands
actually present here:

#### `/tropelex-record-decision`
Record a decision in project memory.

```
/tropelex-record-decision Using PostgreSQL for database | Better JSON support
```

Format: `/tropelex-record-decision <decision> | <context (optional)>`

#### `/tropelex-end-session`
Summarize your work and trigger pattern learning.

```
/tropelex-end-session Built user auth with JWT, added password reset flow
```

This analyzes your summary and learns patterns like:
- UI work vs backend work
- Bug fixes vs new features
- Performance improvements
- Security updates

#### `/tropelex-show-context`
View current project context.

```
/tropelex-show-context
```

Shows all accumulated knowledge for this project.

## Setup

1. **Start Tropelex server**: 
   ```bash
   cd ~/tropelex-test
   uv run python -m core.tropebook.web.server
   ```

2. **Use OpenCode** in this directory - context loads automatically

3. **Record as you work**:
   - Make decision → `/record-decision <what you decided>`
   - End session → `/end-session <what you built>`
   - View context → `/tropelex-context`

## Project Association

The project name is automatically derived from your workspace folder name:
- Working in `~/tropelex-test` → project name is `tropelex-test`
- Working in `~/my-app` → project name is `my-app`

Each workspace gets its own isolated memory in Tropelex.

## Requirements

- Tropelex server running on `localhost:8766`
- `httpx` installed (`uv pip install httpx`)
- Python 3.8+

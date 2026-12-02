import { Plugin } from "@opencode/plugin"
import { basename, join } from "node:path"
import { existsSync, readFileSync } from "node:fs"
import { fileURLToPath } from "node:url"

type TropelexOptions = {
  url?: string
  project?: string
  contextTimeoutMs?: number
  captureTimeoutMs?: number
  cacheTtlMs?: number
  capture?: boolean
}

const DEFAULT_URL = "http://localhost:8766"
const DEFAULT_TIMEOUT_MS = 2_000
const DEFAULT_CAPTURE_TIMEOUT_MS = 10_000
const DEFAULT_CACHE_TTL_MS = 30_000
const MAX_SUMMARY_CHARS = 2_000

function resolveUrl(options: TropelexOptions): string {
  return (options.url || process.env.TROPELEX_URL || DEFAULT_URL).replace(/\/+$/, "")
}

function resolveProjectRoot(ctx: any): string {
  return (
    ctx.location?.project?.canonical ||
    ctx.location?.directory ||
    process.cwd()
  )
}

function resolveProject(ctx: any, options: TropelexOptions): string {
  if (options.project) return options.project
  if (process.env.TROPELEX_PROJECT) return process.env.TROPELEX_PROJECT
  return basename(resolveProjectRoot(ctx)) || "default"
}

function readEnvSecret(projectRoot: string): string | undefined {
  if (process.env.TROPEL_EX_SECRET) return process.env.TROPEL_EX_SECRET

  const candidates = [process.env.TROPELEX_HOME, projectRoot].filter(
    (value): value is string => Boolean(value),
  )

  for (const directory of candidates) {
    try {
      const text = readFileSync(join(directory, ".env"), "utf8")
      for (const rawLine of text.split(/\r?\n/)) {
        const line = rawLine.trim()
        if (!line || line.startsWith("#") || !line.includes("=")) continue
        const [key, ...rest] = line.split("=")
        if (key.trim() !== "TROPEL_EX_SECRET") continue
        return rest.join("=").trim().replace(/^['"]|['"]$/g, "")
      }
    } catch {
      // No .env here; try the next candidate.
    }
  }

  return undefined
}

async function fetchProjectContext(
  url: string,
  project: string,
  timeoutMs: number,
): Promise<string | null> {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)

  try {
    const response = await fetch(
      `${url}/api/memory/${encodeURIComponent(project)}/context?include_deps=true`,
      {
        headers: { "X-Tropelex-Client": "opencode" },
        signal: controller.signal,
      },
    )

    if (!response.ok) return null

    const data = await response.json()
    return typeof data?.context === "string" && data.context.trim()
      ? data.context
      : null
  } catch {
    // Tropelex is optional infrastructure. Never block a prompt because the
    // local daemon is down, starting, or temporarily unreachable.
    return null
  } finally {
    clearTimeout(timer)
  }
}

async function registerProject(
  url: string,
  projectRoot: string,
  displayName: string,
  secret: string,
  timeoutMs: number,
): Promise<string | null> {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)

  try {
    const response = await fetch(`${url}/api/projects/register`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Tropelex-Client": "opencode",
        Authorization: `Bearer ${secret}`,
      },
      body: JSON.stringify({ repo_path: projectRoot, display_name: displayName }),
      signal: controller.signal,
    })
    if (!response.ok) return null
    const data = await response.json()
    return typeof data?.key === "string" && data.key ? data.key : null
  } catch {
    return null
  } finally {
    clearTimeout(timer)
  }
}

async function postJson(
  url: string,
  path: string,
  body: unknown,
  secret: string,
  timeoutMs: number,
): Promise<boolean> {  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)

  try {
    const response = await fetch(`${url}${path}`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Tropelex-Client": "opencode",
        Authorization: `Bearer ${secret}`,
      },
      body: JSON.stringify(body),
      signal: controller.signal,
    })

    if (!response.ok) {
      console.warn(`[tropelex] ${path} returned ${response.status}`)
      return false
    }
    return true
  } catch (error) {
    console.warn(`[tropelex] ${path} failed: ${String(error)}`)
    return false
  } finally {
    clearTimeout(timer)
  }
}

function collectText(value: unknown, out: string[], depth = 0): void {
  if (depth > 8 || value == null) return
  if (typeof value === "string") {
    out.push(value)
    return
  }
  if (Array.isArray(value)) {
    for (const item of value) collectText(item, out, depth + 1)
    return
  }
  if (typeof value !== "object") return

  const record = value as Record<string, unknown>
  // Prefer known content-bearing fields; do not stringify arbitrary metadata.
  for (const key of ["text", "content", "summary", "command", "output"]) {
    if (key in record) collectText(record[key], out, depth + 1)
  }
}

async function buildSessionSummary(ctx: any, sessionID: string): Promise<string> {
  const raw = await ctx.session.context({ sessionID })
  const messages: any[] = Array.isArray(raw) ? raw : (raw?.data ?? [])
  const lines: string[] = []

  for (const message of messages.slice(-40)) {
    const type = String(message?.type || message?.role || "message")
    if (type !== "user" && type !== "assistant") continue

    const parts: string[] = []
    collectText(message, parts)
    const text = parts.join(" ").replace(/\s+/g, " ").trim()
    if (!text) continue
    lines.push(`${type}: ${text.slice(0, 500)}`)
  }

  return lines.slice(-20).join("\n").slice(0, MAX_SUMMARY_CHARS)
}

function eventSessionID(event: any): string | null {
  return (
    event?.data?.sessionID ||
    event?.data?.session?.id ||
    event?.data?.info?.id ||
    event?.sessionID ||
    null
  )
}

export default Plugin.define({
  id: "tropelex",

  async setup(ctx) {
    const options = (ctx.options ?? {}) as TropelexOptions
    const url = resolveUrl(options)
    const projectRoot = resolveProjectRoot(ctx)
    let project = resolveProject(ctx, options)
    const timeoutMs = options.contextTimeoutMs ?? DEFAULT_TIMEOUT_MS
    const captureTimeoutMs = options.captureTimeoutMs ?? DEFAULT_CAPTURE_TIMEOUT_MS
    const cacheTtlMs = options.cacheTtlMs ?? DEFAULT_CACHE_TTL_MS
    const captureEnabled = options.capture !== false

    // Register the checkout path once and use the returned stable key. This
    // is what keeps two repos named "backend" from sharing a project, and
    // makes the repo directory's casing irrelevant.
    if (!options.project && !process.env.TROPELEX_PROJECT) {
      const secret = readEnvSecret(projectRoot)
      if (secret) {
        const registered = await registerProject(
          url,
          projectRoot,
          basename(projectRoot) || "default",
          secret,
          timeoutMs,
        )
        if (registered) project = registered
      }
    }

    // When the globally installed copy is active in this repository, the
    // project-local copy already owns context injection and session capture.
    // Avoid registering both and double-posting session events.
    const localPlugin = join(projectRoot, ".opencode/plugins/tropelex/index.ts")
    if (fileURLToPath(import.meta.url) !== localPlugin && existsSync(localPlugin)) {
      return () => {}
    }

    let cache: { text: string | null; fetchedAt: number } | null = null
    let warnedNoSecret = false

    const getContext = async (): Promise<string | null> => {
      const now = Date.now()
      if (cache && now - cache.fetchedAt < cacheTtlMs) {
        return cache.text
      }

      const text = await fetchProjectContext(url, project, timeoutMs)
      cache = { text, fetchedAt: now }
      return text
    }

    // The context hook runs immediately before each model dispatch. Injecting
    // here means the user does not need to run /tropelex-show-context first.
    await ctx.session.hook("context", async (event) => {
      try {
        const context = await getContext()
        if (!context) return

        event.system.push({
          type: "text",
          text: `# TROPELEX CONTEXT FOR: ${project}\n\n${context}\n\n# END TROPELEX CONTEXT`,
        })
      } catch {
        // Never let a memory-system failure break the model call.
      }
    })

    if (!captureEnabled) {
      return () => {
        cache = null
      }
    }

    const captured = new Set<string>()
    const controller = new AbortController()

    const captureSession = async (sessionID: string) => {
      try {
        const summary = await buildSessionSummary(ctx, sessionID)
        if (!summary) return

        const secret = readEnvSecret(projectRoot)
        if (!secret) {
          if (!warnedNoSecret) {
            console.warn(
              "[tropelex] TROPEL_EX_SECRET not found; session capture disabled",
            )
            warnedNoSecret = true
          }
          return
        }

        const encoded = encodeURIComponent(project)
        await postJson(
          url,
          `/api/memory/${encoded}/sessions/record`,
          {
            summary,
            session_type: "opencode",
            agent_name: "opencode",
          },
          secret,
          captureTimeoutMs,
        )
        await postJson(
          url,
          `/api/memory/${encoded}/friction/scan`,
          { transcript: summary, agent_name: "opencode" },
          secret,
          captureTimeoutMs,
        )
      } catch (error) {
        console.warn(`[tropelex] session capture failed: ${String(error)}`)
      }
    }

    void (async () => {
      for await (const event of ctx.event.subscribe({
        types: ["session.idle"],
        signal: controller.signal,
      })) {
        const data = (event as any)?.data ?? {}
        if (data.parentID) continue // child/subagent session

        const sessionID = eventSessionID(event)
        if (!sessionID || captured.has(sessionID)) continue
        captured.add(sessionID)

        if (captured.size > 500) captured.clear()
        void captureSession(sessionID)
      }
    })()

    return () => {
      controller.abort()
      cache = null
    }
  },
})

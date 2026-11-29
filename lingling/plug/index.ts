/**
 * OpenCode wall plugin.
 *
 * Watches for free-tier limits, writes a switch record for the Python
 * watcher, and asks OpenCode to retry on the fresh address.
 */

import { writeFile } from "node:fs/promises"
import { Plugin } from "@opencode/plugin"
import { looksLimited, note, parseList } from "./shared"

const signal = process.env.LINGLING_SWITCH_FILE
const limit = process.env.LINGLING_FREE_LIMIT || ""
const name = process.env.LINGLING_PLUGIN_WALL || "lingling.wall"
const retryDelay = Number(process.env.LINGLING_RETRY_DELAY_MS) || 3000
const markers = parseList(process.env.LINGLING_LIMIT_MARKERS)
const events = parseList(process.env.LINGLING_FAIL_EVENTS)
const TEXT_KEYS = ["message", "type"] as const

type Held = {
  sessionID: string
  messageID: string
  message: string
  retryAfterMs: number
}

/** Read the message and type strings from one error object. */
function fieldsOf(value: any): string[] {
  if (!value || typeof value !== "object") return []

  return TEXT_KEYS
    .map((key) => value[key])
    .filter((item): item is string => typeof item === "string" && Boolean(item))
}

/** Collect every string an error may carry its limit wording in. */
function textsOf(error: any): string[] {
  if (!error) return []
  if (typeof error !== "object") return [String(error)]

  return [...fieldsOf(error), ...fieldsOf((error as any).data)]
}

/** Decide whether an error is the free-tier wall. */
function isFreeLimit(error: any): boolean {
  if (!error) return false
  if (typeof error === "string") return looksLimited(error, markers)
  if (error.type === limit && limit) return true

  const texts = textsOf(error)

  // Some servers only expose the wording inside a nested payload.
  if (!texts.length) {
    try {
      texts.push(JSON.stringify(error))
    } catch (failure) {
      note("error text", failure)
    }
  }

  return looksLimited(texts.join("\n"), markers)
}

/** Find the inner error object in an event payload. */
function errorOf(data: any): any {
  if (!data || typeof data !== "object") return null
  if (data.error && typeof data.error === "object") return data.error
  if (data.data && typeof data.data === "object" && data.data.error) {
    return data.data.error
  }
  return null
}

/** Read a message id from the places OpenCode may put it. */
function messageIdOf(data: any, error: any): string {
  return String(
    data?.assistantMessageID ||
      data?.messageID ||
      error?.assistantMessageID ||
      "",
  )
}

/** Read the wall message from an error. */
function messageOf(error: any): string {
  return String(error?.message || error?.data?.message || error?.type || "")
}

/** Turn a limit event into the switch record, or null. */
function wall(data: any): Held | null {
  const error = errorOf(data)
  const sessionID = String(data?.sessionID || "")

  if (!sessionID || !isFreeLimit(error)) return null

  return {
    sessionID,
    messageID: messageIdOf(data, error),
    message: messageOf(error),
    retryAfterMs: Number(error?.retryAfterMs) || 0,
  }
}

export default Plugin.define({
  id: name,
  /** Register the retry hook and the event stream. */
  async setup(ctx) {
    const signaled = new Set<string>()
    const controller = new AbortController()

    /** Write one switch record for the Python watcher. */
    function send(found: Held, force = false): void {
      if (!signal) return

      if (found.messageID) {
        if (!force && signaled.has(found.messageID)) return
        signaled.add(found.messageID)
      }

      const item = {
        at: Date.now(),
        retryAfterMs: found.retryAfterMs,
        sessionID: found.sessionID,
        messageID: found.messageID,
        message: found.message,
      }

      writeFile(signal, JSON.stringify(item)).catch((failure) => {
        note("switch file", failure)
      })
    }

    /** Ask OpenCode to retry a walled prompt on a fresh lane. */
    function retry(event: any): void {
      if (!isFreeLimit(event?.error)) return

      const sessionID = String(event?.sessionID || "")
      if (!sessionID) return

      const error = event.error || {}
      send(
        {
          sessionID,
          messageID: String(
            error.assistantMessageID || event.assistantMessageID || "",
          ),
          message: messageOf(error),
          retryAfterMs: Number(error.retryAfterMs) || 0,
        },
        true,
      )

      // The delay lets the watcher move the proxy before the retry fires.
      event.decision = { retry: true, delay: retryDelay }
    }

    try {
      await ctx.session.hook("retry", (event: any) => {
        try {
          retry(event)
        } catch (failure) {
          note("retry hook", failure)
        }
      })
    } catch (failure) {
      // Older servers have no retry hook; the event stream still works.
      note("retry hook missing", failure)
    }

    /** Signal every matching event until the plugin stops. */
    async function listen(): Promise<void> {
      try {
        for await (const event of ctx.event.subscribe({
          types: events,
          signal: controller.signal,
        })) {
          const found = wall((event as any).data || {})
          if (found) send(found)
        }
      } catch (failure) {
        note("event stream", failure)
      }
    }

    if (!events.length) return () => controller.abort()

    void listen()

    return () => controller.abort()
  },
})

/**
 * OpenCode wall plugin.
 *
 * Watches for free-tier limits, writes a switch record for the Python
 * watcher, and asks OpenCode to retry on the fresh address.
 */

import { existsSync, readFileSync } from "node:fs"
import { appendFile } from "node:fs/promises"
import { Plugin } from "@opencode/plugin"
import { looksLimited, need, note, parseList } from "./shared"

const signal = process.env.LINGLING_SWITCH_FILE
const halt = process.env.LINGLING_HALT_FILE || ""
const limit = process.env.LINGLING_FREE_LIMIT || ""
const name = need("LINGLING_PLUGIN_WALL")
const retryDelay = Number(need("LINGLING_RETRY_DELAY_MS"))
const markers = parseList(process.env.LINGLING_LIMIT_MARKERS)
const events = parseList(process.env.LINGLING_FAIL_EVENTS)
const TEXT_KEYS = ["message", "type"] as const

type Held = {
  sessionID: string
  messageID: string
  message: string
  retryAfterMs: number
  retry: boolean
}

type Seen = {
  attempt: number
  at: number
}

// One provider answer can reach the hook more than once for the same
// attempt. Anything inside this window for the same attempt is that repeat.
const REPEAT_MS = 1000

// A retry we asked for comes back in seconds. A chat that goes quiet for
// longer and then refuses is starting a new step on the lane it now has.
const GRACE_MS = 15000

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
    retry: false,
  }
}

/** True when the same attempt is reported again inside the repeat window. */
function repeated(
  last: Seen | undefined,
  attempt: number,
  now: number,
): boolean {
  if (!last) return false

  return last.attempt === attempt && now - last.at < REPEAT_MS
}

/** True when the refusal is the retry we asked the provider for. */
function askedFor(
  last: Seen | undefined,
  attempt: number,
  now: number,
  retriedAt: number | undefined,
): boolean {
  if (!last) return false

  if (attempt > last.attempt) return true

  // A provider that answers slowly can outlast the attempt number, so a
  // refusal inside the grace window counts the same.
  return now - (retriedAt || 0) < GRACE_MS
}

/** Build the switch record for one refusal the retry hook saw. */
function recordOf(sessionID: string, event: any, again: boolean): Held {
  const error = event.error || {}

  return {
    sessionID,
    messageID: String(
      error.assistantMessageID || event.assistantMessageID || "",
    ),
    message: messageOf(error),
    retryAfterMs: Number(error.retryAfterMs) || 0,
    retry: again,
  }
}

export default Plugin.define({
  id: name,
  /** Register the retry hook and the event stream. */
  async setup(ctx) {
    const signaled = new Set<string>()
    const attempts = new Map<string, Seen>()
    const retried = new Map<string, number>()
    const controller = new AbortController()

    /** True when the watcher walled the account; every chat stays stopped. */
    function stopped(sessionID: string): boolean {
      if (!halt || !existsSync(halt)) return false

      try {
        const data = JSON.parse(readFileSync(halt, "utf8"))

        // A wall is the account being out, not one chat being unlucky: while
        // it holds, no session may send a retry at a lane that cannot answer.
        if (data?.all === true) return true

        if (!sessionID) return false

        const held = Array.isArray(data?.sessions) ? data.sessions : []
        return held.includes(sessionID)
      } catch (failure) {
        note("wall halt", failure)
        return false
      }
    }

    /** Write one switch record for the Python watcher. */
    function send(found: Held, force = false): void {
      if (!signal || stopped(found.sessionID)) return

      if (found.messageID) {
        if (!force && signaled.has(found.messageID)) return
        signaled.add(found.messageID)
      }

      const item = {
        at: Date.now(),
        retry: found.retry,
        retryAfterMs: found.retryAfterMs,
        sessionID: found.sessionID,
        messageID: found.messageID,
        message: found.message,
      }

      // One line per refusal: thirty agents refuse in the same second, and
      // a file that holds a single record loses every one but the last.
      appendFile(signal, JSON.stringify(item) + "\n").catch((failure) => {
        note("switch file", failure)
      })
    }

    /** Ask OpenCode to retry a walled prompt on a fresh lane. */
    function retry(event: any): void {
      if (!isFreeLimit(event?.error)) return

      const sessionID = String(event?.sessionID || "")
      if (!sessionID) return

      // Retrying a walled chat cannot clear its wall. The rescue opens a
      // new session, and this retry stays available to that one.
      if (stopped(sessionID)) {
        event.decision = { retry: false }
        return
      }

      const attempt = Number(event?.attempt) || 0
      const last = attempts.get(sessionID)
      const now = Date.now()

      // The same attempt can be reported twice; a new step starts counting
      // over. Only an attempt after a reported one used the fresh lane, so
      // only that one proves the fresh lane refused the retry.
      if (repeated(last, attempt, now)) {
        retried.set(sessionID, now)
        event.decision = { retry: true, delay: retryDelay }
        return
      }

      attempts.set(sessionID, { attempt, at: now })

      // The attempt number is the honest sign that this is the retry we
      // asked for. A provider that answers slowly can outlast it, so a
      // refusal inside the grace window counts the same: the lane keeps
      // refusing either way, and only a lane that is really dead refuses
      // twice in a row with no success between.
      const again = askedFor(last, attempt, now, retried.get(sessionID))
      retried.set(sessionID, now)

      send(recordOf(sessionID, event, again), true)

      // The delay lets the watcher move the proxy before the retry fires.
      event.decision = { retry: true, delay: retryDelay }
    }

    let hooked = false

    try {
      await ctx.session.hook("retry", (event: any) => {
        try {
          retry(event)
        } catch (failure) {
          note("retry hook", failure)
        }
      })
      hooked = true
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

    // The failure events report the end of an execution, which lands only
    // after the retries are spent: for one refusal they add a second record
    // that reaches the watcher once the lane has already moved. The hook is
    // called per attempt, so it is the only source used while it exists.
    if (hooked || !events.length) return () => controller.abort()

    void listen()

    return () => controller.abort()
  },
})

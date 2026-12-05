/**
 * OpenCode rescue plugin.
 *
 * When the free model stops a session, offers a fresh session with the
 * old context, then falls back to a structured summary.
 */

import {
  existsSync,
  readFileSync,
  renameSync,
  unlinkSync,
  writeFileSync,
} from "node:fs"
import { Plugin } from "@opencode/plugin/tui"
import { looksLimited, need, note, parseList } from "./shared"

type Ask = {
  sessionID: string
  size?: number
  error?: string
}

type Model = {
  providerID: string
  id: string
  variant?: string
}

type ToastVariant = "info" | "success" | "warning" | "error"

type Deps = {
  context: any
  name: string
  seen: Set<string>
  toast: (message: string, variant: ToastVariant) => void
}

const env = process.env
const MS = 1000
const file = env.LINGLING_RECOVER_FILE || ""
const name = need("LINGLING_NAME")
const poll = Number(env.LINGLING_RECOVER_POLL) * MS
const toastTime = Number(env.LINGLING_TOAST)
const waitTime = Number(env.LINGLING_RESCUE_WAIT) * MS
const summaryPoll = Number(env.LINGLING_RESCUE_POLL) * MS
const summaryCheck = Number(env.LINGLING_RESCUE_CHECK) * MS
const seenCap = Number(env.LINGLING_RESCUE_SEEN)
const tries = Number(env.LINGLING_RESCUE_TRIES)
const thousand = Number(env.LINGLING_TOKENS_K)
const claimed = env.LINGLING_CLAIMED_SUFFIX || ""
const freeSuffix = env.LINGLING_FREE_SUFFIX || ""
const rescueID = need("LINGLING_PLUGIN_RESCUE")
const markers = parseList(env.LINGLING_LIMIT_MARKERS)
const lift = env.LINGLING_LIFT_FILE || ""
const haltFile = env.LINGLING_HALT_FILE || ""

/** Release the watcher's wall so the rescued chat can rotate again. */
function liftWall(): void {
  if (!lift) return
  try {
    writeFileSync(lift, JSON.stringify({ at: Date.now() }))
  } catch (failure) {
    note("wall lift", failure)
  }

  // The wall stopped every chat, the new one included. Clearing the hold here
  // is what lets the rescued session send its first turn.
  if (!haltFile) return
  try {
    writeFileSync(haltFile, JSON.stringify({ sessions: [] }))
  } catch (failure) {
    note("wall halt lift", failure)
  }
}

const SUMMARY_TEMPLATE = `You MUST use this format for your response (you may omit sections that aren't applicable). Do not include the <template> tags in your response.
<template>
## Objective
- [one or two brief sentences describing what the user is trying to accomplish]

## Requirements
- [constraints, preferences, requirements, and scope boundaries stated by the user, or "(none)"]

## Decisions
- [decisions already made and why, or "(none)"]

## Work State
Break the objective into smaller goals and report which are completed, which are being worked on, and which are blocked.
### Completed
- [goals that have been completed; otherwise "(none)"]

### Active
- [goals currently being worked on; otherwise "(none)"]

### Blocked
- [anything blocking progress, and why; otherwise "(none)"]

## Next Move
1. [ordered list of next actions, or "(none)"]

## Relevant Files
List the files and directories, other than the current working directory, that another agent would need to open to continue this work. Include at most 15, most important first. Do not list every file that was read or changed. Include paths outside the current working directory when relevant. If none, write "(none)".
- \`[file or directory path]\`: [brief reason it matters]

## Important Context
- [facts the next agent cannot continue without and cannot easily find on its own; or "(none)"]
</template>`

const SUMMARY_RULES = `Rules:
- Keep each section concise. Use terse, single-line bullets, not prose paragraphs or nested lists.
- Prefer short references over detailed restatement. It is fine to leave out information the next agent can recover from the code or the files listed above.
- Preserve exact file paths, symbols, commands, error strings, URLs, and identifiers.
- Carry forward only user questions or requests that remain unanswered or require further action. Do not repeat ones that newer history has answered or resolved. Preserve exact wording when carrying one forward.
- Preserve consequential workflow state, including whether changes are uncommitted, committed, pushed, under review, or merged.
- Do not mention the summary process or that context was compacted.`

const SUMMARY_PROMPT = [
  "You MUST summarize the conversation above into a structured summary that will be given to another agent to resume the work.",
  "Summarize only what the user and the assistant said and did. Leave out instructions and setup the assistant was given rather than told by the user: repository conventions, instruction files such as AGENTS.md, and environment details like the session ID. The next agent receives current versions of all of these separately.",
  SUMMARY_TEMPLATE,
  SUMMARY_RULES,
  "Do not continue the task or call tools.",
  "Return only the structured summary in the requested format. Do not include a preamble, explanation, or other commentary.",
].join("\n\n")

const NUDGE =
  "The previous response did not fill in the required summary template. Do not call tools. Return the summary as text using the exact section headings from the template."

/** True when a filesystem error means the file is already gone. */
function isMissing(error: unknown): boolean {
  return (error as NodeJS.ErrnoException)?.code === "ENOENT"
}

/** Read one claimed rescue request, or null when it is invalid. */
function readAsk(held: string): Ask | null {
  try {
    const data = JSON.parse(readFileSync(held, "utf8"))
    if (!data || typeof data.sessionID !== "string" || !data.sessionID) {
      return null
    }
    return data
  } catch (error) {
    note("rescue request", error)
    return null
  }
}

/** Remove the claimed request file. */
function cleanup(held: string): void {
  try {
    unlinkSync(held)
  } catch (error) {
    if (!isMissing(error)) note("rescue cleanup", error)
  }
}

/** Take one pending rescue request, or null when there is none. */
function take(): Ask | null {
  if (!file || !claimed || !existsSync(file)) return null

  const held = file + claimed

  try {
    renameSync(file, held)
  } catch (error) {
    if (!isMissing(error)) note("rescue request", error)
    return null
  }

  try {
    return readAsk(held)
  } finally {
    cleanup(held)
  }
}

/** Read a session id from a create response. */
function idOf(value: any): string {
  return (
    value?.id || value?.session?.id || value?.data?.id || value?.info?.id || ""
  )
}

/** Read the parts of one message. */
function partsOf(item: any): any[] {
  if (Array.isArray(item)) return item
  if (Array.isArray(item?.content)) return item.content
  if (Array.isArray(item?.parts)) return item.parts
  if (Array.isArray(item?.data?.parts)) return item.data.parts
  if (Array.isArray(item?.info?.parts)) return item.info.parts
  return []
}

/** Render any value for the summary transcript. */
function show(value: any): string {
  if (value === undefined || value === null) return ""
  if (typeof value === "string") return value

  try {
    return JSON.stringify(value, null, 2)
  } catch (error) {
    note("message render", error)
    return String(value)
  }
}

/** Render a tool output value. */
function outputText(value: any): string {
  if (!Array.isArray(value)) return show(value)

  return value
    .map((item: any) => {
      if (item?.type === "text") return String(item.text || "")
      if (item?.type === "file") {
        return "[file] " + String(item.name || item.filename || item.mime || "")
      }
      return show(item)
    })
    .filter(Boolean)
    .join("\n")
}

/** Render the input and output of a tool part. */
function toolText(part: any): string {
  const state = part.state || {}
  const input = show(state.input)
  const output = outputText(state.content ?? state.output ?? state.error)
  const label = part.name || part.tool || "tool"
  const inputText = input ? "\ninput:\n" + input : ""
  const outputBody = output ? "\noutput:\n" + output : ""

  return "[tool] " + label + inputText + outputBody
}

const PART_RENDERERS: Record<string, (part: any) => string> = {
  text: (part) => String(part.text || ""),
  reasoning: () => "",
  tool: toolText,
  file: (part) => "[file] " + String(part.path || part.name || part.url || ""),
  patch: (part) => "[patch]\n" + String(part.text || part.patch || ""),
  subtask: (part) =>
    "[subtask] " + String(part.description || part.prompt || ""),
  "step-start": () => "",
  "step-finish": () => "",
  snapshot: () => "",
}

/** Render one message part as plain text. */
function partText(part: any): string {
  const render = PART_RENDERERS[String(part?.type || "")]
  if (render) return render(part)
  if (typeof part?.text === "string") return part.text
  return show(part)
}

/** Render every part of one message. */
function textOf(item: any): string {
  return partsOf(item).map(partText).filter(Boolean).join("\n").trim()
}

/** Render only the text parts of one message. */
function plainTextOf(item: any): string {
  const parts = partsOf(item).filter((part) => part?.type === "text")
  return parts.map((part) => String(part.text || "")).join("\n").trim()
}

/** Read the role of a message. */
function roleOf(info: any): string {
  return String(info?.role || info?.type || "")
}

/** Read an error message as plain text. */
function errorOf(value: any): string {
  const error = value?.error || value
  return String(error?.message || error?.data?.message || error?.name || "").trim()
}

/** True when a thrown value mentions the free limit. */
function isLimit(value: any): boolean {
  const text = errorOf(value) || String(value) || show(value)
  return looksLimited(text, markers)
}

/** Read the last assistant answer in a list. */
function answerText(items: any[]): string {
  for (let index = items.length - 1; index >= 0; index -= 1) {
    const item = items[index]
    const info = item?.info || item || {}

    if (roleOf(info) !== "assistant") continue

    const text = plainTextOf(item)
    if (text) return text
  }

  return ""
}

/** Read the last assistant failure in a list. */
function failureOf(items: any[]): string {
  for (let index = items.length - 1; index >= 0; index -= 1) {
    const info = items[index]?.info || items[index] || {}
    if (roleOf(info) !== "assistant") continue

    const error = info.error
    if (!error) return ""

    return errorOf(error) || "summary failed"
  }

  return ""
}

/** True when a message finished. */
function completedOf(item: any): boolean {
  const info = item?.info || item || {}
  return Boolean(info?.time?.completed || info?.finish)
}

/** Render the error attached to a message, if any. */
function errorTextOf(item: any): string {
  const info = item?.info || item || {}
  const error = info.error || info.retry?.error || item?.error
  return error ? "[error]\n" + errorOf(error) : ""
}

/** Render one transcript row, or an empty string. */
function transcriptRow(item: any): string {
  const info = item?.info || item || {}
  const role = roleOf(info) || "message"
  const text = textOf(item) || String(info.text || info.summary || "").trim()
  const body = [text, errorTextOf(item)].filter(Boolean).join("\n")

  if (!body) return ""
  return "### " + role + "\n" + body
}

/** Render the whole chat for the handoff prompt. */
function transcriptOf(items: any[]): string {
  return items.map(transcriptRow).filter(Boolean).join("\n\n")
}

/** Read a message list from a list or a wrapper object. */
function itemsOf(value: any): any[] {
  if (Array.isArray(value)) return value
  if (Array.isArray(value?.messages)) return value.messages
  return []
}

/** Read the chat messages, falling back to the local cache. */
async function messagesOf(context: any, sessionID: string): Promise<any[]> {
  const read = context.client?.session?.context

  if (typeof read === "function") {
    try {
      const result = await read({ sessionID })
      const items = itemsOf(result?.data ?? result)
      if (items.length) return items
    } catch (error) {
      note("session context", error)
    }
  }

  try {
    await context.data?.session?.message?.sync?.(sessionID)
  } catch (error) {
    note("message sync", error)
  }

  try {
    return context.data?.session?.message?.list?.(sessionID) || []
  } catch (error) {
    note("message list", error)
    return []
  }
}

/** Read the current location, if the host exposes one. */
function locationOf(context: any): any {
  if (context.location) return context.location

  try {
    return context.data.location.default()
  } catch (error) {
    note("location", error)
    return undefined
  }
}

/** Read a model's context limit. */
function limitOf(item: any): number {
  return Number(item?.limit?.context || item?.limit?.input || 0)
}

/** Read a model's advertised costs as a list. */
function costEntries(raw: any): any[] {
  if (Array.isArray(raw)) return raw
  return raw ? [raw] : []
}

/** True when one cost entry charges nothing in or out. */
function isZeroCost(entry: any): boolean {
  return Number(entry?.input || 0) === 0 && Number(entry?.output || 0) === 0
}

/** True when the model id carries the marker for free models. */
function hasFreeSuffix(id: string): boolean {
  return freeSuffix !== "" && id.endsWith(freeSuffix)
}

/** True when a model advertises at least one cost, all of them zero. */
function costsNothing(cost: any[]): boolean {
  return cost.length > 0 && cost.every(isZeroCost)
}

/** True when a model is free to use. */
function isFree(item: any): boolean {
  const id = String(item?.id || item?.modelID || "")
  const freeID = hasFreeSuffix(id)
  const freeCost = costsNothing(costEntries(item?.cost))

  return Boolean(id) && (freeID || freeCost)
}

/** Read a model's provider id. */
function providerOf(item: any): string {
  return String(item?.providerID || item?.provider?.id || "")
}

/** Build a model reference from an API object. */
function modelOf(item: any): Model {
  const model: Model = {
    providerID: providerOf(item),
    id: String(item?.id || item?.modelID || ""),
  }

  if (typeof item?.variant === "string" && item.variant) {
    model.variant = item.variant
  }

  return model
}

/** True when a model reference names both provider and model. */
function isCompleteModel(model: Model): boolean {
  return Boolean(model.providerID && model.id)
}

/** Read the model the user picked in the UI. */
function chosenModel(context: any): Model | undefined {
  const current = context.ui?.model?.current?.()
  if (!current) return undefined

  const model = modelOf(current)
  return isCompleteModel(model) ? model : undefined
}

/** Read the last assistant model in a list. */
function lastAssistantInfo(items: any[]): any {
  for (let index = items.length - 1; index >= 0; index -= 1) {
    const info = items[index]?.info || items[index] || {}
    if (roleOf(info) === "assistant") return info
  }
  return undefined
}

/** True when a value can be read as a record. */
function isRecord(value: any): boolean {
  return Boolean(value) && typeof value === "object"
}

/** Read the model record a message holds, or the message itself. */
function modelRecordOf(info: any): any {
  return isRecord(info.model) ? info.model : info
}

/** Merge a model record and its owning message into a model reference. */
function modelRefOf(held: any, info: any): Model {
  return modelOf({
    providerID: held.providerID || info.providerID,
    modelID: held.modelID || held.id || info.modelID,
    variant: held.variant || info.variant,
  })
}

/** Read the model used by the last assistant message. */
function lastModel(items: any[]): Model | undefined {
  const info = lastAssistantInfo(items)
  if (!info) return undefined

  const model = modelRefOf(modelRecordOf(info), info)
  return isCompleteModel(model) ? model : undefined
}

/** Pick the free model with the largest context. */
async function pickModel(context: any): Promise<Model | undefined> {
  const location = locationOf(context)
  const cache = context.data?.location?.model

  if (cache?.sync) {
    try {
      await cache.sync(location)
    } catch (error) {
      note("model sync", error)
    }
  }

  let models: any[] = []
  if (cache?.list) {
    try {
      models = cache.list(location) || []
    } catch (error) {
      note("model list", error)
    }
  }

  const free = models.filter(
    (item) =>
      item?.status !== "deprecated" && providerOf(item) && isFree(item),
  )
  free.sort((left, right) => limitOf(right) - limitOf(left))

  return free[0] ? modelOf(free[0]) : undefined
}

/** Create a new session and return its id. */
async function createSession(
  context: any,
  title: string,
  model?: Model,
): Promise<string> {
  const input: any = { title }
  const location = locationOf(context)

  if (location) input.location = location
  if (model) input.model = model

  const made = await context.client.session.create(input)
  const id = idOf(made)

  if (!id) throw new Error("new session failed")
  return id
}

/** Send one prompt to a session. */
async function promptSession(
  context: any,
  sessionID: string,
  text: string,
): Promise<any> {
  return context.client.session.prompt({ sessionID, text })
}

/** Wait without blocking the plugin host. */
function pause(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

/** Read the session status without failing a rescue. */
function statusOf(context: any, sessionID: string): string {
  try {
    return context.data?.session?.status?.(sessionID) || ""
  } catch (error) {
    note("session status", error)
    return ""
  }
}

/** Return the last completed summary, or fail on an assistant error. */
function finishedSummary(items: any[]): string {
  const failure = failureOf(items)
  if (failure) throw new Error(failure)

  const done = items.filter((item) => {
    const info = item?.info || item || {}
    return (
      roleOf(info) === "assistant" &&
      completedOf(item) &&
      Boolean(plainTextOf(item))
    )
  })

  return done.length ? plainTextOf(done[done.length - 1]) : ""
}

/** Loop state for a poll that waits for a session to settle. */
type Watch = {
  running: boolean
  checked: number
}

/** True when a session has been seen running and has now gone idle. */
function hasSettled(watch: Watch, status: string): boolean {
  if (status === "running") watch.running = true
  return watch.running && status === "idle"
}

/** Read a summary once the check interval has elapsed, else an empty string. */
async function dueSummary(
  context: any,
  sessionID: string,
  watch: Watch,
): Promise<string> {
  if (Date.now() - watch.checked < summaryCheck) return ""

  const text = finishedSummary(await messagesOf(context, sessionID))
  watch.checked = Date.now()
  return text
}

/** Poll a session until it settles, returning any summary seen on the way. */
async function pollSummary(
  context: any,
  sessionID: string,
  start: number,
): Promise<string> {
  const watch: Watch = { running: false, checked: start }

  while (Date.now() - start < waitTime) {
    const status = statusOf(context, sessionID)
    if (hasSettled(watch, status)) break

    const text = await dueSummary(context, sessionID, watch)
    if (text) return text

    await pause(summaryPoll)
  }

  return ""
}

/** Wait for a summary, then fall back to the last answer. */
async function waitForSummary(
  context: any,
  sessionID: string,
): Promise<string> {
  const summary = await pollSummary(context, sessionID, Date.now())
  if (summary) return summary

  await pause(summaryPoll)

  const list = await messagesOf(context, sessionID)
  const text = finishedSummary(list) || answerText(list)
  if (text) return text

  throw new Error("summary timed out")
}

/** Wait for an assistant failure during a handoff. */
async function waitForFailure(
  context: any,
  sessionID: string,
  ms: number,
): Promise<string> {
  const start = Date.now()

  while (Date.now() - start < ms) {
    const failure = failureOf(await messagesOf(context, sessionID))
    if (failure) return failure
    await pause(summaryPoll)
  }

  return ""
}

/** Stop the walled session before reading its chat. */
async function stopSession(context: any, sessionID: string): Promise<void> {
  const session = context.client?.session
  if (!session) return

  try {
    await session.interrupt({ sessionID })
    return
  } catch (error) {
    note("session interrupt", error)
  }

  try {
    await session.abort({ sessionID })
  } catch (error) {
    note("session abort", error)
  }
}

/** Remove a session that is no longer needed. */
async function removeSession(context: any, sessionID: string): Promise<void> {
  try {
    await context.client.session.remove({ sessionID })
  } catch (error) {
    note("session remove", error)
  }
}

/** Reject if a prompt outlives the configured wait. */
function withTimeout<T>(work: Promise<T>, ms: number): Promise<T> {
  let timer: ReturnType<typeof setTimeout>

  const limit = new Promise<T>((_, reject) => {
    timer = setTimeout(() => reject(new Error("summary timed out")), ms)
  })

  return Promise.race([work, limit]).finally(() => clearTimeout(timer))
}

/** True when the summary has the required first heading. */
function hasSummary(text: string): boolean {
  return /(^|\n)##\s+Objective\b/.test(text)
}

/** Add the triggering error to the summary when it is missing. */
function withError(summary: string, error: string): string {
  const text = String(error || "").replace(/\s+/g, " ").trim()
  if (!text || summary.includes(text)) return summary

  const line = "- Triggering error: " + text
  const heading = "## Important Context"
  const at = summary.indexOf(heading)

  if (at < 0) return summary.trimEnd() + "\n\n" + heading + "\n" + line

  const end = summary.indexOf("\n", at)
  if (end < 0) return summary + "\n" + line

  return summary.slice(0, end + 1) + line + "\n" + summary.slice(end + 1)
}

/** Build the summary prompt with the chat and the triggering error. */
function summaryPrompt(transcript: string, error: string): string {
  const body =
    error && !transcript.includes(error)
      ? transcript + "\n\n### error\n" + error
      : transcript

  return "Conversation:\n" + body + "\n\n" + SUMMARY_PROMPT
}

/** Build the full-context handoff prompt. */
function handoffPrompt(transcript: string): string {
  return (
    "Continue this conversation in this new session. " +
    "Do not summarize it or start over. Here is the current context:\n\n" +
    transcript +
    "\n\nContinue from the latest user request."
  )
}

/** Move the user into the new session. */
function navigate(context: any, sessionID: string): void {
  try {
    context.ui.router.navigate({ type: "session", sessionID })
  } catch (error) {
    note("session navigation", error)
  }
}

/** Create a session that the rescue flow already tracks. */
async function startSession(
  deps: Deps,
  title: string,
  model?: Model,
): Promise<{ context: any; sessionID: string }> {
  const context = deps.context
  const sessionID = await createSession(context, deps.name + " " + title, model)
  deps.seen.add(sessionID)
  return { context, sessionID }
}

/** Try the whole transcript in one new session. */
async function fullHandoff(
  deps: Deps,
  transcript: string,
  model?: Model,
): Promise<string> {
  const { context, sessionID } = await startSession(deps, "handoff", model)

  try {
    await withTimeout(
      promptSession(context, sessionID, handoffPrompt(transcript)),
      waitTime,
    )
    const failure = await waitForFailure(context, sessionID, summaryCheck)
    if (failure) throw new Error(failure)
    return sessionID
  } catch (error) {
    await removeSession(context, sessionID)
    throw error
  }
}

/** Ask for a summary once on a fresh session. */
async function oneSummary(
  deps: Deps,
  transcript: string,
  error: string,
  model: Model,
): Promise<string> {
  const { context, sessionID } = await startSession(deps, "summary", model)

  try {
    await withTimeout(
      promptSession(context, sessionID, summaryPrompt(transcript, error)),
      waitTime,
    )
    let summary = await waitForSummary(context, sessionID)

    if (!hasSummary(summary)) {
      await withTimeout(promptSession(context, sessionID, NUDGE), waitTime)
      summary = await waitForSummary(context, sessionID)
    }

    if (!summary) throw new Error("empty summary")
    if (!hasSummary(summary)) throw new Error("summary format")

    return withError(summary, error)
  } finally {
    await removeSession(context, sessionID)
  }
}

/** Summarize the chat, retrying on fresh addresses. */
async function summarize(
  deps: Deps,
  transcript: string,
  error: string,
): Promise<string> {
  const model = await pickModel(deps.context)
  if (!model) throw new Error("no free model")

  deps.toast("Summarizing with " + model.id + "...", "info")

  let used = 0

  while (true) {
    try {
      return await oneSummary(deps, transcript, error, model)
    } catch (failure) {
      if (!isLimit(failure) || used + 1 >= tries) throw failure
      used += 1
      deps.toast(
        "Summary lane hit the limit; trying a fresh address...",
        "info",
      )
      await pause(poll)
    }
  }
}

/** Move the summary into a new session, retrying on fresh addresses. */
async function summaryHandoff(
  deps: Deps,
  summary: string,
  model?: Model,
): Promise<string> {
  let used = 0

  while (true) {
    const { sessionID } = await startSession(deps, "handoff", model)

    try {
      await withTimeout(promptSession(context, sessionID, summary), waitTime)
      const failure = await waitForFailure(context, sessionID, summaryCheck)
      if (!failure) return sessionID
      throw new Error(failure)
    } catch (failure) {
      await removeSession(context, sessionID)
      if (!isLimit(failure) || used + 1 >= tries) throw failure
      used += 1
      deps.toast(
        "Handoff lane hit the limit; trying a fresh address...",
        "info",
      )
      await pause(poll)
    }
  }
}

/** Build the rescue question, naming the size when it is known. */
function rescueMessage(size: number): string {
  const human = size ? Math.round(size / thousand) + "k" : ""
  const at = human ? " at " + human + " tokens" : ""

  return (
    "The free model stopped this session" +
    at +
    ". Open a fresh session with the full context? " +
    "If that is rejected too, Lingling will summarize as a backup. " +
    "The old chat stays unchanged."
  )
}

/** Ask whether to open a fresh session with the full context. */
async function confirmRescue(deps: Deps, size: number): Promise<boolean> {
  return deps.context.ui.dialog.confirm({
    title: deps.name + " rescue",
    message: rescueMessage(size),
    label: { confirm: "Continue", cancel: "Not now" },
  })
}

/** Stop the walled chat and read both its messages and its transcript. */
async function rescueContext(
  context: any,
  ask: Ask,
): Promise<{ list: any[]; transcript: string }> {
  // Lift the wall first: the fresh chat starts on the lane that just refused
  // and must be allowed to move off it, or the rescue burns in place.
  liftWall()

  // Only stop the chat after the answer: declining must leave it running.
  await stopSession(context, ask.sessionID)

  const list = await messagesOf(context, ask.sessionID)
  const transcript = transcriptOf(list)
  if (!transcript) throw new Error("empty chat")

  return { list, transcript }
}

/** Try the full context handoff, reporting whether it landed. */
async function tryFullHandoff(
  deps: Deps,
  transcript: string,
  model?: Model,
): Promise<boolean> {
  try {
    const sessionID = await fullHandoff(deps, transcript, model)
    deps.toast("New session ready", "success")
    navigate(deps.context, sessionID)
    return true
  } catch (failure) {
    note("full context handoff", failure)
    deps.toast("Full context handoff failed; summarizing as a backup...", "info")
    return false
  }
}

/** Offer the rescue, then hand the chat to a fresh session. */
async function openHandoff(deps: Deps, ask: Ask): Promise<void> {
  const context = deps.context
  const userModel = chosenModel(context)
  if (!(await confirmRescue(deps, Number(ask.size) || 0))) return

  const { list, transcript } = await rescueContext(context, ask)
  const model = userModel || lastModel(list)
  const error = String(ask.error || "").trim()

  if (await tryFullHandoff(deps, transcript, model)) return

  const summary = await summarize(deps, transcript, error)
  const sessionID = await summaryHandoff(deps, summary, model)
  deps.toast("New session ready", "success")
  navigate(context, sessionID)
}

export default Plugin.define({
  id: rescueID,
  /** Watch for rescue requests and run them one at a time. */
  async setup(context) {
    const numbers = [poll, toastTime, waitTime, summaryPoll, summaryCheck]
    const counts = [seenCap, tries, thousand]
    const valid =
      numbers.every((value) => Number.isFinite(value)) &&
      counts.every((value) => Number.isFinite(value) && value > 0)

    if (!file || !claimed || !valid) {
      if (file && !valid) note("rescue settings", "missing or invalid")
      return () => {}
    }

    const [, update] = context.storage.store("go-upsell", {
      initial: { dontShow: false, lastSeenAt: 0 },
    })

    await update((draft) => {
      draft.dontShow = true
      draft.lastSeenAt = Date.now()
    })

    const seen = new Set<string>()
    let busy = false

    /** Show a toast without failing the rescue. */
    const toast = (message: string, variant: ToastVariant) => {
      try {
        context.ui.toast.show({
          title: name,
          message,
          variant,
          duration: toastTime,
        })
      } catch (error) {
        note("toast", error)
      }
    }

    const timer = setInterval(async () => {
      if (busy) return

      const ask = take()
      if (!ask || seen.has(ask.sessionID)) return

      if (seen.size > seenCap) seen.clear()
      seen.add(ask.sessionID)

      busy = true
      const deps: Deps = { context, name, seen, toast }

      try {
        await openHandoff(deps, ask)
      } catch (failure) {
        const text = failure instanceof Error ? failure.message : String(failure)
        toast("Rescue failed: " + text + ". Old chat is unchanged.", "error")
        seen.delete(ask.sessionID)
      } finally {
        busy = false
      }
    }, poll)

    return () => clearInterval(timer)
  },
})

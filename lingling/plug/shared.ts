/**
 * Helpers shared by the OpenCode wall and rescue plugins.
 *
 * Both plugins ship in the same folder, so a relative import keeps one
 * copy of the logging, list parsing, and limit wording logic.
 */

/** Report a failure that must not break the caller. */
export function note(where: string, error: unknown): void {
  const text = error instanceof Error ? error.message : String(error)
  console.error(`[lingling] ${where}: ${text}`)
}

/**
 * Read a setting the launcher always passes to the plugins.
 *
 * Every knob comes from lingling's defaults.env through the bridge
 * environment, so an empty one means OpenCode was not started by lingling.
 */
export function need(key: string): string {
  const value = process.env[key]

  if (!value) throw new Error(key + " is not set: start OpenCode through lingling")

  return value
}

/** Split a comma-separated setting and drop blanks. */
export function parseList(raw: string | undefined): string[] {
  return (raw || "")
    .split(",")
    .map((item) => item.trim())
    .filter(Boolean)
}

/** Match free-limit wording in one text blob. */
export function looksLimited(text: string, markers: string[]): boolean {
  const low = text.toLowerCase()
  if (!low) return false

  return markers.some((marker) => low.includes(marker.toLowerCase()))
}

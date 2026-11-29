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

  const marked = markers.some((marker) => low.includes(marker.toLowerCase()))
  if (marked) return true

  if (!low.includes("free")) return false

  return ["limit", "exceed", "usage"].some((word) => low.includes(word))
}

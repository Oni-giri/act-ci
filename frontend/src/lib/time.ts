// Times as the server sends them (UTC ISO strings, "2026-12-11T01:08:12.035612Z"), shown short.

/** "2026-12-11 01:08 UTC", or null when there's no time. */
export function formatUtc(iso: string | null | undefined): string | null {
  if (!iso) return null;
  return `${iso.slice(0, 16).replace("T", " ")} UTC`;
}

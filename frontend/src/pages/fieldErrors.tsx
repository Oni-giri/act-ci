// Every form checks what's typed itself (noValidate: never the browser's own pop-ups, which differ
// between browsers, can't be read the same way, and sit over the page). A problem shows under its
// field (FieldError below), linked to it with aria-describedby and aria-invalid, and the first
// field with one takes focus. Only pages use it, so it loads with them, not with the first load.

/** A field's problem, or null. */
export type FieldProblems<K extends string> = Partial<Record<K, string>>;

/** Only the fields that have a problem. */
export function onlyProblems<K extends string>(found: Record<K, string | null>): FieldProblems<K> {
  const out: FieldProblems<K> = {};
  for (const key of Object.keys(found) as K[]) {
    const problem = found[key];
    if (problem) out[key] = problem;
  }
  return out;
}

export function hasProblems(problems: FieldProblems<string>): boolean {
  return Object.keys(problems).length > 0;
}

/**
 * The problem with a whole number typed in a field, or null. `blank`: "required" (a problem),
 * "allowed" (the server's default) or "no-limit" (said in the message). `bad`: the browser couldn't
 * read what was typed in a number field (its value is then "", which would otherwise pass as blank).
 */
export function wholeNumberProblem(
  text: string,
  {
    label,
    min,
    max,
    blank,
    unit,
    bad = false,
  }: { label: string; min: number; max: number; blank: "required" | "allowed" | "no-limit"; unit?: string; bad?: boolean },
): string | null {
  const value = text.trim();
  const range = `${label} must be a whole number${unit ? ` of ${unit}` : ""} from ${min} to ${max}${blank === "no-limit" ? ", or blank for no limit" : ""}.`;
  if (bad) return range;
  if (value === "") return blank === "required" ? `Enter ${label.charAt(0).toLowerCase()}${label.slice(1)}.` : null;
  if (!/^[+-]?\d+$/.test(value)) return range;
  const number = Number(value);
  return number < min || number > max ? range : null;
}

/** True when the browser couldn't read what's typed in this number field (form.elements name). */
export function unreadableNumber(form: HTMLFormElement, name: string): boolean {
  const field = form.elements.namedItem(name);
  return field instanceof HTMLInputElement && field.validity.badInput;
}

/** Focuses the form's first field marked invalid, bringing it into view. */
export function focusFirstInvalid(form: HTMLFormElement | null): void {
  // Fields outside the form element (form="…", as in a table row) count too.
  const field =
    form?.querySelector<HTMLElement>('[aria-invalid="true"]') ??
    (form ? [...form.elements].find((el): el is HTMLElement => el.getAttribute("aria-invalid") === "true") : undefined);
  if (!field) return;
  field.focus({ preventScroll: true });
  field.scrollIntoView?.({ block: "center", behavior: "auto" });
}

/** The attributes that link a field to its problem (FieldError's id), if it has one. */
export function invalidProps(problem: string | null | undefined, errorId: string, describedBy?: string) {
  if (!problem) return describedBy ? { "aria-describedby": describedBy } : {};
  return {
    "aria-invalid": true as const,
    "aria-describedby": [errorId, describedBy].filter(Boolean).join(" "),
  };
}

/** A field's problem, under it. The field points to it (invalidProps), so a screen reader reads it with the field. */
export function FieldError({ id, problem }: { id: string; problem: string | null | undefined }) {
  if (!problem) return null;
  return (
    <span className="om-hint act-field-error" id={id}>
      {problem}
    </span>
  );
}

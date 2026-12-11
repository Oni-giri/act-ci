// A field's problem, under it (lib/fieldErrors.ts). The field points to it with aria-describedby,
// so a screen reader reads it when the field takes focus.

export function FieldError({ id, problem }: { id: string; problem: string | null | undefined }) {
  if (!problem) return null;
  return (
    <span className="om-hint act-field-error" id={id}>
      {problem}
    </span>
  );
}

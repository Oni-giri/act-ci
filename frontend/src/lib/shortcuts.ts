// Keyboard shortcuts never fire while typing (rule 5) or behind an open dialog.

/** True when keys typed here are text: a field, an editable element, or anything inside one. */
export function isTypingTarget(target: EventTarget | null): boolean {
  if (!(target instanceof Element)) return false;
  if (target.closest("input, textarea, select, [contenteditable=''], [contenteditable='true']")) {
    if (target instanceof HTMLInputElement) {
      // Buttons and boxes take no text.
      return !["button", "checkbox", "radio", "submit", "reset", "range", "color", "file", "image"].includes(target.type);
    }
    return true;
  }
  return false;
}

/** True while a modal dialog is open: its own keys come first. */
export function dialogOpen(doc: Document = document): boolean {
  return doc.querySelector('[aria-modal="true"]') !== null;
}

/** "/" with no modifier, outside any text field and dialog. */
export function isSearchSlash(event: KeyboardEvent): boolean {
  return (
    event.key === "/" &&
    !event.metaKey &&
    !event.ctrlKey &&
    !event.altKey &&
    !event.defaultPrevented &&
    !isTypingTarget(event.target) &&
    !dialogOpen()
  );
}

/** Cmd+K (Mac) or Ctrl+K: opens or closes search, even from a text field. */
export function isSearchChord(event: KeyboardEvent): boolean {
  return (event.metaKey || event.ctrlKey) && !event.altKey && !event.shiftKey && event.key.toLowerCase() === "k";
}

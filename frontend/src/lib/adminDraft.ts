// Form fields of the admin pages that edit a value the server has (ACT-49).
//
// A field shows the server's current value until the user edits it, so a refresh (another tab,
// another admin, the server's own page) updates every field nobody has touched, and a save sends
// only the edited fields (the API keeps the ones left out). Nothing is ever sent that the user
// didn't see, and a refresh never throws away what they typed.

import { useCallback, useState } from "react";

/** One edit, as sent: a confirmed save clears it only if nothing was typed since. */
export type Edit = object | null;

export interface Draft<T> {
  /** What the field shows: the user's edit, or else the server's value. */
  value: T;
  /** The user changed it since the last confirmed save. */
  dirty: boolean;
  set: (value: T) => void;
  /** The current edit; pass it to `settle` once the server has confirmed saving it. */
  edit: Edit;
  /** Follow the server's value again (its answer is in the cache by then), unless edited since. */
  settle: (sent: Edit) => void;
}

export function useDraft<T>(server: T): Draft<T> {
  const [edit, setEdit] = useState<{ value: T } | null>(null);
  const set = useCallback((value: T) => setEdit({ value }), []);
  const settle = useCallback((sent: Edit) => setEdit((now) => (now === sent ? null : now)), []);
  return { value: edit ? edit.value : server, dirty: edit !== null, set, edit, settle };
}

/**
 * A set of checkboxes (by ID) that each follow the server until ticked or unticked: a box the
 * user didn't touch shows, and saves, the server's current state.
 */
export interface DraftSet {
  has: (id: number) => boolean;
  dirty: boolean;
  set: (id: number, on: boolean) => void;
  /** Every ticked ID among `ids`, in order. */
  chosen: (ids: readonly number[]) => number[];
  edit: Edit;
  settle: (sent: Edit) => void;
}

const NONE: ReadonlyMap<number, boolean> = new Map();

export function useDraftSet(server: readonly number[]): DraftSet {
  const [edits, setEdits] = useState<ReadonlyMap<number, boolean>>(NONE);
  const saved = new Set(server);
  const has = (id: number) => edits.get(id) ?? saved.has(id);
  const set = useCallback(
    (id: number, on: boolean) =>
      setEdits((old) => {
        const next = new Map(old);
        next.set(id, on);
        return next;
      }),
    [],
  );
  const settle = useCallback((sent: Edit) => setEdits((now) => (now === sent ? NONE : now)), []);
  return { has, dirty: edits.size > 0, set, chosen: (ids) => ids.filter(has), edit: edits, settle };
}

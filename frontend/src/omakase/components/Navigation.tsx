import * as React from 'react';
import { cx } from '../cx';
import { StatusGlyph, type Status } from './Status';
import { useLinkComponent, type LinkComponent } from './Link';
import { FocusGuard, stopClick, useDialog, useScrimClose } from './useDialog';

export interface TabItem<K extends string> {
  key: K;
  label: React.ReactNode;
  count?: number;
  /** Status glyph before the label. */
  status?: Status;
  /** Any other icon before the label (for example an Icon… component); used instead of the status glyph. */
  icon?: React.ReactNode;
  /** Makes the tab a real link (Cmd/Ctrl-click and middle-click open a new tab). Usually every item has one, or none. */
  href?: string;
}
export interface StatusTabsProps<K extends string> {
  items: TabItem<K>[];
  /** The selected tab. With links, derive it from the URL. */
  value: K;
  /** Called when a tab without an href is chosen. */
  onChange?: (k: K) => void;
  label?: string;
  /** Link component for items with an href. Defaults to the one from OmakaseLinkProvider, else `<a>`. */
  linkComponent?: LinkComponent;
}
/**
 * The white filter strip on top of a list. Selected tab: bold with an ultramarine underline.
 * An item with an `href` is a link (the selected one has aria-current="page"); one without is a button that calls onChange
 * (the selected one has aria-current="true": one choice of several, not a toggle that a second press would undo).
 * The strip is a `nav` when it holds links, else a labelled group. It filters the list below, so it does not use the tab
 * roles, which need a tab panel, nor radio roles, which would take the arrow keys and all but one button out of the Tab order.
 */
export function StatusTabs<K extends string>({ items, value, onChange, label = 'Filter by status', linkComponent }: StatusTabsProps<K>) {
  const L = useLinkComponent(linkComponent);
  const links = items.some((it) => it.href != null);
  const strip = items.map((it) => {
    const on = it.key === value;
    const className = cx('om-stab', on && 'om-stab-on');
    const inner = <>{it.icon ?? (it.status && <StatusGlyph status={it.status} />)}{it.label}{it.count != null && <span className="om-stab-n">{it.count}</span>}</>;
    return it.href != null
      ? <L key={it.key} href={it.href} className={className} aria-current={on ? 'page' : undefined}>{inner}</L>
      : <button key={it.key} type="button" aria-current={on ? 'true' : undefined} className={className} onClick={() => onChange?.(it.key)}>{inner}</button>;
  });
  return links
    ? <nav className="om-tabs" aria-label={label}>{strip}</nav>
    : <div className="om-tabs" role="group" aria-label={label}>{strip}</div>;
}

/** Index to move to for an arrow, Home or End key in a row of `n` items, or null for other keys. Prevents the default scroll. */
function arrowTarget(e: React.KeyboardEvent, i: number, n: number): number | null {
  let j: number | null = null;
  if (e.key === 'ArrowRight' || e.key === 'ArrowDown') j = (i + 1) % n;
  else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') j = (i - 1 + n) % n;
  else if (e.key === 'Home') j = 0;
  else if (e.key === 'End') j = n - 1;
  if (j != null) e.preventDefault();
  return j;
}

/** Switch between 2 to 4 views of the same thing. Not for filtering lists. Arrow keys move the selection, like radio buttons. */
export function Segmented<K extends string>({ options, value, onChange, label }: { options: Array<{ key: K; label: React.ReactNode }>; value: K; onChange: (k: K) => void; label: string }) {
  const buttons = React.useRef<Array<HTMLButtonElement | null>>([]);
  const selected = options.some((o) => o.key === value) ? value : options[0]?.key;
  return (
    <div className="om-seg-wrap" role="radiogroup" aria-label={label}>
      {options.map((o, i) => (
        <button key={o.key} ref={(el) => { buttons.current[i] = el; }} type="button" role="radio" aria-checked={o.key === value} tabIndex={o.key === selected ? 0 : -1}
          className={cx('om-seg', o.key === value && 'om-seg-on')} onClick={() => onChange(o.key)}
          onKeyDown={(e) => { const j = arrowTarget(e, i, options.length); const next = j != null ? options[j] : undefined; if (j != null && next) { onChange(next.key); buttons.current[j]?.focus(); } }}>
          {o.label}
        </button>
      ))}
    </div>
  );
}

export interface PaletteItem { id: string; label: string; hint?: string; glyph?: React.ReactNode; run: () => void }
/**
 * ⌘K command palette: centered, anchored near the top. Up/down to move, Enter to run, Esc to close.
 * Focus stays in it while open and returns to where it was on close.
 */
export function CommandPalette({ open, onClose, groups, placeholder = 'Type a command or search…' }: { open: boolean; onClose: () => void; groups: Array<{ label: string; items: PaletteItem[] }>; placeholder?: string }) {
  const [q, setQ] = React.useState('');
  const [i, setI] = React.useState(0);
  const ref = React.useRef<HTMLDivElement>(null);
  const input = React.useRef<HTMLInputElement>(null);
  const id = React.useId();
  useDialog(open, onClose, ref, { initialFocus: input });
  const scrim = useScrimClose(onClose);
  const filtered = groups.map((g) => ({ ...g, items: g.items.filter((it) => it.label.toLowerCase().includes(q.toLowerCase())) })).filter((g) => g.items.length);
  const flat = filtered.flatMap((g) => g.items);
  const optionId = (n: number) => `${id}-o${n}`;
  React.useEffect(() => { setI(0); }, [q, open]);
  React.useEffect(() => { if (open) document.getElementById(optionId(i))?.scrollIntoView?.({ block: 'nearest' }); });
  if (!open) return null;
  const onKey = (e: React.KeyboardEvent) => {
    if (e.key === 'ArrowDown') { e.preventDefault(); setI((x) => Math.min(flat.length - 1, x + 1)); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); setI((x) => Math.max(0, x - 1)); }
    else if (e.key === 'Enter' && flat[i]) { e.preventDefault(); flat[i].run(); onClose(); }
  };
  let n = -1;
  return (
    <div className="om-overlay om-overlay-top" {...scrim}>
      <FocusGuard dialog={ref} at="start" />
      <div ref={ref} className="om-palette" role="dialog" aria-modal="true" aria-label="Command palette" tabIndex={-1} onKeyDown={onKey} onClick={stopClick}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '14px 16px', borderBottom: '1px solid var(--line-soft)' }}>
          <input ref={input} className="om-palette-in" placeholder={placeholder} value={q} onChange={(e) => setQ(e.target.value)} aria-label="Command"
            role="combobox" aria-expanded="true" aria-controls={`${id}-list`} aria-autocomplete="list" aria-activedescendant={flat[i] ? optionId(i) : undefined} />
          <kbd className="om-kbd">Esc</kbd>
        </div>
        <div style={{ padding: 8, maxHeight: 420, overflow: 'auto' }}>
          <div role="listbox" id={`${id}-list`} aria-label="Results">
            {filtered.map((g, gi) => (
              <div key={g.label} role="group" aria-labelledby={`${id}-g${gi}`}>
                <div id={`${id}-g${gi}`} className="om-palette-g">{g.label}</div>
                {g.items.map((it) => { n += 1; const idx = n; return (
                  <button key={it.id} id={optionId(idx)} type="button" role="option" tabIndex={-1} aria-selected={idx === i} className="om-palette-it" onMouseEnter={() => setI(idx)} onClick={() => { it.run(); onClose(); }}>
                    {it.glyph}<span style={{ flex: 1 }}>{it.label}</span>{it.hint && <span style={{ fontSize: 12, color: 'var(--ink-subtle)' }}>{it.hint}</span>}
                  </button>
                ); })}
              </div>
            ))}
          </div>
          {flat.length === 0 && <div style={{ padding: 16, color: 'var(--ink-muted)' }}>No matches.</div>}
        </div>
      </div>
      <FocusGuard dialog={ref} at="end" />
    </div>
  );
}

import * as React from 'react';
import { cx } from '../cx';
import { IconChevronDown } from '../icons';

/**
 * Label above, control, hint or error below. Pass the control as children with the same id: when it is a single element,
 * Field links the hint or error to it (aria-describedby) and marks it aria-invalid on error.
 */
export function Field({ id, label, hint, error, children }: { id: string; label: React.ReactNode; hint?: React.ReactNode; error?: React.ReactNode; children: React.ReactNode }) {
  const noteId = error ? `${id}-error` : hint ? `${id}-hint` : undefined;
  let control = children;
  if (noteId && React.isValidElement<{ 'aria-describedby'?: string; 'aria-invalid'?: React.AriaAttributes['aria-invalid'] }>(children)) {
    const p = children.props;
    control = React.cloneElement(children, {
      'aria-describedby': [p['aria-describedby'], noteId].filter(Boolean).join(' '),
      'aria-invalid': p['aria-invalid'] ?? (error ? true : undefined),
    });
  }
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
      <label htmlFor={id} className="om-label">{label}</label>
      {control}
      {error ? <span id={noteId} className="om-hint" style={{ color: 'var(--text-danger)' }} role="alert">{error}</span> : hint && <span id={noteId} className="om-hint">{hint}</span>}
    </div>
  );
}
export function Input({ className, ...p }: React.ComponentProps<'input'>) {
  return <input className={cx('om-fld', className)} {...p} />;
}
// Style properties that size or place the select: they go on the wrapper, which is the select's box (and so does display: none).
const WRAPPER_STYLE = new Set(['width', 'minWidth', 'maxWidth', 'flex', 'flexGrow', 'flexShrink', 'flexBasis', 'alignSelf', 'justifySelf', 'placeSelf',
  'gridColumn', 'gridColumnStart', 'gridColumnEnd', 'gridRow', 'gridRowStart', 'gridRowEnd', 'gridArea', 'order', 'verticalAlign', 'position', 'inset',
  'top', 'right', 'bottom', 'left', 'zIndex', 'margin', 'marginTop', 'marginRight', 'marginBottom', 'marginLeft', 'marginBlock', 'marginBlockStart',
  'marginBlockEnd', 'marginInline', 'marginInlineStart', 'marginInlineEnd']);
export interface SelectProps extends React.ComponentProps<'select'> {
  /** Classes for the wrapper, the select's box: use it for sizing or layout classes (Tailwind `w-40`, …). `className` styles the select itself. */
  wrapperClassName?: string;
}
/**
 * A select with Omakase's own arrow, 12px from the edge and clear of the text (browsers ignore padding for their own arrow).
 * Sizing and placement in `style` (width, flex, grid, margin, position…) apply to the wrapper, so the arrow follows the select;
 * `hidden` and `display: 'none'` hide the wrapper with the arrow. Classes in `className` style the select itself: put sizing
 * and layout classes (Tailwind `w-40`, `flex-1`, `col-span-2`) in `wrapperClassName`, or they size the select inside a
 * full-width wrapper and the arrow stays at the wrapper's edge.
 */
export function Select({ className, style, wrapperClassName, ...p }: SelectProps) {
  if (p.multiple || (p.size != null && p.size > 1)) return <select className={cx('om-fld', className, wrapperClassName)} style={style} {...p} />;
  const outer: React.CSSProperties = {}, inner: React.CSSProperties = {};
  for (const [k, v] of Object.entries(style ?? {})) (WRAPPER_STYLE.has(k) || (k === 'display' && v === 'none') ? outer : inner)[k as 'width'] = v;
  return (
    <span className={cx('om-select', wrapperClassName)} style={outer} hidden={p.hidden}>
      <select className={cx('om-fld', className)} style={inner} {...p} />
      <IconChevronDown size={14} />
    </span>
  );
}
export function Textarea({ className, style, ...p }: React.ComponentProps<'textarea'>) {
  return <textarea className={cx('om-fld', className)} style={{ resize: 'vertical', ...style }} {...p} />;
}
Input.displayName = 'Input'; Select.displayName = 'Select'; Textarea.displayName = 'Textarea';

export function Checkbox(props: Omit<React.ComponentProps<'input'>, 'type'>) {
  return <input type="checkbox" className="om-chk" {...props} />;
}

/** A settings rule: switch, title and one line of explanation. `locked` rules stay visible, disabled, marked "Always on". */
export function Switch({ checked, onChange, title, description, locked }: { checked: boolean; onChange?: (v: boolean) => void; title: string; description?: React.ReactNode; locked?: boolean }) {
  const id = React.useId();
  return (
    <div style={{ display: 'flex', alignItems: 'flex-start', gap: 14 }}>
      <button type="button" role="switch" aria-checked={checked} aria-labelledby={id} aria-describedby={description ? `${id}-d` : undefined} disabled={locked} className={cx('om-switch', checked && 'om-switch-on')} onClick={() => onChange?.(!checked)} />
      <div style={{ display: 'flex', flexDirection: 'column', gap: 3, flex: 1 }}>
        <span id={id} style={{ fontSize: 13.5, fontWeight: 500 }}>{title}</span>
        {description && <span id={`${id}-d`} className="om-hint">{description}</span>}
      </div>
      {locked && <span className="om-hint">Always on</span>}
    </div>
  );
}

/** One active filter: field, operator, value, remove. Not a pill. */ // omakase-ignore: names what it replaces
export function FilterCondition({ field, op, value, onRemove }: { field: string; op: string; value: React.ReactNode; onRemove: () => void }) {
  return (
    <span className="om-cond">
      <span className="om-cond-k">{field}</span><span className="om-cond-op">{op}</span><span>{value}</span>
      <button type="button" className="om-cond-x" aria-label={`Remove ${field} filter`} onClick={onRemove}>×</button>
    </span>
  );
}

/** A dropdown menu. Place inside a `position: relative` wrapper next to its trigger. */
export function Menu({ open, label, items }: { open: boolean; label: string; items: Array<{ label: React.ReactNode; glyph?: React.ReactNode; hint?: string; onSelect: () => void }> }) {
  if (!open) return null;
  return (
    <div className="om-menu om-menu-pop" role="menu" aria-label={label}>
      {items.map((it, i) => <button key={i} type="button" role="menuitem" className="om-menu-it" onClick={it.onSelect}>{it.glyph}{it.label}{it.hint && <span className="om-menu-k">{it.hint}</span>}</button>)}
    </div>
  );
}

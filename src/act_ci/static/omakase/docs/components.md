# Components

Every component exists as CSS classes (prefix `om-`, in `css/omakase.css`) and, except the phone pieces, as a typed React component in `react/`. Previews: `docs/screenshots/`, `examples/app.html`, `examples/react/DetailPage.tsx`.

Also available: `TopBar`, `Container`, `Tile`, `CodeBlock`, `Sparkline`, `SearchField` (sections at the end), `OmakaseLinkProvider` (Links, at the end), the icon components, and `AppRoot`, `Shell`, `Brand`, `NavGroup`, `NavItem`, `PageHeader`, `Breadcrumb`, `Panel`, `Prop`, `StatTile`, `CommandPalette`, `Checkbox`, `Menu`, `BulkBar`, `BulkAction`, `EmptyState`, `Skeleton`, `Kbd`.

## StatusGlyph

A 14px drawn circle that fills as an issue moves forward, followed by the status in plain text: the replacement for coloured status pills.

- Classes: `om-st` plus one of `om-st-spec` (dashed), `om-st-open` (empty), `om-st-prog` (half), `om-st-review` (three quarters), `om-st-ret` (back chevron), `om-st-ok` (filled with a check).
- Colour lives only in the glyph; the text stays `ink`. Never put the glyph on a tinted background.
- The same glyph without text (`aria-hidden`) marks run steps, palette items and tab labels. When it stands alone, give the row a text label.
- Consumer provides: the status text.

```tsx
<StatusGlyph status="review">In review</StatusGlyph>
```

```html
<span class="om-st om-st-review">In review</span>
```

## Priority

Three rising bars filled by level, and a small rose square with an exclamation mark for urgent.

- Classes: `om-pri` plus `om-pri-urgent`, `om-pri-high`, `om-pri-med`, `om-pri-low`, `om-pri-none`.
- In table rows the glyph sits before the issue ID with no text; give it `role="img"` and an `aria-label` such as "High priority".
- Urgent is the only priority with colour. Do not add more coloured levels.

```tsx
<Priority level="high" />  <Priority level="urgent" showLabel />
```

```html
<span class="om-pri om-pri-high" role="img" aria-label="High priority"></span>
```

## RatioBar

A 6px bar that shows proportions, followed by the numbers in plain text. It replaces count pills and keeps working with 3 or 300 items.

- Track: `om-ratio` with a fixed width (56 to 120px). Segments: `om-r-pass` (green), `om-r-fail` (rose), `om-r-sealed` (hatched blue for hidden or sealed things). Widths are percentages and must add up to 100 or less; the rest shows the track.
- Wrap it with its text in `om-tline`. The bar is `aria-hidden`; the text carries the meaning ("Hidden 7/9", "5 public + 8 sealed").
- Uses: test counts, run results per round, milestone progress, sub-issue progress, CI jobs.
- Never stack more than three segments.

```tsx
<RatioBar segments={[{ value: 7, kind: "pass" }, { value: 2, kind: "fail" }]} label="Hidden 7 of 9" />
```

```html
<span class="om-tline"><span class="om-ratio" style="width:90px" aria-hidden="true"><span class="om-r-pass" style="width:78%"></span><span class="om-r-fail" style="width:22%"></span></span>Hidden 7 of 9</span>
```

## Mark

A 16 by 5px colour bar followed by plain text: the replacement for tags, labels and pills.

- Classes: `om-mark` plus a kind. Visibility: `om-m-all`, `om-m-sealed` (hatched, reviewer only). Severity: `om-m-block`, `om-m-adv`. Labels: `om-l-bug`, `om-l-feat`, `om-l-perf`, `om-l-sec`, `om-l-chore`.
- Text is lowercase for labels, sentence case for kinds. No background, no border, no rounded box around it.
- Up to two marks after an issue title in a row; the rest go in the issue page.

```tsx
<Mark kind="bug">bug</Mark>  <Mark color="var(--project-sky)">design</Mark>
```

```html
<span class="om-mark om-l-bug">bug</span>
```

## RoleGlyph

A 14px stroke glyph in the role's colour before the role name, plus the 8px project square.

- Roles: pen for author (`role-author`), brackets for implementer (`role-implementer`), eye for reviewer (`role-reviewer`). The SVGs are in `icons/`.
- Projects: `om-proj` with `--p` set to a project colour token.
- Agent names (impl-claude, reviewer-opus) are plain mono text, never chips.

```tsx
<ProjectLabel color="var(--project-sky)">Periscope</ProjectLabel>
```

```html
<span class="om-role"><img src="icons/role-reviewer.svg" alt="">Reviewer</span>  <span class="om-proj" style="--p:var(--project-sky)">Periscope</span>
```

## Button

36px buttons with 8px radius; 32px with `om-btn-sm`.

- `om-btn-p` (ultramarine): the one main action of a view. `om-btn-g`: everything else. `om-btn-ok` (green): Accept only. `om-btn-d`: destructive, in red text on white, never a solid red fill.
- Disabled Accept explains itself in a line of text next to it (`aria-describedby`).
- `om-btn-dashed` for actions that create something optional (Save as view).
- Labels: verb first, sentence case, say what happens ("Send back for round 4", not "Submit").

```tsx
<Button variant="primary">Approve spec</Button>  <Button size="sm" dashed>Save as view</Button>
```

```html
<button class="om-btn om-btn-p">Approve spec</button>
```

## HoldButton

A danger button you press and hold instead of confirming in a pop-up, for actions like revoking a token.

- The fill grows from the left with `om-hold-fill` over about 1.2 s; releasing early resets it.
- Support the keyboard: holding Space or Enter works the same way.
- When it completes, show a toast that says what happened and when it takes effect.

```tsx
<HoldButton onConfirm={revoke}>Hold to revoke</HoldButton>
```

```html
(needs JS: use the React component or port its 30 lines)
```

## Switch

A 34 by 20px switch for settings rules, always with a title and a one-line explanation beside it.

- `om-switch` plus `om-switch-on`; `role="switch"` and `aria-checked`.
- Rules that cannot be turned off stay visible as disabled switches with an "Always on" note, so people see the rule exists.

```tsx
<Switch checked={on} onChange={setOn} title="Run public tests on every submission" description="The implementer sees the result on its next call." />
```

```html
<button class="om-switch om-switch-on" role="switch" aria-checked="true"></button>
```

## Field

Inputs, selects and textareas share one look: 1px `line-strong` border, 8px radius, 14px text, ultramarine focus outline.

- Labels sit above the field in 13px medium, hints below in 12.5px `ink-subtle`.
- Group related fields in a two- or three-column grid inside modals.
- `Field` links its hint or error to the control (`aria-describedby`, `aria-invalid` on error) when the control is its only child.
- Selects draw their own chevron 12px from the end edge (the right, or the left in right-to-left text), with room before it for the text (browsers pin their own arrow to the border and ignore padding). React's `Select` does it for you; in HTML wrap the select in `om-select` and add the `chevron-down` icon. Not for `multiple` selects.
- The `om-select` wrapper is the select's box: full width by default, like other fields. Size and place the wrapper, not the select (in HTML, put `width`, `min-width`, `flex` or `grid-column` on the wrapper). React's `Select` moves those properties from `style` to the wrapper for you. **Sizing and layout classes** (Tailwind `w-40`, `flex-1`, `col-span-2`) go in `wrapperClassName`: in `className` they size the select inside a full-width wrapper, and the arrow stays at the wrapper's edge. `hidden` or `display: 'none'` hide the wrapper and the arrow; in HTML, `hidden` on the select or the wrapper does.
- `Input`, `Select`, `Textarea` and `Button` take `ref` as a plain prop (React 19).

```tsx
<Field id="t" label="Title" hint="…"><Input id="t" /></Field>  <Field id="r" label="Repository"><Select id="r">…</Select></Field>
```

```html
<label class="om-label" for="t">Title</label><input id="t" class="om-fld">
<span class="om-select" style="width:auto;min-width:180px"><select id="r" class="om-fld">…</select><svg class="om-ic" aria-hidden="true" width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M4 6l4 4 4-4"/></svg></span>
```

## FilterBar

A Filter button that opens a menu of fields, and each active filter shown as a segmented condition: field, operator, value, remove.

- Conditions are bordered segments, not pills: `om-cond` with `om-cond-k`, `om-cond-op`, a value span and `om-cond-x`.
- Menus: `om-menu` with `om-menu-it` rows, each led by the glyph of what it filters.
- When a filter is active, offer "Save as view" (dashed button). Saved views appear in the sidebar.

```tsx
<FilterCondition field="Priority" op="is any of" value="Urgent, High" onRemove={clear} />  <Menu open label="Filter by" items={[…]} />
```

```html
<span class="om-cond"><span class="om-cond-k">Priority</span><span class="om-cond-op">is any of</span><span>Urgent, High</span><button class="om-cond-x" aria-label="Remove filter">×</button></span>
```

## Sidebar

A 220px glass rail on the left: logo, main pages, projects, saved views, then workspace settings pushed to the bottom.

- Rail: `om-glass` (58% white, 16px blur) over the bloomed canvas, with a hairline right border.
- Items: `om-nav`, 36px tall, 16px icon, count on the right in `om-count`. Current page: `om-nav-on` (white with a 1px ring) and `aria-current="page"`.
- Only alerts get a filled count bubble (`om-count-alert`).
- Group labels: `om-overline`, uppercase 11.5px.
- `NavItem` with an `href` renders the app's link component (see Links), so a router handles the click and Cmd/Ctrl-click still opens a new tab.

```tsx
<Sidebar brand={<Brand … />}><NavGroup><NavItem active icon={…} count={9}>Issues</NavItem></NavGroup><NavGroup end label="Workspace">…</NavGroup></Sidebar>
```

```html
<nav class="om-sidebar"><div class="om-nav-group"><a class="om-nav om-nav-on" aria-current="page">…</a></div></nav>
```

## StatusTabs

The filter strip at the top of a list: white, each tab led by its status glyph, the selected tab bold with a 2px ultramarine underline and an ultramarine count.

- `om-tabs` (strip) with `om-stab` items; `om-stab-on` for the selected one; counts in `om-stab-n`.
- No grey strip background and no grey pill on the selected tab: that reads as dull.
- Hover is a faint blue wash (`accent-wash`).
- Each tab can lead with a `status` glyph or any `icon` (an `Icon…` component), for tabs that are not a status, such as Needs you.
- When the filter lives in the URL, give the items an `href`: they become real links in a `nav` (through the app's link component, see Links), the selected one with `aria-current="page"`, and the app derives `value` from the URL. Items without `href` are buttons in a labelled group that call `onChange`, the selected one with `aria-current="true"` (one choice of several, so not `aria-pressed` toggles). A strip can mix both. It filters the list below, so it does not use the tab roles (they need a tab panel).

```tsx
<StatusTabs value={f} onChange={setF} items={[{ key: "all", label: "All", count: 9 }, { key: "review", label: "In review", status: "review", count: 2 }]} />
<StatusTabs value={status} items={[{ key: "all", label: "All", href: "/runs" }, { key: "you", label: "Needs you", icon: <IconIssues size={14} />, href: "/runs?status=attention" }]} />
```

```html
<div class="om-tabs" role="group" aria-label="Filter by status"><button type="button" class="om-stab om-stab-on" aria-current="true">All<span class="om-stab-n">9</span></button></div>
<nav class="om-tabs" aria-label="Filter by status"><a class="om-stab om-stab-on" href="/runs" aria-current="page">All</a><a class="om-stab" href="/runs?status=failed">Failed</a></nav>
```

## Segmented

A compact switch between two to four views of the same thing, such as "View as" roles or Needs you / Activity.

- `om-seg-wrap` with `om-seg` items; the selected one is white with a ring (`om-seg-on`).
- Use it to change a view, not to filter a list (use StatusTabs for that).

```tsx
<Segmented label="View as" value={v} onChange={setV} options={[{ key: "you", label: "You" }, { key: "impl", label: "Implementer" }]} />
```

```html
<div class="om-seg-wrap" role="radiogroup"><button class="om-seg om-seg-on" role="radio" aria-checked="true">You</button></div>
```

## Card

White card with a hairline border, 12px radius and a long soft shadow, sitting on the bloomed canvas.

- `om-card`, header `om-card-h` (14px semibold title, metadata, actions pushed right with `margin-left:auto`), body `om-card-b`.
- Inner panels inside a card (verdict box, run steps) use `om-panel` on `surface-sunken`.
- No left-border accent stripes, no coloured card backgrounds.

```tsx
<Card title="Current round" meta={…} actions={…}>…</Card>   <Card title="Issues" flush><table className="om-table">…</table></Card>
```

```html
<section class="om-card"><div class="om-card-h"><h2 class="om-card-t">Title</h2></div><div class="om-card-b">…</div></section>
```

## IssueTable

The main list: 52px rows inside a card, whole row clickable, checkbox for bulk select.

- Order inside the first cell: priority glyph, mono ID, title (500), up to two marks.
- Status as a StatusGlyph, tests as a RatioBar, round as plain text (red at the cap).
- Selected rows get `om-row-sel` (blue wash) and a white bulk-action bar floats at the bottom of the screen.
- Use `tabular-nums` for every numeric column.

```tsx
<Card flush><table className="om-table">…</table></Card> + <Checkbox /> + <BulkBar count={n} onClear={clear}><BulkAction>Priority</BulkAction></BulkBar>
```

```html
<table class="om-table">…</table>, selected row: <tr class="om-row-sel">
```

## Modal

Centered dialog, 560px wide, 16px radius, over a 38% dark scrim. Never a side sheet.

- `om-modal` with `om-modal-h`, `om-modal-b`, `om-modal-f` (Cancel then the primary action, right-aligned).
- The command palette is the same shape, 620px wide, anchored at 12% from the top.
- While open (React `Modal` and `CommandPalette`): focus moves in (the `initialFocus` ref, an element with `data-autofocus`, else the first field or button in the body, else the dialog), Tab and Shift-Tab wrap round inside and otherwise move as the browser moves them (an invisible guard at each end of the overlay does the wrap), Esc closes the topmost one, the one opened last, which also paints on top (nested dialogs close inner first), the page behind does not scroll and is `inert` (render pop-ups such as date pickers inside the dialog, not in `document.body`; toasts and elements marked `data-om-keep-active` stay usable as a whole; live regions are still announced but the controls in them are inert; an `inert` the app set itself is left alone), and on close focus returns to the element that opened it. When that is gone, focus goes along the chain of dialogs, then to the nearest remaining ancestor that takes focus, a menu trigger in it, or the control just before the opener. A dialog opened while nothing had focus (from a timer, say) leaves focus on the page body. A scrim click closes it only when the press starts on the scrim. To put dialogs above an app's own layers, set `--om-overlay-z` (default 40) rather than `z-index` on `.om-overlay`: each open dialog adds its depth to it, so the newest stays on top. Toasts sit 1000 above it. A hidden dialog (Suspense fallback, media query, `hidden="until-found"`, closed `<details>`, `content-visibility: hidden`) lets the page go until it shows again, then takes focus back; the last two are noticed at the next key or pointer press. A dialog taken out of the page and put back works again. Two copies of Omakase on one page share their dialogs through `globalThis[Symbol.for('omakase.dialogs.v1')]`: that key is permanent and its state only gains optional fields. Limits: content in a closed shadow root is only seen as its host; a dialog slotted into a shadow tree leaves the rest of that tree usable; Shift-Tab round to a cross-origin iframe that is the last control stops on the frame once. There is no animation, so nothing changes with reduced motion. In plain HTML, add this behaviour yourself.

```tsx
<Modal open={o} title="New issue" onClose={close} footer={<><Button>Cancel</Button><Button variant="primary">Create issue</Button></>}>…</Modal>
```

```html
<div class="om-overlay"><div class="om-modal" role="dialog" aria-modal="true">…</div></div>
```

## Toast

A small white floating bar at the bottom centre that confirms an action: pending with a spinner, then done with Undo.

- `om-toast`; action buttons inside use `om-toast-act` (ultramarine).
- The bulk-action bar uses the same white floating surface and position.
- Never make them dark: the system has no dark surfaces.

```tsx
<Toast state="done" action={{ label: "Undo", onClick: undo }}>HLD-31 approved.</Toast>
```

```html
<div class="om-toast-wrap"><div class="om-toast" role="status">…<button class="om-toast-act">Undo</button></div></div>
```

## InlineAlert

An error shown where it happened: red-tinted panel, icon, a bold one-line cause, a sentence on what it means, and the next actions.

- `om-alert`. Say who it goes to and why ("so it comes to you").
- Empty states use `om-empty`: dashed border, one plain sentence, optional primary action.

```tsx
<InlineAlert title="The run failed before any test ran" actions={…}>Why, and who it goes to.</InlineAlert>  <EmptyState action={…}>Nothing waiting on you.</EmptyState>
```

```html
<div class="om-alert" role="alert">…</div>  <div class="om-empty">…</div>
```

## RunSteps

A long-running job as a list of steps: done ones with a check, the current one with a spinner and a progress bar, the rest muted with an empty circle.

- `om-step`, `om-step-now`, `om-step-todo`; durations on the right in mono (`om-step-t`).
- Always show what happens at the end (cleanup), so people trust the job.

```tsx
<RunSteps steps={[{ label: "Checked out 5f3a9c1", state: "done", time: "3.4 s" }, { label: "Running tests", state: "now", progress: 66 }, { label: "Destroy the container", state: "todo" }]} />
```

```html
<ol><li class="om-step om-step-now">…</li></ol>
```

## Redaction

Striped grey bars that stand in for content a role cannot see, such as hidden tests or reviewer notes in the implementer's view.

- `om-rbar` with a varied width per line, plus a lock icon for items in a list.
- Always end with a line saying what is sealed and from whom. Never show the real text in a tooltip.

```tsx
<Redaction lines={4} note="4 notes sealed · not sent to this role." />
```

```html
<span class="om-rbar" style="width:78%"></span>
```

## ActivityFeed

One line per event that needs no action: glyph, sentence, reference, time, unread dot.

- `om-act` rows inside a card; `om-unread` is the only colour besides the glyph.
- Agent names in mono. Quotes from comments on a second line, truncated.

```tsx
<Card flush><ul><ActivityItem glyph={<StatusGlyph status="done" />} reference="CI" time="5 h ago">umbrel-act is back online</ActivityItem></ul></Card>
```

```html
<li class="om-act">…<span class="om-unread"></span></li>
```

## PhoneDock

On phones, cards get a 16px radius and actions move to a glass dock at the bottom, within thumb reach.

- `om-mcard` for cards, `om-dock` for the bottom bar, `om-mbtn` (44px) for its buttons.
- Keep one sentence above the buttons when an action is locked, saying how to unlock it.

```tsx
(compose with plain elements: om-mcard, om-dock, om-mbtn)
```

```html
<div class="om-dock"><button class="om-mbtn om-mbtn-ok">Accept</button></div>
```

## Mark shapes

Every label kind has a bar shape as well as a colour, so labels can be told apart without colour. Built-in: bug solid, feature split, perf dots, security short, chore hollow. Custom labels: pass a colour and a shape. At most 8 label kinds per app.

```tsx
<Mark color="var(--project-pink)" shape="dots">design</Mark>
```

```html
<span class="om-mark om-mk-dots" style="--m:var(--project-pink)">design</span>
```

## Icons

Stroke icons on a 16px grid that use `currentColor`, so they follow the text colour in both themes. React: `IconIssues`, `IconBoard`, `IconMilestone`, `IconAccess`, `IconPipeline`, `IconSearch`, `IconFilter`, `IconChevronDown`, `IconLock`, `IconShieldCheck`, `IconRoleAuthor`, `IconRoleImplementer`, `IconRoleReviewer` (generated from `icons/` by the build). HTML: paste the SVG markup inline with `class="om-ic"`; never use `<img>`.

## Tile

A monogram standing in for an app, package or project icon: two letters in mono on white, with a colour strip at the bottom.

```tsx
<Tile text="rg" color="var(--project-sky)" large />
```

```html
<span class="om-tile om-tile-lg" style="--t:var(--project-sky)" aria-hidden="true">rg</span>
```

## CodeBlock

A one-line command on `surface-sunken` with a Copy button. Light in the light theme: never a black terminal block.

```tsx
<CodeBlock code="brew install ripgrep" />
```

## Sparkline

A thin accent line with the last point marked, always next to the number in text.

```tsx
<span className="om-tline"><Sparkline values={[41, 44, 47, 52, 58, 61]} label="Installs, last 12 weeks" />182,430</span>
```

## SearchField, TopBar, Container, Prose

Pieces for public pages: a 52px search field (`om-search`), a glass top bar (`om-topbar` with `om-toplink` links), a 1160px centred column (`om-container`), and `om-prose` for rendered READMEs and docs (17px headings, 15px text, light code blocks). See `examples/brewhunt.html`.

## Links

`NavItem`, `Breadcrumb` and `StatusTabs` (with `href`s) render links through a link component: a plain `<a>` by default, or your router's link, so page changes do not reload the page. Omakase never imports a router. Set it once near the root with `OmakaseLinkProvider`, using an adapter defined outside any component (it receives `href`, `className`, `aria-current`, `children`, `ref` and the other anchor props, and must render a real `<a href>`); override it on one component with `linkComponent`.

- Links stay real links: Cmd/Ctrl-click and middle-click open a new tab, the current item has `aria-current="page"`.
- `useLinkComponent()` returns the current one, for your own components.

```tsx
import { Link } from 'react-router';
function RouterLink({ href, ...rest }: LinkProps) { return <Link to={href} {...rest} />; }
<OmakaseLinkProvider component={RouterLink}><App /></OmakaseLinkProvider>
```

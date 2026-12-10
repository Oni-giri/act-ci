# Changelog

Every release of Omakase, newest first. Versions follow [semantic versioning](https://semver.org): a patch (0.2.**1**) changes how things look without touching app code; a minor (0.**3**.0) adds things and may ask for small code changes, listed under **Upgrade steps**; a major (**1**.0.0) can break apps.

**For agents updating an app:** read every entry newer than the version in your app's `omakase/VERSION`, oldest first, and apply each **Upgrade steps** list to the app's code. Then run `node omakase/scripts/check.mjs src` and look at the app in both themes.

## [0.3.0] — 2026-12-10

### Added
- **Self-hosted fonts**: Inter and JetBrains Mono ship in `fonts/` as variable WOFF2 files (latin and latin-ext, `font-display: swap`) with their OFL licences. `css/omakase.css` loads them from `../fonts/` instead of importing Google Fonts, so no page contacts a font service. Same font versions as before (Inter 4.001, JetBrains Mono 2.211); 184.5 KiB in all, an English page loads 86.6 KiB. Source and hashes: `fonts/README.md`.
- **Link component** for React: `OmakaseLinkProvider` and a `linkComponent` prop on `NavItem`, `Breadcrumb` and `StatusTabs`, so a router handles clicks without a page reload. Omakase still depends on no router. Also `useLinkComponent`, and the types `LinkProps` and `LinkComponent`.
- `StatusTabs`: an item with `href` is a real link (with `aria-current`); each item can take an `icon` instead of a status glyph.
- `Modal` and `CommandPalette`: focus moves in on open. Tab and Shift-Tab wrap round inside the dialog and otherwise move as the browser moves them (radio groups, shadow DOM, positive `tabindex`); each overlay has an invisible Tab guard (`data-om-focus-guard`) at each end for the wrap. Esc closes the topmost dialog, the one opened last, which also paints on top wherever it is in the page (nested dialogs close inner first). The page behind does not scroll and is `inert`, except toasts and anything marked `data-om-keep-active`, which stay usable as a whole, and live regions (`aria-live` other than `off`, `role="status"`, `role="alert"`), which are still announced while the controls in them are inert. An `inert` the app sets itself is left alone, and one it clears while a dialog is open is worked out again. An inert the app clears is set again; app code that clears it again at once (a focus manager fighting it, say) is left in charge, so the two cannot loop. A dialog that is hidden (a Suspense fallback, a media query or stylesheet, `hidden="until-found"`, a closed `<details>`, `content-visibility: hidden`) lets the page go until it shows again, and then takes focus back; the last two are noticed at the next key or pointer press. A dialog taken out of the page and put back works again; focus the app moves behind an open dialog comes back into it. This also works for an app mounted in an open shadow root, with iframes in the dialog, in browsers without `checkVisibility`, and with two copies of Omakase on one page: they share one stack through `globalThis[Symbol.for('omakase.dialogs.v1')]`, a key that never changes and whose state only ever gains optional fields, so copies from different releases work together. Raise every dialog with the CSS variable `--om-overlay-z` (default 40); each open dialog adds its depth to it, and toasts stay 1000 above it. An `autofocus` field in the dialog gets focus on open. Known limits: content in a closed shadow root is only seen as its host, a dialog slotted into a shadow tree leaves the rest of that tree usable, and Shift-Tab round to a cross-origin iframe that is the last control stops on the frame itself once. On close, focus returns to the element that opened it, also a roving `tabindex="-1"` item. If that element is gone, focus goes back along the chain (a Modal started from the command palette returns to what opened the palette), then to the nearest remaining ancestor that takes focus, a menu trigger in it (`aria-expanded` or `aria-controls`), or the control just before the opener. A dialog opened while nothing had focus (from a timer, say) leaves focus on the page body when it closes. `Modal` takes `initialFocus`.
- `IconChevronDown` (`icons/chevron-down.svg`), the `om-select` wrapper and `Select`'s `wrapperClassName`.
- `Breadcrumb` takes a `label` for its `nav` (default "Breadcrumb"), and item labels can be any React node.
- Repo checks (dev-only, nothing for apps): `npm run verify` runs `build.mjs --check`, the style check, a type check, tests with React 19 in jsdom, and browser tests in headless Chromium (`npm run test:browser`, with `playwright-core`; run `npx playwright-core install chromium` once).

### Changed
- **React 19 is required** (peer dependency `react >= 19`): `Input`, `Select`, `Textarea`, `Button` and `BulkAction` take `ref` as a plain prop instead of `forwardRef`, and so does `NavItem` (new).
- Selects draw their own chevron 12px from the right edge, with the text ending before it, instead of the browser arrow pinned to the border (the fix Act-CI made in its #10). The select sits in an `om-select` wrapper (an inline-grid `span`, full width by default) that is its box: **size and place the wrapper, not the select**. `Select` now renders `<span class="om-select">` around the `<select>` (code or tests that expected the select as a direct child should look inside the wrapper); `ref` and `className` still reach the select. It moves sizing and placement from `style` (width, min and max width, flex, grid placement, margin, position) and `display: none` to the wrapper, and `hidden` hides the wrapper too. In right-to-left text the arrow is on the left.
- `StatusTabs` without `href`s are buttons in a labelled group, the selected one with `aria-current="true"`, instead of `role="tab"` buttons in a tablist: the strip filters a list and has no tab panel, and it is one choice of several rather than a set of toggles. Every button is in the Tab order and arrow keys are left to the page. A strip can mix links and buttons.
- `Segmented` is a radio group: only the selected option is in the Tab order, and the arrow keys **change the selection** (calling `onChange`), as radio buttons do.
- Esc for `Modal` is now heard on `document` instead of `window`, and is ignored when another handler already called `preventDefault()` (so a field inside can use Esc itself).
- `Input`, `Select` and `Textarea` keep their `displayName`.
- Accessibility: `Field` links its hint or error to the control; `Switch` is described by its description; `CommandPalette` is a combobox with an active option; the unread dot is announced; `Modal` is labelled by its title.
- `CommandPalette` options are no longer Tab stops: the arrow keys move the active option and focus stays in the input. Its Esc is handled with the Modal's (on `document`).
- `CodeBlock`'s Copy button is no longer a live region; "Copied" is announced from a hidden status element next to it.
- `HoldButton` stops filling when the pointer is cancelled (a touch turns into a scroll) or the button loses focus.
- A scrim click closes a modal only when the press starts on the scrim (dragging a text selection out no longer closes it). Tall modals scroll inside the overlay.
- `Breadcrumb` items without `href` render as text instead of an `<a>` without a link.

### Upgrade steps
1. Reinstall. If the app copies the CSS some other way, copy `fonts/` next to `css/` too (the CSS loads `../fonts/<file>`), and keep the licence files.
2. Remove any Google Fonts `<link>` or `@import` for Inter or JetBrains Mono, and any Content-Security-Policy exception for `fonts.googleapis.com` or `fonts.gstatic.com`.
3. React apps must use React 19. A React 18 app stays on 0.2.1 until it upgrades React.
4. React apps with a router: wrap the app in `<OmakaseLinkProvider component={RouterLink}>`, with an adapter defined outside any component (AGENTS.md section 1). Then use `href`s on `NavItem`, `Breadcrumb` and, when the filter is in the URL, `StatusTabs` items.
5. HTML pages: wrap each single select in `<span class="om-select">` and add the chevron icon after it (docs/components.md, Field). Move any `width`, `min-width`, `flex` or `grid-column` from the select to the wrapper. React apps: nothing to do for `style`; move sizing classes from `className` to `wrapperClassName`.
6. HTML status strips that filter a list: replace `role="tablist"` with `role="group" aria-label="…"`, and `role="tab" aria-selected="true"` with `aria-current="true"` on the selected button (drop `aria-selected` from the others; see `examples/app.html`).
7. If the app handles Esc itself for something shown over a `Modal`, do it on that element or on `document` in the capture phase, and call `preventDefault()` there: Omakase's listener runs on `document` and skips handled events. A listener on `window` runs too late.
8. Remove app code that did a dialog's job around `Modal` (its own Esc listener, scroll lock or focus restore), so it does not run twice. Content portalled outside a dialog (a date picker in `document.body`, for example) is inert while the dialog is open: render pop-ups inside the dialog, or mark an element that must stay usable behind dialogs (an app's own toast region, say) with `data-om-keep-active`. Omakase's `Toast` stays usable on its own. If the app sets `z-index` on `.om-overlay`, set `--om-overlay-z` instead, so a dialog opened from another still paints on top.

## [0.2.1] — 2026-11-27

### Changed
- Dark theme is now **graphite**: a neutral near-black with no colour cast (`canvas` #0F1012, cards #18191C), replacing the navy of 0.2.0. Blooms are fainter in dark. Light theme unchanged.

### Upgrade steps
- None in app code: reinstall to get the new `tokens.css` / `omakase.css`.
- If the app copied any dark colour value instead of using `var(--token)`, replace it with the token.

## [0.2.0] — 2026-11-27

### Added
- **Dark theme**: `data-theme="dark"` forces it, `data-theme="auto"` follows the OS. React: `<AppRoot theme="dark" | "auto">`.
- **Comfortable density** for public and consumer pages: `om-comfy` next to `om-app`, or `<AppRoot density="comfortable">` (15px text, 60px rows).
- **Label shapes**: marks differ by shape as well as colour (`om-mk-split`, `om-mk-dots`, `om-mk-hollow`, `om-mk-short`; `<Mark shape="…">`). Built-in labels have one automatically. Max 8 label kinds per app.
- **Inline icons** that follow the text colour: `react/icons.tsx` (`IconIssues`, `IconSearch`, …), class `om-ic`.
- Catalogue pieces: `TopBar`, `Container`, `Tile`, `CodeBlock`, `Sparkline`, `SearchField`, `om-prose`, `om-card-link`.
- Tokens: `surface-hover`, `surface-inset`, `glass-strong`, `glass-line`, `alert`, `scrim`.
- Style check rule `icon-img`; example `examples/brewhunt.html`; `docs/field-tests.md`.

### Changed
- Every colour in the components now comes from a token (needed for dark).
- Ratio bar segments are separated by a 1px gap.
- `AppRoot` takes `theme` and `density` props.

### Upgrade steps
1. Replace every icon used as `<img src="…/icons/x.svg">` with the matching `Icon…` component (React) or the inline SVG with `class="om-ic"` (HTML). The style check flags them as `icon-img`.
2. Replace any hard-coded copies of these old values with tokens: `#E4E4E9` → `var(--line)`, `#F4F4F6` → `var(--surface-hover)`, `#63636E` / `#71717A` → `var(--ink-subtle)`, `#E11D48` → `var(--alert)`, `rgba(24,24,27,.38)` → `var(--scrim)`.
3. Custom labels: give each a `shape` so no two labels differ by colour alone; if the app has more than 8 label kinds, show the rest as plain text.
4. Public or consumer-facing pages: switch to comfortable density. Tools used all day stay dense.
5. Only if the app should offer dark mode: set `data-theme="auto"` on `<html>` (or a user setting), then check every screen in dark.

## [0.1.0] — 2026-11-26

First release.

### Added
- Tokens (`tokens.json`, CSS variables, Tailwind v3 preset and v4 theme), `css/omakase.css`, about 40 React components.
- `AGENTS.md` rules and checklist, component catalogue, page patterns, list and detail examples.
- Drop-in agent skill (`skill/omakase/`), installer and style check (`scripts/check.mjs`).
- Floating bars (toasts, bulk actions) are white; the system has no dark surfaces in the light theme.

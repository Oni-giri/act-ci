# Fonts

Inter and JetBrains Mono, served with `css/omakase.css` (its `@font-face` rules come from `css/fonts.css`), so an app never contacts a font service. Keep `fonts/` next to `css/`: the CSS loads `../fonts/<file>`.

| File | Font | Covers | Size |
| --- | --- | --- | --- |
| `inter-latin-wght-normal.woff2` | Inter 4.001, weights 100–900 | Latin (ASCII, Latin-1, punctuation, €) | 48,256 B |
| `inter-latin-ext-wght-normal.woff2` | Inter 4.001, weights 100–900 | Latin Extended (Central European, …) | 85,068 B |
| `jetbrains-mono-latin-wght-normal.woff2` | JetBrains Mono 2.211, weights 100–800 | Latin | 40,404 B |
| `jetbrains-mono-latin-ext-wght-normal.woff2` | JetBrains Mono 2.211, weights 100–800 | Latin Extended | 15,196 B |

Total 188,924 B (184.5 KiB). Browsers download a file only when the page uses a character in its range, so an English page loads the two latin files (88,660 B). Each file is a variable font: one file covers every weight the tokens use (Inter 400, 500, 600, 700; JetBrains Mono 400, 500). Other scripts (Cyrillic, Greek, Vietnamese) fall back to the system font. No italics: the system has none, as before.

## Source

Unmodified files from the npm packages [`@fontsource-variable/inter@5.3.1`](https://www.npmjs.com/package/@fontsource-variable/inter) and [`@fontsource-variable/jetbrains-mono@5.3.1`](https://www.npmjs.com/package/@fontsource-variable/jetbrains-mono) (`files/*-wght-normal.woff2`), built by Fontsource from [google/fonts](https://github.com/google/fonts) (Google Fonts revisions Inter v20, JetBrains Mono v24). Upstream projects: [rsms/inter](https://github.com/rsms/inter) and [JetBrains/JetBrainsMono](https://github.com/JetBrains/JetBrainsMono). Versions read from the files' name tables. These are the same font versions Google Fonts served before (Inter 4.001, JetBrains Mono 2.211), so text renders as it did with the old Google Fonts import.

SHA-256:

```
3100e775e8616cd2611beecfa23a4263d7037586789b43f035236a2e6fbd4c62  inter-latin-wght-normal.woff2
34b9c504cab7a73e37b746343a449132e56cf7b5481af2cb81dc74dcff25c956  inter-latin-ext-wght-normal.woff2
18be452724bfdc236c074ca94a249a7f41a86752c7d04ab258ce9ed5651f6a7e  jetbrains-mono-latin-wght-normal.woff2
79bfdab9ba467e26eea4122e6f2567e188dd8a09a8c730d501fc487c4ab99c6e  jetbrains-mono-latin-ext-wght-normal.woff2
```

## Licence

Both fonts are under the SIL Open Font License 1.1: `LICENSE-Inter.txt` and `LICENSE-JetBrainsMono.txt` (copied from the packages, with the copyright line cleaned up: the packages join it with one for an italic file not shipped here). Keep them with the font files.

## Updating

`npm pack` the two packages, copy the four `*-latin-wght-normal.woff2` and `*-latin-ext-wght-normal.woff2` files and the licences here, update the table and hashes, and copy the `unicode-range` values from the packages' `wght.css` into `css/fonts.css` if they changed. Then run `node scripts/build.mjs`.

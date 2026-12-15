# litwatch web

The user side of litwatch, built to `docs/specs/v1/DESIGN.md`: the shell, Papers, Topics and the topic page, a
paper's page, Settings, the Digest, and on the phone the gestures, the PWA and its share target (W1–W4 in
`docs/plans/v1-build.md`).

- `pnpm dev` runs Vite on 5173 and proxies `/api` to `litwatch serve --port 8766`; set `LITWATCH_API` to
  proxy elsewhere (`LITWATCH_API=http://127.0.0.1:8767 pnpm dev`).
- `pnpm build` writes to `src/litwatch/api/web/`, which the Python service serves at `/`.
- `pnpm generate` regenerates `src/api/schema.d.ts` from `openapi.json`; the backend writes
  that file with `uv run litwatch openapi web/openapi.json`.
- `pnpm generate:read` regenerates `src/deepread/read.d.ts` from `src/deepread/read.schema.json`; the deep service
  writes that file from its schema with `npm run read-schema` in `deep/`. CI runs both and fails on a difference.
- `pnpm typecheck`, `pnpm test`.
- `pnpm perf` checks the [A4 V9](../docs/plans/a4-telemetry.md#v9-regressions-are-measurable) web budgets
  separately from the ordinary tests. Run it in `web/` with the locked dependencies and Node 24. It needs no server.

The build has a second page, `render.html` (`src/deepread/render.tsx`), served at `/render.html`: the Deep read's
components with no app around them and no API call. The deep service's browser opens it and calls
`window.renderRead(read, { figures, topics, theme })`, which resolves once the read is drawn and sets
`data-render="ready"` on `<html>` (`"error"` with `data-render-error` when it cannot be). `figures` maps a figure's
name to a URL, a data URL there; `topics` maps a lens's topic slug to its colour; `theme` is `"light"` or `"dark"`.
A section is `#dr-<section id>`, a block `[data-block="<section id>.<index>"]`.

## Performance budgets

The check builds in memory and sums gzip bytes per file for the app's JavaScript and CSS, counting shared
imports once. It excludes HTML, fonts, images and code used only by `render.html`. Every route currently loads
in the initial bundle, so each costs the same on first load and zero extra on navigation. A dynamic import
fails the check until its route has a budget. The ceiling is the largest whole byte count within 5% above baseline.

Each URL gets a fresh desktop mount with the app router, an empty query cache, a fixed clock and scripted
responses. React Profiler counts commits of the whole mounted tree through the loaded page, including the
Settings redirect and dependent reads, before polling. Searches open directly on results. These counts measure
updates to the tree, independent of how many components render in one commit. Review and justify any increase
in [the budgets](bench/flows.ts) in the same change. The runner never updates them.

## Layout

- `src/api/`: the typed client over `openapi.json`, the query options (one per endpoint, one per shelf of a list)
  and the mutations, which patch what the page can show and mark lists stale without reordering them.
- `src/lib/`: pure helpers the pages share: rarity and grade names and shelves, the status line, a list's search
  params, reasons for a thumb, dates and names.
- `src/components/`: the shell (sidebar, phone header, drawer, slots for the phone's title and bottom bar), the
  phone's gestures (`gestures.ts`: the edge swipe that opens the drawer or goes back, the horizontal swipe that steps
  a sequence a page registers with `lib/steps`; the sheets drag down in `Sheet.tsx`), rows, shelves and list
  controls; `paper/` holds a paper's page: header, open-state notes, ladder, deep card, topic rows, actions and the
  phone's bars.
- `src/deepread/`: the Deep read (`docs/specs/deep-read.md`): its schema and generated types, the two fixture reads,
  and the components that draw one: sections, blocks, claims, tables, diagrams, figures, the rail's contents and the
  phone's chips. They take what the page knows (figure URLs, topic colours, the link to a paper) through `env.tsx`,
  so the paper page (`paper/PaperRead.tsx`) and the render page share them. A read's text fields take `**bold**`,
  `*italic*`, `` `code` ``, `$TeX$` and `[words](https://…)` (`inline.tsx`); anything else shows as written, and no
  field is HTML. Its styles are `deepread.css`, every rule under the read's own classes.
- `public/`: the PWA's manifest, icons and service worker; the manifest's share target lands on `/share`.
- `src/routes/`: one file per page; `src/router.tsx` wires them.
- `src/styles.css`: the look's tokens (light and dark through `light-dark()`, overridable with
  `html[data-theme]`), the faces (self-hosted through Fontsource) and the classes the pages use.

The layout switches from phone to desktop at 56rem (`desk:` in Tailwind, `useDesktop()` in code). Tests run with
vitest and Testing Library on a scripted `fetch` (`src/test/harness.tsx`).

/** TanStack Query options over the typed client: one per endpoint, and one per shelf of a list. */
import { infiniteQueryOptions, queryOptions, type QueryClient, type QueryKey } from "@tanstack/react-query";
import { api, ok, type Schemas } from "./client";
import type { RerunOf, RerunScope } from "@/lib/jobs";
import type { RarityLevel, Shelf } from "@/lib/rarity";
import type { Quality, Run, Session, SessionRow } from "@/lib/settings";
import { sortOf, type ListSearch } from "@/lib/search";
import { addDays, nextSpan } from "@/lib/digests";

/** The shell's summary (the status line, the sidebar's topics, the Settings hints): one read on every page,
 * polled, refreshed on focus and after the owner's own writes that change a count (`refreshSummary`), and never by
 * navigation. Counts only; the pages keep their own reads. Its read runs to its end even when the sidebar is
 * replaced meanwhile (no `signal`, see `listOptions`): the new sidebar does not ask again on mount. */
export const summaryQuery = queryOptions({
  queryKey: ["summary"],
  queryFn: async () => ok(await api.GET("/api/summary")),
  staleTime: 30_000,
  refetchInterval: 60_000,
  // A sidebar mounting (the reading one for the Settings one, the phone's drawer) is navigation, not a reason.
  refetchOnMount: false,
  // Only the data: a refetch that changes nothing re-renders nothing (structural sharing).
  notifyOnChangeProps: ["data"],
});

export const refreshSummary = (qc: QueryClient) => void qc.invalidateQueries({ queryKey: summaryQuery.queryKey });

export const topicsQuery = queryOptions({
  queryKey: ["topics"],
  queryFn: async ({ signal }) => ok(await api.GET("/api/topics", { signal })),
  staleTime: 60_000,
});

/** A paper's page. Its read runs to its end even when its page is left (no `signal`, see `listOptions`): a write on
 * the paper settles the Needs you page from it (`settled`). */
export const paperQuery = (id: string) =>
  queryOptions({
    queryKey: ["paper", id],
    queryFn: async () => ok(await api.GET("/api/papers/{paper_id}", { params: { path: { paper_id: id } } })),
  });

/** The search box's reach beyond the collection: the archive's size, which changes slowly. */
export const searchScopeQuery = queryOptions({
  queryKey: ["search-scope"],
  queryFn: async ({ signal }) => ok(await api.GET("/api/search/scope", { signal })),
  staleTime: 60 * 60_000,
});

/** The class tree, for classifying a paper by hand. */
export const taxonomyQuery = queryOptions({
  queryKey: ["taxonomy"],
  queryFn: async ({ signal }) => ok(await api.GET("/api/settings/taxonomy", { signal })),
  staleTime: 5 * 60_000,
});

/** A shelf's filter: the list's search plus the shelf's own levels or grades. A level filter narrows a Papers
 * shelf to the levels it holds. */
function shelfFilter(search: ListSearch, shelf: Shelf) {
  const chosen: RarityLevel[] | undefined = search.rarity;
  const rarity = shelf.rarity ? shelf.rarity.filter((r) => !chosen?.length || chosen.includes(r)) : chosen;
  return {
    q: search.q,
    rarity: rarity?.length ? rarity : undefined,
    grade: shelf.grade,
    saved: search.saved,
    code: search.code,
    sort: sortOf(search),
  };
}

const loaded = (pages: { rows: unknown[] }[]) => pages.reduce((n, p) => n + p.rows.length, 0);

/** A list keeps its order for the visit (DESIGN.md, "Positions stay put"): never refetched on its own, not on focus,
 * reconnect or the way back from a paper, and kept half an hour after the reader leaves it. Actions patch rows in
 * place or invalidate on purpose; a page load starts afresh. A read hands React Query's `signal` to its fetch, so a
 * read nobody shows any more (an outdated search, a page left before its read landed) is aborted, and asked again
 * only if its page is shown again. The exceptions run to their end: the reads a write reconciles from once they
 * land (a paper, a digest, a Calibrate session), which aborted would hand the write the data from before it, and
 * the shell's summary, which is not asked again on mount. */
const listOptions = { staleTime: Infinity, gcTime: 30 * 60_000, refetchOnWindowFocus: false, refetchOnReconnect: false } as const;

/** A page reached going forward (a link, not Back) is a fresh visit: its cached reads are marked stale, so the page
 * refetches them in the background when shown, its cached rows on screen meanwhile. Only the page gone to: the one
 * left keeps its reads for the way back. The shell's summary is never touched here. */
export function freshVisit(qc: QueryClient, pathname: string) {
  const path = pathname.replace(/\/$/, "") || "/";
  const topic = /^\/topics\/([^/]+)$/.exec(path);
  // A Settings page's reads are keyed by its path under /settings (below): the page gone to is all that is marked,
  // a subpage (a session, a topic's editor) leaves the list it came from. /settings itself opens Overview.
  const settings = /^\/settings(?:\/(.+))?$/.exec(path);
  // The Digest's views, each under its own key (below), and a digest's page; the slide-over on the desktop is a
  // search param on the view, no visit.
  const digest = path === "/" ? "day" : path === "/week" ? "week" : path === "/history" ? "history" : /^\/digests\/\d+$/.test(path) ? path.slice("/digests/".length) : null;
  const key =
    path === "/papers" ? ["papers"] : path === "/topics" ? ["topics"] : topic?.[1] ? ["topic", decodeURIComponent(topic[1])] : settings ? ["settings", settings[1] ? decodeURIComponent(settings[1]) : "overview"] : digest ? ["digest", digest] : null;
  if (key) void qc.invalidateQueries({ queryKey: key, refetchType: "none" });
}

/** One shelf of Papers, loading more as it scrolls. `limit` 1 fetches only the count for a folded shelf. */
export const papersQuery = (search: ListSearch, shelf: Shelf, limit = 50) =>
  infiniteQueryOptions({
    queryKey: ["papers", search, shelf.key, limit],
    queryFn: async ({ pageParam, signal }) =>
      ok(
        await api.GET("/api/papers", {
          signal,
          params: { query: { ...shelfFilter(search, shelf), topic: search.topic, source: "collection", limit, offset: pageParam } },
        }),
      ),
    initialPageParam: 0,
    getNextPageParam: (last, pages) => (loaded(pages) < last.total ? loaded(pages) : undefined),
    placeholderData: (previous) => previous,
    ...listOptions,
  });

/** The papers a search finds outside the collection, on the first page only. */
export const outsideQuery = (q: string | undefined, search: ListSearch) =>
  queryOptions({
    queryKey: ["papers", "outside", q ?? "", sortOf(search)],
    queryFn: async ({ signal }) => ok(await api.GET("/api/papers", { signal, params: { query: { q, source: "outside", sort: sortOf(search), limit: 50 } } })),
    enabled: !!q,
    ...listOptions,
  });

/** One shelf of a topic's page. */
export const topicQuery = (slug: string, search: ListSearch, shelf: Shelf, limit = 50) =>
  infiniteQueryOptions({
    queryKey: ["topic", slug, search, shelf.key, limit],
    queryFn: async ({ pageParam, signal }) =>
      ok(
        await api.GET("/api/topics/{slug}", {
          signal,
          params: { path: { slug }, query: { ...shelfFilter(search, shelf), limit, offset: pageParam } },
        }),
      ),
    initialPageParam: 0,
    getNextPageParam: (last, pages) => (loaded(pages) < last.total ? loaded(pages) : undefined),
    // Rows stay while the filter changes, but never another topic's rows under this topic's name.
    placeholderData: (previous, previousQuery) => (previousQuery?.queryKey[1] === slug ? previous : undefined),
    ...listOptions,
  });

// -- The Digest (DESIGN.md, "Digest") ----------------------------------------------------------------------------

/** A Digest view's read, under `["digest", <view>, ...]`, kept as a list is (`listOptions`): a Day or Week stepped
 * to stays as read for the visit and the way back, and a fresh visit of the view refetches it behind what is shown
 * (`freshVisit`). A digest's own read is under its id, the same on the desktop's slide-over and the phone's page. */
const digestRead = <T,>(key: (string | number)[], queryFn: (ctx: { signal: AbortSignal }) => Promise<T>) => queryOptions({ queryKey: ["digest", ...key], queryFn, ...listOptions });

export const dayQuery = (day: string) => digestRead(["day", day], async ({ signal }) => ok(await api.GET("/api/digests/days/{day}", { signal, params: { path: { day } } })));

/** The week holding `day`. */
export const weekQuery = (day: string) => digestRead(["week", day], async ({ signal }) => ok(await api.GET("/api/digests/weeks/{day}", { signal, params: { path: { day } } })));

/** A digest's own read, run to its end even when its page is left (no `signal`): a refused write restripes from it. */
export const digestQuery = (id: number) => digestRead([String(id)], async () => ok(await api.GET("/api/digests/{digest_id}", { params: { path: { digest_id: id } } })));

/** History, a span of days at a time (`SPAN`), older pages as the reader scrolls until the archive's start. The
 * first page asks for no date, so the server answers back from its own today (the schedule's); each later page
 * goes on from the day before the oldest already read (`nextSpan`), never from the client's today. */
export const historyQuery = (span: number) =>
  infiniteQueryOptions({
    queryKey: ["digest", "history"],
    queryFn: async ({ pageParam, signal }) =>
      ok(await api.GET("/api/digests", { signal, params: { query: pageParam === null ? {} : { until: pageParam, since: addDays(pageParam, -span) } } })),
    initialPageParam: null as string | null,
    getNextPageParam: (_last, pages) => nextSpan(pages),
    ...listOptions,
  });

// -- Settings (DESIGN.md, "Settings") ---------------------------------------------------------------------------

/** A Settings page's read, under the page's own key, `["settings", <its path under /settings>, name]`: refetched
 * in the background on each visit by a link (`freshVisit`), and still for the visit, kept as a list is (`listOptions`:
 * half an hour after the reader leaves it, so Back after a long read finds it): nothing moves under the reader while a
 * page is open or on the way back to it, and a page left keeps its rows whatever its siblings or subpages read
 * meanwhile (two pages reading one endpoint each keep their own copy). What a write settles is patched into the
 * cached page (`settle`, `settleFromPaper`); a write that changes a page invalidates its reads (`settingsReads`). */
const settingsRead = <T,>(page: string, name: string, queryFn: (ctx: { signal: AbortSignal }) => Promise<T>) => queryOptions({ queryKey: ["settings", page, name], queryFn, ...listOptions });

/** The reads of a Settings page and its subpages (`page` and `page/...`), for a write that changes what they show. */
export const settingsReads = (page: string) => ({
  predicate: (q: { queryKey: readonly unknown[] }) => q.queryKey[0] === "settings" && typeof q.queryKey[1] === "string" && (q.queryKey[1] === page || q.queryKey[1].startsWith(`${page}/`)),
});

/** The one way a cached read is patched with what a write settled, whatever read of it is in flight. Three cases:
 * a snapshot exists, and is patched in place (the patch matches rows by their identity) after the read in flight
 * is cancelled, since begun before the write it would land over the patch; the read is the initial one, which the
 * cancel interrupted, and is started again rather than left pending with nothing shown; the read was never asked
 * for (the page not visited), and nothing is fetched for a page nobody shows. */
export async function patchRead<T>(qc: QueryClient, key: QueryKey, patch: (old: T) => T) {
  if (!qc.getQueryState(key)) return;
  await qc.cancelQueries({ queryKey: key, exact: true });
  const old = qc.getQueryData<T>(key);
  if (old !== undefined) qc.setQueryData<T>(key, patch(old));
  else void qc.invalidateQueries({ queryKey: key, exact: true });
}

export const qualityQuery = (page: "needs" | "overview" | "runs") => settingsRead(page, "quality", async ({ signal }) => ok(await api.GET("/api/settings/quality", { signal })));

export const missesQuery = settingsRead("misses", "list", async ({ signal }) => ok(await api.GET("/api/settings/misses", { signal })));

export const sessionsQuery = (page: "calibrate" | "overview") => settingsRead(page, "sessions", async ({ signal }) => ok(await api.GET("/api/settings/calibrate", { signal })));

/** A Calibrate session, run to its end even when its page is left (no `signal`): a write patches the session lists
 * from it (`sessionChanged`). */
export const sessionQuery = (id: number) =>
  settingsRead(`calibrate/${id}`, "session", async () => ok(await api.GET("/api/settings/calibrate/{session_id}", { params: { path: { session_id: id } } })));

export const runsQuery = (page: "overview" | "runs") => settingsRead(page, "runs", async ({ signal }) => ok(await api.GET("/api/settings/runs", { signal })));

export const scheduleQuery = settingsRead("runs", "schedule", async ({ signal }) => ok(await api.GET("/api/settings/schedule", { signal })));

/** The jobs in their groups, for Runs and cost (`page` "runs"), the Jobs page ("runs/jobs") and a topic's editor
 * (`topics/<slug>`, for the re-run it keeps under Not run). */
export const jobsQuery = (page: string) => settingsRead(page, "jobs", async ({ signal }) => ok(await api.GET("/api/jobs", { signal })));

/** The re-run offer for a topic or a class just saved (`of`), for the scopes ticked (and the date range when it is
 * one of them); a class's is read on the Taxonomy page. */
export const rerunOfferQuery = (of: RerunOf, slug: string, scopes: RerunScope[], since: string | null, until: string | null) =>
  queryOptions({
    queryKey: of === "class" ? ["settings", "taxonomy", "rerun-offer", slug, scopes, since, until] : ["settings", `topics/${slug}`, "rerun-offer", scopes, since, until],
    queryFn: async ({ signal }) => ok(await api.GET("/api/jobs/reruns/offer", { signal, params: { query: { ...(of === "class" ? { class: slug } : { topic: slug }), scopes, since, until } } })),
    // Read afresh each time the offer opens: the save it follows changes the counts (keywords) and versions.
    staleTime: 0,
    refetchOnWindowFocus: false,
  });

/** What Overview's Run replay would do: the replay running, or what a new or stopped one leaves to do and costs. */
export const replayOfferQuery = settingsRead("overview", "replay-offer", async ({ signal }) => ok(await api.GET("/api/jobs/replays/offer", { signal })));

export const configQuery = settingsRead("configuration", "config", async ({ signal }) => ok(await api.GET("/api/settings/config", { signal })) as Record<string, unknown>);

/** `page` is "integrations" or an integration's events page, `integrations/<name>`. */
export const integrationsQuery = (page: string) => settingsRead(page, "cards", async ({ signal }) => ok(await api.GET("/api/settings/integrations", { signal })));

/** The tree as a Settings page reads it (`page` is "topics", "taxonomy" or a topic's editor, `topics/<slug>`); the
 * paper's page and the labels elsewhere read `taxonomyQuery`. */
export const settingsTaxonomyQuery = (page: string) => settingsRead(page, "taxonomy", async ({ signal }) => ok(await api.GET("/api/settings/taxonomy", { signal })));

/** How often a read is asked again while a taxonomy edit's papers re-sort. */
export const RESORT_POLL = 2000;

type Stats = Schemas["TaxonomyStats"];
const statsRead = async ({ signal }: { signal: AbortSignal }) => ok(await api.GET("/api/settings/taxonomy/stats", { signal }));
/** Read again every `RESORT_POLL` while any class re-sorts, so its chip clears once it is done. */
const whileResorting = (q: { state: { data?: Stats } }) => (Object.keys(q.state.data?.resorting ?? {}).length ? RESORT_POLL : false);

export const taxonomyStatsQuery = (page: string) => queryOptions({ queryKey: ["settings", page, "stats"], queryFn: statsRead, ...listOptions, refetchInterval: whileResorting });

/** Whether any class's papers are re-sorting. */
export const resortingAny = (stats: Stats | undefined) => Object.keys(stats?.resorting ?? {}).length > 0;

/** The re-sorting status the app shares: a topic page's chip reads it, and the shell's watch reads it after a
 * taxonomy write until the queue is empty (`useResortWatch`). A live status, not a list: read again whenever a view
 * that shows it mounts. */
export const resortingQuery = queryOptions({ queryKey: ["resorting"], queryFn: statsRead, staleTime: 0, refetchOnWindowFocus: false, refetchInterval: whileResorting });

/** How many papers of the last 90 days each of a topic's keywords matches, for the editor. */
export const keywordsQuery = (slug: string, enabled = true) => ({
  ...settingsRead(`topics/${slug}`, "keywords", async ({ signal }) => ok(await api.GET("/api/settings/topics/{slug}/keywords", { signal, params: { path: { slug } } }))),
  enabled,
});

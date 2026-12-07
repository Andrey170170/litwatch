import { createElement, type ReactNode } from "react";
import { renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { PAPER_SHELVES, TOPIC_SHELVES } from "@/lib/rarity";
import { freshClient } from "@/test/harness";
import * as q from "./queries";

/** Every read the app makes but those below, each with a key of its own. */
const search = { q: "sparse autoencoders" };
const reads: [string, { queryKey: readonly unknown[]; initialPageParam?: unknown }][] = [
  ["topics", q.topicsQuery],
  ["search scope", q.searchScopeQuery],
  ["taxonomy", q.taxonomyQuery],
  ["a Papers shelf", q.papersQuery(search, PAPER_SHELVES[0]!)],
  ["the archive", q.outsideQuery(search.q, search)],
  ["a topic shelf", q.topicQuery("mi", search, TOPIC_SHELVES[0]!)],
  ["day", q.dayQuery("2026-11-10")],
  ["week", q.weekQuery("2026-11-10")],
  ["history", q.historyQuery(14)],
  ["quality", q.qualityQuery("needs")],
  ["misses", q.missesQuery],
  ["sessions", q.sessionsQuery("calibrate")],
  ["runs", q.runsQuery("runs")],
  ["schedule", q.scheduleQuery],
  ["jobs", q.jobsQuery("runs")],
  ["rerun offer", q.rerunOfferQuery("topic", "mi", ["keywords"], null, null)],
  ["class rerun offer", q.rerunOfferQuery("class", "mi", ["keywords"], null, null)],
  ["replay offer", q.replayOfferQuery],
  ["config", q.configQuery],
  ["integrations", q.integrationsQuery("integrations")],
  ["settings taxonomy", q.settingsTaxonomyQuery("taxonomy")],
  ["taxonomy stats", q.taxonomyStatsQuery("taxonomy")],
  ["a topic's re-sorting", q.topicResortingQuery("mi")],
  ["keywords", q.keywordsQuery("mi")],
];

describe("a cancelled read", () => {
  it.each(reads)("stops its request: %s", async (_name, options) => {
    // A request that never answers, and tells whether it was aborted.
    const seen: AbortSignal[] = [];
    vi.stubGlobal("fetch", (req: Request) => {
      seen.push(req.signal);
      return new Promise<Response>((_, reject) => req.signal.addEventListener("abort", () => reject(req.signal.reason)));
    });
    const client = freshClient();
    const read = "initialPageParam" in options ? client.fetchInfiniteQuery(options as never) : client.fetchQuery(options as never);
    await vi.waitFor(() => expect(seen).toHaveLength(1));
    await client.cancelQueries({ queryKey: options.queryKey });
    await read.catch(() => {});
    expect(seen[0]!.aborted).toBe(true);
  });
});

/** The reads that run to their end: those a write reconciles from once they land, a paper (`settled`), a digest
 * (a refused write restripes from it) and a Calibrate session (`sessionChanged`); and the shell's summary, which a
 * replaced sidebar does not ask again. */
const kept: [string, { queryKey: readonly unknown[] }][] = [
  ["summary", q.summaryQuery],
  ["paper", q.paperQuery("2610.00001")],
  ["digest", q.digestQuery(7)],
  ["session", q.sessionQuery(3)],
];

describe("a read that runs to its end", () => {
  it.each(kept)("lands even when its page is left: %s", async (_name, options) => {
    let land!: () => void;
    const seen: AbortSignal[] = [];
    vi.stubGlobal("fetch", (req: Request) => {
      seen.push(req.signal);
      return new Promise<Response>((r) => (land = () => r(new Response(JSON.stringify({ landed: true }), { headers: { "content-type": "application/json" } }))));
    });
    // The app's client keeps a read nobody shows (the harness's drops it at once).
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) => createElement(QueryClientProvider, { client }, children);
    const page = renderHook(() => useQuery(options as never), { wrapper });
    await vi.waitFor(() => expect(seen).toHaveLength(1));
    page.unmount();
    land();
    await vi.waitFor(() => expect(client.getQueryData(options.queryKey)).toEqual({ landed: true }));
    expect(seen[0]!.aborted).toBe(false);
  });
});

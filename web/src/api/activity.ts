import { infiniteQueryOptions, queryOptions, type QueryClient } from "@tanstack/react-query";
import { underWay } from "@/lib/jobs";
import { api, ApiError, ok, type Schemas } from "./client";

export type ActivityView = Schemas["ActivityGroup"]["category"] | "all";
export const ACTIVITY_POLL = 10_000;
const cached = { staleTime: ACTIVITY_POLL, gcTime: 30 * 60_000 } as const;

export const attentionQuery = queryOptions({
  queryKey: ["activity", "count"],
  queryFn: async ({ signal }) => ok(await api.GET("/api/activity/attention", { signal })),
  ...cached,
  refetchInterval: ACTIVITY_POLL,
});

/** Served from process-local counters, even while reads that need Postgres are waiting. */
export const pressureQuery = queryOptions({
  queryKey: ["activity", "pressure"],
  queryFn: async ({ signal }) => ok(await api.GET("/api/activity/pressure", { signal })),
  ...cached,
  refetchInterval: ACTIVITY_POLL,
});

const active = (g: Schemas["ActivityGroup"]) => g.active > 0 || underWay(g.job);

export const activityQuery = (view: ActivityView | "attention") => infiniteQueryOptions({
  queryKey: ["activity", "list", view],
  queryFn: async ({ signal, pageParam }) => ok(await api.GET("/api/activity", { signal, params: { query: { view, cursor: pageParam } } })),
  initialPageParam: null as string | null,
  getNextPageParam: (last) => last.next_cursor,
  ...cached,
  refetchInterval: (q) => view === "attention" || q.state.data?.pages.some((p) => p.groups.some(active)) ? ACTIVITY_POLL : 60_000,
});

export const groupQuery = (key: string, failed: boolean) => infiniteQueryOptions({
  queryKey: ["activity", "group", key, failed],
  queryFn: async ({ signal, pageParam }) => ok(await api.GET("/api/activity/groups/{key}", { signal, params: { path: { key }, query: { failed, cursor: pageParam } } })),
  initialPageParam: null as string | null,
  getNextPageParam: (last) => last.next_cursor,
  ...cached,
  refetchInterval: (q) => q.state.data?.pages[0] && active(q.state.data.pages[0].group) ? ACTIVITY_POLL : false,
});

export const passesQuery = (work_id: number) => infiniteQueryOptions({
  queryKey: ["activity", "passes", work_id],
  queryFn: async ({ signal, pageParam }) => ok(await api.GET("/api/activity/nights/{work_id}/passes", { signal, params: { path: { work_id }, query: { cursor: pageParam } } })),
  initialPageParam: null as string | null,
  getNextPageParam: (last) => last.next_cursor,
  ...cached,
  refetchInterval: ({ state }) => {
    if (state.error instanceof ApiError && state.error.status === 404) return false;
    if (state.status === "error") return ACTIVITY_POLL;
    const pages = state.data?.pages;
    if (pages?.some((p) => p.night_open || p.passes.some((row) =>
      row.work_status === "running" || row.work_status === "pending" ||
      row.pass_state === "running" || row.pass_state === "ready" || row.pass_state === "awaiting_text"
    ))) return ACTIVITY_POLL;
    // A later night can retry a failed pass without changing this night's work.
    return pages?.some((p) => p.passes.some((row) => row.pass_state === "failed")) ? 60_000 : false;
  },
});

export const itemQuery = (work_id: number, before_attempt?: number, before_event?: string) => queryOptions({
  queryKey: ["activity", "item", work_id, before_attempt, before_event],
  queryFn: async ({ signal }) => ok(await api.GET("/api/activity/items/{work_id}", { signal, params: { path: { work_id }, query: { before_attempt, before_event } } })),
  ...cached,
  refetchInterval: ({ state }) => {
    if (before_attempt != null || before_event != null) return false;
    if (state.error instanceof ApiError && state.error.status === 404) return false;
    // The recorder can flush a final diagnostic after the item ends.
    return state.data?.history.state === "ended" && !state.data.digest_wait?.active ? 60_000 : ACTIVITY_POLL;
  },
});

/** Cancel even an initial read before refetching. Its snapshot may predate an action or a conflict. */
export async function activityChanged(qc: QueryClient) {
  const filter = { queryKey: ["activity"] };
  await qc.cancelQueries(filter);
  await qc.invalidateQueries(filter);
}

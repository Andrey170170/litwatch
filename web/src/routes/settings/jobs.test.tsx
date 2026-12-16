import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { itemQuery } from "@/api/activity";
import type { Schemas } from "@/api/client";
import { freshClient, json, renderApp, scriptFetch, viewport, type Call } from "@/test/harness";

const at = "2026-12-14T09:00:00Z";
const incident = { work_id: 42, kind: "nightly:analyse", code: "failures", age: 420 };
const nightGroup: Schemas["ActivityGroup"] = {
  key: "night:41", category: "nights", kind: "nightly", needs_you: false, day: "2026-12-14", zone: "UTC", at, total: 7, active: 2,
  failed: 1, recovered: false, incident, job: null, integration: null, work_id: 41, unknown_charges: 0, cost: 2.87,
};
const dayGroup: Schemas["ActivityGroup"] = {
  ...nightGroup, key: "day:2026-12-14:link-check", category: "background", kind: "link check", total: 3,
  active: 0, failed: 1, cost: 0, work_id: null, incident: null,
};
const activityItem: Schemas["ActivityItem"] = {
  work_id: 41, kind: "nightly", state: "pending", outcome: null, submitted_at: at, ended_at: null,
  progress: {}, attempts: 3, failures: 1, wait_reason: "children", recovered_at: null, incident: null,
  cost: 0, unknown_charges: 0, paper_id: null, pass_id: null,
};
const night: Schemas["NightActivity"] = {
  night_id: 41, active: false, steps: [
    { name: "intake", item: null, status: "omitted", reason: "Disabled for this run" },
    { name: "classify", item: { ...activityItem, work_id: 44, kind: "nightly:classify", state: "ended", outcome: "done", progress: { classified: 1128 } }, status: "done", reason: null },
    { name: "analyse", item: { ...activityItem, work_id: 42, kind: "nightly:analyse", wait_reason: "pool_timeout", recovered_at: at, incident }, status: "pending", reason: null },
    { name: "grade", item: null, status: "upcoming", reason: null },
    { name: "passes", item: null, status: "done", reason: null },
    { name: "digests", item: null, status: "withheld", reason: "Judging incomplete" },
  ],
  cutoff: "2026-12-14T09:30:00Z", wait_began: at, waited_seconds: 0, left: 0, pass_count: 2,
};
const detail: Schemas["ItemDetail"] = {
  history: {
    work_id: 42, kind: "command:publications", parent_id: null, run_id: null, state: "pending",
    submitted_at: at, not_before: at, started_at: at, ended_at: null, outcome: null, cost: "99.00",
    progress: { classified: 0 }, progress_at: at, wait_reason: "pool_timeout", deadline: null,
    consecutive_failures: 1, failure_since: at, recovered_at: null, attempts: 3, failures: 1,
    interruptions: 0, queue_seconds: 0, running_seconds: 2.4, run_ids: [], expired: 1, omitted: 0,
    missing: 0, details: [],
  },
  group_key: dayGroup.key, job_id: null, pass_id: null, paper_id: null, error: null, incident, cost: null,
  unknown_charges: 0, possible_gap: false, needs_you: false, can_cancel: true, cancelling: false, events: [], next_attempt: null, next_event: null,
};
const base = {
  "GET /api/summary": {
    status: { state: "quiet" }, topics: [],
    settings: { waiting: 0, misses: 0, topics: 0, classes: 0, spent: 0, budget: 0, failing: [] },
  },
  "GET /api/activity/attention": 0,
  "GET /api/activity/pressure": { waiters: 0, oldest_seconds: 0, dropped: 0 },
};
const feed = (groups: Schemas["ActivityGroup"][] = [], next_cursor: string | null = null) => ({ groups, next_cursor });
const params = ({ url }: Call) => new URL(url, "http://test").searchParams;
const apiGroup = (key: string) => `GET /api/activity/groups/${encodeURIComponent(key)}`;

it("shows Jobs and its grouped count in phone Settings and redirects the old URL", async () => {
  viewport(false);
  const calls = scriptFetch({ ...base, "GET /api/activity/attention": 2, "GET /api/activity": feed() });
  const { router } = renderApp("/settings");
  const link = await screen.findByRole("link", { name: "Jobs, 2 need attention" });
  expect(link).toHaveAttribute("href", "/settings/jobs");
  await act(async () => router.navigate({ to: "/settings/runs/jobs" }));
  expect(await screen.findByRole("heading", { name: "Jobs", level: 1 })).toBeInTheDocument();
  expect(router.state.location.pathname).toBe("/settings/jobs");
  expect(calls.filter((c) => c.url.startsWith("/api/activity?")).map((c) => params(c).get("view")).sort()).toEqual(["all", "attention"]);
  expect(calls.some((c) => c.url === "/api/jobs" || c.url === "/api/settings/schedule")).toBe(false);
});

it("shows every nightly step, pages linked passes, and restores list filter, page, scroll and focus", async () => {
  viewport(true);
  const calls = scriptFetch({
    ...base,
    "GET /api/activity": (call: Call) => {
      const p = params(call);
      if (p.get("view") === "attention") return feed();
      return p.has("cursor") ? feed([nightGroup]) : feed([], "time|opaque");
    },
    [apiGroup(nightGroup.key)]: { group: nightGroup, items: [activityItem], night, next_cursor: null },
    "GET /api/activity/nights/41/passes": (call: Call) => params(call).has("cursor")
      ? { passes: [{ pass_id: 7, work_id: 43, paper_id: "2612.00001", dispatched: false, waited: true }], next_cursor: null }
      : { passes: [{ pass_id: 7, work_id: 45, work_status: "failed", pass_state: "ready", paper_id: "2612.00001", dispatched: true, waited: true }], next_cursor: "7:45" },
  });
  const { router } = renderApp("/settings/jobs?view=nights");
  fireEvent.click(await screen.findByRole("button", { name: "More activity" }));
  const link = await screen.findByRole("link", { name: /^Nightly ·/ });
  expect(params(calls.find((c) => c.url.includes("cursor="))!).get("cursor")).toBe("time|opaque");
  screen.getByRole("main").scrollTop = 180;
  fireEvent.scroll(screen.getByRole("main"));
  fireEvent.click(link);
  expect(await screen.findByRole("heading", { name: "Nightly steps" })).toBeInTheDocument();
  expect(within(screen.getByRole("complementary")).getByRole("link", { name: "Jobs", current: "page" })).toHaveAttribute("href", "/settings/jobs");
  expect(screen.getByRole("list").children).toHaveLength(6);
  expect(screen.getByText("Omitted")).toBeVisible();
  expect(screen.getByText("Upcoming")).toBeVisible();
  expect(screen.queryByText("Recovered")).toBeNull();
  expect(screen.getByText("Withheld")).toBeVisible();
  expect(screen.getByText(/cutoff.*0 ms waited · 0 left/)).toBeVisible();
  expect(calls.find((c) => c.url.includes("/groups/"))?.url).not.toContain("failed=true");
  fireEvent.click(screen.getByRole("link", { name: /Full-text passes · 2/ }));
  expect(await screen.findByText("Dispatched")).toBeVisible();
  expect(screen.getByText("Work · Failed")).toBeVisible();
  expect(screen.getByText("Pass now · Ready")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "More passes" }));
  await waitFor(() => expect(screen.getAllByRole("link", { name: /^Pass #7/ })).toHaveLength(2));
  expect(screen.getAllByRole("link", { name: /^Pass #7/ }).map((el) => el.getAttribute("href"))).toEqual(["/settings/jobs/items/45", "/settings/jobs/items/43"]);
  await act(async () => router.history.back());
  expect(await screen.findByRole("link", { name: /Full-text passes · 2/ })).toHaveFocus();
  // The original row remounts farther down after the cached list changes.
  const position = vi.spyOn(HTMLAnchorElement.prototype, "getBoundingClientRect")
    .mockReturnValue(new DOMRect(0, 56, 100, 20));
  await act(async () => router.history.back());
  const returned = await screen.findByRole("link", { name: /^Nightly ·/ });
  expect(returned).toHaveFocus();
  expect(router.state.location.search).toMatchObject({ view: "nights" });
  await waitFor(() => expect(screen.getByRole("main").scrollTop).toBe(236));
  position.mockRestore();
  expect(calls.filter((c) => params(c).get("view") === "nights")).toHaveLength(2);
});

it("opens a small group in place on Failed and keeps All expanded after inspecting an item", async () => {
  viewport(true);
  const failed = { ...activityItem, kind: dayGroup.kind, work_id: 42, state: "ended", outcome: "failed" };
  const clean = { ...failed, work_id: 40, outcome: "done", cost: null };
  const calls = scriptFetch({
    ...base,
    "GET /api/activity": (c: Call) => feed(params(c).get("view") === "attention" ? [] : [dayGroup]),
    [apiGroup(dayGroup.key)]: (c: Call) => ({ group: dayGroup, items: params(c).get("failed") === "true" ? [failed] : [failed, clean], night: null, next_cursor: null }),
    "GET /api/activity/items/42": { ...detail, can_cancel: false },
  });
  const { router } = renderApp("/settings/jobs?view=background");
  fireEvent.click(await screen.findByRole("button", { name: /^Release link checks/ }));
  expect(await screen.findByRole("button", { name: "Failed · 1" })).toHaveAttribute("aria-pressed", "true");
  expect(screen.queryByRole("link", { name: /#40/ })).toBeNull();
  expect(calls.find((c) => c.url.includes("/groups/"))?.url).toContain("failed=true");
  fireEvent.click(screen.getByRole("button", { name: "All · 3" }));
  expect(await screen.findByRole("link", { name: /#40/ })).toBeVisible();
  fireEvent.click(screen.getByRole("link", { name: /#42/ }));
  expect(await screen.findByRole("heading", { name: "Publications" })).toBeVisible();
  await act(async () => router.history.back());
  await waitFor(() => expect(screen.getByRole("link", { name: /#42/ })).toHaveFocus());
  expect(screen.getByRole("button", { name: "All · 3" })).toHaveAttribute("aria-pressed", "true");
  expect(screen.getByRole("button", { name: /^Release link checks/ })).toHaveAttribute("aria-expanded", "true");
});

it("defaults a direct link to a large failed group to Failed and pages its All view", async () => {
  viewport(true);
  const group = { ...dayGroup, total: 91 };
  const item = (work_id: number, outcome: string) => ({ ...activityItem, kind: group.kind, work_id, state: "ended", outcome });
  const read = apiGroup(group.key);
  const calls = scriptFetch({
    ...base,
    [read]: (c: Call) => {
      const p = params(c);
      const failed = p.get("failed") === "true";
      const second = p.get("cursor") === "20";
      return { group, items: failed ? [item(42, "failed")] : [item(second ? 12 : 20, "done")], night: null, next_cursor: failed || second ? null : "20" };
    },
  });
  renderApp(`/settings/jobs/groups/${encodeURIComponent(group.key)}`);
  expect(await screen.findByRole("link", { name: /#42/ })).toBeVisible();
  expect(screen.getByRole("button", { name: "Failed · 1" })).toHaveAttribute("aria-pressed", "true");
  expect(screen.queryByRole("link", { name: /#20/ })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "All · 91" }));
  expect(await screen.findByRole("link", { name: /#20/ })).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "More work items" }));
  expect(await screen.findByRole("link", { name: /#12/ })).toBeVisible();
  expect(params(calls.find((c) => c.url.includes("cursor="))!).get("cursor")).toBe("20");
});

it("polls an active group to recovery and clears its alert and sidebar count", async () => {
  viewport(true);
  vi.useFakeTimers();
  try {
    let recovered = false;
    const calls = scriptFetch({
      ...base,
      "GET /api/activity/attention": () => recovered ? 0 : 1,
      "GET /api/activity": (c: Call) => {
        if (!recovered) return feed([nightGroup]);
        return params(c).get("view") === "attention" ? feed() : feed([{ ...nightGroup, active: 0, failed: 0, incident: null, recovered: true }]);
      },
    });
    await act(async () => { renderApp("/settings/jobs"); });
    await act(async () => { await vi.advanceTimersByTimeAsync(30); });
    const alert = screen.getByRole("region", { name: "Needs attention" });
    const history = screen.getByRole("region", { name: "Activity" });
    expect(within(alert).getByText(/Repeated failures/)).toBeVisible();
    expect(screen.getByRole("link", { name: /Jobs.*1 needs attention/ })).toBeVisible();
    expect(within(history).queryByRole("link", { name: /^Nightly/ })).toBeNull();
    recovered = true;
    await act(async () => { await vi.advanceTimersByTimeAsync(10_050); });
    expect(within(alert).getByText("Nothing needs attention.")).toBeVisible();
    expect(within(history).getByText("Recovered")).toBeVisible();
    expect(screen.getByRole("link", { name: "Jobs", current: "page" })).toBeVisible();
    const reads = calls.filter((c) => params(c).get("view") === "all").length;
    await act(async () => { await vi.advanceTimersByTimeAsync(10_050); });
    expect(calls.filter((c) => params(c).get("view") === "all")).toHaveLength(reads);
  } finally {
    vi.useRealTimers();
  }
});

it("shows a partial read failure as retryable while the history is available", async () => {
  viewport(true);
  let fail = true;
  scriptFetch({
    ...base,
    "GET /api/activity": (c: Call) => params(c).get("view") !== "attention" ? feed([dayGroup]) : fail ? json("Unavailable", 503) : feed(),
  });
  renderApp("/settings/jobs");
  const alert = await screen.findByRole("region", { name: "Needs attention" });
  expect(await within(alert).findByText(/Could not load/)).toBeVisible();
  expect(await screen.findByRole("button", { name: /^Release link checks/ })).toBeVisible();
  fail = false;
  fireEvent.click(within(alert).getByRole("button", { name: "Try again" }));
  expect(await within(alert).findByText("Nothing needs attention.")).toBeVisible();
});

it("shows database pressure and diagnostic loss even when the activity reads are unavailable", async () => {
  viewport(true);
  scriptFetch({
    ...base,
    "GET /api/activity/attention": json("Unavailable", 503),
    "GET /api/activity/pressure": { waiters: 17, oldest_seconds: 12.5, dropped: 3 },
    "GET /api/activity": () => json("Unavailable", 503),
  });
  renderApp("/settings/jobs");
  const alert = await screen.findByRole("region", { name: "Needs attention" });
  expect(await within(alert).findByText("Database connection pressure")).toBeVisible();
  expect(within(alert).getByText("17 requests waiting · oldest 13 s")).toBeVisible();
  expect(within(alert).getByText("3 diagnostic events dropped since the service started.")).toBeVisible();
  expect(within(alert).queryByText("Nothing needs attention.")).toBeNull();
  expect(await within(alert).findByText(/Could not load work that needs attention/)).toBeVisible();
});

it("shows item cost and pages attempts and gate events independently", async () => {
  viewport(true);
  const attempt = (n: number): Schemas["Attempt"] => ({
    attempt: n, service_error: n === 1 ? "Invalid Brief" : null, queued_at: at, due_at: at, eligible_at: at, admitted_after: "lane", started_at: at,
    batch_until: null, provider_until: null, ended_at: at, outcome: "retry", reason: "pool_timeout", next_at: at,
  });
  const event = (id: number, operation: string): Schemas["ActivityEvent"] => ({
    id, at, gate: "database", operation, outcome: "failed", duration_ms: 2400, attempt: 3, detail: {},
  });
  scriptFetch({
    ...base,
    "GET /api/activity/items/42": (c: Call) => {
      const p = params(c);
      return {
        ...detail,
        history: { ...detail.history, progress: { service_failures: 1 }, details: p.get("before_attempt") === "2" ? [attempt(1)] : [attempt(2), attempt(3)] },
        events: p.get("before_event") === `${at}|11` ? [event(10, "connect")] : [event(11, "checkout")],
        next_attempt: p.has("before_attempt") ? null : 2,
        next_event: p.has("before_event") ? null : `${at}|11`,
      };
    },
  });
  renderApp("/settings/jobs/items/42");
  expect(await screen.findByText("Cost unknown")).toBeVisible();
  expect(screen.queryByText("$99.00")).toBeNull();
  const attempts = screen.getByRole("region", { name: "Attempts" });
  const events = screen.getByRole("region", { name: "Gate events" });
  expect(within(attempts).getAllByText(/^Attempt #/).map((el) => el.textContent)).toEqual(["Attempt #2", "Attempt #3"]);
  fireEvent.click(within(attempts).getByRole("button", { name: "Older attempts" }));
  expect(await within(attempts).findByText("Attempt #1")).toBeVisible();
  expect(within(attempts).getByText("Invalid Brief")).toBeVisible();
  expect(within(attempts).getByText(/1 attempt with a service failure/)).toBeVisible();
  expect(within(events).getByText("Database · Checkout")).toBeVisible();
  fireEvent.click(within(events).getByRole("button", { name: "Older gate events" }));
  expect(await within(events).findByText("Database · Connect")).toBeVisible();
  expect(within(attempts).getByText("Attempt #1")).toBeVisible();
});

it("keeps the known part of spend and explains evidence gaps on a completed night", async () => {
  viewport(false);
  scriptFetch({
    ...base,
    "GET /api/activity/items/41": {
      ...detail, incident: null, cost: 0.25, unknown_charges: 1, possible_gap: true,
      history: { ...detail.history, work_id: 41, kind: "nightly", state: "ended", outcome: "done" },
      can_cancel: false, error: "No digests written", digest_wait: night,
    },
  });
  renderApp("/settings/jobs/items/41");
  expect(await screen.findByText("At least $0.25 · 1 unknown charge")).toBeVisible();
  expect(screen.getByText("Failed")).toBeVisible();
  expect(screen.getByText(/History may be incomplete/)).toBeVisible();
  expect(screen.getByText(/cutoff.*0 ms waited · 0 left/)).toBeVisible();
  expect(screen.getByRole("link", { name: /Recorded full-text passes/ })).toHaveAttribute("href", "/settings/jobs/nights/41/passes");
});

it("confirms cancellation, then replaces a stale outcome even with an older read still in flight", async () => {
  viewport(true);
  const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValue(true);
  let resolveOldRead!: (data: Schemas["ItemDetail"]) => void;
  const oldRead = new Promise<Schemas["ItemDetail"]>((resolve) => { resolveOldRead = resolve; });
  let ended = false;
  let reads = 0;
  const calls = scriptFetch({
    ...base,
    "GET /api/activity/items/42": () => {
      reads++;
      if (ended) return { ...detail, history: { ...detail.history, state: "ended", outcome: "done", ended_at: at }, can_cancel: false, incident: null, cost: 0 };
      return reads > 1 ? oldRead : detail;
    },
    "POST /api/activity/items/42/cancel": () => {
      ended = true;
      return json({ detail: "Command already ended" }, 409);
    },
  });
  const client = freshClient();
  renderApp("/settings/jobs/items/42", client);
  const button = await screen.findByRole("button", { name: "Cancel work" });
  fireEvent.click(button);
  expect(calls.some((c) => c.method === "POST")).toBe(false);
  await act(async () => { void client.invalidateQueries({ queryKey: itemQuery(42).queryKey }); });
  await waitFor(() => expect(reads).toBe(2));
  fireEvent.click(button);
  expect(await screen.findByText("Command already ended")).toBeVisible();
  expect(await screen.findByText("$0.00")).toBeVisible();
  await act(async () => { resolveOldRead(detail); });
  expect(screen.getByText("Done")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Cancel work" })).toBeNull();
  expect(calls.filter((c) => c.method === "POST").map((c) => c.url)).toEqual(["/api/activity/items/42/cancel"]);
  confirm.mockRestore();
});

it("keeps the night cost split visible on the phone and links by work ID", async () => {
  viewport(false);
  scriptFetch({
    ...base,
    "GET /api/settings/quality": { cost: [] },
    "GET /api/settings/schedule": { enabled: false, jobs: [] },
    "GET /api/settings/runs": [{ id: 8, work_id: 41, kind: "nightly", started_at: at, cost: "9.10", after_cost: "6.23", counts: { classified: 400 } }],
    "GET /api/jobs": { not_run: [], running: [], failed: [], done: [] },
  });
  renderApp("/settings/runs");
  expect(await screen.findByText("$2.87 in the run · $6.23 after it")).toBeVisible();
  const link = screen.getByRole("link", { name: /14 Dec/ });
  expect(decodeURIComponent(link.getAttribute("href")!)).toBe("/settings/jobs/groups/night:41");
});

it("keeps a finished Text passes item's digest wait current until its parent settles", async () => {
  viewport(true);
  vi.useFakeTimers();
  try {
    let reads = 0;
    scriptFetch({
      ...base,
      "GET /api/activity/items/42": () => {
        const active = ++reads === 1;
        return {
          ...detail, can_cancel: false, incident: null,
          history: { ...detail.history, kind: "nightly:passes", state: "ended", outcome: "done" },
          digest_wait: { ...night, active, next_check: active ? at : null, left: active ? 4 : 0, waited_seconds: active ? null : 120 },
        };
      },
    });
    await act(async () => { renderApp("/settings/jobs/items/42"); });
    await act(async () => { await vi.advanceTimersByTimeAsync(30); });
    expect(screen.getByText(/4 left.*next check/)).toBeVisible();
    await act(async () => { await vi.advanceTimersByTimeAsync(10_050); });
    expect(screen.getByText(/2 min waited · 0 left/)).toBeVisible();
    await act(async () => { await vi.advanceTimersByTimeAsync(10_050); });
    expect(reads).toBe(2);
  } finally {
    vi.useRealTimers();
  }
});

it("recovers the pass list after an outage and follows a later retry on a closed night", async () => {
  viewport(true);
  vi.useFakeTimers();
  try {
    let reads = 0;
    scriptFetch({
      ...base,
      "GET /api/activity/nights/41/passes": () => {
        if (++reads === 1) return json("Unavailable", 503);
        return {
          night_open: false, next_cursor: null,
          passes: [{ pass_id: 7, work_id: 45, work_status: "failed", pass_state: reads === 2 ? "failed" : "ready" }],
        };
      },
    });
    await act(async () => { renderApp("/settings/jobs/nights/41/passes"); });
    await act(async () => { await vi.advanceTimersByTimeAsync(30); });
    expect(screen.getByText("Try again")).toBeVisible();
    await act(async () => { await vi.advanceTimersByTimeAsync(10_050); });
    expect(screen.getByText("Pass now · Failed")).toBeVisible();
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(reads).toBe(3);
    expect(screen.getByText("Work · Failed")).toBeVisible();
    expect(screen.getByText("Pass now · Ready")).toBeVisible();
  } finally {
    vi.useRealTimers();
  }
});

it("receives a late diagnostic on a finished item without inventing a digest wait", async () => {
  viewport(false);
  vi.useFakeTimers();
  try {
    let flushed = false;
    scriptFetch({
      ...base,
      "GET /api/activity/items/42": () => ({
        ...detail, incident: null, can_cancel: false,
        history: { ...detail.history, kind: "nightly", state: "ended", outcome: "done" },
        digest_wait: { ...night, active: false, wait_began: null, waited_seconds: null, left: null },
        events: flushed ? [{ id: 1, at, gate: "database", operation: "checkout", outcome: "failed", duration_ms: 5000, detail: {} }] : [],
      }),
    });
    await act(async () => { renderApp("/settings/jobs/items/42"); });
    await act(async () => { await vi.advanceTimersByTimeAsync(30); });
    expect(screen.queryByText("Digest wait for text passes")).toBeNull();
    expect(screen.getByText(/Digest cutoff/)).toBeVisible();
    expect(screen.getByText("No gate events retained on this page.")).toBeVisible();
    flushed = true;
    await act(async () => { await vi.advanceTimersByTimeAsync(60_050); });
    expect(screen.getByText("Database · Checkout")).toBeVisible();
  } finally {
    vi.useRealTimers();
  }
});

it("shows the known spend and the unknown charge beside the job ceiling", async () => {
  viewport(false);
  const group: Schemas["ActivityGroup"] = {
    ...dayGroup, key: "job:3", category: "jobs", kind: "replay", cost: 0.25, unknown_charges: 1,
    job: { key: "job:3", id: 3, kind: "replay", state: "stopped", papers: 1, done: 0, cost: 0.25, ceiling: 5, at, actions: [], scopes: [] },
  };
  scriptFetch({ ...base, "GET /api/activity": feed([group]) });
  renderApp("/settings/jobs?view=jobs");
  expect(await screen.findByText(/At least \$0.25 of \$5.00 · 1 unknown charge/)).toBeVisible();
});

it("links to Needs you from a pass waiting on text without an error", async () => {
  viewport(true);
  scriptFetch({
    ...base,
    "GET /api/activity/items/42": {
      ...detail, incident: null, can_cancel: false, pass_id: 7, needs_you: true,
      history: { ...detail.history, kind: "fulltext", wait_reason: "poll" },
    },
  });
  renderApp("/settings/jobs/items/42");
  const summary = (await screen.findByText("Pass")).closest<HTMLElement>(".activity-note")!;
  expect(within(summary).getByRole("link", { name: /Needs you/ })).toHaveAttribute("href", "/settings/needs");
});

it("keeps publication errors visible without guessing the final state of each digest", async () => {
  const group = { ...nightGroup, active: 0, incident: null };
  const progress = { digests_written: 14, digests_failed: 1, service_failures: 1 };
  const item = { ...activityItem, work_id: 43, kind: "nightly:digests", progress, state: "ended", outcome: "done", wait_reason: null };
  scriptFetch({
    ...base,
    "GET /api/activity": (c: Call) => feed(params(c).get("view") === "attention" ? [] : [group]),
    [apiGroup(group.key)]: { group, items: [activityItem], night: { ...night, steps: [{ name: "digests", status: "done", item }] }, next_cursor: null },
    "GET /api/activity/items/43": { ...detail, incident: null, can_cancel: false, history: { ...detail.history, ...item } },
  });
  renderApp("/settings/jobs?view=nights");
  fireEvent.click(await screen.findByRole("link", { name: /Nightly .*1 with errors/ }));
  expect(await screen.findByText(/14 digests written · 1 failed publication attempt/)).toBeVisible();
  expect(screen.getByText("Done")).toBeVisible();
  expect(screen.queryByText("Recovered")).toBeNull();
  fireEvent.click(screen.getByRole("link", { name: "Digests" }));
  expect(await screen.findByRole("heading", { name: "Digests" })).toBeVisible();
  expect(screen.getByText(/1 failed publication attempt/)).toBeVisible();
  expect(screen.getByText("Done")).toBeVisible();
  expect(screen.queryByText("Recovered")).toBeNull();
});

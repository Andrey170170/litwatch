import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { expect, it } from "vitest";
import { activityQuery, attentionQuery, pressureQuery } from "@/api/activity";
import type { Schemas } from "@/api/client";
import { freshClient, json, renderApp, scriptFetch, viewport, type Call } from "@/test/harness";

const summary = {
  status: { state: "quiet", papers: 0 }, topics: [],
  settings: { waiting: 0, misses: 0, topics: 0, classes: 0, spent: 0, budget: 0, failing: [] },
};
const quiet = { waiters: 0, oldest_seconds: 0, dropped: 0 };
const pressure = { waiters: 17, oldest_seconds: 12.5, dropped: 3 };
const feed = (groups: Schemas["ActivityGroup"][] = [], next_cursor: string | null = null) => ({ groups, next_cursor });
const unavailable = "Jobs, database connection pressure, attention count unavailable";

function deferredCount() {
  let resolve!: (value: number) => void;
  const promise = new Promise<number>((done) => { resolve = done; });
  return { promise, resolve };
}

it("shows the desktop pressure badge while durable reads fail and shares the pressure read with Jobs", async () => {
  viewport(true);
  const calls = scriptFetch({
    "GET /api/summary": summary,
    "GET /api/activity/attention": json("Unavailable", 503),
    "GET /api/activity/pressure": pressure,
    "GET /api/activity": json("Unavailable", 503),
  });
  const client = freshClient();
  renderApp("/settings/jobs", client);
  const alert = await screen.findByRole("region", { name: "Needs attention" });
  expect(await within(alert).findByText("3 diagnostic events dropped since the service started.")).toBeVisible();
  await waitFor(() => expect(client.getQueryState(attentionQuery.queryKey)?.status).toBe("error"));
  const link = await screen.findByRole("link", { name: unavailable });
  expect(within(link).getByText("1+")).toHaveClass("hot");
  expect(link).not.toHaveTextContent("dropped");
  expect(calls.filter((call) => call.url === "/api/activity/pressure")).toHaveLength(1);
});

it("shows pressure in phone Settings before the first durable count returns", async () => {
  viewport(false);
  const count = deferredCount();
  let live = pressure;
  scriptFetch({
    "GET /api/summary": summary,
    "GET /api/activity/attention": () => count.promise,
    "GET /api/activity/pressure": () => live,
  });
  const client = freshClient();
  renderApp("/settings", client);
  try {
    const link = await screen.findByRole("link", { name: unavailable });
    expect(within(link).getByText("Database connection pressure · Count unavailable")).toHaveClass("hot");
    expect(client.getQueryState(attentionQuery.queryKey)?.fetchStatus).toBe("fetching");
  } finally {
    await act(async () => count.resolve(2));
  }
  expect(await screen.findByRole("link", { name: "Jobs, 3 need attention" })).toBeVisible();

  live = { ...quiet, dropped: 3 };
  await act(async () => { await client.invalidateQueries({ queryKey: pressureQuery.queryKey }); });
  expect(await screen.findByRole("link", { name: "Jobs, 2 need attention" })).toBeVisible();
});

it("marks the badge partial while a cached durable count is waiting to refresh", async () => {
  viewport(true);
  const count = deferredCount();
  let reread = false;
  scriptFetch({
    "GET /api/summary": summary,
    "GET /api/activity/attention": () => reread ? count.promise : 2,
    "GET /api/activity/pressure": pressure,
    "GET /api/activity": feed(),
  });
  const client = freshClient();
  renderApp("/settings/jobs", client);
  expect(await screen.findByRole("link", { name: "Jobs, 3 need attention" })).toBeVisible();

  reread = true;
  await act(async () => { void client.invalidateQueries({ queryKey: attentionQuery.queryKey }); });
  try {
    const link = await screen.findByRole("link", { name: unavailable });
    expect(within(link).getByText("1+")).toHaveClass("hot");
  } finally {
    await act(async () => count.resolve(0));
  }
  expect(await screen.findByRole("link", { name: "Jobs, 1 needs attention" })).toBeVisible();
});

const nightly = (id: number): Schemas["ActivityGroup"] => {
  const day = `2026-12-${id}`;
  return {
    key: `night:${id}`, category: "nights", kind: "nightly", needs_you: false, day, zone: "UTC", at: `${day}T09:00:00Z`,
    total: 1, active: 0, failed: 0, recovered: false, incident: null, job: null, integration: null,
    work_id: id, cost: null, unknown_charges: 0,
  };
};

it("inserts refreshed groups at their server positions while loaded rows keep their order and focus", async () => {
  viewport(true);
  const newest = nightly(15);
  const first = nightly(14);
  const middle = nightly(13);
  const second = nightly(12);
  const third = nightly(11);
  const oldest = nightly(10);
  let refreshed = false;
  scriptFetch({
    "GET /api/summary": summary,
    "GET /api/activity/attention": 0,
    "GET /api/activity/pressure": quiet,
    "GET /api/activity": ({ url }: Call) => {
      const p = new URL(url, "http://test").searchParams;
      if (p.get("view") === "attention") return feed();
      if (p.get("cursor") === "before-third") return feed([oldest]);
      if (p.get("cursor") === "before-middle") return feed([first, third, oldest]);
      // Existing work can gain a newer activity timestamp without changing its identity.
      const moved = { ...second, at: "2026-12-14T10:00:00Z" };
      return refreshed ? feed([newest, moved, middle], "before-middle") : feed([first, second, third], "before-third");
    },
  });
  const client = freshClient();
  renderApp("/settings/jobs?view=nights", client);
  const history = within(await screen.findByRole("region", { name: "Activity" }));
  const links = () => history.getAllByRole("link", { name: /^Nightly ·/ });
  const href = (group: Schemas["ActivityGroup"]) => `/settings/jobs/groups/${encodeURIComponent(group.key)}`;
  const order = () => links().map((link) => link.getAttribute("href"));
  const more = await history.findByRole("button", { name: "More activity" });
  expect(order()).toEqual([first, second, third].map(href));
  fireEvent.click(more);
  await waitFor(() => expect(order()).toEqual([first, second, third, oldest].map(href)));

  const opener = links()[1]!;
  const main = screen.getByRole("main");
  opener.focus();
  main.scrollTop = 180;
  refreshed = true;
  await act(async () => { await client.invalidateQueries({ queryKey: activityQuery("nights").queryKey }); });
  await waitFor(() => expect(links()).toHaveLength(6));
  expect(order()).toEqual([newest, first, middle, second, third, oldest].map(href));
  expect(links()[3]).toBe(opener);
  expect(opener).toHaveFocus();
  expect(main.scrollTop).toBe(180);
});

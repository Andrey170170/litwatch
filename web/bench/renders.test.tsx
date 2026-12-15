import { act, cleanup, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { freshClient, renderApp, scriptFetch, viewport } from "@/test/harness";
import { flows } from "./flows";
import { responses } from "./responses";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  sessionStorage.clear();
});

it.each(flows)("$path", async ({ path, ready, rows, commits }) => {
  vi.useFakeTimers({ now: new Date("2026-10-14T10:00:00Z") });
  viewport(true);
  const calls = scriptFetch(responses);
  const client = freshClient();
  let count = 0;
  await act(async () => {
    renderApp(path, client, () => { count++; });
  });

  // Drain the scripted responses and any dependent reads one frame at a time. No background polls.
  let before;
  do {
    before = count;
    await act(async () => { await vi.advanceTimersByTimeAsync(16); });
  } while (count !== before && count <= commits);
  console.log(`${path} React commits: ${count} / ${commits}`);
  expect(count).toBeGreaterThan(0);
  expect(count).toBeLessThanOrEqual(commits);
  expect(client.isFetching()).toBe(0);
  for (const q of client.getQueryCache().findAll({ type: "active" })) {
    expect(q.state.status, q.queryHash).toBe("success");
  }
  expect(screen.queryByText(ready)).toBeInTheDocument();
  if (rows !== undefined) {
    expect(document.querySelectorAll("[data-paper]")).toHaveLength(rows);
    const search = new URL(path, location.origin).searchParams;
    for (const { url } of calls) {
      const request = new URL(url, location.origin);
      if (request.pathname === "/api/papers") expect(request.searchParams.get("q")).toBe(search.get("q"));
    }
  }
});

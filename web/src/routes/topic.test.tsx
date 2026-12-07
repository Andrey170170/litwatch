import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { json, renderApp, scriptFetch, viewport } from "@/test/harness";

const topic = { slug: "mi", name: "Mech interp", depth: "focus", monogram: "MI", colour: "#f3e600", status: "active", subject: "Circuits." };
const counts = { legendary: 2, epic: 5, rare: 14, uncommon: 61, common: 188, unrated: 0 };
const grades = { must_read: 7, relevant: 14, adjacent: 61, none: 100, ungraded: 88 };
const row = (id: string, title: string) => ({
  id,
  title,
  authors: ["A. Author"],
  published: "2026-10-13",
  gist: null,
  rarity: "epic",
  badges: [{ ...topic, grade: "must_read", rarity: "epic" }],
  saved: false,
  facets: null,
});

afterEach(() => sessionStorage.clear());

describe("A topic page", () => {
  it("shows the chip while papers re-sort through a class under it, whose standing it shows", async () => {
    viewport(true);
    const interp = { slug: "interp", name: "Interpretability", description: "How models work inside.", parent: null, threshold: null };
    const mi = { slug: "mi", name: "Mech interp", description: "Circuits and features.", parent: "interp", threshold: null };
    let stats = 0;
    const calls = scriptFetch({
      "GET /api/topics": [],
      "GET /api/topics/interp": { topic: { ...topic, slug: "interp", name: "Interpretability", depth: "area" }, rows: [], total: 0, counts, grades },
      "GET /api/settings/taxonomy": { classes: [interp, mi], topics: [] },
      "GET /api/settings/taxonomy/stats": () => ({ members: {}, thresholds: {}, topic_revisions: {}, resorting: ++stats === 1 ? { mi: 2 } : {}, resort_failing: null }),
    });
    renderApp("/topics/interp");
    expect(await screen.findByText("re-sorting")).toHaveClass("st", "running");
    const shelves = () => calls.filter((c) => c.url.startsWith("/api/topics/interp")).length;
    const before = shelves();
    await waitFor(() => expect(screen.queryByText("re-sorting")).toBeNull(), { timeout: 4000 });
    await waitFor(() => expect(shelves()).toBeGreaterThan(before));
  });

  it("is read again at once after a taxonomy write, and shows a topic moved away as gone", async () => {
    viewport(true);
    const mi = { slug: "mi", name: "Mech interp", description: "Circuits and features.", parent: null, threshold: null };
    let moved = false;
    const calls = scriptFetch({
      "GET /api/topics": [],
      "GET /api/topics/mi": () => (moved ? json({ detail: "no such topic" }, 404) : { topic, rows: [], total: 0, counts, grades }),
      "GET /api/settings/taxonomy": { classes: [mi], topics: [] },
      "GET /api/settings/taxonomy/stats": { members: {}, thresholds: { mi: 0.5 }, topic_revisions: {}, resorting: {}, resort_failing: null },
      "PUT /api/settings/classes/mi": { taxonomy_class: { ...mi, name: "Mechanistic interp" }, resorting: 0 },
      "GET /api/jobs/reruns/offer": { topic: { slug: "mi", name: "Mech interp", revision: 2 }, rows: [], papers: 0, estimate: null, missing: [], unpriced: [], ceiling: 5 },
    });
    // Its reads kept as the app keeps them, for the way back.
    const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    const { router } = renderApp("/topics/mi", client);
    await waitFor(() => expect(document.querySelector(".thead .h1")).toHaveTextContent("Mech interp"));
    const shelves = () => calls.filter((c) => c.method === "GET" && c.url.startsWith("/api/topics/mi")).length;
    const before = shelves();
    await router.navigate({ to: "/settings/$page", params: { page: "taxonomy" } });
    await userEvent.click(await screen.findByRole("button", { name: /^Mech interp/ }));
    const name = screen.getByRole("textbox", { name: "Name" });
    await userEvent.clear(name);
    await userEvent.type(name, "Mechanistic interp");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await screen.findByText("Saved. It applies to papers classified from now on.");
    moved = true; // as if the write had moved its topic to another class
    router.history.back();
    expect(await screen.findByText("No such topic.")).toBeInTheDocument();
    expect(shelves()).toBeGreaterThan(before);
  });

  it("shows the re-sorting chip while papers re-sort through a class above it, then reads its shelves again", async () => {
    viewport(true);
    const interp = { slug: "interp", name: "Interpretability", description: "How models work inside.", parent: null, threshold: null };
    const mi = { slug: "mi", name: "Mech interp", description: "Circuits and features.", parent: "interp", threshold: null };
    let stats = 0;
    const calls = scriptFetch({
      "GET /api/topics": [],
      "GET /api/topics/mi": { topic, rows: [], total: 0, counts, grades },
      "GET /api/settings/taxonomy": { classes: [interp, mi], topics: [] },
      "GET /api/settings/taxonomy/stats": () => ({ members: {}, thresholds: {}, topic_revisions: {}, resorting: ++stats === 1 ? { interp: 4 } : {}, resort_failing: null }),
    });
    renderApp("/topics/mi");
    expect(await screen.findByText("re-sorting")).toHaveClass("st", "running");
    const shelves = () => calls.filter((c) => c.url.startsWith("/api/topics/mi")).length;
    const before = shelves();
    await waitFor(() => expect(screen.queryByText("re-sorting")).toBeNull(), { timeout: 4000 });
    await waitFor(() => expect(shelves()).toBeGreaterThan(before));
  });

  it("counts the papers under the rarity filter, not the whole topic", async () => {
    viewport(true);
    scriptFetch({
      "GET /api/topics": [],
      "GET /api/topics/mi": { topic, rows: [], total: 0, counts, grades },
    });
    renderApp("/topics/mi?rarity=rare");
    expect(await screen.findByText("14 papers")).toBeInTheDocument();
    expect(screen.queryByText("270 papers")).toBeNull();
  });

  it("keeps the page and its rows when a later page of the first shelf fails", async () => {
    viewport(true);
    vi.stubGlobal(
      "IntersectionObserver",
      class {
        constructor(private cb: (entries: { isIntersecting: boolean }[]) => void) {}
        observe() {
          this.cb([{ isIntersecting: true }]);
        }
        disconnect() {}
      },
    );
    const many = Array.from({ length: 50 }, (_, i) => row(`2610.${String(i).padStart(5, "0")}`, `Must ${i}`));
    scriptFetch({
      "GET /api/topics": [],
      "GET /api/topics/mi": ({ url }) => {
        const q = new URL(url, "http://x").searchParams;
        if (q.get("grade") !== "must_read") return { topic, rows: [], total: 0, counts, grades };
        if (q.get("offset") === "0") return { topic, rows: many, total: 51, counts, grades };
        return json({ detail: "gone" }, 500);
      },
    });
    renderApp("/topics/mi");
    const top = await screen.findByRole("region", { name: "Must read" });
    expect(await within(top).findByText(/Could not load more/)).toBeInTheDocument();
    expect(screen.getByText("Circuits.")).toBeInTheDocument();
    expect(within(top).getAllByRole("link")).toHaveLength(50);
    expect(screen.queryByText("No such topic.")).toBeNull();
  });

  it("says when there is no such topic", async () => {
    viewport(true);
    scriptFetch({
      "GET /api/topics": [],
      "GET /api/topics/nope": json({ detail: "not found" }, 404),
    });
    renderApp("/topics/nope");
    expect(await screen.findByText("No such topic.")).toBeInTheDocument();
  });
});

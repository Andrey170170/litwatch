import type { Schemas } from "@/api/client";
import { jobActivity, jobFixtures } from "@/test/jobs";
import type { Call, Responder } from "@/test/harness";

// The mounted route tests' cases with two full open shelves and one saved result.
const topic: Schemas["Badge"] = { slug: "mi", name: "Mech interp", depth: "focus", monogram: "MI", colour: "#f3e600" };
const counts = { legendary: 0, epic: 50, rare: 50, uncommon: 0, common: 0, unrated: 0 };
const rows = Array.from({ length: 100 }, (_, i) => {
  const rarity = i < 50 ? "epic" : "rare";
  return {
    id: `2610.${String(i + 1).padStart(5, "0")}`, title: `Circuit study ${i + 1}`, saved: i === 0,
    authors: ["A. Author"], published: "2026-10-13", rarity, gist: "Traces leave steps out.",
    badges: [{ ...topic, grade: i < 50 ? "must_read" : "relevant", rarity }],
    facets: { contribution: "method", releases_code: true, releases_weights: false },
  } satisfies Schemas["Row"];
});
const first = rows[0]!;

function papers({ url }: Call): Schemas["Papers"] {
  const params = new URL(url, "http://test").searchParams;
  if (params.get("source") === "outside") {
    return { rows: [], total: 0, counts: { ...counts, epic: 0, rare: 0 },
      outside: [{ id: "2610.00101", title: "Circuit study from the archive", source: "archive" }] };
  }
  const saved = params.get("saved") === "true";
  const levels = params.getAll("rarity");
  const hits = rows.filter((row) => levels.includes(row.rarity) && (!saved || row.saved));
  return { rows: hits, total: hits.length, counts: saved ? { ...counts, epic: 1, rare: 0 } : counts };
}

const day = "2026-10-14";
const at = "2026-10-14T03:00:00Z";

export const responses: Record<string, Responder> = {
  "GET /api/summary": {
    today: day, topics: [topic],
    status: { state: "quiet", papers: 2500, judging_failed: 0, awaiting_classification: 0, analysis_failed: 0, ungraded: 0, fulltext_failed: 0, digests_failed: 0 },
    settings: { waiting: 0, misses: 0, topics: 1, classes: 1, spent: 1.5, budget: 20, failing: [] },
  } satisfies Schemas["Summary"],
  [`GET /api/digests/days/${day}`]: {
    day, released: true, digests: [{
      id: 7, topic, period: "day", day, state: "written", best_rarity: "epic", gist: "Two measurement papers.", more: 0,
      counts: { papers: 2, picks: 0, central: 1, related: 1, must_read: 1, updated: 0 },
      papers: [first, rows[50]!].map(({ id, title, gist, rarity }) => ({ id, title, gist, rarity, role: "listed", revision: 1, set_aside: false })),
    }],
  } satisfies Schemas["Day"],
  "GET /api/topics": [{ depth: "focus", topics: [{
    ...topic, status: "active", subject: "Circuits.", papers: rows.length, saved: 1, counts, newest_must_read: first,
  }] }] satisfies Schemas["TopicGroup"][],
  "GET /api/search/scope": { archive_papers: 3_141_592 },
  "GET /api/papers": papers,
  [`GET /api/papers/${first.id}`]: {
    ...first, abstract: "We study circuits.", version: 1, revision: 1, in_collection: true, stored: true, next_run: false,
    arxiv_url: `https://arxiv.org/abs/${first.id}`, pdf_url: `https://arxiv.org/pdf/${first.id}`, source_url: `https://arxiv.org/e-print/${first.id}`,
    gist: { text: first.gist, source: "full_text" }, weight: { weight: "solid", reason: "r", source: "full_text" },
    brief: { id: 1, text: "The brief, from the full text.", revision: 1, arxiv_version: 1, source: "latex", written_at: at },
    topics: [{ topic, fit: "central", grade: "must_read", rarity: "epic", missed: false }],
    publication_by_owner: false, card_requestable: true, finding_links: false, links_findable: true, process_now: false,
  } satisfies Schemas["Paper"],
  "GET /api/jobs": jobFixtures.jobs,
  ...jobActivity(() => jobFixtures.jobs),
  "GET /api/activity/attention": 1,
  "GET /api/activity/pressure": { waiters: 0, oldest_seconds: 0, dropped: 0 },
  "GET /api/settings/schedule": jobFixtures.schedule,
  "GET /api/settings/runs": [{
    id: 6, kind: "nightly", started_at: at, finished_at: "2026-10-14T04:00:00Z", cost: "0.20", after_cost: "0",
    counts: { classified: 2500, graded: 1200, digests_written: 2 }, fetched: 2500, inserted: 2500, updated: 0,
  }] satisfies Schemas["NightRun"][],
  "GET /api/settings/calibrate": [],
  "GET /api/settings/quality": {
    night: { run: 6, splits: [], awaiting_classification: [], analysis_failed: [], ungraded: [], fulltext: [], digests: [], deep_notes: [] },
    cost: [{ provider: "example", spent: 1.5, projected: 4, budget: 20, over: false }], deep: { attempts: 0, list_cost: 0, unknown: 0 },
    calibration: [], matters_no_topic: [], collected: [], reactions: [],
  } satisfies Schemas["Quality"],
  "GET /api/jobs/replays/offer": { spent: 0, ceiling: 5, labels: {}, unpriced: [], papers: 0, pairs: 0, left_out: 0, estimate: 0 } satisfies Schemas["ReplayOffer"],
};

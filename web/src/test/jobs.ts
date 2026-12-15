import type { Schemas } from "@/api/client";

const at = (h: number) => `2026-10-22T${String(h).padStart(2, "0")}:00:00Z`;
const base = { kind: "process" as const, scopes: [], pass_id: null, papers: 1, done: 0, cost: null, error: null, actions: [] };
const offered: Schemas["Job"] = { ...base, key: "job:5", id: 5, state: "offered", paper: { id: "2610.00005", title: "An offered paper" }, at: at(8), actions: ["run", "tonight", "discard"] };
const running: Schemas["Job"] = { ...base, key: "job:6", id: 6, state: "running", paper: { id: "2610.00006", title: "A running paper" }, at: at(11) };
const card: Schemas["Job"] = { ...base, key: "card:9", id: null, pass_id: 9, kind: "deep", state: "failed", paper: { id: "2610.00009", title: "A card that failed" }, error: "no valid card", at: at(10), actions: ["again"] };
const done: Schemas["Job"] = { ...base, key: "job:3", id: 3, state: "done", done: 1, cost: 0.04, paper: { id: "2610.00003", title: "A processed paper" }, at: at(9) };
const jobs = { not_run: [offered], running: [running], failed: [card], done: [done] };
const schedule = { enabled: true, zone: "UTC", jobs: [] };

export const jobFixtures = { at, base, offered, running, card, jobs, schedule };

/** Project the existing owner-job fixtures onto the paginated activity contract. */
export function jobActivity(read: () => Record<keyof Schemas["Jobs"], unknown[]>) {
  const groups = () => {
    const jobs = read() as Schemas["Jobs"];
    return [...jobs.not_run, ...jobs.running, ...jobs.failed, ...jobs.done].map((job): Schemas["ActivityGroup"] => ({
      key: job.key, category: "jobs", kind: job.kind, day: job.at.slice(0, 10), zone: schedule.zone, at: job.at,
      total: 0, active: 0, failed: 0, recovered: false, incident: null, needs_you: job.key === card.key && job.state === "failed", job, integration: null,
      work_id: null, unknown_charges: 0, cost: job.cost ?? null,
    }));
  };
  return {
    "GET /api/activity": ({ url }: { url: string }) => {
      const view = new URL(url, "http://test").searchParams.get("view");
      return { groups: groups().filter((g) => view !== "attention" || g.job?.state === "offered" || g.job?.state === "stopped"), next_cursor: null };
    },
  };
}

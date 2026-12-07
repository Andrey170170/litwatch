/** The run status in the wordmark (DESIGN.md, "Run status"): what it says, its colour, and the Settings page it opens. */
import type { Schemas } from "@/api/client";

export type RunStatus = Schemas["RunStatus"];
/** `tone` is also the link's class beside `.st`: a name no other rule in styles.css uses (`.over` is the slide-over). */
export type StatusLine = { text: string; tone: "ok" | "running" | "failed" | "unjudged" | "budget"; page: "overview" | "needs" | "runs"; title: string };

/** Papers, text passes and digests waiting on the owner after a failure: counted on the status line. */
export function problems(s: RunStatus): number {
  return s.awaiting_classification + s.analysis_failed + s.ungraded + s.fulltext_failed + s.digests_failed;
}

/** Failed outranks running, running outranks papers last night's judging failed on (too few to withhold its digests,
 * not yet stopped), which outrank over budget; nothing before the first run, unless something waits on the owner
 * already (a digest written by hand can fail before the first night). */
export function statusLine(s: RunStatus): StatusLine | null {
  if (s.state === "failed")
    return { text: "run failed", tone: "failed", page: "needs", title: s.error ? `Last night's run failed: ${s.error}` : "Last night's run failed" };
  const n = problems(s);
  if (n) return { text: `${n} failed`, tone: "failed", page: "needs", title: `${n} waiting on you after a failure · open Needs you` };
  if (s.state === "none") return null;
  if (s.state === "running") {
    const total = s.papers + (s.waiting ?? 0);
    return { text: `${s.papers}/${total}`, tone: "running", page: "overview", title: `Tonight's run: ${s.papers} of ${total} papers read` };
  }
  const unjudged = s.judging_failed;
  if (unjudged)
    return { text: `${s.papers} · ${unjudged} not judged`, tone: "unjudged", page: "runs", title: `Last night's judging failed on ${unjudged} ${unjudged === 1 ? "paper" : "papers"} · open Runs and cost` };
  if ((s.over_budget ?? []).length)
    return { text: `${s.papers} · $ over`, tone: "budget", page: "runs", title: `${(s.over_budget ?? []).join(", ")} projected over budget · open Runs and cost` };
  return { text: String(s.papers), tone: "ok", page: "overview", title: `${s.papers} papers read last night · all quiet` };
}

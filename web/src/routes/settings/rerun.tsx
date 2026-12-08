/** The re-run offer (DESIGN.md, "The re-run offer"): after a topic or a class is saved (`of`), in place of Save and
 * Cancel, the spec's scoped re-runs as rows to tick, each with its papers and estimate, a ceiling, then Not now and
 * Run. Nothing runs by itself: Not now keeps the re-run under Jobs' Not run. A class's re-run classifies its papers
 * again, then grades them for every topic they reach. Jobs opens it too, as a stale class re-run's Try again, ticked
 * with that re-run's scopes and dates (`scopes`, `since`, `until`). */
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { RESORT_POLL, rerunOfferQuery, scheduleQuery } from "@/api/queries";
import { useRerun } from "@/api/mutations";
import { CLASS_SCOPES, ceilingOf, dayIn, FIRST_SCOPES, type RerunOf, type RerunScope, runLabel, SCOPES } from "@/lib/jobs";
import { usd } from "@/lib/settings";
import { Failed } from "./parts";

type Ticked = { scopes?: RerunScope[]; since?: string | null; until?: string | null };

export function RerunOffer({ of = "topic", slug, line, onDone, ...ticked }: { of?: RerunOf; slug: string; line: string; onDone: () => void } & Ticked) {
  const zone = useQuery(scheduleQuery).data?.zone;
  const [scopes, setScopes] = useState<RerunScope[]>(ticked.scopes?.length ? ticked.scopes : FIRST_SCOPES);
  // The date range: the last 30 days in the schedule's zone until the owner picks others.
  const [since, setSince] = useState<string | null>(ticked.since ?? null);
  const [until, setUntil] = useState<string | null>(ticked.until ?? null);
  const range = { since: since ?? dayIn(zone, 30), until: until ?? dayIn(zone) };
  const [typed, setTyped] = useState("$5.00");
  const ceiling = ceilingOf(typed);
  const dated = scopes.includes("range");
  const offer = useQuery({
    ...rerunOfferQuery(of, slug, scopes, dated ? range.since : null, dated ? range.until : null),
    placeholderData: (previous) => previous,
    // While the save's papers re-sort, the counts read their old standing: read again until they are done.
    refetchInterval: (q) => (q.state.data?.resorting ? RESORT_POLL : false),
  });
  const run = useRerun();
  const o = offer.data;
  const rows = new Map(o?.rows.map((r) => [r.scope, r]));
  const rowsOf = of === "class" ? CLASS_SCOPES : SCOPES;
  const toggle = (s: RerunScope) => setScopes((on) => (on.includes(s) ? on.filter((x) => x !== s) : rowsOf.map(([k]) => k).filter((k) => k === s || on.includes(k))));
  const send = (go: boolean) =>
    ceiling != null &&
    run.mutate(
      { ...(of === "class" ? { class: slug } : { topic: slug }), scopes, since: dated ? range.since : null, until: dated ? range.until : null, ceiling, run: go },
      { onSuccess: onDone },
    );
  // Run and Not now need a scope that names some paper (the counts read for the ticks shown, not ones cached
  // before the save while they are read again or after that read failed) and a ceiling; with none named, Not now
  // only puts the offer away. While the topic's or class's papers re-sort, the counts are not final: Run waits for
  // them, and Not now reads Close and only puts the offer away.
  const resorting = !!o?.resorting;
  const read = !!o && offer.isSuccess && offer.fetchStatus === "idle" && !run.isPending && !resorting;
  const ready = read && o.papers > 0 && ceiling != null;
  const empty = (read && o.papers === 0) || resorting;
  return (
    <div className="offer">
      <div className="oh">{line}</div>
      <div className="nsub">Re-run it now on:</div>
      {rowsOf.map(([scope, label, aside]) => {
        const on = scopes.includes(scope);
        const row = rows.get(scope);
        return (
          <div key={scope}>
            <button className={`ofr${on ? " on" : ""}`} role="checkbox" aria-checked={on} onClick={() => toggle(scope)}>
              <span className="box" aria-hidden>
                {on ? "✓" : ""}
              </span>
              <span className="ol">
                {label}
                {aside && <span className="faint"> · {aside}</span>}
              </span>
              <span className="mono">{row ? row.papers.toLocaleString("en") : "–"}</span>
              <span className="mono faint">{row?.estimate != null ? `≈ ${usd(row.estimate)}` : "–"}</span>
            </button>
            {scope === "range" && on && (
              <div className="ofd">
                <input type="date" className="tin sm mono" aria-label="From" value={range.since} max={range.until} onChange={(e) => e.target.value && setSince(e.target.value)} />
                <span className="faint">to</span>
                <input type="date" className="tin sm mono" aria-label="To" value={range.until} min={range.since} onChange={(e) => e.target.value && setUntil(e.target.value)} />
              </div>
            )}
          </div>
        );
      })}
      <Failed q={offer} what="the re-run's counts" />
      {resorting && <div className="ofn">Re-sorting the {of}'s papers: the counts are read again once it is done.</div>}
      {of === "class" && <div className="ofn">The estimate is of classifying them again; the gradings that brings share the ceiling.</div>}
      {o && o.missing.length > 0 && <div className="ofn">No estimate: {o.missing.join(", ")} has no calls to go by yet.</div>}
      {o && o.unpriced.length > 0 && <div className="ofn">No price bound, so not sent under a ceiling: {o.unpriced.join("; ")}.</div>}
      <div className="nact">
        <label className="faint ofc">
          Stop at
          <input className="tin sm mono" value={typed} onChange={(e) => setTyped(e.target.value)} aria-label="Stop at" aria-invalid={ceiling == null} />
        </label>
        <span className="sp" />
        <button className="btn" disabled={!ready && !empty} onClick={() => (empty ? onDone() : send(false))}>
          {resorting ? "Close" : "Not now"}
        </button>
        <button className="btn pri" disabled={!ready} title={ceiling == null ? "The ceiling is an amount in dollars" : undefined} onClick={() => send(true)}>
          {runLabel(o)}
        </button>
      </div>
    </div>
  );
}

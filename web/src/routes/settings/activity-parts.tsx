import type { UseQueryResult } from "@tanstack/react-query";
import { useLayoutEffect, useRef, type MouseEvent, type ReactNode } from "react";
import { Link, useLocation } from "@tanstack/react-router";
import type { Schemas } from "@/api/client";
import { Back } from "@/components/Shell";
import { Fill } from "@/components/slots";
import { dateTime, plural } from "@/lib/format";
import { usd } from "@/lib/settings";
import { Failed } from "./parts";
import "./jobs.css";

const places = new Map<string, { href: string; rowTop: number }>();

export function JobsScreen({ title, sub, ready = true, children }: { title: string; sub?: ReactNode; ready?: boolean; children: ReactNode }) {
  const { href, pathname, state } = useLocation();
  const key = state.__TSR_key ?? href;
  const root = useRef<HTMLDivElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const arrived = useRef(false);
  useLayoutEffect(() => {
    if (!ready || arrived.current) return;
    arrived.current = true;
    const saved = places.get(key);
    const page = root.current;
    if (!page) return;
    const restore = () => {
      if (!saved) return false;
      const opener = [...page.querySelectorAll("a")].find((a) => a.getAttribute("href") === saved.href);
      if (!opener) return false;
      places.delete(key);
      const focused = document.activeElement;
      if (focused === document.body || focused === heading.current) {
        opener.focus({ preventScroll: true });
        const scroller = page.closest("main");
        // Adjust the anchor after the router restores its saved scroll offset.
        requestAnimationFrame(() => {
          if (scroller && document.activeElement === opener) {
            scroller.scrollTop += opener.getBoundingClientRect().top - saved.rowTop;
          }
        });
      }
      return true;
    };
    if (restore()) return;
    if (document.activeElement === document.body) heading.current?.focus({ preventScroll: true });
    if (!saved) return;
    // An expanded group's cached rows can mount after the outer list.
    const observer = new MutationObserver(() => {
      if (restore()) observer.disconnect();
    });
    observer.observe(page, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, [key, ready]);

  function leave(e: MouseEvent<HTMLDivElement>) {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || !(e.target instanceof Element)) return;
    const opener = e.target.closest("a");
    const href = opener?.getAttribute("href");
    if (!opener || !href?.startsWith("/") || href.split("?")[0] === pathname) return;
    places.set(key, { href, rowTop: opener.getBoundingClientRect().top });
    if (places.size > 12) places.delete(places.keys().next().value!);
  }

  return (
    <div ref={root} className="setpg activity" onClickCapture={leave}>
      <Fill name="title"><span className="t">{title}</span></Fill>
      <Back />
      <div className="sethd">
        <div>
          <h1 className="h1" ref={heading} tabIndex={-1}>{title}</h1>
          {sub && <p className="tsub">{sub}</p>}
        </div>
      </div>
      {children}
    </div>
  );
}

export function ActivityLoad({ q, what }: { q: Pick<UseQueryResult, "isError" | "isPending" | "refetch"> & { isFetchNextPageError?: boolean }; what: string }) {
  if (q.isError && !q.isFetchNextPageError) return <Failed q={q} what={what} />;
  return q.isPending ? <p className="loadmore" role="status">Loading…</p> : null;
}

export function More({ q, label }: { q: { hasNextPage: boolean; isFetching: boolean; isFetchingNextPage: boolean; isFetchNextPageError: boolean; fetchNextPage: () => unknown }; label: string }) {
  if (!q.hasNextPage) return null;
  return <button className="btn activity-more" disabled={q.isFetching} onClick={() => void q.fetchNextPage()}>
    {q.isFetchingNextPage ? "Loading…" : q.isFetchNextPageError ? `Retry loading ${label.toLowerCase()}` : label}
  </button>;
}

const names: Record<string, string> = {
  nightly: "Nightly",
  intake: "Intake",
  classify: "Classify",
  analyse: "Analyse",
  grade: "Grade",
  passes: "Text passes",
  digests: "Digests",
  fulltext: "Full-text passes",
  links: "Release links",
  "link check": "Release link checks",
  deliver: "Deliveries",
  deep: "Deep cards",
  settle: "Re-sorting",
  telemetry: "Telemetry retention",
  pool_timeout: "Database connection timeout",
  queued: "Queued",
  lane: "Lane capacity",
  hold: "Resource held",
  need: "Prerequisite",
  poll: "Scheduled check",
  provider: "Provider wait",
  children: "Child work",
};

export function activityName(s: string): string {
  const name = s.replace(/^nightly:|^command:/, "");
  return names[name] ?? name.replaceAll("_", " ").replace(/^./, (c) => c.toUpperCase());
}

export function duration(seconds: number): string {
  if (seconds < 1) return `${Math.round(seconds * 1000)} ms`;
  if (seconds < 60) return `${Math.round(seconds)} s`;
  const minutes = Math.floor(seconds / 60);
  return minutes < 60 ? `${minutes} min` : `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
}

export const costText = (cost: number | null, unknown = 0) =>
  cost == null ? "Cost unknown" : unknown ? `At least ${usd(cost)} · ${plural(unknown, "unknown charge")}` : usd(cost);
export const validWorkId = (id: string) => /^\d+$/.test(id) && Number.isSafeInteger(Number(id)) && Number(id) > 0;

export function IncidentLine({ incident }: { incident: Schemas["Incident"] }) {
  const reason = ({ stalled: "Suspected stall", failures: "Repeated failures", archive: "Repeated archive failures", queued: "Waiting to start" } as Record<string, string>)[incident.code] ?? activityName(incident.code);
  return <span className="badt">{reason}{incident.code !== "blocked" && ` · ${duration(incident.age)}`}</span>;
}

export const progressText = (progress: Record<string, number>) =>
  Object.entries(progress).filter(([k]) => k !== "service_failures").map(([k, n]) =>
    k === "digests_failed" ? plural(n, "failed publication attempt") : `${n.toLocaleString()} ${k.replaceAll("_", " ")}`
  ).join(" · ");

export const itemState = (state: string, outcome: string | null) =>
  activityName(state === "ended" ? outcome ?? "ended" : state);

export function WorkLink({ id, children }: { id: number; children: ReactNode }) {
  return <Link className="activity-link" to="/settings/jobs/items/$id" params={{ id: String(id) }}>{children}</Link>;
}

export function ItemRow({ item }: { item: Schemas["ActivityItem"] }) {
  const state = itemState(item.state, item.outcome);
  return (
    <li className="activity-item">
      <div>
        <WorkLink id={item.work_id}>{activityName(item.kind)} <span className="faint mono">#{item.work_id}</span></WorkLink>
        <div className="activity-meta">
          {item.wait_reason && item.state !== "ended" ? `Waiting · ${activityName(item.wait_reason)} · ` : ""}
          {plural(item.attempts, "attempt")}{item.failures > 0 ? ` · ${plural(item.failures, "failure")}` : ""}
          {!!item.progress.service_failures && ` · ${plural(item.progress.service_failures, "attempt")} with a service failure`}
          {item.paper_id ? ` · ${item.paper_id}` : ""}
        </div>
        {progressText(item.progress) && <div className="activity-meta">{progressText(item.progress)}</div>}
        {item.incident && <div className="activity-meta"><IncidentLine incident={item.incident} /></div>}
      </div>
      <div className="activity-item-status">
        <span className={item.outcome === "failed" ? "badt" : undefined}>{state}</span>
        {item.recovered_at && !item.incident && item.outcome !== "failed" && <span className="activity-recovered">Recovered</span>}
        <span className="activity-meta mono">{costText(item.cost, item.unknown_charges)}</span>
      </div>
    </li>
  );
}

export function WaitInfo({ night }: { night: Schemas["DigestWait"] }) {
  if (night.wait_began == null) {
    return night.cutoff ? <p className="activity-meta">Digest cutoff {dateTime(night.cutoff)}</p> : null;
  }
  return (
    <div className="activity-note">
      <strong>Digest wait for text passes</strong>
      <div className="activity-meta">
        Began {dateTime(night.wait_began)}
        {night.cutoff && ` · cutoff ${dateTime(night.cutoff)}`}
        {night.waited_seconds != null && ` · ${duration(night.waited_seconds)} waited`}
        {night.checked_at && ` · last checked ${dateTime(night.checked_at)}`}
        {night.left != null && ` · ${night.left} left`}
        {night.next_check && ` · next check ${dateTime(night.next_check)}`}
        {night.drain_until && night.left && night.left > 0 ? ` · drain limit ${dateTime(night.drain_until)}` : null}
      </div>
    </div>
  );
}

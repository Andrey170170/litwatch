import { useMemo, useState } from "react";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { activityQuery, groupQuery, passesQuery, pressureQuery, type ActivityView } from "@/api/activity";
import type { Schemas } from "@/api/client";
import { dateTime, fullDate, plural, rowDate } from "@/lib/format";
import { jobKind } from "@/lib/jobs";
import { settingsJobGroupRoute, settingsJobsRoute, settingsNightPassesRoute } from "@/router";
import { WaitInfo, ActivityLoad, activityName, costText, duration, IncidentLine, ItemRow, JobsScreen, More, progressText, validWorkId, WorkLink } from "./activity-parts";
import { Failed, PaperLink } from "./parts";
import { JobRow } from "./runs";

type Group = Schemas["ActivityGroup"];
type Filter = "all" | "failed";
const views: Record<ActivityView, string> = { all: "All work", jobs: "My jobs", nights: "Nights", background: "Background" };

function groupTitle(g: Group) {
  if (g.category === "nights") return `Nightly · ${rowDate(g.day)}`;
  if (g.job) return jobKind(g.job);
  return [activityName(g.kind), g.integration].filter(Boolean).join(" · ");
}

const errorLabel = (g: Group) => g.category === "nights" || g.kind.startsWith("command:") ? "With errors" : "Failed";
const initialFilter = (g: Group): Filter => g.category !== "nights" && g.failed > 0 ? "failed" : "all";

function GroupCard({ group: g, stale }: { group: Group; stale: boolean }) {
  const search = settingsJobsRoute.useSearch();
  const navigate = settingsJobsRoute.useNavigate();
  const open = search.open === g.key;
  const inline = g.category !== "nights" && (open || g.total <= 5);
  const filter = search.filter ?? initialFilter(g);
  const toggle = () => navigate({ search: (s) => ({ ...s, open: open ? undefined : g.key, filter: open ? undefined : initialFilter(g) }), replace: true, resetScroll: false });
  const title = groupTitle(g);
  const indicator = <span aria-hidden="true" className="activity-arrow">{!inline ? "›" : open ? "−" : "+"}</span>;
  const content = g.job ? (
    <span>{!inline ? "View" : open ? "Hide" : "Show"} {g.total ? plural(g.total, "work item") : "job history"}</span>
  ) : (
    <>
      <span>
        <strong>{title}</strong>
        <span className="activity-meta">
          {g.category === "nights" ? `Last activity ${dateTime(g.at, g.zone)}` : `${rowDate(g.day)} · ${plural(g.total, "item")}`}
          {g.active > 0 ? ` · ${g.active} active` : ""}
          {g.failed > 0 && <span className="badt"> · {g.failed} {g.incident ? "flagged" : errorLabel(g).toLowerCase()}</span>}
        </span>
        {g.incident && <span className="activity-meta"><IncidentLine incident={g.incident} /></span>}
      </span>
      <span className="activity-group-status">
        {g.recovered && !g.incident && <span className="activity-recovered">Recovered</span>}
        {((g.cost !== 0 && g.cost != null) || g.unknown_charges > 0) && <span className="activity-meta mono">{costText(g.cost, g.unknown_charges)}</span>}
      </span>
    </>
  );
  const control = g.job && g.total === 0 ? null : inline ? (
    <button className="activity-open" aria-expanded={open} onClick={() => void toggle()}>{content}{indicator}</button>
  ) : (
    <Link className="activity-open" to="/settings/jobs/groups/$key" params={{ key: g.key }} search={{ filter: initialFilter(g) === "failed" ? "failed" : undefined }}>
      {content}{indicator}
    </Link>
  );
  return (
    <article className="activity-group" data-tone={g.incident ? "alert" : g.failed ? "failed" : g.active ? "active" : undefined}>
      {g.job ? (
        <JobRow job={g.job} zone={g.zone} needsYou={g.needs_you} unknownCharges={g.unknown_charges} full stale={stale}>
          {g.incident && <div className="activity-meta"><IncidentLine incident={g.incident} /></div>}
          {g.recovered && !g.incident && <span className="activity-recovered">Recovered</span>}
          {control}
        </JobRow>
      ) : control}
      {g.incident && g.integration && (
        <Link className="activity-link activity-integration" to="/settings/$page" params={{ page: "integrations" }}>Integrations ›</Link>
      )}
      {inline && open && (
        <div className="activity-inline">
          <GroupBody groupKey={g.key} filter={filter} onFilter={(next) => void navigate({ search: (s) => ({ ...s, filter: next }), replace: true, resetScroll: false })} inline />
        </div>
      )}
    </article>
  );
}

export function JobsPage() {
  const { view = "all" } = settingsJobsRoute.useSearch();
  const attention = useInfiniteQuery(activityQuery("attention"));
  const pressure = useQuery(pressureQuery);
  const history = useInfiniteQuery(activityQuery(view));
  const urgent = unique(attention.data?.pages.flatMap((p) => p.groups) ?? [], (g) => g.key);
  const pinned = new Set(urgent.map((g) => g.key));
  const groups = useMemo(() => unique(history.data?.pages.flatMap((p) => p.groups) ?? [], (g) => g.key), [history.data]);
  const [order, setOrder] = useState({ view, groups, keys: groups.map((g) => g.key) });
  if (order.groups !== groups || order.view !== view) {
    // Keep new rows at their server positions. Fill the other slots in the order already on screen.
    const serverKeys = groups.map((g) => g.key);
    const present = new Set(serverKeys);
    const retained = order.view === view ? order.keys.filter((key) => present.has(key)) : [];
    const known = new Set(retained);
    let next = 0;
    const keys = serverKeys.map((key) => known.has(key) ? retained[next++]! : key);
    setOrder({ view, groups, keys });
  }
  const byKey = new Map(groups.map((g) => [g.key, g]));
  const rows = order.keys.flatMap((key) => {
    const g = byKey.get(key);
    return g && !pinned.has(key) ? [g] : [];
  });
  return (
    <JobsScreen title="Jobs" sub="Track work from the nightly run, your requests and background services." ready={!attention.isPending && !history.isPending}>
      <section aria-labelledby="activity-attention">
        <h2 className="cap" id="activity-attention">Needs attention</h2>
        <Failed q={pressure} what="live database pressure" />
        {!pressure.isError && pressure.data && pressure.data.waiters > 0 && (
          <div className="activity-note" data-tone="alert" role="status">
            <strong>Database connection pressure</strong>
            <div className="activity-meta">{plural(pressure.data.waiters, "request")} waiting · oldest {duration(pressure.data.oldest_seconds)}</div>
          </div>
        )}
        {!pressure.isError && pressure.data && pressure.data.dropped > 0 && (
          <p className="activity-note" data-tone="alert">{plural(pressure.data.dropped, "diagnostic event")} dropped since the service started.</p>
        )}
        <ActivityLoad q={attention} what="work that needs attention" />
        {urgent.map((g) => <GroupCard key={g.key} group={g} stale={attention.isError} />)}
        {attention.data && !attention.isError && !urgent.length && pressure.data?.waiters === 0 && pressure.data.dropped === 0 && !pressure.isError && <p className="activity-quiet">Nothing needs attention.</p>}
        <More q={attention} label="More alerts" />
      </section>
      <section aria-labelledby="activity-history" className="activity-history">
        <h2 className="cap" id="activity-history">Activity</h2>
        <nav className="activity-filters" aria-label="Activity filter">
          {(Object.keys(views) as ActivityView[]).map((v) => (
            <Link key={v} to="/settings/jobs" search={{ view: v === "all" ? undefined : v }} resetScroll={false}
              className="btn" aria-current={v === view ? "true" : undefined} activeOptions={{ exact: true, explicitUndefined: true }}>
              {views[v]}
            </Link>
          ))}
        </nav>
        <ActivityLoad q={history} what="activity" />
        {rows.map((g) => <GroupCard key={g.key} group={g} stale={history.isError} />)}
        {history.data && !history.isError && !rows.length && <p className="activity-quiet">{pinned.size ? "No other work on this page." : "No work in this view yet."}</p>}
        <More q={history} label="More activity" />
      </section>
    </JobsScreen>
  );
}

function unique<T>(items: T[], key: (item: T) => string | number): T[] {
  const seen = new Set<string | number>();
  return items.filter((item) => {
    const id = key(item);
    if (seen.has(id)) return false;
    seen.add(id);
    return true;
  });
}

export function JobGroupPage() {
  const { key } = settingsJobGroupRoute.useParams();
  const { filter } = settingsJobGroupRoute.useSearch();
  const navigate = settingsJobGroupRoute.useNavigate();
  return <GroupBody key={key} groupKey={key} filter={filter}
    onFilter={(next) => void navigate({ search: { filter: next }, replace: true, resetScroll: false })} />;
}

function GroupBody({ groupKey, filter, onFilter, inline }: { groupKey: string; filter?: Filter; onFilter: (filter: Filter) => void; inline?: boolean }) {
  const nightKey = groupKey.startsWith("night:");
  // A direct link can omit the filter. Use the first read to choose it and keep that choice through polling.
  const [defaultFilter, setDefaultFilter] = useState<Filter>();
  const shown = nightKey ? "all" : filter ?? defaultFilter ?? "all";
  const q = useInfiniteQuery(groupQuery(groupKey, shown === "failed"));
  const first = q.data?.pages[0];
  const [lastGroup, setLastGroup] = useState<Group>();
  if (first && first.group !== lastGroup) setLastGroup(first.group);
  const group = first?.group ?? lastGroup;
  if (!filter && !defaultFilter && group) setDefaultFilter(initialFilter(group));
  const items = unique(q.data?.pages.flatMap((p) => p.items) ?? [], (i) => i.work_id);
  const body = (
    <>
      <ActivityLoad q={q} what="this group" />
      {group && !inline && group.job && <JobRow job={group.job} zone={group.zone} needsYou={group.needs_you} unknownCharges={group.unknown_charges} full stale={q.isError || q.isPending} />}
      {group?.incident && !inline && <p className="activity-note" data-tone="alert"><IncidentLine incident={group.incident} /></p>}
      {group?.recovered && !group.incident && !inline && <p className="activity-recovered">Recovered</p>}
      {first?.night ? <NightSteps night={first.night} parent={items[0]} /> : group && (
        <>
          {(group.failed > 0 || shown === "failed") && (
            <div className="activity-filters" role="group" aria-label="Work item filter">
              <button className="btn" aria-pressed={shown === "failed"} onClick={() => onFilter("failed")}>{errorLabel(group)} · {group.failed}</button>
              <button className="btn" aria-pressed={shown === "all"} onClick={() => onFilter("all")}>All · {group.total}</button>
            </div>
          )}
          {items.length > 0 && <ul className="activity-items">{items.map((item) => <ItemRow key={item.work_id} item={item} />)}</ul>}
          {!q.isError && !q.isPending && !items.length && <p className="activity-quiet">{shown === "failed" ? "No work items with errors." : "No work items recorded."}</p>}
          <More q={q} label="More work items" />
        </>
      )}
    </>
  );
  if (inline) return body;
  return (
    <JobsScreen title={group ? groupTitle(group) : "Work group"} sub={group && <>{fullDate(group.day)} · {costText(group.cost, group.unknown_charges)}{group.category === "nights" && group.cost != null ? " for this night" : ""}</>} ready={!q.isPending}>
      <Link className="activity-link activity-parent" to="/settings/jobs">Jobs</Link>
      {body}
    </JobsScreen>
  );
}

function NightSteps({ night, parent }: { night: Schemas["NightActivity"]; parent?: Schemas["ActivityItem"] }) {
  return (
    <>
      <h2 className="cap">Nightly steps</h2>
      <ol className="activity-steps">
        {night.steps.map((step) => (
          <li key={step.name} className="activity-step" data-tone={step.item?.incident || step.status === "failed" || step.status === "withheld" ? "alert" : step.status === "running" ? "active" : undefined}>
            <div>
              {step.item ? <WorkLink id={step.item.work_id}>{activityName(step.name)}</WorkLink> : <strong>{activityName(step.name)}</strong>}
              {step.reason && <div className="activity-meta">{activityName(step.reason)}</div>}
              {step.item?.wait_reason && step.item.state !== "ended" && <div className="activity-meta">Waiting · {activityName(step.item.wait_reason)}</div>}
              {step.item?.incident && <div className="activity-meta"><IncidentLine incident={step.item.incident} /></div>}
              {step.item && progressText(step.item.progress) && <div className="activity-meta">{progressText(step.item.progress)}</div>}
              {step.name === "passes" && parent && night.pass_count > 0 && (
                <Link className="activity-link" to="/settings/jobs/nights/$id/passes" params={{ id: String(parent.work_id) }}>Full-text passes · {night.pass_count} ›</Link>
              )}
            </div>
            <span className="activity-step-state">{activityName(step.status)}{step.item?.recovered_at && !step.item.incident && step.status !== "failed" && <span className="activity-recovered">Recovered</span>}</span>
          </li>
        ))}
      </ol>
      {parent?.wait_reason && parent.wait_reason !== "text_passes" && parent.wait_reason !== "children" &&
        <p className="activity-meta">Nightly waiting · {activityName(parent.wait_reason)}</p>}
      <WaitInfo night={night} />
      <p className="activity-meta">Pass links reflect recorded checks. Older versions did not collect them.</p>
      {parent && <WorkLink id={parent.work_id}>Nightly work history ›</WorkLink>}
    </>
  );
}

export function NightPassesPage() {
  const { id } = settingsNightPassesRoute.useParams();
  if (!validWorkId(id)) return <JobsScreen title="Full-text passes"><p className="empty">Invalid night ID.</p></JobsScreen>;
  return <NightPasses id={Number(id)} />;
}

function NightPasses({ id }: { id: number }) {
  const q = useInfiniteQuery(passesQuery(id));
  const passKey = (p: Schemas["LinkedPass"]) => `${p.pass_id}:${p.work_id ?? 0}`;
  const passes = unique(q.data?.pages.flatMap((p) => p.passes) ?? [], passKey);
  return (
    <JobsScreen title="Full-text passes" sub="Passes this night dispatched or waited for." ready={!q.isPending}>
      <Link className="activity-link activity-parent" to="/settings/jobs/groups/$key" params={{ key: `night:${id}` }}>Nightly steps</Link>
      <ActivityLoad q={q} what="the linked passes" />
      {passes.length > 0 && <ul className="activity-items">
        {passes.map((p) => (
          <li className="activity-item" key={passKey(p)}>
            <div>
              {p.work_id != null ? <WorkLink id={p.work_id}>Pass #{p.pass_id} <span className="activity-meta">· Work #{p.work_id}</span></WorkLink> : <strong>Pass #{p.pass_id}</strong>}
              {p.paper_id && <div className="activity-meta"><PaperLink id={p.paper_id} className="activity-link">{p.paper_id}</PaperLink></div>}
            </div>
            <div className="activity-item-status">
              {p.work_status && <span className={p.work_status === "failed" ? "badt" : undefined}>Work · {activityName(p.work_status)}</span>}
              {p.pass_state && <span>Pass now · {activityName(p.pass_state)}</span>}
              {p.dispatched && <span>Dispatched</span>}
              {p.waited && <span>{p.drained ? "Waited past cutoff" : p.blocked ? "Waited for" : "Checked for digests"}</span>}
            </div>
          </li>
        ))}
      </ul>}
      {q.data && !q.isError && !passes.length && <p className="activity-quiet">No linked passes.</p>}
      <More q={q} label="More passes" />
    </JobsScreen>
  );
}

import { useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { itemQuery } from "@/api/activity";
import type { Schemas } from "@/api/client";
import { useCancelWork } from "@/api/mutations";
import { dateTime, plural } from "@/lib/format";
import { settingsWorkItemRoute } from "@/router";
import { WaitInfo, ActivityLoad, activityName, costText, duration, IncidentLine, itemState, JobsScreen, progressText, validWorkId, WorkLink } from "./activity-parts";
import { PaperLink } from "./parts";

export function WorkItemPage() {
  const { id } = settingsWorkItemRoute.useParams();
  if (!validWorkId(id)) return <JobsScreen title="Work history"><p className="empty">Invalid work ID.</p></JobsScreen>;
  return <WorkItem id={Number(id)} key={id} />;
}

function Facts({ values }: { values: [string, ReactNode][] }) {
  return <dl className="activity-facts">
    {values.filter(([, value]) => value != null && value !== "").map(([label, value]) => (
      <div key={label}><dt>{label}</dt><dd>{value}</dd></div>
    ))}
  </dl>;
}

function WorkItem({ id }: { id: number }) {
  const q = useQuery(itemQuery(id));
  const cancel = useCancelWork();
  const d = q.data;
  const h = d?.history;
  const timed = (seconds: number) => !h?.missing ? duration(seconds)
    : h.missing === h.attempts && h.state === "ended" ? "Unrecorded" : `At least ${duration(seconds)}`;
  return (
    <JobsScreen title={h ? activityName(h.kind) : "Work history"} sub={`Work item #${id}`} ready={!q.isPending}>
      <div className="activity-parent">
        {d ? <Link className="activity-link" to="/settings/jobs/groups/$key" params={{ key: d.group_key }}>Work group</Link>
          : <Link className="activity-link" to="/settings/jobs">Jobs</Link>}
        {h?.parent_id != null && <WorkLink id={h.parent_id}>Parent work #{h.parent_id}</WorkLink>}
      </div>
      <ActivityLoad q={q} what="this work item" />
      {d && h && (
        <>
          <div className="activity-note" data-tone={d.incident || d.error || h.outcome === "failed" ? "alert" : h.state !== "ended" ? "active" : undefined}>
            <div className="activity-note-head">
              <strong>{d.cancelling ? "Cancelling" : d.error && h.outcome === "done" ? "Failed" : itemState(h.state, h.outcome)}</strong>
              {h.recovered_at && !d.incident && !d.error && <span className="activity-recovered">Recovered</span>}
              <span className="mono">{costText(d.cost, d.unknown_charges)}</span>
            </div>
            {d.incident && <p><IncidentLine incident={d.incident} /></p>}
            {d.error && <p className="badt">{d.error}</p>}
            <Facts values={[
              ["Paper", d.paper_id && <PaperLink id={d.paper_id} className="activity-link">{d.paper_id}</PaperLink>],
              ["Job", d.job_id],
              ["Pass", d.pass_id],
              ["Inline execution", d.executed_by != null ? <WorkLink id={d.executed_by}>Work #{d.executed_by}</WorkLink> : null],
              ["Submitted", dateTime(h.submitted_at)],
              ["Not before", h.state === "pending" && h.wait_reason !== "children" && !h.not_before.startsWith("9999-") ? dateTime(h.not_before) : null],
              ["Started", dateTime(h.started_at)],
              ["Ended", dateTime(h.ended_at)],
              ["Queued", timed(h.queue_seconds)],
              ["Executing", timed(h.running_seconds)],
              ["Waiting on", h.wait_reason && h.state !== "ended" ? activityName(h.wait_reason) : null],
              ["Deadline", dateTime(h.deadline)],
              ["Last progress", dateTime(h.progress_at)],
              ["Progress", progressText(h.progress)],
              ["Failure streak", h.consecutive_failures > 0 ? `${h.consecutive_failures} since ${dateTime(h.failure_since)}` : null],
              ["Recovered at", dateTime(h.recovered_at)],
              ["Runs", h.run_ids.join(", ") || h.run_id],
            ]} />
            {d.can_cancel && !d.cancelling && (
              <button className="btn activity-more" disabled={cancel.isPending || q.isError}
                onClick={() => {
                  if (window.confirm("Cancel this work item?")) cancel.mutate({ workId: id, paperId: d.paper_id });
                }}>
                {cancel.isPending ? "Requesting cancellation…" : "Cancel work"}
              </button>
            )}
            {d.needs_you && (
              <Link className="activity-link" to="/settings/$page" params={{ page: "needs" }}>Needs you ›</Link>
            )}
          </div>
          {d.digest_wait && <>
            <WaitInfo night={d.digest_wait} />
            <Link className="activity-link" to="/settings/jobs/nights/$id/passes" params={{ id: String(d.digest_wait.night_id) }}>
              Recorded full-text passes · {d.digest_wait.pass_count} ›
            </Link>
          </>}
          <History detail={d} stream="attempts" />
          <History detail={d} stream="events" />
        </>
      )}
    </JobsScreen>
  );
}

function Attempt({ a }: { a: Schemas["Attempt"] }) {
  return (
    <li className="activity-record">
      <div className="activity-note-head">
        <strong>Attempt #{a.attempt}</strong>
        <span className={a.outcome === "failed" || a.service_error ? "badt" : undefined}>
          {a.outcome === "done" && a.service_error ? "Finished with errors" : a.outcome ? activityName(a.outcome) : "Running"}
        </span>
      </div>
      <Facts values={[
        ["Queued", dateTime(a.queued_at)],
        ["Due", dateTime(a.due_at)],
        ["Eligible", dateTime(a.eligible_at)],
        ["Admitted after", a.admitted_after && activityName(a.admitted_after)],
        ["Started", dateTime(a.started_at)],
        ["Ended", dateTime(a.ended_at)],
        ["Reason", a.reason && activityName(a.reason)],
        ["Service failure", a.service_error],
        ["Next check", a.next_at?.startsWith("9999-") ? "After child work" : dateTime(a.next_at)],
        ["Batch until", dateTime(a.batch_until)],
        ["Provider until", dateTime(a.provider_until)],
      ]} />
    </li>
  );
}

function Event({ event: e }: { event: Schemas["ActivityEvent"] }) {
  return (
    <li className="activity-record">
      <div className="activity-note-head">
        <strong>{activityName(e.gate)} · {activityName(e.operation)}</strong>
        <span>{activityName(e.outcome)}</span>
      </div>
      <div className="activity-meta">{dateTime(e.at)} · {duration(e.duration_ms / 1000)}{e.attempt != null ? ` · Attempt #${e.attempt}` : ""}</div>
      <Facts values={Object.entries(e.detail).map(([name, value]) => [activityName(name), value])} />
    </li>
  );
}

function History({ detail, stream }: { detail: Schemas["ItemDetail"]; stream: "attempts" | "events" }) {
  const [before, setBefore] = useState<number | string>();
  const attempts = stream === "attempts";
  const h = detail.history;
  const failures = h.progress.service_failures ?? 0;
  const earlier = useQuery({
    ...itemQuery(h.work_id, typeof before === "number" ? before : undefined, typeof before === "string" ? before : undefined),
    enabled: before != null,
  });
  const d = before == null ? detail : earlier.data;
  const next = attempts ? d?.next_attempt : d?.next_event;
  const rows = attempts ? d?.history.details : d?.events;
  const title = attempts ? "Attempts" : "Gate events";
  return (
    <section aria-labelledby={`activity-${stream}`}>
      <h2 className="cap" id={`activity-${stream}`}>{title}</h2>
      {!attempts && <>
        <p className="activity-meta">Slow and failed events are kept for 30 days. Debug details expire after 7 days.</p>
        {detail.possible_gap && <p className="activity-note" data-tone="alert">Recording was interrupted or lost events during a session that overlapped this item. History may be incomplete.</p>}
      </>}
      {attempts && <p className="activity-meta">
        {plural(h.attempts, "attempt")} · {plural(h.interruptions, "interruption")}
        {h.failures > 0 && ` · ${plural(h.failures, "Work failure")}`}
        {failures > 0 && ` · ${plural(failures, "attempt")} with a service failure`}
        {h.expired > 0 && ` · ${h.expired} expired`}{h.omitted > 0 && ` · ${h.omitted} omitted`}{h.missing > 0 && ` · ${h.missing} unrecorded`}
      </p>}
      {before != null && <ActivityLoad q={earlier} what={`older ${title.toLowerCase()}`} />}
      {rows?.length === 0 && <p className="activity-quiet">{attempts ? "No attempts recorded on this page." : "No gate events retained on this page."}</p>}
      {rows && rows.length > 0 && <ul className="activity-records">
        {attempts ? d?.history.details.map((a) => <Attempt key={a.attempt} a={a} />) : d?.events.map((e) => <Event key={e.id} event={e} />)}
      </ul>}
      {(next != null || before != null) && (
        <div className="activity-filters">
          {before != null && <button className="btn" onClick={() => setBefore(undefined)}>Latest {title.toLowerCase()}</button>}
          {next != null && <button className="btn" onClick={() => setBefore(next)}>Older {title.toLowerCase()}</button>}
        </div>
      )}
    </section>
  );
}

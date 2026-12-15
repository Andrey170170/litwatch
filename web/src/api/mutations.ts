/**
 * The owner's actions. Each shows its result in place: the paper's page is refetched and a changed Save is patched
 * into every list row that shows it. Lists are otherwise left as they are, so the way back finds them unchanged and
 * nothing reorders under the reader; a list reached going forward starts afresh (`freshVisit`). The exception is a
 * taxonomy write, which moves papers: every list is read again (`taxonomyWritten`), the paper in view kept where it
 * is (`Shelves`). A toast carries only what the API says the page cannot show.
 */
import { useMutation, useMutationState, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useSyncExternalStore } from "react";
import { activityChanged } from "./activity";
import { ApiError, api, ok, type Schemas } from "./client";
import { digestQuery, patchRead, qualityQuery, refreshSummary, replayOfferQuery, RESORT_POLL, resortingAny, resortingQuery, sessionQuery, sessionsQuery, settingsReads } from "./queries";
import { type Job, type JobMove, underWay } from "@/lib/jobs";
import { rememberCard } from "@/lib/remember";
import { acknowledged, importLine, labelled, noted, type Quality, type Seen, type Session, type SessionRow, sessionRow, settle, type Settled, settleFromPaper, type Waiting } from "@/lib/settings";
import { plural } from "@/lib/format";
import { toast } from "@/lib/toast";

type Ack = Schemas["Ack"];
type Row = Schemas["Row"];
type Listed = { rows: Row[] };
type Pages = { pages: Listed[]; pageParams: unknown[] };

function patchSaved(qc: QueryClient, paperId: string, saved: boolean) {
  for (const key of [["papers"], ["topic"]])
    qc.setQueriesData<Pages>({ queryKey: key }, (old) =>
      old?.pages
        ? { ...old, pages: old.pages.map((p) => ({ ...p, rows: p.rows.map((r) => (r.id === paperId ? { ...r, saved } : r)) })) }
        : old,
    );
}

/** The one place the cached Needs you page is patched with what a write settled, or unsettled (DESIGN.md: a settled
 * item keeps its result in place, and the sidebar's count follows). It is called from the write's own mutation,
 * with the identity the write took when it was sent, so the row settles whether or not the page is still shown
 * when the write returns; `patchRead` keeps a read in flight from landing over it. */
export function settleNeeds(qc: QueryClient, patch: (q: Quality) => Quality) {
  return patchRead<Quality>(qc, qualityQuery("needs").queryKey, patch);
}

/** A write on a paper (a label, a reaction, an answer) may move its set-aside mark, the one live element of the
 * digests it is in (digests.md): the Digest's cached reads are reread when next shown, kept on screen meanwhile. A
 * read in flight is cancelled first, since begun before the write it would land as fresh. */
async function digestsStale(qc: QueryClient) {
  await qc.cancelQueries({ queryKey: ["digest"] });
  // all are marked stale at once; a read interrupted before it had anything (a view just gone to) is then started
  // again rather than left pending
  await qc.invalidateQueries({ queryKey: ["digest"], refetchType: "none" });
  await qc.refetchQueries({ queryKey: ["digest"], type: "active", predicate: (q) => q.state.data === undefined });
}

/** After a write on a paper: refetch its page and patch its star in lists; the lists change no further until the
 * reader goes to one afresh. The write counts as pending until the page is refetched, so the controls show the new
 * state before they re-enable. An open state the refetched page no longer carries is marked settled, in place, on
 * the cached Needs you page (DESIGN.md: settling one settles it there too). The jobs are read again: a write may
 * queue a Process job, put a failed one back, or run a Deep card asked for. */
export async function settled(qc: QueryClient, paperId: string, ack?: Ack) {
  if (ack) patchSaved(qc, paperId, ack.saved);
  refreshSummary(qc);
  await Promise.all([digestsStale(qc), jobsChanged(qc)]);
  // A paper read before is refetched whether or not its page is open: the reconciliation reads fresh states or
  // none (not the retained ones when the refetch fails). A paper never read has nothing cached to reconcile from;
  // the write that settles a Needs you row settles it by name (`stepped`, `useLabel`).
  await qc.invalidateQueries({ queryKey: ["paper", paperId], refetchType: "all" });
  if (qc.getQueryState(["paper", paperId])?.status === "error") return toast("Recorded, but the page could not be refreshed", "error");
  const paper = qc.getQueryData<Schemas["Paper"]>(["paper", paperId]);
  if (paper) await settleNeeds(qc, (q) => settleFromPaper(q, paper));
}

export function said(e: unknown, fallback = "That did not go through"): string {
  return e instanceof ApiError && e.message ? e.message : e instanceof Error && e.message ? e.message : fallback;
}

const PAPER_WRITE = ["paper-write"];

/** Whether a write on this paper is in flight, wherever it was started: a control that closed and reopened
 * meanwhile still waits for it, so a Clear cannot land before a slower change and be undone by it. The snapshot is
 * this paper's flag alone, read with the current id, so a write on another paper re-renders nothing here. */
function usePaperBusy(paperId: string): boolean {
  const cache = useQueryClient().getMutationCache();
  const subscribe = useCallback((onChange: () => void) => cache.subscribe(onChange), [cache]);
  const busy = () =>
    cache.find({ mutationKey: PAPER_WRITE, status: "pending", predicate: (m) => (m.state.variables as { id?: string } | undefined)?.id === paperId }) !== undefined;
  return useSyncExternalStore(subscribe, busy);
}

/**
 * A write on one paper, one at a time per paper. The paper's id is taken when `mutate` is called, as one of the
 * write's variables: the hook's options follow the latest render, so a page that moves to another paper before
 * the write runs or returns would otherwise write to, or settle, the wrong one. `done` and `failed` run on the
 * mutation itself, with the variables sent, whatever page is shown when the write returns.
 */
function usePaperMutation<V, R>(paperId: string, call: (id: string, v: V) => Promise<R>, done: (qc: QueryClient, id: string, r: R, v: V) => unknown, failed?: (qc: QueryClient, id: string, v: V, e: unknown) => unknown) {
  const qc = useQueryClient();
  const m = useMutation({
    mutationKey: PAPER_WRITE,
    mutationFn: ({ id, v }: { id: string; v: V }) => call(id, v),
    onSuccess: (r, { id, v }) => done(qc, id, r, v),
    onError: (e, { id, v }) => {
      toast(said(e), "error");
      return failed?.(qc, id, v, e);
    },
  });
  const busy = usePaperBusy(paperId);
  return { isPending: busy, mutate: (v: V, options?: { onSuccess?: (r: R) => void; onError?: (e: unknown) => void }) => m.mutate({ id: paperId, v }, options) };
}

const acked = (qc: QueryClient, id: string, ack: Ack) => {
  toast(ack.message);
  return settled(qc, id, ack);
};

export function useSave(paperId: string) {
  return usePaperMutation(
    paperId,
    async (id, saved: boolean) => ok(await api.PUT("/api/library/{paper_id}", { params: { path: { paper_id: id } }, body: { saved } })),
    acked,
  );
}

export function useReact(paperId: string) {
  return usePaperMutation(
    paperId,
    async (id, v: { topic: string | null; value: Schemas["ReactionValue"]; reason: Schemas["ReactionReason"] }) =>
      ok(await api.PUT("/api/reactions/{paper_id}", { params: { path: { paper_id: id } }, body: v })),
    acked,
  );
}

export function useUnreact(paperId: string) {
  return usePaperMutation(
    paperId,
    async (id, topic: string | null) =>
      ok(await api.DELETE("/api/reactions/{paper_id}", { params: { path: { paper_id: id }, query: { topic: topic ?? undefined } } })),
    acked,
  );
}

/** A label, from the paper's page or a split on Needs you, named with the paper revision the page showed: the
 * split's row for that revision settles with it (`labelled`), and the paper is settled as after any write. */
export function useLabel(paperId: string) {
  return usePaperMutation(
    paperId,
    async (id, v: { topic: string; value: Schemas["LabelValue"]; revision: number }) =>
      ok(await api.PUT("/api/labels/{topic}/{paper_id}", { params: { path: { topic: v.topic, paper_id: id } }, body: { value: v.value } })),
    (qc, id, ack, v) => Promise.all([settleNeeds(qc, (q) => labelled(q, id, v.topic, v.value, v.revision)), acked(qc, id, ack)]),
  );
}

/** A label taken back: the split waits again on Needs you, where it was. */
export function useUnlabel(paperId: string) {
  return usePaperMutation(
    paperId,
    async (id, v: { topic: string; revision: number }) => ok(await api.DELETE("/api/labels/{topic}/{paper_id}", { params: { path: { topic: v.topic, paper_id: id } } })),
    (qc, id, ack, v) => Promise.all([settleNeeds(qc, (q) => labelled(q, id, v.topic, null, v.revision)), acked(qc, id, ack)]),
  );
}

export function useMiss(paperId: string) {
  return usePaperMutation(
    paperId,
    async (id, v: { topic: string; fit: "central" | "related" }) => ok(await api.POST("/api/misses", { body: { paper_id: id, ...v } })),
    acked,
  );
}

/** Process (D1): fetch a paper the collection lacks and queue the job that processes it now. The paper's page reads
 * the job back ("Processing"), and Jobs lists it; a 409 (in the collection meanwhile) refreshes the page. With the
 * schedule off the API only fetches it, for the next run. */
export function useProcess() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (id: string) => ok(await api.POST("/api/jobs/process", { body: { paper_id: id } })),
    onSuccess: (job, id) => {
      // no job with the schedule off: the paper is fetched for the next run, as the page then says
      toast(job ? "Processing it now; Settings › Jobs shows how it goes" : "Fetched into the collection; it is processed on the next run");
      return Promise.all([jobsChanged(qc), qc.invalidateQueries({ queryKey: ["paper", id] })]);
    },
    onError: (e, id) => {
      toast(said(e, "Could not process it"), "error");
      if (e instanceof ApiError && e.status === 409) return Promise.all([jobsChanged(qc), qc.invalidateQueries({ queryKey: ["paper", id] })]);
    },
  });
}

/** Try again on the paper's failed Process job from its page, as Jobs' Try again: the job goes back in the queue and
 * the page reads it running. A 409 (the job moved meanwhile, or a step of the paper now waits on the owner) reads the
 * page again too. */
export function useProcessAgain(paperId: string) {
  return usePaperMutation(
    paperId,
    async (_, job: number) => ok(await api.POST("/api/jobs/{job_id}/{action}", { params: { path: { job_id: job, action: "again" } } })),
    (qc, id) => {
      toast("Processing it again");
      return settled(qc, id);
    },
    (qc, id) => settled(qc, id),
  );
}

/** The jobs pages' reads after a write that changed the jobs: read again, never patched from an answer, which may
 * arrive after a later action's and would undo it. */
function jobsChanged(qc: QueryClient) {
  const reads = { predicate: (q: { queryKey: readonly unknown[] }) => q.queryKey[0] === "settings" && q.queryKey[2] === "jobs" };
  return Promise.all([
    activityChanged(qc),
    qc.cancelQueries(reads).then(() => qc.invalidateQueries(reads)),
  ]);
}

/** Work owns cancellation and may have finished since the last read. Reconcile either outcome. */
export function useCancelWork() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ workId }: { workId: number; paperId: string | null }) =>
      ok(await api.POST("/api/activity/items/{work_id}/cancel", { params: { path: { work_id: workId } } })),
    onError: (e) => toast(said(e, "Could not cancel the work"), "error"),
    onSettled: async (_, __, { paperId }) => {
      refreshSummary(qc);
      await Promise.all([
        jobsChanged(qc),
        qc.invalidateQueries({ queryKey: ["settings", "runs"] }),
        qc.invalidateQueries({ queryKey: qualityQuery("needs").queryKey }),
        paperId != null && qc.invalidateQueries({ queryKey: ["paper", paperId] }),
      ]);
    },
  });
}

/** A replay started, gone on or ended: Overview's offer and then its recall are reread. A replay may end before the
 * offer is read running, so recall is not left to Overview's poll: read after the offer, it is the ended replay's. */
async function replayChanged(qc: QueryClient) {
  await qc.invalidateQueries({ queryKey: replayOfferQuery.queryKey, exact: true });
  await qc.invalidateQueries({ queryKey: qualityQuery("overview").queryKey, exact: true });
}

/** The re-run offer's Run and Not now (DESIGN.md, "The re-run offer"): Run starts it, Not now keeps it under Not run;
 * the toast says where it is either way. */
export function useRerun() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (body: Schemas["RerunIn"]) => ok(await api.POST("/api/jobs/reruns", { body })),
    onSuccess: (_, body) => {
      toast(
        body.run
          ? `Re-run started; it stops at $${body.ceiling.toFixed(2)}. Progress in Settings › Jobs.`
          : "Not run. It waits in Settings › Jobs, to run now or with tonight's run.",
      );
      return jobsChanged(qc);
    },
    onError: (e) => {
      toast(said(e, "Could not start the re-run"), "error");
      if (e instanceof ApiError && e.status === 409) return jobsChanged(qc);
    },
  });
}

/** An action on a row of Jobs: Run now, With tonight's run, Discard or Try again on a job (Run now on a re-run its
 * ceiling stopped, under the new `ceiling`); Try again on a Deep card asked for runs its pass now, as Needs you's
 * Run it now does: its row there settles the same way, and the paper is settled as after any write. A replay's
 * action rereads Overview's offer and recall. (Try again on a digest is Write again, `useWriteAgain`.) */
export function useJobAction() {
  const qc = useQueryClient();
  const card = settling<{ id: number }>("fulltext", (v) => v);
  return useMutation({
    mutationFn: async ({ job, action, ceiling }: { job: Job; action: JobMove; ceiling?: number }) => {
      const body = ceiling == null ? undefined : { ceiling };
      if (job.pass_id == null) ok(await api.POST("/api/jobs/{job_id}/{action}", { params: { path: { job_id: job.id!, action } }, body }));
      else ok(await api.POST("/api/settings/fulltext/{pass_id}/now", { params: { path: { pass_id: job.pass_id } } }));
    },
    onSuccess: (_, { job }) => {
      // a Process job's paper reads its job: "Processing" once it is queued again
      if (job.kind === "replay") return Promise.all([jobsChanged(qc), replayChanged(qc)]);
      if (job.pass_id == null) return Promise.all([jobsChanged(qc), job.paper && qc.invalidateQueries({ queryKey: ["paper", job.paper.id] })]);
      if (!job.paper) return jobsChanged(qc);
      return Promise.all([card.done(qc, job.paper.id, { id: job.pass_id! }, "Running now, first in line, with three more runs."), settled(qc, job.paper.id)]);
    },
    onError: (e, { job }) => {
      toast(said(e), "error");
      // a 409: the row moved meanwhile, and its paper with it; a card's row on Needs you no longer waits either
      return Promise.all([
        jobsChanged(qc),
        job.kind === "replay" && replayChanged(qc),
        job.paper && qc.invalidateQueries({ queryKey: ["paper", job.paper.id] }),
        job.pass_id != null && job.paper && card.failed(qc, job.paper.id, { id: job.pass_id }, e),
      ]);
    },
  });
}

/** Deep read: ask for a card; the page shows it once an integration has written it. */
export function useDeepRead(paperId: string) {
  const qc = useQueryClient();
  return usePaperMutation(
    paperId,
    async (id, _: undefined) => {
      // the card asked over is the one on the page as the request goes, not one a poll reads back meanwhile
      const over = qc.getQueryData<Schemas["Paper"]>(["paper", id])?.card?.written_at ?? null;
      try {
        return { ...ok(await api.POST("/api/papers/{paper_id}/card", { params: { path: { paper_id: id } } })), over };
      } catch (e) {
        // a 409 means the page is behind (a card exists, or none can be asked): refetch the paper asked for
        if (e instanceof ApiError && e.status === 409) void qc.invalidateQueries({ queryKey: ["paper", id] });
        throw e;
      }
    },
    // remembered here, not by the page, which may have gone by the time the request returns
    (qc, id, r) => {
      rememberCard(id, r.over);
      toast("Deep card requested");
      // a paper litwatch lacked is fetched first, and one outside the collection processed: the page shows it,
      // and Jobs lists the card and the job (`settled` reads them again)
      return settled(qc, id);
    },
  );
}

/** "Find links": a fresh find of the paper's release links on the deep service, the owner's, first in line. */
export function useFindLinks(paperId: string) {
  const qc = useQueryClient();
  return usePaperMutation(
    paperId,
    async (id, _: undefined) => {
      try {
        return ok(await api.POST("/api/papers/{paper_id}/links", { params: { path: { paper_id: id } } }));
      } catch (e) {
        // a 409 means the page is behind (no provider, or the paper is no longer processed): read it again
        if (e instanceof ApiError && e.status === 409) void qc.invalidateQueries({ queryKey: ["paper", id] });
        throw e;
      }
    },
    (qc, id) => {
      toast("Finding links");
      // the page polls while a find is open: so too when the read after this fails, until a read reconciles it
      qc.setQueryData<Schemas["Paper"]>(["paper", id], (p) => p && { ...p, finding_links: true });
      return settled(qc, id);
    },
  );
}

/** The owner names the published version by DOI, or that there is none. */
export function usePublication(paperId: string) {
  return usePaperMutation(
    paperId,
    async (id, v: { doi?: string; none?: boolean }) =>
      ok(
        await api.PUT("/api/papers/{paper_id}/publication", {
          params: { path: { paper_id: id } },
          body: { doi: v.doi ?? null, none: v.none ?? false, dblp_key: null },
        }),
      ),
    (qc, id, record) => {
      toast(record ? `Published version set: ${[record.venue, record.year].filter(Boolean).join(" ") || "a record"}` : "Noted: no published version");
      return settled(qc, id);
    },
  );
}

// The open states' actions (pipeline.md, section 9), each named by the paper revision the page showed. Each
// settles its row on the cached Needs you page from the mutation, by the paper, its revision and the topic or
// pass where a paper has several; a 409 (it ran, the text changed, another action took it) settles the row too,
// with the API's reason, as the item no longer waits on the owner.

/** Which row of `list` the write's variables name, beside its paper. */
type Which<V> = (v: V) => Omit<Settled, "paper_id">;

/** The row's settlement: with `what` once the action is done, with the API's reason on a 409. */
const settling = <V,>(list: Waiting, which: Which<V>) => ({
  done: (qc: QueryClient, id: string, v: V, what: string) => settleNeeds(qc, (q) => settle(q, list, { paper_id: id, ...which(v) }, what)),
  failed: (qc: QueryClient, id: string, v: V, e: unknown) => (e instanceof ApiError && e.status === 409 ? settleNeeds(qc, (q) => settle(q, list, { paper_id: id, ...which(v) }, `No longer waits on the owner: ${said(e)}.`)) : undefined),
});

/** A step's action done: the toast, the row settled with the same words, the paper settled as after any write. */
const stepped = <V,>(list: Waiting, which: Which<V>, done: string) => {
  const on = settling(list, which);
  return [
    (qc: QueryClient, id: string, _r: unknown, v: V) => {
      toast(done);
      return Promise.all([on.done(qc, id, v, `${done}.`), settled(qc, id)]);
    },
    on.failed,
  ] as const;
};

/** The row for the paper's revision the action named, sent as the variable or in it. */
const atRevision = (v: number | { revision: number }) => ({ revision: typeof v === "number" ? v : v.revision });

export function useDismiss(paperId: string) {
  return usePaperMutation(
    paperId,
    async (id, revision: number) =>
      ok(await api.POST("/api/settings/classification/{paper_id}/dismiss", { params: { path: { paper_id: id } }, body: { revision } })),
    ...stepped("awaiting_classification", atRevision, "Dismissed; it stays searchable in the archive"),
  );
}

export function useClassifyByHand(paperId: string) {
  return usePaperMutation(
    paperId,
    async (id, v: { revision: number; classes: string[]; primary?: string }) =>
      ok(await api.PUT("/api/settings/classification/{paper_id}", { params: { path: { paper_id: id } }, body: v })),
    ...stepped("awaiting_classification", atRevision, "Classified by hand; grading follows tonight"),
  );
}

export function useFixText(paperId: string) {
  return usePaperMutation(
    paperId,
    async (id, v: { revision: number; title?: string; abstract?: string }) =>
      ok(await api.POST("/api/settings/classification/{paper_id}/correction", { params: { path: { paper_id: id } }, body: v })),
    ...stepped("awaiting_classification", atRevision, "Text fixed; the next run classifies it again"),
  );
}

export function useRetryAnalysis(paperId: string) {
  return usePaperMutation(
    paperId,
    async (id, revision: number) =>
      ok(await api.POST("/api/settings/analysis/{paper_id}/retry", { params: { path: { paper_id: id } }, body: { revision } })),
    ...stepped("analysis_failed", atRevision, "Analysis gets three more runs, from the next one"),
  );
}

/** Grade it now counts as the first of three more runs: a grading that fails again settles the item too, since
 * the nightly runs take it from here and it no longer waits on the owner. */
export function useGradeNow(paperId: string) {
  const on = settling<{ topic: string; revision: number }>("ungraded", (v) => v);
  return usePaperMutation(
    paperId,
    async (id, v: { topic: string; revision: number }) =>
      ok(
        await api.POST("/api/settings/grading/{topic}/{paper_id}/now", {
          params: { path: { topic: v.topic, paper_id: id } },
          body: { revision: v.revision },
        }),
      ),
    (qc, id, r, v) => {
      toast(r.graded ? `Graded: ${r.fit}` : `Grading failed again: ${r.error ?? "no verdict"}`, r.graded ? "plain" : "error");
      const what = r.graded ? `Graded again: ${r.fit}. The result shows on its topic.` : `Grading failed again: ${r.error ?? "no verdict"}. The nightly runs try twice more.`;
      return Promise.all([on.done(qc, id, v, what), settled(qc, id)]);
    },
    on.failed,
  );
}

/** Run a full-text pass that waits on the owner now: failed three runs (`state` failed), or awaiting its text over
 * a week; with `pdf` ("Use the PDF", for LaTeX that reads badly), on the paper's PDF from then on. A 409 means the
 * page is behind (it ran, or the text changed): the pass's row settles with the reason, and the paper is refetched
 * and the cached Needs you page reconciled from it, as after a write. */
export function useRunPassNow(paperId: string) {
  type Run = { id: number; state: "failed" | "awaiting_text"; pdf?: boolean };
  const on = settling<Run>("fulltext", (v) => ({ id: v.id }));
  return usePaperMutation(
    paperId,
    async (id, v: Run) => {
      const params = { params: { path: { pass_id: v.id } } };
      return ok(await (v.pdf ? api.POST("/api/settings/fulltext/{pass_id}/pdf", params) : api.POST("/api/settings/fulltext/{pass_id}/now", params)));
    },
    (qc, id, _r, v) => {
      toast(`Running the pass now${v.pdf ? ", on the PDF" : ""}; its result shows here once written`);
      const what =
        v.state === "failed"
          ? `Running now${v.pdf ? ", on the PDF" : ""}, first in line, with three more runs.`
          : v.pdf
            ? "Asked for the PDF, at urgent priority; the pass runs on it once it arrives."
            : "Asked for the text again, at urgent priority; the pass runs once it arrives.";
      return Promise.all([on.done(qc, id, v, what), settled(qc, id)]);
    },
    async (qc, id, v, e) => {
      if (!(e instanceof ApiError && e.status === 409)) return;
      await on.failed(qc, id, v, e);
      await settled(qc, id);
    },
  );
}

/** Write a failed digest again, as a job (DESIGN.md, Jobs): the API queues it, and the jobs worker writes it as soon
 * as no nightly run or other digest writing holds the digests. The digest is read until its job ends, each read landing where the digest is
 * open (so its button tells queued from being written) and its Needs you row noted with where the job is. The job ended, the
 * digest is as it now stands: written, its row settles; not written, the row stays to be written, with the reason.
 * A job that ended because the digest no longer waits (its topic paused or unfollowed meanwhile) settles the row
 * with that reason. The API answers 409 when it no longer waits (written meanwhile, its topic paused: the row
 * settles with that reason) or no worker runs jobs (the row stays, with the reason); a 404 once its topic is no
 * longer shown settles it too. The jobs are reread once it is queued and again when it ends. The row is patched
 * from the mutation, so it is whether or not Needs you is still shown when the job ends; a read the server could not
 * answer (a deploy, a dropped connection) is tried again, as the job goes on. */
export function useWriteAgain() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (digestId: number) => {
      const key = ["digest", String(digestId)];
      let d = ok(await api.POST("/api/digests/{digest_id}/write", { params: { path: { digest_id: digestId } } }));
      await jobsChanged(qc);
      for (let wait = WRITE_POLL; ; wait = Math.min(wait * 1.5, WRITE_POLL_MOST)) {
        // each read lands as the digest's; one begun before it is dropped, so it cannot land over it
        await qc.cancelQueries({ queryKey: key, exact: true });
        qc.setQueryData(key, d);
        if (!underWay(d.job)) return d;
        const where = d.job!.state === "running" ? "Being written now; it shows in Jobs." : "Queued: it is written once tonight's run, or another digest being written, is done; it shows in Jobs.";
        await settleNeeds(qc, (q) => noted(q, digestId, where));
        await new Promise((r) => setTimeout(r, wait));
        try {
          d = ok(await api.GET("/api/digests/{digest_id}", { params: { path: { digest_id: digestId } } }));
        } catch (e) {
          // a deploy or a dropped connection: the job goes on, so the digest is read again
          if (e instanceof ApiError && e.status < 500) throw e;
        }
      }
    },
    onSuccess: async (r, digestId) => {
      // its squares in the topics' strips recoloured, and the Digest's views and the jobs reread
      await restripe(qc, r);
      digestViewsStale(qc);
      refreshSummary(qc);
      await jobsChanged(qc);
      if (r.state !== "failed") return settleNeeds(qc, (q) => settle(q, "digests", { id: digestId }, "Written again; it shows in the Digest."));
      const why = r.job?.error;
      if (why && LEFT.some((s) => why.startsWith(s))) return settleNeeds(qc, (q) => settle(q, "digests", { id: digestId }, `No longer to be written: ${why}.`));
      const again = why?.startsWith("the writer failed again");
      return settleNeeds(qc, (q) => noted(q, digestId, again || !why ? `Failed again: ${r.error ?? "no text"}. The next run writes it again.` : `Not written: ${why}.`));
    },
    onError: async (e, digestId) => {
      toast(said(e), "error");
      if (e instanceof ApiError && e.status === 404) {
        digestViewsStale(qc);
        refreshSummary(qc);
        return Promise.all([jobsChanged(qc), settleNeeds(qc, (q) => settle(q, "digests", { id: digestId }, "No longer to be written: its topic is no longer shown."))]);
      }
      if (!(e instanceof ApiError && e.status === 409)) return;
      // A 409 says the server's view moved (written meanwhile, its topic paused) or no worker runs: the digest is
      // reread, its squares follow it, and its views and the counts are reread too.
      const key = ["digest", String(digestId)];
      await qc.cancelQueries({ queryKey: key, exact: true }); // a read begun before the write would be joined, and is old
      const d = await qc.fetchQuery({ ...digestQuery(digestId), staleTime: 0 }).catch(() => null);
      if (d) await restripe(qc, d);
      digestViewsStale(qc);
      refreshSummary(qc);
      await jobsChanged(qc); // its job may have ended meanwhile (a run wrote it)
      return settleNeeds(qc, (q) => (digestGone(e) ? settle(q, "digests", { id: digestId }, `No longer to be written: ${said(e)}.`) : noted(q, digestId, `Not written now: ${said(e)}.`)));
    },
  });
}

/** The reasons a digest's job gives when the digest no longer waits on the owner (jobs/digests.py, `again`). */
const LEFT = ["its topic is ", "the digest is gone"];

/** How often a digest written again is read while its job is under way: soon at first, then less often, as a job
 * queued behind a nightly run may wait an hour. A digest opened while its job is under way is read at the slowest. */
export const WRITE_POLL = 2_000;
export const WRITE_POLL_MOST = 15_000;

/** Overview's Run replay: a replay of every cohort's labels, or the stopped one going on, under the ceiling given.
 * Overview shows it in place (the offer reads it running), so there is no toast; the jobs, the offer and recall are
 * reread. */
export function useRunReplay() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (ceiling: number) => ok(await api.POST("/api/jobs/replays", { body: { ceiling } })),
    onSuccess: () => Promise.all([jobsChanged(qc), replayChanged(qc)]),
    onError: (e) => {
      toast(said(e, "Could not start the replay"), "error");
      return qc.invalidateQueries({ queryKey: replayOfferQuery.queryKey, exact: true });
    },
  });
}

/** Acknowledge on Needs you: the owner has seen the items named, and they stop counting in the run status. Once
 * the API has them, their rows fold into the page's Acknowledged section and the summary is reread, so the run
 * status and the sidebar's count follow. */
export function useAcknowledge() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (seen: Seen) => ok(await api.POST("/api/settings/acknowledge", { body: seen })),
    // Folds what the API marked, not what was named: a row that stopped waiting meanwhile stays.
    onSuccess: (marked) => {
      refreshSummary(qc);
      return settleNeeds(qc, (q) => acknowledged(q, marked, new Date().toISOString()));
    },
    onError: (e) => toast(said(e), "error"),
  });
}

/** The Digest's views reread when next shown (a view on screen rereads now), their rows kept meanwhile. */
const digestViewsStale = (qc: QueryClient) => {
  for (const view of ["day", "week", "history"]) void qc.invalidateQueries({ queryKey: ["digest", view] });
};

/** A digest written again recolours its square in the topics' strips (`/topics` and its topic's page), in place
 * (`patchRead`: a read in flight does not land over it): the lists around it are not reread, so nothing moves. */
export function restripe(qc: QueryClient, d: Pick<Schemas["Digest"], "id" | "state" | "best_rarity" | "topic">) {
  const square = (s: Schemas["StripDigest"]) => (s.id === d.id ? { ...s, state: d.state, best_rarity: d.best_rarity } : s);
  const card = (t: Schemas["TopicCard"]) => (t.slug === d.topic.slug && t.strip ? { ...t, strip: t.strip.map(square) } : t);
  type Page = { topic: { strip: Schemas["StripDigest"][] } };
  return Promise.all([
    patchRead<Schemas["TopicGroup"][]>(qc, ["topics"], (gs) => gs.map((g) => ({ ...g, topics: g.topics.map(card) }))),
    ...qc.getQueryCache().findAll({ queryKey: ["topic", d.topic.slug] }).map((q) => patchRead<{ pages: Page[]; pageParams: unknown[] }>(qc, q.queryKey, (r) => ({ ...r, pages: r.pages.map((p) => ({ ...p, topic: { ...p.topic, strip: p.topic.strip.map(square) } })) }))),
  ]);
}

/** Whether a write-again's 409 says the digest is no longer one to write (written meanwhile, or its topic paused),
 * rather than that no worker runs jobs. */
export const digestGone = (e: unknown) => e instanceof ApiError && e.status === 409 && said(e).includes("not one to write again");

/** One paper's BibTeX, as text: the API looks the published version up first; a paper litwatch has not fetched is
 * cited from its page, as a search hit is. */
export async function bibtexFor(paper: Schemas["Paper"]): Promise<string> {
  const year = paper.published ? Number(paper.published.slice(0, 4)) : null;
  const body = paper.stored === false ? { cited: [{ id: paper.id, title: paper.title, authors: paper.authors, year }] } : { ids: [paper.id] };
  return ok(await api.POST("/api/bibtex", { body, parseAs: "text" }));
}

export async function copyText(text: string, done: string) {
  try {
    await navigator.clipboard.writeText(text);
    toast(done);
  } catch {
    toast("Could not reach the clipboard", "error");
  }
}

// -- Settings (DESIGN.md, "Settings") ---------------------------------------------------------------------------

/** Every read that shows where a paper stands or how rare it is: Papers, a topic page (its head, shelves and
 * cards), the topic list and the summary's counts, a paper's page, and the Digest's views (their live parts; a
 * published digest's text is kept as written by the server). A read in flight is cancelled first, since begun
 * before the change it would land as fresh; the views shown read again at once, the others when next shown. */
const STANDING = [["papers"], ["topic"], ["topics"], ["paper"], ["summary"], ["digest"]];

async function standingChanged(qc: QueryClient) {
  await Promise.all(STANDING.map((queryKey) => qc.cancelQueries({ queryKey })));
  await Promise.all(STANDING.map((queryKey) => qc.invalidateQueries({ queryKey })));
}

/** After any write to the taxonomy (a class's or a topic's save, a topic's move, an import, the topics' order):
 * the tree's reads and everything a paper's standing shows are read again at once, and the watch is armed to read
 * the latter again once the papers the write reaches are re-sorted (`useResortWatch`). */
function taxonomyWritten(qc: QueryClient) {
  return Promise.all([
    qc.invalidateQueries({ queryKey: ["taxonomy"] }),
    qc.invalidateQueries(settingsReads("topics")),
    qc.invalidateQueries(settingsReads("taxonomy")),
    jobsChanged(qc), // a paused topic may settle a failed Process job
    standingChanged(qc),
    armResort(qc),
  ]);
}

/** The watch's state: null when unarmed, else how many reads of the status had landed when it was armed. */
const WATCH = ["resort-watch"];

/** Arms the watch for a write just made: it trusts only a read of the status begun after it, so one in flight is
 * cancelled and a new one asked for. Arming it again (another write) asks for a newer read still. */
async function armResort(qc: QueryClient) {
  const key = resortingQuery.queryKey;
  await qc.cancelQueries({ queryKey: key });
  qc.setQueryData<number | null>(WATCH, qc.getQueryState(key)?.dataUpdateCount ?? 0);
  await qc.invalidateQueries({ queryKey: key });
}

/** The watch over the papers a taxonomy write re-sorts, mounted once in the shell (`ResortWatch`), so it outlives
 * the page the write was made on. Armed by the write (`armResort`), or by a read of the status that finds papers
 * re-sorting (a topic page's chip after a reload), it reads the shared status every `RESORT_POLL` until a read
 * begun after it was armed finds the queue empty, then reads again everything a paper's standing shows
 * (`standingChanged`) and disarms: once, even when that first read finds the queue empty already. */
export function useResortWatch() {
  const qc = useQueryClient();
  const since = useQuery({ queryKey: WATCH, queryFn: () => null, enabled: false, initialData: null as number | null, staleTime: Infinity, gcTime: Infinity }).data;
  const status = useQuery({ ...resortingQuery, enabled: since != null, refetchInterval: RESORT_POLL });
  const busy = resortingAny(status.data);
  const count = qc.getQueryState(resortingQuery.queryKey)?.dataUpdateCount ?? 0;
  const idle = status.fetchStatus === "idle";
  useEffect(() => {
    if (since == null) {
      if (busy) qc.setQueryData<number | null>(WATCH, count);
    } else if (count > since && idle && !busy) {
      qc.setQueryData<number | null>(WATCH, null);
      void standingChanged(qc);
    }
  }, [since, count, idle, busy, qc]);
}

/** A topic's Save, or its move to the class `topic.class` names when that is not `slug`. */
export function useSaveTopic() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ slug, topic }: { slug: string; topic: Schemas["Topic"] }) =>
      ok(await api.PUT("/api/settings/topics/{slug}", { params: { path: { slug } }, body: topic })),
    onSuccess: () => taxonomyWritten(qc),
    onError: (e) => toast(said(e, "Could not save it"), "error"),
  });
}

/** A class's Save in place on the Taxonomy page: its name, description and threshold. */
export function useSaveClass() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ slug, edit }: { slug: string; edit: Schemas["ClassIn"] }) =>
      ok(await api.PUT("/api/settings/classes/{slug}", { params: { path: { slug } }, body: edit })),
    onSuccess: () => taxonomyWritten(qc),
    onError: (e) => toast(said(e, "Could not save the class"), "error"),
  });
}

/** Import YAML: the file's tree saved at once, what it changed said in the toast; its papers re-sort after. */
export function useImportTaxonomy() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (text: string) => ok(await api.POST("/api/settings/taxonomy/import", { body: { text } })),
    onSuccess: (imported) => {
      toast(importLine(imported));
      return taxonomyWritten(qc);
    },
    onError: (e) => toast(said(e, "Could not import it"), "error"),
  });
}

const REORDER = ["topics-order"];

/** The order the latest reorder still being saved put the topics in, if any. The Topics page lays its rows in it
 * over whatever its read holds, so no read landing meanwhile (one begun before the move, a fresh visit's during
 * it) puts a moved row back; it lasts until the last save in line has refreshed the reads, which is when the
 * mutation leaves its pending state. */
export function usePendingOrder(): string[] | undefined {
  const orders = useMutationState({ filters: { mutationKey: REORDER, status: "pending" }, select: (m) => m.state.variables as string[] });
  return orders.at(-1);
}

/** The owner's order of the topics, which the sidebar and the Digest follow. The saves go one at a time (`scope`),
 * in the order they were made, whatever page is shown meanwhile, each from the order the page showed when the row
 * was dropped (`usePendingOrder`). Only the last save in line refreshes the reads, or on failure lets the page's
 * read be refetched: an earlier one's refetch would land the server's order of that moment, and a failed one's
 * rollback would undo the moves still in line. */
export function useReorderTopics() {
  const qc = useQueryClient();
  // A save counts as pending until its callbacks are done: more than one pending means another waits its turn.
  const last = () => qc.isMutating({ mutationKey: REORDER }) <= 1;
  return useMutation({
    mutationKey: REORDER,
    scope: { id: "topics-order" },
    mutationFn: async (slugs: string[]) => ok(await api.PUT("/api/settings/topics-order", { body: { slugs } })),
    onError: (e) => toast(said(e, "Could not save the order"), "error"),
    // When the last save settles, whichever way, everything showing the order or what it moves is reread (the
    // page's own back to the order saved), as after any taxonomy write: an earlier save in the queue may have gone
    // through even when the last did not.
    onSettled: () => last() && taxonomyWritten(qc),
  });
}

/** The past-session lists, Calibrate's and Overview's: a new session is read on their next visit. */
const SESSION_LISTS = ["calibrate", "overview"] as const;

export function useDrawSession() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async () => ok(await api.POST("/api/settings/calibrate", { body: {} })),
    onSuccess: () => {
      refreshSummary(qc);
      return Promise.all([qc.invalidateQueries({ queryKey: ["settings", "calibrate"] }), ...SESSION_LISTS.map((page) => qc.invalidateQueries({ queryKey: sessionsQuery(page).queryKey }))]);
    },
    onError: (e) => toast(said(e, "Could not draw a session"), "error"),
  });
}

/** After a write on a session: the session is refetched (shown or not) so the strip and the review follow, and
 * its row in the past-session lists is patched from it, in place (`patchRead`: a list read in flight does not
 * land over it), so Back finds the counts as they are now. */
async function sessionChanged(qc: QueryClient, sessionId: number) {
  const key = sessionQuery(sessionId).queryKey;
  await qc.invalidateQueries({ queryKey: key, refetchType: "all" });
  if (qc.getQueryState(key)?.status === "error") return;
  const s = qc.getQueryData<Session>(key);
  if (s) for (const page of SESSION_LISTS) await patchRead<SessionRow[]>(qc, sessionsQuery(page).queryKey, (rows) => rows.map((r) => (r.id === sessionId ? sessionRow(r, s) : r)));
}

/** One paper's answers in a session: a write on the paper like its others, one at a time with them (a Calibrate
 * screen or a label control opened while one is in flight waits for it), named by the session and position it was
 * sent for. The session is refetched so the strip and the review follow, its row in the past-session lists is
 * patched, and the paper is settled as after any write on it. */
export function useAnswer(paperId: string) {
  return usePaperMutation(
    paperId,
    async (_id, v: { sessionId: number; position: number; answer: Schemas["Answer"] }) =>
      ok(await api.PUT("/api/settings/calibrate/{session_id}/items/{position}", { params: { path: { session_id: v.sessionId, position: v.position } }, body: v.answer })),
    (qc, id, _r, v) => Promise.all([sessionChanged(qc, v.sessionId), settled(qc, id)]),
  );
}

/** Add the papers waiting for a word to a session. */
export function useMore(sessionId: number) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async () => ok(await api.POST("/api/settings/calibrate/{session_id}/more", { params: { path: { session_id: sessionId } } })),
    onSuccess: (r) => {
      toast(r.added ? `${plural(r.added, "more paper")} added` : "Nothing is waiting for a word");
      return sessionChanged(qc, sessionId);
    },
    onError: (e) => toast(said(e), "error"),
  });
}

/** Retry only clears the wait of the failing event or setup; the dispatcher tries it on its next pass, so the cards
 * are read again over the next half minute to show how it went. */
export function useRetryIntegration() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (name: string) => ok(await api.POST("/api/settings/integrations/{name}/retry", { params: { path: { name } } })),
    onSuccess: () => {
      toast("Trying again");
      const again = () => {
        refreshSummary(qc);
        return Promise.all([qc.invalidateQueries(settingsReads("integrations")), activityChanged(qc)]);
      };
      for (const ms of [3_000, 10_000, 30_000]) setTimeout(() => void again(), ms);
      return again();
    },
    onError: (e) => toast(said(e), "error"),
  });
}

/** Skip the failing event the card showed; a 409 means another is failing by now, and the cards are refetched. */
export function useSkipEvent() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ name, eventId }: { name: string; eventId: number }) =>
      ok(await api.POST("/api/settings/integrations/{name}/skip", { params: { path: { name }, query: { event_id: eventId } } })),
    onSuccess: () => {
      refreshSummary(qc);
      return Promise.all([qc.invalidateQueries(settingsReads("integrations")), activityChanged(qc)]);
    },
    onError: (e) => {
      toast(said(e), "error");
      if (e instanceof ApiError && e.status === 409) return Promise.all([qc.invalidateQueries(settingsReads("integrations")), activityChanged(qc)]);
    },
  });
}

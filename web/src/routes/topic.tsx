/** A topic's page: its head, the controls, and its papers as shelves by grade (DESIGN.md, "A topic page"). While a
 * taxonomy edit's papers re-sort through its class or one above it, the head shows the re-sorting chip, and the
 * shelves are read again once they are settled. */
import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate, useParams, useSearch } from "@tanstack/react-router";
import { useEffect, useRef } from "react";
import { ApiError } from "@/api/client";
import { taxonomyQuery, topicQuery, topicResortingQuery } from "@/api/queries";
import { Badge } from "@/components/Badge";
import { Resorting } from "@/components/Resorting";
import { ListControls } from "@/components/ListControls";
import { Back } from "@/components/Shell";
import { Shelves } from "@/components/Shelves";
import { Fill } from "@/components/slots";
import { Strip } from "@/components/Strip";
import { CADENCE, TOPIC_SHELVES, type Shelf } from "@/lib/rarity";
import { visibleCount, type ListSearch } from "@/lib/search";
import { resortChip } from "@/lib/settings";

export function TopicPage() {
  const { slug } = useParams({ from: "/topics/$slug" });
  const search = useSearch({ from: "/topics/$slug" });
  const navigate = useNavigate({ from: "/topics/$slug" });
  const first = useInfiniteQuery(topicQuery(slug, search, TOPIC_SHELVES[0]!, 50));
  const page0 = first.data?.pages[0];
  const topic = page0?.topic;
  const query = (shelf: Shelf, limit: number) => topicQuery(slug, search, shelf, limit);
  const onChange = (next: ListSearch) => void navigate({ search: next, replace: true });
  const reached = useReached(slug);
  // A failed later page or refetch keeps the page and its rows (the shelf offers the retry); only a topic that
  // never loaded is reported here.
  // A topic no longer there (moved to another class, unfollowed) is gone, whatever page was kept.
  const gone = first.error instanceof ApiError && first.error.status === 404;
  if (first.isError && (!page0 || gone))
    return (
      <>
        <Back />
        {gone ? (
          <div className="empty">No such topic.</div>
        ) : (
          <div className="loadmore">
            Could not load the topic ·{" "}
            <button className="inl" onClick={() => void first.refetch()}>
              Try again
            </button>
          </div>
        )}
      </>
    );
  const total = page0 ? visibleCount(page0.counts, search) : undefined;
  return (
    <>
      <Fill name="title">
        {topic && <Badge topic={topic} />}
        <span className="t">{topic?.name ?? ""}</span>
      </Fill>
      <Back />
      {topic && (
        <>
          <div className="thead">
            <Badge topic={topic} size="lg" />
            <div>
              <div className="dep">
                {topic.depth} · {CADENCE[topic.depth]} <Resorting stats={reached.stats} slugs={reached.slugs} />
              </div>
              <div className="h1">{topic.name}</div>
            </div>
          </div>
          <p className="tsub">{topic.subject}</p>
          <Strip strip={topic.strip} depth={topic.depth} />
        </>
      )}
      <ListControls search={search} onChange={onChange} counts={page0?.counts} total={total} topic={topic ? { name: topic.name } : { name: "the topic" }} />
      <Shelves shelves={TOPIC_SHELVES} query={query} topic={slug} listKey={`topic:${slug}:${JSON.stringify(search)}`} empty={total === 0 ? <div className="empty">{search.q || search.rarity || search.saved || search.code ? "Nothing matches." : "Nothing in this topic yet."}</div> : null} />
    </>
  );
}

/** What a taxonomy edit re-sorts the topic's papers through: its class, those above it, and those under it, whose
 * standing it shows a paper at when it has no grade of its own (`store/reading.py`), with the stats that say which
 * re-sort, read again while any does. Once the topic's are settled, its shelves are read again, since the papers
 * in them may have moved. */
function useReached(slug: string) {
  const qc = useQueryClient();
  const stats = useQuery(topicResortingQuery(slug)).data;
  const tree = useQuery(taxonomyQuery).data;
  const slugs = [slug, ...reachedThrough(tree, slug)];
  const resorting = resortChip(stats, slugs) != null;
  const was = useRef(resorting);
  useEffect(() => {
    if (was.current && !resorting) void qc.invalidateQueries({ predicate: (q) => q.queryKey[0] === "topic" && q.queryKey[1] === slug && q.queryKey[2] !== "resorting" });
    was.current = resorting;
  }, [resorting, slug, qc]);
  return { stats, slugs };
}

/** The classes above `slug` and under it, in the tree. */
export function reachedThrough(tree: { classes: { slug: string; parent?: string | null }[] } | null | undefined, slug: string): string[] {
  if (!tree) return [];
  const parent = new Map(tree.classes.map((c) => [c.slug, c.parent ?? null]));
  const above: string[] = [];
  for (let p = parent.get(slug); p; p = parent.get(p)) above.push(p);
  const under = (s: string): boolean => {
    for (let p = parent.get(s); p; p = parent.get(p)) if (p === slug) return true;
    return false;
  };
  return [...above, ...tree.classes.map((c) => c.slug).filter(under)];
}

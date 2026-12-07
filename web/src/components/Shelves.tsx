/**
 * Shelves: a list cut by rarity (Papers) or grade (a topic page), the top ones open with reading rows, the lower
 * ones folded to a count until opened, and any head folds or opens its shelf; each loads more as it scrolls (DESIGN.md, "Topics").
 * When rows move under the reader (a list read again after a taxonomy write), the paper in view stays where it is.
 */
import { useInfiniteQuery, type InfiniteData, type QueryKey, type UseInfiniteQueryOptions } from "@tanstack/react-query";
import { useCallback, useEffect, useLayoutEffect, useReducer, useRef } from "react";
import { rc, type Shelf } from "@/lib/rarity";
import { setShelfOpen, shelfOpen } from "@/lib/remember";
import { ReadingRow, TableRow, type Row } from "./Rows";

type Page = { rows: Row[]; total: number };
/** The options for one shelf's query: a page of rows and the shelf's total, whatever else the response carries. */
export type ShelfQuery<P extends Page = Page, K extends QueryKey = QueryKey> = (shelf: Shelf, limit: number) => UseInfiniteQueryOptions<P, Error, InfiniteData<P>, K, number>;

export function Sentinel({ onSeen }: { onSeen: () => void }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = ref.current;
    if (!el || typeof IntersectionObserver === "undefined") return;
    const io = new IntersectionObserver((entries) => entries.some((e) => e.isIntersecting) && onSeen(), { rootMargin: "300px" });
    io.observe(el);
    return () => io.disconnect();
  }, [onSeen]);
  return (
    <div ref={ref} className="loadmore">
      Loading more…
    </div>
  );
}

/** The paper in view as the scroll anchor: the first row whose bottom is below the top of the page's scroll box,
 * and how far below that top it stands, taken as the reader scrolls and after each change of rows. After a change,
 * the box is scrolled by however far that paper moved, so a row added, dropped or moved above it shifts nothing in
 * view. While the paper is not in the list (moved between shelves, the second read not landed yet) the anchor is
 * kept for when it shows again. */
function useAnchor() {
  const list = useRef<HTMLDivElement>(null);
  const anchor = useRef<{ id: string; top: number } | null>(null);
  const box = () => list.current?.closest<HTMLElement>("[data-scroll-restoration-id]") ?? null;
  const rows = () => Array.from(list.current?.querySelectorAll<HTMLElement>("[data-paper]") ?? []);
  const take = useCallback(() => {
    const el = box();
    if (!el) return;
    const top = el.getBoundingClientRect().top;
    const row = rows().find((r) => r.getBoundingClientRect().bottom > top);
    anchor.current = row ? { id: row.dataset.paper!, top: row.getBoundingClientRect().top - top } : null;
  }, []);
  const keep = useCallback(() => {
    const el = box();
    const was = anchor.current;
    const row = was && rows().find((r) => r.dataset.paper === was.id);
    if (!was) return take(); // the first rows, or none taken yet
    if (!el || !row) return;
    const moved = row.getBoundingClientRect().top - el.getBoundingClientRect().top - was.top;
    if (moved) el.scrollTop += moved;
    take();
  }, [take]);
  useEffect(() => {
    const el = box();
    el?.addEventListener("scroll", take, { passive: true });
    take();
    return () => el?.removeEventListener("scroll", take);
  }, [take]);
  return { list, keep };
}

function ShelfView<P extends Page, K extends QueryKey>({ shelf, query, topic, listKey, onRows }: { shelf: Shelf; query: ShelfQuery<P, K>; topic?: string; listKey: string; onRows: () => void }) {
  const shelfKey = `${listKey}:${shelf.key}`;
  // Read from the session's memory each render, so a changed filter (a new listKey) shows that list's own state
  // without remounting the shelf, which would drop the rows kept on screen while the new ones load.
  const [, rerender] = useReducer((n: number) => n + 1, 0);
  const open = shelfOpen(shelfKey, shelf.open);
  const toggle = () => {
    setShelfOpen(shelfKey, !open);
    rerender();
  };
  const q = useInfiniteQuery(query(shelf, open ? 50 : 1));
  const total = q.data?.pages[0]?.total;
  const rows = open ? (q.data?.pages.flatMap((p) => p.rows) ?? []) : [];
  const ids = rows.map((r) => r.id).join(" ");
  // Before paint, so the reader never sees the rows jump; a shelf that empties or appears moves the rows too.
  useLayoutEffect(() => onRows(), [ids, total, onRows]);
  if (total === 0 || (total === undefined && !q.isPending && !q.isError)) return null;
  const style = { "--rc": rc(shelf.colour) } as React.CSSProperties;
  const list = { key: shelfKey, ids: rows.map((r) => r.id), total: total ?? rows.length };
  const moreFailed = q.isFetchNextPageError;
  const retry = () => void (moreFailed ? q.fetchNextPage() : q.refetch());
  return (
    <section className="shelf" aria-label={shelf.name}>
      <button className={`shh${open ? "" : " fold"}`} style={style} onClick={toggle} aria-expanded={open}>
        <span className="sq" />
        {shelf.name}
        <span className="k">{total ?? ""}</span>
        <span className="tg">{open ? "fold" : "show"}</span>
      </button>
      {open && (
        <div className={shelf.form === "table" ? "tbl" : "blist"}>
          {rows.map((r) =>
            shelf.form === "reading" ? (
              <ReadingRow key={r.id} row={r} rarity={r.rarity} topic={topic} list={list} />
            ) : (
              <TableRow key={r.id} row={r} rarity={r.rarity} topic={topic} list={list} />
            ),
          )}
          {q.hasNextPage && !q.isFetchingNextPage && !q.isError && <Sentinel onSeen={() => void q.fetchNextPage()} />}
          {q.isFetchingNextPage && <div className="loadmore">Loading more…</div>}
        </div>
      )}
      {q.isError && !q.isFetching && (
        <div className="loadmore">
          {moreFailed ? "Could not load more" : "Could not load"} ·{" "}
          <button className="inl" onClick={retry}>
            Try again
          </button>
        </div>
      )}
    </section>
  );
}

export function Shelves<P extends Page, K extends QueryKey>({ shelves, query, topic, listKey, empty }: { shelves: Shelf[]; query: ShelfQuery<P, K>; topic?: string; listKey: string; empty: React.ReactNode }) {
  const { list, keep } = useAnchor();
  return (
    <div ref={list} className="shelves">
      {shelves.map((s) => (
        <ShelfView key={s.key} shelf={s} query={query} topic={topic} listKey={listKey} onRows={keep} />
      ))}
      {empty}
    </div>
  );
}

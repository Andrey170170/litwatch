/** Taxonomy (DESIGN.md, "Taxonomy"): the tree as rows with a caret that folds a branch, the badge of the topic
 * following a class, a re-sorting chip while an edit's papers settle, members and threshold; a row opens the class's
 * editor in place, whose Save brings the class re-run offer. Export and Import YAML in the head. */
import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useEffect, useRef, useState, type ChangeEvent } from "react";
import type { Schemas } from "@/api/client";
import { useImportTaxonomy, useSaveClass } from "@/api/mutations";
import { settingsTaxonomyQuery, taxonomyStatsQuery } from "@/api/queries";
import { Badge } from "@/components/Badge";
import { Resorting } from "@/components/Resorting";
import { classSavedLine } from "@/lib/settings";
import { Failed, Field, Load, PageHead } from "./parts";
import { RerunOffer } from "./rerun";

type Class = Schemas["TaxonomyClass"];
type Tree = Schemas["Taxonomy"];

export type Row = { cls: Class; depth: number; children: boolean };

/** The classes in tree order, each with its depth and whether it has children; parents before children, siblings
 * as the tree lists them. A folded branch shows its head alone. */
export function rows(tree: Tree, folded = new Set<string>()): Row[] {
  const kids = new Map<string | null, Class[]>();
  for (const c of tree.classes) kids.set(c.parent ?? null, [...(kids.get(c.parent ?? null) ?? []), c]);
  const out: Row[] = [];
  const walk = (parent: string | null, depth: number) => {
    for (const c of kids.get(parent) ?? []) {
      out.push({ cls: c, depth, children: kids.has(c.slug) });
      if (!folded.has(c.slug)) walk(c.slug, depth + 1);
    }
  };
  walk(null, 0);
  return out;
}

/** Folded at first: a top-level branch no followed topic lives in. */
export function foldedAtFirst(tree: Tree): Set<string> {
  const followed = new Set((tree.topics ?? []).map((t) => t.class));
  const by = Object.fromEntries(tree.classes.map((c) => [c.slug, c]));
  const roots = new Set<string>();
  for (const slug of followed) for (let c = by[slug]; c; c = c.parent ? by[c.parent] : undefined) if (!c.parent) roots.add(c.slug);
  return new Set(tree.classes.filter((c) => !c.parent && !roots.has(c.slug)).map((c) => c.slug));
}

export function TaxonomyPage() {
  const tree = useQuery(settingsTaxonomyQuery("taxonomy"));
  const stats = useQuery(taxonomyStatsQuery("taxonomy"));
  const [folded, setFolded] = useState<Set<string> | null>(null);
  const [open, setOpen] = useState<string | null>(null);
  const t = tree.data;
  const fold = folded ?? (t ? foldedAtFirst(t) : new Set<string>());
  const toggle = (slug: string) => setFolded((f) => {
    const next = new Set(f ?? fold);
    if (next.has(slug)) next.delete(slug);
    else next.add(slug);
    return next;
  });
  const following = Object.fromEntries((t?.topics ?? []).map((x) => [x.class, x]));
  return (
    <>
      <PageHead title="Taxonomy" sub="Every paper is classified into this tree. A topic follows one class; edits apply forward.">
        <a className="btn" href="/api/settings/taxonomy.yaml" download="taxonomy.yaml">
          Export YAML
        </a>
        <ImportYaml />
      </PageHead>
      <Load q={tree} />
      <Failed q={stats} what="the members and thresholds" />
      {t && (
        <div className="list ctree">
          <div className="crow hd">
            <span className="car" />
            <span className="nm">Class</span>
            <span className="mem">Members</span>
            <span className="th">Threshold</span>
          </div>
          {rows(t, fold).map((r) => {
            const shut = r.children && fold.has(r.cls.slug);
            const topic = following[r.cls.slug];
            const on = open === r.cls.slug;
            // The threshold the class is admitted at; blank until the stats arrive.
            const th = stats.data ? (stats.data.thresholds[r.cls.slug] ?? 0).toFixed(2) : "";
            return (
              <div key={r.cls.slug}>
                <div className={`crow d${Math.min(r.depth, 2)}${on ? " on" : ""}`}>
                  {r.children ? (
                    <button className={`car${shut ? "" : " open"}`} aria-label={shut ? `Unfold ${r.cls.name}` : `Fold ${r.cls.name}`} aria-expanded={!shut} onClick={() => toggle(r.cls.slug)} />
                  ) : (
                    <span className="car" />
                  )}
                  {/* The rest of the row is one button that opens the class's editor; the caret folds. */}
                  <button className="crb" onClick={() => setOpen(on ? null : r.cls.slug)} aria-expanded={on}>
                    <span className="nm">{r.cls.name}</span>
                    {topic && <Badge topic={{ name: r.cls.name, depth: topic.depth, monogram: topic.monogram, colour: topic.colour }} size="sm" />}
                    <Resorting stats={stats.data} slugs={[r.cls.slug]} />
                    <span className="mono faint mem">{stats.data ? (stats.data.members[r.cls.slug] ?? 0).toLocaleString("en") : ""}</span>
                    <span className={`mono th${r.cls.threshold == null ? " faint" : ""}`}>{th}</span>
                  </button>
                </div>
                {on && <ClassEditor key={r.cls.slug} cls={r.cls} followed={!!topic} onClose={() => setOpen(null)} />}
              </div>
            );
          })}
        </div>
      )}
    </>
  );
}

/** Import YAML: a file of the tree, as Export YAML writes it, saved at once; the toast says what it changed. */
function ImportYaml() {
  const run = useImportTaxonomy();
  const file = useRef<HTMLInputElement>(null);
  const picked = async (e: ChangeEvent<HTMLInputElement>) => {
    const f = e.target.files?.[0];
    e.target.value = ""; // the same file picked again imports again
    if (f) run.mutate(await f.text());
  };
  return (
    <>
      <button className="btn" disabled={run.isPending} onClick={() => file.current?.click()}>
        Import YAML
      </button>
      <input ref={file} type="file" accept=".yaml,.yml,application/yaml,text/yaml" hidden aria-label="Taxonomy YAML" onChange={(e) => void picked(e)} />
    </>
  );
}

type ClassForm = { name: string; description: string; threshold: string };

const formOf = (c: Class): ClassForm => ({ name: c.name, description: c.description, threshold: c.threshold == null ? "" : String(c.threshold) });

/** A threshold as typed: null for blank (the default for its depth), the number when strictly between 0 and 1, else
 * undefined (not one). */
export function thresholdOf(typed: string): number | null | undefined {
  if (!typed.trim()) return null;
  const x = Number(typed);
  return Number.isFinite(x) && x > 0 && x < 1 ? x : undefined;
}

/** The class's editor in place under its row: name, description and threshold, Save once something changed, then
 * the class re-run offer in Save's place. A followed class's description is its topic's subject. */
function ClassEditor({ cls, followed, onClose }: { cls: Class; followed: boolean; onClose: () => void }) {
  const save = useSaveClass();
  const [base, setBase] = useState(() => formOf(cls));
  const [form, setForm] = useState(base);
  // The papers the last Save here queued to re-sort, for the offer's first line; null while Save shows.
  const [saved, setSaved] = useState<number | null>(null);
  const set = (patch: Partial<ClassForm>) => {
    setForm((f) => ({ ...f, ...patch }));
    setSaved(null);
  };
  // The tree refreshed behind a pristine form (an import, an edit elsewhere): the form follows it. An edited one
  // keeps its edits.
  const loaded = JSON.stringify(formOf(cls));
  const pristine = JSON.stringify(form) === JSON.stringify(base);
  useEffect(() => {
    if (pristine && saved == null && loaded !== JSON.stringify(base)) {
      const next = JSON.parse(loaded) as ClassForm;
      setBase(next);
      setForm(next);
    }
  }, [loaded, pristine, saved, base]);
  const th = thresholdOf(form.threshold);
  // What the API would refuse is not offered to save: a name of 2 to 80 characters, a description of 10 (a followed
  // class's, its topic's subject, of 20), a threshold between 0 and 1 or blank.
  const valid = form.name.trim().length >= 2 && form.name.trim().length <= 80 && form.description.trim().length >= (followed ? 20 : 10) && th !== undefined;
  const dirty = !pristine;
  const onSave = () =>
    th !== undefined &&
    save.mutate(
      { slug: cls.slug, edit: { name: form.name.trim(), description: form.description.trim(), threshold: th } },
      {
        onSuccess: (done) => {
          setBase(form);
          setSaved(done.resorting);
        },
      },
    );
  return (
    <div className="clsed">
      <div className="form">
        <Field label="Name">
          <input className="tin one" value={form.name} maxLength={80} onChange={(e) => set({ name: e.target.value })} aria-label="Name" />
        </Field>
        <Field label="Description" hint={followed ? "says what is out as well as what is in; it is the topic's subject" : "says what is out as well as what is in"}>
          <textarea className="tin" rows={3} value={form.description} onChange={(e) => set({ description: e.target.value })} aria-label="Description" />
        </Field>
        <Field label="Threshold" hint="a paper is a member at or above it; blank for the default for its depth">
          <input className="tin one sm mono" value={form.threshold} placeholder="default" inputMode="decimal" onChange={(e) => set({ threshold: e.target.value })} aria-label="Threshold" aria-invalid={th === undefined} />
        </Field>
      </div>
      {saved != null ? (
        // Run or Not now puts the offer away; the form stays as saved.
        <RerunOffer of="class" slug={cls.slug} line={classSavedLine(saved)} onDone={() => setSaved(null)} />
      ) : (
        <div className="nact">
          <button className="btn pri" disabled={!valid || !dirty || save.isPending} title={!valid ? "A name of 2 to 80 characters, a description, and a threshold between 0 and 1 or blank" : dirty ? undefined : "Nothing changed"} onClick={onSave}>
            Save
          </button>
          <Link to="/settings/topics/$slug" params={{ slug: cls.slug }} className="btn">
            {followed ? "Edit the topic" : "Follow this class"}
          </Link>
          <button className="btn" onClick={onClose}>
            Close
          </button>
        </div>
      )}
    </div>
  );
}

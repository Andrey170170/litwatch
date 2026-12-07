/** The re-sorting chip (DESIGN.md, the re-run offer and Taxonomy), on a Taxonomy row and a topic's page. */
import type { Schemas } from "@/api/client";
import { resortChip } from "@/lib/settings";

/** The re-sorting chip (`.st`) while a taxonomy edit's papers queued through one of `slugs` settle: red, with the
 * error, while the settling keeps failing (it is tried again); gone once they are settled. */
export function Resorting({ stats, slugs }: { stats: Schemas["TaxonomyStats"] | undefined; slugs: string[] }) {
  const chip = resortChip(stats, slugs);
  if (!chip) return null;
  const failing = stats?.resort_failing;
  const title = failing ? `Re-sorting failed ${failing.failures} times in a row and is tried again: ${failing.error}` : "Its papers re-sort after the edit; this takes seconds to a minute";
  return (
    <span className={`st ${chip}`} title={title}>
      re-sorting
    </span>
  );
}

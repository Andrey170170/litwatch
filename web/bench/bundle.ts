import assert from "node:assert/strict";
import { resolve } from "node:path";
import { gzipSync } from "node:zlib";
import { build } from "vite";
import { flows, initialGzip } from "./flows.ts";

// Use the production build in memory. The other entry (render.html) only counts where the app imports it.
const result = await build({ envDir: false, logLevel: "warn", build: { write: false } });
assert("output" in result);
const files = new Map(result.output.map((file) => [file.fileName, file]));
const entry = result.output.find((f) => f.type === "chunk" && f.isEntry && f.name === "index");
assert(entry, "Missing app entry");
const initial = new Set([entry.fileName]);
const modules = new Set<string>();
let bytes = 0;
for (const name of initial) {
  const file = files.get(name);
  assert(file, `Missing build output ${name}`);
  bytes += gzipSync(file.type === "chunk" ? file.code : file.source).length;
  if (file.type !== "chunk") continue;
  assert(!file.dynamicImports.length, `Budget lazy imports from ${name} per route before shipping`);
  for (const path of file.moduleIds) modules.add(path);
  for (const dependency of file.imports) initial.add(dependency);
  assert(file.viteMetadata, `Missing CSS metadata for ${name}`);
  for (const css of file.viteMetadata.importedCss) initial.add(css);
}

const ceiling = Math.floor(initialGzip * 1.05);
console.log(`Initial gzip bytes: ${bytes} / ${ceiling}`);
for (const { path, route } of flows) {
  // Every page is imported eagerly today. Verify the assumption before charging it the common budget.
  assert(modules.has(resolve("src/routes", `${route}.tsx`)), `${path} absent from initial bundle`);
  console.log(`${path} gzip bytes: ${bytes} / ${ceiling} (0 additional)`);
}
assert(bytes <= ceiling, `Initial bundle exceeds gzip budget (${bytes} > ${ceiling})`);

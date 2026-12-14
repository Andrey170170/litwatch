// P1 at 954d7892. Review and justify increases in the change that needs them.
export const initialGzip = 303_230;
export const flows = [
  { path: "/", route: "digest", ready: "Two measurement papers.", commits: 5 },
  { path: "/topics", route: "topics", ready: "Newest must read", commits: 5 },
  { path: "/papers", route: "papers", ready: "Circuit study 100", rows: 100, commits: 6 },
  { path: "/paper/2610.00001", route: "paper", ready: "The brief, from the full text.", commits: 5 },
  { path: "/settings/runs/jobs", route: "settings/runs", ready: "A running paper", commits: 5 },
  { path: "/settings", route: "settings/overview", ready: "Last night · 2500 classified · 1200 graded · 2 digests · $0.20", commits: 8 },
  { path: "/papers?q=circuit", route: "papers", ready: "Circuit study from the archive", rows: 100, commits: 6 },
  { path: "/papers?q=circuit&saved=1", route: "papers", ready: "Circuit study 1", rows: 1, commits: 6 },
];

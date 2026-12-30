"use strict";
/* Stands in for the Git Gardener server on the website. It answers the dashboard from RECORDING,
   which build.py made by running the real tool on a demo repository. No Git runs here. */

const ORDER = ["protected", "attention", "active", "stale", "dead", "gone", "merged"];   // the liveliest copy decides
const LEVELS = ["urgent", "clean", "look", "info"];
const ONE = { merged: "is merged and no longer needed", old: "is old and not merged" };
const NOT_HERE = "The website demo only covers scanning, comparing and pruning. Install Git Gardener to do this in your own repository.";

const some = (n, word) => `${n} ${word}${n === 1 ? "" : word.endsWith("ch") ? "es" : word.endsWith("y") ? "ies" : "s"}`.replace("yies", "ies");

function limbsOf(branches) {
  const names = new Map();
  for (const b of branches) names.set(b.name, [...(names.get(b.name) || []), b]);
  return new Map([...names].map(([name, copies]) => {
    const fresh = copies.filter(c => !c.superseded), newest = fresh.length ? fresh : copies;
    const status = ORDER.find(s => newest.some(c => c.status === s)), advice = new Set(copies.map(c => c.recommendation));
    return [name, { status, health: Math.min(...newest.filter(c => c.status === status).map(c => c.health)),
      advice: advice.has("keep") ? "keep" : advice.size === 1 && advice.has("delete") ? "delete" : "review" }];
  }));
}

function summaryOf(branches, statuses) {
  const limbs = [...limbsOf(branches).values()], advised = a => limbs.filter(l => l.advice === a).length;
  const trouble = limbs.filter(l => l.health < 1).length, safe = advised("delete"), review = advised("review");
  const healthy = !trouble && !safe && !review;
  return { health: Math.floor(100 * limbs.reduce((n, l) => n + l.health, 0) / Math.max(1, limbs.length)), healthy,
    verdict: healthy ? "Your repository is already healthy. No cleanup required." : safe ? `${some(safe, "branch")} can be removed safely.`
      : `No cleanup required. ${some(trouble, "branch")} could use a look.`,
    branches: limbs.length, copies: branches.length, local: branches.filter(b => !b.remote).length, remote: branches.filter(b => b.remote).length,
    statuses: Object.fromEntries(statuses.map(s => [s, limbs.filter(l => l.status === s).length])), safe_to_delete: safe, to_review: review };
}

/* The repository after the branch copies in `deleted` (a set of refs) are gone. */
function scanned(rec, deleted) {
  const { untouched, remote_left } = rec, later = new Map(remote_left.branches.map(b => [b.ref, b]));
  const touched = new Set(untouched.branches.filter(b => deleted.has(b.ref)).map(b => b.name));
  const branches = untouched.branches.filter(b => !deleted.has(b.ref)).map(b => touched.has(b.name) ? later.get(b.ref) : b);
  const whole = new Set(branches.filter(b => !touched.has(b.name)).map(b => b.name)), partly = new Set(branches.filter(b => touched.has(b.name)).map(b => b.name));
  const lost = Object.entries(rec.only_here).reduce((n, [ref, count]) => n + (deleted.has(ref) ? count : 0), 0);
  const checkup = { ...untouched.checkup, only_here: untouched.checkup.only_here - lost };

  const kinds = new Map([...untouched.suggestions, ...remote_left.suggestions].map(s => [s.id, s])), suggestions = [];
  for (const [id, last] of kinds) {
    const first = untouched.suggestions.find(s => s.id === id), second = remote_left.suggestions.find(s => s.id === id), base = first || last;
    if (!base.branches.length) {
      if (id === "unpushed") { if (checkup.only_here) suggestions.push({ ...base, title: `${some(checkup.only_here, "commit")} only on this computer` }); } else suggestions.push(base);
      continue;
    }
    const mine = (s, names) => s ? s.branches.filter(n => names.has(n)) : [];
    const a = mine(first, whole), b = mine(second, partly), found = new Set([...a, ...b]);
    const names = [...new Set(branches.map(x => x.name))].filter(n => found.has(n));
    if (!names.length) continue;
    const about = (s, n) => s.commands.filter(c => c.command.split(/[\s:.]+/).some(w => [n, `origin/${n}`, `refs/heads/${n}`, `refs/remotes/origin/${n}`].includes(w.replace(/^.*=/, ""))));
    suggestions.push({ ...base, branches: names, title: names.length === base.branches.length ? base.title : names.length === 1 ? `1 branch ${ONE[id]}` : base.title.replace(/^\d+/, names.length),
      why: id === "merged" && names.length === 1 ? "Its work is already in the base branch." : base.why,
      action: base.action?.kind === "tick" ? { ...base.action, names } : base.action, commands: names.flatMap(n => about(a.includes(n) ? first : second, n)) });
  }
  suggestions.sort((x, y) => LEVELS.indexOf(x.level) - LEVELS.indexOf(y.level));
  return { ...untouched, branches, checkup, suggestions, summary: summaryOf(branches, Object.keys(untouched.summary.statuses)), check: null };
}

/* What the real tool reports after it has scanned again. */
function verified(before, after, gone) {
  const old = limbsOf(before.branches), now = limbsOf(after.branches), others = before.branches.filter(b => !gone.includes(b));
  const tracking = gone.filter(b => b.remote), onServer = tracking.some(b => !b.gone), copies = n => some(n, "copy");
  const check = (name, detail) => ({ name, ok: true, detail });
  return { result: "confirmed", checks: [
    check("Deleted branches are gone", `${copies(gone.length)} checked${onServer ? ", on the remote too." : "."}`),
    ...(tracking.length ? [check("Remote-tracking references are pruned", `${some(tracking.length, "reference")} checked.`)] : []),
    check("Protected branches are intact", `${copies(others.filter(b => b.protected_reason).length)} checked.`),
    check("No other branch disappeared", `${copies(others.length)} still here.`),
    check("No commit of a kept branch was lost", "All of them can still be reached.")],
  new_issues: [...now].filter(([name, l]) => l.health < old.get(name).health).map(([name, l]) => `${name}: ${l.status}`),
  branches_before: before.summary.branches, branches_after: after.summary.branches,
  statuses_before: before.summary.statuses, statuses_after: after.summary.statuses,
  health_before: before.summary.health, health_after: after.summary.health,
  improvement: after.summary.health - before.summary.health, verdict: after.summary.verdict };
}

function demoServer(rec, wait = ms => new Promise(done => setTimeout(done, ms))) {
  let mode = "suggest", phase = "scanning", stage = "fetch", seen = 0, garden = scanned(rec, new Set()), check = null;
  const deleted = new Set(), sessions = [], scans = [], now = () => new Date().toISOString();
  const refuse = text => { throw new Error(text); };
  const known = ({ ref, sha }) => garden.branches.find(b => b.ref === ref && b.sha === sha) || refuse("The branches changed since this page loaded. Scan again.");
  const idle = () => { if (phase !== "ready") refuse("A scan or cleanup is still running. Try again when it finishes."); };

  async function scan(result = null) {
    phase = "scanning"; stage = "fetch"; seen = 0; check = null;
    await wait(700); stage = "branches"; await wait(500); stage = "inspect";
    while (seen < garden.branches.length) { seen++; await wait(55); }
    phase = "ready"; check = result;
    const { health, branches, safe_to_delete } = garden.summary, last = scans.at(-1);
    if (mode === "manual" && !(last && last.health === health && last.branches === branches && last.safe_to_delete === safe_to_delete)) scans.push({ when: now(), health, branches, safe_to_delete });
  }

  const bare = b => ({ branch: b.branch, name: b.name, ref: b.ref, remote: b.remote, last_commit: b.last_commit, status: null });
  const state = () => {
    const done = phase === "ready", shared = { ...rec.untouched, mode, phase, stage, error: "", check: done ? check : null };
    if (done) return { ...shared, ...garden, mode, phase, stage, check };
    for (const key of ["summary", "suggestions", "checkup", "head"]) delete shared[key];
    return { ...shared, bases: stage === "fetch" && !sessions.length ? [] : rec.untouched.bases, warnings: [],
      branches: stage === "fetch" && !sessions.length ? [] : garden.branches.map((b, i) => i < seen ? b : bare(b)) };
  };

  function clean({ items, approved, remote }) {
    if (mode !== "manual") refuse("Suggestion Only mode never changes the repository. Switch to Manual Cleanup first.");
    idle();
    const gone = [], results = [];
    for (const b of items.map(known)) {
      const kept = b.protected_reason ? `protected: ${b.protected_reason}` : b.approval_reasons.length && !approved.includes(b.ref) ? `not approved: ${b.approval_reasons.join(", ")}`
        : b.remote && !b.gone && remote !== true ? "remote branches were not included" : "";
      if (!kept) gone.push(b);
      results.push({ branch: b.branch, outcome: kept ? "kept" : "deleted", detail: kept, restore: kept ? null : rec.restore[b.ref], command: kept ? null : b.command });
    }
    if (!gone.length) refuse("Nothing to delete: every chosen branch is protected or needs approval.");
    const before = garden;
    for (const b of gone) deleted.add(b.ref);
    garden = scanned(rec, deleted);
    const result = verified(before, garden, gone), id = now().replace(/\D/g, "");
    sessions.unshift({ id, kind: "cleanup", started: now(), actions: results, verification: result });
    scan(result);
    return { report: `.git/gardener/cleanup-${id}.md (not in this demo)`, results };
  }

  const history = id => id ? sessions.find(s => s.id === id) || refuse("There is no such entry in the history.") : { scans, sessions: sessions.map(s => ({
    id: s.id, kind: s.kind, started: s.started, result: s.verification.result, before: s.verification.health_before, after: s.verification.health_after,
    outcomes: s.actions.reduce((n, a) => ({ ...n, [a.outcome]: (n[a.outcome] || 0) + 1 }), {}) })) };
  const recorded = (found = { error: NOT_HERE }) => found.error ? refuse(found.error) : found;

  scan();
  return async (path, body) => {
    const url = new URL(path, "http://demo.invalid");
    switch (url.pathname) {
      case "/api/state": return state();
      case "/api/history": return history(url.searchParams.get("id"));
      case "/api/scan": if (phase === "ready") scan(); return { started: true };
      case "/api/mode": idle(); if (body.mode !== mode) { mode = body.mode; scan(); } return { mode };
      case "/api/clean": return clean(body);
      case "/api/compare": known(body); return recorded(rec.compare[body.ref]);
      case "/api/conflicts": known(body); return recorded(rec.conflicts[body.ref]);
      case "/api/plan": if (body.ref) known(body); return recorded(rec.plan[body.kind === "worktrees" ? "worktrees" : `${body.kind} ${body.ref}`]);
      default: return refuse(NOT_HERE);
    }
  };
}

if (typeof module !== "undefined") module.exports = { scanned, verified, demoServer };
else {
  const answer = demoServer(RECORDING);
  window.fetch = async (path, { body } = {}) => {
    try { const data = await answer(path, body && JSON.parse(body)); return { ok: true, json: async () => structuredClone(data) }; }
    catch (error) { return { ok: false, json: async () => ({ error: error.message }) }; }
  };

  /* The guide around this page asks for a view by name. `app`, `draw` and the rest belong to the dashboard. */
  const settled = async () => { while (app.state?.phase !== "ready") await new Promise(done => setTimeout(done, 100)); };
  const branches = filter => { app.tab = "branches"; app.filter = filter; };
  const recommended = () => app.limbs.filter(l => l.advice === "delete");
  const views = {
    start: () => { branches(null); app.view = "left"; draw(); },
    scan: () => { branches(null); $("again").click(); },
    show: group => { branches(group); app.view = app.past && !app.picked.size ? "right" : "left"; draw(); },
    advice: () => { app.tab = "advice"; draw(); },
    compare: () => {
      branches(null);
      if (!app.picked.size && !app.past) app.picked = new Set(recommended().map(l => l.name));
      app.view = "compare"; draw();
    },
    async clean() {
      branches(null);
      if (app.state.mode !== "manual") { await call("/api/mode", { mode: "manual" }); await poll(); }
      app.picked = new Set(recommended().map(l => l.name)); draw();
      if (app.picked.size) $("prune").click(); else tell("Nothing is left to prune safely", "The other branches need your review. Use Start over to bring the pruned ones back.");
    },
    history: () => { app.tab = "history"; loadHistory(); draw(); },
  };
  let turn = 0;
  addEventListener("message", async ({ data, source }) => {
    if (source !== parent || !data || !Object.hasOwn(views, data.view)) return;
    const mine = ++turn;
    await settled();
    if (mine !== turn) return;                 // a newer step was opened meanwhile
    if ($("dialog").open) $("dialog").close();
    views[data.view](data.group ?? null);
  });
}

import { createElement as h, useEffect, useState } from "react";
import { useAppApi } from "@kirocrew/app-sdk";

const apiPath = "/apps/kiroween-night-watch/api";
const factionMetrics = [
  ["cowboy", "Cowboys"],
  ["wizard", "Wizards"],
  ["draw", "Draws"],
];
const seatMetrics = [["first", "First seat"], ["second", "Second seat"]];
const openingSides = [["cowboy", "Cowboys"], ["wizard", "Wizards"]];
const winners = new Map([["cowboy", "Cowboys"], ["wizard", "Wizards"], ["draw", "Draw"]]);
const percent = (wins, count) => (100 * wins / count).toFixed(1) + "%";
const number = new Intl.NumberFormat();
const plural = (value, unit, units = unit + "s") => number.format(value) + " " + (value === 1 ? unit : units);
const outOf = (part, whole, unit, units) => number.format(part) + " of " + plural(whole, unit, units);
const date = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
const timestamp = (value) => date.format(new Date(value));
const sha = (run) => run?.commit?.slice(0, 8) || "—";
const seedRange = (report) => number.format(report.firstSeed) + "–" + number.format(report.firstSeed + report.count - 1);
const dealUnits = (mode) => mode === "showdown" ? ["Showdown deal", "Showdown deals"] : ["lane match", "lane matches"];

function difference(before, after, count) {
  const change = Number((100 * (after - before) / count).toFixed(1));
  return (change > 0 ? "+" : "") + change.toFixed(1) + " pp";
}

// Crew's AppApiError message is "API <status>: <raw body>". Night Watch answers {"error": "..."}; Crew's proxy in
// front of it answers 502/504 with its own short {"error"} text and 403 {"code": "app_not_enabled"}.
function problem(failure) {
  let body = null;
  try {
    body = JSON.parse(failure?.body);
  } catch {
    body = null;
  }
  const said = typeof body?.error === "string" ? body.error.trim() : "";
  if (body?.code === "app_not_enabled") return "Night Watch is not enabled in Crew. Enable it in Crew’s Library, then try again.";
  if (!Number.isInteger(failure?.status)) {
    return "The request did not reach Night Watch (" + (failure?.message || "no response") + "). Check that Crew is running, then try again.";
  }
  if (said && ![502, 503, 504].includes(failure.status)) return said;
  return "Crew could not reach the Night Watch backend (HTTP " + failure.status + (said ? ": " + said : "")
    + "). Check that the app is running in Crew, then try again.";
}

function RunStatus({ report }) {
  const label = { steady: "Within threshold", alert: "Balance alert", failed: "Check failed" }[report.state];
  return h("span", { className: "run-status " + report.state },
    h("span", { className: "status-dot", "aria-hidden": true }), label);
}

function Revision({ label, revision }) {
  return h("div", { className: "revision" },
    h("span", null, label),
    h("strong", { title: revision?.ref }, revision?.ref || "Unresolved"),
    h("code", { title: revision?.commit }, sha(revision)));
}

function OutcomeBar({ label, revision, count }) {
  return h("div", { className: "outcome-row" },
    h("span", { className: "outcome-label" }, label),
    h("div", { className: "outcome-track", "aria-hidden": true },
      factionMetrics.map(([key]) => h("span", {
        key,
        className: "portion " + key,
        style: { width: 100 * revision.counts[key] / count + "%" },
      }))));
}

// Showdown counts carry a game total (each deal played from both seats); lane counts are one match per seed.
const gamesOf = (report) => report.candidate?.counts?.games ?? report.count;

function ComparisonTable({ metrics, report, caption }) {
  const { baseline, candidate } = report;
  const count = gamesOf(report);
  const units = report.mode === "showdown" ? ["game", "games"] : ["match", "matches"];
  return h("div", { className: "table-scroll" },
    h("table", { "aria-label": caption },
      h("thead", null, h("tr", null,
        h("th", { scope: "col" }, "Outcome"),
        h("th", { scope: "col" }, "Baseline"),
        h("th", { scope: "col" }, "Candidate"),
        h("th", { scope: "col" }, "Change"))),
      h("tbody", null, metrics.map(([key, name]) =>
        h("tr", { key },
          h("th", { scope: "row" },
            metrics === factionMetrics &&
              h("span", { className: "swatch " + key, "aria-hidden": true }),
            name),
          h("td", { title: plural(baseline.counts[key], ...units) }, percent(baseline.counts[key], count)),
          h("td", { title: plural(candidate.counts[key], ...units) }, percent(candidate.counts[key], count)),
          h("td", null, difference(baseline.counts[key], candidate.counts[key], count)))))));
}

const leanLabels = {
  within: "Within target band", lean: "Outside target band", inconclusive: "Inconclusive",
  unconfigured: "No target band set", "not-measured": "Not measured", "no-data": "No decisive games",
};
const shareText = (metric) => metric?.share == null ? "—"
  : metric.share.toFixed(1) + "% (95% CI " + metric.ci95[0].toFixed(1) + "–" + metric.ci95[1].toFixed(1) + "%, n=" + number.format(metric.decisive) + ")";

// Absolute lean of the candidate against the operator's band; separate from the baseline shift above.
function LeanPanel({ receipt }) {
  const measured = receipt.measured?.candidate;
  const rows = [["firstPlayer", "First-player share", "firstPlayer"], ["cowboy", "Cowboy share", "faction"]];
  return h("section", { className: "panel lean-panel", "aria-label": "Target band check" },
    h("header", { className: "panel-heading" },
      h("h2", null, "Target band"),
      h("span", { className: "quiet" }, receipt.band
        ? receipt.band.low + "–" + receipt.band.high + "% (operator-configured)" : "Not configured")),
    h("div", { className: "panel-body" },
      h("p", { className: "finding" }, leanLabels[receipt.lean?.verdict] || receipt.lean?.verdict),
      measured && h("dl", { className: "run-metadata" }, rows.map(([key, label, verdictKey]) => {
        const verdict = receipt.lean?.[verdictKey];
        return h("div", { key },
          h("dt", null, label),
          h("dd", null, shareText(measured[key]),
            verdict && " · " + (leanLabels[verdict.verdict] || verdict.verdict) + (verdict.direction ? " toward " + verdict.direction : "")));
      })),
      h("p", { className: "settings-note quiet" },
        (receipt.sameCommit ? "Baseline and candidate are the same commit. " : "") +
        "Seeds " + number.format(receipt.seeds.from) + "–" + number.format(receipt.seeds.to) +
        " · candidate " + receipt.candidate.commit.slice(0, 10) + " · per-card data not measured")));
}

// A matched game is one seed with the same opening side on both commits; receipt.paired counts the matched games
// whose winner differs. Reports saved before per-game winners were recorded have totals only. A summary that
// disagrees with the report's own totals is not shown.
function pairedOf(report) {
  const paired = report.receipt?.paired;
  if (!paired) {
    const recorded = typeof report.baseline.counts.outcomes === "string" && typeof report.candidate.counts.outcomes === "string";
    return { missing: recorded ? "unverified" : "older" };
  }
  const deals = report.count;
  const whole = (value, most) => Number.isInteger(value) && value >= 0 && value <= most;
  const { games, changedGames, changedDeals, examples } = paired;
  const sides = paired.byStartingSide || {};
  const sidesAgree = openingSides.every(([side]) => {
    const entry = sides[side];
    return Boolean(entry) && entry.games === deals && whole(entry.changedGames, deals)
      && whole(entry.baselineCowboyWins, deals) && entry.baselineCowboyWins === report.baseline.counts.byStartingSide?.[side]?.cowboy
      && whole(entry.candidateCowboyWins, deals) && entry.candidateCowboyWins === report.candidate.counts.byStartingSide?.[side]?.cowboy;
  });
  const examplesAgree = Array.isArray(examples) && examples.length <= Math.min(5, changedGames)
    && (examples.length > 0) === (changedGames > 0)
    && examples.every((game) => Number.isInteger(game?.seed) && whole(game.seed - report.firstSeed, deals - 1)
      && (game.first === "cowboy" || game.first === "wizard")
      && winners.has(game.baseline) && winners.has(game.candidate) && game.baseline !== game.candidate);
  const consistent = games === 2 * deals && whole(changedGames, games) && whole(changedDeals, deals)
    && changedDeals <= changedGames && changedGames <= 2 * changedDeals && sidesAgree
    && sides.cowboy.changedGames + sides.wizard.changedGames === changedGames && examplesAgree;
  return consistent ? { paired } : { missing: "unverified" };
}

const Winner = ({ side }) => h("span", null, h("span", { className: "swatch " + side, "aria-hidden": true }), winners.get(side));

function PairedPanel({ report, summary }) {
  const { paired, missing } = summary;
  const same = report.baseline.commit === report.candidate.commit;
  const section = (...content) => h("section", { className: "panel paired-panel", "aria-labelledby": "night-watch-paired" },
    h("header", { className: "panel-heading" },
      h("h2", { id: "night-watch-paired" }, "Paired winner changes"),
      h("span", { className: "quiet" }, "Seeds " + seedRange(report) + " · "
        + (same ? "same commit " + sha(report.candidate) : sha(report.baseline) + " vs. " + sha(report.candidate)))),
    ...content);
  if (missing) {
    return section(h("p", { className: "panel-message" }, missing === "older"
      ? "This report only has totals. It was saved before Night Watch recorded each game’s winner. Run a new Showdown check to see which matched games changed."
      : "The per-game winners in this report could not be checked against its totals, so no paired changes are shown. Run the check again to record a new comparison."));
  }
  const deals = report.count;
  if (paired.changedGames === 0) {
    return section(h("div", { className: "panel-body" },
      h("p", { className: "finding" }, "No matched game changed winner"),
      h("p", { className: "paired-note" }, same
        ? "Baseline and candidate are the same commit. All " + plural(paired.games, "game") + " in " + plural(deals, "deal") + " have the same winner."
        : "All " + plural(paired.games, "game") + " in " + plural(deals, "deal") + " have the same winner on both commits.")));
  }
  const shown = paired.examples.length;
  return section(
    h("div", { className: "panel-body" },
      h("p", { className: "finding" }, outOf(paired.changedGames, paired.games, "matched game") + " changed winner"),
      h("p", { className: "paired-note" }, outOf(paired.changedDeals, deals, "deal") + " had at least one changed game.")),
    h("div", { className: "paired-detail" },
      h("div", { className: "paired-block" },
        h("div", { className: "table-scroll" },
          h("table", { className: "side-table" },
            h("caption", null, "By opening side"),
            h("thead", null, h("tr", null,
              h("td", null),
              openingSides.map(([side, name]) => h("th", { scope: "col", key: side }, name + " opened")))),
            h("tbody", null, [
              ["changedGames", "Changed games"],
              ["baselineCowboyWins", "Cowboy wins, baseline"],
              ["candidateCowboyWins", "Cowboy wins, candidate"],
            ].map(([key, label]) => h("tr", { key },
              h("th", { scope: "row" }, label),
              openingSides.map(([side]) => {
                const entry = paired.byStartingSide[side];
                return h("td", { key: side }, number.format(entry[key])
                  + (key === "changedGames" ? " of " + number.format(entry.games) : ""));
              }))))))),
      h("div", { className: "paired-block" },
        h("div", { className: "table-scroll" },
          h("table", { className: "game-table" },
            h("caption", null, "First changed games"),
            h("thead", null, h("tr", null,
              h("th", { scope: "col" }, "Seed"),
              h("th", { scope: "col" }, "Opening side"),
              h("th", { scope: "col" }, "Baseline winner"),
              h("th", { scope: "col" }, "Candidate winner"))),
            h("tbody", null, paired.examples.map((game) =>
              h("tr", { key: game.seed + game.first },
                h("th", { scope: "row" }, number.format(game.seed)),
                h("td", null, winners.get(game.first)),
                h("td", null, h(Winner, { side: game.baseline })),
                h("td", null, h(Winner, { side: game.candidate }))))))),
        h("p", { className: "paired-note" }, shown < paired.changedGames
          ? "First " + number.format(shown) + " of " + plural(paired.changedGames, "changed game") + ", in seed order."
          : shown === 1 ? "The only changed game." : "All " + plural(shown, "changed game") + ", in seed order."))));
}

function Report({ report }) {
  const ready = Boolean(report.baseline?.counts && report.candidate?.counts);
  const rulesMessage = report.rules?.state === "passed"
    ? (report.rules.tests ? plural(report.rules.tests, "rule test") + " passed" : "Rule tests passed")
    : report.rules?.state === "failed" ? "Rule tests failed"
      : report.rules?.state === "skipped" ? "Rule tests skipped" : "Rule tests unavailable";
  const changes = report.changes || [];
  // Paired changes exist only where both Showdown simulations finished.
  const summary = ready && report.mode === "showdown" && report.state !== "failed" ? pairedOf(report) : null;
  return h("article", { className: "report", "aria-label": "Selected balance report" },
    h("div", { className: "run-info" },
      h(Revision, { label: "Baseline", revision: report.baseline }),
      h(Revision, { label: "Candidate", revision: report.candidate }),
      h("div", { className: "revision run-seeds" },
        h("span", null, "Identical seeds"),
        h("strong", null, plural(report.count, ...dealUnits(report.mode))
          + (report.mode === "showdown" ? ", both seats" : " per revision")),
        h("code", null, seedRange(report)))),
    h("div", { className: "comparison-layout" },
      h("section", { className: "panel outcome-panel" },
        h("header", { className: "panel-heading" },
          h("h2", null, "Match outcomes"),
          h("span", { className: "quiet" }, "CPU vs. CPU")),
        ready
          ? h("div", null,
            h("div", { className: "outcome-bars" },
              h(OutcomeBar, { label: "Baseline", revision: report.baseline, count: gamesOf(report) }),
              h(OutcomeBar, { label: "Candidate", revision: report.candidate, count: gamesOf(report) })),
            h(ComparisonTable, { metrics: factionMetrics, report, caption: "Faction win share and draws" }))
          : h("p", { className: "panel-message" }, "The run stopped before both simulations completed."
            + (report.detail ? " The check output below shows why." : ""))),
      h("section", { className: "panel findings-panel", "aria-label": "Review findings" },
        h(RunStatus, { report }),
        h("p", { className: "finding" }, report.message),
        h("p", { className: "rule-status" }, rulesMessage),
        h("dl", { className: "run-metadata" },
          summary?.paired && h("div", null, h("dt", null, "Matched games changed"),
            h("dd", null, outOf(summary.paired.changedGames, summary.paired.games, "game"))),
          h("div", null, h("dt", null, "Alert threshold"), h("dd", null, report.threshold + " pp")),
          h("div", null, h("dt", null, "Trigger"), h("dd", null, report.source === "scheduled" ? "Scheduled" : "Manual")),
          h("div", null, h("dt", null, "Run time"), h("dd", null, h("time", { dateTime: report.at }, timestamp(report.at))))),
        report.issueUrl && h("a", { className: "action secondary", href: report.issueUrl, target: "_blank", rel: "noopener noreferrer" },
          "Open GitHub issue draft", h("span", { "aria-hidden": true }, "↗")))),
    summary && h(PairedPanel, { report, summary }),
    report.detail && h("details", { className: "diagnostic panel", key: report.id, open: report.state === "failed" },
      h("summary", null, "Check output"), h("pre", null, report.detail)),
    report.receipt && h(LeanPanel, { receipt: report.receipt }),
    ready && h("section", { className: "panel seat-panel" },
      h("header", { className: "panel-heading" }, h("h2", null, "First-seat advantage")),
      h(ComparisonTable, { metrics: seatMetrics, report, caption: "Win share by starting seat" })),
    changes.length > 0 && h("section", { className: "panel changes-panel" },
      h("header", { className: "panel-heading" }, h("h2", null, "Changed card specs")),
      h("ul", null, changes.map(({ card, field, old, new: next }) =>
        h("li", { key: card + field },
          h("strong", null, card),
          h("span", null, field),
          h("code", null, String(old), " → ", String(next)))))));
}

function History({ reports, current, select }) {
  if (reports.length < 2) return null;
  return h("section", { className: "panel history-panel" },
    h("header", { className: "panel-heading" }, h("h2", null, "Run history")),
    h("div", { className: "table-scroll" },
      h("table", { "aria-label": "Run history" },
        h("thead", null, h("tr", null,
          h("th", { scope: "col" }, "Run"),
          h("th", { scope: "col" }, "Candidate"),
          h("th", { scope: "col" }, "Trigger"),
          h("th", { scope: "col" }, "Result"))),
        h("tbody", null, reports.map((report) =>
          h("tr", { className: report.id === current ? "selected" : undefined, key: report.id },
            h("th", { scope: "row" }, h("button", { type: "button", className: "history-select",
              onClick: () => select(report.id), "aria-pressed": report.id === current },
            h("time", { dateTime: report.at }, timestamp(report.at)))),
            h("td", null, h("code", { title: report.candidate?.commit }, sha(report.candidate))),
            h("td", null, report.source === "scheduled" ? "Scheduled" : "Manual"),
            h("td", null, h(RunStatus, { report }))))))));
}

function Settings({ config, save, busy }) {
  const fields = [
    { key: "repo", label: "Duel checkout", className: "wide", placeholder: "/path/to/cowboys-vs-wizards" },
    { key: "baseline", label: "Baseline Git ref" },
    { key: "candidate", label: "Candidate Git ref" },
    { key: "count", label: "Deals or matches per revision", min: 1, max: 10000 },
    { key: "firstSeed", label: "First seed", min: 0, max: 4294967295 },
    { key: "threshold", label: "Alert threshold (pp)", min: 1, max: 100, step: "0.1" },
  ];
  function submit(event) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const low = String(data.get("bandLow")).trim();
    const high = String(data.get("bandHigh")).trim();
    save({ ...Object.fromEntries(fields.map(({ key, min }) =>
      [key, min === undefined ? String(data.get(key)).trim() : Number(data.get(key))])), mode: String(data.get("mode")),
    band: low === "" && high === "" ? null : { low: Number(low), high: Number(high) },
    autoIssues: String(data.get("autoIssues")), issueRepo: String(data.get("issueRepo")).trim() });
  }
  return h("section", { className: "settings panel", id: "night-watch-settings" },
    h("header", { className: "panel-heading" }, h("h2", null, "Comparison settings")),
    h("form", { onSubmit: submit },
      h("div", { className: "settings-fields" }, fields.map(({ key, label, min, max, step, className, placeholder }) =>
        h("label", { key, className },
          h("span", null, label),
          h("input", {
            name: key, defaultValue: config[key], placeholder, required: true,
            type: min === undefined ? "text" : "number", min, max, step,
          }))),
        h("label", { key: "mode" },
          h("span", null, "Mode"),
          h("select", { name: "mode", defaultValue: config.mode || "lanes" },
            h("option", { value: "showdown" }, "Showdown (each deal from both seats)"),
            h("option", { value: "lanes" }, "Lane duel"))),
        [["bandLow", "low", "Target band low (%)"], ["bandHigh", "high", "Target band high (%)"]].map(([name, edge, label]) =>
          h("label", { key: name },
            h("span", null, label),
            h("input", { name, type: "number", min: 0, max: 100, step: "0.1", defaultValue: config.band?.[edge] ?? "",
              placeholder: "optional" }))),
        h("label", { key: "autoIssues" },
          h("span", null, "Scheduled issues"),
          h("select", { name: "autoIssues", defaultValue: config.autoIssues || "off" },
            h("option", { value: "off" }, "Off (read-only)"),
            h("option", { value: "lean" }, "One issue per reproduced out-of-band lean"))),
        h("label", { key: "issueRepo" },
          h("span", null, "Issue repository"),
          h("input", { name: "issueRepo", type: "text", defaultValue: config.issueRepo || "", placeholder: "owner/name (default: origin)" }))),
      h("p", { className: "settings-note quiet" }, "Night Watch runs the engine from commits in this local checkout. Leave the target band empty unless you have chosen one; no design target has been approved. Scheduled issues need Showdown mode and a band; they are labelled night-watch, never kiro, so they do not assign Kiro Web."),
      h("button", { type: "submit", className: "action primary", disabled: Boolean(busy) },
        busy === "save" ? "Saving…" : "Save settings")));
}

export default function NightWatch() {
  const api = useAppApi();
  const [state, setState] = useState(null);
  const [busy, setBusy] = useState("load");
  const [settings, setSettings] = useState(false);
  const [current, select] = useState(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [reload, setReload] = useState(0);
  // Set when Crew's proxy stops waiting for a run (504) while Night Watch keeps running it.
  const [waiting, setWaiting] = useState(null);

  useEffect(() => {
    if (!document.getElementById("night-watch-styles")) {
      const style = document.createElement("link");
      style.id = "night-watch-styles";
      style.rel = "stylesheet";
      style.href = new URL("./panel.css", import.meta.url).href;
      document.head.append(style);
    }
  }, []);

  useEffect(() => {
    let mounted = true;
    api.get(apiPath + "/state").then((data) => {
      if (!mounted) return;
      setState(data);
      setSettings(!data.config.repo);
      setBusy("");
    }).catch((failure) => {
      if (!mounted) return;
      setError("Could not load reports. " + problem(failure));
      setBusy("");
    });
    return () => { mounted = false; };
  }, [api, reload]);

  async function save(config) {
    setBusy("save");
    setError("");
    setNotice("");
    try {
      setState(await api.post(apiPath + "/config", config));
      setSettings(false);
      setNotice("Settings saved.");
    } catch (failure) {
      setError(problem(failure));
    } finally {
      setBusy("");
    }
  }

  const savedNotice = (report) => report.state === "failed"
    ? "Run saved with check errors. The report below shows what stopped it." : "Balance report saved.";

  async function run() {
    const after = state.reports[0]?.id ?? null;
    setBusy("run");
    setError("");
    setNotice("Checking both revisions on the same seeds…");
    try {
      const { report } = await api.post(apiPath + "/run", {});
      setState((data) => ({ ...data, reports: [report, ...data.reports].slice(0, 20) }));
      select(report.id);
      setWaiting(null);
      setNotice(savedNotice(report));
    } catch (failure) {
      if (failure?.status === 504) setWaiting({ after });
      else setError(problem(failure));
      setNotice("");
    } finally {
      setBusy("");
    }
  }

  // Load the history again and select the first manual report saved since the run started.
  async function refresh() {
    setBusy("refresh");
    setError("");
    try {
      const data = await api.get(apiPath + "/state");
      setState(data);
      const known = data.reports.findIndex((item) => item.id === waiting?.after);
      const saved = data.reports.slice(0, known < 0 ? data.reports.length : known).find((item) => item.source === "manual");
      if (saved) {
        select(saved.id);
        setWaiting(null);
      }
      setNotice(saved ? savedNotice(saved) : "No new report yet. Night Watch saves it when the check finishes.");
    } catch (failure) {
      setError("Could not load reports. " + problem(failure));
    } finally {
      setBusy("");
    }
  }

  const reports = state?.reports || [];
  const report = reports.find((item) => item.id === current) || reports[0];
  const config = state?.config;
  const needsCheckout = Boolean(config) && !config.repo;
  return h("main", { className: "night-watch" },
    h("div", { className: "watch-page" },
      h("header", { className: "watch-header" },
        h("div", null, h("h1", null, "Night Watch"), h("p", null, "Cowboys vs. Wizards balance reports")),
        state && h("div", { className: "watch-actions" },
          h("button", { type: "button", className: "action secondary", "aria-expanded": settings,
            "aria-controls": "night-watch-settings", onClick: () => setSettings((open) => !open) }, "Settings"),
          h("button", { type: "button", className: "action primary", disabled: Boolean(busy) || needsCheckout,
            "aria-describedby": needsCheckout ? "night-watch-setup" : undefined,
            onClick: run }, busy === "run" ? "Checking…" : "Run balance check"))),
      h("div", { className: "feedback", role: "status" }, busy === "load" ? "Loading reports…" : notice),
      error && h("p", { role: "alert", className: "error-message" }, error),
      !state && error && h("button", { type: "button", className: "action secondary", onClick: () => {
        setError("");
        setBusy("load");
        setReload((value) => value + 1);
      } }, "Try again"),
      waiting && h("div", { className: "waiting" },
        h("p", { role: "status" }, "Crew stopped waiting for a response, but Night Watch is still running this check."
          + " It saves the report when the check finishes."),
        h("button", { type: "button", className: "action secondary", disabled: Boolean(busy), onClick: refresh },
          busy === "refresh" ? "Refreshing…" : "Refresh reports")),
      needsCheckout && h("section", { className: "panel empty setup-panel", "aria-labelledby": "night-watch-setup-title" },
        h("h2", { id: "night-watch-setup-title" }, "Choose a local checkout"),
        h("p", { id: "night-watch-setup" }, "Run balance check needs a saved checkout. In Settings, enter the absolute path of"
          + " your local Cowboys vs. Wizards clone as the duel checkout, choose the baseline and candidate refs, then save.")),
      settings && state && h(Settings, { key: JSON.stringify(state.config), config: state.config, save, busy }),
      report && h(Report, { report }),
      state && !report && !needsCheckout && h("section", { className: "panel empty" },
        h("h2", null, "No reports yet"),
        h("p", null, "Run balance check compares " + config.baseline + " with " + config.candidate + " on "
          + plural(config.count, ...dealUnits(config.mode)) + " from seed " + number.format(config.firstSeed) + ".")),
      h(History, { reports, current: report?.id, select })));
}

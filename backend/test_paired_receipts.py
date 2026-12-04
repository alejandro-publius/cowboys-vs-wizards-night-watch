"""Paired Showdown evidence: per-game outcome streams (counts.outcomes) and the receipt's paired summary."""
import copy
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import balance
import issues
import lean

SHA_A = "a" * 40
SHA_B = "b" * 40
PROVENANCE = {"bot": "playTurn level 2 (both seats)", "repository": "owner/game", "commands": ["node x"]}

# Seeds 10-14, written per deal as (cowboy-first winner, wizard-first winner); None is a draw.
# The candidate changes six of the ten games, covering every transition between Cowboy win, Wizard win
# and draw, yet each starting side keeps the same mix of results, so every aggregate count is unchanged.
BASELINE_TABLE = {10: ("cowboy", "wizard"), 11: (None, "wizard"), 12: ("cowboy", None), 13: ("wizard", "cowboy"),
                  14: ("cowboy", "wizard")}
CANDIDATE_TABLE = {10: ("wizard", "wizard"), 11: ("cowboy", None), 12: (None, "wizard"), 13: ("cowboy", "cowboy"),
                   14: ("cowboy", "wizard")}
BASELINE_STREAM = "CWDWCDWCCW"
CANDIDATE_STREAM = "WWCDDWCCCW"
# The aggregate counts that both tables produce.
AGGREGATE = {"games": 10, "cowboy": 4, "wizard": 4, "draw": 2, "first": 6, "second": 2,
             "byStartingSide": {"cowboy": {"cowboy": 3, "wizard": 1, "draw": 1},
                                "wizard": {"cowboy": 1, "wizard": 3, "draw": 1}}}
NET_ZERO_PAIRED = {
    "games": 10, "changedGames": 6, "changedDeals": 4,
    "byStartingSide": {"cowboy": {"games": 5, "changedGames": 4, "baselineCowboyWins": 3, "candidateCowboyWins": 3},
                       "wizard": {"games": 5, "changedGames": 2, "baselineCowboyWins": 1, "candidateCowboyWins": 1}},
    # The first five of the six changed games; the sixth (seed 13, cowboy first, wizard -> cowboy) is left out.
    "examples": [{"seed": 10, "first": "cowboy", "baseline": "cowboy", "candidate": "wizard"},
                 {"seed": 11, "first": "cowboy", "baseline": "draw", "candidate": "cowboy"},
                 {"seed": 11, "first": "wizard", "baseline": "wizard", "candidate": "draw"},
                 {"seed": 12, "first": "cowboy", "baseline": "cowboy", "candidate": "draw"},
                 {"seed": 12, "first": "wizard", "baseline": "draw", "candidate": "wizard"}],
}


def sample(stream=None, aggregate=AGGREGATE):
    counts = copy.deepcopy(aggregate)
    if stream is not None:
        counts["outcomes"] = stream
    return counts


def record_for(base_counts, cand_counts, base=SHA_A, cand=SHA_B, mode="showdown", first_seed=10, deals=5, band=None):
    state, message = balance.judge({"count": deals, "threshold": 10}, base_counts, cand_counts)
    return {
        "at": "2026-12-04T10:00:00Z", "source": "on-demand", "firstSeed": first_seed, "count": deals, "threshold": 10,
        "mode": mode, "band": band, "state": state, "message": message,
        "baseline": {"ref": "base", "commit": base, "counts": base_counts},
        "candidate": {"ref": "cand", "commit": cand, "counts": cand_counts},
        "rules": {"state": "passed", "tests": 3}, "changes": [],
    }


def stored(receipt):
    """The receipt as it is read back from a report or receipt file."""
    return json.loads(json.dumps(receipt))


class OutcomeStreamTests(unittest.TestCase):
    """parse_showdown keeps every existing count and accepts a stream only when it reproduces all of them."""

    CONFIG = {"firstSeed": 7, "count": 3, "mode": "showdown"}
    # Seed 7: C W, seed 8: D C, seed 9: W D.
    DATA = {"mode": "showdown", "seeds": {"from": 7, "to": 9, "deals": 3}, "bot": "playTurn level 2 (both seats)",
            "games": 6, "first": 2, "second": 2, "cowboy": 2, "wizard": 2, "draw": 2, "reasons": {"x": 6},
            "byStartingSide": {"cowboy": {"cowboy": 1, "wizard": 1, "draw": 1},
                               "wizard": {"cowboy": 1, "wizard": 1, "draw": 1}},
            "outcomes": "CWDCWD"}

    def test_stream_is_attached_next_to_the_unchanged_counts(self):
        counts = balance.parse_showdown(copy.deepcopy(self.DATA), self.CONFIG)
        self.assertEqual(counts, {key: self.DATA[key] for key in
                                  ("games", "cowboy", "wizard", "draw", "first", "second", "byStartingSide", "outcomes")})
        legacy = {key: value for key, value in self.DATA.items() if key != "outcomes"}
        self.assertNotIn("outcomes", balance.parse_showdown(legacy, self.CONFIG))

    def test_streams_must_match_length_symbols_and_every_count(self):
        for stream, problem in (
                ("CWDCW", "has 5 games, not 6"), ("CWDCWDC", "has 7 games, not 6"), ("", "has 0 games, not 6"),
                ("cWDCWD", "ASCII string"), ("CWDCWX", "ASCII string"), ("CWDCW\n", "ASCII string"),
                ("CWDCWD\n", "ASCII string"), ("\u0421WDCWD", "ASCII string"), (list("CWDCWD"), "ASCII string"),
                (None, "ASCII string"), (6, "ASCII string"),
                ("CWDCWC", "faction counts"),       # one draw reported as a Cowboy win
                ("WCDCWD", "starting-seat counts")):  # seed 7's two games swapped: same faction totals
            with self.subTest(stream=stream):
                with self.assertRaisesRegex(balance.CheckError, "^The Showdown outcome stream .*" + problem):
                    balance.parse_showdown(dict(self.DATA, outcomes=stream), self.CONFIG)
        # Aggregates cannot tell which seed a result came from: swapping seed 7's and 9's cowboy-first results keeps every count.
        self.assertEqual(balance.parse_showdown(dict(self.DATA, outcomes="WWDCCD"), self.CONFIG)["outcomes"], "WWDCCD")

    def test_existing_count_errors_come_first(self):
        with self.assertRaisesRegex(balance.CheckError, "did not play every deal from both seats"):
            balance.parse_showdown(dict(self.DATA, games=4, cowboy=1, wizard=1), self.CONFIG)
        with self.assertRaisesRegex(balance.CheckError, "seat and faction results disagree"):
            balance.parse_showdown(dict(self.DATA, first=3), self.CONFIG)


class PairedReceiptTests(unittest.TestCase):
    """receipt.paired is derived from the two streams only, and recheck rebuilds it."""

    def test_net_zero_aggregate_change_flips_winners_and_draws(self):
        record = record_for(sample(BASELINE_STREAM), sample(CANDIDATE_STREAM))
        self.assertEqual(record["state"], "steady")
        receipt = lean.build_receipt(record, PROVENANCE)
        self.assertEqual(receipt["paired"], NET_ZERO_PAIRED)
        self.assertEqual(lean.recheck(stored(receipt)), [])

    def test_summary_needs_two_valid_showdown_streams(self):
        both = (sample(BASELINE_STREAM), sample(CANDIDATE_STREAM))
        self.assertEqual(lean.paired_outcomes("showdown", 10, 5, *both), NET_ZERO_PAIRED)
        for mode, deals, base, cand in (("lanes", 5) + both, ("showdown", 4) + both,
                                        ("showdown", 5, sample(), both[1]), ("showdown", 5, both[0], None),
                                        ("showdown", 5, both[0], sample("WWCDDWCCCD")),   # disagrees with its counts
                                        ("showdown", 5, both[0], sample(CANDIDATE_STREAM.lower()))):
            with self.subTest(mode=mode, deals=deals, base=base, cand=cand):
                self.assertIsNone(lean.paired_outcomes(mode, 10, deals, base, cand))

    def test_unchanged_streams_report_zero_changes(self):
        receipt = lean.build_receipt(record_for(sample(CANDIDATE_STREAM), sample(CANDIDATE_STREAM)), PROVENANCE)
        self.assertEqual(receipt["paired"], {
            "games": 10, "changedGames": 0, "changedDeals": 0,
            "byStartingSide": {"cowboy": {"games": 5, "changedGames": 0, "baselineCowboyWins": 3, "candidateCowboyWins": 3},
                               "wizard": {"games": 5, "changedGames": 0, "baselineCowboyWins": 1, "candidateCowboyWins": 1}},
            "examples": []})
        self.assertEqual(lean.recheck(stored(receipt)), [])

    def test_legacy_lane_and_failed_receipts_have_no_paired_summary(self):
        lanes = {"cowboy": 2, "wizard": 1, "draw": 1, "first": 2, "second": 1}
        failed = record_for(sample(BASELINE_STREAM), sample(CANDIDATE_STREAM))
        failed.update(state="failed", message="The Showdown simulation failed.")
        failed["baseline"]["counts"] = None
        for record in (record_for(sample(), sample()), record_for(lanes, lanes, mode="lanes", deals=4), failed):
            with self.subTest(mode=record["mode"], state=record["state"]):
                receipt = lean.build_receipt(record, PROVENANCE)
                self.assertNotIn("paired", receipt)
                if record["state"] != "failed":
                    self.assertEqual(lean.recheck(stored(receipt)), [])

    def test_recheck_rejects_edited_streams_and_summaries(self):
        receipt = stored(lean.build_receipt(record_for(sample(BASELINE_STREAM), sample(CANDIDATE_STREAM)), PROVENANCE))
        legacy = stored(lean.build_receipt(record_for(sample(), sample()), PROVENANCE))
        summary = "paired outcome changes do not match"
        edits = (
            (lambda r: r["paired"].update(changedGames=5), summary),
            (lambda r: r["paired"].update(games=10.0), summary),
            (lambda r: r["paired"]["byStartingSide"]["wizard"].update(changedGames=3), summary),
            (lambda r: r["paired"]["examples"].pop(), summary),
            (lambda r: r["paired"]["examples"].reverse(), summary),
            (lambda r: r["paired"]["examples"][0].update(candidate="Wizard"), summary),
            (lambda r: r.pop("paired"), summary),
            (lambda r: r["samples"]["baseline"].pop("outcomes"), summary),
            # Swapping seed 10's and 11's cowboy-first games keeps every count but not the stored summary.
            (lambda r: r["samples"]["candidate"].update(outcomes="CWWDDWCCCW"), summary),
            (lambda r: r["samples"]["candidate"].update(outcomes="WWCDDWCCCD"), "candidate outcome stream disagrees with the faction"),
            (lambda r: r["samples"]["candidate"].update(outcomes="WWDCDWCCCW"), "candidate outcome stream disagrees with the starting-seat"),
            (lambda r: r["samples"]["candidate"].update(outcomes=CANDIDATE_STREAM.lower()), "candidate outcome stream is not an ASCII"),
            (lambda r: r["samples"]["baseline"].update(outcomes=BASELINE_STREAM[:-2]), "baseline outcome stream has 8 games, not 10"),
            (lambda r: r["samples"].update(candidate=CANDIDATE_STREAM), "candidate counts are not a JSON object"),
        )
        for index, (edit, message) in enumerate(edits):
            with self.subTest(edit=index):
                copy_ = copy.deepcopy(receipt)
                edit(copy_)
                with self.assertRaisesRegex(ValueError, message):
                    lean.recheck(copy_)
        # One valid stream alone carries no summary; a bad stream is rejected even without one.
        lone = copy.deepcopy(legacy)
        lone["samples"]["candidate"]["outcomes"] = CANDIDATE_STREAM
        self.assertEqual(lean.recheck(lone), [])
        lone["samples"]["candidate"]["outcomes"] = "WWCDDWCCCD"
        with self.assertRaisesRegex(ValueError, "candidate outcome stream disagrees with the faction"):
            lean.recheck(lone)
        # A summary that no stream supports, and a stream outside Showdown, are rejected too.
        with self.assertRaisesRegex(ValueError, summary):
            lean.recheck(dict(copy.deepcopy(legacy), paired=receipt["paired"]))
        lanes = {"cowboy": 2, "wizard": 1, "draw": 1, "first": 2, "second": 1}
        lane = stored(lean.build_receipt(record_for(lanes, lanes, mode="lanes", deals=4), PROVENANCE))
        lane["samples"]["candidate"]["outcomes"] = "CWCD"
        with self.assertRaisesRegex(ValueError, "needs a Showdown sample"):
            lean.recheck(lane)

    def test_same_commit_cannot_report_changes(self):
        counts = sample(CANDIDATE_STREAM)
        receipt = lean.build_receipt(record_for(counts, counts, base=SHA_A, cand=SHA_A), PROVENANCE)
        self.assertTrue(receipt["sameCommit"])
        self.assertEqual((receipt["paired"]["changedGames"], receipt["paired"]["changedDeals"]), (0, 0))
        forged = stored(receipt)
        forged["samples"]["baseline"]["outcomes"] = "CWWDDWCCCW"  # still agrees with the baseline counts
        forged["paired"] = lean.paired_outcomes("showdown", 10, 5, forged["samples"]["baseline"], forged["samples"]["candidate"])
        self.assertEqual(forged["paired"]["changedGames"], 2)
        with self.assertRaisesRegex(ValueError, "between a commit and itself"):
            lean.recheck(forged)

    def test_publication_is_unchanged_by_the_new_fields(self):
        # 1,000 deals: the first seat wins 60% from each side, Cowboys win half, so one first-player lean.
        stream = "".join("CW" if deal % 5 < 3 else "WC" for deal in range(1000))
        counts = dict(lean.stream_counts(stream), outcomes=stream)
        legacy_counts = lean.stream_counts(stream)
        band = {"low": 45, "high": 55}
        new = lean.build_receipt(record_for(counts, counts, cand=SHA_A, first_seed=0, deals=1000, band=band), PROVENANCE)
        old = lean.build_receipt(record_for(legacy_counts, legacy_counts, cand=SHA_A, first_seed=0, deals=1000, band=band),
                                 PROVENANCE)
        self.assertEqual({k: v for k, v in new.items() if k not in ("paired", "samples")},
                         {k: v for k, v in old.items() if k != "samples"})
        self.assertEqual(new["paired"]["changedGames"], 0)
        drafts = issues.plan(stored(new))
        self.assertEqual([d["kind"] for d in drafts], ["lean"])
        self.assertEqual(drafts, issues.plan(stored(old)))
        edited = stored(new)
        edited["paired"]["changedGames"] = 1
        with tempfile.TemporaryDirectory() as folder, self.assertRaisesRegex(issues.PublishError, "not accepted"):
            issues.publish(edited, "owner/game", folder, dry_run=True)


def table_engine(table, reason="table"):
    """A fixture prototypes/showdown/rules.js that reads each game's winner from table."""
    rows = {seed: {"cowboy": cowboy_first, "wizard": wizard_first} for seed, (cowboy_first, wizard_first) in table.items()}
    return ("const RESULTS = %s;\n"
            "export function createShowdown(seed, {first}) { return {seed, first, turn: 0, result: null}; }\n"
            "export function playTurn(state) {\n"
            "  const winner = RESULTS[state.seed][state.first];\n"
            "  return {state: {...state, turn: 1, result: {winner, reason: %s}}, events: []};\n"
            "}\n") % (json.dumps(rows), json.dumps(reason))


@unittest.skipUnless(shutil.which("node") and shutil.which("git"), "needs node and git")
class PairedRunnerTests(unittest.TestCase):
    """The real runner and build_report on fixture engines committed to a temporary Git repository."""

    @classmethod
    def setUpClass(cls):
        cls.repo = tempfile.mkdtemp(prefix="night-watch-paired-")
        cls.addClassCleanup(shutil.rmtree, cls.repo, ignore_errors=True)
        subprocess.run(["git", "init", "-q", cls.repo], check=True)
        cls.flipped_base = cls.commit({"package.json": '{"type": "module"}', "src/game/engine.js": "",
                                       "prototypes/showdown/rules.js": table_engine(BASELINE_TABLE)})
        cls.flipped = cls.commit({"prototypes/showdown/rules.js": table_engine(CANDIDATE_TABLE)})
        # The rules file changes again, but no game result does.
        cls.control = cls.commit({"prototypes/showdown/rules.js": table_engine(CANDIDATE_TABLE, reason="table v2")})

    @classmethod
    def commit(cls, files):
        for name, body in files.items():
            path = Path(cls.repo, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body)
        git = ["git", "-C", cls.repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        subprocess.run(git + ["add", "-A"], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "fixture"], check=True)
        return subprocess.run(git + ["rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

    def report(self, baseline, candidate):
        config = balance.validate_config({"repo": self.repo, "baseline": baseline, "candidate": candidate,
                                          "mode": "showdown", "firstSeed": 10, "count": 5})
        report = balance.build_report(config, "on-demand")
        self.assertEqual(lean.recheck(stored(report["receipt"])), [])
        return report

    def test_net_zero_aggregate_change_flips_winners_and_draws(self):
        report = self.report(self.flipped_base, self.flipped)
        base, cand = report["baseline"]["counts"], report["candidate"]["counts"]
        self.assertEqual((base["outcomes"], cand["outcomes"]), (BASELINE_STREAM, CANDIDATE_STREAM))
        self.assertEqual({k: v for k, v in base.items() if k != "outcomes"}, AGGREGATE)
        self.assertEqual({k: v for k, v in cand.items() if k != "outcomes"}, AGGREGATE)
        self.assertEqual(report["state"], "steady", report["message"])
        self.assertEqual(report["receipt"]["paired"], NET_ZERO_PAIRED)

    def test_unchanged_results_and_the_same_commit_report_zero_changes(self):
        for baseline, same in ((self.flipped, False), (self.control, True)):
            with self.subTest(same_commit=same):
                receipt = self.report(baseline, self.control)["receipt"]
                self.assertEqual(receipt["sameCommit"], same)
                self.assertEqual(receipt["samples"]["candidate"]["outcomes"], CANDIDATE_STREAM)
                self.assertEqual(receipt["samples"]["baseline"]["outcomes"], CANDIDATE_STREAM)
                self.assertEqual({k: receipt["paired"][k] for k in ("games", "changedGames", "changedDeals", "examples")},
                                 {"games": 10, "changedGames": 0, "changedDeals": 0, "examples": []})
                self.assertEqual(receipt["paired"]["byStartingSide"]["cowboy"]["changedGames"]
                                 + receipt["paired"]["byStartingSide"]["wizard"]["changedGames"], 0)
        # The control commit did change the rules file.
        receipt = self.report(self.flipped, self.control)["receipt"]
        self.assertNotEqual(receipt["baseline"]["rulesBlob"], receipt["candidate"]["rulesBlob"])


if __name__ == "__main__":
    unittest.main()

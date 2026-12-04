"""The offline `server.py verify --receipt FILE` command: receipt consistency through lean.recheck, nothing executed."""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import balance
import lean
import server

SERVER = str(Path(__file__).resolve().parent / "server.py")
SHA_A, SHA_B = "a" * 40, "b" * 40
PROVENANCE = {"bot": "playTurn level 2 (both seats)", "repository": "owner/game", "candidateRules": "blob-1",
              "baselineRules": "blob-1", "runner": None, "commands": []}
RULES = "prototypes/showdown/rules.js"
RULES_TEMPLATE = (
    "export function createShowdown(seed, {first}) { return {seed, first, result: null}; }\n"
    "export function playTurn(state) {\n"
    "  const winner = state.seed %% 3 === 2 ? null : state.seed %% 3 === 0 ? state.first : %s;\n"
    "  return {state: {...state, result: {winner, reason: 'fixture'}}};\n"
    "}\n"
)

# Recorded by Night Watch 0.2.0 before paired evidence existed: docs/evidence/night-shift/receipt.json in the game
# repository (blob 1b5121fac254dfddc06813b63fb19c34f91b590c, added in commit 0107800b00b8).
RECORDED_0_2_0 = {
    'schema': 'night-watch-receipt/1', 'generatedAt': '2026-11-20T07:46:17Z', 'trigger': 'on-demand', 'mode': 'showdown',
    'bot': 'playTurn level 2 (both seats)', 'repository': 'alejandro-publius/cowboys-vs-wizards',
    'candidate': {'ref': 'e813ae8', 'commit': 'e813ae8a3fdb5efbda75caddc28805d407ae8802',
                  'rulesBlob': '66538aca2b7660c8bd7717a03dee364f8489c184'},
    'baseline': {'ref': '6b6caef', 'commit': '6b6caeff465be6175eb2fe62ae16b3c54ead2598',
                 'rulesBlob': '66538aca2b7660c8bd7717a03dee364f8489c184'},
    'sameCommit': False,
    'seeds': {'from': 0, 'to': 999, 'deals': 1000, 'gamesPerDeal': 2, 'games': 2000},
    'rulesTests': {'state': 'passed', 'tests': 361},
    'samples': {
        'candidate': {'games': 2000, 'cowboy': 1188, 'wizard': 812, 'draw': 0, 'first': 1142, 'second': 858,
                      'byStartingSide': {'cowboy': {'cowboy': 665, 'wizard': 335, 'draw': 0},
                                         'wizard': {'cowboy': 523, 'wizard': 477, 'draw': 0}}},
        'baseline': {'games': 2000, 'cowboy': 1188, 'wizard': 812, 'draw': 0, 'first': 1142, 'second': 858,
                     'byStartingSide': {'cowboy': {'cowboy': 665, 'wizard': 335, 'draw': 0},
                                        'wizard': {'cowboy': 523, 'wizard': 477, 'draw': 0}}}},
    'measured': {
        'candidate': {'firstPlayer': {'wins': 1142, 'decisive': 2000, 'share': 57.1, 'ci95': [54.92, 59.25]},
                      'cowboy': {'wins': 1188, 'decisive': 2000, 'share': 59.4, 'ci95': [57.23, 61.53]},
                      'drawShare': 0.0},
        'baseline': {'firstPlayer': {'wins': 1142, 'decisive': 2000, 'share': 57.1, 'ci95': [54.92, 59.25]},
                     'cowboy': {'wins': 1188, 'decisive': 2000, 'share': 59.4, 'ci95': [57.23, 61.53]},
                     'drawShare': 0.0}},
    'band': None,
    'lean': {'verdict': 'unconfigured', 'firstPlayer': None, 'faction': None},
    'shift': {'state': 'steady', 'threshold': 10,
              'message': 'Faction results and first-seat growth stayed within the 10 pp alert threshold.'},
    'cards': {'measured': False,
              'note': 'The runner records faction and seat outcomes only. No per-card data is measured.'},
    'specChanges': [],
    'method': {'interval': 'Wilson score 95%',
               'note': 'Shares are over decisive games. Games are treated as independent, an approximation: in Showdown '
                       'mode each deal is played twice, once with each faction moving first.'},
    'runner': {'path': 'apps/night-watch/backend/showdown_sim.mjs',
               'sha256': 'fb58b78a932f5b603f597a1d1db2829a444a9741e5e450633ae8a2917e0335b3', 'node': 'v26.0.0'},
    'commands': [
        'python3 apps/night-watch/backend/server.py evaluate --repo <checkout> --baseline '
        '6b6caeff465be6175eb2fe62ae16b3c54ead2598 --candidate e813ae8a3fdb5efbda75caddc28805d407ae8802 --mode '
        'showdown --first-seed 0 --count 1000 --out receipt.json',
        'git -C <checkout> archive --format=tar e813ae8a3fdb5efbda75caddc28805d407ae8802 -- package.json src '
        'prototypes/showdown | tar -x -C <snapshot>',
        'node apps/night-watch/backend/showdown_sim.mjs <snapshot> 0 1000 out.json'],
    'findings': [],
}


def record(baseline, candidate, deals, mode="showdown", band=None, base=SHA_A, cand=SHA_A):
    state, message = balance.judge({"count": deals, "threshold": 10}, baseline, candidate)
    return {"at": "2026-12-04T00:00:00Z", "source": "on-demand", "firstSeed": 0, "count": deals, "threshold": 10,
            "mode": mode, "band": band, "state": state, "message": message,
            "baseline": {"ref": "main", "commit": base, "counts": baseline},
            "candidate": {"ref": "work", "commit": cand, "counts": candidate},
            "rules": {"state": "passed", "tests": 3}, "changes": []}


def minimal_receipt(commands=()):
    """The real generator's receipt for 1,000 same-commit Showdown deals with a first-player lean."""
    counts = {"games": 2000, "cowboy": 1000, "wizard": 1000, "draw": 0, "first": 1200, "second": 800}
    return lean.build_receipt(record(counts, counts, 1000, band={"low": 45, "high": 55}),
                              dict(PROVENANCE, commands=list(commands)))


def stream_counts(outcomes):
    """Showdown counts for one C/W/D stream, cowboy-first then wizard-first at each seed, with the stream attached."""
    counts = {"games": len(outcomes), "cowboy": 0, "wizard": 0, "draw": 0, "first": 0, "second": 0,
              "byStartingSide": {side: {"cowboy": 0, "wizard": 0, "draw": 0} for side in ("cowboy", "wizard")}}
    for index, symbol in enumerate(outcomes):
        first, winner = ("cowboy", "wizard")[index % 2], {"C": "cowboy", "W": "wizard", "D": "draw"}[symbol]
        counts[winner] += 1
        counts["byStartingSide"][first][winner] += 1
        if winner != "draw":
            counts["first" if winner == first else "second"] += 1
    counts["outcomes"] = outcomes
    return counts


def write(folder, name, content):
    path = os.path.join(folder, name)
    if isinstance(content, (dict, list)):
        content = json.dumps(content, indent=2)
    Path(path).write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    return path


def run_main(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = server.main(argv)
    return code, out.getvalue(), err.getvalue()


def corrupt(receipt, edit):
    copy = json.loads(json.dumps(receipt))
    edit(copy)
    return copy


def git_repo(test, revisions):
    """A temporary Git checkout with one commit per {path: text} revision, removed after the test."""
    directory = tempfile.mkdtemp(prefix="night-watch-verify-repo-")
    test.addCleanup(shutil.rmtree, directory, ignore_errors=True)
    git = ["git", "-C", directory, "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-q", directory], check=True)
    for files in revisions:
        for name, body in files.items():
            Path(directory, name).parent.mkdir(parents=True, exist_ok=True)
            Path(directory, name).write_text(body)
        subprocess.run(git + ["add", "-A"], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "revision"], check=True)
    return os.path.realpath(directory)


class VerifyCommandTests(unittest.TestCase):
    def assert_refused(self, result, path, reason=None):
        code, out, err = result
        self.assertEqual((code, out), (1, ""), err)
        self.assertTrue(err.startswith("Night Watch did not verify %s. " % path), err)
        self.assertNotIn("Traceback", err)
        if reason:
            self.assertIn(reason, err)

    def test_minimal_receipt_verifies_offline_and_runs_nothing(self):
        with tempfile.TemporaryDirectory(prefix="night-watch-verify-") as folder:
            replayed = os.path.join(folder, "replayed")
            receipt = minimal_receipt(["touch " + replayed, "python3 -c \"open(%r, 'w')\"" % replayed])
            path = write(folder, "receipt.json", receipt)
            data = os.path.join(folder, "data")
            blocked = AssertionError("verify must not start a process or look up a tool")
            with patch.dict(os.environ, {"NIGHT_WATCH_DATA_DIR": data}), patch("subprocess.Popen", side_effect=blocked), \
                    patch("os.system", side_effect=blocked), patch("shutil.which", side_effect=blocked):
                code, out, err = run_main(["verify", "--receipt", path])
            self.assertFalse(os.path.exists(replayed))
            self.assertFalse(os.path.exists(data))
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Night Watch verified receipt consistency: %s\n" % path, out)
        self.assertIn("Showdown receipt (night-watch-receipt/1): candidate aaaaaaaaaaaa, baseline is the same commit;"
                      " seeds 0-999, 1000 deals x 2 = 2000 games.", out)
        self.assertIn("Candidate counts: 1000 Cowboy wins, 1000 Wizard wins, 0 draws; 1200 first-player wins,"
                      " 800 second-player wins.", out)
        self.assertIn("Shares of 2000 decisive games: first player 60.00% (95% CI 57.84-62.13%);"
                      " Cowboy 50.00% (95% CI 47.81-52.19%).", out)
        self.assertIn("Lean verdict: lean (target band 45-55%). Findings: 1.\n    - " + receipt["findings"][0]["title"], out)
        self.assertIn("consistency only", out)
        self.assertIn("Nothing was run, including the commands it lists; the separate evaluate command runs the rules"
                      " tests and bots.", out)

    def test_recorded_0_2_0_receipt_still_verifies(self):
        with tempfile.TemporaryDirectory(prefix="night-watch-verify-") as folder:
            code, out, err = run_main(["verify", "--receipt", write(folder, "receipt.json", RECORDED_0_2_0)])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("candidate e813ae8a3fdb, baseline 6b6caeff465b; seeds 0-999, 1000 deals x 2 = 2000 games.", out)
        self.assertIn("1188 Cowboy wins, 812 Wizard wins, 0 draws; 1142 first-player wins, 858 second-player wins.", out)
        self.assertIn("first player 57.10% (95% CI 54.92-59.25%); Cowboy 59.40% (95% CI 57.23-61.53%).", out)
        self.assertIn("Lean verdict: unconfigured (no target band). Findings: none.", out)
        self.assertNotIn("Paired", out)

    def test_lane_receipt_verifies(self):
        counts = {"cowboy": 6, "wizard": 3, "draw": 1, "first": 5, "second": 4}
        receipt = lean.build_receipt(record(counts, counts, 10, mode="lanes"), dict(PROVENANCE, bot="cpu vs cpu"))
        with tempfile.TemporaryDirectory(prefix="night-watch-verify-") as folder:
            code, out, err = run_main(["verify", "--receipt", write(folder, "receipt.json", receipt)])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Lane duel receipt (night-watch-receipt/1): candidate aaaaaaaaaaaa, baseline is the same commit;"
                      " seeds 0-9, 10 games.", out)
        self.assertIn("Candidate counts: 6 Cowboy wins, 3 Wizard wins, 1 draw; 5 first-player wins, 4 second-player wins.", out)

    def test_corrupted_measurement_is_refused(self):
        mismatch = "The receipt's measured shares or verdicts do not match its counts."
        cases = (
            ("share.json", minimal_receipt(), lambda r: r["measured"]["candidate"]["cowboy"].update(share=51.0), mismatch),
            ("interval.json", minimal_receipt(), lambda r: r["measured"]["candidate"]["firstPlayer"].update(ci95=[55.01, 62.13]),
             mismatch),
            ("moved-win.json", minimal_receipt(), lambda r: r["samples"]["candidate"].update(first=1199, second=801), mismatch),
            ("findings.json", minimal_receipt(), lambda r: r["findings"].clear(), "The receipt's findings do not match its verdicts."),
            ("recorded.json", RECORDED_0_2_0, lambda r: r["measured"]["candidate"]["cowboy"].update(share=50.0), mismatch),
        )
        with tempfile.TemporaryDirectory(prefix="night-watch-verify-") as folder:
            for name, receipt, edit, reason in cases:
                with self.subTest(name):
                    path = write(folder, name, corrupt(receipt, edit))
                    self.assert_refused(run_main(["verify", "--receipt", path]), path, reason)

    def test_malformed_or_unreadable_files_are_refused_clearly(self):
        text = json.dumps(minimal_receipt(), indent=2)
        impossible = corrupt(minimal_receipt(), lambda r: r["samples"]["candidate"].update(cowboy=2100, wizard=-100))
        with tempfile.TemporaryDirectory(prefix="night-watch-verify-") as folder:
            cases = (
                (write(folder, "truncated.json", text[: len(text) // 2]), "The file is not valid JSON ("),
                (write(folder, "empty.json", ""), "The file is not valid JSON ("),
                (write(folder, "binary.json", b"\xff\xfe{\x00}"), "The file is not UTF-8 text."),
                (write(folder, "list.json", [1, 2]), "This is not a night-watch-receipt/1 receipt."),
                (write(folder, "bare.json", {"schema": lean.SCHEMA}), None),
                (write(folder, "shape.json", corrupt(minimal_receipt(), lambda r: r["samples"].update(candidate=[1]))), None),
                (write(folder, "impossible.json", impossible), None),
                (os.path.join(folder, "missing.json"), "The file could not be read (No such file or directory)."),
                (folder, "The file could not be read ("),
            )
            for path, reason in cases:
                with self.subTest(os.path.basename(path)):
                    self.assert_refused(run_main(["verify", "--receipt", path]), path, reason)

    def test_help_says_it_checks_consistency_and_evaluate_runs_rules_and_bots(self):
        for argv, wanted in ((["verify", "--help"], ["Verify receipt consistency offline.",
                                                     "The separate evaluate command runs the rules tests and bots"]),
                             (["--help"], ["verify receipt consistency offline; runs no rules or bots (evaluate does)"])):
            with self.subTest(argv=argv):
                out = io.StringIO()
                with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as stop:
                    server.main(argv)
                self.assertEqual(stop.exception.code, 0)
                for phrase in wanted:
                    self.assertIn(phrase, " ".join(out.getvalue().split()))
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as stop:
            server.main(["verify"])
        self.assertEqual(stop.exception.code, 2)
        self.assertIn("--receipt", err.getvalue())

    def test_command_line_needs_no_tools_tokens_or_data_folder(self):
        """The real entry point, with no PATH (no git, node, gh or kirocrew), no tokens and an empty HOME."""
        with tempfile.TemporaryDirectory(prefix="night-watch-verify-") as folder:
            home = os.path.join(folder, "home")
            os.mkdir(home)
            good = write(folder, "receipt.json", minimal_receipt())
            bad = write(folder, "bad.json", corrupt(minimal_receipt(), lambda r: r["measured"]["candidate"]["firstPlayer"]
                                                    .update(share=59.0)))
            ok, refused = [subprocess.run([sys.executable, "-B", SERVER, "verify", "--receipt", path], env={"HOME": home},
                                          cwd=folder, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
                           for path in (good, bad)]
            self.assertEqual(os.listdir(home), [])
        self.assertEqual((ok.returncode, ok.stderr), (0, ""))
        self.assertTrue(ok.stdout.startswith("Night Watch verified receipt consistency: %s\n" % good), ok.stdout)
        self.assertEqual((refused.returncode, refused.stdout), (1, ""))
        self.assertEqual(refused.stderr, "Night Watch did not verify %s. The receipt's measured shares or verdicts do not"
                                         " match its counts.\n" % bad)

    def test_paired_counts_are_reported_and_rechecked_when_the_receipt_has_them(self):
        receipt = lean.build_receipt(record(stream_counts("CWCCWWDC"), stream_counts("WCCCWDDC"), 4, cand=SHA_B), PROVENANCE)
        if receipt.get("paired") is None:
            self.skipTest("this lean.build_receipt adds no paired block; receipts without one verify as before")
        paired = receipt["paired"]
        with tempfile.TemporaryDirectory(prefix="night-watch-verify-") as folder:
            code, out, err = run_main(["verify", "--receipt", write(folder, "receipt.json", receipt)])
            self.assertEqual((code, err), (0, ""))
            self.assertIn("Paired with the baseline: %d of %d games changed winner, in %d of 4 deals." % (
                paired["changedGames"], paired["games"], paired["changedDeals"]), out)
            for side, label in (("cowboy", "Cowboy"), ("wizard", "Wizard")):
                entry = paired["byStartingSide"][side]
                self.assertIn("%s first: %d of %d games changed; Cowboy wins: %d in the baseline, %d in the candidate." % (
                    label, entry["changedGames"], entry["games"], entry["baselineCowboyWins"], entry["candidateCowboyWins"]), out)
            for name, edit in (("changed", lambda r: r["paired"].update(changedGames=r["paired"]["changedGames"] + 1)),
                               ("stream", lambda r: r["samples"]["candidate"].update(outcomes="CWCCWWDC"))):
                with self.subTest(name):
                    path = write(folder, name + ".json", corrupt(receipt, edit))
                    self.assert_refused(run_main(["verify", "--receipt", path]), path)

    @unittest.skipUnless(shutil.which("node") and shutil.which("git"), "needs node and git")
    def test_receipt_generated_by_evaluate_verifies(self):
        # Seed 1 is a Cowboy win from both seats in the baseline; the candidate gives it to whoever moves first.
        repo = git_repo(self, [{"package.json": '{"type": "module"}', "src/game/engine.js": "",
                                RULES: RULES_TEMPLATE % "'cowboy'"},
                               {RULES: RULES_TEMPLATE % "state.first"}])
        with tempfile.TemporaryDirectory(prefix="night-watch-verify-") as folder:
            path = os.path.join(folder, "receipt.json")
            with patch.dict(os.environ, {"NIGHT_WATCH_DATA_DIR": os.path.join(folder, "data")}):
                code, _, err = run_main(["evaluate", "--repo", repo, "--baseline", "HEAD~1", "--candidate", "HEAD",
                                         "--count", "4", "--out", path])
                self.assertEqual(code, 0, err)
                receipt = json.loads(Path(path).read_text())
                code, out, err = run_main(["verify", "--receipt", path])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("candidate %s, baseline %s; seeds 0-3, 4 deals x 2 = 8 games." % (
            receipt["candidate"]["commit"][:12], receipt["baseline"]["commit"][:12]), out)
        self.assertIn("Candidate counts: 3 Cowboy wins, 3 Wizard wins, 2 draws; 6 first-player wins, 0 second-player wins.", out)
        self.assertIn("Findings: 1.\n    - " + receipt["findings"][0]["title"], out)
        if receipt.get("paired") is not None:
            self.assertEqual((receipt["paired"]["changedGames"], receipt["paired"]["changedDeals"]), (1, 1))
            self.assertIn("Paired with the baseline: 1 of 8 games changed winner, in 1 of 4 deals.", out)

    def test_issues_command_still_dry_runs(self):
        receipt = minimal_receipt()
        with tempfile.TemporaryDirectory(prefix="night-watch-verify-") as folder, \
                patch.dict(os.environ, {"NIGHT_WATCH_DATA_DIR": os.path.join(folder, "data")}), \
                patch("subprocess.Popen", side_effect=AssertionError("a dry run must not call gh")):
            code, out, err = run_main(["issues", "--receipt", write(folder, "receipt.json", receipt)])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("DRY RUN %s: %s" % (receipt["findings"][0]["key"], receipt["findings"][0]["title"]), out)


if __name__ == "__main__":
    unittest.main()

"""Release checks for the locked Showdown test checkout: full and shallow game checkouts, the default mode and
actionable dependency errors. Each test builds its own temporary Git repositories and writes nothing else."""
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
import server

HAS_GIT = bool(shutil.which("git"))
HAS_TOOLS = all(shutil.which(tool) for tool in ("git", "node", "npm"))
# Fixture repositories ignore the developer's own Git configuration (signing, hooks, filters, default branch).
FIXTURE_ENV = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
FIXTURE_ENV.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

RULES = ("export const createShowdown = (seed, {first}) => ({first, result: null});\n"
         "export const playTurn = state => ({state: {result: {winner: state.first, reason: 'fixture'}}});\n")
CONTEXT_TEST = (
    "import test from 'node:test';\nimport assert from 'node:assert/strict';\n"
    "import {execFileSync} from 'node:child_process';\n"
    "const git = (...args) => execFileSync('git', args, {encoding: 'utf8'}).trim();\n"
    "test('runs at the committed commit in its own Git context', () => {\n"
    "  assert.equal(git('branch', '--show-current'), '');\n"
    "  assert.match(git('rev-parse', 'HEAD'), /^[0-9a-f]{40}$/);\n"
    "});\n")
# Written the way the game's pinned-input tests report a commit that a shallow clone lacks.
PINNED_TEST = (
    "import test from 'node:test';\nimport assert from 'node:assert/strict';\n"
    "import {spawnSync} from 'node:child_process';\n"
    "const PINNED = '%s';\n"
    "test('reads the pinned commit from Git history', () => {\n"
    "  const found = spawnSync('git', ['cat-file', '-e', PINNED + '^{commit}']).status === 0;\n"
    "  assert.ok(found, 'Cannot read pinned inputs. In a Git clone, run git fetch --depth=1 origin ' + PINNED + ' and retry.');\n"
    "});\n")
LIFECYCLE = "node -e \"require('fs').writeFileSync('lifecycle-ran', '')\""
LANE_SIMULATOR = (
    "import {writeFileSync} from 'node:fs';\n"
    "const arg = name => process.argv[process.argv.indexOf(name) + 1];\n"
    "const from = Number(arg('--from')), count = Number(arg('--count'));\n"
    "writeFileSync(arg('--out'), JSON.stringify({\n"
    "  seeds: {matches: count, from, to: from + count - 1}, bots: {cowboy: 'cpu', wizard: 'cpu'},\n"
    "  byStartingSide: {cowboy: {cowboy: count, wizard: 0}, wizard: {cowboy: 0, wizard: 0}},\n"
    "  results: {cowboy: {wins: count, draws: 0}, wizard: {wins: 0}},\n"
    "}));\n")


def git_output(cwd, *args):
    command = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "init.defaultBranch=main", *args]
    return subprocess.run(command, cwd=cwd, env=FIXTURE_ENV, check=True, capture_output=True, text=True).stdout.strip()


def scratch(test):
    directory = os.path.realpath(tempfile.mkdtemp(prefix="nw-release-test-"))
    test.addCleanup(shutil.rmtree, directory, ignore_errors=True)
    return directory


def commit(repo, files):
    for name, body in files.items():
        path = Path(repo, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    git_output(repo, "add", "-A")
    git_output(repo, "commit", "-q", "-m", "fixture")
    return git_output(repo, "rev-parse", "HEAD")


def game_repo(test, *commits, name="game"):
    """A full game checkout with one commit per file mapping, oldest first. Returns (path, [commit ids])."""
    repo = os.path.join(scratch(test), name)
    git_output(None, "init", "-q", repo)
    return repo, [commit(repo, files) for files in commits]


def shallow_clone(test, repo):
    """A depth-1 clone, as from git clone --depth 1: its history stops at HEAD."""
    clone = os.path.join(scratch(test), "shallow-game")
    git_output(None, "clone", "-q", "--depth", "1", "file://" + repo, clone)
    return clone


def locked_game(test_body=CONTEXT_TEST, dependency=None, scripts=None):
    """Files of a lockfile-bearing Showdown game commit; dependency is an optional (name, version) to lock."""
    package = {"name": "fixture-game", "version": "1.0.0", "type": "module", "scripts": scripts or {}}
    root = {"name": "fixture-game", "version": "1.0.0"}
    packages = {"": root}
    if dependency:
        name, version = dependency
        package["dependencies"] = root["dependencies"] = {name: version}
        packages["node_modules/" + name] = {
            "version": version, "resolved": "https://registry.npmjs.org/%s/-/%s-%s.tgz" % (name, name, version),
            "integrity": "sha512-" + "A" * 86 + "==",
        }
    lock = {"name": "fixture-game", "version": "1.0.0", "lockfileVersion": 3, "requires": True, "packages": packages}
    return {"package.json": json.dumps(package), "package-lock.json": json.dumps(lock),
            "src/game/engine.js": "export const turn = 1;\n", "prototypes/showdown/rules.js": RULES,
            "tests/game/context.test.js": test_body}


def tree_state(path):
    """Size and modification time of every file under path, to show that a checkout was only read."""
    state = {}
    for base, _, names in os.walk(path):
        for name in names:
            stat = os.lstat(os.path.join(base, name))
            state[os.path.relpath(os.path.join(base, name), path)] = (stat.st_size, stat.st_mtime_ns)
    return state


@unittest.skipUnless(HAS_TOOLS, "needs git, node and npm")
class LockedCheckoutTests(unittest.TestCase):
    """The locked Showdown checkout reads the game checkout's objects in place, for full and shallow checkouts."""

    def hostile_home(self):
        """A HOME whose Git config runs a hook and a smudge filter, so borrowing it during checkout leaves a marker."""
        home = scratch(self)
        marker = os.path.join(home, "borrowed")
        hook = Path(home, "hooks", "post-checkout")
        hook.parent.mkdir()
        hook.write_text("#!/bin/sh\ntouch '%s'\n" % marker)
        hook.chmod(0o755)
        Path(home, ".gitconfig").write_text(
            "[core]\n\thooksPath = %s\n[filter \"probe\"]\n\tsmudge = touch '%s' && cat\n" % (hook.parent, marker))
        return home, marker

    def test_full_and_shallow_checkouts_share_objects_without_copying_or_borrowing(self):
        # The regression: git clone --shared quietly copies every object from a shallow checkout, which timed out.
        files = locked_game(scripts={name: LIFECYCLE for name in ("preinstall", "install", "postinstall", "prepare")})
        files.update({".gitattributes": "*.txt filter=probe\n", "notes.txt": "committed\n", ".npmrc": "ignore-scripts=false\n"})
        full, (older, newest) = game_repo(self, files, {"src/game/engine.js": "export const turn = 2;\n"})
        shallow = shallow_clone(self, full)
        home, marker = self.hostile_home()
        for repo, history in ((full, [newest, older]), (shallow, [newest])):
            with self.subTest(shallow=repo == shallow):
                # Live edits, a staged change and installed packages in the game checkout must stay out.
                Path(repo, "src/game/engine.js").write_text("export const turn = 'live';\n")
                Path(repo, "notes.txt").write_text("staged\n")
                git_output(repo, "add", "notes.txt")
                Path(repo, "node_modules", "stale").mkdir(parents=True)
                Path(repo, "node_modules", "stale", "index.js").write_text("")
                before = tree_state(repo)
                dest = os.path.join(scratch(self), "candidate")
                with patch.dict(os.environ, {"HOME": home}):
                    balance.prepare_locked_test_checkout(repo, newest, dest)
                self.assertEqual(tree_state(repo), before)

                self.assertEqual(git_output(dest, "rev-parse", "HEAD"), newest)
                self.assertEqual(git_output(dest, "branch", "--show-current"), "")
                self.assertEqual(git_output(dest, "log", "--format=%H").split(), history)
                self.assertEqual(git_output(dest, "rev-parse", "--is-shallow-repository"), str(repo == shallow).lower())
                self.assertEqual(git_output(dest, "status", "--porcelain", "--untracked-files=no"), "")
                objects = Path(dest, ".git", "objects")
                self.assertEqual((objects / "info" / "alternates").read_text(), os.path.join(repo, ".git", "objects") + "\n")
                self.assertEqual([p.name for p in objects.iterdir() if len(p.name) == 2] + list((objects / "pack").iterdir()), [])

                self.assertEqual(Path(dest, "src/game/engine.js").read_text(), "export const turn = 2;\n")
                self.assertEqual(Path(dest, "notes.txt").read_text(), "committed\n")
                self.assertFalse(Path(dest, "node_modules", "stale").exists())
                self.assertFalse(Path(dest, "lifecycle-ran").exists())
                self.assertFalse(os.path.exists(marker))

    def test_shallow_failure_names_the_missing_commit_and_passes_after_that_fetch(self):
        full = os.path.join(scratch(self), "game")
        git_output(None, "init", "-q", full)
        pinned = commit(full, locked_game())
        commit(full, {"tests/game/pinned.test.js": PINNED_TEST % pinned})
        shallow = shallow_clone(self, full)
        config = balance.validate_config({"repo": shallow, "count": 1})
        self.assertEqual(config["mode"], "showdown")

        report = balance.build_report(config, "on-demand")
        self.assertEqual((report["state"], report["rules"]["state"]), ("failed", "failed"), report)
        self.assertIn("git fetch --depth=1 origin %s" % pinned, report["message"])
        self.assertIn("git fetch --unshallow", report["message"])
        self.assertIn("candidate/tests/game/pinned.test.js", report["detail"])
        self.assertNotIn("file://", report["detail"])

        git_output(shallow, "fetch", "-q", "--depth=1", "origin", pinned)
        report = balance.build_report(config, "on-demand")
        self.assertEqual(report["state"], "steady", report)
        self.assertEqual(report["rules"], {"state": "passed", "tests": 2})
        self.assertEqual(report["candidate"]["counts"]["games"], 2)

    def test_cold_npm_cache_names_the_package_and_how_to_fill_the_cache(self):
        repo, (head,) = game_repo(self, locked_game(dependency=("night-watch-cold-cache-probe", "1.0.0")))
        dest = os.path.join(scratch(self), "candidate")
        # An empty HOME gives npm an empty cache; npm ci --offline fails without downloading anything.
        with patch.dict(os.environ, {"HOME": scratch(self)}):
            with self.assertRaises(balance.CheckError) as caught:
                balance.prepare_locked_test_checkout(repo, head, dest)
        message = str(caught.exception)
        self.assertIn("missing night-watch-cold-cache-probe@1.0.0 from the candidate's package-lock.json", message)
        self.assertIn("run npm ci --ignore-scripts once in a checkout of commit %s" % head[:10], message)
        self.assertIn("ENOTCACHED", caught.exception.detail)
        self.assertEqual(balance.locked_package("https://registry.npmjs.org/@esbuild/darwin-arm64/-/darwin-arm64-0.28.2.tgz"),
                         "@esbuild/darwin-arm64@0.28.2")

    def test_locked_checkout_needs_the_showdown_rules_before_it_builds_anything(self):
        files = locked_game()
        del files["prototypes/showdown/rules.js"]
        repo, (head,) = game_repo(self, files)
        dest = os.path.join(scratch(self), "candidate")
        with self.assertRaisesRegex(balance.CheckError, r"has no prototypes/showdown/rules\.js.*lanes mode"):
            balance.prepare_locked_test_checkout(repo, head, dest)
        self.assertFalse(os.path.exists(dest))

    def test_missing_objects_give_an_actionable_error(self):
        repo, (head,) = game_repo(self, locked_game())
        blob = git_output(repo, "rev-parse", head + ":src/game/engine.js")
        os.remove(os.path.join(repo, ".git", "objects", blob[:2], blob[2:]))
        with self.assertRaisesRegex(balance.CheckError, "objects of commit %s are missing" % head[:10]):
            balance.prepare_locked_test_checkout(repo, head, os.path.join(scratch(self), "candidate"))

    def test_object_folder_path_must_fit_on_one_alternates_line(self):
        repo, (head,) = game_repo(self, locked_game(), name="game\nnext")
        dest = os.path.join(scratch(self), "candidate")
        with self.assertRaisesRegex(balance.CheckError, "control characters"):
            balance.prepare_locked_test_checkout(repo, head, dest)
        self.assertFalse(os.path.exists(dest))


class DefaultModeTests(unittest.TestCase):
    """New settings use Showdown; saved or explicit lanes settings keep the lane duel."""

    @unittest.skipUnless(HAS_GIT, "needs git")
    def test_new_settings_use_showdown_and_saved_lanes_settings_keep_lanes(self):
        repo, _ = game_repo(self, {"README.md": "fixture\n"})
        self.assertEqual(balance.DEFAULT_CONFIG["mode"], "showdown")
        self.assertEqual(balance.validate_config({"repo": repo})["mode"], "showdown")
        with patch.dict(os.environ, {"NIGHT_WATCH_DATA_DIR": scratch(self)}):
            self.assertEqual(server.load_config()["mode"], "showdown")
            server.save_config({"repo": repo, "mode": "lanes"})
            self.assertEqual(server.load_config()["mode"], "lanes")

    @unittest.skipUnless(HAS_GIT and shutil.which("node"), "needs git and node")
    def test_explicit_lanes_run_still_uses_the_lane_simulator_on_an_archive_snapshot(self):
        repo, _ = game_repo(self, {
            "package.json": '{"type": "module"}', "package-lock.json": "{}",
            "src/game/engine.js": "export const turn = 1;\n",
            "scripts/play-match.mjs": "", "scripts/simulate-matches.mjs": LANE_SIMULATOR,
            "tests/game/archive.test.js": (
                "import test from 'node:test';\nimport assert from 'node:assert/strict';\n"
                "import {existsSync} from 'node:fs';\n"
                "test('lanes test from a git archive snapshot', () => assert.equal(existsSync('.git'), false));\n"),
        })
        report = balance.build_report(balance.validate_config({"repo": repo, "mode": "lanes", "count": 3}), "on-demand")
        self.assertEqual((report["mode"], report["state"]), ("lanes", "steady"), report)
        self.assertEqual(report["rules"], {"state": "passed", "tests": 1})
        self.assertEqual(report["candidate"]["counts"]["cowboy"], 3)

    @unittest.skipUnless(HAS_GIT, "needs git")
    def test_shallow_checkout_ref_error_says_how_to_fetch_older_commits(self):
        full, _ = game_repo(self, {"README.md": "one\n"}, {"README.md": "two\n"})
        shallow = shallow_clone(self, full)
        with self.assertRaisesRegex(balance.ConfigError, r"shallow clone.*git fetch --unshallow"):
            balance.validate_config({"repo": shallow, "baseline": "HEAD~1"})
        with self.assertRaises(balance.ConfigError) as caught:
            balance.validate_config({"repo": full, "baseline": "HEAD~5"})
        self.assertNotIn("shallow", str(caught.exception))


if __name__ == "__main__":
    unittest.main()

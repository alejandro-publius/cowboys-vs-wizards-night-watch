"""Paired balance comparison of two Git refs of the Cowboys vs Wizards repository.

Only git, Node and the selected local repo's own engine are executed. There is
no network access and no credential handling.
"""

import hashlib
import json
import math
import os
import posixpath
import re
import shutil
import subprocess
import tarfile
import tempfile
import uuid
from datetime import datetime, timezone
from urllib.parse import unquote, urlencode, urlsplit

import lean

DEFAULT_CONFIG = {
    "repo": "",
    "baseline": "HEAD",
    "candidate": "HEAD",
    "firstSeed": 0,
    "count": 1000,
    "threshold": 10,
    # New settings use Showdown. A saved or explicit "lanes" keeps the retired lane duel.
    "mode": "showdown",
    # Absolute target band for first-player and Cowboy shares, {"low": %, "high": %}, or None.
    # Operator-configured; no design target has been approved, so the default is off.
    "band": None,
    # Opt-in for scheduled runs only: "off" (default, read-only) or "lean" (file one deduplicated
    # `night-watch` issue per out-of-band lean finding that the Night Shift check reproduces).
    "autoIssues": "off",
    # GitHub owner/name for those issues; empty means the checkout's GitHub origin.
    "issueRepo": "",
}
AUTO_ISSUES = ("off", "lean")

# "showdown" plays each deal twice with the first seat swapped (prototypes/showdown/sim.mjs);
# "lanes" runs the retired lane duel through scripts/simulate-matches.mjs. Reports and helpers
# without a mode predate Showdown, so they keep meaning "lanes".
MODES = ("showdown", "lanes")

MAX_COUNT = 10000
MAX_SEED = 2**32 - 1
GIT_TIMEOUT = 15
TEST_TIMEOUT = 45
LOCKED_TEST_TIMEOUT = 240
NPM_CACHE_TIMEOUT = 30
SIM_TIMEOUT = 55
MAX_ARCHIVE_BYTES = 50 * 1024 * 1024
MAX_TEST_CHECKOUT_BYTES = 256 * 1024 * 1024
MAX_CHANGES = 50
CARDS_DIR = ".kiro/specs/duel-card-pipeline/cards"
OBJECT_ID = r"[0-9a-f]{40}(?:[0-9a-f]{24})?"
# Git commands that build the private test checkout read only its own config: no global or system file
# (credential helpers, filters, hooks, URL rewrites), so preparing it borrows nothing from the user's setup.
PRIVATE_GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
NPM_UNCACHED = re.compile(r"request to (\S+) failed: cache mode is 'only-if-cached'")

REQUIRED_PATHS = {
    "lanes": ["package.json", "src/game", "scripts/play-match.mjs", "scripts/simulate-matches.mjs"],
    "showdown": ["package.json", "src/game", "prototypes/showdown/rules.js"],
}
# The candidate's tests import helpers, scripts, the Showdown prototype and one committed evidence file.
OPTIONAL_PATHS = ["scripts", "tests", "src", "prototypes/showdown", "docs/evidence/boundary-properties", CARDS_DIR]
SHOWDOWN_RUNNER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "showdown_sim.mjs")


class ConfigError(Exception):
    """The settings or refs are unusable. Nothing is recorded."""


class CheckError(Exception):
    """A check or simulation failed. The failure is recorded as a report."""

    def __init__(self, message, detail=None):
        super().__init__(message)
        self.detail = detail


# ---------------------------------------------------------------- settings

def _whole_number(value, name):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError("%s must be a whole number." % name)
    return value


def validate_config(raw):
    """Return a clean config dict or raise ConfigError."""
    if not isinstance(raw, dict):
        raise ConfigError("Settings must be a JSON object.")
    unknown = sorted(set(raw) - set(DEFAULT_CONFIG))
    if unknown:
        raise ConfigError("Unknown setting names were sent. Remove %s." % ", ".join(unknown))
    merged = dict(DEFAULT_CONFIG)
    merged.update(raw)

    repo = merged["repo"]
    if not isinstance(repo, str) or not repo.strip():
        raise ConfigError("Choose the local Cowboys vs Wizards checkout by entering its absolute path.")
    repo = repo_root(repo.strip())

    count = _whole_number(merged["count"], "Match count")
    if not 1 <= count <= MAX_COUNT:
        raise ConfigError("Match count must be between 1 and %d." % MAX_COUNT)
    first_seed = _whole_number(merged["firstSeed"], "First seed")
    if not 0 <= first_seed <= MAX_SEED or first_seed + count - 1 > MAX_SEED:
        raise ConfigError("First seed must be 0 or more, and the last seed must not pass %d." % MAX_SEED)

    threshold = merged["threshold"]
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not math.isfinite(threshold):
        raise ConfigError("Threshold must be a number of percentage points.")
    if not 1 <= threshold <= 100:
        raise ConfigError("Threshold must be between 1 and 100 percentage points.")

    mode = merged["mode"]
    if mode not in MODES:
        raise ConfigError("Mode must be one of %s." % ", ".join(MODES))

    try:
        band = lean.validate_band(merged["band"])
    except ValueError as error:
        raise ConfigError(str(error))

    auto = merged["autoIssues"]
    if auto not in AUTO_ISSUES:
        raise ConfigError("Scheduled issues must be one of %s." % ", ".join(AUTO_ISSUES))
    if auto != "off" and (band is None or mode != "showdown"):
        raise ConfigError("Scheduled issues need Showdown mode and a target band.")
    issue_repo = merged["issueRepo"]
    if not isinstance(issue_repo, str) or (issue_repo.strip() and not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9][A-Za-z0-9_.-]*", issue_repo.strip())):
        raise ConfigError("The issue repository must be empty or owner/name.")

    config = {"repo": repo, "firstSeed": first_seed, "count": count, "threshold": threshold, "mode": mode, "band": band,
              "autoIssues": auto, "issueRepo": issue_repo.strip()}
    for name in ("baseline", "candidate"):
        ref = merged[name]
        if not isinstance(ref, str) or not ref.strip() or len(ref) > 200 or re.search(r"[\x00-\x1f\x7f]", ref):
            raise ConfigError("The %s ref must be a short Git branch, tag or commit name." % name)
        config[name] = ref.strip()
    # Fail now when a ref does not resolve, so a bad setting is never saved.
    for name in ("baseline", "candidate"):
        resolve_ref(repo, config[name], name)
    return {key: config[key] for key in DEFAULT_CONFIG}


# ---------------------------------------------------------------- processes

def child_env():
    """A small environment for children, so no unrelated variables are passed on."""
    env = {"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C.UTF-8"}
    for key in ("PATH", "HOME", "TMPDIR"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    return env


def run_command(argv, cwd, timeout, label, stdout=None, extra_env=None):
    env = child_env()
    env.update(extra_env or {})
    try:
        return subprocess.run(
            argv, cwd=cwd, env=env, timeout=timeout, stdin=subprocess.DEVNULL,
            stdout=stdout if stdout is not None else subprocess.PIPE, stderr=subprocess.PIPE,
        )
    except subprocess.TimeoutExpired:
        raise CheckError("%s did not finish within %d seconds. Try a smaller match count." % (label, timeout))
    except OSError:
        raise CheckError("%s could not be started. Check that %s is installed and on PATH." % (label, argv[0]))


def text_of(data):
    return (data or b"").decode("utf-8", errors="replace")


def tail(text, limit=2000):
    text = text.strip()
    return text if len(text) <= limit else "..." + text[-limit:]


def git(repo, args, label, timeout=GIT_TIMEOUT, extra_env=None):
    result = run_command(["git", "-C", repo] + args, None, timeout, label, extra_env=extra_env)
    return result.returncode, text_of(result.stdout).strip(), text_of(result.stderr).strip()


def repo_root(path):
    if not os.path.isabs(path):
        raise ConfigError("The repository path must be absolute, for example /Users/you/cowboys-vs-wizards-board.")
    if not os.path.isdir(path):
        raise ConfigError("The repository folder %s does not exist." % path)
    try:
        code, top, _ = git(path, ["rev-parse", "--show-toplevel"], "git")
    except CheckError as error:
        raise ConfigError(str(error))
    if code != 0 or not top:
        raise ConfigError("%s is not a Git checkout. Enter the top folder of a local clone." % path)
    if os.path.realpath(top) != os.path.realpath(path):
        raise ConfigError("%s is inside a repository. Enter its top folder %s instead." % (path, top))
    return os.path.realpath(path)


def is_shallow(repo):
    """True when the checkout's history stops at a shallow boundary (a --depth clone or fetch)."""
    return git(repo, ["rev-parse", "--is-shallow-repository"], "git")[1] == "true"


def resolve_ref(repo, ref, name="ref"):
    try:
        code, out, _ = git(repo, ["rev-parse", "--verify", "--end-of-options", ref + "^{commit}"], "git")
        found = code == 0 and re.fullmatch(OBJECT_ID, out)
        shallow = not found and is_shallow(repo)
    except CheckError as error:
        raise ConfigError(str(error))
    if not found:
        raise ConfigError("The %s ref '%s' is not a commit in this repository. Fetch it locally or choose another ref.%s" % (
            name, ref, " The checkout is a shallow clone, so older commits are missing: run git fetch --unshallow in it "
                       "to fetch them." if shallow else ""))
    return out


def node_command():
    override = os.environ.get("NIGHT_WATCH_NODE")
    if override:
        return override
    for location in (shutil.which("node"), "/opt/homebrew/bin/node", "/usr/local/bin/node"):
        if location and os.access(location, os.X_OK):
            return location
    raise CheckError("Node is required to run Night Watch. Install Node 22.18 or later.")


# ---------------------------------------------------------------- snapshots

def missing_engine(commit, path, mode):
    hint = " Revisions from before Showdown need the lanes mode." if mode == "showdown" else ""
    return CheckError("Commit %s has no %s. Choose a ref that contains the %s engine and simulator.%s" % (
        commit[:10], path, mode, hint))


def extract_snapshot(repo, commit, dest, mode="lanes"):
    """Write only the needed files of one commit into dest, using git archive."""
    paths = []
    required = REQUIRED_PATHS[mode]
    for path in required + [p for p in OPTIONAL_PATHS if p not in required]:
        code, out, _ = git(repo, ["ls-tree", "--name-only", commit, "--", path], "git")
        if code == 0 and out:
            paths.append(path)
        elif path in required:
            raise missing_engine(commit, path, mode)
    tar_path = dest + ".tar"
    with open(tar_path, "wb") as handle:
        result = run_command(["git", "-C", repo, "archive", "--format=tar", commit, "--"] + paths, None, GIT_TIMEOUT, "git archive", stdout=handle)
    if result.returncode != 0:
        raise CheckError("git archive failed for commit %s." % commit[:10], tail(text_of(result.stderr)))
    os.makedirs(dest)
    root = os.path.realpath(dest)
    total = 0
    with tarfile.open(tar_path) as archive:
        for member in archive.getmembers():
            name = posixpath.normpath(member.name)
            if name.startswith("/") or name == ".." or name.startswith("../"):
                raise CheckError("The archive for commit %s contains an unsafe path and was rejected." % commit[:10])
            target = os.path.realpath(os.path.join(root, name))
            if target != root and not target.startswith(root + os.sep):
                raise CheckError("The archive for commit %s contains an unsafe path and was rejected." % commit[:10])
            if member.isdir():
                os.makedirs(target, exist_ok=True)
            elif member.isreg():
                total += member.size
                if total > MAX_ARCHIVE_BYTES:
                    raise CheckError("The files needed from commit %s are larger than %d MB." % (commit[:10], MAX_ARCHIVE_BYTES // 2**20))
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with archive.extractfile(member) as source, open(target, "wb") as out:
                    shutil.copyfileobj(source, out)
            else:
                raise CheckError("The archive for commit %s contains a link or special file and was rejected." % commit[:10])
    os.remove(tar_path)


def private_git(dest, args, label):
    """Git in the private test checkout: only its own config, and no transport, so it never fetches."""
    return git(dest, ["-c", "protocol.allow=never"] + args, label, extra_env=PRIVATE_GIT_ENV)


def local_history(repo):
    """The checkout's object folder and shallow boundary, which the private test checkout reads in place."""
    paths = []
    for name in ("objects", "shallow"):
        code, out, detail = git(repo, ["rev-parse", "--git-path", name], "git")
        if code != 0 or not out:
            raise CheckError("Could not find the Git objects of the selected checkout.", tail(detail))
        paths.append(os.path.realpath(os.path.join(repo, out)))
    objects, shallow = paths
    # The folder becomes the single line of the private checkout's alternates file.
    if re.search(r"[\x00-\x1f\x7f]", objects):
        raise CheckError("The selected checkout's Git objects are in a folder whose path has control characters. "
                         "Move the checkout to a plain path and run the check again.")
    if not os.path.isdir(objects):
        raise CheckError("The selected checkout's Git objects folder is missing.")
    boundary = []
    if os.path.lexists(shallow):
        try:
            with open(shallow, encoding="ascii") as handle:
                boundary = handle.read().split()
        except (OSError, ValueError):
            boundary = None
        if boundary is None or not all(re.fullmatch(OBJECT_ID, oid) for oid in boundary):
            raise CheckError("The selected checkout's shallow history file could not be read.")
    return objects, boundary


def objects_missing(commit):
    return CheckError("Some Git objects of commit %s are missing from the selected checkout, as in a partial or damaged "
                      "clone. Fetch them there, for example by checking out that commit once, then run the check again."
                      % commit[:10])


def checkout_failure(commit, detail):
    if re.search(r"unable to read|bad object|missing|could not read|corrupt", detail, re.IGNORECASE):
        return str(objects_missing(commit))
    return "Could not check out the candidate's exact commit."


def locked_package(url):
    """name@version of a registry tarball URL such as .../@scope/name/-/name-1.0.0.tgz, else the URL itself."""
    path, _, archive = unquote(urlsplit(url).path).partition("/-/")
    parts = path.strip("/").split("/")
    name = "/".join(parts[-2:]) if len(parts) > 1 and parts[-2].startswith("@") else parts[-1]
    stem = parts[-1] + "-"
    if archive.startswith(stem) and archive.endswith(".tgz") and len(archive) > len(stem) + 4:
        return "%s@%s" % (name, archive[len(stem):-4])
    return url


def locked_dependency_error(stderr, commit):
    """The install failure; a cold npm cache names the missing packages and how to fill the cache."""
    missing = []
    for url in NPM_UNCACHED.findall(stderr):
        package = locked_package(url)
        if package not in missing:
            missing.append(package)
    if not missing and "ENOTCACHED" not in stderr:
        return CheckError("Could not install the candidate's locked test dependencies from the npm cache.", tail(stderr))
    return CheckError(
        "The npm cache on this computer is missing %s from the candidate's package-lock.json. Night Watch installs "
        "test packages offline from that cache. With network access, run npm ci --ignore-scripts once in a checkout of "
        "commit %s to fill it, then run the check again." % (", ".join(missing[:3]) or "a locked package", commit[:10]),
        tail(stderr))


def prepare_locked_test_checkout(repo, commit, dest, mode="showdown"):
    """Check out one commit's full committed test context without borrowing the live index or dependencies.

    A private repository reads the checkout's objects in place (no clone, copy or fetch, so a shallow checkout costs
    the same as a full one) and keeps its own config, refs, index and copy of any shallow boundary. Its Git history
    therefore stops where the checkout's history stops, HEAD is the exact commit, and the checkout is never written.
    Packages come from the local npm cache with lifecycle scripts disabled."""
    # No transport, so a partial clone reports missing blobs instead of fetching them.
    code, tree, _ = git(repo, ["-c", "protocol.allow=never", "ls-tree", "-rlz", commit], "The candidate tree")
    if code != 0:
        raise CheckError("The candidate's tracked test inputs could not be listed.")
    size, links, names = 0, [], []
    for record in tree.split("\0"):
        if not record:
            continue
        metadata, _, name = record.partition("\t")
        file_mode, kind, _, blob_size = metadata.split()
        if kind != "blob":
            raise CheckError("The candidate's test checkout contains an unsupported Git submodule.")
        if not blob_size.isdigit():
            raise objects_missing(commit)
        size += int(blob_size)
        if size > MAX_TEST_CHECKOUT_BYTES:
            raise CheckError("The candidate's test checkout is larger than %d MB." % (MAX_TEST_CHECKOUT_BYTES // 2**20))
        if file_mode == "120000":
            links.append(name)
        names.append(name)
    for path in REQUIRED_PATHS[mode]:
        if not any(name == path or name.startswith(path + "/") for name in names):
            raise missing_engine(commit, path, mode)

    objects, boundary = local_history(repo)
    init = ["git", "init", "--quiet", "--template="] + (["--object-format=sha256"] if len(commit) == 64 else [])
    result = run_command(init + ["--", dest], None, GIT_TIMEOUT, "The private candidate repository",
                         extra_env=PRIVATE_GIT_ENV)
    if result.returncode != 0:
        raise CheckError("Could not create the private candidate repository.", tail(text_of(result.stderr)))
    git_dir = os.path.join(dest, ".git")
    os.makedirs(os.path.join(git_dir, "objects", "info"), exist_ok=True)
    with open(os.path.join(git_dir, "objects", "info", "alternates"), "w", encoding="utf-8") as handle:
        handle.write(objects + "\n")
    if boundary:
        with open(os.path.join(git_dir, "shallow"), "w", encoding="ascii") as handle:
            handle.write("\n".join(boundary) + "\n")
    # No hooks, and an origin that names the local checkout but refuses pushes.
    for key, value in (("core.hooksPath", os.devnull), ("remote.origin.url", repo),
                       ("remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*"),
                       ("remote.origin.pushurl", os.devnull)):
        code, _, detail = private_git(dest, ["config", key, value], "The private candidate repository")
        if code != 0:
            raise CheckError("Could not configure the private candidate repository.", tail(detail))
    code, _, detail = private_git(dest, ["checkout", "--detach", "--quiet", commit], "The isolated candidate checkout")
    # Git reports unreadable objects but can still exit 0 with files left out, so any error line fails the checkout.
    if code != 0 or re.search(r"^(error|fatal):", detail, re.MULTILINE):
        raise CheckError(checkout_failure(commit, detail), tail(detail))
    code, head, _ = private_git(dest, ["rev-parse", "--verify", "HEAD"], "The isolated candidate checkout")
    if code != 0 or head != commit:
        raise CheckError("The private test checkout is not at commit %s." % commit[:10])

    root = os.path.realpath(dest)
    for name in links:
        resolved = os.path.realpath(os.path.join(root, name))
        if os.path.commonpath([root, resolved]) != root:
            raise CheckError("The candidate's test checkout contains a link outside the snapshot.")

    # Use the local npm cache and the candidate's lockfile. Never run package lifecycle scripts here.
    command = ["npm", "ci", "--offline", "--ignore-scripts", "--no-audit", "--no-fund"]
    result = run_command(command, dest, NPM_CACHE_TIMEOUT, "The locked test dependencies")
    if result.returncode != 0:
        raise locked_dependency_error(text_of(result.stderr), commit)


def missing_history(repo, error):
    """A failed locked test run, plus the fetch to try when the checkout's Git history is incomplete."""
    try:
        shallow = is_shallow(repo)
        absent = []
        for line in re.findall(r"git fetch\b.*", error.detail):
            for oid in re.findall(r"\b%s\b" % OBJECT_ID, line):
                if oid not in absent and git(repo, ["-c", "protocol.allow=never", "cat-file", "-e", oid + "^{commit}"],
                                             "git")[0] != 0:
                    absent.append(oid)
    except CheckError:
        return error
    if absent:
        named = absent[:3]
        advice = ("The test output names %s %s, which the game checkout does not have. Run git fetch %sorigin %s in it%s, "
                  "then run the check again." % (
                      "commit" if len(named) == 1 else "commits", ", ".join(oid[:10] for oid in named),
                      "--depth=1 " if shallow else "", " ".join(named),
                      " (or git fetch --unshallow for its whole history)" if shallow else ""))
    elif shallow:
        advice = ("The game checkout is a shallow clone. If a failing test reads older commits, run git fetch --unshallow "
                  "in it, then run the check again.")
    else:
        return error
    return CheckError("%s %s" % (error, advice), error.detail)


def run_game_tests(snapshot, node, mode="lanes", timeout=TEST_TIMEOUT):
    """Run the pure game tests of a snapshot (plus the Showdown rule tests in Showdown mode). Returns (state, test count)."""
    files = []
    for base, _, names in os.walk(os.path.join(snapshot, "tests", "game")):
        files += [os.path.relpath(os.path.join(base, n), snapshot) for n in sorted(names) if n.endswith((".js", ".mjs", ".cjs"))]
    showdown = os.path.join(snapshot, "prototypes", "showdown")
    if mode == "showdown" and os.path.isdir(showdown):
        files += [os.path.join("prototypes", "showdown", n) for n in sorted(os.listdir(showdown)) if n.endswith(".test.js")]
    if not files:
        return "unavailable", None
    result = run_command([node, "--test"] + sorted(files), snapshot, timeout, "The game tests")
    output = text_of(result.stdout) + text_of(result.stderr)
    found = re.search(r"^\D*\btests (\d+)\s*$", output, re.MULTILINE)
    count = int(found.group(1)) if found else None
    if result.returncode != 0:
        raise CheckError("The candidate's game tests failed, so no simulation was run.", tail(output))
    return "passed", count


def simulate(snapshot, node, config):
    if config.get("mode") == "showdown":
        return simulate_showdown(snapshot, node, config)
    out_file = os.path.join(os.path.dirname(snapshot), os.path.basename(snapshot) + "-report.json")
    argv = [
        node, "scripts/simulate-matches.mjs", "--from", str(config["firstSeed"]), "--count", str(config["count"]),
        "--cowboy", "cpu", "--wizard", "cpu", "--out", out_file,
    ]
    result = run_command(argv, snapshot, SIM_TIMEOUT, "The simulation")
    if result.returncode != 0:
        raise CheckError("The simulation failed.", tail(text_of(result.stderr) + text_of(result.stdout)))
    try:
        with open(out_file, encoding="utf-8") as handle:
            return parse_simulation(json.load(handle), config)
    except (OSError, ValueError, KeyError, TypeError):
        raise CheckError("The simulation report could not be read. Check that the simulator writes the expected JSON.")


def simulate_showdown(snapshot, node, config):
    out_file = os.path.join(os.path.dirname(snapshot), os.path.basename(snapshot) + "-showdown.json")
    argv = [node, SHOWDOWN_RUNNER, snapshot, str(config["firstSeed"]), str(config["count"]), out_file]
    result = run_command(argv, snapshot, SIM_TIMEOUT, "The Showdown simulation")
    if result.returncode != 0:
        raise CheckError("The Showdown simulation failed.", tail(text_of(result.stderr) + text_of(result.stdout)))
    try:
        with open(out_file, encoding="utf-8") as handle:
            return parse_showdown(json.load(handle), config)
    except (OSError, ValueError, KeyError, TypeError):
        raise CheckError("The Showdown simulation report could not be read.")


def parse_showdown(data, config):
    """Counts over 2 x deals games: every deal once with each faction moving first."""
    deals = config["count"]
    seeds = data["seeds"]
    if data["mode"] != "showdown" or seeds != {"from": config["firstSeed"], "to": config["firstSeed"] + deals - 1, "deals": deals}:
        raise CheckError("The Showdown simulation covered different deals than requested.", json.dumps(seeds))
    counts = {key: data[key] for key in ("games", "cowboy", "wizard", "draw", "first", "second")}
    if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in counts.values()):
        raise CheckError("The Showdown simulation report has counts that are not whole numbers.")
    if counts["games"] != 2 * deals:
        raise CheckError("The Showdown simulation did not play every deal from both seats.")
    if counts["cowboy"] + counts["wizard"] + counts["draw"] != counts["games"]:
        raise CheckError("The Showdown outcomes do not add up to %d games." % counts["games"])
    if counts["first"] + counts["second"] != counts["cowboy"] + counts["wizard"]:
        raise CheckError("The seat and faction results disagree on the number of wins.")
    seats = {}
    for starter in ("cowboy", "wizard"):
        entry = data["byStartingSide"][starter]
        seats[starter] = {key: entry[key] for key in ("cowboy", "wizard", "draw")}
        if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in seats[starter].values()) \
                or sum(seats[starter].values()) != deals:
            raise CheckError("The Showdown simulation did not report %d games with the %s moving first." % (deals, starter))
    if seats["cowboy"]["cowboy"] + seats["wizard"]["wizard"] != counts["first"]:
        raise CheckError("The Showdown seat counts disagree with the first-player wins.")
    counts["byStartingSide"] = seats
    # Optional per-game stream (C/W/D, each seed's cowboy-first game then its wizard-first game).
    # It must reproduce every count above; output without one is accepted as before.
    if "outcomes" in data:
        problem = lean.stream_problem(data["outcomes"], counts, counts["games"])
        if problem:
            raise CheckError("The Showdown outcome stream %s." % problem)
        counts["outcomes"] = data["outcomes"]
    return counts


def parse_simulation(data, config):
    count = config["count"]
    seeds = data["seeds"]
    if seeds["matches"] != count or seeds["from"] != config["firstSeed"] or seeds["to"] != config["firstSeed"] + count - 1:
        raise CheckError("The simulation covered different seeds than requested.", json.dumps(seeds))
    if data["bots"] != {"cowboy": "cpu", "wizard": "cpu"}:
        raise CheckError("The simulation did not report the requested CPU policies.")
    first = second = 0
    for starter, other in (("cowboy", "wizard"), ("wizard", "cowboy")):
        entry = data["byStartingSide"][starter]
        first += entry[starter]
        second += entry[other]
    counts = {
        "cowboy": data["results"]["cowboy"]["wins"],
        "wizard": data["results"]["wizard"]["wins"],
        "draw": data["results"]["cowboy"]["draws"],
        "first": first,
        "second": second,
    }
    values = list(counts.values())
    if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in values):
        raise CheckError("The simulation report has counts that are not whole numbers.")
    if counts["cowboy"] + counts["wizard"] + counts["draw"] != count:
        raise CheckError("The simulation outcomes do not add up to %d matches." % count)
    if counts["first"] + counts["second"] != counts["cowboy"] + counts["wizard"]:
        raise CheckError("The seat and faction results disagree on the number of wins.")
    return counts


# ---------------------------------------------------------------- comparison

def flatten(value, prefix=""):
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            out.update(flatten(item, prefix + "." + key if prefix else key))
        return out
    if value is None or isinstance(value, (str, int, float, bool)):
        return {prefix: value}
    return {}


def card_changes(base_dir, cand_dir):
    base_cards = os.path.join(base_dir, *CARDS_DIR.split("/"))
    cand_cards = os.path.join(cand_dir, *CARDS_DIR.split("/"))
    if not (os.path.isdir(base_cards) and os.path.isdir(cand_cards)):
        return []
    changes = []
    for filename in sorted(set(os.listdir(base_cards)) & set(os.listdir(cand_cards))):
        if not filename.endswith(".json"):
            continue
        try:
            with open(os.path.join(base_cards, filename), encoding="utf-8") as handle:
                old = flatten(json.load(handle))
            with open(os.path.join(cand_cards, filename), encoding="utf-8") as handle:
                new = flatten(json.load(handle))
        except (OSError, ValueError):
            continue
        for field in sorted(set(old) & set(new)):
            if old[field] != new[field]:
                changes.append({
                    "card": new.get("name") or old.get("name") or filename[:-5],
                    "field": field, "old": old[field], "new": new[field],
                })
    return changes[:MAX_CHANGES]


def checkout_repository(repo):
    """The GitHub owner/name of the checkout: origin first, else the one GitHub remote it has."""
    code, origin, _ = git(repo, ["config", "--get", "remote.origin.url"], "git")
    slug = github_repository(origin) if code == 0 else None
    if slug:
        return slug
    code, names, _ = git(repo, ["remote"], "git")
    slugs = set()
    for name in (names.split() if code == 0 else []):
        code, url, _ = git(repo, ["config", "--get", "remote.%s.url" % name], "git")
        found = github_repository(url) if code == 0 else None
        if found:
            slugs.add(found)
    return slugs.pop() if len(slugs) == 1 else None


def github_repository(origin):
    if origin.startswith("git@github.com:"):
        slug = origin.removeprefix("git@github.com:")
    else:
        url = urlsplit(origin)
        if url.scheme not in ("https", "ssh") or url.hostname != "github.com":
            return None
        slug = url.path.removeprefix("/")
    slug = slug.rstrip("/").removesuffix(".git")
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9][A-Za-z0-9_.-]*", slug):
        return slug
    return None


def issue_url(repo, record):
    code, origin, _ = git(repo, ["config", "--get", "remote.origin.url"], "git")
    try:
        slug = github_repository(origin) if code == 0 else None
    except ValueError:
        return None
    if not slug:
        return None
    base, cand = record["baseline"], record["candidate"]
    title = "Night Watch %s on %s" % (record["state"], cand["commit"][:10])
    lines = [
        record["message"],
        "",
        "Baseline: %s" % base["commit"],
        "Candidate: %s" % cand["commit"],
        "Shared seeds: %d–%d (%s, CPU vs. CPU)" % (
            record["firstSeed"], record["firstSeed"] + record["count"] - 1,
            "%d Showdown deals, each played from both seats" % record["count"] if record.get("mode") == "showdown"
            else "%d lane matches per revision" % record["count"],
        ),
    ]
    for label, side in (("Baseline", base), ("Candidate", cand)):
        if side["counts"] is not None:
            counts = side["counts"]
            lines.append("%s: %d Cowboy wins, %d Wizard wins, %d draws." % (
                label, counts["cowboy"], counts["wizard"], counts["draw"],
            ))
    for change in record["changes"][:10]:
        lines.append("- %s %s: %s → %s" % (change["card"], change["field"], change["old"], change["new"]))
    if record.get("detail"):
        lines.extend(("", "Check output", tail(record["detail"], 800)))
    return "https://github.com/" + slug + "/issues/new?" + urlencode({"title": title, "body": "\n".join(lines)})


def judge(config, base, cand):
    """Return a status and the exact outcome shifts that crossed the threshold."""
    # Showdown counts carry their game total (two games per deal); lane counts are one match per seed.
    count, limit = cand.get("games", config["count"]), config["threshold"]
    hits = []
    for name, key in (("Cowboy", "cowboy"), ("Wizard", "wizard")):
        shift = 100 * (cand[key] - base[key]) / count
        if abs(shift) >= limit:
            verb = "rose" if shift > 0 else "fell"
            hits.append("%s win share %s %.1f pp." % (name, verb, abs(shift)))
    base_advantage = max(0, base["first"] - base["second"])
    cand_advantage = max(0, cand["first"] - cand["second"])
    seat_shift = 100 * (cand_advantage - base_advantage) / count
    if seat_shift >= limit:
        hits.append("First-seat advantage grew %.1f pp." % seat_shift)
    if hits:
        return "alert", " ".join(hits)
    return "steady", "Faction results and first-seat growth stayed within the %g pp alert threshold." % limit


def build_report(config, source):
    """Run the paired comparison and return a report record. Raises ConfigError when settings are unusable."""
    if not config.get("repo"):
        raise ConfigError("No repository is configured. Save the local checkout path in the settings first.")
    repo = repo_root(config["repo"])
    base_commit = resolve_ref(repo, config["baseline"], "baseline")
    cand_commit = resolve_ref(repo, config["candidate"], "candidate")
    record = {
        "id": uuid.uuid4().hex[:12],
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": source,
        "firstSeed": config["firstSeed"],
        "count": config["count"],
        "threshold": config["threshold"],
        "mode": config.get("mode", "lanes"),
        "band": config.get("band"),
        "state": "failed",
        "message": "",
        "baseline": {"ref": config["baseline"], "commit": base_commit, "counts": None},
        "candidate": {"ref": config["candidate"], "commit": cand_commit, "counts": None},
        "rules": {"state": "skipped", "tests": None},
        "changes": [],
    }
    work = tempfile.mkdtemp(prefix="night-watch-")
    try:
        compare(config, record, repo, work)
    except CheckError as error:
        record["state"] = "failed"
        record["message"] = str(error)
        if error.detail:
            detail = error.detail
            # Longest prefix first, so macOS's /private/var/... spelling is not left behind as "/private".
            for prefix in sorted({work, os.path.realpath(work)}, key=len, reverse=True):
                detail = detail.replace("file://" + prefix + "/", "").replace(prefix + "/", "")
            record["detail"] = detail
    finally:
        shutil.rmtree(work, ignore_errors=True)
    try:
        trusted = provenance(repo, record)
    except CheckError:
        trusted = {}
    record["receipt"] = lean.build_receipt(record, trusted)
    if record["state"] in ("alert", "failed"):
        try:
            url = issue_url(repo, record)
        except CheckError:
            url = None
        if url:
            record["issueUrl"] = url
    return record


def compare(config, record, repo, work):
    node = node_command()
    base_commit, cand_commit = record["baseline"]["commit"], record["candidate"]["commit"]
    cand_dir = os.path.join(work, "candidate")
    mode = config.get("mode", "lanes")
    locked = mode == "showdown" and bool(git(repo, ["ls-tree", "--name-only", cand_commit, "--", "package-lock.json"],
                                             "The candidate lockfile")[1])
    if locked:
        prepare_locked_test_checkout(repo, cand_commit, cand_dir)
    else:
        extract_snapshot(repo, cand_commit, cand_dir, mode)
    try:
        record["rules"]["state"], record["rules"]["tests"] = run_game_tests(
            cand_dir, node, mode, LOCKED_TEST_TIMEOUT if locked else TEST_TIMEOUT)
    except CheckError as error:
        record["rules"]["state"] = "failed"
        if locked and error.detail:
            raise missing_history(repo, error)
        raise
    cand_counts = simulate(cand_dir, node, config)
    record["candidate"]["counts"] = cand_counts
    if base_commit == cand_commit:
        base_dir, base_counts = cand_dir, cand_counts
    else:
        base_dir = os.path.join(work, "baseline")
        extract_snapshot(repo, base_commit, base_dir, mode)
        base_counts = simulate(base_dir, node, config)
    record["baseline"]["counts"] = base_counts
    record["changes"] = card_changes(base_dir, cand_dir)
    record["state"], record["message"] = judge(config, base_counts, cand_counts)


# ---------------------------------------------------------------- provenance

SHOWDOWN_PATHS = ["package.json", "src", "prototypes/showdown"]


def blob_id(repo, commit, path):
    code, out, _ = git(repo, ["rev-parse", "--verify", "--quiet", "%s:%s" % (commit, path)], "git")
    return out if code == 0 and re.fullmatch(r"[0-9a-f]{40}([0-9a-f]{24})?", out) else None


def file_sha256(path):
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def provenance(repo, record):
    """Trusted local values for the receipt: repository slug, rule blobs, runner identity and commands.

    Command paths are relative to the Night Watch app root, so they run the same from a standalone clone
    or from apps/night-watch in a game checkout. NIGHT_WATCH_GAME_CHECKOUT names the game checkout.
    """
    mode = record.get("mode", "lanes")
    base, cand = record["baseline"]["commit"], record["candidate"]["commit"]
    first, count = record["firstSeed"], record["count"]

    def number(value):
        # Shortest text that parses back to the same float; "%g" keeps only 6 significant digits.
        value = float(value)
        return "%d" % value if value.is_integer() else repr(value)

    try:
        node = node_command()
        result = run_command([node, "--version"], None, GIT_TIMEOUT, "Node")
        node_version = text_of(result.stdout).strip() or None
    except CheckError:
        node_version = None
    # prototypes/showdown/rules.js only re-exports src/game/showdown/rules.js, so Showdown records the active
    # source's blob and falls back to the wrapper, separately for each commit, when the source is absent.
    rules = (["src/game/showdown/rules.js", "prototypes/showdown/rules.js"] if mode == "showdown"
             else ["src/game/rules.js"])

    def rules_blob(commit):
        for path in rules:
            blob = blob_id(repo, commit, path)
            if blob:
                return blob
        return None

    checkout = '"$NIGHT_WATCH_GAME_CHECKOUT"'
    evaluate = ["python3", "backend/server.py", "evaluate", "--repo", checkout,
                "--baseline", base, "--candidate", cand, "--mode", mode,
                "--first-seed", str(first), "--count", str(count), "--threshold", number(record["threshold"])]
    if record.get("band"):
        evaluate += ["--band-low", number(record["band"]["low"]), "--band-high", number(record["band"]["high"])]
    evaluate += ["--out", "receipt.json"]
    if mode == "showdown":
        runner = {"path": "backend/showdown_sim.mjs", "sha256": file_sha256(SHOWDOWN_RUNNER), "node": node_version}
        direct = [
            "git -C %s archive --format=tar %s -- %s | tar -x -C <snapshot>" % (checkout, cand, " ".join(SHOWDOWN_PATHS)),
            "node backend/showdown_sim.mjs <snapshot> %d %d out.json" % (first, count),
        ]
        bot = "playTurn level 2 (both seats)"
    else:
        runner = {"path": "scripts/simulate-matches.mjs (in the snapshot)", "sha256": None, "node": node_version}
        direct = ["node scripts/simulate-matches.mjs --from %d --count %d --cowboy cpu --wizard cpu --out out.json" % (first, count)]
        bot = "cpu vs cpu"
    return {
        "bot": bot,
        "repository": checkout_repository(repo),
        "candidateRules": rules_blob(cand),
        "baselineRules": rules_blob(base),
        "runner": runner,
        "commands": [" ".join(evaluate)] + direct,
    }

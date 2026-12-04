"""Night Watch Kiro Crew backend.

Run without arguments to serve HTTP on 127.0.0.1 (port from the PORT variable).
Run `python3 backend/server.py run --scheduled --mode showdown` for one check, as a cron command.
Run `python3 backend/server.py verify --receipt FILE` to check one receipt's consistency offline; `evaluate` runs
the rules tests and bots.
"""

import argparse
import contextlib
import fcntl
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import balance
import issues
import lean

APP_ID = "kiroween-night-watch"
SCHEDULE_OWNER = "app:kiroween-night-watch/balance"
API_PREFIXES = ("/apps/" + APP_ID + "/api", "/api/apps/" + APP_ID, "/api")
MAX_BODY = 64 * 1024
MAX_REPORTS = 20
NIGHTLY_MODE = "showdown"
# The Night Shift reviewer in this app's own checkout (scripts/night-review.mjs), and its bounds.
REVIEWER = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "scripts", "night-review.mjs"))
REVIEW_TIMEOUT = 120
MAX_ISSUES_PER_RUN = 2


class Busy(Exception):
    """Another check is already running."""


class StoreError(Exception):
    """A saved file cannot be read."""


# ---------------------------------------------------------------- storage

def data_dir():
    crew_home = os.environ.get("KIROCREW_HOME") or os.path.join(os.path.expanduser("~"), ".kiro", "crew")
    path = os.environ.get("NIGHT_WATCH_DATA_DIR") or os.path.join(crew_home, "app-data", APP_ID)
    os.makedirs(path, exist_ok=True)
    return path


def read_json(name, default):
    path = os.path.join(data_dir(), name)
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return default
    except ValueError:
        raise StoreError("The saved file %s is damaged. Move it aside to start a new history." % path)


def write_json(name, value):
    folder = data_dir()
    handle, temp = tempfile.mkstemp(dir=folder, prefix=name + ".", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(value, out, indent=2)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, os.path.join(folder, name))
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(temp)
        raise


@contextlib.contextmanager
def file_lock(name, wait):
    with open(os.path.join(data_dir(), name), "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except OSError:
            raise Busy("A balance check is already running. Wait for it to finish, then try again.")
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def load_config():
    config = dict(balance.DEFAULT_CONFIG)
    saved = read_json("config.json", {})
    if isinstance(saved, dict):
        config.update({key: saved[key] for key in config if key in saved})
    return config


def load_reports():
    reports = read_json("history.json", [])
    return reports if isinstance(reports, list) else []


def get_state():
    return {"config": load_config(), "reports": load_reports()}


def save_config(raw):
    config = balance.validate_config(raw)
    with file_lock("state.lock", wait=True):
        write_json("config.json", config)
    return get_state()


def run_report(source, mode=None):
    """Run one comparison, store it, and return the record. A mode overrides the saved one for this run."""
    with file_lock("run.lock", wait=False):
        config = load_config()
        if mode is not None:
            if mode not in balance.MODES:
                raise balance.ConfigError("Mode must be one of %s." % ", ".join(balance.MODES))
            config["mode"] = mode
        record = balance.build_report(config, source)
        with file_lock("state.lock", wait=True):
            write_json("history.json", ([record] + load_reports())[:MAX_REPORTS])
    return record


# ---------------------------------------------------------------- HTTP

def host_allowed(host, port):
    return host is not None and host.strip().lower() in ("127.0.0.1:%d" % port, "localhost:%d" % port)


class Handler(BaseHTTPRequestHandler):
    server_version = "NightWatch"

    def log_message(self, fmt, *args):
        pass

    def parse_request(self):
        # Refuse DNS-rebinding style requests; X-Forwarded-Host is never consulted.
        if not super().parse_request():
            return False
        if host_allowed(self.headers.get("Host"), self.server.server_address[1]):
            return True
        self.close_connection = True
        self.send_json(403, {"error": "Host header must be 127.0.0.1 or localhost on the listening port."})
        return False

    def send_json(self, status, body):
        data = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def route(self):
        path = self.path.split("?", 1)[0]
        for prefix in API_PREFIXES:
            if path == prefix or path.startswith(prefix + "/"):
                return path[len(prefix):] or "/"
        return path

    def read_body(self):
        if not (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() == "application/json":
            raise ValueError("Send the request with Content-Type application/json.")
        try:
            length = int(self.headers.get("Content-Length") or "")
        except ValueError:
            raise ValueError("Send a Content-Length header with the JSON body.")
        if length < 0 or length > MAX_BODY:
            raise ValueError("The request body must be at most %d bytes." % MAX_BODY)
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ValueError("The request body is not valid JSON.")

    def do_GET(self):
        path = self.route()
        try:
            if path == "/health":
                self.send_json(200, {"status": "ok"})
            elif path == "/state":
                self.send_json(200, get_state())
            else:
                self.send_json(404, {"error": "Unknown path. Use /state, /config, /run or /health."})
        except StoreError as error:
            self.send_json(500, {"error": str(error)})

        except OSError as error:
            self.send_json(500, {"error": "The data folder could not be read (%s)." % error.strerror})

    def do_POST(self):
        path = self.route()
        if path not in ("/config", "/run"):
            self.send_json(404, {"error": "Unknown path. Use /state, /config, /run or /health."})
            return
        try:
            body = self.read_body()
            if path == "/config":
                self.send_json(200, save_config(body))
            elif not isinstance(body, dict):
                raise ValueError("The run request body must be a JSON object, for example {}.")
            else:
                self.send_json(200, {"report": run_report("manual")})
        except ValueError as error:
            self.send_json(400, {"error": str(error)})
        except balance.ConfigError as error:
            self.send_json(400, {"error": str(error)})
        except Busy as error:
            self.send_json(409, {"error": str(error)})
        except StoreError as error:
            self.send_json(500, {"error": str(error)})
        except OSError as error:
            self.send_json(500, {"error": "The data folder could not be written (%s)." % error.strerror})

    def do_PUT(self):
        self.send_json(405, {"error": "Use GET or POST."})

    do_DELETE = do_PATCH = do_PUT


def serve():
    try:
        port = int(os.environ.get("PORT", "8000"))
    except ValueError:
        sys.exit("PORT must be a number.")
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    print("Night Watch is listening on http://127.0.0.1:%d" % port, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


# ---------------------------------------------------------------- scheduled issues (opt-in)

def review_finding(record, node=None, run=subprocess.run):
    """Bounded independent check: the Night Shift reviewer re-runs the record's counts from a fresh snapshot.

    Returns (reproduced, summary). Any failure, timeout or missing reviewer counts as not reproduced.
    """
    node = node or os.environ.get("NIGHT_WATCH_NODE") or shutil.which("node")
    if not node or not os.path.isfile(REVIEWER):
        return False, "reviewer unavailable (%s)" % ("node not found" if not node else "scripts/night-review.mjs missing")
    handle, path = tempfile.mkstemp(prefix="night-watch-finding-", suffix=".json")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(record, out)
        try:
            result = run([node, REVIEWER, "check", "--finding", path], cwd=os.path.dirname(os.path.dirname(REVIEWER)),
                         env=balance.child_env(), stdin=subprocess.DEVNULL, capture_output=True, text=True,
                         timeout=REVIEW_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as error:
            return False, "reviewer did not finish (%s)" % type(error).__name__
    finally:
        os.remove(path)
    try:
        line = json.loads((result.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        line = {}
    if result.returncode == 0 and line.get("reproduced") is True:
        return True, "reproduced all %d games for %s seeds %d-%d" % (
            line["observed"]["games"], line["commit"][:12], line["seeds"][0], line["seeds"][1])
    return False, "not reproduced (exit %d%s)" % (result.returncode,
                                                  ", mismatched " + ", ".join(line["mismatched"]) if line.get("mismatched") else "")


def scheduled_issues(record, config, gh=None, review=review_finding, run=subprocess.run):
    """After a scheduled run: off by default; with autoIssues "lean", one deduplicated issue per reproduced lean finding."""
    if config.get("autoIssues", "off") == "off":
        return {"mode": "off"}
    receipt = record.get("receipt")
    if config.get("autoIssues") != "lean" or not config.get("band") or record.get("mode") != "showdown" or not receipt:
        return {"mode": config.get("autoIssues"), "state": "skipped", "reason": "needs Showdown mode, a band and a receipt"}
    if not [f for f in receipt["findings"] if f["kind"] == "lean"]:
        return {"mode": "lean", "state": "no-finding"}
    reproduced, summary = review(record)
    if not reproduced:
        return {"mode": "lean", "state": "not-published", "review": summary}
    slug = config.get("issueRepo") or receipt.get("repository")
    with file_lock("publish.lock", wait=False):
        results = issues.publish(receipt, slug, data_dir(), gh=gh or shutil.which("gh"), dry_run=False, run=run,
                                 kinds={"lean"}, review=summary, limit=MAX_ISSUES_PER_RUN)
    return {"mode": "lean", "state": "published", "review": summary, "repository": slug,
            "issues": [{"key": r["key"], "action": r["action"], "number": r["number"]} for r in results]}


def attach_publication(record, publication):
    record["publication"] = publication
    with file_lock("state.lock", wait=True):
        write_json("history.json", [record if r.get("id") == record["id"] else r for r in load_reports()])


# ---------------------------------------------------------------- CLI

def run_cli(source, mode=None):
    try:
        record = run_report(source, mode)
    except (balance.ConfigError, Busy, StoreError) as error:
        print("Night Watch could not run. %s" % error, file=sys.stderr)
        return 1
    except OSError as error:
        print("Night Watch could not write its data folder (%s)." % error.strerror, file=sys.stderr)
        return 1
    print("Night Watch %s (%s). %s" % (record["state"], record["id"], record["message"]))
    if record.get("issueUrl"):
        print("Issue draft link is saved with the report.")
    if source != "scheduled" or record["state"] == "failed":
        return 1 if record["state"] == "failed" else 0
    try:
        publication = scheduled_issues(record, load_config())
    except (issues.PublishError, Busy, StoreError, OSError, ValueError) as error:
        publication = {"mode": "lean", "state": "error", "reason": str(error)}
    attach_publication(record, publication)
    if publication["mode"] != "off":
        print("Scheduled issues: %s%s" % (publication["state"], "".join(
            "; %s #%d" % (i["action"], i["number"]) for i in publication.get("issues", []))))
    return 1 if publication.get("state") == "error" else 0


def evaluate_cli(args):
    """On-demand check: writes a receipt file; leaves saved settings and history untouched."""
    band = None
    if args.band_low is not None or args.band_high is not None:
        band = {"low": args.band_low, "high": args.band_high}
    raw = {"repo": args.repo, "baseline": args.baseline or args.candidate, "candidate": args.candidate,
           "firstSeed": args.first_seed, "count": args.count, "threshold": args.threshold,
           "mode": args.mode, "band": band}
    try:
        config = balance.validate_config(raw)
        record = balance.build_report(config, "on-demand")
    except balance.ConfigError as error:
        print("Night Watch could not run. %s" % error, file=sys.stderr)
        return 1
    receipt = record["receipt"]
    text = json.dumps(receipt, indent=2) + "\n"
    if args.out:
        with open(args.out, "w", encoding="utf-8") as out:
            out.write(text)
    else:
        sys.stdout.write(text)
    summary = sys.stderr if not args.out else sys.stdout
    print("Night Watch on-demand: shift %s, lean %s. %s" % (
        record["state"], receipt["lean"]["verdict"], record["message"]), file=summary)
    return 1 if record["state"] == "failed" else 0


def load_receipt(args):
    if args.receipt:
        with open(args.receipt, encoding="utf-8") as handle:
            return json.load(handle)
    reports = load_reports()
    wanted = [r for r in reports if args.report in ("latest", r.get("id"))]
    if not wanted or "receipt" not in wanted[0]:
        raise issues.PublishError("No stored report %s has a receipt." % args.report)
    return wanted[0]["receipt"]


def issues_cli(args):
    """Dry run unless --publish is given. The scheduled job uses scheduled_issues() instead, and only when opted in."""
    try:
        receipt = load_receipt(args)
        slug = args.repo or receipt.get("repository")
        with file_lock("publish.lock", wait=False):
            results = issues.publish(receipt, slug, data_dir(), gh=shutil.which("gh"), dry_run=not args.publish)
    except (issues.PublishError, Busy, StoreError, OSError, ValueError) as error:
        print("Night Watch did not publish. %s" % error, file=sys.stderr)
        return 1
    if not results:
        print("No findings in this receipt. Nothing to publish.")
    for result in results:
        if result["action"] == "would-check-then-create":
            print("DRY RUN %s: %s" % (result["key"], result["title"]))
            print("  would search open '%s' issues in %s for its marker, then create one if none exists%s" % (
                issues.LABEL, slug, "; ledger lists #%d" % result["ledgerIssue"] if result["ledgerIssue"] else ""))
            print("  " + result["body"].replace("\n", "\n  ").rstrip())
        else:
            print("%s %s: #%d %s" % (result["action"].upper(), result["key"], result["number"], result["title"]))
    return 0


def _share(metric):
    if metric["share"] is None:
        return "n/a"
    return "%.2f%% (95%% CI %.2f-%.2f%%)" % (metric["share"], metric["ci95"][0], metric["ci95"][1])


def _plural(number, noun):
    return "%d %s%s" % (number, noun, "" if number == 1 else "s")


# The counts lean.measure and balance.judge read. lean.recheck checks the candidate's totals; verify checks both sides.
VERIFY_COUNTS = ("cowboy", "wizard", "draw", "first", "second")


def _verify_counts(side, counts, games):
    """One side's counts: whole numbers of 0 or more, with the game and seat totals lean.recheck checks."""
    values = [counts[key] for key in VERIFY_COUNTS] + ([counts["games"]] if "games" in counts else [])
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in values):
        raise ValueError("The receipt's %s counts must be whole numbers, 0 or more." % side)
    if counts.get("games", games) != games or counts["cowboy"] + counts["wizard"] + counts["draw"] != games:
        raise ValueError("The receipt's %s counts do not add up to its %d games." % (side, games))
    if counts["first"] + counts["second"] != counts["cowboy"] + counts["wizard"]:
        raise ValueError("The receipt's %s seat and faction wins disagree." % side)


def verify_receipt(receipt):
    """Check one receipt against its own numbers. Return (findings, shift message); raise ValueError if they disagree.

    lean.recheck, the check issue publication relies on, covers the candidate's shares, the lean verdict and the
    findings. This adds the rest of the comparison: whole-number counts on both sides, the baseline's game and seat
    totals and its lean.measure shares, sameCommit against the two commits (one commit has one set of counts), and the
    shift state that balance.judge gives at the recorded threshold. A run that failed before it recorded baseline
    counts must have the state failed, which leaves it no findings; its shift message is then None. Nothing is run.
    """
    found = lean.recheck(receipt)
    seeds = receipt["seeds"]
    if seeds["deals"] < 1 or seeds["gamesPerDeal"] != (2 if receipt["mode"] == "showdown" else 1):
        raise ValueError("The receipt's seed range must cover at least one deal, with 2 games per deal in Showdown"
                         " mode and 1 in lane mode.")
    games, cand, base = seeds["games"], receipt["samples"]["candidate"], receipt["samples"]["baseline"]
    _verify_counts("candidate", cand, games)
    same = receipt["baseline"]["commit"] == receipt["candidate"]["commit"]
    if receipt["sameCommit"] is not same:
        raise ValueError("The receipt's sameCommit flag does not match its baseline and candidate commits.")
    if base is not None:
        _verify_counts("baseline", base, games)
    if same and (base is None or any(base[key] != cand[key] for key in VERIFY_COUNTS)):
        # balance.compare simulates a single commit once and records those counts for both sides.
        raise ValueError("The receipt names one commit for both sides, so its baseline counts must be the candidate's.")
    if receipt["measured"]["baseline"] != (lean.measure(base) if base is not None else None):
        raise ValueError("The receipt's measured baseline shares do not match its baseline counts.")
    shift = receipt["shift"]
    if base is None:
        # The run failed after the candidate simulation, for example in the baseline's, so nothing was compared.
        if shift["state"] != "failed":
            raise ValueError("The receipt has no baseline counts, so its shift state can only be failed.")
        return found, None
    threshold = shift["threshold"]
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not 1 <= threshold <= 100:
        raise ValueError("The receipt's shift threshold must be from 1 to 100 percentage points.")
    # The run judged with its deal count; the divisor is the game total either way (Showdown counts carry it).
    state, message = balance.judge({"count": games, "threshold": threshold}, base, cand)
    if shift["state"] != state:
        raise ValueError("The receipt's shift state does not match its counts, which give %s at its %g pp threshold."
                         % (state, threshold))
    return found, message


def _count_line(counts):
    return "%s, %s, %s; %s, %s." % (
        _plural(counts["cowboy"], "Cowboy win"), _plural(counts["wizard"], "Wizard win"), _plural(counts["draw"], "draw"),
        _plural(counts["first"], "first-player win"), _plural(counts["second"], "second-player win"))


def _share_line(measured):
    return "%s: first player %s; Cowboy %s." % (
        _plural(measured["firstPlayer"]["decisive"], "decisive game"), _share(measured["firstPlayer"]),
        _share(measured["cowboy"]))


def verify_summary(receipt, found, shift_message):
    """Report lines for a receipt that verify_receipt accepted, with the counts behind its verdicts.

    shift_message is balance.judge's message for the counts, or None when the run recorded no baseline counts. The
    receipt's own shift message is neither checked nor printed.
    """
    seeds, counts = receipt["seeds"], receipt["samples"]["candidate"]
    measured, band = receipt["measured"]["candidate"], receipt["band"]
    cand, base = receipt["candidate"]["commit"], receipt["baseline"]["commit"]
    games = _plural(seeds["games"], "game")
    if seeds["gamesPerDeal"] != 1:
        games = "%s x %d = %s" % (_plural(seeds["deals"], "deal"), seeds["gamesPerDeal"], games)
    lines = [
        "%s receipt (%s): candidate %s, baseline %s; seeds %d-%d, %s." % (
            "Showdown" if receipt["mode"] == "showdown" else "Lane duel", receipt["schema"], cand[:12],
            "is the same commit" if base == cand else base[:12], seeds["from"], seeds["to"], games),
        "Candidate counts: " + _count_line(counts),
        "Shares of " + _share_line(measured),
    ]
    baseline = receipt["samples"]["baseline"]
    if baseline is None:
        lines += ["Baseline counts: none; the run failed before recording them.",
                  "Shift verdict: failed, so the receipt has no findings."]
    else:
        if receipt["sameCommit"]:
            lines.append("Baseline counts and shares: identical to the candidate's (same commit).")
        else:
            lines += ["Baseline counts: " + _count_line(baseline),
                      "Baseline shares of " + _share_line(receipt["measured"]["baseline"])]
        lines.append("Shift verdict: %s (threshold %g pp). %s" % (
            receipt["shift"]["state"], receipt["shift"]["threshold"], shift_message))
    lines.append("Lean verdict: %s (%s). Findings: %s." % (
        receipt["lean"]["verdict"], "target band %g-%g%%" % (band["low"], band["high"]) if band else "no target band",
        len(found) or "none"))
    lines += ["  - " + finding["title"] for finding in found]
    paired = receipt.get("paired")
    if paired is not None:
        # Older receipts have no paired block; newer Showdown receipts carry one that lean.recheck recomputes.
        lines.append("Paired with the baseline: %d of %s changed winner, in %d of %s." % (
            paired["changedGames"], _plural(paired["games"], "game"), paired["changedDeals"], _plural(seeds["deals"], "deal")))
        for side in ("cowboy", "wizard"):
            entry = paired["byStartingSide"][side]
            lines.append("  %s first: %d of %s changed; Cowboy wins: %d in the baseline, %d in the candidate." % (
                side.capitalize(), entry["changedGames"], _plural(entry["games"], "game"), entry["baselineCowboyWins"],
                entry["candidateCowboyWins"]))
    return lines


def verify_cli(args):
    """Offline consistency check of one receipt file: lean.recheck, the check issue publication relies on, plus the
    baseline and shift checks in verify_receipt.

    It reads the file and runs nothing: no rules tests, bots, Git, Node, gh, schedule or commands the receipt lists.
    """
    path = args.receipt
    try:
        with open(path, encoding="utf-8") as handle:
            receipt = json.load(handle)
        found, shift = verify_receipt(receipt)
        lines = verify_summary(receipt, found, shift)
    except OSError as error:
        reason = "The file could not be read (%s)." % (error.strerror or error)
    except UnicodeDecodeError:
        reason = "The file is not UTF-8 text."
    except json.JSONDecodeError as error:
        reason = "The file is not valid JSON (%s)." % error
    except RecursionError:
        reason = "The receipt nests too deeply to check."
    except KeyError as error:
        reason = "The receipt has no %s field." % error
    except ValueError as error:
        # recheck explains each disagreement in a sentence; a bare arithmetic message means impossible counts.
        reason = str(error) if str(error).endswith(".") else "The receipt's counts are out of range (%s)." % error
    except ArithmeticError as error:
        reason = "The receipt's counts are out of range (%s)." % error
    except (TypeError, AttributeError, IndexError) as error:
        reason = "A receipt field has the wrong type or shape (%s)." % error
    else:
        print("Night Watch verified receipt consistency: %s" % path)
        for line in lines:
            print("  " + line)
        print("This checks the receipt's consistency only: its counts are whole numbers with the right game and seat"
              " totals; its shares, shift and lean verdicts and findings match those counts; and its sameCommit flag"
              " matches its commits. It takes the counts, threshold and band as recorded and does not check its other"
              " fields, such as the shift message, rules-test result and card changes. Nothing was run, including the"
              " commands it lists; the separate evaluate command runs the rules tests and bots.")
        return 0
    print("Night Watch did not verify %s. %s" % (path, reason), file=sys.stderr)
    return 1


def schedule_cli(args):
    crew = shutil.which("kirocrew")
    if not crew:
        print("Install Kiro Crew and put kirocrew on PATH.", file=sys.stderr)
        return 1
    if args.remove:
        return subprocess.run([crew, "cron", "remove", "--managed-by", SCHEDULE_OWNER]).returncode
    try:
        time = datetime.strptime(args.time, "%H:%M")
    except ValueError:
        print("Enter the nightly time as HH:MM.", file=sys.stderr)
        return 1
    if not load_config().get("repo"):
        print("Save the checkout and revisions in Night Watch before scheduling checks.", file=sys.stderr)
        return 1
    # The nightly job plays the Showdown fight, whatever mode the manual settings hold.
    command = shlex.join([sys.executable, os.path.realpath(__file__), "run", "--scheduled", "--mode", NIGHTLY_MODE])
    return subprocess.run([
        crew, "cron", "add", "Night Watch", "",
        "--cron", "%d %d * * *" % (time.minute, time.hour), "--timezone", args.timezone,
        "--command", command, "--managed-by", SCHEDULE_OWNER,
        "--timeout", "300", "--timeout-secs", "315",
        "--no-persistent-session", "--minimal-context", "--silent",
    ]).returncode


def main(argv):
    parser = argparse.ArgumentParser(description="Night Watch balance backend")
    commands = parser.add_subparsers(dest="command")
    run = commands.add_parser("run", help="run one balance check and store the report")
    run.add_argument("--scheduled", action="store_true", help="record the check as scheduled")
    run.add_argument("--mode", choices=balance.MODES, help="showdown (paired seat-swapped deals) or lanes; defaults to the saved setting")
    schedule = commands.add_parser("schedule", help="register or remove the Kiro Crew job")
    schedule.add_argument("--time", default="02:00", help="local nightly time as HH:MM")
    schedule.add_argument("--timezone", default="America/Los_Angeles", help="IANA timezone for the schedule")
    schedule.add_argument("--remove", action="store_true", help="remove the Night Watch job")
    evaluate = commands.add_parser("evaluate", help="on-demand check that writes a receipt and keeps saved state")
    evaluate.add_argument("--repo", required=True, help="absolute path of a local checkout")
    evaluate.add_argument("--candidate", required=True, help="candidate Git ref")
    evaluate.add_argument("--baseline", help="baseline Git ref (defaults to the candidate)")
    evaluate.add_argument("--mode", choices=balance.MODES, default="showdown")
    evaluate.add_argument("--first-seed", type=int, default=0)
    evaluate.add_argument("--count", type=int, default=1000, help="deals (Showdown) or matches (lanes)")
    evaluate.add_argument("--threshold", type=float, default=10, help="shift alert threshold in pp")
    evaluate.add_argument("--band-low", type=float, help="operator target band low edge, percent")
    evaluate.add_argument("--band-high", type=float, help="operator target band high edge, percent")
    evaluate.add_argument("--out", help="receipt file (default: stdout)")
    publish = commands.add_parser("issues", help="dry-run or publish one 'night-watch' issue per finding")
    source = publish.add_mutually_exclusive_group()
    source.add_argument("--receipt", help="receipt JSON file")
    source.add_argument("--report", default="latest", help="stored report id, or latest")
    publish.add_argument("--repo", help="GitHub owner/name (defaults to the receipt's repository)")
    publish.add_argument("--publish", action="store_true", help="really create issues; without it this is a dry run")
    verify = commands.add_parser(
        "verify", help="verify receipt consistency offline; runs no rules or bots (evaluate does)",
        description="Verify receipt consistency offline. Night Watch recomputes the candidate's shares, lean verdict"
                    " and findings from the receipt's own counts with the check that issue publication uses. It then"
                    " checks the baseline side: its counts must add up to the same game and seat totals and give its"
                    " recorded shares; sameCommit must match the two commits, and one commit must have the same"
                    " counts on both sides; and the shift state must be the one the shift check gives for the two"
                    " sets of counts at the recorded threshold. All counts must be whole numbers, 0 or more, from at"
                    " least one deal (two games per deal in Showdown mode). A receipt without baseline counts must"
                    " record a failed run, which has no findings. It takes the counts, threshold and band as recorded"
                    " and does not check the receipt's other fields, such as the shift message, rules-test result and"
                    " card changes. It reads only the file: no rules tests, bots, Git, Node, gh, schedule or commands"
                    " listed in the receipt are run. The separate evaluate command runs the rules tests and bots and"
                    " writes a new receipt. Exits 1 when the file is unreadable, malformed or inconsistent.")
    verify.add_argument("--receipt", required=True, metavar="FILE", help="receipt JSON file, such as one from evaluate --out")
    args = parser.parse_args(argv)
    if args.command == "evaluate":
        return evaluate_cli(args)
    if args.command == "issues":
        return issues_cli(args)
    if args.command == "verify":
        return verify_cli(args)
    if args.command == "schedule":
        return schedule_cli(args)
    if args.command == "run":
        return run_cli("scheduled" if args.scheduled else "manual", args.mode)
    serve()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

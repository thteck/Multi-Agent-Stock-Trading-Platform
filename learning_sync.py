"""One-way Supabase mirror for the local training database."""
import argparse
from contextlib import closing
from getpass import getpass
from http.client import HTTPException
import json
from pathlib import Path
import re
import sqlite3
import time
from urllib.error import HTTPError
from urllib.request import build_opener, HTTPRedirectHandler, Request
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parent / ".learning"
TRIAL_PAGE = 100


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class TrialsAhead(ValueError):
    """A fresh restore can be replaying trials beyond the newest checkpoint."""

    def __init__(self, run):
        super().__init__("Cloud run is newer. Check the local database before syncing.")
        self.run = run


def connect(url, key):
    if not re.fullmatch(r"https://[a-z0-9]+\.supabase\.co", url):
        raise ValueError("Use the project URL https://PROJECTREF.supabase.co")
    if not re.fullmatch(r"sb_secret_[A-Za-z0-9_-]+", key):
        raise ValueError("Use a Supabase secret API key.")
    client = build_opener(NoRedirect())

    def request(query, rows=None, *, table="dr1_training"):
        if table != "dr1_training" and (table not in ("dr1_trials", "dr1_folds") or rows is not None):
            raise ValueError("Only the recovery table accepts writes. Score tables are read-only.")
        headers = {"apikey": key, "Content-Type": "application/json",
                   "Prefer": "resolution=merge-duplicates,return=minimal"}
        data = json.dumps(rows, allow_nan=False).encode() if rows else None
        req = Request(url + "/rest/v1/" + table + "?" + query, data=data, headers=headers)
        with client.open(req, timeout=30) as response:
            return json.loads(response.read()) if not rows else None

    return request


def _local_trials(db, run, ids):
    """Finish the SQLite read before the next network request."""
    places = ",".join("?" for _ in ids)
    batch = db.execute(f"SELECT cycle,result,models FROM trials WHERE run=? AND cycle IN ({places}) "
                       "ORDER BY cycle", [run, *ids]).fetchall()
    if [row[0] for row in batch] != ids:
        raise ValueError("Local history changed during verification.")
    return [dict(cycle=i, result=json.loads(r), models=json.loads(m)) for i, r, m in batch]


def _verified_cycles(request, db, scope, run, start, end):
    """Verify complete trial pages even if PostgREST caps the rows returned."""
    found = set()
    cursor = start
    while True:
        rows = request(f"select=cycle,result,models&{scope}&kind=eq.trial&order=cycle.asc"
                       f"&cycle=gt.{cursor}&limit={TRIAL_PAGE}")
        if not rows:
            return found
        ids = [row["cycle"] for row in rows]
        for cycle in ids:
            if type(cycle) is not int or cycle <= cursor:
                raise ValueError("Unexpected cloud cycle order.")
            if cycle > end:
                raise TrialsAhead(run)
            cursor = cycle
        for remote, local in zip(rows, _local_trials(db, run, ids)):
            if remote != local:
                raise ValueError(f"Cloud trial differs for run {run}, cycle {local['cycle']}.")
        found.update(ids)


def _checkpoint(request, scope):
    rows = request(f"select=cycle,result,models&{scope}&kind=eq.checkpoint")
    if len(rows) > 1 or (rows and rows[0]["cycle"] != 0):
        raise ValueError("Unexpected cloud checkpoint.")
    return rows[0] if rows else None


def _sync_trials(request, db, source, run, start, end):
    """Upload only missing cycles and verify the complete results and policies."""
    scope = f"source_id=eq.{source}&run_id=eq.{run}"
    present = _verified_cycles(request, db, scope, run, start, end)
    missing = [n for n in range(start + 1, end + 1) if n not in present]
    for offset in range(0, len(missing), TRIAL_PAGE):
        batch = _local_trials(db, run, missing[offset:offset + TRIAL_PAGE])
        request("", [dict(source_id=source, run_id=run, kind="trial", **row) for row in batch])
    if missing:
        after = _verified_cycles(request, db, scope, run, missing[0] - 1, end)
        if len(after) != end - missing[0] + 1:
            raise ValueError("Cloud trial verification failed.")
    return len(missing)


def _sync_new_scores(request, db, source, scores):
    """Publish completed trials between the larger optimizer checkpoints."""
    ends = db.execute("SELECT id,json_extract(snapshot,'$.cycles') FROM runs").fetchall()
    updated = dict(scores)
    for run, end in ends:
        if run not in scores:  # A new run needs the full backup path first.
            continue
        if end < scores[run]:
            raise ValueError("Local run moved backwards.")
        if end > scores[run]:
            _sync_trials(request, db, source, run, scores[run], end)
            updated[run] = end
    return updated


def _sync_trigger(state):
    # Opening the final test can leave a cycle-limited run in the completed state.
    return state["state"], state.get("best", {}).get("cycle"), bool(state.get("test"))


def mirror(request, db, source, previous=None):
    """Repair missing trials, then publish the matching checkpoint last.

    The first pass and daily audits start at zero. Between audits only read
    cycles after the last verified prefix. Never hold SQLite open in a
    transaction while waiting for a remote service.
    """
    previous = previous or {}
    verified = {}
    runs = db.execute("SELECT id,snapshot,checkpoint FROM runs ORDER BY id").fetchall()
    for run, snapshot, checkpoint in runs:
        state, model = json.loads(snapshot), json.loads(checkpoint)
        end = state["cycles"]
        signature = (end, *_sync_trigger(state))
        prior = previous.get(run)
        if prior == signature:
            verified[run] = prior
            continue
        if prior and prior[0] > end:
            raise ValueError("Local run moved backwards.")
        scope = f"source_id=eq.{source}&run_id=eq.{run}"
        saved = _checkpoint(request, scope)
        remote_end = saved["result"]["cycles"] if saved else 0
        if remote_end > end:
            raise ValueError("Cloud run is newer. Check the local database before syncing.")
        expected = dict(cycle=0, result=state, models=model)
        if saved and saved["result"].get("test") and saved != expected:
            raise ValueError("Conflicting final test. Cloud checkpoint is frozen.")
        count, = db.execute("SELECT count(*) FROM trials WHERE run=? AND cycle BETWEEN 1 AND ?",
                            (run, end)).fetchone()
        if count != end:
            raise ValueError("Missing local trial. Check the training database.")
        common = dict(source_id=source, run_id=run)
        start = prior[0] if prior and remote_end >= prior[0] else 0
        added = _sync_trials(request, db, source, run, start, end)
        if saved != expected:
            # A different machine may have published a final test during a long audit.
            if _checkpoint(request, scope) != saved:
                raise ValueError("Cloud checkpoint changed during verification.")
            # A failed write or a lost response can be retried idempotently.
            request("", [dict(common, kind="checkpoint", **expected)])
            if _checkpoint(request, scope) != expected:
                raise ValueError("Cloud checkpoint verification failed.")
        verified[run] = signature
        print(f"Run {run} verified through cycle {end}. Added {added} trials.", flush=True)
    return verified


def changes(db):
    """State transitions, new leaders and final tests trigger early uploads."""
    return {run: _sync_trigger(json.loads(raw)) for run, raw in db.execute("SELECT id,snapshot FROM runs")}


def write_status(state, verified, checked, scores=None):
    # Contains no URL, key, raw error, positions or model parameters.
    path = ROOT / "sync-status.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(dict(state=state, checked=checked, updated=time.time(),
                                   cycles={k: v[0] for k, v in verified.items()},
                                   score_cycles=scores or {})), encoding="utf-8")
    tmp.replace(path)


def watch(request, db, source, once=False, *, backup=False):
    verified = {}
    scores = {}
    checked = None
    due = audit = 0
    retry = 0
    stop = ROOT / "sync.stop"
    stop.unlink(missing_ok=True)
    try:
        while not stop.exists():
            now = time.monotonic()
            try:
                last = {run: item[1:] for run, item in verified.items()}
                if now >= due or (not retry and last != changes(db)):
                    full = now >= audit
                    if backup:
                        from learning_restore import backup_inputs
                        for run, raw in db.execute("SELECT id,snapshot FROM runs").fetchall():
                            if full or run not in verified:
                                backup_inputs(request, db, source, run, json.loads(raw)["version"])
                    verified = mirror(request, db, source, None if full else verified)
                    scores = {run: item[0] for run, item in verified.items()}
                    checked = time.time()
                    if full:
                        audit = time.monotonic() + 86400
                    due = time.monotonic() + 300
                    retry = 0
                    write_status("running", verified, checked, scores)
                    if once:
                        break
                elif not retry:
                    latest = _sync_new_scores(request, db, source, scores)
                    if latest != scores:
                        scores = latest
                        write_status("running", verified, checked, scores)
            except (OSError, HTTPException, sqlite3.OperationalError, TrialsAhead) as exc:
                if once or (isinstance(exc, HTTPError) and exc.code < 500 and exc.code not in (408, 429)):
                    raise
                if isinstance(exc, TrialsAhead):
                    # Allow the restored optimizer to replay a short uncheckpointed
                    # tail. A conflicting result still fails exact verification.
                    if changes(db)[exc.run][0] != "running":
                        raise
                retry = min(300, max(15, 2 * retry))
                due = time.monotonic() + retry
                write_status("retrying", verified, checked, scores)
                print(f"Sync unavailable. Retrying in {retry} seconds.", flush=True)
            time.sleep(5)
    except KeyboardInterrupt:
        write_status("stopped", verified, checked, scores)
        raise
    except Exception:
        write_status("error", verified, checked, scores)
        raise
    else:
        write_status("stopped", verified, checked, scores)

def credentials(path):
    if path is None:
        url = input("Supabase project URL: ").strip().rstrip("/")
        return url, getpass("Secret key (hidden, used for this session only): ").strip()
    # Explicit local import only. Never search the project for keys or log the text.
    raw = path.read_text(encoding="utf-8-sig")
    urls = set(re.findall(r"https://[a-z0-9]+[.]supabase[.]co\b", raw))
    keys = set(re.findall(r"sb_secret_[A-Za-z0-9_-]+", raw))
    if len(urls) != 1 or len(keys) != 1:
        raise ValueError("Expected one project URL and one secret key.")
    return urls.pop(), keys.pop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--status", action="store_true", help="Show last local verification without connecting")
    mode.add_argument("--stop", action="store_true", help="Stop the mirror after any pending upload")
    mode.add_argument("--once", action="store_true", help="Reconcile once then exit")
    parser.add_argument("--credentials-file", type=Path, help="Explicit local file containing URL and secret")
    parser.add_argument("--yes", action="store_true", help="Start without the interactive confirmation")
    parser.add_argument("--backup-inputs", action="store_true", help="Include frozen replay data for recovery")
    args = parser.parse_args()
    if args.status:
        path = ROOT / "sync-status.json"
        if not path.exists():
            print("No sync report yet.")
            return
        status = json.loads(path.read_text(encoding="utf-8"))
        print("Last reported state:", status["state"])
        if status["checked"]:
            print("Last verified:", time.ctime(status["checked"]))
        for run, cycle in status["cycles"].items():
            score = status.get("score_cycles", {}).get(run, cycle)
            print(f"Run {run} verified scores through cycle {score}, recovery checkpoint at {cycle}.")
        return
    if args.stop:
        (ROOT / "sync.stop").touch()
        print("Requested sync stop. Training is unaffected.")
        return
    if not (ROOT / "experiments.sqlite3").is_file():
        parser.error("Prepare a local learning run first.")
    with closing(sqlite3.connect(ROOT / "sync-lock.sqlite3", timeout=0)) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            parser.error("Sync is already running or the sync lock is unavailable.")
        url, key = credentials(args.credentials_file)
        request = connect(url, key)
        request("select=source_id,run_id,kind,cycle,result,models&limit=0")
        if not args.yes:
            print("Connected. No results uploaded yet.")
            print("Upload local metrics, policies and latest checkpoints to", url)
            if args.backup_inputs:
                print("Includes frozen replay candles, signal instructions and the symbol manifest.")
            print("Excludes the original price cache, broker records and credentials.")
            if input("Type SYNC to start: ").strip() != "SYNC":
                return
        identity = ROOT / "mirror-id.txt"
        if not identity.exists():
            with identity.open("x") as stream:
                stream.write(str(uuid4()))
        source = str(UUID(identity.read_text().strip()))
        with closing(sqlite3.connect((ROOT / "experiments.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
            watch(request, db, source, once=args.once, backup=args.backup_inputs)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Sync stopped. Local training is unaffected.")
    except HTTPError as exc:
        raise SystemExit(f"Supabase returned HTTP {exc.code}. Check project, API key and table setup.")
    except (OSError, HTTPException, sqlite3.Error, ValueError) as exc:
        raise SystemExit(f"Cannot sync ({type(exc).__name__}). Check the project URL, secret key and database.")

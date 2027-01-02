"""Back up prepared DR1 inputs and reconcile a single-writer archive at sign-in."""
from base64 import b64decode, b64encode
import hashlib
import json
import zlib

from learning_sync import _checkpoint


def schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY, snapshot TEXT, checkpoint TEXT);
        CREATE TABLE IF NOT EXISTS inputs(id INTEGER PRIMARY KEY, manifest TEXT, development BLOB, test BLOB);
        CREATE TABLE IF NOT EXISTS trials(run INTEGER, cycle INTEGER, result TEXT, models TEXT,
                                           PRIMARY KEY(run,cycle));
    """)


def fingerprint(inputs):
    manifest, dev, test = inputs
    return [hashlib.sha256(blob).hexdigest() for blob in (manifest.encode(), dev, test)]


def backup_inputs(request, db, source, run, version):
    # Reserve negative run IDs for immutable inputs, outside the trial/optimizer namespace.
    inputs = db.execute("SELECT manifest,development,test FROM inputs WHERE id=?", (run,)).fetchone()
    if not inputs:
        raise ValueError("Missing local inputs")
    meta = dict(format=1, version=version, hashes=fingerprint(inputs))
    scope = f"source_id=eq.{source}&run_id=eq.{-run}&kind=eq.checkpoint&cycle=eq.0"
    existing = request(f"select=result&{scope}")
    if existing:
        if existing != [dict(result=meta)]:
            raise ValueError("Remote inputs differ from this archive")
        return
    manifest, dev, test = inputs
    payload = dict(manifest=manifest, development=b64encode(dev).decode(), test=b64encode(test).decode())
    request("", [dict(source_id=source, run_id=-run, cycle=0, kind="checkpoint", result=meta, models=payload)])
    read_inputs(request, source, run, version, meta["hashes"])


def read_inputs(request, source, run, version, expected=None):
    row = _checkpoint(request, f"source_id=eq.{source}&run_id=eq.{-run}")
    if not row:
        raise ValueError("Cloud inputs not available")
    data = row["models"]
    inputs = (data["manifest"], b64decode(data["development"], validate=True),
              b64decode(data["test"], validate=True))
    hashes = fingerprint(inputs)
    if row["result"] != dict(format=1, version=version, hashes=hashes) or expected and expected != hashes:
        raise ValueError("Cloud input verification failed")
    json.loads(inputs[0])
    for blob in inputs[1:]:
        if not isinstance(json.loads(zlib.decompress(blob)), dict):
            raise ValueError("Invalid replay data")
    return inputs


def trials(request, scope, start, end):
    """Read all contiguous trial records up to the captured checkpoint."""
    while start < end:
        rows = request(f"select=cycle,result,models&{scope}&kind=eq.trial&order=cycle.asc"
                       f"&cycle=gt.{start}&limit=100")
        if not rows:
            raise ValueError("Missing cloud trials")
        for row in rows:
            start += 1
            if row["cycle"] != start or row["result"]["cycle"] != start:
                raise ValueError("Incomplete cloud trial history")
            yield start, row["result"], row["models"]
            if start == end:
                return


def compatible(local, remote):
    fields = ("version", "id", "start", "end", "cuts", "seed", "mode", "symbols",
              "cost_bps", "min_trades", "max_drawdown", "target", "enhanced", "seeds", "folds_count",
              "max_positions", "max_open_risk", "slippage_bps", "research", "updates", "validate_every",
              "min_price", "min_dollar_volume", "max_spread_bps", "event_buffer", "context_id")
    return all(local.get(k) == remote.get(k) for k in fields)


def reconcile(request, db, source):
    """Called with training and sync locks held. Stage downloads before one commit."""
    schema(db)
    if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
        raise ValueError("Local database needs repair")
    local = {i: (json.loads(s), json.loads(c)) for i, s, c in
             db.execute("SELECT id,snapshot,checkpoint FROM runs")}
    staged = []
    cursor = 0
    while True:
        ids = request(f"select=run_id&source_id=eq.{source}&kind=eq.checkpoint&run_id=gt.{cursor}"
                      "&order=run_id.asc&limit=100")
        if not ids:
            break
        for item in ids:
            run = item["run_id"]
            if type(run) is not int or run <= cursor:
                raise ValueError("Invalid run order")
            cursor = run
            scope = f"source_id=eq.{source}&run_id=eq.{run}"
            row = _checkpoint(request, scope)
            state, checkpoint = row["result"], row["models"]
            end = state["cycles"]
            if (state["id"] != run or type(end) is not int or end < 0
                    or not checkpoint.get("optimizers") or not 0 <= state["best"]["cycle"] <= end
                    or state["best"]["method"] != "DR1" and not checkpoint.get("best_models")):
                raise ValueError("Invalid remote checkpoint")
            start = 0
            if run in local:
                here, model = local[run]
                if not compatible(here, state):
                    raise ValueError("Different experiments share a run ID")
                start = here["cycles"]
                old = db.execute("SELECT manifest,development,test FROM inputs WHERE id=?", (run,)).fetchone()
                count, = db.execute("SELECT count(*) FROM trials WHERE run=? AND cycle BETWEEN 1 AND ?",
                                    (run, start)).fetchone()
                if count != start:
                    raise ValueError("Incomplete local trial history")
                if start > end:
                    if state.get("test"):
                        raise ValueError("Cloud run is frozen")
                    if not old:
                        inputs = read_inputs(request, source, run, state["version"])
                        staged.append((run, here, model, inputs, []))
                    continue
                if start == end:
                    # The optimizer and retained policy serve different purposes.
                    # Repair a missing policy only when all other state agrees.
                    missing = not model.get("best_models") and checkpoint.get("best_models")
                    if missing:
                        model["best_models"] = checkpoint["best_models"]
                    if model != checkpoint or here["best"] != state["best"]:
                        raise ValueError("Conflicting checkpoints at the same cycle")
                    if not state.get("test") or here.get("test"):
                        if old and not missing:
                            continue
                        state = here
                elif here.get("test") or (start and not _same_trial(db, request, run, scope, start)):
                    raise ValueError("Divergent training history")
                if (here["best"]["sharpe"] is not None and
                        (state["best"]["sharpe"] is None or state["best"]["sharpe"] < here["best"]["sharpe"])):
                    raise ValueError("Cloud checkpoint would discard a better local model")
                # Preserve a deliberate local pause even if the remote run was training.
                if here["state"] in ("paused", "stopped") and state["state"] == "running":
                    state.update(state=here["state"], message=here["message"])
            inputs = read_inputs(request, source, run, state["version"])
            if run in local and old and fingerprint(old) != fingerprint(inputs):
                raise ValueError("Incompatible local inputs")
            records = [(run, n, json.dumps(r), json.dumps(m)) for n, r, m in trials(request, scope, start, end)]
            staged.append((run, state, checkpoint, inputs, records))

    if not local and not staged:
        raise ValueError("No recoverable experiments")
    with db:
        for run, state, checkpoint, inputs, records in staged:
            db.execute("INSERT OR REPLACE INTO runs VALUES (?,?,?)",
                       (run, json.dumps(state), json.dumps(checkpoint)))
            db.execute("INSERT OR REPLACE INTO inputs VALUES (?,?,?,?)", (run, *inputs))
            db.executemany("INSERT INTO trials VALUES (?,?,?,?)", records)
    return [run for run, *_ in staged]


def _same_trial(db, request, run, scope, cycle):
    saved = db.execute("SELECT result,models FROM trials WHERE run=? AND cycle=?", (run, cycle)).fetchone()
    _, result, models = next(trials(request, scope, cycle-1, cycle))
    return saved and json.loads(saved[0]) == result and json.loads(saved[1]) == models

"""Compare local DR1 cycle and fold scores with Supabase without writing to either database."""
import argparse
from contextlib import closing
from http.client import HTTPException
import json
import os
from pathlib import Path
import sqlite3
from urllib.error import HTTPError
from uuid import UUID

import learning_startup as startup
import learning_sync as sync


TRIAL = dict(training_sharpe="train_sharpe", validation_sharpe="sharpe",
             selected_sharpe="selected_sharpe", eligible="eligible", roi="roi",
             drawdown="drawdown", fills="fills", closed_trades="closed")
FOLD = dict(training_sharpe="training", validation_sharpe="validation",
            reward="reward", closed_trades="closed")


class AuditError(ValueError):
    """A discrepancy safe to report without printing payloads or credentials."""


def _scores(request, scope, table, fields):
    keys = ("cycle", "fold") if table == "dr1_folds" else ("cycle",)
    order = ",".join(f"{k}.asc" for k in keys)
    query = f"select={','.join((*keys, *fields))}&{scope}&order={order}&limit=1000"
    offset = 0
    while True:
        rows = request(f"{query}&offset={offset}", table=table)
        if not rows:
            return
        yield from rows
        offset += len(rows)  # A server-side cap can split one cycle across two pages.


def _compare(rows, fields, local, run, cycle, fold=None):
    label = f"run {run}, cycle {cycle}" + (f", fold {fold}" if fold else "")
    row = next(rows, None)
    if row is None or (row["cycle"], row.get("fold")) != (cycle, fold):
        raise AuditError(f"Missing or unexpected score at {label}.")
    for column, key in fields.items():
        # PostgREST can serialize float8 scores at 15 significant digits.
        # Accept exactly that rendering, keeping nulls and counts strict.
        expected = local.get(key)
        if isinstance(expected, float) and row.get(column) == float(format(expected, ".15g")):
            continue
        if key not in local or column not in row or row[column] != local[key]:
            raise AuditError(f"Different {column} at {label}.")


def audit(request, db, source, *, checkpointed=False):
    """Return checked cycle count, checked fold count and pending cycles by run."""
    source = str(UUID(source))
    runs = db.execute("""
        SELECT id, json_extract(snapshot, '$.cycles'), json_extract(snapshot, '$.state'),
               count(cycle), min(cycle), max(cycle)
        FROM runs LEFT JOIN trials ON run = id GROUP BY id ORDER BY id
    """).fetchall()
    if not runs:
        raise AuditError("No local runs to audit.")
    counts = {}
    for run, total, state, count, first, last in runs:
        if count != total or (count and (first != 1 or last != total)):
            raise AuditError(f"Incomplete local history for run {run}.")
        scope = f"source_id=eq.{source}&run_id=eq.{run}"
        end = total
        if checkpointed:
            saved = request(f"select=cycles:result->cycles&{scope}&kind=eq.checkpoint&cycle=eq.0")
            if not saved:
                raise AuditError(f"No cloud checkpoint for run {run}.")
            end = saved[0]["cycles"]
            if type(end) is not int or not 0 <= end <= total:
                raise AuditError(f"Invalid or newer cloud checkpoint for run {run}.")
        # A later upload during pagination belongs to the next audit. Frozen
        # histories still reject any extra rows beyond the local cycle count.
        if checkpointed or state == "running":
            scope += f"&cycle=lte.{end}"

        trials = _scores(request, scope, "dr1_trials", TRIAL)
        folds = _scores(request, scope, "dr1_folds", FOLD)
        checked = nfolds = 0
        while checked < end:
            # Finish each SQLite read before a network request so training can commit.
            batch = db.execute("SELECT cycle,result FROM trials WHERE run=? AND cycle BETWEEN ? AND ? "
                               "ORDER BY cycle", (run, checked + 1, min(end, checked + 500))).fetchall()
            if not batch:
                raise AuditError(f"Local history changed for run {run}.")
            for cycle, raw in batch:
                result = json.loads(raw)
                if cycle != checked + 1 or result["cycle"] != cycle or not result["folds"]:
                    raise AuditError(f"Invalid local trial in run {run}, cycle {checked + 1}.")
                result.setdefault("selected_sharpe", None)  # Absent in early runs.
                _compare(trials, TRIAL, result, run, cycle)
                for number, fold in enumerate(result["folds"], 1):
                    _compare(folds, FOLD, fold, run, cycle, number)
                    nfolds += 1
                checked += 1
        if next(trials, None) is not None or next(folds, None) is not None:
            raise AuditError(f"Unexpected cloud scores after run {run}, cycle {end}.")
        counts[run] = (checked, nfolds, total - checked)
    return counts


def _connect(source, path):
    if path is None and os.name == "nt" and startup.profile().is_file():
        config = json.loads(startup.protect(startup.profile().read_bytes(), decrypt=True))
        if str(UUID(config["source"])) != source:
            raise AuditError("The saved Windows profile belongs to another archive.")
        return sync.connect(config["url"], config["key"])
    return sync.connect(*sync.credentials(path))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpointed", action="store_true", help="Check only through each cloud checkpoint")
    parser.add_argument("--credentials-file", type=Path, help="Use an explicit file instead of the profile or prompt")
    args = parser.parse_args()
    try:
        source = str(UUID((sync.ROOT / "mirror-id.txt").read_text().strip()))
        uri = (sync.ROOT / "experiments.sqlite3").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            counts = audit(_connect(source, args.credentials_file), db, source, checkpointed=args.checkpointed)
        for run, (cycles, folds, pending) in counts.items():
            detail = f" {pending} local cycles beyond the checkpoint." if args.checkpointed else ""
            print(f"Verified {cycles} cycles and {folds} folds for run {run}.{detail}")
    except AuditError as exc:
        raise SystemExit(str(exc)) from None
    except HTTPError as exc:
        raise SystemExit(f"Supabase returned HTTP {exc.code}. Check the key and table setup.") from None
    except (OSError, HTTPException, sqlite3.Error, ValueError, TypeError, KeyError, EOFError) as exc:
        raise SystemExit(f"Cannot audit ({type(exc).__name__}). Check the local archive and credentials.") from None


if __name__ == "__main__":
    main()

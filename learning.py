"""Offline training, checkpointing and model selection for DR1."""
import argparse
import hashlib
import json
import math
import sqlite3
import threading
import time
import zlib
from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
from pathlib import Path

from learning_data import ROOT, compile_days, public_history, local_history, revision
from learning_experiment import Experiment, action_for, deflated_sharpe, metrics, split, window
from learning_replay import execution_settings
from risk_agent import MAX_POSITIONS
from strategy_review import ENTRY_RULES


def encode(data):
    return json.dumps(data, allow_nan=False, separators=(",", ":"))


def version():
    digest = hashlib.sha256(revision().encode())
    for name in ("learning", "learning_experiment", "learning_objective", "learning_algorithms", "learning_ppo"):
        digest.update(Path(__file__).with_name(name + ".py").read_text(encoding="utf-8").encode())
    return digest.hexdigest()


def database():
    return sqlite3.connect(ROOT / "experiments.sqlite3", timeout=10)


def worker_lock():
    # Separate database so readers can poll the run while training. Released on crash.
    ROOT.mkdir(parents=True, exist_ok=True)
    lock = sqlite3.connect(ROOT / "worker.sqlite3", timeout=0, check_same_thread=False)
    try:
        lock.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        lock.close()
        if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
            raise
        raise ValueError("A worker is active. Wait for the current cycle to finish.") from exc
    return lock


@contextmanager
def edit(db):
    with db:
        db.execute("BEGIN IMMEDIATE")
        data = latest(db)
        yield data
        db.execute("UPDATE runs SET snapshot=? WHERE id=?", (encode(data), data["id"]))


def latest(db):
    row = db.execute("SELECT snapshot FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        raise ValueError("Prepare an experiment first.")
    return json.loads(row[0])


def register(days, accepted, excluded, source, options):
    if not accepted:
        raise ValueError("No usable history. Check the dates and data source.")
    development, test, cuts = split(days, options.get("folds_count", 2))
    dates = sorted(days)
    a, c = cuts[0], cuts[-1]
    settings = dict(state="ready", cycles=0, elapsed=0., message="Ready for offline training.",
                    start=dates[0], end=dates[-1], validation_start=dates[a], validation_end=dates[c-1],
                    test_start=dates[c], cuts=cuts, source=source, symbols=len(accepted),
                    excluded=len(excluded), version=version(), **options)
    experiment = Experiment(development, settings)
    if not experiment.trainable:
        raise ValueError("Too few DR1 setups in the first training window. Supply more history or more stocks.")
    settings.update(trainable=experiment.trainable, leaders={}, method_stats={})
    checkpoint = dict(optimizers=experiment.optimizers(), moments={}, best_models=None)
    comparisons = []
    for result, models in experiment.grid():
        if result["method"] == "DR1":
            settings["baseline"] = result
        comparisons.append((result, models))
    if not any(r["train_sharpe"] is not None for r, _ in comparisons):
        raise ValueError("No variable DR1 training returns. Supply more history or more stocks.")
    settings["best"] = settings["baseline"]
    comparisons.sort(key=lambda pair: pair[0]["sharpe"] if pair[0]["sharpe"] is not None else -math.inf,
                     reverse=True)
    settings["comparisons"] = []
    for result, models in comparisons:
        consider(settings, checkpoint, result, models)
        settings["comparisons"].append({k: v for k, v in result.items()
                                        if k not in ("curve", "folds", "examples", "actions", "regimes")})
    if settings["benchmark"]:
        gross = metrics([window(days, experiment.base).run(None, 0)], "DR1")
        settings.update(full_gross_sharpe=gross["sharpe"], full_gross_fills=gross["fills"])
    with closing(worker_lock()), closing(database()) as db, db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY, snapshot TEXT, checkpoint TEXT);
            CREATE TABLE IF NOT EXISTS inputs(id INTEGER PRIMARY KEY, manifest TEXT, development BLOB, test BLOB);
            CREATE TABLE IF NOT EXISTS trials(run INTEGER, cycle INTEGER, result TEXT, models TEXT,
                                               PRIMARY KEY(run,cycle));
        """)
        run = db.execute("INSERT INTO runs(checkpoint) VALUES (?)", (encode(checkpoint),)).lastrowid
        settings["id"] = run
        db.execute("UPDATE runs SET snapshot=? WHERE id=?", (encode(settings), run))
        db.execute("INSERT INTO inputs VALUES (?,?,?,?)",
                   (run, encode(dict(accepted=accepted, excluded=excluded)),
                    zlib.compress(encode(development).encode()), zlib.compress(encode(test).encode())))
    return settings


def _promoted_model(db):
    """A new experiment leaves the last successful, compatible final test in effect."""
    row = db.execute("""
        SELECT snapshot, checkpoint FROM runs
        WHERE json_extract(snapshot, '$.promoted') = 1
          AND json_extract(snapshot, '$.state') = 'completed'
          AND json_extract(snapshot, '$.test.sharpe') IS NOT NULL
          AND json_extract(snapshot, '$.version') = ?
        ORDER BY id DESC LIMIT 1
    """, (version(),)).fetchone()
    if row is None:
        return None
    run, checkpoint = map(json.loads, row)
    models = checkpoint.get("best_models")
    if not models or models[-1].get("method") != run["test"]["method"]:
        raise ValueError("The tested model checkpoint is missing or inconsistent.")
    model = models[-1]
    return dict(run_id=run["id"], cycle=run["best"]["cycle"], method=model["method"],
                entry_rule=run["best"]["entry_rule"], cost_bps=run["cost_bps"],
                test_start=run["test_start"], end=run["end"], sharpe=run["test"]["sharpe"],
                symbols=run["symbols"], source=run["source"], model=model)


def backtest_model():
    """Read one immutable model per backtest, without creating a learning archive."""
    path = ROOT / "experiments.sqlite3"
    if not path.exists():
        return None
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return _promoted_model(db)


def status():
    if not (ROOT / "experiments.sqlite3").exists():
        return dict(state="empty", message="")
    with closing(database()) as db:
        db.execute("BEGIN")
        data = latest(db)
        promoted = _promoted_model(db)
        if promoted:
            data["backtest_model"] = {k: v for k, v in promoted.items() if k != "model"}
        items = db.execute("SELECT result FROM trials WHERE run=? ORDER BY cycle DESC LIMIT 100",
                           (data["id"],)).fetchall()
        data["history"] = [json.loads(r) for r, in reversed(items)]
    data["compatible"] = data.get("version") == version()
    if not data["compatible"]:
        data.update(state="archived", message="This experiment uses a different training version. "
                    "Prepare a new experiment to use the current trainer. Saved records are unchanged.")
        return data
    if data["state"] == "running":
        try:
            worker_lock().close()
        except ValueError:
            pass
        else:
            data.update(state="stopped", message="Worker interrupted. Resume from the saved cycle.")
    return data


def load(db, data, *, test=False):
    if data["version"] != version():
        raise ValueError("Training code changed. Prepare a new experiment to avoid mixing results.")
    part = "test" if test else "development"
    payload, checkpoint = db.execute(
        f"SELECT {part}, checkpoint FROM inputs JOIN runs USING(id) WHERE id=?", (data["id"],)).fetchone()
    return json.loads(zlib.decompress(payload)), json.loads(checkpoint)


def consider(data, checkpoint, current, models):
    best = data["best"]["sharpe"]
    if current["eligible"] and current["method"] != "DR1":
        leaders = data["leaders"]
        leader = leaders.get(current["method"])
        if not leader or current["sharpe"] > leader["sharpe"]:
            leaders[current["method"]] = {k: v for k, v in current.items() if k != "curve"}
    if current["eligible"] and (best is None or current["sharpe"] > best):
        data["best"] = current
        checkpoint["best_models"] = models
    data["dsr"] = deflated_sharpe(checkpoint["moments"], data["best"], current)


def save_cycle(db, checkpoint, current, models, elapsed):
    with edit(db) as data:
        stats = data.setdefault("method_stats", {}).setdefault(
            current["method"], dict(trials=0, eligible=0, rejections={}, seeds={}))
        stats["trials"] += 1
        stats["eligible"] += int(current["eligible"])
        for reason in current["rejections"]:
            stats["rejections"][reason] = stats["rejections"].get(reason, 0) + 1
        if current.get("seed") is not None:
            seed = stats["seeds"].setdefault(str(current["seed"]), dict(trials=0, eligible=0))
            seed["trials"] += 1
            seed["eligible"] += int(current["eligible"])
        consider(data, checkpoint, current, models)
        data["current"] = current
        data["cycles"] = current["cycle"]
        data["elapsed"] += elapsed
        db.execute("UPDATE runs SET checkpoint=? WHERE id=?", (encode(checkpoint), data["id"]))
        summary = {k: v for k, v in current.items() if k != "curve"}
        summary["selected_sharpe"] = data["best"]["sharpe"]
        db.execute("INSERT INTO trials VALUES (?,?,?,?)",
                   (data["id"], current["cycle"], encode(summary), encode(models)))
        if data["limit"] and data["cycles"] >= data["limit"]:
            data.update(state="completed", message="Cycle limit reached. Extend via CLI or run the final test.")
    return data


def train(lock):
    with closing(lock), closing(database()) as db:
        try:
            data = latest(db)
            development, checkpoint = load(db, data)
            experiment = Experiment(development, data)
            while latest(db)["state"] == "running":
                started = time.monotonic()
                current, models = experiment.cycle(checkpoint["optimizers"], data["cycles"] + 1)
                data = save_cycle(db, checkpoint, current, models, time.monotonic() - started)
                deadline = time.monotonic() + data["delay"]
                while data["state"] == "running" and (remaining := deadline - time.monotonic()) > 0:
                    time.sleep(min(.5, remaining))
                    data = latest(db)
        except KeyboardInterrupt:
            with edit(db) as data:
                data.update(state="stopped", message="Interrupted. Last complete checkpoint retained.")
        except Exception as exc:
            with edit(db) as data:
                data.update(state="error", message=f"Training stopped. {exc}")
            raise


def control(action, *, background=True, limit=None):
    if not (ROOT / "experiments.sqlite3").exists():
        raise ValueError("Prepare data first.")
    if action in ("pause", "stop"):
        with closing(database()) as db, edit(db) as data:
            if data["version"] != version():
                raise ValueError("Archived run. Prepare a new experiment to use the current trainer.")
            if data["state"] != "running" and not (action == "stop" and data["state"] == "paused"):
                raise ValueError("No active training to pause or stop.")
            state = "paused" if action == "pause" else "stopped"
            data.update(state=state, message="Any cycle in progress will finish and save. Resume to continue.")
        return
    if action not in ("start", "resume", "train"):
        raise ValueError("Unknown training command.")
    lock = worker_lock()
    try:
        with closing(database()) as db, edit(db) as data:
            if data.get("test"):
                raise ValueError("Final test already opened. This experiment is frozen.")
            if action == "start" and data["state"] != "ready":
                raise ValueError("This experiment has already started.")
            if data["version"] != version():
                raise ValueError("Training code changed. Prepare a new experiment.")
            if limit is not None:
                data["limit"] = limit
            if data["limit"] and data["limit"] <= data["cycles"]:
                raise ValueError("Extend with train --limit above the saved cycle count, or 0 for continuous.")
            if data["limit"] < 0 or (not data["limit"] and data["delay"] < 1):
                raise ValueError("Continuous training requires a delay of at least one second. Use a nonnegative limit.")
            data.update(state="running", message="Training locally. Each cycle saves optimizer state.")
        if background:
            threading.Thread(target=train, args=(lock,), daemon=True, name="DR1 training").start()
        else:
            train(lock)
    except BaseException:
        lock.close()
        raise


def _promotion_decision(data, days, incumbent):
    """Compare frozen policies on the same reserved dates, listings and per-side costs."""
    candidate = data["test"]
    comparisons = [data["test_baseline"]]
    if incumbent:
        rule = incumbent["entry_rule"]
        if data["mode"] not in ("search", rule):
            return False, "This run lacks the current model's entry rule. Use search mode to compare both."
        result = window(days, rule).run(action_for(incumbent["model"]), data["cost_bps"],
                                        execution=execution_settings(data))
        data["test_incumbent"] = metrics([result], incumbent["method"], incumbent["cycle"])
        data["test_incumbent"]["run_id"] = incumbent["run_id"]
        comparisons.append(data["test_incumbent"])
    score = candidate["sharpe"]
    if score is None or any(r["sharpe"] is None for r in comparisons):
        return False, "A test Sharpe was undefined."
    if any(score <= r["sharpe"] for r in comparisons):
        return False, "The selected model did not beat every benchmark on test Sharpe."
    if candidate["closed"] < data["min_trades"] or candidate["roi"] <= 0:
        return False, "The test needs a positive return and the minimum number of closed trades."
    if candidate["drawdown"] > data["max_drawdown"]:
        return False, "Test drawdown exceeded the configured limit."
    return True, "The selected model achieved a higher test Sharpe and met the run's risk limits."


def final_test():
    """Open the reserved window once and commit the backtesting decision with its scores."""
    if not (ROOT / "experiments.sqlite3").exists():
        raise ValueError("Prepare data first.")
    with closing(worker_lock()), closing(database()) as db, edit(db) as data:
        if data.get("test") or not data["cycles"]:
            raise ValueError("Final test requires a trained, untested run.")
        if data["best"]["method"] == "DR1":
            raise ValueError("No eligible candidate beat DR1. Holdout remains closed.")
        days, checkpoint = load(db, data, test=True)
        models = checkpoint["best_models"]
        execution = execution_settings(data)
        base = window(days, data["baseline"]["entry_rule"]).run(None, data["cost_bps"], execution=execution)
        data["test_baseline"] = metrics([base], "DR1")
        action = action_for(models[-1])
        result = window(days, data["best"]["entry_rule"]).run(action, data["cost_bps"], execution=execution)
        data["test"] = metrics([result], models[-1]["method"],
                               data["best"]["cycle"], data["best"]["train_sharpe"])
        promoted, reason = _promotion_decision(data, days, _promoted_model(db))
        outcome = "Backtesting default updated." if promoted else "Backtesting default unchanged."
        data.update(state="completed", promoted=promoted, message=f"{outcome} {reason} This run is frozen.")


def prepare(args):
    if not date(1971, 2, 5) <= args.start < args.end < datetime.now(timezone.utc).date():
        raise ValueError("Use completed dates in order with at least 400 days since the Unix epoch.")
    if (not 0 <= args.cost_bps < 10000 or not 0 < args.max_drawdown <= 1 or args.min_trades < 1
            or not math.isfinite(args.target) or args.limit < 0 or not 0 <= args.delay <= 86400):
        raise ValueError("Invalid costs, drawdown, trade count, target, cycle limit or delay.")
    if args.limit == 0 and args.delay < 1:
        raise ValueError("Use a delay of at least one second for continuous training.")
    if args.classic and any(v is not None for v in (args.folds, args.seeds, args.max_positions,
                                                    args.max_open_risk, args.slippage_bps)):
        raise ValueError("Enhanced execution, seeds and window options cannot be used with --classic.")
    enhanced = {}
    if not args.classic:
        if args.benchmark:
            raise ValueError("The full-period gross benchmark opens reserved dates. Use it only with --classic.")
        first = 42 if args.seed is None else args.seed
        seeds = args.seeds or [first, first + 1, first + 2]
        slots = MAX_POSITIONS if args.max_positions is None else args.max_positions
        budget = .03 if args.max_open_risk is None else args.max_open_risk
        slippage = 2. if args.slippage_bps is None else args.slippage_bps
        if len(set(seeds)) != len(seeds):
            raise ValueError("Supply distinct seeds.")
        if slots < 1 or not 0 < budget <= 1 or not 0 <= slippage < 10000 - args.cost_bps:
            raise ValueError("Invalid position limit, risk budget or combined execution costs.")
        enhanced = dict(enhanced=True, seeds=seeds, folds_count=args.folds or 4,
                        max_positions=slots, max_open_risk=budget, slippage_bps=slippage)
        args.seed = seeds[0]
    elif args.seed is None:
        args.seed = 42
    market = args.symbols is None and args.history is None
    if args.sample is not None and (not market or args.sample < 1):
        raise ValueError("Use --sample with --market and a positive sample size.")
    if args.history:
        history = local_history(args.history, args.start, args.end)
        source = "Local daily history"
    else:
        history = public_history(args.start, args.end, args.symbols, args.sample, ROOT, args.offline)
        source = "US listings" if market else "Selected stocks"
        if args.sample:
            source += f" · sample of {args.sample}"
    days, accepted, excluded = compile_days(history, args.start, args.end, args.mode, ROOT)
    if excluded and not market:
        raise ValueError(f"Some selected histories failed. First exclusions: {list(excluded.items())[:5]}")
    if market and len(accepted) < .8 * (len(accepted) + len(excluded)):
        raise ValueError("Less than 80% market coverage. Retry preparation to fill missing histories.")
    options = {k: vars(args)[k] for k in ("mode", "limit", "cost_bps", "max_drawdown", "target",
                                        "seed", "min_trades", "delay", "benchmark")}
    register(days, accepted, excluded, source, {**options, **enhanced})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    setup = commands.add_parser("prepare")
    source = setup.add_mutually_exclusive_group()
    source.add_argument("--market", action="store_true", help="All supported US listings (default)")
    source.add_argument("--symbols", nargs="+", help="Restrict the experiment to these stocks")
    source.add_argument("--history", type=Path)
    setup.add_argument("--sample", type=int, help="Limit the market to a reproducible sample of N stocks", metavar="N")
    setup.add_argument("--offline", action="store_true", help="Use cached downloads only")
    setup.add_argument("--benchmark", action="store_true", help="Also measure original gross full-period DR1")
    setup.add_argument("--start", type=date.fromisoformat, required=True)
    setup.add_argument("--end", type=date.fromisoformat, required=True)
    setup.add_argument("--mode", choices=[*ENTRY_RULES, "search"], default="search")
    setup.add_argument("--limit", type=int, default=240, help="Total cycles, 0 for continuous")
    setup.add_argument("--delay", type=float, default=15., help="Seconds between cycles")
    setup.add_argument("--classic", action="store_true", help="Use the original two-window RL/Bayesian search")
    streams = setup.add_mutually_exclusive_group()
    streams.add_argument("--seed", type=int, help="First of three consecutive seeds, or single classic seed")
    streams.add_argument("--seeds", type=int, nargs="+", help="Independent training seeds (default 42 43 44)")
    setup.add_argument("--folds", type=int, choices=range(2, 7), help="Walk-forward windows (default 4)")
    setup.add_argument("--max-positions", type=int, help="Open and pending symbols (default 5)")
    setup.add_argument("--max-open-risk", type=float, help="Total planned risk as a fraction of equity (default .03)")
    setup.add_argument("--slippage-bps", type=float, help="Additional friction per filled side (default 2)")
    setup.add_argument("--min-trades", type=int, default=10)
    setup.add_argument("--cost-bps", type=float, default=5.)
    setup.add_argument("--max-drawdown", type=float, default=.15)
    setup.add_argument("--target", type=float, default=.52)
    commands.add_parser("train").add_argument("--limit", type=int)
    for action in ("status", "pause", "stop", "resume", "test"):
        commands.add_parser(action)
    args = parser.parse_args()
    try:
        if args.action == "prepare":
            prepare(args)
        elif args.action == "test":
            final_test()
        elif args.action != "status":
            control(args.action, background=False, limit=getattr(args, "limit", None))
        data = status()
        data.pop("history", None)
        data.pop("comparisons", None)
        for key in ("current", "best", "baseline", "test", "test_baseline", "test_incumbent"):
            if data.get(key):
                data[key].pop("curve", None)
        print(json.dumps(data, indent=2))
    except (ValueError, sqlite3.Error, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()

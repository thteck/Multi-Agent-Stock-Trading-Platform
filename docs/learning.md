# Training DR1 for higher Sharpe

The learning page compares the existing DR1 portfolio with fixed rules, a reinforcement learning policy and a Bayesian parameter search. The goal is an annualised **validation Sharpe of at least 0.52 after simulated costs**. The worker keeps searching after it reaches that value. A higher result on historical data is no guarantee of a live return.

## Run locally

Use Python 3.12 from the project directory. The trainer uses the standard library. If the Windows pyenv shim has no selected version, set `$env:PYENV_VERSION = "3.12.10"` in the current PowerShell session if that version is installed, or use the full path to python.exe.

```powershell
python learning.py status
python dashboard.py
```

Open [Backtesting → Reinforcement learning](http://127.0.0.1:8765/learning). The page refreshes every five seconds. If a run is already prepared, use **Start training** or **Resume**. If it is running, the status, best arrangement and recent cycles are already visible. You can close the browser tab. Keep the dashboard process running if you started training from the page.

**Pause** and **Stop** both let the current cycle finish and save. Wait for the worker to release its lock before resuming. Stop keeps the experiment for later use. Only one worker can train at a time. Closing its process or rebooting the computer interrupts training. Relaunch the dashboard and resume the last complete cycle. No system service is installed.

### Prepare a new experiment

Preparation selects a new active experiment and retains earlier runs in the local archive. Stop training before switching datasets. To compare the four rules using the project's public price feed and all supported US listings, run the following once.

```powershell
python learning.py prepare --market --mode search --start 2021-12-15 --end 2026-12-14
```

For a smaller reproducible experiment add `--sample 768`. The sample ranks symbols by a SHA-256 hash, independent of price and performance. To supply an explicit universe, replace `--market` with `--symbols AAPL MSFT NVDA ...` using actual symbols. Small lists may produce too few setups for learning. Use `--history path` to read a CSV, a folder of CSVs, or a SQLite database with a daily_candles table. CSV columns are symbol, date, open, high, low and close. The filename without its extension supplies the ticker when the symbol column is absent. Provide up to 400 calendar days of warm-up before the start.

Preparation caches price responses by ticker and inclusive date range. The first listing snapshot stays fixed for that range. Repeating a command retries missing histories. Use `--offline` for cached prices only. A full US run can take considerable time. A failed explicit ticker aborts preparation. Market runs report exclusions and require at least 80% coverage. Included tickers can have shorter histories, including recent listings. The actual first and last available dates are shown.

Use `--mode daily`, `weekly`, `combined` or `confirmed` to restrict the entire experiment to one entry rule. In search mode the benchmark is combined DR1 at $1,000 risk and a 2R target. The benchmark and all candidates use the same costs and validation dates. The optional `--benchmark` also computes original gross Sharpe over the entire requested span, including the reserved dates. Leave it off to avoid seeing a full-period aggregate before testing.

### Command-line controls

```powershell
python learning.py train
python learning.py pause
python learning.py resume
python learning.py stop
python learning.py train --limit 200
python learning.py train --limit 0
```

Train and resume run in the foreground. Send pause or stop from the dashboard or a second terminal. The limit is the total number of cycles including earlier cycles. Zero enables continuous training. The worker waits 15 seconds between cycles by default. Use `--delay` at preparation to change that interval. Continuous training requires at least a one-second wait. The dashboard shows cumulative compute time excluding those waits.

## What changes during learning

Every experiment starts with a fixed comparison of the enabled rules. Search mode evaluates 40 combinations.

| Setting | Values |
| --- | --- |
| Entry | Daily, weekly, either signal, daily with weekly confirmation |
| Planned reward per unit of risk | 1R, 1.5R, 2R, 2.5R, 3R |
| Risk per filled position before costs | $500 or $1,000 |
| Starting cash | $100,000 per window |
| Trading friction | 5 basis points per side, configurable with `--cost-bps` |

For example, a 1:2.5 arrangement with $500 risk targets $1,250 gross profit. The original stop stays in place. The planned target can affect cancellation before a pullback fill. The simulator recalculates the target at the actual fill and allows fractional shares. It debits costs on each executed side. Cash cannot be borrowed and same-day sales cannot fund new entries. An open trade is marked at the last close. Costs are a flat approximation, with no future exit fee charged on open positions.

The trainer rotates entry rules in pairs of cycles. A rule with fewer setups than the minimum required closed trades in the first training window stays in the fixed comparison only.

* **Reinforcement learning** uses a linear softmax policy and REINFORCE with four full-portfolio episodes, a leave-one-out reward baseline and Adam updates. It can skip a signal or choose one of the ten size and target combinations. Inputs include the signal frame, entry type, pattern, relative stop distance, candle close location, available cash fraction and portfolio drawdown. Each update is scored using the resulting deterministic policy. The displayed decisions include unfilled orders.
* **Bayesian optimisation** searches over stop-distance bounds, minimum close location within the bar, risk size and target. A Gaussian process proposes new settings using an upper confidence bound. It retains a bounded history of recent and high-scoring trials. The page displays the latest training window's parameters.
* **Reward** uses annualised net Sharpe from daily equity returns, with sample standard deviation, 252 sessions per year and a zero risk-free rate. Cash days count. For each percentage point of drawdown above the limit, the score loses 0.10. Scores have a floor of −5. Undefined Sharpe and insufficient trades receive −5.

## How to read the results

The chronological split uses the union of trading dates. Each window starts flat. Earlier candles can supply signal context. Open trades and pending orders never cross into a new evaluation window.

| Window | Training history | Evaluation |
| --- | --- | --- |
| First walk-forward window | First 60% | Next 10% |
| Second walk-forward window | First 70% | Next 10% |
| Reserved final test | Frozen selected policy from the second window | Last 20% |

The optimizers in each window have independent state. Validation returns are chained across the two windows. **Training Sharpe** refers to the second training window. Each cycle records both policies and per-window metrics. The fixed comparison table includes ineligible results so a high Sharpe from very few trades remains visible.

By default, each training period and pooled validation must have at least ten closed trades, a positive net return and maximum drawdown at or below 15%. Each validation window must have at least one closed trade. These are selection criteria, not intraday loss controls. Adjust them at preparation with `--min-trades` and `--max-drawdown` (a fraction). The 0.52 milestone can be changed using `--target`. It does not alter the reward or halt training. The seed defaults to 42.

A qualifying challenger must strictly beat the retained validation Sharpe. Until then the original DR1 benchmark remains visible even if it fails the eligibility criteria. A fixed rule can win outright. The best result for each eligible method stays visible even as the latest cycle changes.

Repeated selection on the same data can overfit. The exploratory [Deflated Sharpe Ratio](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2460551) uses validation return skewness and kurtosis, the variance across defined trial Sharpes and an independent-trial approximation. Related candidates are correlated, so this is only a sensitivity check. Today's listings can omit delisted stocks, and full-series feed validation can exclude stocks with missing history. Gap stops settle at the bracket price as in the original backtest. Real fills can differ. Dividends are excluded.

### Final evaluation

After deciding to end selection, stop the worker and use `python learning.py test` once. This compares the retained candidate with the original on the reserved dates. It requires at least one training cycle and a qualifying improvement. The command freezes the experiment. Test results never promote a model. Reusing those dates in a new experiment no longer constitutes an independent test.

### Local records

The ignored `.learning/` folder contains the price and signal caches, a process lock and `experiments.sqlite3`. Its runs table holds settings, the selected policy and optimizer checkpoints. Inputs stores the accepted and excluded symbols with reasons and separate compressed development and test data. Trials stores cycle summaries and policy snapshots. Each cycle commits atomically. A changed training implementation requires a newly prepared experiment. Running continuously adds trial rows over time. Keep this database on one machine while the worker runs.

The trainer repeatedly replays the prepared dataset. It does not download new prices mid-run, publish a scanner policy, access a brokerage account or submit trades.

## Optional Supabase sync

The local SQLite database is the source of truth. A separate worker copies all experiments to the `public.dr1_training` table in your Supabase project. It sends trial metrics, policy parameters, run summaries and the latest optimizer checkpoint for each run. It leaves price history, reserved input data, broker records and credentials out of the table. **Keep the local database and the original data.** This is a one-way results mirror, not a complete backup or a cloud training service.

For a new project, run [the table setup script](supabase.sql) once in the Supabase SQL Editor. Use a dedicated project and keep the secret key private. The worker never passes the key to the dashboard. Do not put the key in source control, chat, a command argument or a shared folder.

### Check progress

Open [Reinforcement learning](http://127.0.0.1:8765/learning) to see the last verified cycle, pending cycle count and local verification time. In Supabase, open **Table Editor → dr1_training**. Filter by `run_id` and `kind = trial`, then sort `cycle` descending. Rows with `kind = checkpoint` use cycle zero as a fixed key. The saved cycle is in `result.cycles`. The selected policy is in `models.best_models`.

The worker syncs every five minutes. It checks for a new best model, a new run or a state change every five seconds and starts an early upload when detected. Each upload verifies the new trial IDs before updating and reading back the checkpoint. On startup and daily, it checks all cycle IDs to repair gaps. Interrupted requests retry with a delay of 15 seconds to five minutes. If the worker reports an error, check the key, project, database quota and table permissions before restarting.

### Control sync separately from training

From the project directory in PowerShell, use the following commands with your Python 3.12 interpreter.

```powershell
python learning_sync.py --status
python learning_sync.py --stop
python learning_sync.py
```

The first command reads the last local receipt. The second stops only the sync worker after any active request. The last command starts an interactive worker. Enter the project URL and secret key locally and type `SYNC`. Keep that terminal open. Use `--once` for a single reconciliation. A worker started in the background runs independently of the browser and terminal. After a reboot, restart training and sync separately. No startup task is installed.

The worker uses `.learning/mirror-id.txt` to identify the local experiment archive. Preserve that file with `experiments.sqlite3` to avoid duplicating data. Keep a single writer for each archive. Local sync receipts in `.learning/sync-status.json` contain only timestamps, status and cycle counts. A missing or stale receipt does not affect training.

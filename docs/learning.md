# Training DR1 for higher Sharpe

The learning page compares the existing DR1 portfolio with fixed rules, a reinforcement learning policy and a Bayesian parameter search. The goal is an annualised **validation Sharpe of at least 0.52 after simulated costs**. The worker keeps searching after it reaches that value. A higher result on historical data is no guarantee of a live return.

## Run locally

Use Python 3.12 from the project directory. The trainer uses the standard library. If the Windows pyenv shim has no selected version, set `$env:PYENV_VERSION = "3.12.10"` in the current PowerShell session if that version is installed, or use the full path to python.exe.

```powershell
python learning.py status
python dashboard.py
```

Open [Backtesting → Reinforcement learning](http://127.0.0.1:8765/learning). The page refreshes every five seconds. If a run is already prepared, use **Start training** or **Resume**. If it is running, the status, best arrangement and recent cycles are already visible. You can close the browser tab. Keep the dashboard process running if you started training from the page.

Open **Terminal commands** to copy the full-market preparation command and the commands for training, checking progress, pausing, resuming, stopping and testing. The guide uses the project's Windows `.venv` interpreter when available. Uncheck **Use Windows .venv** to use `python` from the active environment. Run one command at a time from the project folder.

**Pause** and **Stop** both let the current cycle finish and save. Wait for the worker to release its lock before resuming. Both choices persist across Windows sign-ins. Leave training running when you shut down if you want it to resume automatically.

## Windows sign-in and recovery

The installed **DR1 Learning** shortcut in the current user's Windows Startup folder runs `learning_startup.py` at sign-in. It compares the local archive with Supabase before starting training. A newer local checkpoint stays in place. When Supabase is ahead, the launcher verifies the prepared inputs, downloads missing trial records and restores the optimizer and best policy together. A conflict stops recovery instead of overwriting the archive. Only a previously running, compatible experiment below its cycle limit resumes. A completed or tested experiment stays frozen.

Training stops while the computer is off. A cycle interrupted before its local commit can run again. The launcher waits and retries if the network is unavailable. Keep the project folder available offline on this PC and keep the Python installation in place. Once started, training can continue through network outages. The launcher starts the dashboard on port 8765 and the sync worker separately from the trainer. Open the dashboard to check progress. Startup events are logged to `.learning/startup.log`.

To disable automatic launch, open `shell:startup` in Windows and move the DR1 Learning shortcut out of the folder. This does not stop an existing session. To launch manually, run that shortcut or use `python learning_startup.py`. The launcher runs the sync loop until stopped.

### Replacement PC or rotated Supabase key

1. Stop the previous machine's trainer and sync worker after verifying there are no pending cycles. Use only one machine per archive. If the previous machine is unavailable, recovery is limited to the last cloud checkpoint.
2. Install Python 3.12 and use the same project code including file line endings. The trainer checks the implementation hash. Keep the original `.learning/mirror-id.txt` if possible. On a fresh machine with an empty workspace, configuration can identify a single cloud archive automatically.
3. Run `python learning_startup.py --configure` and enter the project URL and secret key privately. The launcher saves an encrypted profile in `%LOCALAPPDATA%\DR1Learning\supabase.dpapi`, bound to the Windows account on this PC. Do not copy that profile between PCs. Run the configuration again when rotating the key.
4. Run `python learning_startup.py` to restore the archive. To enable future automatic launch on a new machine, put a shortcut to your Python 3.12 `pythonw.exe` in `shell:startup` with arguments `-E -s "FULL_PATH_TO_PROJECT\learning_startup.py"` and the project directory as its working folder. No credentials belong in the shortcut.

### Prepare a new experiment

Preparation checks **all supported US listings** by default. It uses the same exchange directories as the full-market backtest and skips ETFs, test issues and unsupported ticker formats. The `--market` flag makes this default explicit. The command below compares all four rules using the project's public price feed.

```powershell
python learning.py prepare --market --mode search --start 2021-12-15 --end 2026-12-14
```

Training, validation and the final test all use the same prepared set of stocks. Only the dates change. To switch from a smaller run to the full market, stop the worker and run the command above. Preparation makes the new experiment active and retains earlier runs in the local archive.

For a smaller reproducible experiment add `--sample 768`. The sample ranks symbols by a SHA-256 hash, independent of price and performance. To restrict the entire experiment to specific stocks, replace `--market` with `--symbols` followed by the tickers. Small lists may produce too few setups for learning. Use `--history path` to read a CSV, a folder of CSVs, or a SQLite database with a daily_candles table. CSV columns are symbol, date, open, high, low and close. The filename without its extension supplies the ticker when the symbol column is absent. Provide up to 400 calendar days of warm-up before the start.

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

After at least one cycle and an eligible validation improvement over DR1, stop the worker. Run `python learning.py test` once when you are ready to freeze the experiment. The test evaluates the selected policy from the second training window against original DR1 and any previous Backtesting winner. All use the same reserved dates, stocks, starting balance and costs for this comparison.

The selected model becomes the **Backtesting** default automatically when its net test Sharpe strictly beats every comparison, its net return is positive, its closed trade count reaches `--min-trades` and its drawdown is within `--max-drawdown`. A tie, undefined Sharpe or missing entry rule leaves the current default in place. Search mode includes all four rules. The validation milestone of 0.52 alone never changes Backtesting.

The learning page shows the decision and the active model. Open [Backtesting](http://127.0.0.1:8765/backtest) to replay its saved rule, fixed, RL or Bayesian policy, and costs. A new experiment keeps the last compatible winner until another test replaces it. The four original DR1 options remain available for fee-free replays. The scanner and broker workflows are unchanged.

The final test is a one-time comparison. Reusing those dates in a new experiment no longer constitutes an independent test. The dashboard can download fresh histories, so later replays can differ from a frozen test if listings or prices change.

### Local records

The ignored `.learning/` folder contains the price and signal caches, a process lock and `experiments.sqlite3`. Its runs table holds settings, the selected policy and optimizer checkpoints. Inputs stores the accepted and excluded symbols with reasons and separate compressed development and test data. Trials stores cycle summaries and policy snapshots. Each cycle commits atomically. A changed training implementation requires a newly prepared experiment. Running continuously adds trial rows over time. Keep this database on one machine while the worker runs.

The trainer repeatedly replays the prepared dataset. It does not download new prices mid-run, publish a scanner policy, access a brokerage account or submit trades.

## Optional Supabase sync

SQLite commits each completed cycle locally. The sign-in worker copies trial metrics, policy parameters, run settings and optimizer checkpoints to `public.dr1_training`. For each positive run ID it also stores one immutable backup under the corresponding negative run ID. This contains the symbol manifest and the compressed replay inputs, including the reserved test window, with SHA-256 checksums. Backing up the reserved window never scores it. The original price cache, source code, broker records and credentials are excluded. Retain a copy of the project code separately.

For a new project or a project with only the original archive, run [the migration](supabase.sql) as the database owner in the Supabase SQL Editor. It backfills existing records and installs a trigger for new uploads in one transaction. Repeating the script checks coverage and fills missing rows. [The SQL smoke test](../tests/supabase_test.sql) exercises retries, legacy rules, missing scores and immutable history using synthetic records that roll back. Keep the secret key private. The worker never passes it to the dashboard. Do not put credentials in source control, chat, a command argument or a shared folder.

### Find a cycle in Supabase

In **Table Editor**, open **dr1_trial_trace**, filter by `source_id` and `run_id`, then sort `cycle` descending. Each positive cycle has its own row, including ineligible candidates. The two training windows have separate rewards. A missing Sharpe is stored as SQL NULL even when the trainer assigned a numeric penalty. The historical best and final test are separate from each candidate's own score.

| Table or view | What to look for |
| --- | --- |
| `dr1_trial_trace` | One row per cycle with the entry rule, method, validation Sharpe, ordered fold rewards, selection and checkpoint status |
| `dr1_trials` | Training, pooled validation and selected Sharpe, return, drawdown, trades and eligibility |
| `dr1_folds` | One row per cycle and training window with the reward, training and validation Sharpe and policy |
| `dr1_score_coverage` | Recorded cycles and rewards, gaps and counts of undefined validation Sharpes |
| `dr1_runs`, `dr1_inputs`, `dr1_symbols` | Settings, data fingerprints and symbol inclusion or exclusion |
| `dr1_comparisons` | Fixed entry rules, risk multipliers and reward targets evaluated before training |
| `dr1_checkpoints`, `dr1_final_results` | Checkpoint revisions received from migration onward and reserved test results when available |
| `dr1_training` | Original recovery payloads including the latest optimizer and selected model, plus frozen data under negative run IDs |

The `dr1_training_run_fk` foreign key links `dr1_training(source_id, parent_run_id)` to `dr1_runs(source_id, run_id)`. PostgreSQL calculates `parent_run_id` from the absolute value of the signed `run_id`. For example, a trial for run 3 and its input backup under −3 both belong to run 3 in the same archive. Keep using the signed ID for recovery and omit the generated column from uploads. The check runs at commit so the first upload can create its parent through the trigger.

The trigger records the cycle and its folds in the same transaction as the upload. It rejects missing reward fields, mismatched policies, conflicting rewrites and checkpoints that skip cycles. The worker writes only to the original archive. Tables use row-level security and the derived tables and views are read-only for the worker.

```sql
select source_id, run_id, checkpoint_cycles, last_cycle, recorded_cycles,
       recorded_rewards, missing_cycles, missing_rewards, undefined_sharpe_cycles
from public.dr1_score_coverage
order by source_id, run_id;
```

Both missing counts should be zero. This view sees only data received by Supabase. Compare with the dashboard for unsent local cycles.

### Check progress

Open [Reinforcement learning](http://127.0.0.1:8765/learning) to see the verified score count, pending cycles and latest recovery checkpoint with its verification time. The worker checks for completed trials every five seconds while connected. It uploads missing trials and reads the results and policies back to verify them. It also checks the full archive at startup and daily.

Optimizer checkpoints sync every five minutes and earlier for a new leader, run, state change or final test. A score can be visible before its checkpoint. A replacement machine restores the most recent checkpoint and can replay those recent cycles. Interrupted requests retry after 15 seconds to five minutes. Local SQLite holds completed cycles across shutdown. If the worker reports an error, check the key, project, database quota and table permissions before restarting.

Run `python learning_audit.py --checkpointed` to compare each normalized score and fold reward through the latest cloud checkpoint with SQLite. Its pending count includes any newer local cycles, even if their scores have already uploaded. Run `python learning_audit.py` to check the full local history. Both commands are read-only and use the saved Windows profile when present. The checker accepts the API's 15-significant-digit rendering of floating-point values. The raw archive comparison uses the original JSON values.

### Control sync separately from training

From the project directory in PowerShell, use the following commands with your Python 3.12 interpreter.

```powershell
python learning_sync.py --status
python learning_sync.py --stop
python learning_startup.py
```

The first command reads the last local receipt. The second stops only the sync worker after any active request. The last command starts the configured launcher. If training is already running it skips restoration. For a manual one-time upload use `python learning_sync.py --once --backup-inputs`. Running `learning_sync.py` alone only mirrors results, without recovery or prepared inputs.

The worker uses `.learning/mirror-id.txt` to identify the local experiment archive. Preserve that file with `experiments.sqlite3` to avoid duplicating data. Keep a single writer for each archive. Local sync receipts in `.learning/sync-status.json` contain only timestamps, status and cycle counts. A missing or stale receipt does not affect training.

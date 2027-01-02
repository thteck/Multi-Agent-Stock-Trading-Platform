# Training DR1 for higher Sharpe

The learning page compares DR1 and fixed rules with REINFORCE, proximal policy optimisation (PPO), Bayesian optimisation, hierarchical PPO and a voting ensemble. The default milestone is an annualised **validation Sharpe of at least 0.52 after simulated costs**. Training continues past that milestone. Historical performance cannot guarantee a future return.

## Run locally

Use Python 3.12 from the project directory. The trainer uses the standard library. If the Windows pyenv shim has no selected version, set `$env:PYENV_VERSION = "3.12.10"` in the current PowerShell session if that version is installed, or use the full path to python.exe.

```powershell
python learning.py status
python dashboard.py
```

Open [Backtesting → Reinforcement learning](http://127.0.0.1:8765/learning). The page refreshes every five seconds. You can close the browser tab. Keep the dashboard process running if you started training from the page.

1. **Start** trains a prepared run. On an empty, archived or completed page it prepares a new full-market experiment and trains it automatically. It reuses matching cached US prices for an untested full-market run. Otherwise it requests about ten years through yesterday. Check the source shown on the page before starting. Preparation progress appears above the results.
2. **Pause** lets the current cycle finish. Once the checkpoint is saved the same button becomes **Resume**. Closing the dashboard process during an update leaves the last complete cycle available.
3. **Test** is available on a paused, stopped or completed run with at least one training cycle and an eligible validation improvement. Review the selected result first. Confirming opens the reserved dates and permanently freezes that run. Cancelling leaves them closed. A winner can change the default for historical Backtesting only.

The optional command-line examples below cover custom dates, data sources and budgets.

### Upgrade an archived experiment

An **Archived** banner means the stored training version differs. That experiment stays read-only. Use **Start** to create a new run, or use the following PowerShell commands with a matching local price cache.

```powershell
$env:PYENV_VERSION = "3.12.10"
python learning.py prepare --market --offline --start 2021-12-15 --end 2026-12-14 --mode search
python learning.py train
```

Preparation creates a new run ID and rebuilds the signals and indicators. It preserves older trials. The cached date range must match the original price download exactly. Use a fresh independent period if those dates have already been tested. Code fingerprints for new experiments normalise line endings, so a Windows checkout alone does not invalidate a matching run.

**Pause** and **Stop** both let the current cycle finish and save. Wait for the worker to release its lock before resuming. Both choices persist across Windows sign-ins. Leave training running when you shut down if you want it to resume automatically.

## Windows sign-in and recovery

The installed **DR1 Learning** shortcut in the current user's Windows Startup folder runs `learning_startup.py` at sign-in. It compares the local archive with Supabase before starting training. A newer local checkpoint stays in place. When Supabase is ahead, the launcher verifies the prepared inputs, downloads missing trial records and restores the optimizer and best policy together. A conflict stops recovery instead of overwriting the archive. Only a previously running, compatible experiment below its cycle limit resumes. A completed or tested experiment stays frozen.

Training stops while the computer is off. A cycle interrupted before its local commit can run again. The launcher waits and retries if the network is unavailable. Keep the project folder available offline on this PC and keep the Python installation in place. Once started, training can continue through network outages. The launcher starts the dashboard on port 8765 and the sync worker separately from the trainer. Open the dashboard to check progress. Startup events are logged to `.learning/startup.log`.

To disable automatic launch, open `shell:startup` in Windows and move the DR1 Learning shortcut out of the folder. This does not stop an existing session. To launch manually, run that shortcut or use `python learning_startup.py`. The launcher runs the sync loop until stopped.

### Replacement PC or rotated Supabase key

1. Stop the previous machine's trainer and sync worker after verifying there are no pending cycles. Use only one machine per archive. If the previous machine is unavailable, recovery is limited to the last cloud checkpoint.
2. Install Python 3.12 and use the same project code. The trainer checks the implementation hash. Keep the original `.learning/mirror-id.txt` if possible. On a fresh machine with an empty workspace, configuration can identify a single cloud archive automatically.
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

Use `--mode daily`, `weekly`, `combined` or `confirmed` to restrict the experiment to one entry rule. In search mode the benchmark is combined DR1 at $1,000 risk and a 2R target. All candidates and benchmarks use the same execution assumptions and dates. For local histories, optional `volume` and `sector` fields must describe the stock on that date. Missing volume or sector remains marked unknown.

| Preparation option | Default | Effect |
| --- | --- | --- |
| `--seeds 42 43 44` | 42, 43, 44 | Independent training streams. Use `--seeds 42` for one or `--seed 42` for three consecutive seeds. |
| `--folds 4` | 4 | Two to six expanding training windows |
| `--max-positions 5` | 5 | Maximum number of simultaneous pending and open symbols |
| `--max-open-risk 0.03` | 3% | Cap on planned stop risk relative to equity at admission |
| `--slippage-bps 2` | 2 | Extra cost in basis points on each executed side |
| `--cost-bps 5` | 5 | Base friction on each executed side |
| `--updates 100` | 100 | Training updates per optimizer, trainable rule and seed, repeated independently in each fold |
| `--validate-every 5` | 5 | Validate only the last policy in each batch of training updates |
| `--limit` | Calculated | Override the total validation cycles across all rules, methods and seeds. Zero runs continuously |
| `--min-price 5` | $5 | Minimum closing price |
| `--min-dollar-volume 1000000` | $1 million | Minimum average daily dollar volume over the preceding 20 sessions |
| `--max-spread-bps 100` | 100 | Maximum quoted or estimated spread, zero disables the filter |
| `--event-buffer 1` | 1 day | Skip setups with known earnings or events today or within this many calendar days. Use −1 to disable |
| `--context path` | Optional | Dated market, company and event information |

The default budget takes 20 validation rounds. Each round scores five methods for each trainable rule and seed. With three trainable rules and three seeds, this gives 900 validation cycles and 3,600 optimizer updates repeated in each of the four training windows. The ensemble has no separate optimizer. A partial last batch stops exactly at the requested update count. A short explicit cycle limit can interrupt the rotation before every method has run.

`--enhanced` uses the earlier four-method rotation, one update per cycle and a default limit of 240. It omits the new screens, extra inputs, hierarchical policy and additional reward terms.

`--classic` runs the original two-window REINFORCE and Bayesian search with one seed, two risk sizes, the original reward, cash-only funding and bracket-price gap exits. Enhanced-only options cannot be combined with this flag. Only classic mode accepts `--benchmark`, which explicitly includes reserved dates in a gross full-period aggregate.

### Command-line controls

```powershell
python learning.py train
python learning.py pause
python learning.py resume
python learning.py stop
python learning.py train --limit 200
python learning.py train --limit 0
```

Train and resume run in the foreground. Pause from the dashboard or use a second terminal to pause or stop. The limit is the total number of cycles including earlier cycles. Zero enables continuous training. The worker waits one second between cycles by default. Use `--delay` at preparation to change that interval. Continuous training requires at least a one-second wait. The dashboard shows cumulative compute time excluding those waits.

### Historical context

Online full-market preparation attempts to cache daily SPY, QQQ and VIX closes separately from tradable stocks. Offline preparations reuse matching cached observations. Local stock histories take market context only from the supplied file. The dashboard shows development-period coverage once per symbol and setup date. Missing observations remain unknown and do not trigger screens. Without a same-day quoted spread the trainer uses a Roll estimate from recent price changes where the covariance permits it. An estimate can be noisy.

Use `--context prices.csv` or a SQLite database with a `market_context` table. For example, the following rows specify information available by each close.

```csv
date,symbol,close,sector,shares_outstanding,spread_bps,earnings_date,event_date
2025-03-03,SPY,580,,,,,
2025-03-03,QQQ,500,,,,,
2025-03-03,^VIX,20,,,,,
2025-03-03,ABC,,Technology,10000000,8,2025-03-06,
2025-03-04,ABC,,,,,2025-03-07,
2025-03-04,*,,,,,,2025-03-10
```

Use the date when a fact became known. Sector, shares outstanding and schedules carry forward until revised. Enter `cancelled` to clear an event or earnings schedule. The symbol `*` denotes a market-wide event. Benchmark closes and spreads are dated observations. Keep the frozen `.learning/context-<id>.zlib` file with the archive when moving PCs. The separate context file is outside the Supabase backup. Backtesting verifies its checksum before using the model.

## What changes during learning

The enhanced full search starts with 60 fixed comparisons. Each rule can skip a setup through a learned policy or use one of 15 size and target combinations.

| Setting | Values |
| --- | --- |
| Entry | Daily, weekly, either signal, daily with weekly confirmation |
| Planned reward per unit of risk | 1R, 1.5R, 2R, 2.5R, 3R |
| Risk per filled position before costs | $250, $500 or $1,000 |
| Starting cash | $100,000 per window |
| Total simulated friction | 7 basis points per executed side by default |

**Setup ranking.** After the price, liquidity, spread and event screens, the trainer ranks same-day opportunities before reserving portfolio slots. It combines the historical setup score, close location, estimated round-trip costs relative to risk and, where available, the hierarchical policy's propensity to enter. Ticker order breaks ties. The setup score groups independent $250, 2R reference trades by frame, pattern and entry type. It shrinks mean net R toward zero with 20 neutral observations. Training sees only outcomes settled before the decision day. The table freezes at each training boundary for validation, testing and later backtests. The DR1 comparison also uses these screens and setup scores.

**Portfolio constraints.** Orders reserve a slot and their planned risk at the close. The simulator checks the position count and planned risk again before a fill, using the previous close's equity. It skips entries it cannot fund in full. Fractional shares are allowed. Same-day sales cannot fund new entries. The target is recalculated at the fill. Open trades are marked to the last close without a future exit fee.

A stop crossed overnight settles at the opening price. A target crossed overnight settles at its limit. Slippage is an additional proportional charge on the executed value. This approximation omits intraday liquidity, partial fills, dividends and market impact. A gap can lose more than the planned risk. The cap limits new commitments and does not force liquidation on a drawdown.

**Inputs at the close.** The policy sees the signal frame, entry type, pattern, relative stop distance, close location, cash and drawdown. Additional inputs include the following.

- ATR divided by price and RSI use simple 14-session averages. The slope measures the five-session change in the 20-session moving average. Relative volume compares the current session with the preceding 20.
- The benchmark is an equal-weight proxy over accepted stocks with 20 prior sessions. Each 20-session return is clipped to ±100% for the average. Breadth measures the advancing share. A bull market needs at least +2% and 55% breadth. A bear market needs at most −2% and 45% breadth. Remaining markets are sideways. Fewer than two qualifying stocks give an unknown regime. Relative strength subtracts the benchmark from stock momentum.
- Portfolio inputs measure positions, open and pending risk, available risk, consecutive losses, the share of holdings in the proposed sector and average correlation with open positions. Correlations use up to 20 trailing returns with at least five overlapping dates. Availability flags distinguish missing volume, sector and correlation. The public price feed lacks dated sectors. Single-stock replays have neutral market inputs.

- Research inputs include the full stop fraction even above 10%, ADX, MACD, 50- and 200-session moving averages, gap frequency, volatility percentile, support and resistance, breakout quality, liquidity, turnover, sector strength, SPY and QQQ trends, VIX and scheduled events. Availability indicators distinguish missing observations.

**Training methods.** Each trainable rule and seed gets five consecutive validation cycles per round. Each fold has independent random streams and optimizer state. Rules with fewer screened setups than the minimum trade count in the first training window remain in the fixed comparison only.

1. **REINFORCE** uses a linear softmax policy, four portfolio episodes, a leave-one-out baseline and Adam updates.
2. **PPO** trains a linear actor and critic from four sampled episodes. Credit begins on the session after a setup. Returns are discounted by 0.995 per session. Three shuffled epochs use batches of up to 256 decisions and a clipped probability ratio with a 0.2 margin.
3. **Bayesian optimisation** searches for stop-distance bounds, minimum close location, size and target. A Gaussian process proposes settings using an upper confidence bound.
4. **Hierarchical PPO** learns separate decisions for entering, sizing, choosing a target and managing an open position. It begins with a binary entry decision. Below 52% entry propensity only $250 is available. From 52% to below 65% it can risk up to $500. Above that it can choose all sizes. Propensity measures the policy's preference, not a forecast of profit. A regime receives separate coefficients after at least 12 decision dates in training. Sparse regimes use the pooled model. A training-only search adapts learning rate, discount and exploration across four presets. Closed trades supply individual after-cost feedback alongside portfolio returns.
5. **Ensemble** votes on the latest four models from that exact rule, seed and training window. A strict majority must favour entry. The lower median of each positive size and target vote determines the bracket. The hierarchical member supplies the ranking and exit policy.

The hierarchical and ensemble policies can hold, sell at the next open, raise a stop to the entry price or trail one original risk distance behind the close. Stops can only rise and take effect from the next session. The original risk distance still determines share quantity and realised R. A break-even stop can lose money after costs or an overnight gap.

RL and PPO decay their learning rates and encourage exploration with an entropy bonus. Four updates without training reward improvement flag stagnation. At the next update and every four stale updates thereafter, the actor is softened, its Adam moments reset and exploration boosted. Random perturbations apply only to actors without a positive training score. Only training scores drive adaptation. Validation always evaluates deterministic decisions.

### Training reward

The starting score is annualised net Sharpe with sample standard deviation, 252 sessions per year and a zero risk-free rate. Cash days count. Undefined Sharpe scores −5. Research training applies a progressive penalty for insufficient trades while selection still requires the full minimum. The score has a floor of −5.

- Let `d` be peak drawdown divided by the configured limit. The peak penalty is `0.35 × min(d, 1)² + 2 × max(d − 1, 0)`.
- Each day contributes to the average cost of staying below peak equity and using the risk budget. The charge is 0.5 times mean daily drawdown relative to the limit plus 0.15 times mean squared open risk utilisation. Recovery ends the underwater charge.
- Total traded value divided by starting cash costs 0.0005 per unit. The consistency penalty is 0.15 times the sample standard deviation of four consecutive blocks' contributions to training Sharpe.

Research training also rewards net R per closed trade, Sortino, benchmark-relative returns and return on capital used. It penalises long losing streaks, time below peak equity and inconsistent performance across regimes. Excess return uses matched daily SPY returns where available, otherwise the equal-weight stock universe when at least two observations exist. PPO distributes the score over the daily path and applies the remaining adjustment at the end. The reported validation Sharpe uses net equity returns without reward penalties.

## How to read the results

**DR1 before training** summarises the first training window. **Latest validation** uses only the frozen walk-forward decisions. Compare costs, winners, losers and breakdowns by pattern, frame, entry, sector, regime and exit. Missed opportunities use independent $250, 2R brackets within each window. These hypothetical trades ignore competition for shared capital. Feature sensitivity counts changes in sampled decisions when one input is replaced with a different observation from the same window. It measures policy dependence and does not establish causality.

Each chronological window starts flat. Earlier candles supply context. Open trades and pending orders never cross into the next window. The default split uses the union of trading dates.

| Window | Training history | Evaluation |
| --- | --- | --- |
| First | First 40% | 40–50% |
| Second | First 50% | 50–60% |
| Third | First 60% | 60–70% |
| Fourth | First 70% | 70–80% |
| Reserved final test | Frozen selected policy from the latest window | Last 20% |

Two or three windows use 10% each. Five or six divide the 40–80% period evenly. The dashboard chains validation returns and shows training Sharpe from the latest training window. Compare per-window results because the pooled score combines different frozen policies.

Each training period and pooled validation need at least ten closed trades, positive net return and maximum drawdown at or below 15% by default. Each validation window needs a closed trade and must meet the drawdown cap. At least half of the windows must be profitable, including the latest. Adjust the thresholds at preparation with `--min-trades` and `--max-drawdown`. The `--target` milestone only changes reporting.

A qualifying challenger must strictly beat the retained validation Sharpe. Fixed rules can win. Seed results are separate candidates, so compare median performance across seeds before treating one high score as repeatable. The dashboard shows the latest 100 trials alongside run-wide eligibility and rejection counts. A trial may fail several checks. The regime table groups returns by the previous close. Decision examples show model score differences, thresholds or votes and can include unfilled orders.

Repeated selection on the same data can overfit. The exploratory [Deflated Sharpe Ratio](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2460551) uses validation return skewness and kurtosis, the variance across defined trial Sharpes and an independent-trial approximation. Related candidates are correlated, so this is only a sensitivity check. Today's listings can omit delisted stocks, and full-series feed validation can exclude stocks with missing history. Real fills can differ. Dividends are excluded.

### Final evaluation

After at least one cycle and an eligible validation improvement over DR1, pause the worker or wait for completion. Select **Test** and confirm when you are ready to freeze the experiment. The equivalent CLI action is `python learning.py test`. The test evaluates the selected policy from the latest training window against the run's DR1 baseline and any compatible Backtesting winner. All use the same reserved dates, stocks, starting balance, observations and costs. A mismatch in execution modes prevents promotion.

The selected model becomes the **Backtesting** default automatically when its net test Sharpe strictly beats every comparison, its net return is positive, its closed trade count reaches `--min-trades` and its drawdown is within `--max-drawdown`. A tie, undefined Sharpe or missing entry rule leaves the current default in place. Search mode includes all four rules. The validation milestone of 0.52 alone never changes Backtesting.

The learning page shows the decision and the active model. Open [Backtesting](http://127.0.0.1:8765/backtest) to replay the saved policy, portfolio constraints and costs. A new experiment keeps the last compatible winner until another test replaces it. The four original DR1 options remain available for fee-free replays. The scanner and broker workflows are unchanged.

The final test is a one-time comparison. Reusing those dates in a new experiment no longer constitutes an independent test. The dashboard can download fresh histories, so later replays can differ from a frozen test if listings or prices change.

### Local records

The ignored `.learning/` folder contains the price and signal caches, a process lock and `experiments.sqlite3`. Its runs table holds settings, the selected policy and optimizer checkpoints. Inputs stores the accepted and excluded symbols with reasons and separate compressed development and test data. Trials stores cycle summaries and policy snapshots. Each cycle commits atomically. A changed training implementation requires a newly prepared experiment. Running continuously adds trial rows over time. Keep this database on one machine while the worker runs.

The trainer repeatedly replays the prepared dataset. It does not download new prices mid-run, publish a scanner policy, access a brokerage account or submit trades.

## Optional Supabase sync

SQLite commits each completed cycle locally. The sign-in worker copies trial metrics, policy parameters, run settings and optimizer checkpoints to `public.dr1_training`. For each positive run ID it also stores one immutable backup under the corresponding negative run ID. This contains the symbol manifest and the compressed replay inputs, including the reserved test window, with SHA-256 checksums. Backing up the reserved window never scores it. The original price cache, source code, broker records and credentials are excluded. Retain a copy of the project code separately.

For a new project or a project with only the original archive, run [the migration](supabase.sql) as the database owner in the Supabase SQL Editor. It backfills existing records and installs a trigger for new uploads in one transaction. Repeating the script checks coverage and fills missing rows. [The SQL smoke test](../tests/supabase_test.sql) exercises retries, legacy rules, missing scores and immutable history using synthetic records that roll back. Keep the secret key private. The worker never passes it to the dashboard. Do not put credentials in source control, chat, a command argument or a shared folder.

### Find a cycle in Supabase

In **Table Editor**, open **dr1_trial_trace**, filter by `source_id` and `run_id`, then sort `cycle` descending. Each positive cycle has its own row, including ineligible candidates. Each training window has a separate reward. The raw trial JSON also records seed, eligibility reasons, decision examples, regimes and optimizer diagnostics. A missing Sharpe is stored as SQL NULL even when the trainer assigned a numeric penalty. The historical best and final test are separate from each candidate's own score.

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

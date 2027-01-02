# Multi-Agent Stock Trading Platform

Start with the [DR1 system map and function index](docs/system-architecture.html) or its [one-page PDF](output/pdf/dr1-agents-and-services.pdf). The map separates the trading agents from the AI reviewers and shows what Langfuse and Supabase receive. Open the HTML file locally to search for a function by name, file or purpose.

For a step-by-step account of a signal, see the [architecture guide](docs/architecture.md). The [local explorer](docs/architecture-map.html) lets you trace connections in **Detailed map**. The original overview is also available as an [SVG](docs/architecture.svg) or [A4 PDF](output/pdf/dr1-architecture.pdf).

**`python monitor.py` can submit and cancel paper orders by default.** Shadow mode blocks order changes but can still publish watchlists. See [runtime and permissions](docs/architecture.md#runtime-and-authority) before starting a monitor.

## Reinforcement learning

Open [Reinforcement learning](http://127.0.0.1:8765/learning) under Backtesting. **Start** trains the prepared experiment or prepares a new one automatically. **Pause** finishes the current validation cycle and saves a checkpoint. **Resume** continues from that checkpoint. **Test** becomes available after pausing or completing training when an eligible candidate beats DR1 on validation.

An **Archived** label means the saved model belongs to a different trainer version. Start preserves existing records and reuses a matching full-market price cache for untested runs when available. Otherwise it requests about ten years of history. The [training guide](docs/learning.md) describes the five methods, setup filters, optional historical context and default budget of 100 updates per optimizer, entry rule and seed.

By default, preparation checks **all supported US listings**. Training, validation and the final test share the same set of stocks with usable history. The last 20% of trading sessions are reserved for testing.

Confirming **Test** opens the reserved period once and freezes the experiment. The selected policy becomes the **Backtesting** default if it beats DR1 and any compatible previous winner on net test Sharpe, earns a positive return and meets the configured trade count and drawdown limits. See [Training and interpreting the results](docs/learning.md#final-evaluation). This changes only historical simulations. The scanner and broker execution continue using their original strategies.

## Backtesting

Run `python dashboard.py` and open [Backtesting](http://127.0.0.1:8765/backtest). The page opens with a fictional example. Choose a **Backtesting model** and inclusive dates, then select **Run backtest**. The default model is the latest compatible final-test winner, or DR1 **Either signal** until one qualifies. All four original DR1 rules remain selectable. The default **All supported US listings** checks every ticker in the scanner’s US listing directories except ETFs, test issues and unsupported ticker formats. You can also select the DR1 watchlist, either or both Market signals lists, or one US stock.

The dates default to **10 calendar years through yesterday (UTC)**. You can edit either date. Newer listings may have shorter histories. For a faster run, choose one ticker or a shorter period.

The full scan uses today’s listing directories, so it may miss delisted stocks. It ignores current watchlist signals, quotes, share prices and market caps. Yahoo Finance supplies historical daily candles for each ticker. The progress bar tracks all stocks checked. The portfolio heading shows how many had usable history.

### Position sizing

The original DR1 rules fix **1R at $1,000**, or 1% of the $100,000 starting balance. Wins and losses change the account balance but leave the next trade’s risk unchanged. At the actual fill, the simulator divides $1,000 by the distance from entry to stop. The target sits twice that distance above the fill.

For a $70 fill and a $60 stop, the risk is $10 per share. The backtest buys 100 shares for $7,000. A stop at $60 loses $1,000 (−1R). A target at $90 earns $2,000 (+2R).

Tested models use the saved entry rule, portfolio constraints, risk sizes, profit targets and costs. Enhanced models reserve risk and slots for pending orders, use the opening price for stops crossed overnight and charge simulated slippage on both executed sides. The portfolio recomputes market context for the selected universe. Single-stock tests use neutral market inputs. Both individual and portfolio backtests allow fractional shares. If cash cannot cover the full position and costs, the simulator skips the entry. Realised R counts only closed trades and measures the price move before costs.

**Market Signals** uses the same $1,000 risk budget at the planned entry. Its Risk Agent shows the fractional model size and rounds down to whole shares for [Alpaca paper brackets](docs/alpaca.md#automatic-paper-execution). For a $103.33 entry and a $100 stop, the model gives 300.3003 shares. The 300-share order risks $999 at the stop and targets $1,998 at $109.99. The selector defers an order if it cannot fund all 300 shares. Broker fills can differ from the planned prices.

### How the replay works

1. Each stock starts flat. Earlier candles supply setup history only. DR1 checks daily candlesticks in order and uses a weekly candle only after that week closes.
2. A qualifying pattern queues a breakout or pullback order. A trade counts when a later session fills it under the [DR1 entry rules](docs/agents.md#daily-dr1-rules). Each ticker can have one pending order or open position at a time.
3. From the fill onward, the simulator checks each daily candle for a stop loss or take profit. Original DR1 and classic models assume exits at the stop or target even when the market opens beyond it. The trade history flags these gaps. If both exits are touched and their order is unknown, the stop takes priority. After an exit the ticker can qualify again through the inclusive end date.
4. An unfilled order remains pending unless cancelled. An open position stays open at the last available close and contributes to ROI. No later prices resolve either outcome.

**Results by stock** shows only tickers with at least one filled trade in their individual $100,000 backtest, including trades still open at the end. Select a ticker to inspect the patterns and prices. The **portfolio** replays the same signals across one shared $100,000 balance. Earlier signals take priority, with ties resolved by ticker. Sale proceeds become available the next session.

The annualized Sharpe ratio divides the mean daily equity return by its sample standard deviation and multiplies by √252, with a 0% risk-free rate. Original DR1 backtests exclude fees and slippage. Tested models include the run's configured cost per side. All exclude dividends. [Sharpe ratio methodology](https://web.stanford.edu/~wfsharpe/art/sr/sr.htm)

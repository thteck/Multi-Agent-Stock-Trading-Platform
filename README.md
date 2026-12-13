# Multi-Agent Stock Trading Platform

## Backtesting

Run `python dashboard.py` and open [Backtesting](http://127.0.0.1:8765/backtest). The page opens with a fictional example. Choose a DR1 entry rule and inclusive dates, then select **Run backtest**. The default **All supported US listings** checks every ticker in the scanner’s US listing directories except ETFs, test issues and unsupported ticker formats. You can also select the DR1 watchlist, either or both Market signals lists, or one US stock.

The full scan uses today’s listing directories, so it may miss delisted stocks. It ignores current watchlist signals, quotes, share prices and market caps. Yahoo Finance supplies historical daily candles for each ticker. The progress bar tracks all stocks checked. The portfolio heading shows how many had usable history.

### How the replay works

1. Each stock starts flat. Earlier candles supply setup history only. DR1 checks daily candlesticks in order and uses a weekly candle only after that week closes.
2. A qualifying pattern queues a breakout or pullback order. A trade counts when a later session fills it under the [DR1 entry rules](docs/agents.md#daily-dr1-rules). Each ticker can have one pending order or open position at a time.
3. From the fill onward, the simulator checks each daily candle for a stop loss or take profit. A gap through an exit fills at the open. If both exits are touched and their order is unknown, the stop takes priority. After an exit the ticker can qualify again through the inclusive end date.
4. An unfilled order remains pending unless cancelled. An open position stays open at the last available close and contributes to ROI. No later prices resolve either outcome.

**Results by stock** shows only tickers with at least one filled trade in their individual $100,000 backtest, including trades still open at the end. Select a ticker to inspect the patterns and prices. The **portfolio** replays the same signals across one shared $100,000 balance. Earlier signals take priority, with ties resolved by ticker. Available cash can limit or prevent fills. Sale proceeds become available the next session.

The annualized Sharpe ratio divides the mean daily equity return by its sample standard deviation and multiplies by √252, with a 0% risk-free rate. Fees, slippage and dividends are excluded. [Sharpe ratio methodology](https://web.stanford.edu/~wfsharpe/art/sr/sr.htm)

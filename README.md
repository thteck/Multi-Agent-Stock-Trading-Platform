# Multi-Agent Stock Trading Platform

## Backtesting

Run `python dashboard.py` and open [Backtesting](http://127.0.0.1:8765/backtest). The page opens with a fictional example. Choose a DR1 entry rule and inclusive dates, then select **Run backtest** to test every stock in the saved Alpaca DR1 watchlist. You can also choose Market signals (the combined Daily and Weekly lists), either list separately, or a single US stock. Runs use Yahoo Finance daily prices and hold membership fixed for the entire period.

The portfolio shares $100,000 across all stocks. Earlier signals take priority, with ties resolved by ticker. Sale proceeds become available the next session. **Results by stock** also tests each ticker with its own $100,000 for comparison. Select a ticker to inspect its trades. Stocks without usable history are listed as excluded.

Each run uses the strategy review's paper fills, stops, targets and whole-share sizing. Earlier candles supply setup history. ROI includes open positions at the final close. The annualized Sharpe ratio divides the mean daily equity return by its sample standard deviation and multiplies by √252, with a 0% risk-free rate. Fees, slippage and dividends are excluded. [Sharpe ratio methodology](https://web.stanford.edu/~wfsharpe/art/sr/sr.htm)

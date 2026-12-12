# Multi-Agent Stock Trading Platform

## Backtesting

Run `python dashboard.py` and open [Backtesting](http://127.0.0.1:8765/backtest). Choose a US stock ticker, a DR1 entry rule and an inclusive date range. The page opens with a fictional example. Stock runs use historical daily prices from Yahoo Finance.

Each single-stock run starts with $100,000 and uses the strategy review's paper fills, stops, targets and whole-share sizing. Earlier candles supply setup history. ROI includes open positions at the final close. The annualized Sharpe ratio divides the mean daily equity return by its sample standard deviation and multiplies by √252, with a 0% risk-free rate. Fees, slippage and dividends are excluded. [Sharpe ratio methodology](https://web.stanford.edu/~wfsharpe/art/sr/sr.htm)

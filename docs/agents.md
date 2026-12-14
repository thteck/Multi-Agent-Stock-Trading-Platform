# Agent behaviour and boundaries

| Role | Observation and decision | Action and memory |
|---|---|---|
| Daily Analyst | Check completed daily candles against DR1. | Keep the confirmation evidence and entry, stop and target together on the local daily watchlist. |
| Weekly Analyst | Aggregate completed weeks and run the same DR1 rules. | Maintain separate weekly plans, including when a ticker already has a daily plan. |
| Paper simulator | Wait for the specified breakout or pullback on subsequent sessions. Size from the actual fill at 1% of equity, capped by available cash. | Record fills, cancellations, protective and profitable exits, including same-session exits. |
| Trade Selector | Check the latest eligible session, fresh quotes, liquidity and price conditions. Rank plans across both lists and request a size from the Risk Agent. | Submit the approved whole-share bracket in paper mode. Reserve hypothetical orders for the current pass in shadow mode. |
| Risk Agent | `trade_capacity()` counts available slots across distinct symbols and applies the remaining pass allowance. `size_position()` divides the fixed $1,000 budget by the planned entry minus the stop, then rounds down for paper orders. | Return model shares, whole shares, purchase value, planned loss and profit, and slots before and after the buy. Require cash and buying power for the full order after reservations. A blocked plan receives zero executable shares and a reason. |
| Analysis agent | Choose exposure or performance from the UI intent or an optional local classifier. | Read the ledger and calculate a bounded report. Empty history produces a no-trades message. |

The trade selector uses deterministic rules without language-model calls. Optional paid OpenAI reviews explain the separate strategy replay and have no execution authority. The replay interface also supports a local model that routes requests to a performance or exposure report. Its five-second timeout, invalid response or unavailability selects the default performance report.

Communication for strategy replay is synchronous. A list of time/price dictionaries becomes annotated rows and signal evidence, then a portfolio dictionary, then a textual report with its underlying ledger. Symbol and candle time link each simulated order to its fills. SQLite retains local replay plans and observed prices. Explicit simulation requests reconstruct pending orders, holdings and closed trades across symbols. The main account pages instead retrieve Alpaca balances, positions, orders and execution history directly; they do not use the replay ledger or its performance reports. No conversational memory or recursive planning is required for the two replay intents.

## Market strategy timeframe

The Daily Analyst checks completed daily bars from the next UTC day. The Weekly Analyst uses up to 52 completed weekly candles from Saturday UTC, each dated at its final trading session. The same five-bar base and confirmation window are measured in sessions or weeks respectively. The broker calendar determines the latest eligible confirmation on each timeframe.

A fresh quote strictly more than 2% above entry removes that timeframe’s plan. A lower price or exactly 2% above entry never triggers this rule. Among eligible plans, the selector prefers the smallest absolute gap as a percentage of entry, breaking ties by earliest availability, ticker and timeframe. Agreement between the two analysts adds no priority. See [broker safeguards](alpaca.md#automatic-paper-execution). The following replay rules describe simulated fills.

## Daily DR1 rules

The examples below describe the historical daily research and synthetic walkthrough. The [Backtesting dashboard](../README.md#position-sizing) uses the same entry rules with a fixed dollar risk per trade, fractional shares and exits at the stop or target even on gaps.

| Decision | Implementation | Course reference |
|---|---|---|
| Swing low (LP) | The pivot wick must have a strictly higher low on each side. Candle colour is irrelevant. Freeze the median high–low range of these three bars. The left neighbour must close at least half this range (minimum one cent) above the pivot. A later bar must close at least this far above the pivot and trade entirely above the retest zone. | Level 1, *Big Players Demand Supply Manipulation*, pp. 2–4, 14. The depth and rebound thresholds are project defaults. |
| Held retest | After that first rebound, a later low must fall between LP and LP plus 10% of the frozen range, inclusive. Record the lowest such touch before the sweep. The retest bar may close at LP and the next bar may sweep it. No second rebound is required. The original wick remains LP. The first strictly lower low consumes the pivot even if it never qualified. | Project rule for daily and weekly signals. Prices use the cent grid. |
| Setup-low close | Find the lowest price from the first sweep through the proposed confirmation. A candle at that price must close strictly below the LP on the paper tick grid. A deeper wick replaces the previous low. If several candles share the lowest price, record the first one there that closes below the LP. | Project rule for validating the setup low. |
| Sideways base | At least five completed bars from the LP's left neighbour through the session before the sweep. Absolute net close movement must be at most half the sum of the absolute close-to-close moves. This measures how much the base travelled in both directions. | Level 1, *SECRET_1.PDF*, p. 4 specifies sideways action qualitatively. The five-bar minimum and ratio are implementation choices. |
| Majority flush | X is the LP. Y is the highest price after X and before the sweep, including the sweep open if higher. The final decline must start strictly above (X + Y) / 2. Trace back through successive lower/equal highs **and** lows to identify the last uninterrupted decline. The sweep day's high has unknown intrabar timing. | Level 1, *SECRET_1.PDF*, pp. 4–5. Level 2, *DR1X Stock Scalping Strategy*, p. 3 contains the filled-in diagram. |
| Bullish confirmation | After the qualifying close below the LP, require a bullish formation that closes at or above X on a later session. A Pin has its open and close in the top third, either body colour. Mark Up requires a bullish body at least two-thirds of range. A bullish Ice Cream must close in the top third with a body around half the range, implemented as 40-60%. A Mark Up at least 1.5 times the median range of the preceding five bars is treated as a flush up. | Level 1, *Price Action Manipulation Execution Signals*, pp. 4, 6-7, 12, 14. The body tolerance and range baseline quantify visual rules. |
| Force Strike | A mother contains one to five inside bars. A break below its low and a first close back inside can form a bullish execution pattern across up to three bars. The break and recovery must begin on or after the LP sweep. Price the whole formation using its first open, final close and extreme high and low. A standalone inside bar cannot confirm the setup. | Level 1, *FORCES_1.PDF*, pp. 3–4 |
| Confirmation deadline | Count the first sweep as session 1. The bullish reclaim must confirm on session 2 or 3. Each LP can generate one setup. Where several qualify together, choose the latest sweep and then the latest reclaimed pivot. | Project rule for a more selective shortlist. The DR1 timing field in Level 1, *SECRET_1.PDF*, p. 4 is blank. |
| Entry range and protective stop | Round the midpoint of the full EXE range **up** to a cent for the lower bound. The upper bound is one cent above its high. Place the stop S one cent below the lowest price from the sweep through confirmation. | Level 1, *Sweet Spot Entries and Exits*, pp. 3, 8 |
| Breakout buy and target | At the upper bound E, project T = E + 2 × (E − S). Use that breakout and target if T ≤ Y, the pre-sweep high. | Level 1, *Strategic Risk and Money Management*, p. 9, Find Target. *Creating Your Unique Trading Plan*, p. 2 gives 2R as a rule of thumb. |
| Pullback buy and target | When the breakout projects past Y, calculate E = S + (Y − S) / 3. Round E **down** to a cent and set the planned target to E + 2 × (E − S). Recalculate that target from the actual fill if the entry improves. If E is below the entry range, discard this setup. The first valid EXE fixes the prices even if the setup must be discarded. | Level 1, *Strategic Risk and Money Management*, p. 9 identifies Y as a possible maximum exit for DR1. *PAM_Risk_Money_Management.xlsx*, sheet **PAM Risk Management**, D8 and D20 give the two long calculations. |

The daily swing implementation looks back up to 252 sessions. The course permits a choice of entries, stops and targets. This version uses 2R, the nearby swing-low stop and point Y as the maximum planned exit. It discards a setup if the target was observably reached after the sweep and before order placement. The sweep-day high by itself cannot establish that sequence.

| Observed daily event | Paper execution |
|---|---|
| Confirmation close | Record the plan. The order can first fill the next session. Allow one pending order or position per instrument. |
| Breakout | Fill at the trigger when reached from at or below it. Cancel on an open above the trigger, an open at or below the stop, or a stop touch on a bar that never reaches the trigger. |
| Pullback | Buy at an opening price inside the entry range and at or below the limit, otherwise at the limit on a downward touch. An open below the range cancels this conditional paper order. Cancel if the target is reached before the buy. |
| Open position | The protective stop and target form an OCO bracket. Use the opening price for a gap through either exit. For intraday touches, use the order price. |
| Uncertain event order | If a filled trade can touch both exits, use the stop. For an intraday pullback fill, a high at the target could precede the buy. Only a close at or above target proves a same-bar profit exit in that case. |

The setup snapshot ends on the confirmation bar. A later fill adds candles through that event and a chart marker at the recorded time and price. The ledger records the planned entry, actual fill, stop, target, exit reason and realised R. In the synthetic walkthrough, a $103.75 confirmation produces a $103.33 pullback buy, a $100.00 stop and a $109.99 target. The buy fills the next session and the target fills two sessions after the buy.

## Historical replay check for v2 and v3

These results predate the v4 setup-low close requirement. Both daily strategies used the same published OHLC per symbol. The first 252 bars supplied history. Each account started flat with $100,000 on bar 253, risked 1% of current equity per trade subject to cash, and charged zero fees or slippage. A confirmation counts even if the order later cancels. The AAPL input has 506 daily bars and the GOOG input has 2,148. [AAPL prices](https://github.com/plotly/datasets/blob/master/finance-charts-apple.csv) · [GOOG prices](https://github.com/kernc/backtesting.py/blob/master/backtesting/test/GOOG.csv)

| Symbol and evaluation window | Daily rules | Confirmations | Closed trades | Winners | Realised P&L before costs |
|---|---|---:|---:|---:|---:|
| AAPL, 17 Feb 2016–16 Feb 2017 | v2, breakout only | 7 | 1 | 1 | +$1,996.40 |
| AAPL, same dates | v3, breakout or pullback | 3 | 2 | 0 | −$1,988.52 |
| GOOG, 18 Aug 2005–1 Mar 2013 | v2, breakout only | 42 | 20 | 10 | +$11,014.13 |
| GOOG, same dates | v3, breakout or pullback | 29 | 19 | 10 | +$11,720.16 |

For example, AAPL confirmed on 10 May 2016. The $93.58 breakout and $91.84 stop would project to $97.06, beyond Y at $95.90. The revised plan bought the pullback at $93.19 on 11 May and sold at the $91.84 stop on 12 May. The earlier five-bar prototype at commit `6f2e78c` produced 16 AAPL confirmations, 11 closed trades and five winners in this window.

Regression tests also check the course's worked arithmetic. On p. 9 of *Strategic Risk and Money Management*, the $47.50 entry and $43.64 stop give a $55.22 target at 2R. With the $68.00 stop and $69.33 target, the highest whole-cent buy is $68.44. Replaying each of the 32 revised plans only through its confirmation date reproduced the recorded prices. Replaying each of the 21 closed trades only through its exit date reproduced the full trade. The two historical samples have no independently labeled DR1 entries and exits and show mixed trading outcomes.

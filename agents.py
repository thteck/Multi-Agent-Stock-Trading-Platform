"""Bounded agents exchange candle rows, a paper ledger and evidence references."""
from decimal import Decimal
from paper import replay


def scan(rows):
    """Experimental flush-and-reclaim proxy. Evaluate only completed bars."""
    annotated, signals = [], []
    for i, row in enumerate(rows):
        bar = dict(row, confirmed_stop="")
        if i >= 5:
            support = min(Decimal(p["low"]) for p in rows[i-5:i])
            low, close, opening = (Decimal(row[k]) for k in ("low", "close", "open"))
            if low < support < close and close > opening:
                bar["confirmed_stop"] = str(low)
                signals.append(dict(time=row["time"], support=str(support), stop=str(low),
                                    close=str(close)))
        annotated.append(bar)
    return annotated, signals


def analyse(ledger, question):
    """Allowlisted intents produce reports exclusively from the replay result."""
    if question == "performance":
        count = len(ledger["history"])
        rate = ledger["win_rate_pct"]
        return f"{count} closed trades. Win rate {rate:.1f}% before costs." if count else "No closed trades in this window."
    if question == "exposure":
        return f'{ledger["open_count"]} open positions. Unrealised P&L {ledger["unrealised"]} USD.'
    raise ValueError("Unsupported analysis request")


def run(rows, question, start_at=None):
    annotated, evidence = scan(rows)
    if start_at is not None:
        # Earlier bars supply indicator history only; they cannot open positions.
        annotated = [row for row in annotated if row["time"] >= start_at]
        evidence = [signal for signal in evidence if signal["time"] >= start_at]
    ledger = replay(annotated)
    return dict(strategy="flush-reclaim-v1", signal_evidence=evidence, ledger=ledger,
                explanation=analyse(ledger, question))

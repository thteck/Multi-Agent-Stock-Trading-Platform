"""Bounded agents exchange candle rows, a paper ledger and evidence references."""
from dr1 import STRATEGY, scan
from paper import replay


def analyse(ledger, question):
    """Allowlisted intents produce reports exclusively from the replay result."""
    if question == "performance":
        count = len(ledger["history"])
        rate = ledger["win_rate_pct"]
        if not count:
            return "No closed trades in this window."
        return f"{count} closed {'trade' if count == 1 else 'trades'}. Win rate {rate:.1f}% before costs."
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
    return dict(strategy=STRATEGY, signal_evidence=evidence, ledger=ledger,
                explanation=analyse(ledger, question))

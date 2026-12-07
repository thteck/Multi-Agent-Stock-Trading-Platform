"""Bounded agents exchange candle rows, a paper ledger and evidence references."""
from langfuse_trace import call_tool, observe
from paper import replay
from signal_selection import configured_selection
from weekly import STRATEGY as WEEKLY_STRATEGY


def performance_report(ledger):
    count = len(ledger["history"])
    if not count:
        return "No closed trades in this window."
    return f"{count} closed {'trade' if count == 1 else 'trades'}. Win rate {ledger['win_rate_pct']:.1f}% before costs."


def exposure_report(ledger):
    return f'{ledger["open_count"]} open positions. Unrealised P&L {ledger["unrealised"]} USD.'


REPORT_TOOLS = {"performance": performance_report, "exposure": exposure_report}


@observe("Analysis Agent", "agent")
def analyse(ledger, question):
    """Dispatch a replay intent to one of the analysis agent's read-only tools."""
    if not isinstance(question, str) or question not in REPORT_TOOLS:
        raise ValueError("Unsupported analysis request")
    return call_tool(question + "_report", REPORT_TOOLS[question], ledger)


def run(rows, question, start_at=None, *, symbol=None, selection=None):
    selection = selection or configured_selection()
    weekly = selection.version.startswith(WEEKLY_STRATEGY)
    with observe("Weekly Analyst" if weekly else "Daily Analyst", "agent"):
        annotated, evidence = call_tool("scan_weekly" if weekly else "scan_daily", selection.scan, rows, symbol)
    if start_at is not None:
        # Earlier bars supply indicator history only; they cannot open positions.
        annotated = [row for row in annotated if row["time"] >= start_at]
        evidence = [signal for signal in evidence if signal["time"] >= start_at]
    with observe("Paper Simulator", "agent"):
        ledger = call_tool("replay", replay, annotated)
    return dict(strategy=selection.version, signal_status=selection.status, signal_evidence=evidence, ledger=ledger,
                explanation=analyse(ledger, question))

# DR1 paper portfolio assessment prototype

## Market-wide opportunity scanner

Run `python monitor.py` and `python dashboard.py` in separate terminals, then open http://127.0.0.1:8765/. No ticker is required. The worker refreshes the Nasdaq-listed and other exchange-listed directories daily, excludes test issues and ETFs, and rotates through supported symbol formats. Only USD equity feeds are evaluated. Each symbol's latest six consecutive completed minute bars are tested for a flush and reclaim. The dashboard orders matches by recency and distinguishes historical signals, feed failures, missing bars and unscanned listings. The public feed is sequential: even before network latency a full pass takes at least one second per listing. Opportunities between checks can be missed. Single-stock portfolio replay remains available separately.

Run from the repository root with Python 3.11 or newer. The core uses the standard library.

1. Start `python dashboard.py` and open http://127.0.0.1:8765. The synthetic walkthrough works offline.
2. In another terminal run `python monitor.py --symbol AAPL` for the live view. Keep both processes running. Start the monitor from the repository root so both processes use the same database.
3. Choose **AAPL**, then **Current exposure** or **Trade performance**. The live dashboard refreshes every minute and shows session equity, positions and closed trades. Old candles are labeled as a historical session replay. Missing minutes block simulation.
4. For optional free-text routing, configure an installed local Ollama model via `DR1_LOCAL_MODEL` before starting the UI. Fixed report buttons work independently.
5. Run `python -m unittest -v`. The original annotated-file entry point remains `python paper.py sample.csv`.

## Assessment evidence

[Presentation](docs/DR1-assessment.pptx) · [Architecture](docs/architecture.md) · [Agent design](docs/agents.md) · [Responsible AI](docs/responsible-ai.md) · [Security register](docs/security.md) · [Delivery pipeline](docs/pipeline.md)

The live view reconstructs a bounded historical portfolio on each request. Its results can change as older candles leave the window. Continuous ingestion is implemented. A durable live order ledger and a course-validated DR1 detector remain development work.

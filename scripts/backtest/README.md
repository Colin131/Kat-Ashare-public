# KAT-Ashare Backtest Bridge

KAT-Ashare may borrow kkquant's A-share backtest engine as an external tool.

Rules:

- kkquant is read-only from this repository.
- Only scripts inside KAT-Ashare may be executed through the bridge.
- Outputs go to `research/backtests/<run_id>/`.
- The bridge sets `KKQUANT_ROOT`, `KKQUANT_DATA_DIR`, `KAT_ASHARE_BACKTEST_OUT`, and prepends kkquant to `PYTHONPATH`.

Commands:

```powershell
python scripts\backtest\kkquant_bridge.py catalog
python scripts\backtest\kkquant_bridge.py run --script research\backtests\examples\my_experiment.py --dry-run
```

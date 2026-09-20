# KAT-Ashare Calibration SPEC

`state/calibration.json` tracks A-share predictions and decision calibration. It is not a portfolio file and it is not a worker queue.

## Scope

- Include only KAT-Ashare A-share decisions and conditional predictions.
- Do not import source KAT US/crypto predictions into active calibration.
- Reflection agent fills realized outcomes after a decision resolves.

## File Shape

```json
{
  "as_of": "2026-07-04 18:37 BJ",
  "schema_version": 1,
  "scope": "KAT-Ashare A-share predictions and calibration only",
  "predictions": [],
  "stats": {
    "closed_n": 0,
    "hit_rate": null,
    "mean_return_pct": null,
    "mean_pnl_cny": null
  }
}
```

## Prediction Entry

Recommended fields:

| field | meaning |
| --- | --- |
| `id` | stable id, for example `600519-2026-08-q2-long` |
| `symbol` | A-share code such as `600519.SH` |
| `decision_type` | `LONG`, `SKIP`, `ARMED`, `WATCH_ONLY`, `BLOCK` |
| `decision_ref` | journal or research path |
| `issued_at` | BJ timestamp |
| `catalyst` | earnings, disclosure, policy, index event, ST risk, corporate action |
| `prob_P` | CIO probability estimate before outcome |
| `size_pct` | intended NAV impact if risk-bearing |
| `reference_price` | CNY price used in decision |
| `invalidation` | mechanical stop or factual invalidation |
| `resolution.status` | `open`, `open_conditional`, `resolved`, `skipped`, `blocked` |

## Resolution Entry

When closed, reflection should add:

| field | meaning |
| --- | --- |
| `resolved_at` | BJ timestamp |
| `exit_price` | CNY price, if applicable |
| `ret_pct` | return from reference/entry |
| `pnl_cny` | realized or shadow P&L |
| `hit` | 1/0 or null for non-trade learning |
| `process_attribution` | what was knowable at decision time |
| `outcome_attribution` | what happened after decision |
| `lesson` | compact durable learning |

## Discipline

- Use structured JSON load/dump; do not edit by string replacement.
- Every risk-bearing decision must also have a `ledger/predictions.csv` row and a decision ticket.
- Calibration is evidence for future CIO behavior, not a retroactive excuse machine.

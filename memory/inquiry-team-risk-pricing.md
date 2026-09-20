# Inquiry Team Risk-pricing Model

Effective 2026-07-08.

KAT-Ashare formally renamed red-team to Inquiry Team / 质询队 on 2026-07-08. Historical `red-team` and `*_redteam.md` names remain audit aliases only. Current workflows, agents, state, and dashboard surfaces should use `inquiry-team` / `Inquiry Team` / `质询队`.

Inquiry Team is not a veto-bearing judge. It is a risk-pricing advisor.

## Rules

- Inquiry Team may not output `BLOCK`, `PASS`, `WATCH_ONLY`, `do not trade`, or any裁判式 verdict.
- Inquiry Team must express objections as quantified risk-premium questions, downside scenarios, evidence gaps, execution frictions, and responsibility statements the CIO must explicitly accept or reject.
- CIO owns 100% of the final decision, including trades made despite inquiry-team concerns, trades not made, opportunity cost, and realized P&L.
- `risk_gate.py` remains the hard coded risk gate and may still return `APPROVED/BLOCKED`; this is different from human inquiry-team opinion.
- Historical `BLOCK_CURRENT`, `red-team blocked`, or `inquiry-team blocked` notes should be reinterpreted as high-intensity risk questions, not automatic current vetoes.

## Required inquiry-team output

- Risk-pricing summary.
- Base / bear / stress / gap-or-limit scenario table.
- Questions CIO must answer.
- Required risk premium, entry discount, win rate, or upside needed to compensate the risk.
- Evidence gaps and falsification triggers.
- Ticket responsibility statements if CIO still trades.

# Execution Isolation

The source KAT project remains live and important. This repository must not:

- write source KAT state, journal, ledger, or worker logs;
- register, unregister, stop, or rename source KAT scheduled tasks;
- reuse source KAT dashboard port `8765`;
- treat source KAT positions, US/crypto calendars, or watchlists as active KAT-Ashare truth.

KAT-Ashare dashboard port is `8766`. Scheduler namespace is `\KAT-Ashare\` or non-admin fallback prefix `KAT_Ashare_codex_`.

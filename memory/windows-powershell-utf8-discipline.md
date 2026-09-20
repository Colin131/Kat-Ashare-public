# Windows PowerShell / UTF-8 Discipline

## RCA

Recent failure modes:

1. Paths under a user profile with an apostrophe broke PowerShell commands when wrapped in single quotes, because the apostrophe terminated the string.
2. A Chinese JSON field was corrupted into `????` after updating `state/news_watchlist.json` through a PowerShell here-string piped into `python -`. The likely root is Windows console/pipeline encoding conversion before Python received the script text.

## Operating Rules

- Use `-LiteralPath` and double quotes for paths containing `Colin's`.
- Do not pipe Python scripts containing Chinese literals through PowerShell into `python -` when the script will write canonical files.
- For manual Chinese text edits, use `apply_patch`.
- For JSON/CSV/TOML structure edits, use parsers, but avoid embedding Chinese long strings in the piped script; patch Chinese field values separately if needed.
- After writing Chinese canonical files, always read back with `Get-Content -Encoding UTF8` and scan for `???` / `????`.

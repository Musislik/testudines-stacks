# Agent Operating Rules

## Build & Verification
- Run `make` (or `pytest` / `kicad-cli`) before finishing; never commit broken builds.
- Read `DEVLOG.md` before starting and append a 5-line entry only for non-trivial bug root causes or architectural decisions.

## Domain Constraints (adjust per project)
- Embedded C: Use `<stdint.h>` fixed-width types, zero dynamic allocation (`malloc`), `volatile` for ISR shared state, and `PRIMASK` save/restore for critical sections.
- Hardware / KiCad: Keep generator scripts deterministic (no random UUIDs) and pass DRC with zero errors.

## Git & Style
- Write all code, comments, docs, and Conventional Commits in ASCII-safe technical English.
- Work exclusively on the checked-out `agent/*` branch; never push directly to `master`, `main`, or `releases`.

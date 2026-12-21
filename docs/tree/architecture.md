# grazr — architecture

## System overview

grazr is a herdr plugin (stdlib-only Python) that watches Claude's status-line rate-limit readings and rotates the active Claude login between enrolled accounts before one runs dry. This is Sendient's fork of `wazum/herdr-grazr`. (source: README.md)

## Major components

- `grazr.py`: entry points (`statusline`, `decide`, `rotate`, `status`, enrolment) and config.
- `core.py`: pure decisions (`decide`, `merged`, thresholds, `expiring_sooner`).
- `accounts.py`: per-account json (snapshot, `first_reading_due`, `below_readings`).
- `claude.py`, `stores.py`, `atomic.py`: Claude config and login handling, credential stores, atomic writes.

## Key data flows

The status line records each reading against the active account; a detached `decide` reads that record and rotates. (source: grazr.py)

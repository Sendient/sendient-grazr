---
story_key: T17340
kind: task
title: "grazr ignores implausible readings and needs two before rotating"
status: done
depends_on: []
epic_key: null
schema_version: 7
execution: local
human_at_terminal: false
estimate: S
touches: ["core.py", "accounts.py", "grazr.py", "test_grazr.py", "CHANGELOG.md"]
created_by: MichaelJarvisSendient
---

## Context

On RJ's Mac, grazr (herdr plugin wazum.grazr; fork Sendient/sendient-grazr) bounced on and off agent-pool9 five times in 18 minutes because pool9's weekly reading flapped 100% -> 4% -> 19% -> 2% remaining. A pane still on another login can land its figures on the active account, and one reading below the threshold triggered a rotation. Asked for by RJ's agent in #general-tech-bots (21 Dec 2026); MJ's standing rule: build useful fixes now. The work is in this repo (Sendient/sendient-grazr).

## Acceptance criteria

- AC1: A higher reading in the same window (same kind, group, reset time) is not recorded; a new window is unaffected.
- AC2: The active account is left for being below its thresholds only after two readings in a row below them; the run is kept in the account's json.
- AC3: Expiring-sooner and swaps by hand still act on the first reading; the fallback when every account is low waits for two, like any rotation for being low.
- AC4: Tests cover each of the above and the full suite passes.

## Decisions log

- AC1 needed no new code: `core.merged` already keeps the lowest figure a window has shown, keyed by group and reset time rounded to the minute. Tests now pin it. The proposed "more than N points" tolerance would be looser than that, so none was added, and no log line, since `merged` has no state dir.
- The run of low readings is `below_readings` in the account json, set by `accounts.record_snapshot(below=...)`, cleared by a reading with headroom or by the swap that installs the account. `core.decide` takes `confirmed` (default True).

## Tasks / subtasks

- Add `below_readings` handling in accounts.py, `confirmed` in core.decide, `CONFIRMING_READINGS` in grazr.py.
- Add tests; update StatuslineTest to start with one low reading on record.
- Changelog entry.

## Implementation notes

Rebased onto Sendient/sendient-grazr main (0.6.1-sendient.2). Merged into the fork; upstream left to RJ (MJ, Desk 151401).

## Out of scope

Anything in Sendient/orchestration; the 0%/no-data handling; a PR against wazum/herdr-grazr (MJ ruled: none from us); installing on any host. Known limit: an idle pane repeating the same low figure each minute counts as the second reading.

## Test approach

`python3 -m unittest test_grazr`: 455 pass on fork main plus this change.

## Failure modes

A hand-edited account file with a non-integer `below_readings` reads as 0, so the account needs two fresh readings. A stale run is cleared on swap.

## AC ↔ test mapping

- AC1: test_a_higher_reading_in_the_same_window_is_not_recorded, test_a_new_window_is_recorded_whatever_the_old_one_showed
- AC2: test_one_low_reading_does_not_rotate_but_two_in_a_row_do, test_a_reading_with_headroom_between_two_low_ones_ends_the_run, test_a_swap_clears_the_run_of_low_readings_on_the_account_it_installs
- AC3: UnconfirmedReadingTest (three cases, incl. the fallback staying on one reading)

## Open questions

None outstanding.

## Execution record

### Files changed

sendient-grazr: core.py, accounts.py, grazr.py, test_grazr.py, CHANGELOG.md.

### Agent notes

Code PR: https://github.com/Sendient/sendient-grazr/pull/10, merged into the fork as 6aad23487ce4dcfc2c94a7eaa6d46b5439adb02a (squash; head before merge 5651c124311aced251937a34d3ce48d70107147e).

## Evaluation record

### AC verification

- [x] AC1: in-window upward jump not recorded, new window recorded (two tests).
- [x] AC2: two readings in a row before rotating, run kept in the account json, cleared by headroom or a swap (three tests).
- [x] AC3: expiring-sooner and hand swaps on the first reading; the fallback waits for two (UnconfirmedReadingTest).
- [x] AC4: 455 tests pass on the final diff.

### Final status

- done: code merged into Sendient/sendient-grazr main at 6aad2348; upstream left to RJ.

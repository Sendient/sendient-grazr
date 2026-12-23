import contextlib
import fcntl
import hashlib
import io
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import accounts
import atomic
import claude
import core
import grazr
import stores
from core import Account, Limit, decide, next_account

NOW = datetime(2026, 9, 4, 12, 0, tzinfo=timezone.utc)
LATER = datetime(2026, 9, 4, 17, 0, tzinfo=timezone.utc)
EARLIER = datetime(2026, 9, 4, 7, 0, tzinfo=timezone.utc)
SOONER = datetime(2026, 9, 4, 14, 0, tzinfo=timezone.utc)
THRESHOLDS = {"session": 15, "weekly": 20}


def clock(when):
    """How grazr names a reset time to a person: local weekday and time."""
    return when.astimezone().strftime("%a %H:%M")


def limit(group="session", remaining=50, kind=None, scope=None, resets_at=LATER):
    return Limit(kind=kind or group, scope=scope, group=group, remaining=remaining, resets_at=resets_at)


def account(identifier, snapshot=None):
    return Account(id=identifier, name=identifier, snapshot=snapshot)


def account_named(name, identifier, snapshot=None):
    return Account(id=identifier, name=name, snapshot=snapshot)


class FakeStore:
    def __init__(self, live=None, parked=None, isolated=None):
        self.live = live
        self.parked = dict(parked or {})
        self.isolated = dict(isolated or {})
        self.events = []
        self.discard_result = True

    def read_live(self):
        return self.live

    def write_live(self, blob):
        self.events.append(("write_live", blob))
        self.live = blob

    def read_parked(self, account_id):
        return self.parked.get(account_id)

    def write_parked(self, account_id, blob):
        self.events.append(("write_parked", account_id, blob))
        self.parked[account_id] = blob

    def read_isolated(self, config_dir):
        return self.isolated.get(config_dir)

    def discard_isolated(self, config_dir):
        self.isolated.pop(config_dir, None)
        return self.discard_result


def spent_account():
    """Exists but has nothing left, so "exhausted" is the honest answer."""
    return account("spent", snapshot=[limit(group="session", remaining=0, resets_at=LATER)])


class DecideTest(unittest.TestCase):
    def test_every_limit_above_its_threshold_stays(self):
        limits = [limit(group="session", remaining=40), limit(group="weekly", remaining=60)]

        self.assertEqual(
            decide(limits, active="work", accounts=[], now=NOW, thresholds=THRESHOLDS),
            "stay",
        )

    def test_limit_below_threshold_with_a_spent_alternative_is_exhausted(self):
        limits = [limit(group="session", remaining=14)]

        self.assertEqual(
            decide(
                limits,
                active="work",
                accounts=[spent_account()],
                now=NOW,
                thresholds=THRESHOLDS,
            ),
            "exhausted",
        )

    def test_when_nobody_meets_the_thresholds_the_account_with_the_most_left_takes_over(self):
        """Riding the active account into the wall while the other still has
        something would strand that something."""
        limits = [limit(group="session", remaining=2)]
        low = account("low", snapshot=[limit(group="session", remaining=14, resets_at=LATER)])

        self.assertEqual(
            decide(limits, active="work", accounts=[low], now=NOW, thresholds=THRESHOLDS),
            ("rotate", "low"),
        )

    def test_an_account_less_than_ten_points_better_off_is_not_worth_a_swap(self):
        limits = [limit(group="session", remaining=5)]
        low = account("low", snapshot=[limit(group="session", remaining=14, resets_at=LATER)])

        self.assertEqual(
            decide(limits, active="work", accounts=[low], now=NOW, thresholds=THRESHOLDS),
            "exhausted",
        )

    def test_the_fallback_judges_an_account_by_its_worst_window(self):
        limits = [limit(group="session", remaining=2), limit(group="weekly", remaining=40)]
        low = account("low", snapshot=[
            limit(group="session", remaining=50), limit(group="weekly", remaining=3),
        ])

        self.assertEqual(
            decide(limits, active="work", accounts=[low], now=NOW, thresholds=THRESHOLDS),
            "exhausted",
        )

    def test_rotates_to_a_never_used_account(self):
        limits = [limit(group="session", remaining=14)]
        accounts = [account("work"), account("personal")]

        self.assertEqual(
            decide(limits, active="work", accounts=accounts, now=NOW, thresholds=THRESHOLDS),
            ("rotate", "personal"),
        )

    def test_the_first_fit_in_preference_order_wins(self):
        limits = [limit(group="session", remaining=1)]
        accounts = [account("work"), account("second"), account("third")]

        self.assertEqual(
            decide(limits, active="work", accounts=accounts, now=NOW, thresholds=THRESHOLDS),
            ("rotate", "second"),
        )

    def test_skips_an_account_still_spent_inside_its_window(self):
        limits = [limit(group="session", remaining=14)]
        spent = account("spent", snapshot=[limit(group="session", remaining=2, resets_at=LATER)])
        accounts = [account("work"), spent, account("fresh")]

        self.assertEqual(
            decide(limits, active="work", accounts=accounts, now=NOW, thresholds=THRESHOLDS),
            ("rotate", "fresh"),
        )

    def test_ignores_a_limit_group_with_no_threshold(self):
        limits = [limit(group="session", remaining=40), limit(group="lunar_cycle", remaining=1)]

        self.assertEqual(
            decide(limits, active="work", accounts=[], now=NOW, thresholds=THRESHOLDS),
            "stay",
        )

    def test_uses_an_account_whose_spent_window_has_reset(self):
        limits = [limit(group="session", remaining=14)]
        recovered = account(
            "recovered", snapshot=[limit(group="session", remaining=2, resets_at=EARLIER)]
        )
        accounts = [account("work"), recovered]

        self.assertEqual(
            decide(limits, active="work", accounts=accounts, now=NOW, thresholds=THRESHOLDS),
            ("rotate", "recovered"),
        )


class UnconfirmedReadingTest(unittest.TestCase):
    """One reading under the thresholds does not move the active account off.
    Every other reason to rotate stands on its own."""

    def test_an_unconfirmed_low_reading_stays(self):
        limits = [limit(group="session", remaining=5)]
        spare = account("spare", snapshot=[limit(group="session", remaining=90, resets_at=LATER)])

        self.assertEqual(
            decide(limits, "work", [spare], now=NOW, thresholds=THRESHOLDS, confirmed=False), "stay"
        )
        self.assertEqual(decide(limits, "work", [spare], now=NOW, thresholds=THRESHOLDS), ("rotate", "spare"))

    def test_the_exhaustion_fallback_waits_for_a_second_reading_too(self):
        limits = [limit(group="session", remaining=2)]
        low = account("low", snapshot=[limit(group="session", remaining=14, resets_at=LATER)])

        self.assertEqual(
            decide(limits, "work", [low], now=NOW, thresholds=THRESHOLDS, confirmed=False), "stay"
        )
        self.assertEqual(decide(limits, "work", [low], now=NOW, thresholds=THRESHOLDS), ("rotate", "low"))

    def test_expiring_sooner_does_not_wait_for_a_second_reading(self):
        week = [limit(group="weekly", remaining=98, resets_at=NOW + timedelta(days=7))]
        sooner = account("sooner", snapshot=[
            limit(group="weekly", remaining=40, resets_at=NOW + timedelta(days=2)),
        ])

        self.assertEqual(
            decide(week, "work", [sooner], now=NOW, thresholds=THRESHOLDS, confirmed=False),
            ("rotate", "sooner"),
        )


class DecisionPinTests(unittest.TestCase):
    """Pins the rotation decision the README describes, so later work cannot
    change it unnoticed."""

    def test_two_low_readings_in_a_row_are_needed_before_leaving_an_account(self):
        low = [limit(group="session", remaining=5)]
        spare = account("spare", snapshot=[limit(group="session", remaining=90)])

        self.assertEqual(decide(low, "work", [spare], NOW, THRESHOLDS, confirmed=False), "stay")
        self.assertEqual(decide(low, "work", [spare], NOW, THRESHOLDS, confirmed=True), ("rotate", "spare"))

    def test_a_week_that_ends_sooner_is_gone_back_for_only_with_the_return_margin_to_spare(self):
        week = [limit(group="weekly", remaining=98, resets_at=NOW + timedelta(days=7))]

        def other(days, remaining):
            snap = [limit(group="weekly", remaining=remaining, resets_at=NOW + timedelta(days=days))]
            return account("other", snapshot=snap)

        self.assertEqual(core.RETURN_MARGIN, 10)
        self.assertEqual(decide(week, "work", [other(9, 90)], NOW, THRESHOLDS), "stay")
        self.assertEqual(decide(week, "work", [other(2, 29)], NOW, THRESHOLDS), "stay")
        self.assertEqual(decide(week, "work", [other(2, 30)], NOW, THRESHOLDS), ("rotate", "other"))

    def test_the_ten_point_fallback_margin_decides_between_two_low_accounts(self):
        low = [limit(group="session", remaining=2)]

        def better(remaining):
            return account("other", snapshot=[limit(group="session", remaining=remaining)])

        self.assertEqual(core.FALLBACK_MARGIN, 10)
        self.assertEqual(decide(low, "work", [better(11)], NOW, THRESHOLDS), "exhausted")
        self.assertEqual(decide(low, "work", [better(12)], NOW, THRESHOLDS), ("rotate", "other"))

    def test_a_second_swap_while_the_rotation_lock_is_held_reports_busy(self):
        with tempfile.TemporaryDirectory() as state_dir:
            with grazr._rotation_lock(state_dir) as first, grazr._rotation_lock(state_dir) as second:
                self.assertEqual((first, second), (True, False))


class NextInOrderTest(unittest.TestCase):
    def accounts(self, *snapshots):
        return [account(name, snapshot=snap) for name, snap in zip("ABC", snapshots)]

    def test_it_returns_the_next_account_after_the_active_one(self):
        self.assertEqual(core.next_in_order("A", self.accounts(None, None, None), NOW, THRESHOLDS), "B")

    def test_it_wraps_round_to_the_first(self):
        self.assertEqual(core.next_in_order("C", self.accounts(None, None, None), NOW, THRESHOLDS), "A")

    def test_it_skips_an_account_below_its_thresholds(self):
        spent = [limit(group="session", remaining=1)]
        self.assertEqual(core.next_in_order("A", self.accounts(None, spent, None), NOW, THRESHOLDS), "C")

    def test_it_returns_none_when_only_the_active_account_is_eligible(self):
        spent = [limit(group="session", remaining=1)]
        self.assertIsNone(core.next_in_order("A", self.accounts(None, spent, spent), NOW, THRESHOLDS))
        self.assertIsNone(core.next_in_order("A", self.accounts(None), NOW, THRESHOLDS))

    def test_an_active_account_outside_the_list_starts_from_the_first(self):
        self.assertEqual(core.next_in_order("Z", self.accounts(None, None, None), NOW, THRESHOLDS), "A")


class ExpiringSoonerTest(unittest.TestCase):
    """A weekly window's leftover is lost at its reset. So once the active
    account's week is fresh, an account whose week ends sooner goes first."""

    def fresh_week(self, remaining=98):
        return [limit(group="weekly", remaining=remaining, resets_at=NOW + timedelta(days=7))]

    def ending_in(self, days, remaining=40):
        return account("sooner", snapshot=[
            limit(group="weekly", remaining=remaining, resets_at=NOW + timedelta(days=days)),
        ])

    def test_a_fresh_account_hands_over_to_one_whose_week_ends_sooner(self):
        self.assertEqual(
            decide(self.fresh_week(), "work", [self.ending_in(2)], now=NOW, thresholds=THRESHOLDS),
            ("rotate", "sooner"),
        )

    def test_a_fresh_week_does_not_hand_over_for_crumbs_either(self):
        """A lightly used week reads as fresh for days, and a handover for a
        few points then costs two swaps for nearly nothing."""
        self.assertEqual(
            decide(self.fresh_week(), "work", [self.ending_in(2, remaining=29)], now=NOW, thresholds=THRESHOLDS),
            "stay",
        )

    def test_a_week_already_in_use_does_not_hand_over(self):
        """Handing over on every message would undo each session swap five
        hours later. A reset is the one moment worth a swap of its own."""
        self.assertEqual(
            decide(self.fresh_week(remaining=80), "work", [self.ending_in(2)], now=NOW, thresholds=THRESHOLDS),
            "stay",
        )

    def test_an_account_whose_week_ends_later_is_left_alone(self):
        self.assertEqual(
            decide(self.fresh_week(), "work", [self.ending_in(9)], now=NOW, thresholds=THRESHOLDS),
            "stay",
        )

    def test_a_week_ending_minutes_sooner_is_not_worth_a_handover(self):
        """Two readings of one window can differ by a fraction, and two
        accounts' weeks can end at nearly the same time. Neither is worth two
        swaps. Issue 7."""
        self.assertEqual(
            decide(self.fresh_week(), "work", [self.ending_in(7 - 30 / 1440)], now=NOW, thresholds=THRESHOLDS),
            "stay",
        )

    def test_an_account_below_its_threshold_is_not_worth_it(self):
        self.assertEqual(
            decide(self.fresh_week(), "work", [self.ending_in(2, remaining=5)], now=NOW, thresholds=THRESHOLDS),
            "stay",
        )

    def test_in_its_last_day_an_account_with_enough_left_is_worth_going_back_for(self):
        """A session swap hours before a weekly reset leaves that week's
        remainder parked, and nothing else comes back for it."""
        in_use = [limit(group="weekly", remaining=41, resets_at=NOW + timedelta(days=3))]

        self.assertEqual(
            decide(in_use, "work", [self.ending_in(0.25, remaining=40)], now=NOW, thresholds=THRESHOLDS),
            ("rotate", "sooner"),
        )

    def test_it_does_not_go_back_for_crumbs(self):
        """Two swaps for a few points cost more than they recover."""
        in_use = [limit(group="weekly", remaining=41, resets_at=NOW + timedelta(days=3))]

        self.assertEqual(
            decide(in_use, "work", [self.ending_in(0.25, remaining=29)], now=NOW, thresholds=THRESHOLDS),
            "stay",
        )

    def test_the_account_handed_over_to_does_not_hand_back(self):
        """Its own week ends first, so the rule that moved it holds it there."""
        parked = account("work", snapshot=self.fresh_week())
        limits = self.ending_in(2).snapshot

        self.assertEqual(
            decide(limits, "sooner", [parked], now=NOW, thresholds=THRESHOLDS),
            "stay",
        )


class NextAccountTest(unittest.TestCase):
    """The candidate rule on its own, for a swap the user asks for: the active
    account's headroom is not a question, only who is fit to take over."""

    def test_picks_the_first_fit_even_when_the_active_account_is_healthy(self):
        accounts = [account("work"), spent_account(), account("fresh")]

        self.assertEqual(
            next_account(active="work", accounts=accounts, now=NOW, thresholds=THRESHOLDS),
            "fresh",
        )

    def test_nobody_fit_is_none(self):
        accounts = [account("work"), spent_account()]

        self.assertIsNone(
            next_account(active="work", accounts=accounts, now=NOW, thresholds=THRESHOLDS)
        )


class NothingToRotateToTest(unittest.TestCase):
    """Claiming every account is low is false when none is enrolled."""

    def test_no_enrolled_accounts_is_not_the_same_as_all_spent(self):
        limits = [limit(group="session", remaining=1)]

        self.assertEqual(
            decide(limits, active="work", accounts=[], now=NOW, thresholds=THRESHOLDS),
            "unenrolled",
        )

    def test_only_the_active_account_enrolled_is_also_unenrolled(self):
        limits = [limit(group="session", remaining=1)]

        self.assertEqual(
            decide(
                limits,
                active="work",
                accounts=[account("work")],
                now=NOW,
                thresholds=THRESHOLDS,
            ),
            "unenrolled",
        )

    def test_spent_candidates_are_still_exhausted(self):
        limits = [limit(group="session", remaining=1)]
        spent = account("spent", snapshot=[limit(group="session", remaining=0, resets_at=LATER)])

        self.assertEqual(
            decide(
                limits,
                active="work",
                accounts=[account("work"), spent],
                now=NOW,
                thresholds=THRESHOLDS,
            ),
            "exhausted",
        )


class ThresholdBoundaryTest(unittest.TestCase):
    def test_fires_only_below_the_threshold(self):
        for remaining, expected in ((16, "stay"), (15, "stay"), (14, "exhausted")):
            with self.subTest(remaining=remaining):
                self.assertEqual(
                    decide(
                        [limit(group="session", remaining=remaining)],
                        active="work",
                        accounts=[spent_account()],
                        now=NOW,
                        thresholds=THRESHOLDS,
                    ),
                    expected,
                )

    def test_a_fully_used_window_is_exhausted(self):
        self.assertEqual(
            decide(
                [limit(group="session", remaining=0)],
                active="work",
                accounts=[spent_account()],
                now=NOW,
                thresholds=THRESHOLDS,
            ),
            "exhausted",
        )


class TwoWeeklyLimitsTest(unittest.TestCase):
    """The per-model weekly limit must not be collapsed into the overall one."""

    def test_the_lower_weekly_limit_decides_whatever_its_position(self):
        overall = limit(group="weekly", kind="weekly_all", remaining=60)
        per_model = limit(group="weekly", kind="weekly_scoped", scope="Fable", remaining=5)

        for order in ([overall, per_model], [per_model, overall]):
            with self.subTest(first=order[0].kind):
                self.assertEqual(
                    decide(
                        order,
                        active="work",
                        accounts=[spent_account()],
                        now=NOW,
                        thresholds=THRESHOLDS,
                    ),
                    "exhausted",
                )


class OwnThresholdsTest(unittest.TestCase):
    """An account can keep thresholds of its own, such as a reserve on one you
    also use elsewhere. Every judgement about an account uses that account's,
    whichever one is active: a candidate is never held to the active
    account's thresholds, and the active one never to the global ones."""

    GLOBAL = {"session": 5, "weekly": 1}
    OWN = {"chat": {"session": 20, "weekly": 5}}

    def decide(self, limits, active, accounts, per_account=None):
        return decide(
            limits, active=active, accounts=accounts, now=NOW, thresholds=self.GLOBAL,
            per_account=self.OWN if per_account is None else per_account,
        )

    def week(self, remaining, days=5):
        return limit(group="weekly", remaining=remaining, resets_at=NOW + timedelta(days=days))

    def test_a_candidate_inside_its_own_reserve_is_not_chosen_by_the_active_accounts_threshold(self):
        """work is spent, and chat comes first in preference order with 3%
        of its week left. That clears the global 1% but not the 5% chat
        keeps for itself, so the next account takes over instead."""
        work = [self.week(0)]
        chat = account("chat", snapshot=[limit(group="session", remaining=80), self.week(3)])

        self.assertEqual(
            self.decide(work, "work", [account("work"), chat, account("other")]),
            ("rotate", "other"),
        )

    def test_the_active_account_rotates_at_its_own_reserve(self):
        """4% of the week clears the global 1%, but chat keeps 5%."""
        for limits in (
            [limit(group="session", remaining=80), self.week(4)],
            [limit(group="session", remaining=18), self.week(50)],
        ):
            with self.subTest(limits=[(entry.group, entry.remaining) for entry in limits]):
                self.assertEqual(
                    self.decide(limits, "chat", [account("chat"), account("work")]),
                    ("rotate", "work"),
                )

    def test_a_candidate_is_not_held_to_the_active_accounts_reserve(self):
        """The other way round: leaving chat, work's 3% clears work's own
        threshold, and chat's 5% is not work's business."""
        work = account("work", snapshot=[limit(group="session", remaining=80), self.week(3)])

        self.assertEqual(
            self.decide([self.week(4)], "chat", [account("chat"), work]),
            ("rotate", "work"),
        )

    def test_an_account_that_sets_one_threshold_keeps_the_global_other(self):
        limits = [limit(group="session", remaining=4), self.week(50)]

        self.assertEqual(
            self.decide(
                limits, "chat", [account("chat"), account("work")],
                per_account={"chat": {"weekly": 5}},
            ),
            ("rotate", "work"),
        )

    def test_a_week_ending_sooner_is_worth_it_only_above_that_accounts_own_threshold(self):
        """14 points is ten more than the global 1%, but not ten more than
        the 5% chat keeps, so its week is not worth two swaps."""
        chat = account("chat", snapshot=[self.week(14, days=2)])

        self.assertEqual(self.decide([self.week(98, days=7)], "work", [chat]), "stay")

    def test_a_week_ending_sooner_is_not_held_to_the_active_accounts_reserve(self):
        work = account("work", snapshot=[self.week(14, days=2)])

        self.assertEqual(
            self.decide([self.week(98, days=7)], "chat", [work]), ("rotate", "work")
        )

    def test_the_fallback_never_moves_into_an_account_below_its_own_floor(self):
        """Every account is below its thresholds. chat has 18% of its
        session, eighteen points more than work, but its own 20% is a floor,
        and other's 4 is not ten better than work's 0. So grazr stays on work
        rather than drain the reserve."""
        chat = account("chat", snapshot=[limit(group="session", remaining=18)])
        other = account("other", snapshot=[limit(group="session", remaining=4)])

        self.assertEqual(
            self.decide([limit(group="session", remaining=0)], "work", [account("work"), chat, other]),
            "exhausted",
        )

    def test_the_fallback_moves_off_an_account_below_its_own_floor_without_the_margin(self):
        """work and other are spent, and chat is down to its floor: 5% of its
        week left against its own 6%. other has far less, but it keeps no
        reserve, so it is drained before chat is."""
        work = account("work", snapshot=[self.week(1)])
        other = account("other", snapshot=[self.week(0)])

        self.assertEqual(
            decide(
                [limit(group="session", remaining=80), self.week(5)], active="chat",
                accounts=[work, other, account("chat")], now=NOW,
                thresholds={"session": 5, "weekly": 2}, per_account={"chat": {"session": 6, "weekly": 6}},
            ),
            ("rotate", "work"),
        )

    def test_with_only_reserves_left_the_fallback_stays(self):
        spare = account("spare", snapshot=[self.week(4)])

        self.assertEqual(
            self.decide(
                [self.week(4)], "chat", [account("chat"), spare],
                per_account={"chat": {"weekly": 5}, "spare": {"weekly": 5}},
            ),
            "exhausted",
        )

    def test_a_week_ending_sooner_is_not_worth_it_while_that_account_is_inside_its_own_session_reserve(self):
        """Its week has plenty left, but 10% of its session is inside the 20%
        chat keeps, though well above the global 5%."""
        chat = account("chat", snapshot=[limit(group="session", remaining=10), self.week(40, days=2)])

        self.assertEqual(self.decide([self.week(98, days=7)], "work", [chat]), "stay")

    def test_without_thresholds_of_its_own_the_fallback_still_compares_what_is_left(self):
        """Counting each window against its threshold would stay here, since
        14 - 20 is not ten better than 2 - 15. An account that sets nothing of
        its own is compared as before, by what it has left: 14 against 2."""
        low = account("low", snapshot=[
            limit(group="session", remaining=50), limit(group="weekly", remaining=14),
        ])

        self.assertEqual(
            decide(
                [limit(group="session", remaining=2), limit(group="weekly", remaining=40)],
                active="work", accounts=[low], now=NOW, thresholds=THRESHOLDS, per_account={},
            ),
            ("rotate", "low"),
        )

    def test_a_threshold_of_its_own_below_the_global_one_is_no_floor(self):
        """REMAINING_WEEKLY_spare=0 asks for spare to be drained further, not
        held back, so the fallback still moves into it."""
        spare = account("spare", snapshot=[
            limit(group="session", remaining=12), limit(group="weekly", remaining=40),
        ])

        self.assertEqual(
            decide(
                [limit(group="session", remaining=50), limit(group="weekly", remaining=1)],
                active="work", accounts=[spare], now=NOW, thresholds=THRESHOLDS,
                per_account={"spare": {"weekly": 0}},
            ),
            ("rotate", "spare"),
        )


class ReturnMarginTest(unittest.TestCase):
    """How many points above its threshold a parked account needs before
    going back for its week is worth a swap. Ten by default. A smaller one
    spends leftovers the default lets expire, at the price of more swaps."""

    def test_a_small_margin_goes_back_for_a_leftover_the_default_lets_expire(self):
        """The parked week ends in six hours with the weekly threshold plus 3
        left: worth it at a margin of 2, not at the default 10."""
        in_use = [limit(group="weekly", remaining=60, resets_at=NOW + timedelta(days=4))]
        parked = account("parked", snapshot=[
            limit(group="weekly", remaining=THRESHOLDS["weekly"] + 3, resets_at=NOW + timedelta(hours=6)),
        ])

        self.assertEqual(
            decide(in_use, "work", [parked], now=NOW, thresholds=THRESHOLDS, return_margin=2),
            ("rotate", "parked"),
        )
        self.assertEqual(decide(in_use, "work", [parked], now=NOW, thresholds=THRESHOLDS), "stay")

    def test_the_fallback_keeps_its_ten_points_whatever_the_return_margin(self):
        """With three low accounts, a fallback that moved for two points would
        swap every few messages."""
        limits = [limit(group="session", remaining=2)]
        low = account("low", snapshot=[limit(group="session", remaining=6)])

        for return_margin in (0, 2):
            with self.subTest(return_margin=return_margin):
                self.assertEqual(
                    decide(limits, "work", [low], now=NOW, thresholds=THRESHOLDS, return_margin=return_margin),
                    "exhausted",
                )


class ServiceNameTest(unittest.TestCase):
    def test_the_live_login_has_no_directory_suffix(self):
        self.assertEqual(stores.service_name(), "Claude Code-credentials")

    def test_an_isolated_directory_appends_its_hash_last(self):
        directory = "/tmp/grazr-enrol-personal"
        expected = hashlib.sha256(directory.encode()).hexdigest()[:8]

        self.assertEqual(
            stores.service_name(directory), "Claude Code-credentials-" + expected
        )

    def test_a_decomposed_path_hashes_the_same_as_its_composed_form(self):
        """Claude normalises to NFC before hashing. A path picked up from the
        filesystem can arrive decomposed."""
        composed = "/tmp/grazr-über"
        decomposed = "/tmp/grazr-über"

        self.assertEqual(stores.service_name(decomposed), stores.service_name(composed))


class KeychainStoreTest(unittest.TestCase):
    """Where a secret physically lives is the store's business alone. The rest
    of grazr speaks read/write, live/parked."""

    def store(self, spawn):
        return stores.KeychainStore("Claude Code-credentials", "tester", spawn=spawn)

    def test_every_call_names_the_security_binary_by_absolute_path(self):
        """A `security` planted earlier on PATH would be handed the credential.
        The absolute path is Apple's own binary, which is also the one the
        keychain binds its access grant to."""
        seen = []

        def fake_subprocess(argv, **kwargs):
            seen.append(argv[0])
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        store = self.store(fake_subprocess)
        store.read_live()
        store.write_live("{}")
        store.discard_isolated("/tmp/isolated")

        self.assertEqual(seen, ["/usr/bin/security"] * 3)

    def test_read_live_asks_for_the_live_item_and_returns_the_blob(self):
        recorded = {}

        def fake_subprocess(argv, capture_output, text, **kwargs):
            recorded["argv"] = argv
            return SimpleNamespace(returncode=0, stdout='{"token":"abc"}\n', stderr="")

        blob = self.store(fake_subprocess).read_live()

        self.assertEqual(blob, '{"token":"abc"}')
        self.assertEqual(
            recorded["argv"],
            [
                stores.SECURITY_BIN,
                "find-generic-password",
                "-s",
                "Claude Code-credentials",
                "-a",
                "tester",
                "-w",
            ],
        )

    def test_write_live_hands_security_the_live_service_and_a_hex_payload(self):
        recorded = {}

        def fake_subprocess(argv, capture_output, text, **kwargs):
            recorded["argv"] = argv
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        self.store(fake_subprocess).write_live('{"token":"abc"}')

        self.assertEqual(
            recorded["argv"],
            [stores.SECURITY_BIN, "add-generic-password", "-U", "-s", "Claude Code-credentials",
             "-a", "tester", "-X", '{"token":"abc"}'.encode().hex()],
        )

    def test_a_parked_credential_lives_under_the_account_s_own_service(self):
        """The parked naming scheme is the store's business: another adapter
        may park under a filename instead, and no caller may care."""
        keychain = {}

        def fake_subprocess(argv, capture_output=True, text=True, **kwargs):
            if argv[1] == "add-generic-password":
                keychain[argv[argv.index("-s") + 1]] = argv[argv.index("-X") + 1]
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            service = argv[argv.index("-s") + 1]
            if service not in keychain:
                return SimpleNamespace(returncode=44, stdout="", stderr="not found")
            return SimpleNamespace(returncode=0, stdout=keychain[service] + "\n", stderr="")

        store = self.store(fake_subprocess)
        store.write_parked("uuid-work", "BLOB-WORK")

        self.assertEqual(list(keychain), ["grazr-uuid-work"])
        self.assertEqual(store.read_parked("uuid-work"), "BLOB-WORK")
        self.assertIsNone(store.read_parked("uuid-personal"))

    def test_a_keychain_that_refuses_is_an_error_not_an_absent_item(self):
        """A locked keychain, or one asked from a session with no UI, exits
        non-zero without saying "not found". Reading that as "never parked"
        sends the user off to enrol an account that is already enrolled."""

        def fake_subprocess(argv, capture_output, text, **kwargs):
            return SimpleNamespace(
                returncode=51, stdout="", stderr="security: interaction not allowed"
            )

        with self.assertRaises(RuntimeError) as raised:
            self.store(fake_subprocess).read_parked("uuid-work")

        self.assertIn("interaction not allowed", str(raised.exception))

    def test_read_isolated_asks_for_the_directory_s_own_item(self):
        directory = "/tmp/grazr-enrol-personal"
        suffix = hashlib.sha256(directory.encode()).hexdigest()[:8]
        recorded = {}

        def fake_subprocess(argv, capture_output, text, **kwargs):
            recorded["argv"] = argv
            return SimpleNamespace(returncode=0, stdout="ISOLATED\n", stderr="")

        blob = self.store(fake_subprocess).read_isolated(directory)

        self.assertEqual(blob, "ISOLATED")
        self.assertEqual(recorded["argv"][3], "Claude Code-credentials-" + suffix)

    def test_discard_isolated_reports_whether_the_item_is_gone(self):
        """Missing counts as gone. A keychain error does not, and never raises:
        the caller runs in a finally and must not mask the real failure."""
        for returncode, expected in ((0, True), (44, True), (1, False)):
            with self.subTest(returncode=returncode):
                recorded = {}

                def fake_subprocess(argv, capture_output, timeout, _rc=returncode):
                    recorded["argv"] = argv
                    return SimpleNamespace(returncode=_rc)

                removed = self.store(fake_subprocess).discard_isolated("/tmp/grazr-x")

                self.assertIs(removed, expected)
                suffix = hashlib.sha256(b"/tmp/grazr-x").hexdigest()[:8]
                self.assertEqual(
                    recorded["argv"],
                    [
                        stores.SECURITY_BIN,
                        "delete-generic-password",
                        "-s",
                        "Claude Code-credentials-" + suffix,
                        "-a",
                        "tester",
                    ],
                )

    def test_discard_isolated_swallows_a_keychain_that_will_not_answer(self):
        def exploding_spawn(argv, capture_output, timeout):
            raise subprocess.TimeoutExpired(argv, timeout)

        self.assertIs(self.store(exploding_spawn).discard_isolated("/tmp/grazr-x"), False)


class FileStoreTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.live_path = os.path.join(self.directory, ".credentials.json")
        self.parked_dir = os.path.join(self.directory, "credentials")
        self.store = stores.FileStore(self.live_path, self.parked_dir)

    def test_read_live_returns_the_file_content(self):
        with open(self.live_path, "w") as handle:
            handle.write('{"claudeAiOauth":{}}')

        self.assertEqual(self.store.read_live(), '{"claudeAiOauth":{}}')

    def test_a_missing_live_file_is_none_rather_than_an_error(self):
        self.assertIsNone(self.store.read_live())

    def test_write_live_replaces_the_file_owner_readable_only(self):
        with open(self.live_path, "w") as handle:
            handle.write("OLD")

        self.store.write_live("NEW")

        self.assertEqual(self.store.read_live(), "NEW")
        self.assertEqual(os.stat(self.live_path).st_mode & 0o777, 0o600)

    def test_a_write_leaves_no_debris_beside_the_credentials(self):
        """Claude re-reads its credentials file on every request, so the swap
        has to be one atomic replace and nothing else in the directory."""
        before = set(os.listdir(self.directory))
        with open(self.live_path, "w"):
            before.add(".credentials.json")

        self.store.write_live("NEW")

        self.assertEqual(set(os.listdir(self.directory)), before)

    def test_a_parked_credential_survives_a_round_trip_owner_readable_only(self):
        self.store.write_parked("uuid-work", "BLOB-WORK")

        self.assertEqual(self.store.read_parked("uuid-work"), "BLOB-WORK")
        self.assertIsNone(self.store.read_parked("uuid-personal"))
        stored = os.path.join(self.parked_dir, "uuid-work.json")
        self.assertEqual(os.stat(stored).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.parked_dir).st_mode & 0o777, 0o700)

    def test_read_isolated_reads_the_directory_s_own_credentials_file(self):
        isolated = os.path.join(self.directory, "enrol-tmp")
        os.mkdir(isolated)
        with open(os.path.join(isolated, ".credentials.json"), "w") as handle:
            handle.write("ISOLATED")

        self.assertEqual(self.store.read_isolated(isolated), "ISOLATED")

    def test_discard_isolated_reports_whether_the_credential_is_gone(self):
        """Missing counts as gone. An unremovable file does not, and never
        raises: the caller runs in a finally."""
        isolated = os.path.join(self.directory, "enrol-tmp")
        os.mkdir(isolated)

        self.assertTrue(self.store.discard_isolated(isolated), "nothing to delete is gone")

        with open(os.path.join(isolated, ".credentials.json"), "w") as handle:
            handle.write("ISOLATED")
        self.assertTrue(self.store.discard_isolated(isolated))
        self.assertEqual(os.listdir(isolated), [])

        with mock.patch.object(os, "unlink", side_effect=OSError("read-only fs")):
            with open(os.path.join(isolated, ".credentials.json"), "w") as handle:
                handle.write("ISOLATED")
            self.assertFalse(self.store.discard_isolated(isolated))


class HasParkedCredentialTest(unittest.TestCase):
    """An account whose parked credential went missing cannot be rotated to,
    and the only way to find out is to ask the store."""

    def test_a_parked_account_answers_true_a_missing_one_false(self):
        store = FakeStore(parked={"uuid-work": "BLOB"})

        self.assertTrue(accounts.has_parked_credential(store, "uuid-work"))
        self.assertFalse(accounts.has_parked_credential(store, "uuid-personal"))


class CredentialInstallTest(unittest.TestCase):
    """The secret goes to `security` as a hex argument, the way Claude Code
    itself writes the item. Its interactive line truncates past 4095 bytes and
    destroys the item, which is what kept a login with many MCP servers from
    ever being installed whole."""

    def install(self, service, account, blob, attempted):
        def recording_spawn(argv, capture_output, text, **kwargs):
            attempted.append(argv)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        stores.KeychainStore(service, account, spawn=recording_spawn).write_live(blob)

    def test_a_blob_is_installed_as_a_hex_argument_never_as_plaintext(self):
        blob = '{"claudeAiOauth":{"accessToken":"secret-value"}}'
        attempted = []

        self.install("svc", "acct", blob, attempted)

        self.assertEqual(
            attempted,
            [[stores.SECURITY_BIN, "add-generic-password", "-U", "-s", "svc", "-a", "acct",
              "-X", blob.encode().hex()]],
        )
        self.assertNotIn("secret-value", " ".join(attempted[0]))

    def test_a_blob_far_past_the_old_line_limit_is_installed_whole(self):
        """Four MCP servers make a 3 KB credential, 6 KB as hex."""
        blob = "x" * 6000
        attempted = []

        self.install("svc", "acct", blob, attempted)

        self.assertEqual(attempted[0][-1], blob.encode().hex())

    def test_the_real_service_name_is_one_argument(self):
        """The live service name contains a space. As one argv entry it needs
        no quoting, and no parser can split it."""
        attempted = []

        self.install(stores.SERVICE, "some user", "x", attempted)

        self.assertEqual(attempted[0][2:7], ["-U", "-s", "Claude Code-credentials", "-a", "some user"])


class SecurityRunnerTest(unittest.TestCase):
    def store(self, spawn):
        return stores.KeychainStore("svc", "acct", spawn=spawn)

    def test_the_secret_travels_as_hex_and_nothing_goes_to_stdin(self):
        """The tool's own binary is called directly, so no shell ever sees the
        argument, and nothing is left to be fed to an interactive prompt."""
        recorded = {}

        def fake_subprocess(argv, capture_output, text, **kwargs):
            recorded["argv"] = argv
            recorded["input"] = kwargs.get("input")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        self.store(fake_subprocess).write_live("secret-blob")

        self.assertEqual(recorded["argv"][0], stores.SECURITY_BIN)
        self.assertIn("secret-blob".encode().hex(), recorded["argv"])
        self.assertNotIn("secret-blob", " ".join(recorded["argv"]))
        self.assertIsNone(recorded["input"])

    def test_a_failing_security_call_raises_rather_than_passing_silently(self):
        def fake_subprocess(argv, capture_output, text, **kwargs):
            return SimpleNamespace(returncode=1, stdout="", stderr="security: unknown command")

        with self.assertRaises(RuntimeError):
            self.store(fake_subprocess).write_live("blob")

    def test_every_keychain_call_is_bounded(self):
        """A blocked keychain would hang the hook, and holding past the stale
        age lets Claude break grazr's lock underneath it."""
        seen = {}

        def fake_subprocess(argv, **kwargs):
            seen[argv[1]] = kwargs.get("timeout")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        self.store(fake_subprocess).write_live("blob")
        self.store(fake_subprocess).read_live()

        self.assertTrue(all(seen.values()), "every security call needs a timeout: %s" % seen)
        self.assertLessEqual(max(seen.values()) * 1000, claude.OAUTH_LOCK_STALE_MS)

    def test_a_hung_keychain_raises_rather_than_blocking(self):
        def fake_subprocess(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout", 1))

        with self.assertRaises(RuntimeError):
            self.store(fake_subprocess).write_live("blob")
        with self.assertRaises(RuntimeError):
            self.store(fake_subprocess).read_live()

    def test_hex_cut_short_by_the_length_cap_is_still_scrubbed(self):
        """A hex tail left too short to match puts part of a credential in the
        log."""
        # Positioned so the cap cuts the hex run below the match length.
        prefix = "security: unknown command "
        leaked = prefix + "?" * (192 - len(prefix)) + "8" * 40

        def fake_subprocess(argv, **kwargs):
            return SimpleNamespace(returncode=1, stdout="", stderr=leaked)

        with self.assertRaises(RuntimeError) as raised:
            self.store(fake_subprocess).write_live("blob")

        self.assertNotIn("88888888", str(raised.exception))

    def test_the_failure_message_carries_no_credential_hex(self):
        """A failing security call can echo part of the hex payload in its
        error. That message reaches the plugin log, so it must not be repeated."""
        leaked = "security: unknown command \"%s\"" % ("87" * 40)

        def fake_subprocess(argv, capture_output, text, **kwargs):
            return SimpleNamespace(returncode=1, stdout="", stderr=leaked)

        with self.assertRaises(RuntimeError) as raised:
            self.store(fake_subprocess).write_live("blob")

        self.assertNotIn("87" * 40, str(raised.exception))


class CredentialReadTest(unittest.TestCase):
    def read(self, spawn):
        return stores.KeychainStore("svc", "acct", spawn=spawn).read_live()

    def test_it_asks_for_the_named_item_and_returns_the_blob(self):
        recorded = {}

        def fake_subprocess(argv, capture_output, text, **kwargs):
            recorded["argv"] = argv
            return SimpleNamespace(returncode=0, stdout='{"token":"abc"}\n', stderr="")

        blob = self.read(fake_subprocess)

        self.assertEqual(blob, '{"token":"abc"}')
        self.assertEqual(
            recorded["argv"],
            [stores.SECURITY_BIN, "find-generic-password", "-s", "svc", "-a", "acct", "-w"],
        )

    def test_a_hex_encoded_item_is_decoded(self):
        def fake_subprocess(argv, capture_output, text, **kwargs):
            return SimpleNamespace(returncode=0, stdout='{"t":1}'.encode().hex() + "\n", stderr="")

        self.assertEqual(self.read(fake_subprocess), '{"t":1}')

    def test_a_missing_item_is_none_rather_than_an_error(self):
        """Not-found is ordinary: an account is parked for the first time."""

        def fake_subprocess(argv, capture_output, text, **kwargs):
            return SimpleNamespace(returncode=44, stdout="", stderr="could not be found")

        self.assertIsNone(self.read(fake_subprocess))


class OAuthAccountMergeTest(unittest.TestCase):
    """Claude takes no lock on ~/.claude.json -- it watches the file instead --
    so the identity swap has to be a single atomic replace."""

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.path = os.path.join(self.directory, ".claude.json")
        with open(self.path, "w") as handle:
            json.dump(
                {
                    "oauthAccount": {"accountUuid": "uuid-work", "emailAddress": "a@b.c"},
                    "projects": {"/some/project": {"history": [1, 2, 3]}},
                    "cachedUsageUtilization": {"accountUuid": "uuid-work"},
                },
                handle,
            )

    def swap_identity(self, oauth_account):
        """What rotate does: the merge under the config lock, and nothing else
        wrapped around it."""
        with claude._config_lock(self.path):
            claude._merge_oauth_account(self.path, oauth_account)

    def read(self):
        with open(self.path) as handle:
            return json.load(handle)

    def test_a_config_lock_held_by_claude_blocks_the_merge(self):
        """Claude's saveConfigWithLock merges under this lock, so writing
        without it lets Claude's merge revert us."""
        os.mkdir(self.path + ".lock")

        with self.assertRaises(RuntimeError):
            self.swap_identity({"accountUuid": "uuid-personal"})

        self.assertEqual(self.read()["oauthAccount"]["accountUuid"], "uuid-work")

    def test_the_config_lock_is_taken_and_released(self):
        self.swap_identity({"accountUuid": "uuid-personal"})

        self.assertFalse(os.path.exists(self.path + ".lock"), "a leaked lock blocks Claude")
        self.assertEqual(self.read()["oauthAccount"]["accountUuid"], "uuid-personal")

    def test_a_stale_config_lock_does_not_block_forever(self):
        lock = self.path + ".lock"
        os.mkdir(lock)
        long_ago = time.time() - (claude.CONFIG_LOCK_STALE_MS / 1000) - 10
        os.utime(lock, (long_ago, long_ago))

        self.swap_identity({"accountUuid": "uuid-personal"})

        self.assertEqual(self.read()["oauthAccount"]["accountUuid"], "uuid-personal")

    def test_it_swaps_the_identity_and_keeps_every_other_key(self):
        self.swap_identity({"accountUuid": "uuid-personal"})

        written = self.read()
        self.assertEqual(written["oauthAccount"], {"accountUuid": "uuid-personal"})
        self.assertEqual(written["projects"], {"/some/project": {"history": [1, 2, 3]}})
        self.assertIn("cachedUsageUtilization", written)

    def test_the_outgoing_accounts_own_keys_do_not_stay_behind(self):
        """`primaryApiKey` is a raw key Claude reads back as an auth source, so
        leaving it behind spends the outgoing account's key on the incoming one.
        The caches hold that account's plan and model access."""
        with open(self.path) as handle:
            config = json.load(handle)
        config.update(
            {
                "primaryApiKey": "sk-ant-work",
                "customApiKeyResponses": {"approved": ["hash-work"]},
                "overageCreditGrantCache": {"grants": 1},
                "passesEligibilityCache": {"eligible": True},
                "passesLastSeenRemaining": 4,
                "cachedExtraUsageDisabledReason": "none",
                "orgModelDefaultCache": {"model": "opus"},
                "modelAccessCache": {"opus": True},
                "additionalModelCostsCache": {"opus": 1},
                "additionalModelOptionsCache": {"opus": []},
            }
        )
        with open(self.path, "w") as handle:
            json.dump(config, handle)

        self.swap_identity({"accountUuid": "uuid-personal"})

        written = self.read()
        left_behind = sorted(key for key in config if key in written and key != "oauthAccount")
        self.assertEqual(
            left_behind,
            ["cachedUsageUtilization", "projects"],
            "only keys that belong to no account may outlive the identity swap",
        )

    def test_it_leaves_no_temporary_file_behind(self):
        self.swap_identity({"accountUuid": "uuid-personal"})

        self.assertEqual(os.listdir(self.directory), [".claude.json"])

    def test_the_config_stays_owner_only(self):
        os.chmod(self.path, 0o600)

        self.swap_identity({"accountUuid": "uuid-personal"})

        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)


class OAuthRefreshLockTest(unittest.TestCase):
    """Claude takes ~/.claude/.oauth_refresh.lock (proper-lockfile, mkdir-based,
    stale after 60s) around a token refresh. grazr takes it around a swap so a
    refresh cannot rewrite the live item between parking and installing."""

    def setUp(self):
        self.config_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.config_dir, True)
        self.lock_path = os.path.join(self.config_dir, ".oauth_refresh.lock")

    def test_it_is_held_for_the_body_and_released_after(self):
        with claude._oauth_refresh_lock(self.config_dir):
            self.assertTrue(os.path.isdir(self.lock_path))

        self.assertFalse(os.path.exists(self.lock_path))

    def test_a_lock_another_process_holds_is_refused(self):
        os.mkdir(self.lock_path)

        with self.assertRaises(RuntimeError):
            with claude._oauth_refresh_lock(self.config_dir):
                self.fail("must not enter the body while Claude holds the lock")

        self.assertTrue(os.path.isdir(self.lock_path), "someone else's lock must survive")

    def test_a_stale_lock_is_broken_rather_than_deadlocking_forever(self):
        os.mkdir(self.lock_path)
        long_ago = time.time() - (claude.OAUTH_LOCK_STALE_MS / 1000) - 10
        os.utime(self.lock_path, (long_ago, long_ago))

        with claude._oauth_refresh_lock(self.config_dir):
            self.assertTrue(os.path.isdir(self.lock_path))

        self.assertFalse(os.path.exists(self.lock_path))

    def make_stale(self):
        os.mkdir(self.lock_path)
        long_ago = time.time() - (claude.OAUTH_LOCK_STALE_MS / 1000) - 10
        os.utime(self.lock_path, (long_ago, long_ago))

    def test_a_lock_released_between_the_two_calls_is_taken_not_a_crash(self):
        """The holder let go in the moment between mkdir failing and the age
        check. What is left is a free lock to take, not an error to raise on
        the hook that happened to look just then."""
        os.mkdir(self.lock_path)
        real_getmtime = os.path.getmtime
        vanished = []

        def getmtime_already_gone(path, *arguments):
            if path == self.lock_path and not vanished:
                vanished.append(path)
                os.rmdir(path)
                raise FileNotFoundError(path)
            return real_getmtime(path, *arguments)

        with mock.patch("os.path.getmtime", getmtime_already_gone):
            with claude._oauth_refresh_lock(self.config_dir):
                self.assertTrue(os.path.isdir(self.lock_path))

        self.assertFalse(os.path.exists(self.lock_path))

    def test_losing_the_race_to_break_a_stale_lock_backs_off(self):
        """Another process broke the same lock first and now holds it. That
        must read as busy, not as a traceback."""
        self.make_stale()
        real_mkdir = os.mkdir

        def mkdir_taken(path, *arguments):
            if path == self.lock_path and os.path.exists(path):
                raise FileExistsError(path)
            if path == self.lock_path:
                real_mkdir(path)
                raise FileExistsError(path)
            return real_mkdir(path, *arguments)

        with mock.patch("os.mkdir", mkdir_taken):
            with self.assertRaises(RuntimeError):
                with claude._oauth_refresh_lock(self.config_dir):
                    self.fail("the loser must not also hold the lock")

    def test_a_lock_removed_by_someone_else_mid_break_is_not_a_crash(self):
        """The stale lock vanished between the check and the removal."""
        self.make_stale()
        real_rmdir = os.rmdir

        def rmdir_already_gone(path, *arguments):
            if path == self.lock_path:
                real_rmdir(path)
                raise FileNotFoundError(path)
            return real_rmdir(path, *arguments)

        with mock.patch("os.rmdir", rmdir_already_gone):
            with claude._oauth_refresh_lock(self.config_dir):
                self.assertTrue(os.path.isdir(self.lock_path))

    def test_a_slow_swap_cannot_outlive_its_own_lock(self):
        """A lock is judged by its mtime, so three slow keychain calls must not
        add up past the stale age, or Claude takes the lock mid-swap."""
        self.assertLess(
            3 * stores.SECURITY_TIMEOUT_SECONDS * 1000,
            claude.OAUTH_LOCK_STALE_MS,
            "a worst-case swap must stay inside the stale age",
        )

    def test_holding_the_lock_keeps_it_fresh(self):
        with claude._oauth_refresh_lock(self.config_dir) as renew:
            aged = time.time() - 30
            os.utime(self.lock_path, (aged, aged))

            renew()

            self.assertGreater(os.path.getmtime(self.lock_path), aged + 20)

    def test_the_lock_is_released_even_when_the_swap_fails(self):
        with self.assertRaises(ZeroDivisionError):
            with claude._oauth_refresh_lock(self.config_dir):
                raise ZeroDivisionError("a swap blew up")

        self.assertFalse(os.path.exists(self.lock_path), "a leaked lock blocks Claude itself")


class RotateTest(unittest.TestCase):
    """The only function that mutates credentials. Every refusal has to happen
    before the first write, and the lock has to cover park-then-install."""

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.accounts_dir = os.path.join(self.directory, "accounts")
        os.mkdir(self.accounts_dir)
        self.config_path = os.path.join(self.directory, ".claude.json")
        with open(self.config_path, "w") as handle:
            json.dump({"oauthAccount": {"accountUuid": "uuid-work"}, "projects": {}}, handle)

        self.write_account("uuid-work", {"name": "work", "oauthAccount": {"accountUuid": "uuid-work"}})
        self.write_account(
            "uuid-personal", {"name": "personal", "oauthAccount": {"accountUuid": "uuid-personal"}}
        )

        self.paths = claude.Paths(
            config_path=self.config_path,
            config_dir=self.directory,
            accounts_dir=self.accounts_dir,
        )
        self.store = FakeStore(live="LIVE-WORK", parked={"uuid-personal": "PARKED-PERSONAL"})

    def write_account(self, identifier, data):
        with open(os.path.join(self.accounts_dir, identifier + ".json"), "w") as handle:
            json.dump(data, handle)

    def read_account(self, identifier):
        with open(os.path.join(self.accounts_dir, identifier + ".json")) as handle:
            return json.load(handle)

    def run_rotate(self, snapshot=None):
        claude.rotate(self.paths, self.store, "uuid-work", "uuid-personal", snapshot)

    def test_it_refuses_an_arriving_login_that_is_signed_out(self):
        self.store.parked["uuid-personal"] = SIGNED_OUT

        with self.assertRaises(RuntimeError) as refused:
            self.run_rotate()

        self.assertIn("uuid-personal", str(refused.exception))
        self.assertEqual(self.store.events, [])
        self.assertEqual(self.store.live, "LIVE-WORK")

    def test_a_signed_out_live_login_does_not_replace_the_good_parked_copy(self):
        """The label says work, but Claude has signed work out. Parking that
        over the saved login throws away the one copy that still works."""
        good = _login()
        self.store.live = SIGNED_OUT
        self.store.parked["uuid-work"] = good
        self.store.parked["uuid-personal"] = _login(access="p")

        self.run_rotate()

        self.assertEqual(self.store.parked["uuid-work"], good)
        self.assertEqual(json.loads(self.store.live)["claudeAiOauth"]["accessToken"], "p")
        with open(self.config_path) as handle:
            self.assertEqual(json.load(handle)["oauthAccount"]["accountUuid"], "uuid-personal")

    def test_a_signed_out_live_login_is_still_parked_when_nothing_better_is_saved(self):
        self.store.live = SIGNED_OUT
        self.store.parked["uuid-personal"] = _login(access="p")

        self.run_rotate()

        self.assertEqual(self.store.parked["uuid-work"], SIGNED_OUT)

    def test_a_signed_out_live_login_does_not_replace_a_parked_copy_that_works_either_way(self):
        self.store.live = _login(refresh_expires_in_days=-2)
        good = _login(access="old")
        self.store.parked["uuid-work"] = good
        self.store.parked["uuid-personal"] = _login(access="p")

        self.run_rotate()

        self.assertEqual(self.store.parked["uuid-work"], good)

    def test_a_healthy_live_login_still_replaces_the_older_parked_copy(self):
        self.store.live = _login(access="fresh")
        self.store.parked["uuid-work"] = _login(access="stale")
        self.store.parked["uuid-personal"] = _login(access="p")

        self.run_rotate()

        self.assertEqual(json.loads(self.store.parked["uuid-work"])["claudeAiOauth"]["accessToken"], "fresh")

    WORK_EXPIRY = 2_500_000_000_000
    PERSONAL_EXPIRY = 2_500_500_000_000
    KEPT_WORK_EXPIRY = 2_500_000_000_000
    KEPT_PERSONAL_EXPIRY = 2_500_500_000_000

    def kept_copy_swap(self, die_at):
        """A signed-out work whose saved copy is good, swapped to personal and
        interrupted at `die_at`."""
        self.store.live = SIGNED_OUT
        self.good = _login(access="work-good", refresh_at=self.KEPT_WORK_EXPIRY)
        self.store.parked["uuid-work"] = self.good
        self.store.parked["uuid-personal"] = _login(access="personal", refresh_at=self.KEPT_PERSONAL_EXPIRY)
        if die_at == "before_write_live":
            with mock.patch.object(self.store, "write_live", side_effect=OSError("killed")):
                with self.assertRaises(OSError):
                    self.run_rotate()
        else:
            with mock.patch.object(claude, "_merge_oauth_account", side_effect=OSError("killed")):
                with self.assertRaises(OSError):
                    self.run_rotate()

    def test_a_kept_copy_survives_an_interruption_before_the_credential_moved(self):
        self.kept_copy_swap("before_write_live")

        self.run_rotate()

        self.assertEqual(self.store.parked["uuid-work"], self.good)
        self.assertEqual(json.loads(self.store.live)["claudeAiOauth"]["accessToken"], "personal")

    def test_a_kept_copy_survives_an_interruption_after_the_credential_moved(self):
        self.kept_copy_swap("after_write_live")

        self.run_rotate()

        self.assertEqual(self.store.parked["uuid-work"], self.good)
        with open(self.config_path) as handle:
            self.assertEqual(json.load(handle)["oauthAccount"]["accountUuid"], "uuid-personal")

    def test_a_refreshed_arrival_resumes_and_leaves_the_kept_copy_alone(self):
        """The swap did land and Claude refreshed the token before the retry.
        The refresh expiry tells it is still the arriving login."""
        self.kept_copy_swap("after_write_live")
        self.store.live = _login(access="personal-refreshed", refresh_at=self.KEPT_PERSONAL_EXPIRY + 5)

        self.run_rotate()

        self.assertEqual(self.store.parked["uuid-work"], self.good)
        self.assertEqual(json.loads(self.store.live)["claudeAiOauth"]["accessToken"], "personal-refreshed")
        with open(self.config_path) as handle:
            self.assertEqual(json.load(handle)["oauthAccount"]["accountUuid"], "uuid-personal")

    def test_signing_in_again_after_an_interruption_does_not_strand_every_later_swap(self):
        """Interrupted before the credential moved, then the person signs work
        in afresh. That login is work's own, so the next swap parks it and goes."""
        self.kept_copy_swap("before_write_live")
        signed_in_again = _login(access="work-new", refresh_at=self.KEPT_WORK_EXPIRY + 900_000_000)
        self.store.live = signed_in_again

        self.run_rotate()

        self.assertEqual(self.store.parked["uuid-work"], signed_in_again)
        self.assertEqual(json.loads(self.store.live)["claudeAiOauth"]["accessToken"], "personal")
        self.assertFalse(os.path.exists(os.path.join(self.accounts_dir, claude.SWAP_MARKER)))

    def test_enrolling_the_arriving_account_again_before_the_retry_does_not_lose_the_kept_copy(self):
        """The marker remembers the refresh expiry of the login it installed, so
        a new saved copy of that account does not make the live login look like
        someone else's."""
        self.kept_copy_swap("after_write_live")
        self.store.parked["uuid-personal"] = _login(
            access="personal-again", refresh_at=self.KEPT_PERSONAL_EXPIRY + 900_000_000
        )

        self.run_rotate()

        self.assertEqual(self.store.parked["uuid-work"], self.good)
        with open(self.config_path) as handle:
            self.assertEqual(json.load(handle)["oauthAccount"]["accountUuid"], "uuid-personal")

    def test_a_marker_without_the_arriving_expiry_falls_back_to_the_saved_copy(self):
        self.kept_copy_swap("after_write_live")
        marker = os.path.join(self.accounts_dir, claude.SWAP_MARKER)
        with open(marker) as handle:
            recorded = json.load(handle)
        recorded.pop("arrives", None)
        with open(marker, "w") as handle:
            json.dump(recorded, handle)
        self.store.live = _login(access="personal-refreshed", refresh_at=self.KEPT_PERSONAL_EXPIRY + 5)

        self.run_rotate()

        self.assertEqual(self.store.parked["uuid-work"], self.good)

    def test_an_interrupted_swap_is_finished_by_a_swap_to_another_account_when_the_saved_login_is_gone(self):
        """The arriving login did get installed, and its saved copy was
        removed. Another swap still writes the identity that goes with it."""
        self.write_account("uuid-third", {"name": "third", "oauthAccount": {"accountUuid": "uuid-third"}})
        self.store.parked["uuid-third"] = _login(access="third")
        self.kept_copy_swap("after_write_live")
        del self.store.parked["uuid-personal"]

        with self.assertRaises(RuntimeError) as finished:
            claude.rotate(self.paths, self.store, "uuid-work", "uuid-third", None)

        self.assertIn("Finished a swap to uuid-personal", str(finished.exception))
        with open(self.config_path) as handle:
            self.assertEqual(json.load(handle)["oauthAccount"]["accountUuid"], "uuid-personal")
        self.assertEqual(self.store.parked["uuid-work"], self.good)

    def test_an_arrival_with_an_expiry_no_date_holds_still_swaps(self):
        self.store.parked["uuid-personal"] = json.dumps(
            {"claudeAiOauth": {"accessToken": "p", "refreshTokenExpiresAt": 1e100}}
        )

        self.run_rotate()

        self.assertEqual(json.loads(self.store.live)["claudeAiOauth"]["accessToken"], "p")

    def test_a_live_login_that_cannot_be_told_apart_is_refused(self):
        """Without a refresh expiry on both sides there is no telling a refresh
        of the arrival from a new sign-in, so nothing is parked."""
        self.kept_copy_swap("after_write_live")
        self.store.live = _login(access="who-knows", refresh_expires_in_days=None)

        with self.assertRaises(RuntimeError):
            self.run_rotate()

        self.assertEqual(self.store.parked["uuid-work"], self.good)

    def test_finishing_an_interrupted_swap_is_not_blocked_by_a_lapsed_arrival(self):
        """The credential moved, then the arriving refresh lapsed while the
        identity was still unwritten. Finishing it must stay possible."""
        self.store.live = _login(access="work", refresh_at=self.WORK_EXPIRY)
        self.store.parked["uuid-personal"] = _login(access="personal", refresh_at=self.PERSONAL_EXPIRY)
        self.run_rotate_interrupted_after_the_credential_moved()
        lapsed = _login(access="personal", refresh_expires_in_days=-1)
        self.store.parked["uuid-personal"] = self.store.live = lapsed

        self.run_rotate()

        with open(self.config_path) as handle:
            self.assertEqual(json.load(handle)["oauthAccount"]["accountUuid"], "uuid-personal")

    def test_a_marker_from_before_copies_were_kept_still_resumes(self):
        """Markers written by 0.6.0 carry no such key."""
        self.run_rotate_interrupted_after_the_credential_moved()
        marker = os.path.join(self.accounts_dir, claude.SWAP_MARKER)
        with open(marker) as handle:
            recorded = json.load(handle)
        recorded.pop("kept", None)
        with open(marker, "w") as handle:
            json.dump(recorded, handle)

        self.run_rotate()

        self.assertEqual(self.store.parked["uuid-work"], "LIVE-WORK")

    def run_rotate_interrupted_after_the_credential_moved(self):
        with mock.patch.object(claude, "_merge_oauth_account", side_effect=OSError("killed")):
            with self.assertRaises(OSError):
                self.run_rotate()


    def mislabelled(self, live_expiry, live_access="live", personal_expiry=None):
        """The label says work, but the live login is personal's."""
        self.store.live = _login(access=live_access, refresh_at=live_expiry)
        self.store.parked["uuid-work"] = _login(access="work", refresh_at=self.WORK_EXPIRY)
        self.store.parked["uuid-personal"] = _login(
            access="personal", refresh_at=personal_expiry or self.PERSONAL_EXPIRY
        )

    def refused_for_a_mismatch(self):
        with self.assertRaises(RuntimeError) as refused:
            self.run_rotate()
        self.assertEqual(self.store.events, [])
        return str(refused.exception)

    def test_a_live_login_that_is_another_accounts_is_refused(self):
        self.mislabelled(self.PERSONAL_EXPIRY, live_access="personal")
        self.store.parked["uuid-personal"] = self.store.live

        message = self.refused_for_a_mismatch()

        self.assertIn("work", message)
        self.assertIn("personal", message)
        self.assertEqual(self.store.parked["uuid-work"], _login(access="work", refresh_at=self.WORK_EXPIRY))

    def test_a_refreshed_login_is_still_known_by_its_refresh_expiry(self):
        """Claude refreshes the access token, so the live copy stops matching
        the parked one. The refresh expiry moves by a few milliseconds."""
        self.mislabelled(self.PERSONAL_EXPIRY + 4, live_access="refreshed")

        self.assertIn("personal", self.refused_for_a_mismatch())

    def test_the_tolerance_is_a_second_each_way(self):
        for shift, refused in ((1000, True), (-1000, True), (1001, False), (-1001, False)):
            with self.subTest(shift=shift):
                self.store.events.clear()
                self.mislabelled(self.PERSONAL_EXPIRY + shift)
                if refused:
                    self.refused_for_a_mismatch()
                else:
                    self.run_rotate()
                    self.assertEqual(self.store.events[0][:2], ("write_parked", "uuid-work"))
                self.setUp()

    def test_a_live_login_matching_no_account_carries_on(self):
        self.mislabelled(2_450_000_000_000)

        self.run_rotate()

        self.assertEqual(self.store.events[0][:2], ("write_parked", "uuid-work"))

    def test_the_other_saved_logins_are_read_before_the_locks_are_taken(self):
        """Each keychain read can run to its timeout, and the locks count as
        abandoned after a minute."""
        self.write_account("uuid-third", {"name": "third", "oauthAccount": {"accountUuid": "uuid-third"}})
        self.mislabelled(2_450_000_000_000)
        self.store.parked["uuid-third"] = _login(access="third", refresh_at=2_460_000_000_000)
        held = []
        real = self.store.read_parked

        def spying(identifier):
            held.append((identifier, os.path.exists(self.config_path + ".lock")))
            return real(identifier)

        self.store.read_parked = spying

        self.run_rotate()

        self.assertIn(("uuid-third", False), held)
        self.assertNotIn(("uuid-third", True), held)

    def test_one_unreadable_saved_login_is_no_evidence_either_way(self):
        self.write_account("uuid-third", {"name": "third", "oauthAccount": {"accountUuid": "uuid-third"}})
        self.mislabelled(2_450_000_000_000)
        real = self.store.read_parked

        def failing(identifier):
            if identifier == "uuid-third":
                raise RuntimeError("The keychain did not answer within 15s")
            return real(identifier)

        self.store.read_parked = failing

        self.run_rotate()

        self.assertEqual(self.store.events[0][:2], ("write_parked", "uuid-work"))

    def test_an_unreadable_slot_does_not_hide_a_mismatch_with_a_readable_one(self):
        self.write_account("uuid-third", {"name": "third", "oauthAccount": {"accountUuid": "uuid-third"}})
        self.mislabelled(self.PERSONAL_EXPIRY + 1)
        real = self.store.read_parked

        def failing(identifier):
            if identifier == "uuid-third":
                raise RuntimeError("The keychain refused to read the credential")
            return real(identifier)

        self.store.read_parked = failing

        self.assertIn("personal", self.refused_for_a_mismatch())

    def test_a_mismatch_says_which_accounts_so_a_caller_can_tell_the_person(self):
        self.mislabelled(self.PERSONAL_EXPIRY)

        with self.assertRaises(claude.LabelMismatch) as refused:
            self.run_rotate()

        self.assertEqual((refused.exception.labelled, refused.exception.matched), ("uuid-work", "uuid-personal"))

    def set_label(self, identifier):
        with open(self.config_path) as handle:
            config = json.load(handle)
        config["oauthAccount"] = {"accountUuid": identifier}
        with open(self.config_path, "w") as handle:
            json.dump(config, handle)

    def test_a_label_that_changes_while_grazr_prepares_refuses_before_any_write(self):
        """`claude auth login` can switch the account between the read of the
        label and the locks. The next message decides afresh."""
        self.write_account("uuid-third", {"name": "third", "oauthAccount": {"accountUuid": "uuid-third"}})
        self.mislabelled(2_450_000_000_000)
        self.store.parked["uuid-third"] = _login(access="third", refresh_at=2_460_000_000_000)
        real = self.store.read_parked

        def switching(identifier):
            if identifier == "uuid-third":
                self.set_label("uuid-third")
            return real(identifier)

        self.store.read_parked = switching

        with self.assertRaises(RuntimeError) as refused:
            self.run_rotate()

        self.assertNotIsInstance(refused.exception, claude.LabelMismatch)
        self.assertIn("changed", str(refused.exception))
        self.assertEqual(self.store.events, [])

    def test_the_label_is_read_in_one_form_whatever_case_the_server_sent(self):
        self.set_label("ABCDEF00-1111-4222-8333-444444444444")

        self.assertEqual(claude.active_account(self.paths), "abcdef00-1111-4222-8333-444444444444")

    def test_a_marker_written_with_the_raw_form_still_matches(self):
        self.store.live = _login(access="work", refresh_at=self.WORK_EXPIRY)
        self.store.parked["uuid-personal"] = _login(access="personal", refresh_at=self.PERSONAL_EXPIRY)
        self.run_rotate_interrupted_after_the_credential_moved()
        marker = os.path.join(self.accounts_dir, claude.SWAP_MARKER)
        with open(marker) as handle:
            recorded = json.load(handle)
        recorded["active"] = recorded["active"].upper()
        recorded["next"] = recorded["next"].upper()
        with open(marker, "w") as handle:
            json.dump(recorded, handle)

        self.run_rotate()

        self.assertIn("work", self.store.parked["uuid-work"])
        with open(self.config_path) as handle:
            self.assertEqual(json.load(handle)["oauthAccount"]["accountUuid"], "uuid-personal")

    def test_an_unreadable_slot_for_the_account_an_interrupted_swap_installed_does_not_stop_the_resume(self):
        self.write_account("uuid-third", {"name": "third", "oauthAccount": {"accountUuid": "uuid-third"}})
        self.store.parked["uuid-third"] = _login(access="third")
        self.kept_copy_swap("after_write_live")
        real = self.store.read_parked

        def failing(identifier):
            if identifier == "uuid-personal":
                raise RuntimeError("The keychain did not answer within 15s")
            return real(identifier)

        self.store.read_parked = failing

        with self.assertRaises(RuntimeError) as finished:
            claude.rotate(self.paths, self.store, "uuid-work", "uuid-third", None)

        self.assertIn("Finished a swap to uuid-personal", str(finished.exception))

    def labelled_slot_unreadable(self):
        real = self.store.read_parked

        def failing(identifier):
            if identifier == "uuid-work":
                raise RuntimeError("The keychain refused to read the credential")
            return real(identifier)

        self.store.read_parked = failing

    def test_with_the_labelled_slot_unreadable_a_match_refuses_this_attempt_only(self):
        """The live login might be the labelled account's own, and parking it
        under another would be the very fault this check is for. A plain
        refusal, like a busy lock: the next message tries again."""
        self.store.live = _login(access="shared", refresh_at=self.PERSONAL_EXPIRY)
        self.store.parked["uuid-work"] = _login(access="a", refresh_at=self.PERSONAL_EXPIRY)
        self.store.parked["uuid-personal"] = _login(access="b", refresh_at=self.PERSONAL_EXPIRY)
        self.labelled_slot_unreadable()

        with self.assertRaises(RuntimeError) as refused:
            self.run_rotate()

        self.assertNotIsInstance(refused.exception, claude.LabelMismatch)
        self.assertIn("Could not read work's saved login", str(refused.exception))
        self.assertEqual(self.store.events, [])

    def test_with_the_labelled_slot_unreadable_and_no_match_it_carries_on(self):
        self.store.live = _login(access="live", refresh_at=2_450_000_000_000)
        self.store.parked["uuid-personal"] = _login(access="personal", refresh_at=self.PERSONAL_EXPIRY)
        self.labelled_slot_unreadable()

        self.run_rotate()

        self.assertEqual(self.store.events[0][:2], ("write_parked", "uuid-work"))

    def test_two_others_matching_while_the_labelled_slot_reads_fine_is_still_a_tie(self):
        self.write_account("uuid-third", {"name": "third", "oauthAccount": {"accountUuid": "uuid-third"}})
        self.mislabelled(self.PERSONAL_EXPIRY + 2)
        self.store.parked["uuid-third"] = _login(access="third", refresh_at=self.PERSONAL_EXPIRY - 2)

        note = claude.rotate(self.paths, self.store, "uuid-work", "uuid-personal", None)

        self.assertIn("Could not tell", note)

    def test_no_more_than_two_keychain_calls_run_between_renewals_of_the_locks(self):
        """A lock counts as abandoned after a minute and a call can take 15s,
        so a stretch of four would let Claude take it back."""
        self.store.live = SIGNED_OUT
        self.store.parked["uuid-work"] = _login(access="work-good", refresh_at=self.WORK_EXPIRY)
        self.store.parked["uuid-personal"] = _login(access="personal", refresh_at=self.PERSONAL_EXPIRY)
        with open(os.path.join(self.accounts_dir, claude.SWAP_MARKER), "w") as handle:
            json.dump({"active": "uuid-work", "next": "uuid-personal", "leaving": "stale"}, handle)
        calls, longest = [0], [0]

        for name in ("read_live", "read_parked", "write_parked", "write_live"):
            real = getattr(self.store, name)

            def counting(*args, _real=real, **kwargs):
                calls[0] += 1
                longest[0] = max(longest[0], calls[0])
                return _real(*args, **kwargs)

            setattr(self.store, name, counting)
        real_lock = claude._proper_lock

        @contextlib.contextmanager
        def counted_lock(path, stale_ms, busy_message):
            with real_lock(path, stale_ms, busy_message) as renew:
                calls[0] = 0

                def renewing():
                    calls[0] = 0
                    renew()
                yield renewing

        with mock.patch.object(claude, "_proper_lock", counted_lock):
            self.run_rotate()

        self.assertLessEqual(longest[0], 2)

    def test_a_live_login_with_no_refresh_expiry_carries_on(self):
        self.store.live = _login(access="live", refresh_expires_in_days=None)
        self.store.parked["uuid-personal"] = _login(access="personal")

        self.run_rotate()

        self.assertEqual(self.store.events[0][:2], ("write_parked", "uuid-work"))

    def test_the_labelled_accounts_own_refreshed_login_is_fine(self):
        self.store.live = _login(access="refreshed", refresh_at=self.WORK_EXPIRY + 3)
        self.store.parked["uuid-work"] = _login(access="work", refresh_at=self.WORK_EXPIRY)
        self.store.parked["uuid-personal"] = _login(access="personal", refresh_at=self.PERSONAL_EXPIRY)

        self.run_rotate()

        self.assertEqual(self.store.events[0][:2], ("write_parked", "uuid-work"))

    def test_a_live_login_that_two_other_accounts_match_is_not_guessed_at(self):
        """Carries on as before, and says it could not tell."""
        self.write_account("uuid-third", {"name": "third", "oauthAccount": {"accountUuid": "uuid-third"}})
        self.mislabelled(self.PERSONAL_EXPIRY + 2)
        self.store.parked["uuid-third"] = _login(access="third", refresh_at=self.PERSONAL_EXPIRY - 2)

        note = claude.rotate(self.paths, self.store, "uuid-work", "uuid-personal", None)

        self.assertEqual(self.store.events[0][:2], ("write_parked", "uuid-work"))
        self.assertIn("personal", note)
        self.assertIn("third", note)

    def test_two_signed_out_logins_are_not_the_same_login(self):
        self.store.live = SIGNED_OUT
        self.store.parked["uuid-personal"] = _login(access="personal")
        self.write_account("uuid-third", {"name": "third", "oauthAccount": {"accountUuid": "uuid-third"}})
        self.store.parked["uuid-third"] = SIGNED_OUT

        self.run_rotate()

        self.assertEqual(self.store.events[0][:2], ("write_parked", "uuid-work"))

    def test_a_refusal_never_carries_token_text(self):
        self.mislabelled(self.PERSONAL_EXPIRY + 1, live_access="SECRET-ACCESS")

        self.assertNotIn("SECRET", self.refused_for_a_mismatch())

    def test_the_resume_of_an_interrupted_swap_is_not_taken_for_a_mismatch(self):
        """Half way through, the live login legitimately belongs to the
        account arriving."""
        self.store.live = _login(access="work", refresh_at=self.WORK_EXPIRY)
        self.store.parked["uuid-personal"] = _login(access="personal", refresh_at=self.PERSONAL_EXPIRY)
        with mock.patch.object(claude, "_merge_oauth_account", side_effect=OSError("killed")):
            with self.assertRaises(OSError):
                self.run_rotate()
        self.assertIn("personal", self.store.live)

        self.run_rotate()

        self.assertIn("work", self.store.parked["uuid-work"])
        with open(self.config_path) as handle:
            self.assertEqual(json.load(handle)["oauthAccount"]["accountUuid"], "uuid-personal")

    def test_a_mismatch_with_no_marker_is_refused_before_the_marker_is_written(self):
        self.mislabelled(self.PERSONAL_EXPIRY)

        self.refused_for_a_mismatch()

        self.assertFalse(os.path.exists(os.path.join(self.accounts_dir, claude.SWAP_MARKER)))

    def test_it_parks_the_live_blob_before_installing_the_next(self):
        self.run_rotate()

        self.assertEqual(
            self.store.events,
            [("write_parked", "uuid-work", "LIVE-WORK"), ("write_live", "PARKED-PERSONAL")],
        )
        self.assertEqual(self.store.parked["uuid-work"], "LIVE-WORK")
        self.assertEqual(self.store.live, "PARKED-PERSONAL")

    def test_it_moves_the_identity_with_the_credential(self):
        self.run_rotate()

        with open(self.config_path) as handle:
            self.assertEqual(json.load(handle)["oauthAccount"], {"accountUuid": "uuid-personal"})

    def test_the_mcp_server_logins_survive_the_swap(self):
        """`mcpOAuth` sits beside the login in the same blob, one entry per MCP
        server, minted against that server and not against any Claude account.
        Installing the arriving blob whole signs the user out of every one."""
        self.store.live = json.dumps(
            {
                "claudeAiOauth": {"accessToken": "work-token"},
                "mcpOAuth": {"linear": {"accessToken": "mcp-token"}},
            }
        )
        self.store.parked["uuid-personal"] = json.dumps(
            {"claudeAiOauth": {"accessToken": "personal-token"}}
        )

        self.run_rotate()

        installed = json.loads(self.store.live)
        self.assertEqual(installed["claudeAiOauth"], {"accessToken": "personal-token"})
        self.assertEqual(
            installed.get("mcpOAuth"),
            {"linear": {"accessToken": "mcp-token"}},
            "the MCP logins belong to no account, so a swap must carry them over",
        )

    def test_it_reports_an_arriving_token_that_had_already_expired(self):
        """A parked token expires while it sits, and Claude refreshes it on the
        next request. That refresh fails if the refresh token was spent
        elsewhere, and then the account signs out with nothing in the log to
        explain it."""
        for expires_at, expected in ((0, True), ((time.time() + 3600) * 1000, False)):
            with self.subTest(expires_at=expires_at):
                self.set_label("uuid-work")
                self.store.parked["uuid-personal"] = json.dumps(
                    {"claudeAiOauth": {"accessToken": "tok", "expiresAt": expires_at}}
                )

                note = claude.rotate(
                    self.paths, self.store, "uuid-work", "uuid-personal", None
                )

                self.assertEqual(bool(note and "expired" in note), expected)

    def test_it_reports_when_the_refresh_behind_an_arriving_token_runs_out(self):
        """The refresh token is what turns a lapsed token back into a working
        one, so when a swap is followed by a sign-out, how much life it had
        left is the first thing worth knowing."""
        self.store.parked["uuid-personal"] = json.dumps({"claudeAiOauth": {
            "accessToken": "tok",
            "expiresAt": (time.time() + 3600) * 1000,
            "refreshTokenExpiresAt": datetime(2099, 10, 3, 12, tzinfo=timezone.utc).timestamp() * 1000,
        }})

        note = claude.rotate(self.paths, self.store, "uuid-work", "uuid-personal", None)

        shown = datetime(2099, 10, 3, 12, tzinfo=timezone.utc).astimezone().strftime("%Y-%m-%d")
        self.assertIn(shown, note)

    def test_a_credential_that_names_no_refresh_expiry_still_swaps(self):
        """Older parked credentials carry no such field, and a swap refused
        over a missing note would strand the pane on a spent account."""
        self.store.parked["uuid-personal"] = json.dumps(
            {"claudeAiOauth": {"accessToken": "tok"}}
        )

        claude.rotate(self.paths, self.store, "uuid-work", "uuid-personal", None)

        self.assertEqual(json.loads(self.store.live)["claudeAiOauth"]["accessToken"], "tok")

    def test_an_auth_setting_stops_the_swap_before_it_pretends_to_work(self):
        """Any of these puts Claude on API-key auth, so swapping the saved
        claude.ai login underneath one changes nothing while the log and the
        toast say it worked. The refusal names the setting to unset."""
        for settings in (
            {"apiKeyHelper": "/usr/local/bin/mint-key"},
            {"env": {"ANTHROPIC_API_KEY": "sk-ant-x"}},
            {"env": {"ANTHROPIC_AUTH_TOKEN": "tok"}},
        ):
            with self.subTest(settings=settings):
                with open(os.path.join(self.directory, "settings.json"), "w") as handle:
                    json.dump(settings, handle)

                with self.assertRaises(RuntimeError):
                    self.run_rotate()

                self.assertEqual(self.store.events, [])
                self.assertEqual(self.store.live, "LIVE-WORK")

    def test_the_mcp_logins_are_not_parked(self):
        """A parked copy of them is never read, since the carry takes the live
        ones on the way back in. And with enough MCP servers they push the
        keychain line past its limit, which refused every swap before anything
        had moved."""
        self.store.live = json.dumps(
            {
                "claudeAiOauth": {"accessToken": "work-token"},
                "mcpOAuth": {"linear": {"accessToken": "x" * 200}},
            }
        )
        self.store.parked["uuid-personal"] = json.dumps(
            {"claudeAiOauth": {"accessToken": "personal-token"}}
        )

        self.run_rotate()

        self.assertEqual(
            json.loads(self.store.parked["uuid-work"]), {"claudeAiOauth": {"accessToken": "work-token"}}
        )
        self.assertIn("mcpOAuth", json.loads(self.store.live))

    def test_an_account_scoped_key_does_not_follow_the_swap(self):
        """The other side of the allowlist: Claude's own logout drops this key,
        so it belongs to the account leaving and must not reach the one
        arriving."""
        self.store.live = json.dumps(
            {
                "claudeAiOauth": {"accessToken": "work-token"},
                "trustedDeviceToken": "device-work",
            }
        )
        self.store.parked["uuid-personal"] = json.dumps(
            {"claudeAiOauth": {"accessToken": "personal-token"}}
        )

        self.run_rotate()

        self.assertNotIn("trustedDeviceToken", json.loads(self.store.live))

    def test_a_failed_snapshot_write_leaves_no_debris(self):
        """The accounts directory is enumerated to find accounts, so litter here
        accumulates in the one place that must stay readable."""
        before = set(os.listdir(self.accounts_dir))

        with mock.patch.object(atomic.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                accounts.write(self.paths, "uuid-work", {"name": "work"})

        self.assertEqual(set(os.listdir(self.accounts_dir)), before)

    def test_a_swap_completes_with_no_reading_to_record(self):
        self.run_rotate(snapshot=None)

        self.assertEqual(self.store.live, "PARKED-PERSONAL")
        self.assertIsNone(self.read_account("uuid-work")["snapshot"])

    def test_a_retry_after_a_crash_keeps_the_outgoing_credential(self):
        """The arriving credential goes live with the outgoing account's MCP
        logins on it, so it no longer matches its parked copy. A retry that
        takes it for the outgoing account's parks it over the real one."""
        self.store.live = json.dumps(
            {"claudeAiOauth": {"accessToken": "work"}, "mcpOAuth": {"server": "token"}}
        )
        self.store.parked["uuid-personal"] = json.dumps({"claudeAiOauth": {"accessToken": "personal"}})
        with mock.patch.object(claude, "_merge_oauth_account", side_effect=OSError("died")):
            with self.assertRaises(OSError):
                self.run_rotate()

        self.run_rotate()

        self.assertEqual(json.loads(self.store.parked["uuid-work"])["claudeAiOauth"], {"accessToken": "work"})
        self.assertEqual(
            json.loads(self.store.live),
            {"claudeAiOauth": {"accessToken": "personal"}, "mcpOAuth": {"server": "token"}},
        )
        self.assertEqual(self.identity(), "uuid-personal")

    def identity(self):
        with open(self.config_path) as handle:
            return json.load(handle)["oauthAccount"]["accountUuid"]

    def crash_at(self, target):
        return mock.patch.object(claude, target, side_effect=OSError("died"))

    def test_a_crash_before_anything_moved_is_redone_whole(self):
        with self.crash_at("_merge_oauth_account"), \
                mock.patch.object(self.store, "write_parked", side_effect=OSError("died")):
            with self.assertRaises(OSError):
                self.run_rotate()

        self.run_rotate()

        self.assertEqual((self.store.parked["uuid-work"], self.store.live, self.identity()),
                         ("LIVE-WORK", "PARKED-PERSONAL", "uuid-personal"))

    def test_a_crash_between_parking_and_installing_is_redone_whole(self):
        with mock.patch.object(self.store, "write_live", side_effect=OSError("died")):
            with self.assertRaises(OSError):
                self.run_rotate()

        self.run_rotate()

        self.assertEqual((self.store.parked["uuid-work"], self.store.live, self.identity()),
                         ("LIVE-WORK", "PARKED-PERSONAL", "uuid-personal"))

    def test_a_credential_refreshed_after_the_crash_is_left_alone(self):
        """Live matches neither side, so nobody can say whose it is. Parking it
        over either account would be a guess with a credential at stake."""
        with self.crash_at("_merge_oauth_account"):
            with self.assertRaises(OSError):
                self.run_rotate()
        self.store.live = "PARKED-PERSONAL-REFRESHED"

        with self.assertRaises(RuntimeError) as refused:
            self.run_rotate()

        self.assertIn("interrupted", str(refused.exception))
        self.assertEqual((self.store.parked["uuid-work"], self.store.live, self.identity()),
                         ("LIVE-WORK", "PARKED-PERSONAL-REFRESHED", "uuid-work"))

    def test_an_interrupted_swap_to_another_account_is_finished_first(self):
        self.write_account("uuid-third", {"name": "third", "oauthAccount": {"accountUuid": "uuid-third"}})
        self.store.parked["uuid-third"] = "PARKED-THIRD"
        with self.crash_at("_merge_oauth_account"):
            with self.assertRaises(OSError):
                claude.rotate(self.paths, self.store, "uuid-work", "uuid-third", None)

        with self.assertRaises(RuntimeError) as refused:
            self.run_rotate()

        self.assertIn("third", str(refused.exception))
        self.assertEqual((self.store.parked["uuid-work"], self.store.live, self.identity()),
                         ("LIVE-WORK", "PARKED-THIRD", "uuid-third"))

    def test_a_marker_left_by_a_finished_swap_does_not_get_in_the_way(self):
        with mock.patch.object(claude, "_clear_swap_marker", lambda paths: None):
            self.run_rotate()
        self.store.live = "PARKED-PERSONAL"
        with open(self.config_path, "w") as handle:
            json.dump({"oauthAccount": {"accountUuid": "uuid-personal"}}, handle)

        claude.rotate(self.paths, self.store, "uuid-personal", "uuid-work", None)

        self.assertEqual((self.store.live, self.identity()), ("LIVE-WORK", "uuid-work"))

    def test_it_records_what_the_outgoing_account_had_left(self):
        spent = [limit(group="session", remaining=3)]

        self.run_rotate(snapshot=spent)

        stored = self.read_account("uuid-work")["snapshot"]
        self.assertEqual(accounts.snapshot_from_json(stored), spent)

    def test_an_account_that_was_never_parked_aborts_before_any_write(self):
        del self.store.parked["uuid-personal"]

        with self.assertRaises(RuntimeError):
            self.run_rotate()

        self.assertEqual(self.store.events, [])
        self.assertEqual(self.store.live, "LIVE-WORK")

    def test_a_retry_after_a_crash_mid_swap_does_not_park_the_wrong_blob(self):
        """If the process dies between the keychain swap and the identity write,
        ~/.claude.json is still self-consistent, so the next hook decides to
        rotate again. The retry must not park the arriving blob over the
        outgoing account's parked credential and lose it for good."""
        with mock.patch.object(claude, "_merge_oauth_account", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.run_rotate()

        self.assertEqual(self.store.live, "PARKED-PERSONAL")
        self.run_rotate()

        self.assertEqual(
            self.store.parked["uuid-work"],
            "LIVE-WORK",
            "the outgoing account's own credential must survive the retry",
        )

    def test_rotating_away_from_an_unenrolled_account_still_completes(self):
        """You can be logged into an account grazr never enrolled, and the swap
        still works, so it must not be lost to a traceback afterwards."""
        os.unlink(os.path.join(self.accounts_dir, "uuid-work.json"))

        self.run_rotate()

        self.assertEqual(self.store.live, "PARKED-PERSONAL")
        with open(self.config_path) as handle:
            self.assertEqual(json.load(handle)["oauthAccount"]["accountUuid"], "uuid-personal")

    def test_a_held_config_lock_aborts_before_any_credential_write(self):
        """The identity write is the last step but its lock is contended like
        any other, so it has to be held before the first mutation, not after."""
        os.mkdir(self.config_path + ".lock")

        with self.assertRaises(RuntimeError):
            self.run_rotate()

        self.assertEqual(self.store.events, [])
        self.assertEqual(self.store.live, "LIVE-WORK")

    def test_a_lock_held_by_claude_aborts_before_any_write(self):
        os.mkdir(os.path.join(self.directory, ".oauth_refresh.lock"))

        with self.assertRaises(RuntimeError):
            self.run_rotate()

        self.assertEqual(self.store.events, [])
        self.assertEqual(self.store.live, "LIVE-WORK")


class SnapshotRoundTripTest(unittest.TestCase):
    """A parked snapshot goes through JSON, so datetimes must survive it."""

    def test_limits_survive_a_round_trip(self):
        limits = [
            limit(group="session", remaining=12, kind="session"),
            limit(group="weekly", remaining=40, kind="weekly_scoped", scope="Fable", resets_at=None),
        ]

        restored = accounts.snapshot_from_json(json.loads(json.dumps(accounts.snapshot_to_json(limits))))

        self.assertEqual(restored, limits)

    def test_an_account_file_edited_by_hand_does_not_break_the_hook(self):
        """The account store is enumerated on the rotate path, so one bad file
        would otherwise take out rotation for every account."""
        for garbage in ("SNAPSHOT", 42, {"kind": "session"}, [{"nope": 1}]):
            with self.subTest(garbage=garbage):
                self.assertIsNone(accounts.snapshot_from_json(garbage))

    def test_never_parked_survives_a_round_trip(self):
        self.assertIsNone(accounts.snapshot_from_json(accounts.snapshot_to_json(None)))


class AccountLoadTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.accounts_dir = os.path.join(self.directory, "accounts")
        os.mkdir(self.accounts_dir)
        self.paths = claude.Paths(
            config_path=os.path.join(self.directory, ".claude.json"),
            config_dir=self.directory,
            accounts_dir=self.accounts_dir,
        )

    def write_account(self, identifier, data):
        with open(os.path.join(self.accounts_dir, identifier + ".json"), "w") as handle:
            json.dump(data, handle)

    def test_accounts_come_back_in_the_configured_preference_order(self):
        self.write_account("uuid-work", {"name": "work"})
        self.write_account("uuid-personal", {"name": "personal"})

        enrolled = accounts.load(self.paths, ["personal", "work"])

        self.assertEqual([account.name for account in enrolled], ["personal", "work"])
        self.assertEqual(enrolled[0].id, "uuid-personal")

    def test_a_record_of_the_wrong_shape_is_skipped_not_fatal(self):
        """Valid JSON is not a valid account. One odd file must not take the
        decision down for every account."""
        self.write_account("uuid-work", {"name": "work"})
        self.write_account("uuid-list", [])
        self.write_account("uuid-named-oddly", {"name": ["not", "a", "string"]})

        self.assertEqual([entry.name for entry in accounts.load(self.paths, [])], ["work"])

    def test_a_stored_reset_time_is_rounded_to_the_minute(self):
        """A record from before the rounding can carry a fraction of a second,
        and a reading of the same window must match it. Issue 7."""
        self.write_account("uuid-work", {"name": "work", "snapshot": [{
            "kind": "weekly_all", "scope": None, "group": "weekly", "remaining": 80,
            "resets_at": "2026-10-18T20:00:00.978278+00:00",
        }]})

        [work] = accounts.load(self.paths, [])

        self.assertEqual(work.snapshot[0].resets_at, datetime(2026, 10, 18, 20, tzinfo=timezone.utc))

    def test_a_snapshot_with_values_of_the_wrong_type_reads_as_never_parked(self):
        for snapshot in (
            [{"kind": "session", "scope": None, "group": "session", "remaining": "12", "resets_at": None}],
            [{"kind": "session", "scope": None, "group": "session", "remaining": True, "resets_at": None}],
            [{"kind": "session", "scope": None, "group": 7, "remaining": 12, "resets_at": None}],
            [{"kind": "session", "scope": None, "group": "session", "remaining": 12, "resets_at": 5}],
        ):
            with self.subTest(snapshot=snapshot):
                self.assertIsNone(accounts.snapshot_from_json(snapshot))

    def test_one_corrupt_account_file_does_not_hide_the_others(self):
        """The store is read whole on the rotate path, so a single bad file
        would otherwise stop rotation for every account."""
        self.write_account("uuid-work", {"name": "work"})
        with open(os.path.join(self.accounts_dir, "uuid-broken.json"), "w") as handle:
            handle.write("{not json at all")

        self.assertEqual([a.name for a in accounts.load(self.paths, [])], ["work"])

    def test_it_ignores_anything_that_is_not_an_account_file(self):
        """The directory also holds grazr's own atomic-write leftovers."""
        self.write_account("uuid-work", {"name": "work"})
        for debris in (".grazr-tmp123", "notes.txt", ".DS_Store"):
            with open(os.path.join(self.accounts_dir, debris), "w") as handle:
                handle.write("not an account")

        self.assertEqual([a.name for a in accounts.load(self.paths, [])], ["work"])

    def test_an_empty_preference_list_falls_back_to_every_enrolled_account(self):
        self.write_account("uuid-work", {"name": "work"})
        self.write_account("uuid-personal", {"name": "personal"})

        self.assertEqual(
            sorted(account.name for account in accounts.load(self.paths, [])),
            ["personal", "work"],
        )


class EnrolTest(unittest.TestCase):
    # Real uuids, because enrolment validates the shape Claude actually sends.
    WORK = "11111111-1111-4111-8111-111111111111"
    PERSONAL = "22222222-2222-4222-8222-222222222222"
    OTHER = "33333333-3333-4333-8333-333333333333"

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.accounts_dir = os.path.join(self.directory, "accounts")
        os.mkdir(self.accounts_dir)
        self.config_path = os.path.join(self.directory, ".claude.json")
        with open(self.config_path, "w") as handle:
            json.dump(
                {"oauthAccount": {"accountUuid": self.WORK, "emailAddress": "a@b.c"}}, handle
            )
        self.paths = claude.Paths(
            config_path=self.config_path,
            config_dir=self.directory,
            accounts_dir=self.accounts_dir,
        )
        self.store = FakeStore(live="LIVE-WORK")

    def run_enrol(self, name="work", source=None):
        return claude.enrol(self.paths, self.store, name, source)

    def test_it_parks_the_login_without_the_mcp_logins(self):
        self.store.live = json.dumps(
            {"claudeAiOauth": {"accessToken": "work-token"}, "mcpOAuth": {"linear": {"accessToken": "m"}}}
        )

        self.run_enrol()

        self.assertEqual(
            json.loads(self.store.parked[self.WORK]), {"claudeAiOauth": {"accessToken": "work-token"}}
        )

    def test_it_parks_the_live_credential_under_the_account_uuid(self):
        identifier = self.run_enrol()

        self.assertEqual(identifier, self.WORK)
        self.assertEqual(self.store.events, [("write_parked", self.WORK, "LIVE-WORK")])

    def test_it_records_the_identity_needed_to_rotate_back(self):
        self.run_enrol(name="work")

        with open(os.path.join(self.accounts_dir, self.WORK + ".json")) as handle:
            stored = json.load(handle)
        self.assertEqual(stored["name"], "work")
        self.assertEqual(stored["oauthAccount"]["accountUuid"], self.WORK)
        self.assertIsNone(stored["snapshot"])

    def test_reusing_a_name_is_refused_rather_than_hiding_an_account(self):
        """Accounts are looked up by display name, so a duplicate would make one
        of them permanently unreachable."""
        with open(os.path.join(self.accounts_dir, self.OTHER + ".json"), "w") as handle:
            json.dump({"name": "work", "oauthAccount": {"accountUuid": self.OTHER}}, handle)

        with self.assertRaises(RuntimeError):
            self.run_enrol(name="work")

        self.assertEqual(self.store.events, [], "nothing parked for a refused enrolment")

    def test_an_uppercase_uuid_is_accepted(self):
        """Some providers hand back uppercase. It is the same account."""
        with open(self.config_path, "w") as handle:
            json.dump({"oauthAccount": {"accountUuid": self.WORK.upper()}}, handle)

        self.assertEqual(self.run_enrol(), self.WORK)

    def test_an_account_id_that_is_not_a_uuid_is_refused(self):
        """The id comes from the server and becomes a filename, so it must not
        be able to point anywhere but the account store."""
        for bogus in ("../../evil", "a/b", "..", "", "  "):
            with self.subTest(bogus=bogus):
                with open(self.config_path, "w") as handle:
                    json.dump({"oauthAccount": {"accountUuid": bogus}}, handle)
                with self.assertRaises(RuntimeError):
                    self.run_enrol()
        self.assertEqual(self.store.events, [])

    def test_a_login_with_no_identity_yet_is_refused(self):
        """Without an accountUuid the credential would be parked under
        `grazr-None`, where the next enrolment would overwrite it."""
        with open(self.config_path, "w") as handle:
            json.dump({"oauthAccount": {}}, handle)

        with self.assertRaises(RuntimeError):
            self.run_enrol()

        self.assertEqual(self.store.events, [])

    def test_it_refuses_when_there_is_no_login_to_save(self):
        self.store.live = None

        with self.assertRaises(RuntimeError):
            self.run_enrol()

        self.assertEqual(os.listdir(self.accounts_dir), [], "no half-written account file")

    def test_discarding_a_throwaway_login_removes_its_credential_and_its_directory(self):
        """The isolated login is a real credential. Leaving it in the store
        after enrolment is a copy nobody is tracking."""
        isolated = os.path.join(self.directory, "enrol-tmp")
        os.mkdir(isolated)
        self.store.isolated[isolated] = "LIVE-THROWAWAY"

        removed = claude.discard_isolated_login(self.store, isolated)

        self.assertTrue(removed)
        self.assertEqual(self.store.isolated, {})
        self.assertFalse(os.path.exists(isolated))

    def test_the_directory_goes_even_when_the_store_cannot_delete(self):
        """Cleanup runs from a finally on paths where things are already going
        wrong, so it must not abandon half the job."""
        isolated = os.path.join(self.directory, "enrol-tmp")
        os.mkdir(isolated)
        self.store.discard_result = False

        removed = claude.discard_isolated_login(self.store, isolated)

        self.assertFalse(os.path.exists(isolated))
        self.assertFalse(removed, "a stranded credential must be reported, not hidden")

    def test_an_isolated_directory_is_read_instead_of_the_live_login(self):
        isolated = os.path.join(self.directory, "enrol-tmp")
        os.mkdir(isolated)
        with open(os.path.join(isolated, ".claude.json"), "w") as handle:
            json.dump({"oauthAccount": {"accountUuid": self.PERSONAL}}, handle)
        self.store.isolated[isolated] = "LIVE-PERSONAL"

        identifier = self.run_enrol(name="personal", source=isolated)

        self.assertEqual(identifier, self.PERSONAL)
        self.assertEqual(self.store.events, [("write_parked", self.PERSONAL, "LIVE-PERSONAL")])


class InteractiveExitTest(unittest.TestCase):
    """A popup pane owns the terminal, so every way out has to be quiet."""

    def read(self, text):
        stream = io.StringIO(text)
        stream.isatty = lambda: False
        return grazr.read_key(stream)

    def test_a_single_letter_is_taken_as_the_choice(self):
        self.assertEqual(self.read("S\n"), "s")

    def test_nothing_typed_reads_as_close(self):
        for text in ("\n", ""):
            with self.subTest(text=repr(text)):
                self.assertIn(self.read(text), grazr.CLOSE_KEYS)

    def test_escape_reads_as_close(self):
        self.assertIn(grazr.ESCAPE, grazr.CLOSE_KEYS)
        self.assertIn(self.read(grazr.ESCAPE), grazr.CLOSE_KEYS)

    def test_ctrl_c_and_ctrl_d_leave_no_traceback(self):
        for interrupt in (KeyboardInterrupt, EOFError):
            with self.subTest(interrupt=interrupt.__name__):
                with mock.patch.object(grazr, "enrol", side_effect=interrupt), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    code = grazr.main(["grazr.py", "enrol"])

                self.assertEqual(code, 130)
                self.assertIn("cancelled", out.getvalue())

    def test_a_refusal_is_one_line_rather_than_a_traceback(self):
        """A locked keychain or a busy lock is an expected refusal, and the
        message names the cause. A traceback in a pane names it too, but buries
        it under a stack nobody can act on."""
        refusal = RuntimeError("the keychain refused to read the credential: locked")
        with mock.patch.object(grazr, "status", side_effect=refusal), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = grazr.main(["grazr.py", "status"])

        self.assertEqual(code, 1)
        self.assertIn("keychain refused", out.getvalue())
        self.assertNotIn("Traceback", out.getvalue())

    def test_a_store_that_refuses_an_oversize_credential_is_one_line_too(self):
        """stores.py refuses a credential past the keychain's line length rather
        than letting security truncate the item. That refusal is a ValueError,
        and it reaches the hook on every turn end."""
        refusal = ValueError("credential for grazr-uuid needs a 5000 byte security line")
        with mock.patch.object(grazr, "status", side_effect=refusal), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = grazr.main(["grazr.py", "status"])

        self.assertEqual(code, 1)
        self.assertIn("security line", out.getvalue())
        self.assertNotIn("Traceback", out.getvalue())

    def test_a_missing_claude_cli_is_a_message_not_a_traceback(self):
        """Authentication is always Claude's own command, and a pane launched
        from a desktop session may not have it on PATH at all."""
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        paths = claude.Paths(
            config_path=os.path.join(directory, ".claude.json"),
            config_dir=directory,
            accounts_dir=os.path.join(directory, "accounts"),
        )
        os.mkdir(paths.accounts_dir)
        runtime = grazr.Runtime(
            paths=paths,
            store=FakeStore(),
            state_dir=directory,
            config=grazr.load_config(os.path.join(directory, "config.env")),
        )

        with mock.patch.object(grazr, "read_key", lambda: "l"), \
                mock.patch.object(subprocess, "run", side_effect=FileNotFoundError("claude")), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = grazr.enrol(runtime)

        self.assertEqual(code, 1)
        self.assertIn("claude", out.getvalue())
        self.assertIn("PATH", out.getvalue())

    def test_the_menu_says_how_to_leave(self):
        with mock.patch.object(grazr, "read_key", lambda: "q"), \
                mock.patch.object(grazr, "_paths", side_effect=AssertionError):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = grazr.enrol()

        self.assertEqual(code, 0, "closing on purpose is not a failure")
        self.assertIn("Esc", out.getvalue())


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.path = os.path.join(self.directory, "config.env")

    def write(self, text):
        with open(self.path, "w") as handle:
            handle.write(text)

    def test_it_reads_quotes_and_ignores_comments(self):
        self.write(
            "# how much to leave\n"
            "REMAINING_SESSION=15   # the 5-hour window\n"
            "REMAINING_WEEKLY=20\n"
            'ACCOUNTS="work personal"\n'
            "\n"
            "ENABLED=1\n"
            "DRY_RUN=0\n"
        )

        config = grazr.load_config(self.path)

        self.assertEqual(config.thresholds, {"session": 15, "weekly": 20})
        self.assertEqual(config.accounts, ["work", "personal"])
        self.assertTrue(config.enabled)
        self.assertFalse(config.dry_run)

    def test_a_missing_file_is_seeded_and_reads_back(self):
        config = grazr.load_config(self.path)

        self.assertTrue(os.path.exists(self.path))
        self.assertEqual(config, grazr.load_config(self.path))

    def test_an_unquoted_list_is_rejected_rather_than_half_read(self):
        """Keeping only the first name would halve the rotation pool."""
        self.write("ACCOUNTS=work personal\n")

        with self.assertRaises(ValueError) as raised:
            grazr.load_config(self.path)

        self.assertIn("ACCOUNTS", str(raised.exception))

    def test_spaces_around_the_equals_sign_are_accepted(self):
        self.write("REMAINING_SESSION = 15\nACCOUNTS = \"work personal\"\n")

        config = grazr.load_config(self.path)

        self.assertEqual(config.thresholds["session"], 15)
        self.assertEqual(config.accounts, ["work", "personal"])

    def test_the_same_key_twice_is_rejected(self):
        self.write("REMAINING_SESSION=15\nREMAINING_SESSION=20\nACCOUNTS=work\n")

        with self.assertRaises(ValueError):
            grazr.load_config(self.path)

    def test_a_threshold_outside_nought_to_a_hundred_is_rejected_by_name(self):
        self.write("REMAINING_SESSION=140\nREMAINING_WEEKLY=20\nACCOUNTS=work\n")

        with self.assertRaises(ValueError) as raised:
            grazr.load_config(self.path)

        self.assertIn("REMAINING_SESSION", str(raised.exception))

    def test_a_repeated_account_is_rejected(self):
        self.write('REMAINING_SESSION=15\nREMAINING_WEEKLY=20\nACCOUNTS="work work"\n')

        with self.assertRaises(ValueError):
            grazr.load_config(self.path)

    def test_a_flag_that_is_neither_nought_nor_one_is_rejected(self):
        for value in ("true", "yes", "2", ""):
            with self.subTest(value=value):
                self.write("ACCOUNTS=work\nENABLED=%s\n" % value)
                with self.assertRaises(ValueError):
                    grazr.load_config(self.path)

    def test_an_unknown_key_is_rejected_rather_than_silently_ignored(self):
        self.write("REMAINING_SESSION=15\nREMAINING_WEEKLY=20\nACCOUNTS=work\nREMAINING_MONTHLY=5\n")

        with self.assertRaises(ValueError) as raised:
            grazr.load_config(self.path)

        self.assertIn("REMAINING_MONTHLY", str(raised.exception))

    def test_an_account_can_set_thresholds_of_its_own(self):
        self.write(
            "REMAINING_SESSION=5\n"
            "REMAINING_WEEKLY=1\n"
            'ACCOUNTS="work other chat"\n'
            "REMAINING_SESSION_chat=20\n"
            "REMAINING_WEEKLY_chat=5   # kept for chat\n"
        )

        config = grazr.load_config(self.path)

        self.assertEqual(config.thresholds, {"session": 5, "weekly": 1})
        self.assertEqual(config.account_thresholds, {"chat": {"session": 20, "weekly": 5}})

    def test_no_thresholds_of_its_own_is_none_at_all(self):
        self.write('ACCOUNTS="work personal"\n')

        self.assertEqual(grazr.load_config(self.path).account_thresholds, {})

    def test_an_account_name_with_a_dot_or_a_dash_is_written_as_it_is(self):
        self.write(
            'ACCOUNTS="me.work side-gig"\n'
            "REMAINING_WEEKLY_me.work=5\n"
            "REMAINING_SESSION_side-gig=30\n"
        )

        config = grazr.load_config(self.path)

        self.assertEqual(
            config.account_thresholds, {"me.work": {"weekly": 5}, "side-gig": {"session": 30}}
        )

    def test_a_threshold_for_an_account_missing_from_accounts_is_rejected_by_name(self):
        """A misspelt name would be a reserve that never holds."""
        for key in ("REMAINING_WEEKLY_cht", "REMAINING_WEEKLY_Chat", "REMAINING_SESSION_"):
            with self.subTest(key=key):
                self.write('ACCOUNTS="work chat"\n%s=5\n' % key)

                with self.assertRaises(ValueError) as raised:
                    grazr.load_config(self.path)

                self.assertIn(key, str(raised.exception))
                self.assertIn("ACCOUNTS", str(raised.exception))

    def test_an_accounts_own_threshold_outside_nought_to_a_hundred_is_rejected_by_name(self):
        for value in ("140", "-1", "five", ""):
            with self.subTest(value=value):
                self.write('ACCOUNTS="chat"\nREMAINING_WEEKLY_chat=%s\n' % value)

                with self.assertRaises(ValueError) as raised:
                    grazr.load_config(self.path)

                self.assertIn("REMAINING_WEEKLY_chat", str(raised.exception))

    def test_the_return_margin_is_read_and_defaults_to_ten(self):
        self.write('ACCOUNTS="work"\n')
        self.assertEqual(grazr.load_config(self.path).return_margin, 10)

        self.write('ACCOUNTS="work"\nRETURN_MARGIN=2\n')
        self.assertEqual(grazr.load_config(self.path).return_margin, 2)

    def test_a_return_margin_outside_nought_to_fifty_is_rejected_by_name(self):
        for value in ("51", "-1", "two", ""):
            with self.subTest(value=value):
                self.write('ACCOUNTS="work"\nRETURN_MARGIN=%s\n' % value)

                with self.assertRaises(ValueError) as raised:
                    grazr.load_config(self.path)

                self.assertIn("RETURN_MARGIN", str(raised.exception))

    def test_the_return_margin_is_one_for_every_account(self):
        """It prices a swap, and a swap costs the same whichever account."""
        self.write('ACCOUNTS="work"\nRETURN_MARGIN_work=2\n')

        with self.assertRaises(ValueError) as raised:
            grazr.load_config(self.path)

        self.assertIn("RETURN_MARGIN_work", str(raised.exception))


class ThresholdDefaultTest(unittest.TestCase):
    """Readings arrive with every message, so the default needs no room for a
    reading that lags."""

    def test_the_session_default_is_fifteen_percent(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)

        config = grazr.load_config(os.path.join(directory, "config.env"))

        self.assertEqual(config.thresholds["session"], 15)

    def test_the_weekly_default_is_ten_percent(self):
        """Whatever is below the weekly threshold when the account is left
        expires unused at its reset, so the margin stays small."""
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)

        config = grazr.load_config(os.path.join(directory, "config.env"))

        self.assertEqual(config.thresholds["weekly"], 10)


class PathResolutionTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)

    def paths_on(self, mac, environment):
        with mock.patch.object(stores, "IS_MAC", mac), mock.patch.dict(
            os.environ, environment
        ):
            if "CLAUDE_CONFIG_DIR" not in environment:
                os.environ.pop("CLAUDE_CONFIG_DIR", None)
            return grazr._paths()

    def test_an_isolated_config_dir_gets_its_own_keychain_item(self):
        """Writing the identity to an isolated config while swapping the
        default keychain item would break both logins at once."""
        isolated = os.path.join(self.directory, "isolated")
        _, store, _ = self.paths_on(
            True, {"CLAUDE_CONFIG_DIR": isolated, "HERDR_PLUGIN_STATE_DIR": self.directory}
        )

        self.assertEqual(store.service, stores.service_name(isolated))
        self.assertNotEqual(store.service, stores.SERVICE)

    def test_the_ordinary_login_uses_the_unnamespaced_keychain_item(self):
        _, store, _ = self.paths_on(True, {"HERDR_PLUGIN_STATE_DIR": self.directory})

        self.assertEqual(store.service, stores.SERVICE)

    def test_off_mac_the_store_is_claude_s_own_credentials_file(self):
        _, store, _ = self.paths_on(False, {"HERDR_PLUGIN_STATE_DIR": self.directory})

        self.assertEqual(
            store.live_path, os.path.expanduser("~/.claude/.credentials.json")
        )
        self.assertEqual(store.parked_dir, os.path.join(self.directory, "credentials"))

    def test_off_mac_an_isolated_config_dir_keeps_its_own_credentials_file(self):
        isolated = os.path.join(self.directory, "isolated")
        _, store, _ = self.paths_on(
            False, {"CLAUDE_CONFIG_DIR": isolated, "HERDR_PLUGIN_STATE_DIR": self.directory}
        )

        self.assertEqual(store.live_path, os.path.join(isolated, ".credentials.json"))

    def test_an_isolated_config_dir_keeps_its_own_claude_json(self):
        """`CLAUDE_CONFIG_DIR=x claude` writes x/.claude.json, not ~/.claude.json."""
        isolated = os.path.join(self.directory, "isolated")
        with mock.patch.dict(
            os.environ, {"CLAUDE_CONFIG_DIR": isolated, "HERDR_PLUGIN_STATE_DIR": self.directory}
        ):
            paths, _, _ = grazr._paths()

        self.assertEqual(paths.config_path, os.path.join(isolated, ".claude.json"))
        self.assertEqual(paths.config_dir, isolated)

    def test_the_ordinary_login_uses_the_home_config(self):
        environment = {"HERDR_PLUGIN_STATE_DIR": self.directory}
        with mock.patch.dict(os.environ, environment, clear=False):
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
            paths, _, _ = grazr._paths()

        self.assertEqual(paths.config_path, os.path.expanduser("~/.claude.json"))


class PaneTagTest(unittest.TestCase):
    """The sidebar tag. Herdr shows it only where the user's own row names
    `$grazr`, so publishing it is all grazr can do about it."""

    def setUp(self):
        self.reported = []

    def spawn(self, argv, **kwargs):
        """Stands in for `herdr`, answering agent list and recording reports."""
        if argv[1:3] == ["agent", "list"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps(self.agents))
        if argv[1:3] == ["pane", "get"]:
            # The shape herdr 0.8.2 really answers with.
            offset = 12 if argv[3] in self.scrolled else 0
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {"result": {"pane": {"scroll": {"offset_from_bottom": offset}}}}
                ),
            )
        self.reported.append(argv)
        return SimpleNamespace(returncode=0, stdout="")

    def agent(self, pane_id, agent="claude", tag=None):
        tokens = {"other_plugin": "value"}
        if tag is not None:
            tokens["grazr"] = tag
        return {"agent": agent, "pane_id": pane_id, "tokens": tokens}

    def tag_all(self, agents, scrolled=()):
        self.agents = {"result": {"agents": agents}}
        self.scrolled = set(scrolled)
        with mock.patch.dict(os.environ, {"HERDR_BIN_PATH": "/usr/bin/herdr"}):
            grazr.tag_all("personal", spawn=self.spawn)
        return [argv[3] for argv in self.reported]

    def test_it_tags_a_pane_that_shows_another_account(self):
        self.assertEqual(self.tag_all([self.agent("w1:p1", tag="work")]), ["w1:p1"])

    def test_a_pane_already_showing_the_account_is_left_alone(self):
        """A rotation repaints every Claude pane at once. Only the ones that
        actually change are worth the call."""
        self.assertEqual(self.tag_all([self.agent("w1:p1", tag="personal")]), [])

    def test_a_pane_running_another_agent_is_never_tagged(self):
        """Codex and the rest spend no Claude account, so a tag on one would be
        a claim about an account it never touches."""
        self.assertEqual(self.tag_all([self.agent("w1:pB", agent="codex")]), [])

    def test_a_pane_you_have_scrolled_up_in_is_left_alone(self):
        """Herdr can snap a scrolled viewport back to the bottom when it
        repaints metadata. grazr's whole promise is that a pane you were not
        watching never shows that anything changed."""
        panes = [self.agent("w1:p1", tag="work"), self.agent("w2:p1", tag="work")]

        self.assertEqual(self.tag_all(panes, scrolled=["w1:p1"]), ["w2:p1"])

    def test_the_token_carries_the_account_name(self):
        self.tag_all([self.agent("w1:p1", tag="work")])

        self.assertIn("--token", self.reported[0])
        self.assertIn("grazr=personal", self.reported[0])


class AtomicWriteTest(unittest.TestCase):
    """Files several panes read with no lock between them."""

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.path = os.path.join(self.directory, "shared")
        with open(self.path, "w") as handle:
            handle.write("the old contents")

    def test_a_reader_never_finds_the_file_empty(self):
        """The point of the whole exercise: the old contents stand until the
        new ones are complete."""
        seen = []
        real_replace = os.replace

        with mock.patch.object(
            atomic.os, "replace",
            lambda source, target: seen.append(open(target).read()) or real_replace(source, target),
        ):
            atomic.write(self.path, "the new contents")

        self.assertEqual(seen, ["the old contents"])
        with open(self.path) as handle:
            self.assertEqual(handle.read(), "the new contents")

    def test_a_write_that_fails_leaves_nothing_behind(self):
        with mock.patch.object(atomic.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                atomic.write(self.path, "the new contents")

        self.assertEqual(os.listdir(self.directory), ["shared"])


class NotifyTest(unittest.TestCase):
    """`herdr notification show` exits 0 even when it shows nothing: toasts are
    off by default, a toast already on screen returns busy, and there is a rate
    limit. grazr must not mistake any of that for having told the user."""

    def notify(self, payload, herdr="/usr/bin/herdr"):
        recorded = {}

        def fake_subprocess(argv, capture_output, text=False, **kwargs):
            recorded["argv"] = argv
            return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

        with mock.patch.dict(os.environ, {"HERDR_BIN_PATH": herdr}):
            shown = grazr.notify("t", "b", spawn=fake_subprocess)
        return shown, recorded.get("argv")

    def test_a_shown_toast_reports_success(self):
        shown, argv = self.notify({"result": {"shown": True, "reason": "shown"}})

        self.assertTrue(shown)
        self.assertEqual(argv[:3], ["/usr/bin/herdr", "notification", "show"])
        # A swap changes which subscription you spend and drops Remote Control.
        self.assertEqual(argv[argv.index("--sound") + 1], "request")

    def test_a_suppressed_toast_reports_failure(self):
        for reason in ("disabled", "busy", "rate_limited", "no_foreground_client"):
            with self.subTest(reason=reason):
                shown, _ = self.notify({"result": {"shown": False, "reason": reason}})
                self.assertFalse(shown)

    def test_a_hanging_herdr_cli_does_not_hang_the_hook(self):
        def fake_subprocess(argv, **kwargs):
            self.assertTrue(kwargs.get("timeout"), "notify needs a timeout")
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

        with mock.patch.dict(os.environ, {"HERDR_BIN_PATH": "/usr/bin/herdr"}):
            self.assertFalse(grazr.notify("t", "b", spawn=fake_subprocess))

    def test_a_broken_herdr_binary_is_not_a_claim_of_success(self):
        def fake_subprocess(argv, **kwargs):
            raise OSError("no such file")

        with mock.patch.dict(os.environ, {"HERDR_BIN_PATH": "/usr/bin/herdr"}):
            self.assertFalse(grazr.notify("t", "b", spawn=fake_subprocess))

    def test_no_herdr_binary_is_not_a_claim_of_success(self):
        shown, argv = self.notify({"result": {"shown": True}}, herdr="")

        self.assertFalse(shown)
        self.assertIsNone(argv)


class ActOnDecisionTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.state_dir = os.path.join(self.directory, "state")
        os.mkdir(self.state_dir)
        self.paths = claude.Paths(
            config_path=os.path.join(self.directory, ".claude.json"),
            config_dir=self.directory,
            accounts_dir=self.directory,
        )
        self.store = FakeStore()
        self.rotations = []
        self.notices = []
        self.tags = []
        self.dry_run = False
        patch = mock.patch.object(grazr, "tag_all", lambda name: self.tags.append(name))
        patch.start()
        self.addCleanup(patch.stop)

    def record_notice(self, title, body):
        """Stands in for grazr.notify, which reports whether Herdr showed it."""
        self.notices.append(title)
        return True

    def runtime(self, dry_run=False):
        return grazr.Runtime(
            paths=self.paths,
            store=self.store,
            state_dir=self.state_dir,
            config=grazr.Config(
                thresholds=THRESHOLDS, accounts=[], enabled=True, dry_run=dry_run,
            ),
        )

    def act(self, decision, dry_run=False, limits=None, accounts=None, now=None):
        with mock.patch.object(
            claude, "rotate", lambda *arguments, **_: self.rotations.append(arguments)
        ), mock.patch.object(grazr, "notify", self.record_notice):
            return grazr.act_on(
                decision,
                self.runtime(dry_run),
                "uuid-work",
                limits or [],
                accounts or [],
                now or NOW,
            )

    def test_the_line_names_the_window_that_triggered_the_swap(self):
        limits = [limit(group="session", remaining=40), limit(group="weekly", remaining=19)]

        line = self.act(("rotate", "uuid-personal"), limits=limits)

        self.assertEqual(line, "Rotated uuid-work -> uuid-personal, weekly 19% < 20%")

    def test_a_swap_from_an_account_with_headroom_names_no_window(self):
        line = self.act(("rotate", "uuid-personal"), limits=[limit(group="weekly", remaining=60)])

        self.assertEqual(line, "Rotated uuid-work -> uuid-personal")

    def test_the_line_carries_what_the_swap_reported(self):
        """Only the swap sees the arriving credential."""
        with mock.patch.object(claude, "rotate", lambda *arguments, **_: ". Its token had expired"), \
                mock.patch.object(grazr, "notify", self.record_notice):
            line = grazr.act_on(
                ("rotate", "uuid-personal"), self.runtime(), "uuid-work", [], [], NOW
            )

        self.assertIn("Its token had expired", line)

    def test_staying_is_silent(self):
        self.act("stay")

        self.assertEqual((self.rotations, self.notices), ([], []))

    def test_rotating_swaps_and_says_so(self):
        self.act(("rotate", "uuid-personal"))

        self.assertEqual(len(self.rotations), 1)
        self.assertEqual(self.rotations[0][2:4], ("uuid-work", "uuid-personal"))
        self.assertEqual(len(self.notices), 1)

    def test_it_reports_the_names_you_chose_not_uuids(self):
        """You named these accounts at enrolment. A uuid fragment tells you
        nothing about which subscription you are now spending."""
        accounts = [account_named("work", "uuid-work"), account_named("personal", "uuid-personal")]

        line = self.act(("rotate", "uuid-personal"), accounts=accounts)

        self.assertIn("work", line)
        self.assertIn("personal", line)
        self.assertNotIn("uuid-", line)
        self.assertNotIn("uuid-", self.notices[0])

    def test_a_dry_run_decides_but_never_swaps(self):
        self.act(("rotate", "uuid-personal"), dry_run=True)

        self.assertEqual(self.rotations, [])

    def test_having_nothing_enrolled_says_so_and_points_at_the_fix(self):
        line = self.act("unenrolled")

        self.assertIn("Enrol", line)
        self.assertNotIn("spent", line)
        self.assertEqual(self.rotations, [])

    def test_exhaustion_is_announced_once_not_on_every_idle_pane(self):
        limits = [limit(group="session", remaining=0)]
        for _ in range(4):
            self.act("exhausted", limits=limits)

        self.assertEqual(len(self.notices), 1)

    def test_a_repeated_situation_stays_out_of_the_log_too(self):
        """Reached on every idle event of every pane, so one line and not
        hundreds."""
        limits = [limit(group="session", remaining=0)]

        first = self.act("exhausted", limits=limits)
        again = self.act("exhausted", limits=limits)

        self.assertTrue(first)
        self.assertIsNone(again)

    def test_the_log_line_does_not_depend_on_the_toast_appearing(self):
        """Toasts are off by default in Herdr, so the plugin log is the only
        record most users will have."""
        limits = [limit(group="session", remaining=0)]
        with mock.patch.object(grazr, "notify", lambda title, body: False):
            line = grazr.act_on(
                "exhausted", self.runtime(), "uuid-work", limits
            )

        self.assertIn("earliest reset", line or "")

    def test_a_toast_that_never_appeared_is_retried_once_the_wait_is_over(self):
        """A toast suppressed as busy or disabled was never seen. Marking it
        announced would mean the user is never told at all."""
        limits = [limit(group="session", remaining=0)]
        with mock.patch.object(grazr, "notify", lambda title, body: False):
            grazr.act_on("exhausted", self.runtime(), "uuid-work", limits, [], NOW)

        with mock.patch.object(grazr, "NOTICE_RETRY_SECONDS", 0):
            self.act("exhausted", limits=limits)

        self.assertEqual(len(self.notices), 1, "must announce again after a suppressed toast")

    def test_a_store_from_before_the_wait_is_retried_right_away(self):
        """It holds False for a toast never shown."""
        with open(os.path.join(self.state_dir, "notices.json"), "w") as handle:
            json.dump({"unenrolled": False}, handle)

        self.act("unenrolled")

        self.assertEqual(len(self.notices), 1)

    def test_a_suppressed_toast_waits_a_minute_before_the_next_try(self):
        """Each try spawns herdr. Toasts are off in Herdr by default, so a try
        on every message of every pane is a steady cost that never pays."""
        limits = [limit(group="session", remaining=0)]
        tries = []
        with mock.patch.object(grazr, "notify", lambda title, body: tries.append(title) and False):
            for _ in range(5):
                grazr.act_on("exhausted", self.runtime(), "uuid-work", limits)

        self.assertEqual(len(tries), 1)

    def test_a_rotation_clears_the_situation_it_resolved(self):
        """The marker is the dedupe key as well as the status line. Leaving
        "unenrolled" on it after a rotation means the day you really are out of
        accounts again, nobody is ever told."""
        first = self.act("unenrolled")
        self.act(("rotate", "uuid-personal"))
        again = self.act("unenrolled")

        self.assertTrue(first)
        self.assertTrue(again, "the situation is new again after a rotation")
        self.assertEqual(len(self.notices), 3)

    def test_two_open_situations_are_each_announced_once(self):
        """One slot for the last situation let two of them evict each other,
        and a pane got both toasts again on every message."""
        limits = [limit(group="session", remaining=0)]

        for _ in range(3):
            self.act("unenrolled")
            self.act("exhausted", limits=limits)

        self.assertEqual(len(self.notices), 2)

    def test_a_situation_another_pane_is_announcing_is_left_to_it(self):
        """Two panes reach the same new situation in the same second and read
        the store before either has written."""
        with grazr._file_lock(os.path.join(self.state_dir, "notices.lock")):
            line = self.act("unenrolled")

        self.assertEqual((line, self.notices), (None, []))

    def test_the_reset_it_names_covers_every_account_not_just_the_active_one(self):
        """When nothing has headroom, the useful answer is when the first
        account becomes usable, which may not be the one you are on."""
        active = [limit(group="session", remaining=0, resets_at=LATER)]
        others = [
            account_named("spent", "uuid-spent", snapshot=[
                limit(group="session", remaining=0, resets_at=SOONER)
            ])
        ]

        line = self.act("exhausted", limits=active, accounts=others)

        self.assertIn(clock(SOONER), line)

    def test_a_reset_already_in_the_past_is_not_announced(self):
        """Otherwise it says the wait ended hours ago."""
        limits = [
            limit(group="session", remaining=0, resets_at=EARLIER),
            limit(group="weekly", remaining=0, resets_at=LATER),
        ]

        line = self.act("exhausted", limits=limits, now=NOW)

        self.assertIn(clock(LATER), line)
        self.assertNotIn(clock(EARLIER), line)

    def test_an_account_is_free_only_when_its_last_blocking_window_resets(self):
        """Naming the first of two spent windows promises a wait that ends with
        the account still below threshold on the other one."""
        limits = [
            limit(group="weekly", remaining=0, resets_at=LATER),
            limit(group="session", remaining=0, resets_at=SOONER),
        ]

        line = self.act("exhausted", limits=limits)

        self.assertIn(clock(LATER), line)
        self.assertNotIn("+00:00", line, "a person reads a clock, not an ISO timestamp")

    def test_a_window_with_headroom_does_not_set_the_wait(self):
        """The session window reopening in an hour changes nothing while the
        weekly one is what holds every account back."""
        limits = [
            limit(group="session", remaining=90, resets_at=SOONER),
            limit(group="weekly", remaining=0, resets_at=LATER),
        ]

        line = self.act("exhausted", limits=limits)

        self.assertIn(clock(LATER), line)
        self.assertNotIn(clock(SOONER), line)

    def test_it_names_the_account_and_the_window_that_hold_the_wait(self):
        """A weekly wall and a 5-hour one are hours or days apart, and the line
        was the only place to learn which one you are sitting behind."""
        limits = [limit(group="weekly", remaining=0, resets_at=LATER)]

        line = self.act(
            "exhausted", limits=limits, accounts=[account_named("work", "uuid-work")]
        )

        self.assertIn("(work, weekly window)", line)

    def test_a_spent_window_with_no_reset_is_not_promised_away(self):
        """core counts a window with no reset time as spent until further
        notice. Naming the other window's reset would say the wait ends there,
        and it does not."""
        limits = [
            limit(group="session", remaining=0, resets_at=None),
            limit(group="weekly", remaining=0, resets_at=LATER),
        ]

        line = self.act("exhausted", limits=limits)

        self.assertIn("earliest reset unknown", line)

    def test_a_new_blocking_window_earns_a_fresh_announcement(self):
        """Same reset time, other window: the wait the user was told about is
        not the wait they are in."""
        self.act("exhausted", limits=[limit(group="session", remaining=0, resets_at=LATER)])
        self.act("exhausted", limits=[limit(group="weekly", remaining=0, resets_at=LATER)])

        self.assertEqual(len(self.notices), 2)

    def test_exhaustion_without_usable_limits_still_reports(self):
        for limits in (None, [], [limit(resets_at=None)]):
            with self.subTest(limits=limits):
                self.state_dir = tempfile.mkdtemp(dir=self.directory)
                self.assertIn("earliest reset", self.act("exhausted", limits=limits) or "")

    def test_a_new_reset_time_earns_a_fresh_announcement(self):
        self.act("exhausted", limits=[limit(group="session", remaining=0, resets_at=LATER)])
        self.act("exhausted", limits=[limit(group="session", remaining=0, resets_at=EARLIER)])

        self.assertEqual(len(self.notices), 2)


class EnrolledPairFixture(unittest.TestCase):
    """Two enrolled accounts, "work" active, in a state and config dir of their
    own. Shared by the hook and the manual swap."""

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.state_dir = os.path.join(self.directory, "state")
        self.claude_dir = os.path.join(self.directory, "claude")
        for made in (self.state_dir, self.claude_dir, os.path.join(self.state_dir, "accounts")):
            os.makedirs(made)
        self.write_login()
        for identifier, name in (("uuid-work", "work"), ("uuid-personal", "personal")):
            with open(os.path.join(self.state_dir, "accounts", identifier + ".json"), "w") as f:
                json.dump({"name": name, "oauthAccount": {"accountUuid": identifier}}, f)
        self.write_config('ACCOUNTS="work personal"\n')
        self.parked = {"uuid-work": _login(), "uuid-personal": _login()}
        self.rotations = []
        self.refusal = None
        self.notices = []
        self.tags = []
        self.lock_free_while_tagging = []

    def record_rotation(self, *arguments, **_):
        if getattr(self, "raises", None):
            raise self.raises
        if self.refusal:
            raise RuntimeError(self.refusal)
        self.rotations.append(arguments)

    def record_tag(self, name):
        """Notes whether the rotation lock was free while panes were tagged."""
        self.tags.append(name)
        with grazr._rotation_lock(self.state_dir) as free:
            self.lock_free_while_tagging.append(free)

    def write_config(self, text):
        with open(os.path.join(self.state_dir, "config.env"), "w") as handle:
            handle.write(text)

    def write_account_snapshot(self, identifier, remaining, resets_at=None):
        """Park a reading on an account so it counts as spent. The reset is in
        the future, or a lapsed window would read as headroom again."""
        path = os.path.join(self.state_dir, "accounts", identifier + ".json")
        with open(path) as handle:
            stored = json.load(handle)
        stored["snapshot"] = [{
            "kind": "session", "scope": None, "group": "session",
            "remaining": remaining,
            "resets_at": (resets_at or datetime.now(timezone.utc) + timedelta(hours=3)).isoformat(),
        }]
        with open(path, "w") as handle:
            json.dump(stored, handle)

    def write_below_readings(self, count, identifier="uuid-work"):
        path = os.path.join(self.state_dir, "accounts", identifier + ".json")
        with open(path) as handle:
            stored = json.load(handle)
        stored["below_readings"] = count
        with open(path, "w") as handle:
            json.dump(stored, handle)

    def write_login(self, account_uuid="uuid-work"):
        with open(os.path.join(self.claude_dir, ".claude.json"), "w") as handle:
            json.dump({"oauthAccount": {"accountUuid": account_uuid}}, handle)

    def invoke(self, entry, **environment):
        """Run an entry point against the fixture, recording rotations instead
        of performing them. Returns (exit code, what it printed)."""
        # Only what Herdr genuinely passes in the environment. Everything else
        # is handed over, so nothing here can reach the real keychain.
        environment.setdefault("HERDR_PANE_ID", "")
        printed = io.StringIO()

        with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(
            claude, "rotate", self.record_rotation
        ), mock.patch.object(
            grazr, "notify", lambda title, body: self.notices.append((title, body)) or True
        ), mock.patch.object(
            grazr, "tag_all", self.record_tag
        ), mock.patch.object(
            grazr, "tag_pane", lambda pane, name: self.tags.append((pane, name))
        ), contextlib.redirect_stdout(printed):
            return entry(self.runtime()), printed.getvalue()

    def runtime(self):
        """The sandbox an entry point is handed."""
        return grazr.Runtime(
            paths=claude.Paths(
                config_path=os.path.join(self.claude_dir, ".claude.json"),
                config_dir=self.claude_dir,
                accounts_dir=os.path.join(self.state_dir, "accounts"),
            ),
            store=FakeStore(parked=self.parked),
            state_dir=self.state_dir,
            config=grazr.load_config(os.path.join(self.state_dir, "config.env")),
        )


class TagTest(EnrolledPairFixture):
    def test_without_a_pane_of_its_own_it_tags_every_pane(self):
        """A Herdr action carries no pane id. That is the one you press after
        adding the sidebar row, when every open pane is still blank."""
        self.invoke(grazr.tag)

        self.assertEqual(self.tags, ["work"])

    def test_a_new_pane_is_tagged_with_the_account_it_will_spend(self):
        """Otherwise a pane opened between rotations sits untagged for hours."""
        self.invoke(grazr.tag, HERDR_PANE_ID="w9:p1")

        self.assertEqual(self.tags, [("w9:p1", "work")])

    def test_taking_the_lock_does_not_truncate_the_file(self):
        """A pane that loses the race must not have written to it on the way."""
        marker = os.path.join(self.state_dir, "rotate.lock")
        with open(marker, "w") as handle:
            handle.write("held by someone")

        with grazr._rotation_lock(self.state_dir):
            pass

        with open(marker) as handle:
            self.assertEqual(handle.read(), "held by someone")


class SwapTest(EnrolledPairFixture):
    """A swap the user asks for, from a Herdr key. The active account's headroom
    is not consulted; whether it wants to leave is the user's business."""

    def test_it_tags_the_panes_after_the_lock_is_let_go(self):
        """The manual swap holds the same lock, so it repaints the same way."""
        self.invoke(grazr.swap)

        self.assertEqual(self.tags, ["personal"])
        self.assertEqual(self.lock_free_while_tagging, [True])

    def test_swaps_off_a_healthy_account(self):
        code, printed = self.invoke(grazr.swap)

        self.assertEqual(code, 0)
        self.assertEqual(self.rotations[0][2:4], ("uuid-work", "uuid-personal"))
        self.assertIn("Rotated work -> personal", printed)

    def test_the_swap_is_logged_like_an_automatic_one(self):
        """Herdr's plugin log keeps a handful of entries, and it was the only
        record of a swap you asked for."""
        self.invoke(grazr.swap)

        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            self.assertIn("Rotated work -> personal", handle.read())

    def test_honours_dry_run(self):
        self.write_config('ACCOUNTS="work personal"\nDRY_RUN=1\n')

        code, printed = self.invoke(grazr.swap)

        self.assertEqual(code, 0)
        self.assertEqual(self.rotations, [])
        self.assertIn("DRY_RUN: would rotate work -> personal", printed)

    def test_ignores_the_enabled_flag_that_gates_the_hook(self):
        self.write_config('ACCOUNTS="work personal"\nENABLED=0\n')

        self.invoke(grazr.swap)

        self.assertEqual(len(self.rotations), 1)

    def test_nowhere_to_go_is_reported_not_swapped(self):
        """The user pressed a key and is looking at the screen, so a refusal
        that only reaches the plugin log looks like a key that does nothing."""
        self.write_config('ACCOUNTS="work"\n')

        code, printed = self.invoke(grazr.swap)

        self.assertEqual(code, 1)
        self.assertEqual(self.rotations, [])
        self.assertIn("Nothing to swap to", printed)
        self.assertEqual(len(self.notices), 1)
        self.assertIn("Nothing to swap to", self.notices[0][1])

    def test_nowhere_to_go_names_the_window_that_holds_it(self):
        """The refusal is on screen under the user's finger, so it carries the
        same answer the automatic line does: which window, and until when."""
        reset = (datetime.now(timezone.utc) + timedelta(hours=3)).replace(second=0, microsecond=0)
        self.write_account_snapshot("uuid-personal", remaining=0, resets_at=reset)

        code, printed = self.invoke(grazr.swap)

        self.assertEqual(code, 1)
        self.assertIn(clock(reset), printed)
        self.assertIn("(personal, session window)", printed)

    def test_the_account_you_are_on_is_not_offered_as_the_wait(self):
        """The key never swaps to the account it is on, so naming its reset
        promises a swap that is still refused when the time comes."""
        mine = datetime.now(timezone.utc) + timedelta(hours=1)
        theirs = datetime.now(timezone.utc) + timedelta(days=2)
        self.write_account_snapshot("uuid-work", remaining=0, resets_at=mine)
        self.write_account_snapshot("uuid-personal", remaining=0, resets_at=theirs)

        code, printed = self.invoke(grazr.swap)

        self.assertEqual(code, 1)
        self.assertIn("(personal, session window)", printed)
        self.assertNotIn(clock(mine), printed)

    def test_a_refusal_mid_swap_is_shown_like_having_nowhere_to_go(self):
        """A refusal raised mid-swap reached only the plugin log, so the key
        looked as if it did nothing."""
        self.refusal = "Claude is writing its config, so grazr is not swapping now"

        code, printed = self.invoke(grazr.swap)

        self.assertEqual(code, 1)
        self.assertIn("not swapping now", printed)
        self.assertEqual(len(self.notices), 1)
        self.assertIn("not swapping now", self.notices[0][1])

    def test_nowhere_to_go_names_the_earliest_reset(self):
        spent_until = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(second=0, microsecond=0)
        with open(os.path.join(self.state_dir, "accounts", "uuid-personal.json"), "w") as f:
            json.dump(
                {
                    "name": "personal",
                    "oauthAccount": {"accountUuid": "uuid-personal"},
                    "snapshot": [
                        {"kind": "session", "scope": None, "group": "session",
                         "remaining": 3, "resets_at": spent_until.isoformat()}
                    ],
                },
                f,
            )

        _, printed = self.invoke(grazr.swap)

        self.assertIn(clock(spent_until), printed)

    def test_a_pane_holding_the_rotation_lock_makes_it_wait_its_turn(self):
        held = open(os.path.join(self.state_dir, "rotate.lock"), "w")
        self.addCleanup(held.close)
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)

        code, printed = self.invoke(grazr.swap)

        self.assertEqual(code, 1)
        self.assertEqual(self.rotations, [])
        self.assertIn("Busy", printed)

    def enrol_spare(self):
        """A third account, enrolled but left out of ACCOUNTS."""
        with open(os.path.join(self.state_dir, "accounts", "uuid-spare.json"), "w") as f:
            json.dump({"name": "spare", "oauthAccount": {"accountUuid": "uuid-spare"}}, f)
        self.parked["uuid-spare"] = _login()

    def swap_to(self, target):
        return self.invoke(lambda runtime: grazr.swap(runtime, target=target))

    def test_a_named_account_is_the_one_it_moves_to(self):
        """A client that lets you pick the account, rather than grazr, needs a
        way to say which. ACCOUNTS order does not come into it."""
        self.enrol_spare()

        code, printed = self.swap_to("spare")

        self.assertEqual(code, 0)
        self.assertEqual(self.rotations[0][2:4], ("uuid-work", "uuid-spare"))
        self.assertIn("Rotated work -> spare", printed)
        self.assertEqual(self.tags, ["spare"])

    def reserve_on_personal(self, minutes):
        self.write_config('REMAINING_WEEKLY=2\nACCOUNTS="work personal"\nREMAINING_WEEKLY_personal=6\n')
        resets = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).replace(microsecond=0)
        with open(os.path.join(self.state_dir, "accounts", "uuid-personal.json"), "w") as f:
            json.dump(
                {
                    "name": "personal",
                    "oauthAccount": {"accountUuid": "uuid-personal"},
                    "snapshot": [
                        {"kind": "weekly_all", "scope": None, "group": "weekly",
                         "remaining": 5, "resets_at": resets.isoformat()}
                    ],
                },
                f,
            )

    def test_a_reserve_refuses_a_named_swap_until_the_weeks_last_hour(self):
        self.reserve_on_personal(minutes=120)
        code, printed = self.swap_to("personal")
        self.assertEqual(code, 1)
        self.assertEqual(self.rotations, [])
        self.assertIn("below your thresholds", printed)

    def test_a_reserve_is_free_to_spend_in_the_weeks_last_hour(self):
        self.reserve_on_personal(minutes=30)
        code, _ = self.swap_to("personal")
        self.assertEqual(code, 0)
        self.assertEqual(self.rotations[0][2:4], ("uuid-work", "uuid-personal"))

    def test_a_named_account_can_be_given_by_id(self):
        self.enrol_spare()

        self.swap_to("uuid-spare")

        self.assertEqual(self.rotations[0][2:4], ("uuid-work", "uuid-spare"))

    def test_a_named_account_below_its_thresholds_is_refused_like_the_key_would(self):
        """Moving there would last one message: the automatic path moves off a
        spent account at the next reading. Two swaps for nothing, so the named
        swap refuses as the key does, and says when the account frees up."""
        reset = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(second=0, microsecond=0)
        self.write_account_snapshot("uuid-personal", remaining=0, resets_at=reset)

        code, printed = self.swap_to("personal")

        self.assertEqual(code, 1)
        self.assertEqual(self.rotations, [])
        self.assertIn("personal is below your thresholds, earliest reset %s" % clock(reset), printed)

    def test_a_named_account_inside_a_reserve_of_its_own_is_refused(self):
        """30% left clears the global 15%, but personal keeps 40% for itself."""
        reset = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(second=0, microsecond=0)
        self.write_config('ACCOUNTS="work personal"\nREMAINING_SESSION_personal=40\n')
        self.write_account_snapshot("uuid-personal", remaining=30, resets_at=reset)

        code, printed = self.swap_to("personal")

        self.assertEqual(code, 1)
        self.assertEqual(self.rotations, [])
        self.assertIn(
            "personal is below your thresholds, earliest reset %s (personal, session window)"
            % clock(reset),
            printed,
        )

    def test_the_key_passes_over_an_account_inside_a_reserve_of_its_own(self):
        reset = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(second=0, microsecond=0)
        self.write_config('ACCOUNTS="work personal"\nREMAINING_SESSION_personal=40\n')
        self.write_account_snapshot("uuid-personal", remaining=30, resets_at=reset)

        code, printed = self.invoke(grazr.swap)

        self.assertEqual(code, 1)
        self.assertEqual(self.rotations, [])
        self.assertIn(
            "Nothing to swap to, earliest reset %s (personal, session window)" % clock(reset), printed
        )

    def test_a_name_nobody_enrolled_is_refused_on_screen(self):
        code, printed = self.swap_to("nobody")

        self.assertEqual(code, 1)
        self.assertEqual(self.rotations, [])
        self.assertIn("No enrolled account is named nobody", printed)
        self.assertEqual(len(self.notices), 1)

    def test_naming_the_account_you_are_on_swaps_nothing(self):
        code, printed = self.swap_to("work")

        self.assertEqual(code, 1)
        self.assertEqual(self.rotations, [])
        self.assertIn("Already on work", printed)

    def test_a_named_swap_honours_dry_run(self):
        self.write_config('ACCOUNTS="work personal"\nDRY_RUN=1\n')

        code, printed = self.swap_to("personal")

        self.assertEqual(code, 0)
        self.assertEqual(self.rotations, [])
        self.assertIn("DRY_RUN: would rotate work -> personal", printed)

    def test_the_command_line_hands_the_name_to_the_swap(self):
        with mock.patch.object(grazr, "swap", return_value=0) as swap:
            self.assertEqual(grazr.main(["grazr.py", "swap", "personal"]), 0)
            grazr.main(["grazr.py", "swap"])

        self.assertEqual(swap.call_args_list, [mock.call(target="personal"), mock.call()])


class RoundRobinTests(EnrolledPairFixture):
    """`swap_next` walks ACCOUNTS in order; `swap` keeps taking the first
    account with headroom."""

    def setUp(self):
        super().setUp()
        with open(os.path.join(self.state_dir, "accounts", "uuid-spare.json"), "w") as f:
            json.dump({"name": "spare", "oauthAccount": {"accountUuid": "uuid-spare"}}, f)
        self.parked["uuid-spare"] = _login()
        self.write_config('ACCOUNTS="work personal spare"\n')

    def targets(self):
        return [rotation[3] for rotation in self.rotations]

    def test_the_manifest_declares_both_actions(self):
        try:
            import tomllib
        except ModuleNotFoundError as error:
            if error.name != "tomllib":
                raise
            self.skipTest("tomllib is in the standard library from Python 3.11")

        with open(os.path.join(os.path.dirname(grazr.__file__), "herdr-plugin.toml"), "rb") as handle:
            actions = {entry["id"]: entry["command"] for entry in tomllib.load(handle)["actions"]}

        self.assertEqual(actions["swap"], ["python3", "grazr.py", "swap"])
        self.assertEqual(actions["swap_next"], ["python3", "grazr.py", "swap_next"])

    def test_both_entry_points_choose_differently_from_the_second_account(self):
        self.write_login("uuid-personal")

        self.invoke(grazr.swap)
        self.invoke(grazr.swap_next)

        self.assertEqual(self.targets(), ["uuid-work", "uuid-spare"])

    def test_three_presses_from_the_first_visit_b_c_a(self):
        for active in ("uuid-work", "uuid-personal", "uuid-spare"):
            self.write_login(active)
            code, _ = self.invoke(grazr.swap_next)
            self.assertEqual(code, 0)

        self.assertEqual(self.targets(), ["uuid-personal", "uuid-spare", "uuid-work"])

    def test_it_honours_dry_run_and_logs_like_swap(self):
        self.write_config('ACCOUNTS="work personal spare"\nDRY_RUN=1\n')

        code, printed = self.invoke(grazr.swap_next)

        self.assertEqual(code, 0)
        self.assertEqual(self.rotations, [])
        self.assertIn("DRY_RUN: would rotate work -> personal", printed)
        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            self.assertIn("DRY_RUN: would rotate work -> personal", handle.read())

    def test_it_toasts_the_rotation_like_swap(self):
        code, printed = self.invoke(grazr.swap_next)

        self.assertEqual(code, 0)
        self.assertIn("Rotated work -> personal", printed)
        self.assertEqual(self.tags, ["personal"])

    def test_it_waits_its_turn_on_the_rotation_lock(self):
        held = open(os.path.join(self.state_dir, "rotate.lock"), "w")
        self.addCleanup(held.close)
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)

        code, printed = self.invoke(grazr.swap_next)

        self.assertEqual(code, 1)
        self.assertEqual(self.rotations, [])
        self.assertIn("Busy", printed)

    def test_it_refuses_with_the_earliest_reset_when_nothing_is_eligible(self):
        reset = (datetime.now(timezone.utc) + timedelta(hours=3)).replace(second=0, microsecond=0)
        self.write_account_snapshot("uuid-personal", remaining=0, resets_at=reset)
        self.write_account_snapshot("uuid-spare", remaining=0, resets_at=reset + timedelta(hours=1))

        code, printed = self.invoke(grazr.swap_next)

        self.assertEqual(code, 1)
        self.assertEqual(self.rotations, [])
        self.assertIn("Nothing to swap to, earliest reset %s" % clock(reset), printed)

    def test_the_command_line_runs_swap_next(self):
        with mock.patch.object(grazr, "swap_next", return_value=0) as swap_next:
            self.assertEqual(grazr.main(["grazr.py", "swap_next"]), 0)

        swap_next.assert_called_once_with()


class StatuslineTest(EnrolledPairFixture):
    """grazr sits in Claude's status line, so it sees every message's reading
    and can move before the next one."""

    def setUp(self):
        super().setUp()
        # One low reading already on record, so a low one here is the second in
        # a row. The damping has tests of its own, below.
        self.write_below_readings(1)

    def payload(self, used, resets_at=None):
        return json.dumps({"rate_limits": {"five_hour": {
            "used_percentage": used, "resets_at": resets_at,
        }}})

    def run_statusline(self, payload):
        """The decision runs detached in real life; here it runs inline."""
        return self.invoke(
            lambda runtime: grazr.statusline(
                runtime, payload, detach=lambda: grazr.decide(runtime)
            )
        )

    def snapshot_of(self, identifier="uuid-work"):
        with open(os.path.join(self.state_dir, "accounts", identifier + ".json")) as handle:
            return {entry["group"]: entry["remaining"] for entry in json.load(handle)["snapshot"]}

    def test_one_low_reading_does_not_rotate_but_two_in_a_row_do(self):
        self.write_below_readings(0)

        self.run_statusline(self.payload(used=90))
        self.assertEqual(self.rotations, [])

        self.run_statusline(self.payload(used=91))
        self.assertEqual(self.rotations[0][2:4], ("uuid-work", "uuid-personal"))

    def test_a_reading_with_headroom_between_two_low_ones_ends_the_run(self):
        self.write_below_readings(0)

        first = datetime.now(timezone.utc) + timedelta(hours=3)
        for used, hours in ((90, 0), (10, 5), (92, 10)):
            self.run_statusline(self.payload(used=used, resets_at=int((first + timedelta(hours=hours)).timestamp())))

        self.assertEqual(self.rotations, [])

    def test_a_swap_clears_the_run_of_low_readings_on_the_account_it_installs(self):
        self.write_below_readings(1, "uuid-personal")

        accounts.mark_first_reading_due(
            claude.Paths(
                config_path=None, config_dir=self.claude_dir,
                accounts_dir=os.path.join(self.state_dir, "accounts"),
            ),
            "uuid-personal",
        )

        self.assertEqual(
            accounts.below_readings(
                claude.Paths(
                    config_path=None, config_dir=self.claude_dir,
                    accounts_dir=os.path.join(self.state_dir, "accounts"),
                ),
                "uuid-personal",
            ),
            0,
        )

    def test_a_higher_reading_in_the_same_window_is_not_recorded(self):
        """Usage in a window only goes up. A pane still on another login can
        land a higher figure on the active account, and it must not stand."""
        self.write_below_readings(0)
        window = int((datetime.now(timezone.utc) + timedelta(hours=3)).timestamp())

        self.run_statusline(self.payload(used=96, resets_at=window))
        self.run_statusline(self.payload(used=81, resets_at=window))

        self.assertEqual(self.snapshot_of(), {"session": 4})

    def test_a_new_window_is_recorded_whatever_the_old_one_showed(self):
        self.write_below_readings(0)
        window = datetime.now(timezone.utc) + timedelta(hours=3)

        self.run_statusline(self.payload(used=96, resets_at=int(window.timestamp())))
        self.run_statusline(self.payload(used=81, resets_at=int((window + timedelta(hours=5)).timestamp())))

        self.assertEqual(self.snapshot_of(), {"session": 19})

    def test_a_low_reading_rotates_before_the_next_message(self):
        self.run_statusline(self.payload(used=90))

        self.assertEqual(self.rotations[0][2:4], ("uuid-work", "uuid-personal"))

    def test_the_active_account_rotates_at_a_threshold_of_its_own(self):
        """30% left clears the global 15%, but work keeps 40% for itself, and
        the log names the threshold that moved it."""
        self.write_config('ACCOUNTS="work personal"\nREMAINING_SESSION_work=40\n')

        self.run_statusline(self.payload(used=70))

        self.assertEqual(self.rotations[0][2:4], ("uuid-work", "uuid-personal"))
        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            self.assertIn("Rotated work -> personal, session 30% < 40%", handle.read())

    def test_the_swap_runs_detached_from_a_status_line_claude_may_cancel(self):
        """Claude cancels a status-line command when the next update arrives,
        and a swap half made is the one thing worth avoiding."""
        started = []

        with mock.patch.object(grazr.subprocess, "Popen", lambda *a, **k: started.append((a, k))):
            self.invoke(lambda runtime: grazr.statusline(runtime, self.payload(used=90)))

        (argv,), keywords = started[0]
        self.assertEqual(argv[-1], "decide")
        self.assertTrue(keywords["start_new_session"])
        self.assertTrue(keywords["stderr"].name.startswith(self.state_dir), keywords["stderr"].name)
        self.assertEqual(self.rotations, [])

    def test_a_healthy_reading_is_recorded_and_nothing_else(self):
        self.run_statusline(self.payload(used=10))

        with open(os.path.join(self.state_dir, "accounts", "uuid-work.json")) as handle:
            recorded = json.load(handle)["snapshot"]
        self.assertEqual((self.rotations, recorded[0]["remaining"]), ([], 90))

    def test_the_status_line_configured_before_is_shown_unchanged(self):
        with open(os.path.join(self.state_dir, "statusline.previous.json"), "w") as handle:
            json.dump({"previous": {"type": "command", "command": "printf 'inner bar'"},
                       "shim": "python3 grazr.py statusline"}, handle)

        _, printed = self.run_statusline(self.payload(used=10))

        self.assertEqual(printed, "inner bar")

    def test_a_previous_status_line_that_calls_grazr_is_never_run(self):
        """An older connect step saved such a bar. Run, it would call this shim
        back on every message, without end."""
        with open(os.path.join(self.state_dir, "statusline.previous.json"), "w") as handle:
            json.dump({"previous": {"type": "command",
                                    "command": "printf 'bar'; python3 /x/grazr.py statusline"},
                       "shim": "python3 grazr.py statusline"}, handle)

        _, printed = self.run_statusline(self.payload(used=10))

        self.assertEqual(printed, "")

    def test_a_login_grazr_never_enrolled_says_once_why_it_does_not_rotate(self):
        """Its reading has no account file to go in, so the decision never sees
        it. Silence there looks like a rotation that should have happened."""
        os.unlink(os.path.join(self.state_dir, "accounts", "uuid-work.json"))

        for _ in range(2):
            self.run_statusline(self.payload(used=99))

        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            logged = handle.read()
        self.assertEqual(logged.count("not enrolled"), 1, logged)
        self.assertEqual(len(self.notices), 1)

    def test_the_status_screen_does_not_promise_rotation_from_a_login_never_enrolled(self):
        os.unlink(os.path.join(self.state_dir, "accounts", "uuid-work.json"))

        with mock.patch.object(grazr, "read_key", lambda: "q"):
            _, printed = self.invoke(grazr.status)

        self.assertIn("This login is not enrolled, so only a swap by hand moves off it", printed)

    def test_the_status_screen_shows_thresholds_an_account_sets_for_itself(self):
        """Only where they differ from the global ones, which head the screen."""
        self.write_config('ACCOUNTS="work personal"\nREMAINING_WEEKLY_personal=5\n')

        with mock.patch.object(grazr, "read_key", lambda: "q"):
            _, printed = self.invoke(grazr.status)

        rows = {
            line[2:].split()[0]: line
            for line in printed.splitlines()
            if line[2:].startswith(("work ", "personal "))
        }
        self.assertIn("thresholds: session 15% / weekly 10% remaining", printed)
        self.assertIn("own thresholds: session 15% / weekly 5%", rows["personal"])
        self.assertNotIn("own thresholds", rows["work"])

    def test_without_a_previous_status_line_the_bar_stays_empty(self):
        _, printed = self.run_statusline(self.payload(used=90))

        self.assertEqual(printed, "")

    def test_a_stale_pane_reading_cannot_hide_a_threshold_crossing(self):
        """An idle pane repeats old figures every minute. Between a low reading
        and the detached decision, a repeat must not put headroom back."""
        reset = int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp())
        for used in (90, 10):
            payload = self.payload(used=used, resets_at=reset)
            self.invoke(lambda runtime, p=payload: grazr.statusline(runtime, p, detach=lambda: None))

        self.invoke(grazr.decide)

        self.assertEqual(len(self.rotations), 1)

    def test_a_new_window_starts_the_record_afresh(self):
        now = datetime.now(timezone.utc)
        for used, reset in (
            (90, int((now + timedelta(minutes=1)).timestamp())),
            (10, int((now + timedelta(hours=5)).timestamp())),
        ):
            payload = self.payload(used=used, resets_at=reset)
            self.invoke(lambda runtime, p=payload: grazr.statusline(runtime, p, detach=lambda: None))

        self.invoke(grazr.decide)

        self.assertEqual(self.rotations, [])

    def test_a_fresh_week_hands_over_to_the_account_whose_week_ends_sooner(self):
        now = datetime.now(timezone.utc)
        path = os.path.join(self.state_dir, "accounts", "uuid-personal.json")
        with open(path) as handle:
            stored = json.load(handle)
        stored["snapshot"] = [{
            "kind": "weekly_all", "scope": None, "group": "weekly", "remaining": 40,
            "resets_at": (now + timedelta(days=2)).isoformat(),
        }]
        with open(path, "w") as handle:
            json.dump(stored, handle)
        payload = json.dumps({"rate_limits": {
            "five_hour": {"used_percentage": 10, "resets_at": int((now + timedelta(hours=4)).timestamp())},
            "seven_day": {"used_percentage": 2, "resets_at": int((now + timedelta(days=7)).timestamp())},
        }})

        self.run_statusline(payload)

        self.assertEqual(self.rotations[0][2:4], ("uuid-work", "uuid-personal"))
        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            logged = handle.read()
        self.assertIn("Rotated work -> personal, its week ends sooner", logged)

    def test_a_healthy_reading_still_goes_back_for_a_week_in_its_last_day(self):
        """The cheap check on every message must not skip this case."""
        now = datetime.now(timezone.utc)
        path = os.path.join(self.state_dir, "accounts", "uuid-personal.json")
        with open(path) as handle:
            stored = json.load(handle)
        stored["snapshot"] = [{
            "kind": "weekly_all", "scope": None, "group": "weekly", "remaining": 40,
            "resets_at": (now + timedelta(hours=6)).isoformat(),
        }]
        with open(path, "w") as handle:
            json.dump(stored, handle)
        payload = json.dumps({"rate_limits": {
            "five_hour": {"used_percentage": 10, "resets_at": int((now + timedelta(hours=4)).timestamp())},
            "seven_day": {"used_percentage": 59, "resets_at": int((now + timedelta(days=3)).timestamp())},
        }})

        self.run_statusline(payload)

        self.assertEqual(self.rotations[0][2:4], ("uuid-work", "uuid-personal"))

    def go_back_for_a_leftover(self, config):
        """personal's week ends in six hours with the weekly threshold plus 3
        left; work has room and a week that ends in three days."""
        self.write_config(config)
        now = datetime.now(timezone.utc)
        path = os.path.join(self.state_dir, "accounts", "uuid-personal.json")
        with open(path) as handle:
            stored = json.load(handle)
        stored["snapshot"] = [{
            "kind": "weekly_all", "scope": None, "group": "weekly", "remaining": 10 + 3,
            "resets_at": (now + timedelta(hours=6)).isoformat(),
        }]
        with open(path, "w") as handle:
            json.dump(stored, handle)
        self.run_statusline(json.dumps({"rate_limits": {
            "five_hour": {"used_percentage": 10, "resets_at": int((now + timedelta(hours=4)).timestamp())},
            "seven_day": {"used_percentage": 59, "resets_at": int((now + timedelta(days=3)).timestamp())},
        }}))

    def test_a_small_return_margin_goes_back_for_a_leftover_in_its_last_day(self):
        """The cheap check on every message has to use the margin too, or the
        decision that does would never run."""
        self.go_back_for_a_leftover('ACCOUNTS="work personal"\nRETURN_MARGIN=2\n')

        self.assertEqual(self.rotations[0][2:4], ("uuid-work", "uuid-personal"))
        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            self.assertIn("Rotated work -> personal, its week ends sooner", handle.read())

    def test_the_default_return_margin_leaves_three_points_to_expire(self):
        self.go_back_for_a_leftover('ACCOUNTS="work personal"\n')

        self.assertEqual(self.rotations, [])

    def test_the_first_reading_after_a_swap_logs_what_the_first_turn_cost(self):
        """The drop from what the account had when parked to its first reading
        is the price of a swap: a token refresh and a cold prompt cache."""
        self.run_statusline(self.payload(used=90))
        self.write_login("uuid-personal")

        self.run_statusline(self.payload(used=10))

        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            logged = handle.read()
        self.assertIn("First reading on personal after the swap: session 100% -> 90%", logged)

    def test_an_idle_pane_repeating_an_old_figure_is_not_the_first_reading(self):
        """A pane idle since early in the week repeats that week's figure every
        minute, and it can be the first payload to arrive after a swap. Only a
        reading that moves the record is a turn on the new account."""
        reset = int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp())
        self.write_account_snapshot("uuid-personal", 50, datetime.fromtimestamp(reset, timezone.utc))
        self.run_statusline(self.payload(used=90))
        self.write_login("uuid-personal")

        for used in (40, 55):
            self.run_statusline(self.payload(used=used, resets_at=reset))

        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            logged = handle.read()
        self.assertEqual(logged.count("First reading"), 1, logged)
        self.assertIn("First reading on personal after the swap: session 50% -> 45%", logged)

    def test_an_expired_window_the_payload_no_longer_carries_logs_what_it_had_left(self):
        """Claude drops a window from the payload the moment its reset passes,
        before the next window has arrived."""
        now = datetime.now(timezone.utc)
        self.write_account_snapshot("uuid-work", 40, now - timedelta(minutes=1))
        weekly_only = json.dumps({"rate_limits": {"seven_day": {
            "used_percentage": 30, "resets_at": int((now + timedelta(days=3)).timestamp()),
        }}})

        self.invoke(lambda runtime: grazr.statusline(runtime, weekly_only, detach=lambda: None))

        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            logged = handle.read()
        self.assertIn("work session window reset with 40% left", logged)

    def test_an_idle_pane_cannot_put_an_expired_window_back_on_record(self):
        """It repeats the old window every minute. Once dropped, that window
        must stay dropped, or its leftover would be logged again."""
        now = datetime.now(timezone.utc)
        expired = int((now - timedelta(minutes=1)).timestamp())
        self.write_account_snapshot("uuid-work", 40, datetime.fromtimestamp(expired, timezone.utc))
        weekly_only = json.dumps({"rate_limits": {"seven_day": {
            "used_percentage": 30, "resets_at": int((now + timedelta(days=3)).timestamp()),
        }}})

        for payload in (weekly_only, self.payload(used=60, resets_at=expired), weekly_only):
            self.invoke(lambda runtime, p=payload: grazr.statusline(runtime, p, detach=lambda: None))

        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            logged = handle.read()
        self.assertEqual(logged.count("window reset"), 1, logged)

    def test_a_payload_missing_a_window_is_not_the_first_reading_either(self):
        """Right after a swap the new account's session window is often gone
        from the payload, since it ran out while parked. The first turn is the
        reading that lowers a window or opens a new one."""
        now = datetime.now(timezone.utc)
        session_reset = int((now + timedelta(hours=1)).timestamp())
        weekly_reset = int((now + timedelta(days=3)).timestamp())
        path = os.path.join(self.state_dir, "accounts", "uuid-personal.json")
        with open(path) as handle:
            stored = json.load(handle)
        stored["snapshot"] = [
            {"kind": "session", "scope": None, "group": "session", "remaining": 50,
             "resets_at": datetime.fromtimestamp(session_reset, timezone.utc).isoformat()},
            {"kind": "weekly_all", "scope": None, "group": "weekly", "remaining": 60,
             "resets_at": datetime.fromtimestamp(weekly_reset, timezone.utc).isoformat()},
        ]
        with open(path, "w") as handle:
            json.dump(stored, handle)
        self.run_statusline(self.payload(used=90))
        self.write_login("uuid-personal")
        weekly_only = json.dumps({"rate_limits": {"seven_day": {
            "used_percentage": 40, "resets_at": weekly_reset,
        }}})

        self.run_statusline(weekly_only)
        self.run_statusline(self.payload(used=55, resets_at=session_reset))

        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            logged = handle.read()
        self.assertEqual(logged.count("First reading"), 1, logged)
        self.assertIn("First reading on personal after the swap: session 50% -> 45%", logged)

    def test_a_parked_account_logs_what_its_window_had_left_when_it_ran_out(self):
        """The parked account is the one grazr chose to leave, so its leftover
        is the number that says whether leaving was right. Once, not on every
        reading of the account you are on."""
        now = datetime.now(timezone.utc)
        self.write_account_snapshot("uuid-personal", 4, now - timedelta(minutes=1))

        for _ in range(2):
            self.run_statusline(self.payload(used=10, resets_at=int((now + timedelta(hours=4)).timestamp())))

        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            logged = handle.read()
        self.assertEqual(logged.count("personal session window reset with 4% left"), 1, logged)

    def test_two_panes_reporting_at_once_log_a_parked_leftover_once(self):
        """Every pane loads the accounts before it queues for the readings
        lock. The pane that loses the race must look at the parked account
        again inside the lock, or it logs what the winner already logged."""
        now = datetime.now(timezone.utc)
        self.write_account_snapshot("uuid-personal", 4, now - timedelta(minutes=1))
        payload = self.payload(used=10, resets_at=int((now + timedelta(hours=4)).timestamp()))
        loaded = threading.Event()
        real_load = accounts.load

        def load_then_signal(*args):
            result = real_load(*args)
            loaded.set()
            return result

        with mock.patch.object(accounts, "load", load_then_signal):
            with grazr._file_lock(os.path.join(self.state_dir, "readings.lock"), wait=True):
                loser = threading.Thread(target=self.run_statusline, args=(payload,))
                loser.start()
                self.assertTrue(loaded.wait(5))
                grazr._log(self.state_dir, now, "personal session window reset with 4% left")
                accounts.record_snapshot(self.runtime().paths, "uuid-personal", [])
            loser.join(5)

        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            logged = handle.read()
        self.assertEqual(logged.count("personal session window reset with 4% left"), 1, logged)

    def test_a_window_replaced_by_a_newer_one_logs_what_it_had_left(self):
        """What is left at a reset is lost, and how much that is decides
        whether the thresholds are right."""
        now = datetime.now(timezone.utc)
        for used, reset in (
            (60, int((now + timedelta(minutes=1)).timestamp())),
            (10, int((now + timedelta(hours=5)).timestamp())),
        ):
            payload = self.payload(used=used, resets_at=reset)
            self.invoke(lambda runtime, p=payload: grazr.statusline(runtime, p, detach=lambda: None))

        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            logged = handle.read()
        self.assertIn("work session window reset with 40% left", logged)

    def test_a_pane_still_on_an_older_window_cannot_replace_the_current_one(self):
        now = datetime.now(timezone.utc)
        for used, reset in (
            (99, int((now + timedelta(hours=1)).timestamp())),
            (20, int((now - timedelta(hours=4)).timestamp())),
        ):
            payload = self.payload(used=used, resets_at=reset)
            self.invoke(lambda runtime, p=payload: grazr.statusline(runtime, p, detach=lambda: None))

        self.invoke(grazr.decide)

        self.assertEqual(len(self.rotations), 1)

    def test_two_accounts_sharing_a_reset_time_still_rotate(self):
        """Reset times fall on ten-minute marks, so two accounts can share one.
        That alone must not make a reading look like the other account's."""
        shared = (datetime.now(timezone.utc) + timedelta(hours=3)).replace(second=0, microsecond=0)
        self.write_account_snapshot("uuid-personal", remaining=95, resets_at=shared)

        self.run_statusline(self.payload(used=99, resets_at=int(shared.timestamp())))

        self.assertEqual(self.rotations[0][2:4], ("uuid-work", "uuid-personal"))

    def test_a_payload_from_the_account_just_left_is_ignored(self):
        """A session makes its next request on the new account, but until then
        its status line still reports the one it left, under that window's
        reset time."""
        left_window = (datetime.now(timezone.utc) + timedelta(hours=3)).replace(second=0, microsecond=0)
        self.write_account_snapshot("uuid-personal", remaining=1, resets_at=left_window)

        self.run_statusline(self.payload(used=99, resets_at=int(left_window.timestamp())))

        with open(os.path.join(self.state_dir, "accounts", "uuid-work.json")) as handle:
            self.assertEqual((self.rotations, json.load(handle).get("snapshot")), ([], None))

    def test_a_leftover_reading_is_ignored_even_when_the_new_account_has_no_record(self):
        """An account whose record ran out while parked has no windows of its
        own to tell a leftover reading by, and the leftover can be a point
        under the parked copy. Until the new account's first reading proves
        it, a reading with the old account's windows is the old account's."""
        left_window = datetime.now(timezone.utc) + timedelta(hours=3)
        self.run_statusline(self.payload(used=86, resets_at=int(left_window.timestamp())))
        self.write_login("uuid-personal")

        self.run_statusline(self.payload(used=87, resets_at=int(left_window.timestamp())))

        with open(os.path.join(self.state_dir, "accounts", "uuid-personal.json")) as handle:
            self.assertIsNone(json.load(handle).get("snapshot"))
        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            self.assertNotIn("First reading", handle.read())

    def test_a_leftover_reading_lower_than_when_it_was_parked_is_still_ignored(self):
        """A leftover reading can show a shade less than grazr parked, when the
        last message before the swap ticked the old account down. Its reset time
        still tells whose it is, so headroom must not record it against the
        active account instead."""
        active_window = datetime.now(timezone.utc) + timedelta(hours=5)
        self.write_account_snapshot("uuid-work", remaining=80, resets_at=active_window)
        left_window = (datetime.now(timezone.utc) + timedelta(hours=3)).replace(second=0, microsecond=0)
        self.write_account_snapshot("uuid-personal", remaining=13, resets_at=left_window)

        self.run_statusline(self.payload(used=89, resets_at=int(left_window.timestamp())))

        with open(os.path.join(self.state_dir, "accounts", "uuid-work.json")) as handle:
            recorded = json.load(handle)["snapshot"]
        self.assertEqual((self.rotations, recorded[0]["remaining"]), ([], 80))

    def test_enabled_off_leaves_the_account_alone(self):
        self.write_config('ACCOUNTS="work personal"\nENABLED=0\n')

        self.run_statusline(self.payload(used=90))

        self.assertEqual(self.rotations, [])

    def test_a_label_mismatch_tells_the_person_once(self):
        """It stops every automatic swap until someone acts, so a log line
        alone would be found out by hitting the limit."""
        self.raises = claude.LabelMismatch("uuid-work", "work", "uuid-personal", "personal", "mismatch text")

        for _ in range(3):
            self.run_statusline(self.payload(used=90))

        self.assertEqual(len(self.notices), 1)
        self.assertIn("mismatch text", self.notices[0][1])
        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            self.assertEqual(handle.read().count("Not rotating"), 1)

    def test_the_mismatch_notice_returns_once_the_state_has_ended(self):
        """After a decision that finds no mismatch, the same pair mismatching
        again is news."""
        self.raises = claude.LabelMismatch("uuid-work", "work", "uuid-personal", "personal", "mismatch text")
        self.run_statusline(self.payload(used=90))
        self.raises = None
        self.run_statusline(self.payload(used=91))
        self.raises = claude.LabelMismatch("uuid-work", "work", "uuid-personal", "personal", "mismatch text")
        self.run_statusline(self.payload(used=92))

        titles = [title for title, _ in self.notices]
        self.assertEqual(titles.count("grazr: login does not match its label"), 2)

    def test_enrolling_an_unrelated_account_leaves_the_notice_alone(self):
        self.raises = claude.LabelMismatch("uuid-work", "work", "uuid-personal", "personal", "mismatch text")
        self.run_statusline(self.payload(used=90))
        runtime = self.runtime()

        with mock.patch.object(claude, "enrol", lambda *args, **_: "uuid-other"):
            grazr._enrol_between_rotations(runtime, "other", None)
        self.run_statusline(self.payload(used=91))

        self.assertEqual(len(self.notices), 1)

    def test_a_returning_mismatch_is_logged_even_after_its_old_line(self):
        self.raises = claude.LabelMismatch("uuid-work", "work", "uuid-personal", "personal", "mismatch text")
        self.run_statusline(self.payload(used=90))
        with mock.patch.object(claude, "enrol", lambda *args, **_: "uuid-work"):
            grazr._enrol_between_rotations(self.runtime(), "work", None)
        self.run_statusline(self.payload(used=91))

        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            self.assertEqual(handle.read().count("mismatch text"), 2)

    def test_enrolling_ends_the_mismatch_notice(self):
        self.raises = claude.LabelMismatch("uuid-work", "work", "uuid-personal", "personal", "mismatch text")
        self.run_statusline(self.payload(used=90))
        runtime = self.runtime()

        with mock.patch.object(claude, "enrol", lambda *args, **_: "uuid-work"):
            grazr._enrol_between_rotations(runtime, "work", None)
        self.run_statusline(self.payload(used=91))

        self.assertEqual(len(self.notices), 2)

    def test_the_mismatch_is_logged_once_whatever_lines_come_between(self):
        self.raises = claude.LabelMismatch("uuid-work", "work", "uuid-personal", "personal", "mismatch text")
        self.run_statusline(self.payload(used=90))
        grazr._log(self.state_dir, NOW, "Something else happened")
        self.run_statusline(self.payload(used=91))

        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            self.assertEqual(handle.read().count("mismatch text"), 1)

    def test_a_manual_swap_during_a_mismatch_shows_it_every_time_but_toasts_and_logs_once(self):
        self.raises = claude.LabelMismatch("uuid-work", "work", "uuid-personal", "personal", "mismatch text")

        outcomes = [self.invoke(grazr.swap) for _ in range(2)]

        self.assertEqual([code for code, _ in outcomes], [1, 1])
        for _, printed in outcomes:
            self.assertIn("mismatch text", printed)
        self.assertEqual(len(self.notices), 1)
        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            self.assertEqual(handle.read().count("mismatch text"), 1)

    def test_a_busy_lock_does_not_notify(self):
        self.refusal = "Claude is writing its config, so grazr is not swapping now"

        self.run_statusline(self.payload(used=90))

        self.assertEqual(self.notices, [])

    def test_the_decision_goes_to_the_log_since_stdout_is_the_bar(self):
        self.run_statusline(self.payload(used=90))

        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            self.assertIn("Rotated work -> personal", handle.read())

    def test_the_same_swap_twice_is_logged_twice(self):
        """Swaps run between the same two accounts, so the second reads exactly
        like the first. Dropping it leaves the log claiming one swap where
        there were many."""
        for _ in range(2):
            grazr._log(self.state_dir, NOW, "Rotated work -> personal")

        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            self.assertEqual(handle.read().count("Rotated work -> personal"), 2)

    def test_a_reading_with_no_account_records_the_sign_out(self):
        """Claude signing out is the one event grazr saw and threw away. In the
        log it sits under the swap that came before it."""
        os.remove(os.path.join(self.claude_dir, ".claude.json"))

        self.run_statusline(self.payload(used=10))

        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            self.assertIn("signed out", handle.read())

    def test_the_sign_out_is_recorded_once_not_on_every_message(self):
        os.remove(os.path.join(self.claude_dir, ".claude.json"))

        for _ in range(3):
            self.run_statusline(self.payload(used=10))

        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            self.assertEqual(handle.read().count("signed out"), 1)

    def test_a_refused_swap_is_logged_once_not_on_every_message(self):
        """A Claude lock that is busy is busy again on the next message of
        every pane, and the log is not the place to count them."""
        self.refusal = "Claude is writing its config, so grazr is not swapping now"

        for _ in range(3):
            self.run_statusline(self.payload(used=90))

        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            self.assertEqual(handle.read().count("Not rotating"), 1)

    def test_the_panes_are_tagged_after_the_lock_is_let_go(self):
        self.run_statusline(self.payload(used=90))

        self.assertEqual((self.tags, self.lock_free_while_tagging), (["personal"], [True]))

    def test_an_auth_setting_is_reported_once_not_on_every_message(self):
        """A settings.json auth key is a standing situation, not news on every
        message of every pane."""
        with open(os.path.join(self.claude_dir, "settings.json"), "w") as handle:
            json.dump({"env": {"ANTHROPIC_API_KEY": "sk-ant-x"}}, handle)

        self.run_statusline(self.payload(used=90))
        self.run_statusline(self.payload(used=90))

        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            logged = handle.read()
        self.assertEqual((logged.count("ANTHROPIC_API_KEY"), len(self.notices), self.rotations),
                         (1, 1, []))

    def test_a_payload_without_limits_is_reported_once(self):
        """A Claude release that renames the field would otherwise leave grazr
        blind in silence, until the next pane hits the wall."""
        for tokens in (512, 1024, 2048):
            self.run_statusline(json.dumps({"session_id": "s", "version": "9.9.9",
                                            "context_window": {"total_input_tokens": tokens}}))

        self.assertEqual(len(self.notices), 1)
        self.assertEqual(self.notices[0][0], "grazr: cannot read Claude's usage")
        self.assertIn("9.9.9", self.notices[0][1])

    def test_the_armed_sessions_live_in_a_file_named_for_the_status_line(self):
        payload = json.dumps({"session_id": "s1", "version": "9.9", "context_window": {"total_input_tokens": 5}})

        self.run_statusline(payload)

        self.assertTrue(os.path.exists(os.path.join(self.state_dir, "statusline.unreadable.json")))

    def test_a_first_turn_without_limits_only_arms_the_warning(self):
        """A completed turn can come back with no limits block for a turn right
        after a session resumes, so one on its own is not grazr going blind."""
        blind = json.dumps({"session_id": "s", "version": "9.9.9",
                            "context_window": {"total_input_tokens": 512}})

        self.run_statusline(blind)

        self.assertEqual(self.notices, [])

    def test_a_reading_with_limits_disarms_the_warning(self):
        """A reading that does carry limits proves the version can send them, so
        the gap before it must not be reported as usage grazr cannot read."""
        blind = json.dumps({"session_id": "s", "version": "9.9.9",
                            "context_window": {"total_input_tokens": 512}})
        reading = json.dumps({"session_id": "s", "version": "9.9.9",
                             "context_window": {"total_input_tokens": 512},
                             "rate_limits": {"five_hour": {"used_percentage": 10, "resets_at": None}}})

        self.run_statusline(blind)
        self.run_statusline(reading)
        self.run_statusline(blind)

        self.assertEqual(self.notices, [])

    def test_two_sessions_each_missing_once_do_not_warn(self):
        """At a weekly reset the usage block can be missing for a turn across
        several sessions at once. That is not the field going away, only one
        session missing across its own turns is, so two sessions missing once
        each stays quiet."""
        base = {"version": "9.9.9", "context_window": {"total_input_tokens": 512}}

        self.run_statusline(json.dumps({**base, "session_id": "a"}))
        self.run_statusline(json.dumps({**base, "session_id": "b"}))

        self.assertEqual(self.notices, [])

    def test_a_session_that_once_carried_limits_never_warns(self):
        """After a weekly reset Claude's payload carries no limits until the
        next request. A session that delivered limits before has proven the
        field name, so two misses there are not a renamed field."""
        reading = json.dumps({"session_id": "s", "version": "9.9.9",
                             "context_window": {"total_input_tokens": 512},
                             "rate_limits": {"five_hour": {"used_percentage": 10, "resets_at": None}}})
        blind = json.dumps({"session_id": "s", "version": "9.9.9",
                            "context_window": {"total_input_tokens": 512}})

        self.run_statusline(reading)
        self.run_statusline(blind)
        self.run_statusline(blind)

        self.assertEqual(self.notices, [])

    def test_one_session_missing_twice_still_warns(self):
        """A session that completes two turns and never once gets usage is the
        renamed-field case the warning exists for. The second turn shows in
        the token count."""
        for tokens in (512, 1024):
            self.run_statusline(json.dumps({"session_id": "a", "version": "9.9.9",
                                            "context_window": {"total_input_tokens": tokens}}))

        self.assertEqual(len(self.notices), 1)
        self.assertEqual(self.notices[0][0], "grazr: cannot read Claude's usage")

    def test_the_old_version_list_on_disk_is_read_as_empty(self):
        """0.3.3 stored a list of versions here. The session-keyed dict starts
        fresh rather than choking on the old shape."""
        with open(os.path.join(self.state_dir, "statusline.unreadable.json"), "w") as handle:
            json.dump(["9.9.9"], handle)
        blind = json.dumps({"session_id": "a", "version": "9.9.9",
                            "context_window": {"total_input_tokens": 512}})

        self.run_statusline(blind)

        self.assertEqual(self.notices, [])

    def test_a_rotation_does_not_bring_the_warning_back(self):
        """An idle pane that sends no limits re-runs the status line every
        minute, so a rotation that wiped its record brought the toast back
        seconds after every swap."""
        def spoken(tokens):
            return json.dumps({"session_id": "s", "version": "9.9.9",
                               "context_window": {"total_input_tokens": tokens}})

        self.run_statusline(spoken(512))
        self.run_statusline(spoken(1024))
        self.invoke(grazr.swap)
        self.run_statusline(spoken(2048))

        titles = [title for title, _ in self.notices]
        self.assertEqual(titles.count("grazr: cannot read Claude's usage"), 1)

    def test_a_resumed_session_repeating_its_payload_while_idle_never_warns(self):
        """A resumed session has tokens from its transcript but no limits until
        its first new request, and the idle refresh sends the same payload
        again and again. Only a payload with more tokens than the last miss
        shows a turn that came back without limits."""
        resumed = json.dumps({"session_id": "s", "version": "9.9.9",
                              "context_window": {"total_input_tokens": 512}})

        for _ in range(5):
            self.run_statusline(resumed)

        self.assertEqual(self.notices, [])

    def test_a_session_that_has_not_reached_the_api_yet_is_not_a_problem(self):
        fresh = {"session_id": "s", "version": "9.9.9",
                 "context_window": {"total_input_tokens": 0}}

        self.run_statusline(json.dumps(fresh))

        self.assertEqual(self.notices, [])

    def test_a_repeated_decision_is_logged_once(self):
        self.write_config('ACCOUNTS="work personal"\nDRY_RUN=1\n')

        self.run_statusline(self.payload(used=90))
        self.run_statusline(self.payload(used=90))

        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            self.assertEqual(handle.read().count("would rotate"), 1)

    def test_a_pane_that_loses_the_race_does_not_rotate_as_well(self):
        """Two panes cross the line on the same message. The loser must stay, or
        it parks over what the winner just wrote."""
        held = open(os.path.join(self.state_dir, "rotate.lock"), "w")
        self.addCleanup(held.close)
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)

        self.run_statusline(self.payload(used=90))

        self.assertEqual(self.rotations, [])


class ConnectTest(EnrolledPairFixture):
    """Connecting grazr to Claude's status line, from the enrol pane or the
    action, and noticing when it has come loose."""

    def settings(self):
        with open(os.path.join(self.claude_dir, "settings.json")) as handle:
            return json.load(handle)

    def test_install_bakes_grazrs_own_directories_into_the_command(self):
        """The status line runs in Claude's environment, not herdr's, so the
        command has to carry what herdr would have set."""
        _, printed = self.invoke(grazr.install)

        command = self.settings()["statusLine"]["command"]
        self.assertIn("HERDR_PLUGIN_STATE_DIR=%s" % shlex.quote(self.state_dir), command)
        self.assertTrue(command.endswith("grazr.py statusline"), command)
        self.assertIn("connected", printed)

    def test_uninstall_puts_the_settings_back(self):
        self.invoke(grazr.install)

        _, printed = self.invoke(grazr.uninstall)

        self.assertEqual(("statusLine" in self.settings(), "disconnected" in printed), (False, True))

    def test_a_pane_start_warns_once_while_the_status_line_is_not_grazrs(self):
        self.invoke(grazr.tag)
        self.invoke(grazr.tag)

        self.assertEqual([title for title, _ in self.notices], ["grazr: status line not connected"])

    def test_a_pane_start_moves_a_shim_from_another_checkout_to_this_one(self):
        """Herdr builds every install in a new directory and removes the old
        one later. A shim written from the old one runs old code, then nothing,
        and only a command Herdr runs knows where the new one is."""
        with open(os.path.join(self.claude_dir, "settings.json"), "w") as handle:
            json.dump({"statusLine": {"type": "command", "refreshInterval": 30,
                                      "command": "python3 /old/grazr.py statusline"}}, handle)
        with open(os.path.join(self.state_dir, "statusline.previous.json"), "w") as handle:
            json.dump({"previous": {"type": "command", "command": "my-bar"},
                       "shim": "python3 /old/grazr.py statusline"}, handle)

        self.invoke(grazr.tag)

        command = self.settings()["statusLine"]["command"]
        self.assertTrue(command.endswith(shlex.quote(os.path.abspath(grazr.__file__)) + " statusline"), command)
        with open(os.path.join(self.state_dir, "statusline.previous.json")) as handle:
            self.assertEqual(json.load(handle)["previous"]["command"], "my-bar")
        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            self.assertIn("Status line pointed at another checkout, moved to this one", handle.read())
        self.assertEqual(self.notices, [])

    def test_a_pane_start_is_quiet_once_connected(self):
        self.invoke(grazr.install)

        self.invoke(grazr.tag)

        self.assertEqual(self.notices, [])

    def test_enrolling_connects_the_status_line(self):
        with mock.patch.object(claude, "enrol", lambda *arguments, **_: "uuid-third"), \
             mock.patch("builtins.input", lambda prompt: "third"):
            _, printed = self.invoke(lambda runtime: grazr._enrol_from(runtime, None))

        self.assertEqual(("statusLine" in self.settings(), "connected" in printed), (True, True))

    def test_saving_the_live_login_waits_out_a_rotation(self):
        """A swap between reading the credential and reading the identity would
        park one account's credential under the other's name."""
        held = open(os.path.join(self.state_dir, "rotate.lock"), "w")
        self.addCleanup(held.close)
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        enrolled = []

        with mock.patch.object(claude, "enrol", lambda *arguments, **_: enrolled.append(arguments)), \
             mock.patch("builtins.input", lambda prompt: "third"):
            code, printed = self.invoke(lambda runtime: grazr._enrol_from(runtime, None))

        self.assertEqual((code, enrolled), (1, []))
        self.assertIn("Busy", printed)


# Captured from Claude Code 2.1.261, trimmed to the fields around the limits.
REAL_PAYLOAD = json.dumps({
    "session_id": "e3aa5c38-bb78-4744-ae67-0a06b91eab0d",
    "version": "2.1.261",
    "model": {"id": "claude-fable-5-1", "display_name": "Fable 5.1"},
    "context_window": {"context_window_size": 1000000, "used_percentage": 23},
    "rate_limits": {
        "five_hour": {"used_percentage": 27, "resets_at": 1788719400},
        "seven_day": {"used_percentage": 48, "resets_at": 1788793200},
    },
})


class StatuslinePayloadTest(unittest.TestCase):
    """What Claude hands its status line after every message, read into the
    limits grazr decides on."""

    def payload(self, **rate_limits):
        return json.dumps({"session_id": "s", "rate_limits": rate_limits})

    def test_it_reads_the_payload_claude_really_sends(self):
        limits = claude.statusline_limits(REAL_PAYLOAD)

        self.assertEqual(
            [(entry.group, entry.remaining, entry.resets_at.isoformat()) for entry in limits],
            [("session", 73, "2026-09-06T18:30:00+00:00"),
             ("weekly", 52, "2026-09-07T15:00:00+00:00")],
        )

    def test_used_percent_becomes_remaining_headroom_per_window(self):
        limits = claude.statusline_limits(self.payload(
            five_hour={"used_percentage": 71, "resets_at": int(LATER.timestamp())},
            seven_day={"used_percentage": 46, "resets_at": int(SOONER.timestamp())},
        ))

        self.assertEqual(
            [(entry.group, entry.remaining, entry.resets_at) for entry in limits],
            [("session", 29, LATER), ("weekly", 54, SOONER)],
        )

    def test_usage_past_the_limit_reads_as_nothing_left_not_a_negative(self):
        limits = claude.statusline_limits(
            self.payload(five_hour={"used_percentage": 102, "resets_at": None})
        )

        self.assertEqual(limits[0].remaining, 0)

    def test_a_window_claude_leaves_out_is_left_out(self):
        limits = claude.statusline_limits(
            self.payload(seven_day={"used_percentage": 10, "resets_at": None})
        )

        self.assertEqual([(entry.group, entry.resets_at) for entry in limits], [("weekly", None)])

    def test_a_reset_time_is_rounded_to_the_minute(self):
        """Some builds of Claude send the reset with a fraction of a second
        that drifts between payloads. A window is told by its reset time, so
        two readings of one window must land on the same time. Issue 7."""
        noon = datetime(2026, 10, 20, 12, tzinfo=timezone.utc)
        limits = claude.statusline_limits(self.payload(
            five_hour={"used_percentage": 10, "resets_at": noon.timestamp() - 0.03},
            seven_day={"used_percentage": 10, "resets_at": noon.timestamp() + 0.978278},
        ))

        self.assertEqual([entry.resets_at for entry in limits], [noon, noon])

    def test_a_payload_without_limits_is_none(self):
        self.assertIsNone(claude.statusline_limits(json.dumps({"session_id": "s"})))
        self.assertIsNone(claude.statusline_limits("not json"))

    def readings(self, limits):
        return [(entry.group, entry.remaining, entry.resets_at) for entry in limits]

    def test_a_null_five_hour_window_keeps_the_weekly_reading(self):
        limits = claude.statusline_limits(self.payload(
            five_hour=None,
            seven_day={"used_percentage": 46, "resets_at": int(SOONER.timestamp())},
        ))

        self.assertEqual(self.readings(limits), [("weekly", 54, SOONER)])

    def test_an_empty_five_hour_window_keeps_the_weekly_reading(self):
        limits = claude.statusline_limits(self.payload(
            five_hour={},
            seven_day={"used_percentage": 46, "resets_at": int(SOONER.timestamp())},
        ))

        self.assertEqual(self.readings(limits), [("weekly", 54, SOONER)])

    def test_a_five_hour_window_without_a_usable_percentage_keeps_the_weekly_reading(self):
        for five_hour in ({"used_percentage": None, "resets_at": None},
                          {"used_percentage": "27", "resets_at": None},
                          {"used_percentage": True, "resets_at": None}):
            with self.subTest(five_hour=five_hour):
                limits = claude.statusline_limits(self.payload(
                    five_hour=five_hour,
                    seven_day={"used_percentage": 46, "resets_at": int(SOONER.timestamp())},
                ))

                self.assertEqual(self.readings(limits), [("weekly", 54, SOONER)])

    def test_a_missing_five_hour_window_keeps_the_weekly_reading(self):
        limits = claude.statusline_limits(self.payload(
            seven_day={"used_percentage": 46, "resets_at": int(SOONER.timestamp())},
        ))

        self.assertEqual(self.readings(limits), [("weekly", 54, SOONER)])

    def test_a_rate_limits_that_is_not_an_object_is_none(self):
        self.assertIsNone(claude.statusline_limits(json.dumps({"session_id": "s", "rate_limits": None})))
        self.assertIsNone(claude.statusline_limits(json.dumps({"session_id": "s", "rate_limits": [1]})))

    def test_windows_that_no_longer_carry_used_percentage_are_none(self):
        """A renamed field must still read as unreadable, or the warning that
        grazr sees no usage never goes out."""
        limits = claude.statusline_limits(self.payload(
            five_hour={"utilization": 71, "resets_at": int(LATER.timestamp())},
            seven_day={"utilization": 46, "resets_at": int(SOONER.timestamp())},
        ))

        self.assertIsNone(limits)


class StatuslineInstallTest(unittest.TestCase):
    """grazr takes over Claude's status line and keeps what was there, so the
    bar the user set up still shows and comes back on uninstall."""

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.settings = os.path.join(self.directory, "settings.json")
        self.record = os.path.join(self.directory, "statusline.previous.json")

    def write_settings(self, settings):
        with open(self.settings, "w") as handle:
            json.dump(settings, handle)

    def read_settings(self):
        with open(self.settings) as handle:
            return json.load(handle)

    def test_it_takes_over_the_status_line_and_keeps_the_old_one(self):
        old = {"type": "command", "command": "old-bar", "refreshInterval": 30}
        self.write_settings({"theme": "dark", "statusLine": old})

        line = claude.install_statusline(self.directory, self.record, "SHIM")

        self.assertEqual(self.read_settings(), {
            "theme": "dark",
            "statusLine": {"type": "command", "command": "SHIM", "refreshInterval": 30},
        })
        with open(self.record) as handle:
            self.assertEqual(json.load(handle), {"previous": old, "shim": "SHIM"})
        self.assertEqual(line, "Status line connected")

    def test_a_bar_that_already_calls_grazr_is_left_alone(self):
        """Wrapped, the shim would run the bar, which runs grazr, which runs
        the bar: a chain of shells on every message until the host stalls."""
        bar = {"type": "command",
               "command": "printf 'x'; python3 /x/grazr.py statusline | tail -c 40"}
        self.write_settings({"statusLine": bar})

        line = claude.install_statusline(self.directory, self.record, "SHIM")

        self.assertEqual(self.read_settings()["statusLine"], bar)
        self.assertFalse(os.path.exists(self.record))
        self.assertEqual(line, "Status line already runs grazr in your own bar, left alone")

    def test_an_old_shim_without_its_record_is_not_kept_as_the_previous_line(self):
        """With the state directory gone, the shim in the settings is still
        grazr's. Saved as "previous", the new shim would run it, and it would
        run itself."""
        self.write_settings({"statusLine": {"type": "command",
                                            "command": "python3 /old/grazr.py statusline"}})

        claude.install_statusline(self.directory, self.record, "SHIM")

        with open(self.record) as handle:
            self.assertEqual(json.load(handle), {"previous": None, "shim": "SHIM"})
        self.assertEqual(self.read_settings()["statusLine"]["command"], "SHIM")

    def test_a_setup_without_a_status_line_gets_one_that_refreshes_while_idle(self):
        claude.install_statusline(self.directory, self.record, "SHIM")

        self.assertEqual(
            self.read_settings()["statusLine"],
            {"type": "command", "command": "SHIM", "refreshInterval": 60},
        )

    def test_installing_again_keeps_the_original_previous(self):
        self.write_settings({"statusLine": {"type": "command", "command": "old-bar"}})
        claude.install_statusline(self.directory, self.record, "SHIM")

        line = claude.install_statusline(self.directory, self.record, "SHIM-MOVED")

        with open(self.record) as handle:
            self.assertEqual(json.load(handle)["previous"]["command"], "old-bar")
        self.assertEqual(
            (self.read_settings()["statusLine"]["command"], line),
            ("SHIM-MOVED", "Status line connected"),
        )

    def test_an_upgrade_that_died_writing_settings_keeps_the_original(self):
        """The record is written before the settings. A retry must not take
        the old shim still in the settings for the user's own status line."""
        self.write_settings({"statusLine": {"type": "command", "command": "old-bar"}})
        claude.install_statusline(self.directory, self.record, "python3 /a/grazr.py statusline")
        with mock.patch.object(claude, "_write_settings", side_effect=OSError("died")):
            with self.assertRaises(OSError):
                claude.install_statusline(self.directory, self.record, "python3 /b/grazr.py statusline")

        claude.install_statusline(self.directory, self.record, "python3 /b/grazr.py statusline")
        line = claude.uninstall_statusline(self.directory, self.record)

        self.assertEqual((self.read_settings()["statusLine"]["command"], line),
                         ("old-bar", "Status line disconnected"))

    def test_installing_the_same_shim_twice_changes_nothing(self):
        claude.install_statusline(self.directory, self.record, "SHIM")

        self.assertEqual(
            claude.install_statusline(self.directory, self.record, "SHIM"),
            "Status line already connected",
        )

    def test_uninstall_restores_what_was_there(self):
        old = {"type": "command", "command": "old-bar"}
        self.write_settings({"statusLine": old})
        claude.install_statusline(self.directory, self.record, "SHIM")

        line = claude.uninstall_statusline(self.directory, self.record)

        self.assertEqual((self.read_settings()["statusLine"], line), (old, "Status line disconnected"))
        self.assertFalse(os.path.exists(self.record))

    def test_uninstall_removes_an_entry_that_was_not_there_before(self):
        self.write_settings({"theme": "dark"})
        claude.install_statusline(self.directory, self.record, "SHIM")

        claude.uninstall_statusline(self.directory, self.record)

        self.assertEqual(self.read_settings(), {"theme": "dark"})

    def test_uninstall_leaves_a_status_line_the_user_replaced_by_hand(self):
        claude.install_statusline(self.directory, self.record, "SHIM")
        self.write_settings({"statusLine": {"type": "command", "command": "mine"}})

        line = claude.uninstall_statusline(self.directory, self.record)

        self.assertEqual(
            (self.read_settings()["statusLine"]["command"], line),
            ("mine", "Status line was not grazr's, left alone"),
        )

    def test_it_knows_whether_it_is_connected(self):
        self.assertFalse(claude.statusline_installed(self.directory, "SHIM"))
        claude.install_statusline(self.directory, self.record, "SHIM")
        self.assertTrue(claude.statusline_installed(self.directory, "SHIM"))
        self.write_settings({"statusLine": {"type": "command", "command": "mine"}})
        self.assertFalse(claude.statusline_installed(self.directory, "SHIM"))

    def test_a_shim_from_another_checkout_does_not_count_as_connected(self):
        """Its record names that shim too, so the record cannot tell."""
        claude.install_statusline(self.directory, self.record, "python3 /old/grazr.py statusline")

        self.assertFalse(claude.statusline_installed(self.directory, "python3 /new/grazr.py statusline"))

    def test_a_bar_that_calls_grazr_counts_as_connected(self):
        """Every message reaches grazr through it, and the connect step would
        leave it alone anyway."""
        self.write_settings({"statusLine": {"type": "command",
                                            "command": "printf 'x'; python3 /x/grazr.py statusline | tail -c 40"}})

        self.assertTrue(claude.statusline_installed(self.directory, "SHIM"))

    def test_a_settings_file_that_is_not_json_is_not_touched(self):
        with open(self.settings, "w") as handle:
            handle.write("{ not json")

        with self.assertRaises(RuntimeError):
            claude.install_statusline(self.directory, self.record, "SHIM")

        with open(self.settings) as handle:
            self.assertEqual(handle.read(), "{ not json")


class ActiveAccountTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.paths = claude.Paths(
            config_path=os.path.join(self.directory, ".claude.json"),
            config_dir=self.directory,
            accounts_dir=self.directory,
        )

    def test_it_is_the_login_named_in_claudes_config(self):
        with open(self.paths.config_path, "w") as handle:
            json.dump({"oauthAccount": {"accountUuid": "uuid-work"}}, handle)

        self.assertEqual(claude.active_account(self.paths), "uuid-work")

    def test_no_config_or_no_login_is_none(self):
        self.assertIsNone(claude.active_account(self.paths))
        with open(self.paths.config_path, "w") as handle:
            handle.write("{}")
        self.assertIsNone(claude.active_account(self.paths))


class InjectedRuntimeTest(unittest.TestCase):
    """An entry point runs on what it is handed. Built from the environment
    instead, the store and the paths cannot be replaced without patching, and a
    test that misses one reaches the real keychain."""

    def test_the_status_line_runs_on_the_runtime_it_is_given(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        state_dir = os.path.join(directory, "state")
        claude_dir = os.path.join(directory, "claude")
        os.makedirs(os.path.join(state_dir, "accounts"))
        os.makedirs(claude_dir)
        for identifier, name in (("uuid-work", "work"), ("uuid-personal", "personal")):
            with open(os.path.join(state_dir, "accounts", identifier + ".json"), "w") as handle:
                json.dump({"name": name, "oauthAccount": {"accountUuid": identifier},
                           "below_readings": 1}, handle)
        with open(os.path.join(claude_dir, ".claude.json"), "w") as handle:
            json.dump({"oauthAccount": {"accountUuid": "uuid-work"}}, handle)

        store = FakeStore(live="LIVE-WORK", parked={"uuid-personal": "PARKED-PERSONAL"})
        runtime = grazr.Runtime(
            paths=claude.Paths(
                config_path=os.path.join(claude_dir, ".claude.json"),
                config_dir=claude_dir,
                accounts_dir=os.path.join(state_dir, "accounts"),
            ),
            store=store,
            state_dir=state_dir,
            config=grazr.Config(
                thresholds={"session": 30, "weekly": 20},
                accounts=["work", "personal"],
                enabled=True,
                dry_run=False,
            ),
        )
        payload = json.dumps({"rate_limits": {"five_hour": {"used_percentage": 99}}})

        # Nothing in the environment points at any of it.
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(grazr, "notify", lambda title, body: True), \
                mock.patch.object(grazr, "tag_all", lambda name: None), \
                contextlib.redirect_stdout(io.StringIO()):
            grazr.statusline(runtime, payload, detach=lambda: grazr.decide(runtime))

        self.assertEqual(store.live, "PARKED-PERSONAL", "it swapped inside the given runtime")


class FitnessTest(unittest.TestCase):
    """core.py stays pure and agent-neutral, or the seam has already leaked."""

    def setUp(self):
        beside_this_test = os.path.join(os.path.dirname(os.path.abspath(__file__)), "core.py")
        with open(beside_this_test) as source:
            self.source = source.read()

    def test_core_names_no_agent(self):
        self.assertNotIn("claude", self.source.lower())

    def test_core_reaches_for_no_io(self):
        for forbidden in ("import os", "import subprocess", "import pathlib", "open("):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, self.source)

    def test_a_swap_fits_inside_the_locks_it_holds(self):
        """No more than two keychain calls run between renewals of the locks
        (see the counting test in RotateTest). If both ran to their timeout and
        outlasted a stale age, Claude would take the lock back mid-swap, and two
        modules have to agree on that."""
        worst_case_ms = 2 * stores.SECURITY_TIMEOUT_SECONDS * 1000

        self.assertLess(worst_case_ms, claude.OAUTH_LOCK_STALE_MS)
        self.assertLess(worst_case_ms, claude.CONFIG_LOCK_STALE_MS)

    def test_a_file_is_put_in_place_in_exactly_one_way(self):
        """Every writer a second reader can catch mid-write needs the same
        make-then-replace, and separate copies of it drift apart."""
        here = os.path.dirname(os.path.abspath(__file__))
        writers = {}
        for name in ("atomic.py", "accounts.py", "claude.py", "grazr.py", "stores.py"):
            with open(os.path.join(here, name)) as source:
                writers[name] = source.read().count("tempfile.mkstemp(")

        self.assertEqual(writers.get("atomic.py"), 1, "the one implementation lives here")
        self.assertEqual(
            {name: count for name, count in writers.items() if count and name != "atomic.py"},
            {},
            "no module keeps its own copy",
        )

    def test_grazr_writes_no_file_the_plain_way(self):
        """A plain "w" empties a file before it fills it, and every file grazr
        writes is one another pane may be reading."""
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "grazr.py")) as source:
            self.assertNotIn(', "w")', source.read())


def _login(access="a-token", refresh="r-token", refresh_expires_in_days=30, refresh_at=None, **extra):
    """A stored credential as Claude writes it. Times are epoch milliseconds."""
    oauth = dict(extra)
    if access:
        oauth["accessToken"] = access
    if refresh:
        oauth["refreshToken"] = refresh
    if refresh_at is not None:
        oauth["refreshTokenExpiresAt"] = refresh_at
    elif refresh_expires_in_days is not None:
        oauth["refreshTokenExpiresAt"] = (time.time() + refresh_expires_in_days * 86400) * 1000
    return json.dumps({"claudeAiOauth": oauth})


SIGNED_OUT = json.dumps({"claudeAiOauth": {}})


class UnusableLoginTest(unittest.TestCase):
    """What a parked credential can say about itself. Only positive evidence
    counts: a blob grazr cannot read is left to Claude."""

    def test_a_login_with_neither_token_is_unusable(self):
        self.assertIn("no tokens", claude.unusable_login(SIGNED_OUT))
        self.assertIn("no tokens", claude.unusable_login(json.dumps({"claudeAiOauth": {"scopes": []}})))

    def test_a_credential_that_holds_no_claude_login_is_unusable(self):
        """Signing out can leave the MCP logins and nothing else."""
        for blob in ("{}", json.dumps({"mcpOAuth": {"x": 1}}), json.dumps({"claudeAiOauth": None})):
            with self.subTest(blob=blob):
                self.assertIn("no tokens", claude.unusable_login(blob))

    def test_a_refresh_that_has_lapsed_is_unusable(self):
        self.assertIn("lapsed", claude.unusable_login(_login(refresh_expires_in_days=-1)))

    def test_either_token_alone_is_enough(self):
        self.assertIsNone(claude.unusable_login(_login(access=None)))
        self.assertIsNone(claude.unusable_login(_login(refresh=None)))

    def test_a_missing_refresh_expiry_alone_is_not_a_reason(self):
        """A login saved by an older Claude carries no such field, and
        skipping it would lock out an account that works."""
        self.assertIsNone(claude.unusable_login(_login(refresh_expires_in_days=None)))

    def test_a_good_login_is_usable(self):
        self.assertIsNone(claude.unusable_login(_login()))

    def test_what_cannot_be_read_is_not_judged(self):
        for blob in (
            None, "PARKED-PERSONAL", "[]", '"text"', json.dumps({"claudeAiOauth": "x"})
        ):
            with self.subTest(blob=blob):
                self.assertIsNone(claude.unusable_login(blob))

    def test_an_expiry_out_of_the_date_range_is_not_judged(self):
        for value in (-1e100, float("-inf"), 1e100):
            with self.subTest(value=value):
                blob = json.dumps({"claudeAiOauth": {"accessToken": "a", "refreshTokenExpiresAt": value}})
                self.assertIsNone(claude.unusable_login(blob))

    def test_a_reason_never_carries_token_text(self):
        reason = claude.unusable_login(_login(access="SECRETTOKEN", refresh_expires_in_days=-1))

        self.assertNotIn("SECRETTOKEN", reason)


class EligibilityTests(unittest.TestCase):
    """`core.eligible`: one local answer to "may this account be swapped onto"."""

    def check(self, snapshot=None, login_reason=None, **flags):
        return core.eligible(snapshot, login_reason, THRESHOLDS, NOW, **flags)

    def test_an_account_with_no_reading_and_a_usable_login_is_eligible(self):
        self.assertIsNone(self.check())

    def test_never_use(self):
        self.assertEqual(self.check(barred=True), "never-use")

    def test_no_login(self):
        self.assertTrue(self.check(login_reason="its saved login is missing").startswith("no-login"))

    def test_refresh_expired(self):
        self.assertTrue(self.check(login_reason="its refresh lapsed on 2026-12-01").startswith("refresh-expired"))

    def test_window_low_names_the_earliest_reset(self):
        snapshot = [limit(group="session", remaining=1, resets_at=LATER), limit(group="weekly", remaining=1, resets_at=SOONER)]

        self.assertEqual(self.check(snapshot), "window-low: resets %s" % SOONER.isoformat())

    def test_a_malformed_snapshot_is_no_reading_not_an_error(self):
        for snapshot in ("garbage", [("session", 1)], {"session": 1}):
            with self.subTest(snapshot=snapshot):
                self.assertEqual(self.check(snapshot), "no-reading")

    def test_needs_login(self):
        self.assertEqual(self.check(needs_login=True), "needs-login")

    def test_a_low_window_that_has_reset_is_not_low(self):
        stale = [limit(group="session", remaining=1, resets_at=EARLIER)]

        self.assertIsNone(self.check(stale))

    def test_an_expired_access_token_with_a_valid_refresh_is_eligible(self):
        blob = _login(expiresAt=(time.time() - 3600) * 1000)

        self.assertIsNone(self.check(login_reason=claude.unusable_login(blob)))

    def test_core_imports_only_the_standard_library_without_network_or_processes(self):
        import ast

        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "core.py")) as handle:
            tree = ast.parse(handle.read())
        imported = {
            (node.module if isinstance(node, ast.ImportFrom) else alias.name).split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, (ast.Import, ast.ImportFrom))
            for alias in (getattr(node, "names", None) or [None])
        }

        self.assertEqual(imported, {"collections"})


class NeverUseTests(EnrolledPairFixture):
    """A barred account stays barred for the automatic path and for every key."""

    def setUp(self):
        super().setUp()
        self.list_path = os.path.join(self.directory, "barred.env")
        self.bar("personal")

    def bar(self, names, key="BARRED"):
        with open(self.list_path, "w") as handle:
            handle.write("OTHER=ignored\n%s=%s\n" % (key, names))
        self.write_config(
            'ACCOUNTS="work personal"\nNEVER_USE_FILE="%s"\nNEVER_USE_KEYS="BARRED"\n' % self.list_path
        )

    def logged(self):
        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            return handle.read()

    def test_the_automatic_path_does_not_swap_onto_a_barred_account(self):
        self.write_account_snapshot("uuid-work", remaining=1)
        self.write_below_readings(2)

        self.invoke(grazr.decide)

        self.assertEqual(self.rotations, [])
        self.assertIn("Skipped personal: it is on the never-use list", self.logged())

    def test_swap_refuses_a_barred_account(self):
        code, printed = self.invoke(grazr.swap)

        self.assertEqual((code, self.rotations), (1, []))
        self.assertIn("it is on the never-use list", printed)

    def test_swap_next_refuses_a_barred_account(self):
        code, printed = self.invoke(grazr.swap_next)

        self.assertEqual((code, self.rotations), (1, []))
        self.assertIn("it is on the never-use list", printed)

    def test_a_named_swap_refuses_a_barred_account(self):
        code, printed = self.invoke(lambda runtime: grazr.swap(runtime, "personal"))

        self.assertEqual((code, self.rotations), (1, []))
        self.assertIn("it is on the never-use list", printed)

    def test_a_barred_account_is_matched_by_email_and_id_too(self):
        for name in ("Personal@Example.com", "uuid-personal"):
            with self.subTest(name=name):
                with open(os.path.join(self.state_dir, "accounts", "uuid-personal.json"), "w") as f:
                    json.dump({"name": "personal", "email": "personal@example.com",
                               "oauthAccount": {"accountUuid": "uuid-personal"}}, f)
                self.bar("other@example.com, %s" % name)

                code, _ = self.invoke(grazr.swap)

                self.assertEqual((code, self.rotations), (1, []))

    def test_an_account_not_on_the_list_is_still_swapped_to(self):
        self.bar("somebody-else")

        code, _ = self.invoke(grazr.swap)

        self.assertEqual((code, len(self.rotations)), (0, 1))

    def test_a_missing_file_bars_nobody_and_is_logged_once(self):
        os.remove(self.list_path)

        for _ in range(2):
            code, _ = self.invoke(grazr.swap)
            self.assertEqual(code, 0)
            self.rotations.clear()
            self.write_login()

        self.assertEqual(self.logged().count("cannot be read"), 1)

    def test_an_absent_key_bars_nobody_and_is_logged(self):
        self.bar("personal", key="ANOTHER")

        code, _ = self.invoke(grazr.swap)

        self.assertEqual((code, len(self.rotations)), (0, 1))
        self.assertIn("has no BARRED", self.logged())

    def test_with_no_file_configured_behaviour_is_unchanged(self):
        self.write_config('ACCOUNTS="work personal"\n')

        code, _ = self.invoke(grazr.swap)

        self.assertEqual((code, len(self.rotations)), (0, 1))

    def test_the_three_entry_points_give_one_reason_for_a_signed_out_account(self):
        self.write_config('ACCOUNTS="work personal"\n')
        del self.parked["uuid-personal"]
        self.write_account_snapshot("uuid-work", remaining=1)
        self.write_below_readings(2)

        self.invoke(grazr.decide)
        _, auto = self.invoke(grazr.swap)
        _, named = self.invoke(lambda runtime: grazr.swap(runtime, "personal"))

        for text in (self.logged(), auto, named):
            self.assertIn("personal: its saved login is missing", text)


class SkipDeadLoginTest(EnrolledPairFixture):
    """Choosing the next account looks at the parked login of the one it is
    about to pick, and only that one."""

    def setUp(self):
        super().setUp()
        self.parked["uuid-personal"] = SIGNED_OUT
        # One low reading on record, so a low one here is the second.
        self.write_below_readings(1)

    def add_third(self):
        with open(os.path.join(self.state_dir, "accounts", "uuid-third.json"), "w") as f:
            json.dump({"name": "third", "oauthAccount": {"accountUuid": "uuid-third"}}, f)
        self.write_config('ACCOUNTS="work personal third"\n')

    def logged(self):
        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            return handle.read()

    def spent_window(self, used=90):
        return json.dumps({"rate_limits": {"five_hour": {
            "used_percentage": used,
            "resets_at": int((datetime.now(timezone.utc) + timedelta(hours=3)).timestamp()),
        }}})

    def run_statusline(self, payload):
        return self.invoke(
            lambda runtime: grazr.statusline(runtime, payload, detach=lambda: grazr.decide(runtime))
        )

    def test_a_threshold_crossing_does_not_swap_to_a_signed_out_account(self):
        self.run_statusline(self.spent_window())

        self.assertEqual(self.rotations, [])
        self.assertIn("Skipped personal", self.logged())
        self.assertIn("enrol", self.logged())

    def test_when_every_candidate_is_skipped_it_says_it_is_staying(self):
        self.run_statusline(self.spent_window())

        self.assertIn("staying on work", self.logged().lower())
        self.assertEqual(self.tags, [])

    def test_the_next_account_with_a_good_login_is_taken_instead(self):
        self.add_third()
        self.parked["uuid-third"] = _login()

        self.run_statusline(self.spent_window())

        self.assertEqual(self.rotations[0][2:4], ("uuid-work", "uuid-third"))
        self.assertIn("Skipped personal", self.logged())
        self.assertIn("Rotated work -> third", self.logged())

    def test_the_fallback_does_not_pick_a_signed_out_account_either(self):
        """Every account is below its thresholds, and the one with the most
        left is the signed-out one."""
        self.write_account_snapshot("uuid-personal", remaining=14)

        self.run_statusline(self.spent_window(used=99))

        self.assertEqual(self.rotations, [])
        self.assertIn("Skipped personal", self.logged())

    def test_a_week_ending_sooner_is_not_chased_onto_a_signed_out_account(self):
        now = datetime.now(timezone.utc)
        path = os.path.join(self.state_dir, "accounts", "uuid-personal.json")
        with open(path) as handle:
            stored = json.load(handle)
        stored["snapshot"] = [{
            "kind": "weekly_all", "scope": None, "group": "weekly", "remaining": 40,
            "resets_at": (now + timedelta(days=2)).isoformat(),
        }]
        with open(path, "w") as handle:
            json.dump(stored, handle)
        payload = json.dumps({"rate_limits": {
            "five_hour": {"used_percentage": 10, "resets_at": int((now + timedelta(hours=4)).timestamp())},
            "seven_day": {"used_percentage": 2, "resets_at": int((now + timedelta(days=7)).timestamp())},
        }})

        self.run_statusline(payload)

        self.assertEqual(self.rotations, [])
        self.assertIn("Skipped personal", self.logged())

    def test_a_lapsed_refresh_is_skipped_like_a_signed_out_login(self):
        self.parked["uuid-personal"] = _login(refresh_expires_in_days=-1)

        self.run_statusline(self.spent_window())

        self.assertEqual(self.rotations, [])
        self.assertIn("Skipped personal", self.logged())

    def test_a_login_with_no_refresh_expiry_is_still_chosen(self):
        self.parked["uuid-personal"] = _login(refresh_expires_in_days=None)

        self.run_statusline(self.spent_window())

        self.assertEqual(self.rotations[0][2:4], ("uuid-work", "uuid-personal"))

    def test_a_healthy_status_line_reads_no_parked_credential(self):
        """Each read is a keychain call, and most messages decide nothing."""
        reads = []
        runtime = self.runtime()
        runtime.store.read_parked = lambda identifier: reads.append(identifier)

        with mock.patch.object(grazr, "_detach_decide", lambda state_dir: None):
            self.invoke(
                lambda _: grazr.statusline(
                    runtime,
                    json.dumps({"rate_limits": {"five_hour": {"used_percentage": 10, "resets_at": None}}}),
                )
            )

        self.assertEqual(reads, [])

    def test_the_same_skip_is_logged_once_not_on_every_message(self):
        for _ in range(3):
            self.run_statusline(self.spent_window())

        self.assertEqual(self.logged().count("Skipped personal"), 1)

    def test_a_credential_with_only_mcp_logins_is_skipped_too(self):
        self.parked["uuid-personal"] = json.dumps({"mcpOAuth": {"x": 1}})

        self.run_statusline(self.spent_window())

        self.assertEqual(self.rotations, [])
        self.assertIn("Skipped personal", self.logged())

    def test_two_notes_that_repeat_do_not_alternate_in_the_log(self):
        """A skip and the line beside it are one decision: one line, so the
        next message finds it already written."""
        self.write_config('ACCOUNTS="work personal"\nDRY_RUN=1\n')
        self.add_third()
        self.write_config('ACCOUNTS="work personal third"\nDRY_RUN=1\n')
        self.parked["uuid-third"] = _login()

        self.run_statusline(self.spent_window())
        once = self.logged()
        self.run_statusline(self.spent_window())

        self.assertIn("DRY_RUN: would rotate work -> third", once)
        self.assertEqual(self.logged(), once)

    def test_a_busy_lock_and_a_skip_do_not_alternate_either(self):
        self.add_third()
        self.parked["uuid-third"] = _login()
        self.refusal = "Claude is writing its config, so grazr is not swapping now"

        self.run_statusline(self.spent_window())
        once = self.logged()
        self.run_statusline(self.spent_window())

        self.assertEqual(self.logged(), once)

    def test_the_swap_key_does_not_repeat_a_skip_in_the_log(self):
        self.add_third()
        self.parked["uuid-third"] = _login()
        self.invoke(grazr.swap)
        self.invoke(grazr.swap)

        self.assertEqual(self.logged().count("Skipped personal"), 2)
        self.assertEqual(self.logged().count("\n"), 2)

    def test_nothing_left_to_go_to_still_tells_the_person_at_the_screen(self):
        """The account in use is low and the only other one is signed out. That
        is what "every account is low" is for, and silence would be worse."""
        self.run_statusline(self.spent_window())
        self.run_statusline(self.spent_window())

        self.assertEqual(len(self.notices), 1)
        self.assertIn("personal", self.notices[0][1])

    def test_every_account_low_with_a_signed_out_one_still_says_so(self):
        self.write_account_snapshot("uuid-personal", remaining=14)

        self.run_statusline(self.spent_window(used=99))

        self.assertEqual(len(self.notices), 1)
        self.assertIn("Skipped personal", self.logged())

    def test_a_missing_saved_login_is_skipped_so_the_next_account_is_used(self):
        self.add_third()
        del self.parked["uuid-personal"]
        self.parked["uuid-third"] = _login()

        self.run_statusline(self.spent_window())

        self.assertEqual(self.rotations[0][2:4], ("uuid-work", "uuid-third"))
        self.assertIn("Skipped personal: its saved login is missing", self.logged())

    def test_a_named_swap_to_a_missing_saved_login_is_refused(self):
        del self.parked["uuid-personal"]

        code, printed = self.invoke(lambda runtime: grazr.swap(runtime, "personal"))

        self.assertEqual((code, self.rotations), (1, []))
        self.assertIn("saved login is missing", printed)

    def pending_swap_to(self, identifier):
        with open(os.path.join(self.state_dir, "accounts", claude.SWAP_MARKER), "w") as handle:
            json.dump({"active": "uuid-work", "next": identifier, "leaving": "x"}, handle)

    def test_an_interrupted_swap_to_a_lapsed_account_is_still_finished(self):
        """Finishing it only writes the identity, so a dead login is no reason
        to leave the live credential paired with the wrong one."""
        self.pending_swap_to("uuid-personal")

        self.run_statusline(self.spent_window())

        self.assertEqual(self.rotations[0][2:4], ("uuid-work", "uuid-personal"))

    def test_a_named_swap_finishes_the_interrupted_one_whatever_the_login(self):
        self.pending_swap_to("uuid-personal")

        code, _ = self.invoke(lambda runtime: grazr.swap(runtime, "personal"))

        self.assertEqual((code, len(self.rotations)), (0, 1))

    def test_an_interrupted_swap_to_an_account_with_no_saved_login_does_not_hide_the_next_one(self):
        self.add_third()
        self.parked["uuid-third"] = _login()
        del self.parked["uuid-personal"]
        self.pending_swap_to("uuid-personal")

        self.run_statusline(self.spent_window())

        self.assertEqual(self.rotations[0][2:4], ("uuid-work", "uuid-third"))

    def test_the_wait_quoted_is_not_a_signed_out_accounts_reset(self):
        """Its window reopening would not bring its login back."""
        self.add_third()
        soon = datetime.now(timezone.utc) + timedelta(hours=1)
        later = datetime.now(timezone.utc) + timedelta(hours=4)
        self.write_account_snapshot("uuid-personal", remaining=14, resets_at=soon.replace(second=0, microsecond=0))
        self.write_account_snapshot("uuid-third", remaining=0, resets_at=later.replace(second=0, microsecond=0))
        self.parked["uuid-third"] = _login()

        self.run_statusline(self.spent_window(used=99))

        self.assertEqual(len(self.notices), 1)
        self.assertNotIn(clock(soon.replace(second=0, microsecond=0)), self.notices[0][1])

    def test_a_skip_that_ends_in_the_exhausted_notice_is_not_logged_twice(self):
        self.add_third()
        self.write_account_snapshot("uuid-personal", remaining=14)
        self.write_account_snapshot(
            "uuid-third", remaining=0, resets_at=datetime.now(timezone.utc) + timedelta(hours=4)
        )
        self.parked["uuid-third"] = _login()
        for _ in range(3):
            self.run_statusline(self.spent_window(used=99))

        self.assertEqual(self.logged().count("Skipped personal"), 1)

    def test_a_refused_swap_key_keeps_the_skip_reason(self):
        self.add_third()
        self.parked["uuid-third"] = _login()
        self.refusal = "Claude is writing its config, so grazr is not swapping now"

        code, printed = self.invoke(grazr.swap)

        self.assertEqual(code, 1)
        self.assertIn("Skipped personal", printed)
        self.assertIn("Skipped personal", self.logged())

    def test_swapping_to_a_signed_out_account_by_name_is_refused(self):
        code, printed = self.invoke(lambda runtime: grazr.swap(runtime, "personal"))

        self.assertEqual(code, 1)
        self.assertEqual(self.rotations, [])
        self.assertIn("personal", printed)
        self.assertIn("enrol", printed)

    def test_the_swap_key_skips_to_the_next_good_account(self):
        self.add_third()
        self.parked["uuid-third"] = _login()

        code, printed = self.invoke(grazr.swap)

        self.assertEqual(code, 0)
        self.assertEqual(self.rotations[0][2:4], ("uuid-work", "uuid-third"))

    def test_the_swap_key_with_only_signed_out_accounts_refuses(self):
        code, printed = self.invoke(grazr.swap)

        self.assertEqual(code, 1)
        self.assertEqual(self.rotations, [])
        self.assertIn("personal", printed)


class SwapRefusalPinTests(EnrolledPairFixture):
    """While the label and the live login disagree, no swap happens, and it
    ends by itself once they agree. Pins what the README describes."""

    MISMATCH = ("uuid-work", "work", "uuid-personal", "personal", "mismatch text")

    def setUp(self):
        super().setUp()
        self.attempts = 0
        self.write_account_snapshot("uuid-work", remaining=1)
        self.write_below_readings(2)
        self.raises = claude.LabelMismatch(*self.MISMATCH)

    def record_rotation(self, *arguments, **keywords):
        self.attempts += 1
        return super().record_rotation(*arguments, **keywords)

    def log(self):
        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            return handle.read()

    def test_the_automatic_path_does_not_swap_while_the_label_disagrees(self):
        self.invoke(grazr.decide)

        self.assertEqual((self.attempts, self.rotations), (1, []))

    def test_the_refusal_is_announced_once_and_checked_again_on_every_message(self):
        for _ in range(3):
            self.invoke(grazr.decide)

        self.assertEqual(self.attempts, 3)
        self.assertEqual(len(self.notices), 1)
        self.assertEqual(self.log().count("mismatch text"), 1)

    def test_the_refusal_ends_by_itself_once_they_agree(self):
        self.invoke(grazr.decide)
        self.raises = None

        self.invoke(grazr.decide)

        self.assertEqual(len(self.rotations), 1)

    def test_swap_and_a_named_swap_refuse_with_the_same_reason(self):
        _, first = self.invoke(grazr.swap)
        _, named = self.invoke(lambda runtime: grazr.swap(runtime, "personal"))

        for printed in (first, named):
            self.assertIn("mismatch text", printed)
        self.assertEqual(self.rotations, [])


class SlotWritePinTests(unittest.TestCase):
    """A swap writes the leaving account's slot and the live credential, and
    nothing else; a refusal writes nothing."""

    setUp = RotateTest.setUp
    write_account = RotateTest.write_account
    run_rotate = RotateTest.run_rotate
    mislabelled = RotateTest.mislabelled
    WORK_EXPIRY = RotateTest.WORK_EXPIRY
    PERSONAL_EXPIRY = RotateTest.PERSONAL_EXPIRY

    def add_third(self):
        self.write_account("uuid-third", {"name": "third", "oauthAccount": {"accountUuid": "uuid-third"}})
        self.store.parked["uuid-third"] = "PARKED-THIRD"

    def test_a_swap_writes_only_the_leaving_slot_and_the_live_credential(self):
        self.add_third()
        before = dict(self.store.parked)

        self.run_rotate()

        self.assertEqual(
            self.store.events,
            [("write_parked", "uuid-work", "LIVE-WORK"), ("write_live", "PARKED-PERSONAL")],
        )
        self.assertEqual(
            {key: value for key, value in self.store.parked.items() if key != "uuid-work"}, before
        )

    def test_a_label_that_names_another_account_is_refused_before_any_write(self):
        self.add_third()
        self.mislabelled(self.PERSONAL_EXPIRY, live_access="personal")
        before = dict(self.store.parked)

        with self.assertRaises(claude.LabelMismatch):
            self.run_rotate()

        self.assertEqual((self.store.events, self.store.parked), ([], before))

    def test_a_signed_out_leaving_login_leaves_the_saved_copy_unchanged(self):
        self.add_third()
        good = _login(access="good")
        self.store.live = SIGNED_OUT
        self.store.parked["uuid-work"] = good
        self.store.parked["uuid-personal"] = _login(access="p")

        self.run_rotate()

        self.assertEqual(self.store.parked["uuid-work"], good)
        self.assertNotIn("uuid-work", [event[1] for event in self.store.events if event[0] == "write_parked"])


class LabelRepairTests(unittest.TestCase):
    setUp = RotateTest.setUp
    write_account = RotateTest.write_account
    mislabelled = RotateTest.mislabelled
    identity = RotateTest.identity
    WORK_EXPIRY = RotateTest.WORK_EXPIRY
    PERSONAL_EXPIRY = RotateTest.PERSONAL_EXPIRY

    def repair(self):
        return claude.repair_label(self.paths, self.store)

    def write_config(self, **extra):
        with open(self.config_path, "w") as handle:
            json.dump({"oauthAccount": {"accountUuid": "uuid-work"}, "projects": {"a": 1}, **extra}, handle)

    def test_a_label_that_already_names_the_live_login_is_left_alone(self):
        self.mislabelled(self.WORK_EXPIRY)

        changed, message = self.repair()

        self.assertFalse(changed)
        self.assertIn("Nothing to do", message)

    def test_one_match_rewrites_the_label_and_moves_no_credential(self):
        self.mislabelled(self.PERSONAL_EXPIRY)
        parked = dict(self.store.parked)

        changed, message = self.repair()

        self.assertTrue(changed)
        self.assertEqual(self.identity(), "uuid-personal")
        self.assertEqual((self.store.events, self.store.parked), ([], parked))
        self.assertIn("personal", message)

    def test_no_match_rewrites_nothing_and_says_why(self):
        self.mislabelled(2_450_000_000_000)

        changed, message = self.repair()

        self.assertFalse(changed)
        self.assertEqual(self.identity(), "uuid-work")
        self.assertIn("No enrolled account matches", message)

    def test_several_matches_rewrite_nothing_and_say_why(self):
        self.write_account("uuid-third", {"name": "third", "oauthAccount": {"accountUuid": "uuid-third"}})
        self.mislabelled(self.PERSONAL_EXPIRY)
        self.store.parked["uuid-third"] = _login(access="third", refresh_at=self.PERSONAL_EXPIRY)

        changed, message = self.repair()

        self.assertFalse(changed)
        self.assertEqual(self.identity(), "uuid-work")
        self.assertIn("personal", message)
        self.assertIn("third", message)

    def test_other_content_of_the_config_is_kept(self):
        self.write_config(theme="dark", nested={"keep": [1, 2]})
        self.mislabelled(self.PERSONAL_EXPIRY)

        self.repair()

        with open(self.config_path) as handle:
            config = json.load(handle)
        self.assertEqual(
            (config["projects"], config["theme"], config["nested"]), ({"a": 1}, "dark", {"keep": [1, 2]})
        )

    def test_a_label_moved_meanwhile_is_compared_again_once(self):
        self.mislabelled(self.PERSONAL_EXPIRY)
        real = claude._config_lock
        calls = []

        def moving(path):
            if not calls:
                calls.append(1)
                with open(self.config_path, "w") as handle:
                    json.dump({"oauthAccount": {"accountUuid": "uuid-personal"}}, handle)
            return real(path)

        with mock.patch.object(claude, "_config_lock", moving):
            changed, message = self.repair()

        self.assertFalse(changed)
        self.assertIn("Nothing to do", message)

    def test_the_command_reports_nothing_to_do_and_exits_zero(self):
        self.mislabelled(self.WORK_EXPIRY)
        state_dir = os.path.join(self.directory, "state")
        os.mkdir(state_dir)
        runtime = grazr.Runtime(self.paths, self.store, state_dir, grazr.Config({}, [], True, False, {}))
        printed = io.StringIO()

        with contextlib.redirect_stdout(printed):
            code = grazr.repair_label(runtime)

        self.assertEqual(code, 0)
        self.assertIn("Nothing to do", printed.getvalue())

    def test_the_command_line_runs_repair_label(self):
        with mock.patch.object(grazr, "repair_label", return_value=0) as command:
            self.assertEqual(grazr.main(["grazr.py", "repair-label"]), 0)

        command.assert_called_once_with()


class SwapMarkerPinTests(unittest.TestCase):
    setUp = RotateTest.setUp
    write_account = RotateTest.write_account
    run_rotate = RotateTest.run_rotate
    identity = RotateTest.identity
    crash_at = RotateTest.crash_at
    WORK_EXPIRY = RotateTest.WORK_EXPIRY
    PERSONAL_EXPIRY = RotateTest.PERSONAL_EXPIRY

    def marker_path(self):
        return os.path.join(self.accounts_dir, claude.SWAP_MARKER)

    def interrupted(self):
        """Work to personal, killed after the credential moved."""
        self.store.live = _login(access="work", refresh_at=self.WORK_EXPIRY)
        self.store.parked["uuid-personal"] = _login(access="personal", refresh_at=self.PERSONAL_EXPIRY)
        with self.crash_at("_merge_oauth_account"):
            with self.assertRaises(OSError):
                self.run_rotate()

    def test_a_marker_from_a_dead_process_is_resumed_with_its_own_accounts_and_cleared(self):
        self.interrupted()
        self.write_account("uuid-third", {"name": "third", "oauthAccount": {"accountUuid": "uuid-third"}})
        self.store.parked["uuid-third"] = "PARKED-THIRD"

        with self.assertRaises(RuntimeError) as finished:
            claude.rotate(self.paths, self.store, "uuid-work", "uuid-third", None)

        self.assertIn("personal", str(finished.exception))
        self.assertEqual(self.identity(), "uuid-personal")
        self.assertFalse(os.path.exists(self.marker_path()))

    def test_a_marker_whose_target_slot_has_gone_is_refused_and_kept(self):
        self.interrupted()
        del self.store.parked["uuid-personal"]
        self.store.events.clear()

        with self.assertRaises(RuntimeError):
            self.run_rotate()

        self.assertEqual(self.store.events, [])
        self.assertTrue(os.path.exists(self.marker_path()))

    def test_a_live_login_matching_neither_side_is_refused_and_the_marker_kept(self):
        self.interrupted()
        self.store.live = _login(access="stranger", refresh_at=2_450_000_000_000)
        self.store.events.clear()

        with self.assertRaises(RuntimeError) as refused:
            self.run_rotate()

        self.assertIn("neither account", str(refused.exception))
        self.assertEqual(self.store.events, [])
        self.assertTrue(os.path.exists(self.marker_path()))

    def test_a_resume_that_is_itself_interrupted_is_completed_by_the_next_run(self):
        self.interrupted()
        with self.crash_at("_merge_oauth_account"):
            with self.assertRaises(OSError):
                self.run_rotate()
        self.assertTrue(os.path.exists(self.marker_path()))

        self.run_rotate()

        self.assertEqual(self.identity(), "uuid-personal")
        self.assertFalse(os.path.exists(self.marker_path()))

    def test_the_marker_holds_account_ids_and_digests_and_no_credential_bytes(self):
        self.interrupted()

        with open(self.marker_path()) as handle:
            raw = handle.read()
        marker = json.loads(raw)

        self.assertLessEqual(set(marker), {"active", "next", "leaving", "kept", "arrives"})
        self.assertRegex(marker["leaving"], "^[0-9a-f]{64}$")
        for token in ("work", "personal", "a-token", "r-token"):
            self.assertNotIn('"%s"' % token, raw)
        self.assertNotIn("accessToken", raw)
        self.assertNotIn("refreshToken", raw)


class EthosGuardTests(EnrolledPairFixture):
    """grazr makes no API call, injects no key and types into no pane. A scan
    of its own source keeps that true as code is added."""

    NETWORK = {"socket", "urllib", "http", "ssl", "requests", "ftplib", "smtplib"}
    # Every herdr subcommand grazr may run. Adding one belongs in review.
    HERDR_ALLOWED = {
        ("notification", "show"), ("pane", "report-metadata"), ("agent", "list"),
        ("pane", "get"), ("pane", "read"), ("server", "reload-config"),
    }
    WRITES_INTO_A_PANE = {"send-text", "send-keys", "send-key", "send-input"}
    # Built from a variable on purpose: the herdr wrapper (its callers are
    # checked) and the user's own previous status line.
    DYNAMIC_ALLOWED = {"_herdr", "_previous_bar"}

    def modules(self):
        here = os.path.dirname(os.path.abspath(__file__))
        for name in sorted(os.listdir(here)):
            if name.endswith(".py") and not name.startswith("test_"):
                with open(os.path.join(here, name)) as handle:
                    yield name, handle.read()

    def banned_imports(self, source):
        import ast

        found = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                found |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                found.add(node.module.split(".")[0])
        return found & self.NETWORK

    def subprocess_problems(self, source):
        import ast

        problems = []
        calls = []

        def collect(node, enclosing):
            for child in ast.iter_child_nodes(node):
                inner = child.name if isinstance(child, ast.FunctionDef) else enclosing
                if isinstance(child, ast.Call):
                    calls.append((child, enclosing))
                collect(child, inner)

        collect(ast.parse(source), "")
        for node, name in calls:
            callee = ast.unparse(node.func)
            strings = {
                child.value for child in ast.walk(node)
                if isinstance(child, ast.Constant) and isinstance(child.value, str)
            }
            if strings & self.WRITES_INTO_A_PANE:
                problems.append("%s writes into a pane" % callee)
            if callee == "_herdr":
                words = [arg.value for arg in node.args[1:3] if isinstance(arg, ast.Constant)]
                if len(words) != 2 or tuple(words) not in self.HERDR_ALLOWED:
                    problems.append("_herdr call %s is not allow-listed" % ast.unparse(node)[:60])
            elif callee in ("subprocess.run", "subprocess.Popen", "spawn", "self._spawn"):
                first = node.args[0] if node.args else None
                if isinstance(first, ast.List):
                    head = first.elts[0] if first.elts else None
                    rest = first.elts[1:3]
                    # `[herdr, *arguments]` is the wrapper: its callers are checked above.
                    if isinstance(head, ast.Name) and head.id == "herdr" and not any(
                        isinstance(e, ast.Starred) for e in rest
                    ):
                        words = tuple(e.value for e in rest if isinstance(e, ast.Constant))
                        if words not in self.HERDR_ALLOWED:
                            problems.append("herdr call %s is not allow-listed" % (words,))
                elif name not in self.DYNAMIC_ALLOWED:
                    problems.append("%s in %s has an argument list that cannot be read" % (callee, name or "module"))
        return problems

    def test_no_module_imports_a_network_client(self):
        for name, source in self.modules():
            with self.subTest(module=name):
                self.assertEqual(self.banned_imports(source), set())
        self.assertEqual(self.banned_imports("import urllib.request\nfrom http import client"), {"urllib", "http"})

    def test_herdr_is_only_asked_for_what_is_allow_listed_and_never_types_into_a_pane(self):
        for name, source in self.modules():
            with self.subTest(module=name):
                self.assertEqual(self.subprocess_problems(source), [])
        seeded = 'def tag(spawn):\n    _herdr(spawn, "pane", "send-text", "p1", "go")\n'
        self.assertTrue(self.subprocess_problems(seeded))
        dynamic = "def run(spawn, argv):\n    spawn(argv)\n"
        self.assertTrue(self.subprocess_problems(dynamic))

    def files_under(self, root):
        found = {}
        for directory, _, names in os.walk(root):
            for name in names:
                path = os.path.join(directory, name)
                with open(path, "rb") as handle:
                    found[path] = hashlib.sha256(handle.read()).hexdigest()
        return found

    def test_a_swap_changes_only_the_store_the_label_and_the_state_directory(self):
        before = self.files_under(self.directory)

        code, _ = self.invoke(grazr.swap)

        after = self.files_under(self.directory)
        touched = {path for path in set(before) | set(after) if before.get(path) != after.get(path)}
        allowed = (self.state_dir + os.sep, os.path.join(self.claude_dir, ".claude.json"))
        self.assertEqual(code, 0)
        self.assertTrue(touched)
        for path in touched:
            self.assertTrue(path.startswith(allowed), path)


class ArrivalCheckTests(EnrolledPairFixture):
    """A swap is proved by the first reading from the account it moved to. A
    login revoked on the server says nothing, so silence is swapped back."""

    def setUp(self):
        super().setUp()
        self.work_resets = (datetime.now(timezone.utc) + timedelta(hours=4)).replace(second=0, microsecond=0)
        self.personal_resets = self.work_resets + timedelta(hours=1)
        self.write_account_snapshot("uuid-work", remaining=60, resets_at=self.work_resets)
        self.write_account_snapshot("uuid-personal", remaining=80, resets_at=self.personal_resets)

    def pending_path(self):
        return os.path.join(self.state_dir, "arrival-pending")

    def pending(self):
        with open(self.pending_path()) as handle:
            return json.load(handle)

    def swapped(self, age_minutes=0):
        """Work to personal, as it stands `age_minutes` later, personal live."""
        self.invoke(grazr.swap)
        pending = self.pending()
        pending["at"] = (datetime.now(timezone.utc) - timedelta(minutes=age_minutes)).isoformat()
        with open(self.pending_path(), "w") as handle:
            json.dump(pending, handle)
        self.write_login("uuid-personal")
        self.rotations.clear()
        self.notices.clear()

    def log(self):
        with open(os.path.join(self.state_dir, "grazr.log")) as handle:
            return handle.read()

    def personal(self):
        with open(os.path.join(self.state_dir, "accounts", "uuid-personal.json")) as handle:
            return json.load(handle)

    def statusline(self, resets_at, detach=lambda: None):
        payload = json.dumps({"rate_limits": {"five_hour": {
            "used_percentage": 10, "resets_at": int(resets_at.timestamp()),
        }}})
        return self.invoke(lambda runtime: grazr.statusline(runtime, payload, detach=detach))

    def test_a_swap_leaves_what_it_needs_to_tell_whether_the_account_arrived(self):
        self.invoke(grazr.swap)

        pending = self.pending()
        self.assertEqual((pending["target"], pending["previous"]), ("uuid-personal", "uuid-work"))
        self.assertEqual(pending["resets"], [self.personal_resets.isoformat()])

    def test_a_reading_that_is_not_the_old_accounts_is_the_new_one_arriving(self):
        self.swapped()
        self.statusline(self.work_resets)
        self.assertTrue(os.path.exists(self.pending_path()), "the old account's own windows are a leftover")

        self.statusline(self.personal_resets)

        self.assertFalse(os.path.exists(self.pending_path()))
        self.assertIn("personal arrived", self.log())

    def test_silence_past_the_wait_swaps_back_and_marks_the_target(self):
        self.swapped(age_minutes=11)

        self.invoke(grazr.decide)

        self.assertEqual(self.rotations[0][2:4], ("uuid-personal", "uuid-work"))
        self.assertTrue(self.personal()["needs_login"])
        self.assertFalse(os.path.exists(self.pending_path()), "a swap back is not itself checked")
        self.assertEqual(self.log().count("did not arrive within 10 minutes"), 1)

    def test_a_previous_account_that_cannot_take_over_is_stayed_on_and_the_target_marked(self):
        self.swapped(age_minutes=11)
        self.write_account_snapshot("uuid-work", remaining=0, resets_at=self.work_resets)

        self.invoke(grazr.decide)

        self.assertEqual(self.rotations, [])
        self.assertTrue(self.personal()["needs_login"])
        self.assertIn("cannot take over", self.log())
        self.assertEqual(len(self.notices), 1)

    def test_a_good_reading_from_the_target_is_an_arrival_even_after_the_wait_has_run_out(self):
        self.swapped(age_minutes=30)
        triggered = []

        self.statusline(self.personal_resets, detach=lambda: triggered.append(1))
        self.invoke(grazr.decide)

        self.assertEqual((triggered, self.rotations), ([], []))
        self.assertNotIn("needs_login", self.personal())
        self.assertIn("personal arrived", self.log())

    def test_a_reading_another_pane_recorded_since_the_swap_counts_as_the_arrival(self):
        self.swapped(age_minutes=30)
        accounts.record_snapshot(self.runtime().paths, "uuid-personal", [limit(group="session", remaining=70)])

        self.invoke(grazr.decide)

        self.assertEqual(self.rotations, [])
        self.assertNotIn("needs_login", self.personal())
        self.assertFalse(os.path.exists(self.pending_path()))

    def test_a_status_line_with_no_limits_triggers_the_swap_back_once_the_wait_is_over(self):
        self.swapped(age_minutes=11)
        triggered = []

        self.invoke(lambda runtime: grazr.statusline(runtime, "{}", detach=lambda: triggered.append(1)))

        self.assertEqual(triggered, [1])

    def test_a_key_press_past_the_wait_swaps_back_first(self):
        self.swapped(age_minutes=11)

        code, printed = self.invoke(grazr.swap)

        self.assertEqual(code, 0)
        self.assertEqual(self.rotations[0][2:4], ("uuid-personal", "uuid-work"))
        self.assertIn("did not arrive", printed)

    def test_a_needs_login_mark_makes_the_account_ineligible_until_it_is_enrolled_again(self):
        self.swapped(age_minutes=11)
        self.invoke(grazr.decide)
        self.write_login("uuid-work")
        self.rotations.clear()

        code, printed = self.invoke(grazr.swap)

        self.assertEqual((code, self.rotations), (1, []))
        self.assertIn("its login did not arrive", printed)
        runtime = self.runtime()
        with mock.patch.object(accounts, "account_id", lambda value: value):
            self.write_login("uuid-personal")
            claude.enrol(runtime.paths, FakeStore(live=_login()), "personal")
        self.assertNotIn("needs_login", self.personal())

    def test_a_wait_of_zero_turns_the_check_off(self):
        self.write_config('ACCOUNTS="work personal"\\nARRIVAL_WAIT=0\\n')

        self.invoke(grazr.swap)

        self.assertFalse(os.path.exists(self.pending_path()))

    def test_the_wait_is_a_whole_number_of_minutes_from_zero_to_120(self):
        for text in ("-1", "121", "x"):
            with self.subTest(text=text):
                self.write_config('ARRIVAL_WAIT=%s\\n' % text)
                with self.assertRaises(ValueError):
                    grazr.load_config(os.path.join(self.state_dir, "config.env"))
        self.write_config("")
        self.assertEqual(grazr.load_config(os.path.join(self.state_dir, "config.env")).arrival_wait, 10)


class HintsFileTests(EnrolledPairFixture):
    """An outside monitor may advise through a file grazr only reads."""

    def hints(self, accounts=None, **overrides):
        document = {
            "version": 1,
            "written_at": datetime.now(timezone.utc).isoformat(),
            "accounts": {"personal": {"needs_login": True}} if accounts is None else accounts,
        }
        document.update(overrides)
        with open(os.path.join(self.state_dir, "advice.json"), "w") as handle:
            json.dump(document, handle)
        # the file's own time is the time the document says, so a run under a shifted clock sees a fresh file
        written = datetime.now(timezone.utc).timestamp()
        os.utime(handle.name, (written, written))

    log = ArrivalCheckTests.log

    def read(self, minutes=30):
        return accounts.read_hints(self.state_dir, datetime.now(timezone.utc), minutes)

    def test_the_parser_keeps_names_flags_and_readings_only(self):
        reading = [{"kind": "session", "scope": None, "group": "session", "remaining": 5,
                    "resets_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}]
        self.hints({"Personal": {"needs_login": True, "reading": reading, "token": "sk-secret", "x": {"y": 1}}})

        advice, written, problem = self.read()

        self.assertIsNone(problem)
        self.assertEqual(list(advice), ["personal"])
        flag, kept = advice["personal"]
        self.assertTrue(flag)
        self.assertEqual(kept[0].remaining, 5)
        self.assertNotIn("sk-secret", repr((advice, written)))

    def test_a_file_under_any_other_name_is_ignored(self):
        nothing = self.read()
        for other in ("hints.json", "advice-old.json"):
            with open(os.path.join(self.state_dir, other), "w") as handle:
                json.dump({"version": 1, "written_at": datetime.now(timezone.utc).isoformat(),
                           "accounts": {"personal": {"needs_login": True}}}, handle)

        self.assertEqual(self.read(), nothing)
        self.assertEqual(nothing[0], {})
        code, printed = self.invoke(grazr.swap)
        self.assertNotIn("Nothing to swap to", printed)

    def test_a_needs_login_flag_makes_the_account_ineligible(self):
        self.hints()

        code, printed = self.invoke(grazr.swap)

        self.assertEqual((code, self.rotations), (1, []))
        self.assertIn("Nothing to swap to", printed)

    def test_a_flag_set_to_false_never_clears_one_grazr_set(self):
        accounts.mark_needs_login(self.runtime().paths, "uuid-personal")
        self.hints({"personal": {"needs_login": False}})

        code, _ = self.invoke(grazr.swap)

        self.assertEqual((code, self.rotations), (1, []))

    def low_reading(self):
        return [{"kind": "session", "scope": None, "group": "session", "remaining": 1,
                 "resets_at": (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()}]

    def test_a_reading_is_used_only_when_newer_than_the_accounts_own(self):
        self.hints({"personal": {"reading": self.low_reading()}})
        path = os.path.join(self.state_dir, "accounts", "uuid-personal.json")
        later = datetime.now(timezone.utc).timestamp() + 3600
        os.utime(path, (later, later))
        code, _ = self.invoke(grazr.swap)
        self.assertEqual((code, len(self.rotations)), (0, 1), "its own record is newer, so the advice is not used")
        self.rotations.clear()
        earlier = datetime.now(timezone.utc).timestamp() - 3600
        os.utime(path, (earlier, earlier))

        code, _ = self.invoke(grazr.swap)

        self.assertEqual((code, self.rotations), (1, []))

    def test_advice_that_cannot_be_trusted_is_ignored_whole_and_logged_once(self):
        path = os.path.join(self.state_dir, "advice.json")
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()

        def text(content):
            with open(path, "w") as handle:
                handle.write(content)

        cases = {
            "old": lambda: self.hints(written_at=old),
            "version": lambda: self.hints(version=2),
            "malformed": lambda: text("{not json"),
            "large": lambda: text(" " * 70000),
            "unreadable": lambda: os.mkdir(path),
        }
        for name, write in cases.items():
            with self.subTest(case=name):
                for leftover in ("notices.json", "grazr.log"):
                    if os.path.exists(os.path.join(self.state_dir, leftover)):
                        os.remove(os.path.join(self.state_dir, leftover))
                if os.path.isdir(path):
                    os.rmdir(path)
                elif os.path.exists(path):
                    os.remove(path)
                write()
                codes = []
                for _ in range(2):
                    self.write_login()
                    codes.append(self.invoke(grazr.swap)[0])

                self.assertEqual(codes, [0, 0], "ignored whole: the flag on personal changed nothing")
                self.assertEqual(self.log().count("so it is ignored"), 1)

    def test_a_decision_is_the_same_with_the_file_absent_or_ignored(self):
        outcomes = []
        for write in (lambda: None, lambda: self.hints(version=9)):
            self.rotations.clear()
            write()
            self.write_account_snapshot("uuid-work", remaining=1)
            self.write_below_readings(2)
            self.invoke(grazr.decide)
            outcomes.append([rotation[2:4] for rotation in self.rotations])

        self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(outcomes[0], [("uuid-work", "uuid-personal")])

    def test_advice_about_the_active_account_triggers_nothing(self):
        self.hints({"work": {"needs_login": True, "reading": self.low_reading()}})
        self.write_account_snapshot("uuid-work", remaining=90)

        self.invoke(grazr.decide)

        self.assertEqual(self.rotations, [])


class ReserveEndsWithTheWeekTest(unittest.TestCase):
    NOW = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)

    def week(self, remaining, hours):
        return [core.Limit("weekly_all", "all", "weekly", remaining, self.NOW + timedelta(hours=hours))]

    def test_kept_until_the_last_hour(self):
        self.assertFalse(core.reserve_ended(self.week(5, 1.01), self.NOW))
        self.assertTrue(core.reserve_ended(self.week(5, 1), self.NOW))

    def test_a_week_that_has_ended_or_no_reading_says_nothing(self):
        self.assertFalse(core.reserve_ended(self.week(5, -1), self.NOW))
        self.assertFalse(core.reserve_ended(None, self.NOW))
        self.assertFalse(core.reserve_ended([], self.NOW))

    def test_a_model_limit_does_not_end_it(self):
        limits = [core.Limit("weekly_opus", "opus", "weekly", 5, self.NOW + timedelta(minutes=30))]
        self.assertFalse(core.reserve_ended(limits, self.NOW))

    def test_the_account_can_be_chosen_and_kept_in_its_last_hour(self):
        config = SimpleNamespace(account_thresholds={"chat": {"weekly": 6, "session": 6}})
        chat = core.Account("id-chat", "chat", self.week(5, 0.5))
        self.assertEqual(grazr._per_account(config, [chat], self.NOW), {})
        thresholds = {"session": 5, "weekly": 2}
        work = core.Account("id-work", "work", self.week(50, 100))
        self.assertEqual(
            core.next_account("id-work", [work, chat], self.NOW, thresholds, grazr._per_account(config, [work, chat], self.NOW)),
            "id-chat",
        )
        self.assertEqual(core.decide(chat.snapshot, "id-chat", [work, chat], self.NOW, thresholds, {}), "stay")

    def test_it_holds_before_then(self):
        config = SimpleNamespace(account_thresholds={"chat": {"weekly": 6}})
        chat = core.Account("id-chat", "chat", self.week(5, 2))
        self.assertEqual(grazr._per_account(config, [chat], self.NOW), {"id-chat": {"weekly": 6}})


class ApprovedMovesTest(unittest.TestCase):
    """Claude stops a session when the sign-in moves to another account, until
    the move is approved. An approval is one key in the top-level
    `approvedAccountMoves` map of Claude's config, for one direction only. The
    uuids here are made up."""

    ONE = {"accountUuid": "aaaaaaaa-0000-4000-8000-000000000001", "organizationUuid": "bbbbbbbb-0000-4000-8000-00000000000a"}
    TWO = {"accountUuid": "aaaaaaaa-0000-4000-8000-000000000002", "organizationUuid": "bbbbbbbb-0000-4000-8000-00000000000a"}
    THREE = {"accountUuid": "aaaaaaaa-0000-4000-8000-000000000003", "organizationUuid": "bbbbbbbb-0000-4000-8000-00000000000a"}
    OUTSIDER = {"accountUuid": "aaaaaaaa-0000-4000-8000-000000000004", "organizationUuid": "bbbbbbbb-0000-4000-8000-00000000000b"}

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.accounts_dir = os.path.join(self.directory, "accounts")
        os.mkdir(self.accounts_dir)
        self.config_path = os.path.join(self.directory, ".claude.json")
        self.paths = claude.Paths(
            config_path=self.config_path, config_dir=self.directory, accounts_dir=self.accounts_dir
        )

    def key(self, leaving, arriving):
        return "login:%s:%s>login:%s:%s" % (
            leaving["accountUuid"], leaving["organizationUuid"],
            arriving["accountUuid"], arriving["organizationUuid"],
        )

    def write_config(self, config):
        with open(self.config_path, "w") as handle:
            json.dump(config, handle)

    def read_config(self):
        with open(self.config_path) as handle:
            return json.load(handle)

    def moves(self):
        return self.read_config().get("approvedAccountMoves", {})

    def enrolled(self, *identities):
        for identity in identities:
            with open(os.path.join(self.accounts_dir, identity["accountUuid"] + ".json"), "w") as handle:
                json.dump({"name": identity["accountUuid"][-1], "oauthAccount": identity}, handle)

    # -- the key and the pairs

    def test_the_key_names_both_logins_with_the_arrow_between_them(self):
        self.assertEqual(
            claude.move_key(self.ONE, self.TWO),
            "login:aaaaaaaa-0000-4000-8000-000000000001:bbbbbbbb-0000-4000-8000-00000000000a"
            ">login:aaaaaaaa-0000-4000-8000-000000000002:bbbbbbbb-0000-4000-8000-00000000000a",
        )

    def test_an_identity_without_an_organisation_has_no_key(self):
        self.assertIsNone(claude.move_key({"accountUuid": self.ONE["accountUuid"]}, self.TWO))
        self.assertIsNone(claude.move_key(self.ONE, {"accountUuid": "", "organizationUuid": "x"}))
        self.assertIsNone(claude.move_key(self.ONE, None))

    def test_the_pairs_are_both_directions_and_the_same_organisation_only(self):
        keys = claude.same_org_moves([self.ONE, self.TWO, self.OUTSIDER])

        self.assertEqual(sorted(keys), sorted([self.key(self.ONE, self.TWO), self.key(self.TWO, self.ONE)]))

    def test_n_accounts_in_one_organisation_make_n_times_n_minus_one_keys(self):
        self.assertEqual(len(claude.same_org_moves([self.ONE, self.TWO, self.THREE])), 6)

    # -- the fixture test the change is held to

    def test_a_sample_config_keeps_every_key_and_gains_only_the_same_organisation_pairs(self):
        before = {
            "oauthAccount": dict(self.ONE, displayName="A name"),
            "projects": {"/some/project": {"history": [1, 2, 3]}},
            "numStartups": 7,
            "approvedAccountMoves": {self.key(self.ONE, self.TWO): True, "login:kept:elsewhere>login:also:kept": True},
        }
        self.write_config(before)
        self.enrolled(self.ONE, self.TWO, self.THREE, self.OUTSIDER)

        added, problem = claude.approve_moves(self.paths, [self.ONE, self.TWO, self.THREE, self.OUTSIDER])

        self.assertIsNone(problem)
        after = self.read_config()
        for untouched in ("oauthAccount", "projects", "numStartups"):
            self.assertEqual(after[untouched], before[untouched])
        expected = set(before["approvedAccountMoves"]) | set(claude.same_org_moves([self.ONE, self.TWO, self.THREE]))
        self.assertEqual(set(after["approvedAccountMoves"]), expected)
        self.assertTrue(all(value is True for value in after["approvedAccountMoves"].values()))
        # Five were missing: six pairs, one already approved.
        self.assertEqual(len(added), 5)
        outsider = self.OUTSIDER["accountUuid"]
        self.assertFalse([key for key in after["approvedAccountMoves"] if outsider in key])

    # -- merge, never replace

    def test_an_approval_already_in_the_map_is_left_exactly_as_it_is(self):
        self.write_config({"approvedAccountMoves": {self.key(self.ONE, self.TWO): False}})

        added, _ = claude.approve_moves(self.paths, [self.ONE, self.TWO])

        self.assertEqual(self.moves()[self.key(self.ONE, self.TWO)], False)
        self.assertEqual(added, [self.key(self.TWO, self.ONE)])

    def test_nothing_is_written_when_nothing_is_missing(self):
        self.write_config({"approvedAccountMoves": {k: True for k in claude.same_org_moves([self.ONE, self.TWO])}})

        with mock.patch.object(atomic, "write") as write:
            added, problem = claude.approve_moves(self.paths, [self.ONE, self.TWO])

        self.assertEqual((added, problem), ([], None))
        write.assert_not_called()

    def test_a_map_of_an_unexpected_shape_is_not_replaced(self):
        self.write_config({"approvedAccountMoves": ["not", "a", "map"]})

        added, problem = claude.approve_moves(self.paths, [self.ONE, self.TWO])

        self.assertEqual(added, [])
        self.assertTrue(problem)
        self.assertEqual(self.read_config()["approvedAccountMoves"], ["not", "a", "map"])

    def test_the_file_is_read_again_just_before_the_write(self):
        """Running sessions rewrite the config every few minutes, so a copy
        taken before the lock is already out of date."""
        self.write_config({"numStartups": 1})
        real_lock = claude._config_lock

        @contextlib.contextmanager
        def lock_then_a_session_writes(path):
            with real_lock(path) as renew:
                self.write_config({"numStartups": 2, "addedByASession": True})
                yield renew

        with mock.patch.object(claude, "_config_lock", lock_then_a_session_writes):
            claude.approve_moves(self.paths, [self.ONE, self.TWO])

        after = self.read_config()
        self.assertEqual(after["numStartups"], 2)
        self.assertTrue(after["addedByASession"])
        self.assertEqual(len(after["approvedAccountMoves"]), 2)

    def test_a_config_claude_is_writing_is_a_problem_not_a_crash(self):
        self.write_config({"numStartups": 1})
        os.mkdir(self.config_path + ".lock")

        added, problem = claude.approve_moves(self.paths, [self.ONE, self.TWO], sleep=lambda seconds: None)

        self.assertEqual(added, [])
        self.assertTrue(problem)
        self.assertEqual(self.read_config(), {"numStartups": 1})

    def test_a_missing_or_unreadable_config_is_a_problem_not_a_crash(self):
        self.assertEqual(claude.approve_moves(self.paths, [self.ONE, self.TWO])[0], [])
        with open(self.config_path, "w") as handle:
            handle.write("{not json")
        added, problem = claude.approve_moves(self.paths, [self.ONE, self.TWO])
        self.assertEqual(added, [])
        self.assertTrue(problem)

    # -- at a swap

    def swap_fixture(self, arriving=None):
        arriving = arriving or self.TWO
        self.write_config({"oauthAccount": dict(self.ONE), "projects": {}})
        self.enrolled(self.ONE, arriving)
        return FakeStore(live="LIVE-ONE", parked={arriving["accountUuid"]: "PARKED-TWO"})

    def test_a_swap_approves_both_directions_before_it_switches(self):
        store = self.swap_fixture()
        seen = []
        real_write_live = store.write_live

        def write_live(blob):
            seen.append(dict(self.moves()))
            real_write_live(blob)

        store.write_live = write_live

        claude.rotate(self.paths, store, self.ONE["accountUuid"], self.TWO["accountUuid"], None)

        self.assertEqual(
            set(seen[0]), {self.key(self.ONE, self.TWO), self.key(self.TWO, self.ONE)}
        )
        self.assertEqual(self.read_config()["oauthAccount"]["accountUuid"], self.TWO["accountUuid"])

    def test_a_swap_reports_what_it_approved(self):
        store = self.swap_fixture()
        reported = []

        claude.rotate(
            self.paths, store, self.ONE["accountUuid"], self.TWO["accountUuid"], None,
            on_moves=lambda added, problem: reported.append((sorted(added), problem)),
        )

        self.assertEqual(reported, [(sorted([self.key(self.ONE, self.TWO), self.key(self.TWO, self.ONE)]), None)])

    def test_a_swap_between_two_organisations_approves_nothing(self):
        store = self.swap_fixture(arriving=self.OUTSIDER)

        claude.rotate(self.paths, store, self.ONE["accountUuid"], self.OUTSIDER["accountUuid"], None)

        self.assertEqual(self.moves(), {})
        self.assertEqual(self.read_config()["oauthAccount"]["accountUuid"], self.OUTSIDER["accountUuid"])

    def test_a_swap_that_cannot_approve_still_swaps_and_says_why(self):
        store = self.swap_fixture()
        reported = []

        with mock.patch.object(claude, "_merge_approved_moves", side_effect=OSError("disk full")):
            claude.rotate(
                self.paths, store, self.ONE["accountUuid"], self.TWO["accountUuid"], None,
                on_moves=lambda added, problem: reported.append((added, problem)),
            )

        self.assertEqual(self.read_config()["oauthAccount"]["accountUuid"], self.TWO["accountUuid"])
        self.assertEqual(store.live, "PARKED-TWO")
        self.assertEqual(reported[0][0], [])
        self.assertIn("disk full", reported[0][1])

    def test_the_leaving_login_is_read_from_the_live_config_not_the_saved_copy(self):
        """The saved identity can be older than the login Claude is on."""
        store = self.swap_fixture()
        stale = dict(self.ONE, organizationUuid="bbbbbbbb-0000-4000-8000-00000000000b")
        self.enrolled(stale)

        claude.rotate(self.paths, store, self.ONE["accountUuid"], self.TWO["accountUuid"], None)

        self.assertIn(self.key(self.ONE, self.TWO), self.moves())

    # -- at enrolment

    def test_enrolling_approves_every_pair_of_enrolled_accounts_both_ways(self):
        self.write_config({"oauthAccount": dict(self.THREE), "projects": {}})
        self.enrolled(self.ONE, self.TWO, self.OUTSIDER)
        store = FakeStore(live="LIVE-THREE")
        reported = []

        claude.enrol(self.paths, store, "three", on_moves=lambda a, p: reported.append((a, p)))

        self.assertEqual(
            set(self.moves()), set(claude.same_org_moves([self.ONE, self.TWO, self.THREE]))
        )
        self.assertEqual(len(reported[0][0]), 6)

    def test_enrolling_from_an_isolated_login_approves_in_the_live_config(self):
        self.write_config({"oauthAccount": dict(self.ONE)})
        self.enrolled(self.ONE)
        source = os.path.join(self.directory, "isolated")
        os.mkdir(source)
        with open(os.path.join(source, ".claude.json"), "w") as handle:
            json.dump({"oauthAccount": dict(self.TWO)}, handle)
        store = FakeStore(live="LIVE-ONE", isolated={source: "ISOLATED-TWO"})

        claude.enrol(self.paths, store, "two", source)

        self.assertEqual(set(self.moves()), set(claude.same_org_moves([self.ONE, self.TWO])))
        with open(os.path.join(source, ".claude.json")) as handle:
            self.assertNotIn("approvedAccountMoves", json.load(handle))

    def test_enrolling_still_enrols_when_the_approvals_cannot_be_written(self):
        self.write_config({"oauthAccount": dict(self.TWO)})
        self.enrolled(self.ONE)
        store = FakeStore(live="LIVE-TWO")
        reported = []

        with mock.patch.object(claude, "_merge_approved_moves", side_effect=OSError("read-only")):
            identifier = claude.enrol(self.paths, store, "two", on_moves=lambda a, p: reported.append(p))

        self.assertEqual(identifier, self.TWO["accountUuid"])
        self.assertIn("read-only", reported[0])


    # -- finishing an interrupted swap, and a config Claude is holding

    def test_finishing_an_interrupted_swap_approves_the_login_it_switches_to(self):
        """A swap that was interrupted after the credential moved is finished
        by the next swap, to whichever account was already installed. The
        approvals belong to that move, not to the one just asked for."""
        self.write_config({"oauthAccount": dict(self.ONE), "projects": {}})
        self.enrolled(self.ONE, self.TWO, self.THREE)
        store = FakeStore(
            live=_login(access="one"),
            parked={
                self.TWO["accountUuid"]: _login(access="two"),
                self.THREE["accountUuid"]: _login(access="three"),
            },
        )
        with mock.patch.object(claude, "_merge_approved_moves", side_effect=OSError("down")), \
                mock.patch.object(claude, "_merge_oauth_account", side_effect=OSError("killed")):
            with self.assertRaises(OSError):
                claude.rotate(self.paths, store, self.ONE["accountUuid"], self.TWO["accountUuid"], None)
        self.assertEqual(self.moves(), {})

        with self.assertRaises(RuntimeError) as finished:
            claude.rotate(self.paths, store, self.ONE["accountUuid"], self.THREE["accountUuid"], None)

        self.assertIn("Finished a swap to", str(finished.exception))
        self.assertEqual(self.read_config()["oauthAccount"]["accountUuid"], self.TWO["accountUuid"])
        self.assertEqual(
            set(self.moves()), {self.key(self.ONE, self.TWO), self.key(self.TWO, self.ONE)}
        )

    def test_a_busy_config_is_tried_again_after_a_moment(self):
        self.write_config({"numStartups": 1})
        lock = self.config_path + ".lock"
        os.mkdir(lock)
        pauses = []

        def pause(seconds):
            pauses.append(seconds)
            os.rmdir(lock)

        added, problem = claude.approve_moves(self.paths, [self.ONE, self.TWO], sleep=pause)

        self.assertIsNone(problem)
        self.assertEqual(len(added), 2)
        self.assertEqual(len(pauses), 1)

    def test_a_config_that_stays_busy_is_given_up_on_after_a_few_tries(self):
        self.write_config({"numStartups": 1})
        os.mkdir(self.config_path + ".lock")
        pauses = []

        added, problem = claude.approve_moves(self.paths, [self.ONE, self.TWO], sleep=pauses.append)

        self.assertEqual(added, [])
        self.assertIn("writing its config", problem)
        self.assertEqual(pauses, [claude.MOVES_RETRY_SECONDS] * (claude.MOVES_ATTEMPTS - 1))
        self.assertEqual(claude.MOVES_RETRY_SECONDS, 1.0)

    def test_a_problem_that_waiting_cannot_fix_is_not_retried(self):
        self.write_config({"approvedAccountMoves": ["not a map"]})
        pauses = []

        claude.approve_moves(self.paths, [self.ONE, self.TWO], sleep=pauses.append)

        self.assertEqual(pauses, [])

    def test_every_enrolled_pair_can_be_approved_in_one_go(self):
        self.write_config({"oauthAccount": dict(self.ONE)})
        self.enrolled(self.ONE, self.TWO, self.THREE)

        added, problem = claude.approve_enrolled_moves(self.paths)

        self.assertIsNone(problem)
        self.assertEqual(len(added), 6)


class PendingMovesTest(unittest.TestCase):
    """Approvals that could not be written are not forgotten: the next swap
    writes them."""

    def setUp(self):
        self.state_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.state_dir, True)
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.accounts_dir = os.path.join(self.directory, "accounts")
        os.mkdir(self.accounts_dir)
        self.config_path = os.path.join(self.directory, ".claude.json")
        self.paths = claude.Paths(
            config_path=self.config_path, config_dir=self.directory, accounts_dir=self.accounts_dir
        )
        self.runtime = grazr.Runtime(paths=self.paths, store=None, state_dir=self.state_dir, config=None)
        self.one = {"accountUuid": "aaaaaaaa-0000-4000-8000-000000000001", "organizationUuid": "bbbbbbbb-0000-4000-8000-00000000000a"}
        self.two = {"accountUuid": "aaaaaaaa-0000-4000-8000-000000000002", "organizationUuid": "bbbbbbbb-0000-4000-8000-00000000000a"}
        for identity in (self.one, self.two):
            with open(os.path.join(self.accounts_dir, identity["accountUuid"] + ".json"), "w") as handle:
                json.dump({"name": identity["accountUuid"][-1], "oauthAccount": identity}, handle)
        with open(self.config_path, "w") as handle:
            json.dump({"oauthAccount": self.one}, handle)

    def test_a_problem_marks_the_approvals_pending(self):
        grazr._record_moves(self.state_dir, NOW, [], "Claude is writing its config")

        self.assertTrue(grazr._moves_pending(self.state_dir))

    def test_nothing_pending_when_nothing_went_wrong(self):
        grazr._record_moves(self.state_dir, NOW, ["k1"], None)

        self.assertFalse(grazr._moves_pending(self.state_dir))

    def test_settling_writes_every_enrolled_pair_and_clears_the_mark(self):
        grazr._record_moves(self.state_dir, NOW, [], "busy")

        grazr._settle_pending_moves(self.runtime, NOW)

        with open(self.config_path) as handle:
            self.assertEqual(len(json.load(handle)["approvedAccountMoves"]), 2)
        self.assertFalse(grazr._moves_pending(self.state_dir))

    def test_settling_does_nothing_when_nothing_is_pending(self):
        with mock.patch.object(claude, "approve_enrolled_moves") as approve:
            grazr._settle_pending_moves(self.runtime, NOW)

        approve.assert_not_called()

    def test_a_config_that_is_valid_json_but_not_an_object_never_escapes_a_swap(self):
        """A swap has already happened when the pending approvals are settled,
        so nothing they hit may escape and fail it."""
        grazr._record_moves(self.state_dir, NOW, [], "busy")
        with open(self.config_path, "w") as handle:
            json.dump(["not", "an", "object"], handle)

        grazr._settle_pending_moves(self.runtime, NOW)

        self.assertTrue(grazr._moves_pending(self.state_dir))

    def test_whatever_goes_wrong_while_settling_is_left_for_the_next_swap(self):
        grazr._record_moves(self.state_dir, NOW, [], "busy")

        with mock.patch.object(claude, "approve_enrolled_moves", side_effect=KeyError("x")):
            grazr._settle_pending_moves(self.runtime, NOW)

        self.assertTrue(grazr._moves_pending(self.state_dir))

    def test_a_config_still_busy_leaves_the_mark_for_the_next_swap(self):
        grazr._record_moves(self.state_dir, NOW, [], "busy")
        os.mkdir(self.config_path + ".lock")

        with mock.patch.object(claude.time, "sleep"):
            grazr._settle_pending_moves(self.runtime, NOW)

        self.assertTrue(grazr._moves_pending(self.state_dir))


class SwapSettlesPendingMovesTest(EnrolledPairFixture):
    def test_a_swap_settles_what_an_earlier_write_left_pending(self):
        grazr._record_moves(self.state_dir, NOW, [], "busy")

        with mock.patch.object(grazr, "_settle_pending_moves") as settle:
            self.invoke(grazr.swap)

        self.assertEqual(settle.call_count, 1)


class StillPromptedTest(unittest.TestCase):
    """The approval key format is not documented and may change. When a session
    still asks about a move grazr approved, grazr says so in its log instead of
    leaving every pane stalled with no explanation."""

    PROMPT = "This session belongs to another account. Send a message to see your options."

    def setUp(self):
        self.state_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.state_dir, True)
        patcher = mock.patch.dict(os.environ, {"HERDR_BIN_PATH": "/herdr"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def spawn(self, screens):
        def run(arguments, **_):
            if arguments[1:3] == ["agent", "list"]:
                agents = [{"agent": "claude", "pane_id": pane} for pane in screens]
                return SimpleNamespace(returncode=0, stdout=json.dumps({"result": {"agents": agents}}))
            if arguments[1:3] == ["pane", "read"]:
                return SimpleNamespace(returncode=0, stdout=screens[arguments[3]])
            raise AssertionError(arguments)

        return run

    def log(self):
        try:
            with open(os.path.join(self.state_dir, grazr.LOG)) as handle:
                return handle.read()
        except OSError:
            return ""

    def test_recording_what_was_approved_keeps_it_for_later(self):
        grazr._record_moves(self.state_dir, NOW, ["k1", "k2"], None)

        self.assertEqual(grazr._recorded_moves(self.state_dir), ["k1", "k2"])
        self.assertIn("Approved 2 account moves", self.log())

    def test_a_problem_writing_them_is_logged(self):
        grazr._record_moves(self.state_dir, NOW, [], "Claude is writing its config")

        self.assertIn("Could not approve account moves: Claude is writing its config", self.log())
        self.assertEqual(grazr._recorded_moves(self.state_dir), [])

    def test_a_pane_still_asking_after_grazr_approved_is_logged(self):
        grazr._record_moves(self.state_dir, NOW, ["k1"], None)

        line = grazr.note_moves_still_prompted(self.state_dir, NOW, self.spawn({"p1": self.PROMPT}))

        self.assertIn("may still be asking", line)
        self.assertIn("approvedAccountMoves", self.log())

    def test_the_line_says_how_long_ago_grazr_approved_and_that_an_old_prompt_looks_the_same(self):
        grazr._record_moves(self.state_dir, NOW, ["k1"], None)
        long_ago = time.time() - 7 * 60
        os.utime(os.path.join(self.state_dir, grazr.APPROVED_MOVES_FILE), (long_ago, long_ago))

        line = grazr.note_moves_still_prompted(self.state_dir, NOW, self.spawn({"p1": self.PROMPT}))

        self.assertIn("approved moves 7 min ago", line)
        self.assertIn("old prompt", line)

    def test_the_line_does_not_claim_an_age_it_cannot_read(self):
        grazr._record_moves(self.state_dir, NOW, ["k1"], None)

        with mock.patch.object(grazr.os.path, "getmtime", side_effect=OSError("gone")):
            line = grazr.note_moves_still_prompted(self.state_dir, NOW, self.spawn({"p1": self.PROMPT}))

        self.assertIn("may still be asking", line)
        self.assertNotIn("min ago", line)
        self.assertNotIn(" 0 min", line)

    def test_it_is_logged_once_while_it_lasts(self):
        grazr._record_moves(self.state_dir, NOW, ["k1"], None)
        spawn = self.spawn({"p1": self.PROMPT})

        grazr.note_moves_still_prompted(self.state_dir, NOW, spawn)
        again = grazr.note_moves_still_prompted(self.state_dir, NOW, spawn)

        self.assertIsNone(again)
        self.assertEqual(self.log().count("may still be asking"), 1)

    def test_a_pane_that_is_not_asking_logs_nothing(self):
        grazr._record_moves(self.state_dir, NOW, ["k1"], None)

        self.assertIsNone(grazr.note_moves_still_prompted(self.state_dir, NOW, self.spawn({"p1": "all good"})))
        self.assertNotIn("still be asking", self.log())

    def test_nothing_grazr_approved_means_nothing_to_blame(self):
        """A prompt for a move grazr never wrote (another organisation) is the
        prompt working as it should."""
        self.assertIsNone(grazr.note_moves_still_prompted(self.state_dir, NOW, self.spawn({"p1": self.PROMPT})))
        self.assertEqual(self.log(), "")

    def test_a_herdr_that_cannot_be_read_is_not_an_error(self):
        grazr._record_moves(self.state_dir, NOW, ["k1"], None)

        def broken(arguments, **_):
            raise OSError("gone")

        self.assertIsNone(grazr.note_moves_still_prompted(self.state_dir, NOW, broken))


if __name__ == "__main__":
    unittest.main()

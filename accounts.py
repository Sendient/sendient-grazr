"""The accounts grazr enrolled, as files under its own state directory.

Nothing here is Claude's. An entry holds an identity from a Claude login, but
the file, its name and the parked snapshot are grazr's own.
"""

import contextlib
import fcntl
import json
import os
import uuid
from datetime import datetime, timezone

import atomic
import core


def parse_time(value):
    """A bare timestamp would raise when compared against an aware `now`, deep
    inside the decision. It lives here rather than in claude.py so this module
    depends on nothing above it."""
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    parsed = parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    # A record from before the rounding can carry a fraction of a second, and
    # a reading of the same window has to match it.
    return datetime.fromtimestamp(round(parsed.timestamp() / 60) * 60, timezone.utc)


def account_id(value):
    """The server's account id becomes a filename and a keychain service, so it
    has to be a plain uuid and nothing else."""
    try:
        # Compared case-insensitively: some providers return uppercase, and it
        # is the same account. The canonical lowercase form is what gets used.
        canonical = str(uuid.UUID(str(value)))
        if canonical == value.lower():
            return canonical
    except (AttributeError, TypeError, ValueError):
        pass
    raise RuntimeError("That login has no usable account identity: %r" % (value,))


def has_parked_credential(store, identifier):
    """An account whose parked credential went missing cannot be rotated to,
    and the only way to find out is to look."""
    return store.read_parked(identifier) is not None


def load(paths, names):
    """Enrolled accounts in the configured preference order. An unknown name is
    skipped rather than fatal, so a typo cannot stop rotation entirely."""
    by_name = {}
    for filename in sorted(os.listdir(paths.accounts_dir)):
        if filename.startswith(".") or not filename.endswith(".json"):
            continue
        identifier = filename[: -len(".json")]
        try:
            stored = read(paths, identifier)
        except (OSError, ValueError):
            continue
        # Valid JSON is not yet a valid account.
        if not isinstance(stored, dict) or not isinstance(stored.get("name", identifier), str):
            continue
        by_name[stored.get("name", identifier)] = core.Account(
            id=identifier,
            name=stored.get("name", identifier),
            snapshot=snapshot_from_json(stored.get("snapshot")),
        )
    if not names:
        return [by_name[name] for name in sorted(by_name)]
    return [by_name[name] for name in names if name in by_name]


def read(paths, identifier):
    with open(os.path.join(paths.accounts_dir, identifier + ".json")) as handle:
        return json.load(handle)


def write(paths, identifier, account):
    """Metadata only -- never a secret. The credential lives in the store."""
    atomic.write(
        os.path.join(paths.accounts_dir, identifier + ".json"),
        json.dumps(account, indent=2),
    )


def record_snapshot(paths, identifier, snapshot):
    """Best-effort: the swap has already happened, so an account we never
    enrolled is nothing to record against rather than a reason to fail."""
    try:
        account = read(paths, identifier)
    except (OSError, ValueError):
        return
    account["snapshot"] = snapshot_to_json(snapshot)
    write(paths, identifier, account)


# Extra-usage marks live in a small file of their own, not in the account
# files, so recording one cannot overwrite a snapshot or a marker that a swap
# saved at the same moment. Times are epoch seconds, kept as seen.
EXTRA_USAGE_FILE = ".extra-usage.json"

# A refusal cached just after a swap may be the outgoing pane's. Reasons for the
# account a swap is installing are ignored for this long.
ARRIVAL_GUARD_SECONDS = 300

# A mark dated this far ahead of the clock is not believed.
CLOCK_SKEW_SECONDS = 60


@contextlib.contextmanager
def _extra_usage_lock(paths):
    handle = open(os.path.join(paths.accounts_dir, ".extra-usage.lock"), "a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        handle.close()


def _read_extra_usage(paths):
    """The marks file as a well-formed dict, whatever is on disk."""
    try:
        with open(os.path.join(paths.accounts_dir, EXTRA_USAGE_FILE)) as handle:
            stored = json.load(handle)
    except (OSError, ValueError):
        stored = None
    stored = stored if isinstance(stored, dict) else {}
    marks = stored.get("marks") if isinstance(stored.get("marks"), dict) else {}
    arriving = stored.get("arriving") if isinstance(stored.get("arriving"), dict) else None
    return {"marks": marks, "arriving": arriving}


def _seconds(value, now):
    """A time in the past, or one within the clock skew of now; None otherwise."""
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value != value:
        return None
    return value if 0 < value <= now + CLOCK_SKEW_SECONDS else None


def _update_extra_usage(paths, change):
    with _extra_usage_lock(paths):
        stored = _read_extra_usage(paths)
        change(stored)
        atomic.write(os.path.join(paths.accounts_dir, EXTRA_USAGE_FILE), json.dumps(stored))


def mark_arriving(paths, identifier, now):
    """Before a swap commits the identity: reasons for this account are not
    read for a few minutes."""
    _update_extra_usage(paths, lambda stored: stored.update(
        arriving={"account": identifier, "at": now.timestamp()}
    ))


def record_extra_usage(paths, identifier, present, reason, now):
    """What the cached reason says about this account's extra usage. A
    recognised cap sets the mark, and sets it again once the stored one has
    lapsed; a reason that is present and empty clears it; anything else,
    `fetch_error` included, changes nothing."""
    seconds = now.timestamp()

    def change(stored):
        guard = stored["arriving"]
        if guard and guard.get("account") == identifier:
            began = _seconds(guard.get("at"), seconds)
            if began is not None and seconds - began < ARRIVAL_GUARD_SECONDS:
                return
        marks = stored["marks"]
        if reason in core.MEMBER_CAP_REASONS or reason in core.ORG_CAP_REASONS:
            held = marks.get(identifier)
            if (
                isinstance(held, dict)
                and held.get("reason") == reason
                and _mark_live(held, now) is not None
            ):
                return
            marks[identifier] = {"reason": reason, "at": seconds}
        elif reason is None or reason == "":
            marks.pop(identifier, None)

    if present:
        _update_extra_usage(paths, change)


def _mark_live(mark, now):
    """The time a mark began, if it is one to believe and has not lapsed."""
    began = _seconds(mark.get("at"), now.timestamp()) if isinstance(mark, dict) else None
    if began is None:
        return None
    try:
        started = datetime.fromtimestamp(began, timezone.utc)
        return started if now < core.cap_expires(started) else None
    except (OverflowError, OSError, ValueError):
        return None


def extra_usage_marks(paths, enrolled, now):
    """(id, organisation, reason, began) for each enrolled account, with no
    reason for one whose mark is missing, malformed, from the future or lapsed."""
    stored = _read_extra_usage(paths)["marks"]
    marks = []
    for entry in enrolled:
        mark = stored.get(entry.id)
        began = _mark_live(mark, now)
        reason = mark["reason"] if began and isinstance(mark.get("reason"), str) else None
        try:
            organisation = (read(paths, entry.id).get("oauthAccount") or {}).get("organizationUuid")
        except (OSError, ValueError, AttributeError):
            organisation = None
        marks.append((entry.id, organisation, reason, began if reason else None))
    return marks


def mark_first_reading_due(paths, identifier, due=True):
    """Set by the swap that installs this account, cleared by the first
    reading that shows a turn on it."""
    try:
        account = read(paths, identifier)
    except (OSError, ValueError):
        return
    if due:
        account["first_reading_due"] = True
    else:
        account.pop("first_reading_due", None)
    write(paths, identifier, account)


def first_reading_due(paths, identifier):
    try:
        return read(paths, identifier).get("first_reading_due") is True
    except (OSError, ValueError, AttributeError):
        return False


def snapshot_to_json(snapshot):
    if not isinstance(snapshot, list):
        return None
    return [
        {
            "kind": entry.kind,
            "scope": entry.scope,
            "group": entry.group,
            "remaining": entry.remaining,
            "resets_at": entry.resets_at.isoformat() if entry.resets_at else None,
        }
        for entry in snapshot
    ]


def snapshot_from_json(stored):
    """Anything unrecognised reads as never parked. A hand-edited account file
    must not take rotation out for every account."""
    if stored is None:
        return None
    try:
        limits = [
            core.Limit(
                kind=entry["kind"],
                scope=entry["scope"],
                group=entry["group"],
                remaining=entry["remaining"],
                resets_at=parse_time(entry["resets_at"]),
            )
            for entry in stored
        ]
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    # The decision compares these, and a string or a bool would compare wrong
    # rather than raise.
    if all(
        isinstance(entry.kind, str)
        and isinstance(entry.group, str)
        and isinstance(entry.remaining, (int, float))
        and not isinstance(entry.remaining, bool)
        for entry in limits
    ):
        return limits
    return None

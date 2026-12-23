"""The accounts grazr enrolled, as files under its own state directory.

Nothing here is Claude's. An entry holds an identity from a Claude login, but
the file, its name and the parked snapshot are grazr's own.
"""

import json
import os
import uuid
from datetime import datetime, timedelta, timezone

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
            needs_login=stored.get("needs_login") is True,
        )
    if not names:
        return [by_name[name] for name in sorted(by_name)]
    return [by_name[name] for name in names if name in by_name]


def never_use_names(path, keys):
    """The account names or emails an operator-kept file bars, and a problem
    worth logging, or None. The file holds KEY=value lines; the named keys hold
    comma or space separated names, lowercased here. A file that cannot be read
    or lacks every named key bars nobody, so a missing list never stops a swap
    by itself."""
    try:
        with open(path) as handle:
            lines = handle.read().splitlines()
    except (OSError, UnicodeDecodeError):
        return set(), "The never-use file %s cannot be read, so no account is barred" % path
    names, found = set(), set()
    for line in lines:
        key, separator, value = line.strip().partition("=")
        key = key.strip()
        if not separator or key.startswith("#") or key not in keys:
            continue
        found.add(key)
        names |= {item.lower() for item in value.split("#", 1)[0].strip().strip("\"'").replace(",", " ").split()}
    missing = [key for key in keys if key not in found]
    return names, ("The never-use file %s has no %s" % (path, ", ".join(missing)) if missing else None)


def never_use_ids(paths, names):
    """The enrolled accounts a never-use list bars. An account is barred when
    any name it goes by (its file name, its id, its name, its email or the
    login's email) is on the list."""
    barred = set()
    if not names:
        return barred
    for filename in sorted(os.listdir(paths.accounts_dir)):
        if filename.startswith(".") or not filename.endswith(".json"):
            continue
        identifier = filename[: -len(".json")]
        try:
            stored = read(paths, identifier)
        except (OSError, ValueError):
            continue
        if not isinstance(stored, dict):
            continue
        oauth = stored.get("oauthAccount")
        known = (identifier, stored.get("name"), stored.get("email"), oauth.get("emailAddress") if isinstance(oauth, dict) else None)
        if names & {str(item).lower() for item in known if item}:
            barred.add(identifier)
    return barred


def read(paths, identifier):
    with open(os.path.join(paths.accounts_dir, identifier + ".json")) as handle:
        return json.load(handle)


def write(paths, identifier, account):
    """Metadata only -- never a secret. The credential lives in the store."""
    atomic.write(
        os.path.join(paths.accounts_dir, identifier + ".json"),
        json.dumps(account, indent=2),
    )


def record_snapshot(paths, identifier, snapshot, below=None):
    """Best-effort: the swap has already happened, so an account we never
    enrolled is nothing to record against rather than a reason to fail.
    `below` says whether this reading is under the account's thresholds: it
    counts the readings in a row that were, and a reading that is not ends the
    run. None, for a parked account nobody read, leaves the count alone."""
    try:
        account = read(paths, identifier)
    except (OSError, ValueError):
        return
    account["snapshot"] = snapshot_to_json(snapshot)
    if below is not None:
        account["below_readings"] = account.get("below_readings", 0) + 1 if below else 0
    write(paths, identifier, account)


def mark_first_reading_due(paths, identifier, due=True):
    """Set by the swap that installs this account, cleared by the first
    reading that shows a turn on it."""
    try:
        account = read(paths, identifier)
    except (OSError, ValueError):
        return
    if due:
        account["first_reading_due"] = True
        # A run of low readings from before it was parked says nothing now.
        account.pop("below_readings", None)
    else:
        account.pop("first_reading_due", None)
    write(paths, identifier, account)


def mark_needs_login(paths, identifier):
    """grazr's own mark: this login did not arrive. Enrolling the account again
    writes its file afresh, which clears it."""
    try:
        account = read(paths, identifier)
    except (OSError, ValueError):
        return
    account["needs_login"] = True
    write(paths, identifier, account)


HINTS_FILE = "oracle-hints.json"
HINTS_MAX_BYTES = 64 * 1024


def read_hints(state_dir, now, max_age_minutes):
    """Advice an outside monitor may leave in the state directory, as (advice,
    written, problem). grazr never writes it and trusts none of it: only
    `needs_login` flags and status-line-shaped readings, by lower-cased account
    name or id, are kept. A file that is old, too large, malformed, of another
    version or unreadable is ignored whole, with a problem to log. A missing
    file is no problem."""
    path = os.path.join(state_dir, HINTS_FILE)
    try:
        modified = datetime.fromtimestamp(os.path.getmtime(path), timezone.utc)
        with open(path, "rb") as handle:
            raw = handle.read(HINTS_MAX_BYTES + 1)
    except FileNotFoundError:
        return {}, None, None
    except OSError:
        return {}, None, "The advice file %s cannot be read, so it is ignored" % path
    ignored = "The advice file %s is %%s, so it is ignored" % path
    if len(raw) > HINTS_MAX_BYTES:
        return {}, None, ignored % "too large"
    try:
        document = json.loads(raw.decode())
        if document["version"] != 1 or isinstance(document["version"], bool):
            return {}, None, ignored % "of an unknown version"
        written = parse_time(document["written_at"])
        entries = document["accounts"]
        if written is None or not isinstance(entries, dict):
            raise ValueError("shape")
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return {}, None, ignored % "malformed"
    if now - min(written, modified) > timedelta(minutes=max_age_minutes):
        return {}, None, ignored % "older than %d minutes" % max_age_minutes
    kept = {}
    for name, entry in entries.items():
        if not isinstance(name, str) or not isinstance(entry, dict):
            continue
        flag = entry.get("needs_login") is True
        reading = snapshot_from_json(entry.get("reading")) if isinstance(entry.get("reading"), list) else None
        kept[name.strip().lower()] = (flag, reading)
    return kept, min(written, modified), None


def first_reading_due(paths, identifier):
    try:
        return read(paths, identifier).get("first_reading_due") is True
    except (OSError, ValueError, AttributeError):
        return False


def below_readings(paths, identifier):
    """How many readings in a row have been under this account's thresholds."""
    try:
        count = read(paths, identifier).get("below_readings", 0)
    except (OSError, ValueError, AttributeError):
        return 0
    return count if isinstance(count, int) and not isinstance(count, bool) else 0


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

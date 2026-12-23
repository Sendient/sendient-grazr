import contextlib
import hashlib
import json
import os
import shutil
import time
from collections import namedtuple
from datetime import datetime, timezone

import accounts
import atomic
import core

# proper-lockfile options Claude uses for .oauth_refresh.lock in the same binary.
OAUTH_LOCK_STALE_MS = 60_000

# Claude's saveConfigWithLock builds this path at runtime, so the name is not
# greppable. Its stale age is unpublished, so this matches the other lock.
CONFIG_LOCK_STALE_MS = 60_000

# `mcpOAuth` holds a login per MCP server, minted against that server and not
# against a Claude account, so it survives a swap. An allowlist, not "everything
# except the login": a key Claude adds later must not start crossing accounts.
CARRIED_CREDENTIAL_KEYS = ("mcpOAuth",)

# `primaryApiKey` is a raw key Claude reads back as an auth source, so a
# leftover spends the outgoing account's key on the incoming one. The caches
# describe its plan and model access. Claude re-fetches each on demand, so
# dropping them costs a request. `cachedUsageUtilization` is left in place:
# read_limits already discards it when it names another account.
ACCOUNT_SCOPED_CONFIG_KEYS = (
    "primaryApiKey",
    "customApiKeyResponses",
    "overageCreditGrantCache",
    "passesEligibilityCache",
    "passesLastSeenRemaining",
    "cachedExtraUsageDisabledReason",
    "orgModelDefaultCache",
    "modelAccessCache",
    "additionalModelCostsCache",
    "additionalModelOptionsCache",
)


@contextlib.contextmanager
def _proper_lock(path, stale_ms, busy_message):
    """Mirrors proper-lockfile, so grazr and Claude exclude each other: acquire
    by mkdir, treat a holder past its stale age as abandoned, and on release
    leave behind any lock whose mtime changed, since that one is Claude's.
    """
    try:
        os.mkdir(path)
    except FileExistsError:
        try:
            age_ms = (time.time() - os.path.getmtime(path)) * 1000
        except FileNotFoundError:
            # Released between the two calls. There is no holder to respect,
            # so fall through to the retake below rather than raising.
            age_ms = stale_ms
        if age_ms < stale_ms:
            raise RuntimeError(busy_message)
        # Another process may be breaking the same lock. The loser must back
        # off rather than assume it holds it too.
        try:
            os.rmdir(path)
        except FileNotFoundError:
            pass
        try:
            os.mkdir(path)
        except FileExistsError:
            raise RuntimeError(busy_message)
    held = [os.path.getmtime(path)]

    def renew():
        """Claude refreshes its own lock every 5s. Slow work must do the same,
        or the lock looks abandoned and Claude takes it."""
        os.utime(path, None)
        held[0] = os.path.getmtime(path)

    try:
        yield renew
    finally:
        held_since = held[0]
        try:
            if os.path.getmtime(path) == held_since:
                os.rmdir(path)
        except OSError:
            pass


def _oauth_refresh_lock(config_dir):
    """Held across a swap so a token refresh cannot rewrite the live item."""
    return _proper_lock(
        os.path.join(config_dir, ".oauth_refresh.lock"),
        OAUTH_LOCK_STALE_MS,
        "Claude is refreshing its token, so grazr is not swapping now",
    )


Paths = namedtuple("Paths", "config_path config_dir accounts_dir")


STATUSLINE_WINDOWS = (("five_hour", "session", "session"), ("seven_day", "weekly_all", "weekly"))


def _statusline_window(windows, window, kind, group):
    """One window as the status line reports it, or None when it is missing or
    carries no numeric used_percentage (Ultra's five-hour window is being removed,
    so Claude sends it as null, {} or not at all)."""
    entry = windows.get(window)
    if not isinstance(entry, dict):
        return None
    used = entry.get("used_percentage")
    if not isinstance(used, (int, float)) or isinstance(used, bool):
        return None
    return core.Limit(
        kind=kind,
        scope=None,
        group=group,
        remaining=max(0, 100 - used),
        resets_at=_from_unix(entry.get("resets_at")),
    )


def statusline_limits(payload):
    """The limits Claude hands its status-line command after every message, for
    the token the session is using. Each window is read on its own, so one that
    is unusable is left out and the others are kept. None when the payload has
    no readable rate_limits object at all, or when its windows read as nothing
    but carry fields without used_percentage, which is a renamed field and
    must reach the unreadable warning."""
    try:
        windows = json.loads(payload)["rate_limits"]
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    if not isinstance(windows, dict):
        return None
    limits = (_statusline_window(windows, window, kind, group) for window, kind, group in STATUSLINE_WINDOWS)
    limits = [limit for limit in limits if limit is not None]
    renamed = any(
        isinstance(windows.get(window), dict) and windows[window] and "used_percentage" not in windows[window]
        for window, _, _ in STATUSLINE_WINDOWS
    )
    return None if renamed and not limits else limits


def _from_unix(seconds):
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool):
        return None
    # Some builds send a fraction that drifts between payloads, and a window
    # is told by its reset time.
    return datetime.fromtimestamp(round(seconds / 60) * 60, timezone.utc)


def active_account(paths):
    """The account id the label names, in the one form slots and markers use:
    some providers return it in capitals."""
    try:
        with open(paths.config_path) as handle:
            label = (json.load(handle).get("oauthAccount") or {}).get("accountUuid") or None
    except (OSError, ValueError, AttributeError):
        return None
    return label.lower() if isinstance(label, str) else label


def enrol(paths, store, name, source_config_dir=None, on_moves=None):
    """Copy an existing login into grazr's keeping. Authentication is always
    Claude's own `claude auth login`; grazr never sees a password. `source_config_dir`
    is an isolated CLAUDE_CONFIG_DIR, so enrolling a second account never
    disturbs the live one."""
    config_path = (
        os.path.join(source_config_dir, ".claude.json")
        if source_config_dir
        else paths.config_path
    )
    blob = (
        store.read_isolated(source_config_dir) if source_config_dir else store.read_live()
    )
    if blob is None:
        raise RuntimeError("No login found. Run `claude auth login` first")

    with open(config_path) as handle:
        identity = (json.load(handle).get("oauthAccount") or {})
    account_id = accounts.account_id(identity.get("accountUuid"))

    # Accounts are looked up by name, so a duplicate hides one of them for good.
    for existing in accounts.load(paths, []):
        if existing.name == name and existing.id != account_id:
            raise RuntimeError("The name %r is already used by another account" % name)

    store.write_parked(account_id, _parkable(blob))
    accounts.write(
        paths,
        account_id,
        {
            "name": name,
            "email": identity.get("emailAddress"),
            "organization": identity.get("organizationName"),
            "oauthAccount": identity,
            "snapshot": None,
        },
    )
    _approve_enrolled_moves(paths, on_moves)
    return account_id


def discard_isolated_login(store, config_dir):
    """Remove the throwaway login enrolment used, stored credential and all.
    The copy grazr keeps is the parked one; this one is an untracked duplicate.

    Returns whether the credential is gone. Never raises: it is called from a
    finally, and masking the failure it is cleaning up after would hide the
    real problem.
    """
    removed = store.discard_isolated(config_dir)
    shutil.rmtree(config_dir, ignore_errors=True)
    return removed


class LabelMismatch(RuntimeError):
    """The live login is positively another enrolled account's, not the one the
    label names. Carries both ids and names so a caller can tell the person."""

    def __init__(self, labelled, labelled_name, matched, matched_name, message):
        super().__init__(message)
        self.labelled, self.labelled_name = labelled, labelled_name
        self.matched, self.matched_name = matched, matched_name


def rotate(paths, store, active_id, next_id, snapshot, on_moves=None):
    """Park the live credential under the account leaving, install the one
    arriving, and move the identity with it. Every refusal happens before the
    first write, and a failure part-way is resumed by the next attempt rather
    than parked over."""
    active_id = active_id.lower() if isinstance(active_id, str) else active_id
    override = settings_auth_override(paths.config_dir)
    if override:
        raise RuntimeError(
            "%s in settings.json puts Claude on API-key auth, so swapping the "
            "saved claude.ai login would change nothing. Unset it to let grazr "
            "rotate" % override
        )

    arriving = store.read_parked(next_id)
    if arriving is None:
        raise RuntimeError("No parked credential for %s. Enrol it again" % next_id)
    identity = accounts.read(paths, next_id)["oauthAccount"]
    # Read before the locks: each read can run to its timeout, and a lock
    # counts as abandoned after a minute. Only grazr writes these copies, and
    # every caller holds its rotation lock, so they do not change meanwhile.
    saved, unreadable = _saved_logins(paths, store, next_id, arriving)

    # Both locks before the first write. The identity write comes last, but its
    # lock can be busy too, and refusing after the credential moved is the whole
    # thing this order prevents.
    with _config_lock(paths.config_path) as renew_config, _oauth_refresh_lock(
        paths.config_dir
    ) as renew_oauth:

        def renew():
            renew_config()
            renew_oauth()

        # The account can change while grazr was preparing, for one `claude auth
        # login` is enough. Decided afresh on the next message.
        if active_account(paths) != active_id:
            raise RuntimeError(
                "The signed-in account changed while grazr was preparing the swap, so it is not swapping"
            )
        leaving = store.read_live()
        if leaving is None:
            raise RuntimeError("There is no live credential to park, so grazr is not swapping")
        renew()
        pending = _pending_swap(paths, store, active_id, leaving)
        renew()
        # The approvals are for the login this call actually moves to. An
        # interrupted swap to another account is finished first, so that is the
        # account arriving, not the one just asked for.
        arriving_identity = identity
        if pending is not None and pending["next"] != next_id:
            try:
                arriving_identity = accounts.read(paths, pending["next"])["oauthAccount"]
            except (OSError, ValueError, KeyError, TypeError):
                arriving_identity = None
        _approve_swap_moves(paths, arriving_identity, on_moves)
        renew()
        kept = unsure = None
        if pending is None:
            # The automatic routes skip such an account before they get here.
            # This is for a swap named by hand, and for any route that forgot.
            # Only a fresh swap: finishing one that was interrupted just writes
            # the identity, and must stay possible.
            dead = unusable_login(arriving)
            if dead:
                raise RuntimeError(
                    "The stored login for %s is no use: %s. Log it in again with enrol" % (next_id, dead)
                )
            # A resumed swap legitimately holds the arriving login, so only a
            # fresh one is checked, and before anything is written.
            unsure = _check_label(paths, active_id, leaving, saved, unreadable)
            parking = _parkable(leaving)
            # The marker goes first, so a retry can tell how far this got.
            keeping = _would_lose_a_working_login(store, active_id, parking)
            _write_swap_marker(paths, active_id, next_id, parking, keeping, arriving)
            if keeping:
                kept = ". The live login was signed out, so the saved copy of the account it left was kept"
            else:
                store.write_parked(active_id, parking)
            renew()
            store.write_live(_carry_shared_keys(arriving, leaving))
            renew()
        elif pending["next"] != next_id:
            _merge_oauth_account(
                paths.config_path, accounts.read(paths, pending["next"])["oauthAccount"]
            )
            _clear_swap_marker(paths)
            raise RuntimeError(
                "Finished a swap to %s that had been interrupted. Try again" % pending["next"]
            )
        _merge_oauth_account(paths.config_path, identity)
        _clear_swap_marker(paths)

    accounts.record_snapshot(paths, active_id, snapshot)
    return (kept or "") + (unsure or "") + (_arrival_note(arriving) or "") or None


def unusable_login(blob):
    """Why a stored credential can never sign in again, or None. Only positive
    evidence counts: no Claude login or token of either kind, or a refresh token whose own
    expiry has passed. A credential that cannot be read, or that names no
    refresh expiry (older Claude versions do not write one), is left for
    Claude to judge, since skipping an account that works is the worse error.
    A login revoked on the server still looks valid here.
    """
    try:
        parsed = json.loads(blob)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    # Signing out can leave the MCP logins and nothing else, so an object that
    # holds no Claude login is positive evidence too.
    oauth = parsed.get("claudeAiOauth")
    if oauth is None:
        return "its stored login has no tokens"
    if not isinstance(oauth, dict):
        return None
    if not oauth.get("accessToken") and not oauth.get("refreshToken"):
        return "its stored login has no tokens"
    refresh_expires_at = _epoch_milliseconds(oauth.get("refreshTokenExpiresAt"))
    if refresh_expires_at is not None and refresh_expires_at <= time.time() * 1000:
        try:
            when = datetime.fromtimestamp(refresh_expires_at / 1000, timezone.utc).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            # A value no date holds is a login grazr cannot read, not a dead one.
            return None
        return "its refresh lapsed on %s" % when
    return None


# Copies of one login share `refreshTokenExpiresAt` across a refresh, to within
# a few milliseconds (measured on real renewals). Two logins made by hand are
# seconds to minutes apart at the least, so a second tells them apart with a
# wide margin on both sides.
REFRESH_EXPIRY_TOLERANCE_MS = 1000


def _same_refresh(one, other):
    """Whether two credentials are copies of one login by their refresh expiry:
    True or False, or None when either carries none."""
    first, second = _refresh_expiry(one), _refresh_expiry(other)
    if first is None or second is None:
        return None
    return abs(first - second) <= REFRESH_EXPIRY_TOLERANCE_MS


def _saved_logins(paths, store, next_id, arriving):
    """(account, saved login) for each enrolled account that has one, and the
    ids of those whose slot could not be read. Such a slot is left out of the
    comparison: it is no evidence either way."""
    found, unreadable = [], set()
    for entry in accounts.load(paths, []):
        if entry.id == next_id:
            blob = arriving
        else:
            try:
                blob = store.read_parked(entry.id)
            except (RuntimeError, OSError):
                unreadable.add(entry.id)
                continue
        if blob is not None:
            found.append((entry, blob))
    return found, unreadable


def _check_label(paths, active_id, live, saved, unreadable=frozenset()):
    """Refuse when the live login is positively another enrolled account's and
    not the labelled one's: parking it would put one account's login in
    another's slot. Returns a note when two accounts match equally and nothing
    can be told, and None otherwise. A login with nothing to match on, such as
    a signed-out one, is no evidence either way."""
    if unusable_login(live) is not None:
        return None
    matched = [entry for entry, blob in saved if _belongs_to(live, blob)]
    if any(entry.id == active_id for entry in matched):
        return None
    if matched and active_id in unreadable:
        # The live login might be the labelled account's own, and parking it
        # under another's name is the fault this guards against. Refused this
        # time only, like a busy lock.
        raise RuntimeError(
            "Could not read %s's saved login to check the live one, so grazr is not swapping now"
            % _name_of_account(paths, active_id)
        )
    if len(matched) == 1:
        labelled = _name_of_account(paths, active_id)
        raise LabelMismatch(
            active_id, labelled, matched[0].id, matched[0].name,
            "The live login matches %s, but %s names %s, so grazr is not swapping: "
            "parking it would put one account's login in another's slot. Log in "
            "as the account you mean with `claude auth login`, then enrol it again"
            % (matched[0].name, paths.config_path, labelled),
        )
    if matched:
        return ". Could not tell which account the live login is: it matches %s" % ", ".join(
            entry.name for entry in matched
        )
    return None


def repair_label(paths, store):
    """Make the label in the config name the account whose saved login matches
    the live credential, when exactly one does. Returns (changed, message);
    nothing is rewritten on no match, several matches, or a slot that could not
    be read, and no credential moves. Only the identity block changes. The
    config is re-read under its lock, and a label that moved meanwhile re-runs
    the comparison once."""
    live = store.read_live()
    if live is None:
        return False, "There is no live login, so there is nothing to compare the label with"
    for _ in range(2):
        saved, unreadable = _saved_logins(paths, store, None, None)
        matched = [entry for entry, blob in saved if _belongs_to(live, blob)]
        if unreadable:
            return False, "Could not read the saved login of %s, so grazr is leaving the label alone" % ", ".join(
                _name_of_account(paths, identifier) for identifier in sorted(unreadable)
            )
        if not matched:
            return False, "No enrolled account matches the live login, so grazr is leaving the label alone"
        if len(matched) > 1:
            return False, "The live login matches %s, so grazr cannot tell which account it is and is leaving the label alone" % (
                ", ".join(entry.name for entry in matched)
            )
        account = matched[0]
        labelled = active_account(paths)
        if labelled == account.id:
            return False, "Nothing to do: the label already names %s" % account.name
        with _config_lock(paths.config_path):
            if active_account(paths) == labelled:
                _merge_oauth_account(paths.config_path, accounts.read(paths, account.id)["oauthAccount"])
                return True, "The label named %s but the live login is %s's, so it now names %s" % (
                    _name_of_account(paths, labelled) if labelled else "no account", account.name, account.name
                )
    return False, "The label changed while grazr was repairing it, so it is leaving it alone. Run it again"


def _name_of_account(paths, identifier):
    try:
        return accounts.read(paths, identifier).get("name", identifier)
    except (OSError, ValueError, AttributeError):
        return identifier


def _belongs_to(live, saved):
    """Whether `saved` is a copy of the same login as `live`, refreshed or not."""
    if _same_login(live, saved):
        return True
    return _same_refresh(live, saved) is True


def _refresh_expiry(blob):
    try:
        return _epoch_milliseconds(json.loads(blob)["claudeAiOauth"].get("refreshTokenExpiresAt"))
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def pending_swap_target(paths, active_id):
    """The account an interrupted swap from `active_id` was moving to, or None."""
    pending = _read_swap_marker(paths)
    return pending["next"] if pending and pending["active"] == active_id else None


def _would_lose_a_working_login(store, account_id, live):
    """A live login that is signed out must not be parked over a saved copy
    that still works."""
    if unusable_login(live) is None:
        return False
    saved = store.read_parked(account_id)
    return saved is not None and unusable_login(saved) is None


def _arrival_note(blob):
    """What to say about the credential a swap just installed, or None.

    Claude refreshes an expired token on its next request, so a lapse is not a
    refusal. A refresh that fails signs the account out, and then these two
    times are the only record of what grazr handed over.
    """
    try:
        oauth = json.loads(blob)["claudeAiOauth"]
        expires_at = _epoch_milliseconds(oauth.get("expiresAt"))
        refresh_expires_at = _epoch_milliseconds(oauth.get("refreshTokenExpiresAt"))
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    notes = []
    if expires_at is not None and expires_at <= time.time() * 1000:
        notes.append("Its token had expired while parked, so Claude has to refresh it")
    if refresh_expires_at is not None:
        try:
            runs_to = (
                datetime.fromtimestamp(refresh_expires_at / 1000, timezone.utc)
                .astimezone()
                .strftime("%Y-%m-%d %H:%M")
            )
        except (OverflowError, OSError, ValueError):
            # The swap has landed; a time no date holds is not worth failing over.
            runs_to = None
        if runs_to:
            notes.append("The refresh behind it runs to %s" % runs_to)
    return ". " + ". ".join(notes) if notes else None


def _epoch_milliseconds(value):
    """Claude writes its token times as epoch milliseconds."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    return value


def settings_auth_override(config_dir):
    """The setting in settings.json that puts Claude on API-key auth, or None.

    Claude reaches every one of these before the saved claude.ai login, so a
    swap underneath one changes nothing while the log says it worked. Its own
    words in the 2.1.261 binary: "ANTHROPIC_API_KEY is set, so this session is
    using API-key auth", and the same for the other two. `env` there is
    "Environment variables to set for Claude Code sessions", so a key parked in
    that block counts as set.
    """
    try:
        with open(os.path.join(config_dir, "settings.json")) as handle:
            settings = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(settings, dict):
        return None
    if str(settings.get("apiKeyHelper") or "").strip():
        return "apiKeyHelper"
    env = settings.get("env")
    if isinstance(env, dict):
        for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
            if str(env.get(key) or "").strip():
                return "env.%s" % key
    return None


def install_statusline(config_dir, record_path, command):
    """Put grazr's shim in as Claude's status line and keep what was there.

    The record keeps the exact shim too, so a plugin checked out under a new
    path re-installs instead of passing as connected, and a status line the
    user replaced by hand is recognised as theirs.
    """
    settings = _read_settings(config_dir)
    current = settings.get("statusLine")
    recorded = _read_record(record_path)
    if _command(current) == command:
        return "Status line already connected"
    if (recorded and _is_ours(current, recorded)) or _is_shim(current):
        # Any grazr shim counts as ours. An upgrade that died between the two
        # writes leaves the old shim in the settings, and it is not the user's
        # status line. Without the record, what it wrapped is gone: the shim
        # must not become its own previous line, or it would run itself.
        previous = recorded["previous"] if recorded else None
    elif runs_grazr(_command(current)):
        # The user's own bar calls grazr for a segment. Wrapped, the shim would
        # run the bar, which runs grazr, which runs the bar, on every message.
        return "Status line already runs grazr in your own bar, left alone"
    else:
        previous = current
    atomic.write(record_path, json.dumps({"previous": previous, "shim": command}))
    settings["statusLine"] = {
        "type": "command",
        "command": command,
        "refreshInterval": (previous or {}).get("refreshInterval", 60),
    }
    _write_settings(config_dir, settings)
    return "Status line connected"


def uninstall_statusline(config_dir, record_path):
    recorded = _read_record(record_path)
    if recorded is None:
        return "Status line was not connected"
    settings = _read_settings(config_dir)
    if not _is_ours(settings.get("statusLine"), recorded):
        return "Status line was not grazr's, left alone"
    if recorded["previous"]:
        settings["statusLine"] = recorded["previous"]
    else:
        del settings["statusLine"]
    _write_settings(config_dir, settings)
    os.remove(record_path)
    return "Status line disconnected"


def statusline_installed(config_dir, command):
    """This checkout's shim is in, or the user's own bar calls grazr. A shim
    from another checkout is neither: the pane start moves it here."""
    try:
        current = _read_settings(config_dir).get("statusLine")
    except RuntimeError:
        return False
    if _command(current) == command:
        return True
    return runs_grazr(_command(current)) and not _is_shim(current)


def statusline_is_shim(config_dir):
    """grazr's shim, from whichever checkout wrote it."""
    try:
        return _is_shim(_read_settings(config_dir).get("statusLine"))
    except RuntimeError:
        return False


def runs_grazr(command):
    """The command calls grazr's status line somewhere: the shim, or a bar of
    the user's own that calls grazr for one segment."""
    return "grazr.py" in command and "statusline" in command


def _is_ours(entry, recorded):
    return _command(entry) == recorded["shim"] or _is_shim(entry)


def _is_shim(entry):
    command = _command(entry)
    return "grazr.py" in command and command.rstrip().endswith("statusline")


def _command(entry):
    return (entry.get("command") if isinstance(entry, dict) else None) or ""


def _read_record(record_path):
    try:
        with open(record_path) as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def _read_settings(config_dir):
    try:
        with open(os.path.join(config_dir, "settings.json")) as handle:
            settings = json.load(handle)
    except OSError:
        return {}
    except ValueError:
        raise RuntimeError("%s is not valid JSON, not touching it" % os.path.join(config_dir, "settings.json"))
    return settings if isinstance(settings, dict) else {}


def _write_settings(config_dir, settings):
    os.makedirs(config_dir, exist_ok=True)
    atomic.write(os.path.join(config_dir, "settings.json"), json.dumps(settings, indent=2) + "\n")


SWAP_MARKER = ".swap.json"


def _pending_swap(paths, store, active_id, live):
    """The swap an earlier try left half done, once its credential has moved:
    the retry then only writes the identity, instead of parking the arriving
    credential over the outgoing one. None when there is nothing to resume. A
    live credential that matches neither side is refused, not guessed at."""
    pending = _read_swap_marker(paths)
    if pending is None or pending["active"] != active_id:
        _clear_swap_marker(paths)
        return None
    if _digest(_parkable(live)) == pending["leaving"]:
        _clear_swap_marker(paths)
        return None
    # The expiry noted when the swap began outlasts a saved copy that was
    # enrolled again or removed since, and needs no keychain read.
    noted = pending.get("arrives")
    live_expiry = _refresh_expiry(live)
    if isinstance(noted, (int, float)) and live_expiry is not None:
        if abs(live_expiry - noted) <= REFRESH_EXPIRY_TOLERANCE_MS:
            return pending
    try:
        arrived = store.read_parked(pending["next"])
    except (RuntimeError, OSError):
        # No evidence either way, and a slot that will not read must not stop
        # the other checks.
        arrived = None
    if arrived is not None and _same_login(live, arrived):
        return pending
    if pending.get("kept"):
        # A kept copy was never replaced, so it cannot show whether anything
        # moved. The refresh expiry tells a refreshed arrival from a new
        # sign-in to the outgoing account.
        same = _same_refresh(live, arrived) if arrived is not None else None
        if isinstance(noted, (int, float)) and live_expiry is not None:
            same = False
        if same is True:
            return pending
        if same is False:
            _clear_swap_marker(paths)
            return None
        raise RuntimeError(
            "A swap from %s to %s was interrupted and the live credential cannot be "
            "told from either account, so grazr leaves it alone. Log in again with "
            "`claude auth login`" % (active_id, pending["next"])
        )
    parked = store.read_parked(active_id)
    if parked is None or _digest(parked) != pending["leaving"]:
        # Nothing was parked, so nothing moved. Claude refreshed the outgoing token.
        _clear_swap_marker(paths)
        return None
    raise RuntimeError(
        "A swap from %s to %s was interrupted and the live credential matches "
        "neither account, so grazr leaves it alone. Log in again with `claude auth login`"
        % (active_id, pending["next"])
    )


def _write_swap_marker(paths, active_id, next_id, leaving, kept=False, arriving=None):
    """`kept` says the saved copy of the outgoing account was left alone.
    `arrives` is the refresh expiry of the login being installed, so a retry
    can recognise it even if the saved copy has been replaced or removed since."""
    marker = {"active": active_id, "next": next_id, "leaving": _digest(leaving)}
    if kept:
        marker["kept"] = True
    arrives = _refresh_expiry(arriving) if arriving is not None else None
    if arrives is not None:
        marker["arrives"] = arrives
    atomic.write(os.path.join(paths.accounts_dir, SWAP_MARKER), json.dumps(marker))


def _read_swap_marker(paths):
    try:
        with open(os.path.join(paths.accounts_dir, SWAP_MARKER)) as handle:
            marker = json.load(handle)
        if not {"active", "next", "leaving"} <= set(marker):
            return None
        # A marker written before ids were normalised may hold the raw form.
        for key in ("active", "next"):
            if isinstance(marker[key], str):
                marker[key] = marker[key].lower()
        return marker
    except (OSError, ValueError, TypeError):
        return None


def _clear_swap_marker(paths):
    try:
        os.remove(os.path.join(paths.accounts_dir, SWAP_MARKER))
    except FileNotFoundError:
        pass


def _digest(blob):
    return hashlib.sha256(blob.encode()).hexdigest()


def _same_login(one, other):
    """Same login, whatever MCP logins ride along. A swap carries those onto
    the arriving blob, so the live copy stops matching its parked one."""
    return _without_carried(one) == _without_carried(other)


def _parkable(blob):
    """The credential without the keys a swap carries. A parked copy of them
    is never read, since the carry takes the live ones on the way back in, and
    with enough MCP servers they push the keychain line past its limit. A blob
    with nothing to strip stays byte for byte, like the carry does."""
    stripped = _without_carried(blob)
    if not isinstance(stripped, dict) or stripped == json.loads(blob):
        return blob
    return json.dumps(stripped)


def _without_carried(blob):
    try:
        parsed = json.loads(blob)
    except ValueError:
        return blob
    if not isinstance(parsed, dict):
        return blob
    return {key: value for key, value in parsed.items() if key not in CARRIED_CREDENTIAL_KEYS}


def _carry_shared_keys(arriving, leaving):
    """Move what belongs to no account onto the credential coming in, so a swap
    does not sign the user out of every MCP server.

    Best-effort: a blob that will not parse is installed as it stands. Refusing
    here would strand the pane on an account that has already run out.
    """
    try:
        outgoing, incoming = json.loads(leaving), json.loads(arriving)
    except ValueError:
        return arriving
    if not isinstance(outgoing, dict) or not isinstance(incoming, dict):
        return arriving
    carried = {key: outgoing[key] for key in CARRIED_CREDENTIAL_KEYS if key in outgoing}
    if not carried:
        # Byte for byte, rather than a re-serialisation that only moves whitespace.
        return arriving
    incoming.update(carried)
    return json.dumps(incoming)


CONFIG_BUSY = "Claude is writing its config, so grazr is not swapping now"


def _config_lock(config_path):
    return _proper_lock(config_path + ".lock", CONFIG_LOCK_STALE_MS, CONFIG_BUSY)


def _merge_oauth_account(config_path, oauth_account):
    """Caller holds the config lock. Claude re-reads and merges under it too,
    so a copy taken before acquiring it could already be out of date."""
    with open(config_path) as handle:
        config = json.load(handle)
    config["oauthAccount"] = oauth_account
    for key in ACCOUNT_SCOPED_CONFIG_KEYS:
        config.pop(key, None)

    atomic.write(config_path, json.dumps(config))


# Claude stops a session whose sign-in moves to another account until the move
# is approved, and an approval is one key in this top-level map of its config.
# The format is not documented and may change, so grazr only ever adds to the
# map and says in its log when a session still asks.
APPROVED_MOVES_KEY = "approvedAccountMoves"


def _login_ref(identity):
    """`login:<account>:<organisation>` for one identity, or None when either
    id is missing. Read from the identity itself, never assumed."""
    if not isinstance(identity, dict):
        return None
    account, organisation = identity.get("accountUuid"), identity.get("organizationUuid")
    if not (isinstance(account, str) and account and isinstance(organisation, str) and organisation):
        return None
    return "login:%s:%s" % (account, organisation)


def move_key(leaving, arriving):
    """The key Claude records for approving a move from one login to another.
    One direction only: the reverse move is a different key."""
    left, arrived = _login_ref(leaving), _login_ref(arriving)
    if left is None or arrived is None:
        return None
    return "%s>%s" % (left, arrived)


def same_org_moves(identities):
    """Every move between two of these logins, both directions, and only where
    both belong to one organisation. Continuing a conversation under another
    organisation's account shares its history with that organisation, so across
    organisations the prompt stays."""
    keys = []
    for leaving in identities:
        for arriving in identities:
            if leaving is arriving or not isinstance(leaving, dict) or not isinstance(arriving, dict):
                continue
            if leaving.get("accountUuid") == arriving.get("accountUuid"):
                continue
            if leaving.get("organizationUuid") != arriving.get("organizationUuid"):
                continue
            key = move_key(leaving, arriving)
            if key and key not in keys:
                keys.append(key)
    return keys


def _merge_approved_moves(config_path, keys):
    """Caller holds the config lock. Re-reads the file now, because running
    sessions rewrite it every few minutes, adds the keys that are missing and
    nothing else, and writes only if something was missing. Returns the keys
    added."""
    with open(config_path) as handle:
        config = json.load(handle)
    if not isinstance(config, dict):
        raise RuntimeError("The Claude config is not a JSON object, so grazr left it alone")
    existing = config.get(APPROVED_MOVES_KEY)
    if existing is None:
        existing = {}
    if not isinstance(existing, dict):
        raise RuntimeError("%s in the Claude config is not a map, so grazr left it alone" % APPROVED_MOVES_KEY)
    added = [key for key in keys if key not in existing]
    if not added:
        return []
    merged = dict(existing)
    for key in added:
        merged[key] = True
    config[APPROVED_MOVES_KEY] = merged
    atomic.write(config_path, json.dumps(config))
    return added


MOVES_ATTEMPTS = 3
MOVES_RETRY_SECONDS = 1.0


def approve_moves(paths, identities, sleep=None):
    """Approve the same-organisation moves between these logins in the live
    Claude config. Returns (keys added, problem). A problem never raises: an
    approval is never worth failing an enrolment or a swap over. A config
    Claude is writing at that moment is tried again after a moment, a few
    times; any other problem waiting cannot fix is returned at once."""
    keys = same_org_moves(identities)
    if not keys:
        return [], None
    problem = None
    for attempt in range(MOVES_ATTEMPTS):
        if attempt:
            (sleep or time.sleep)(MOVES_RETRY_SECONDS)
        try:
            with _config_lock(paths.config_path):
                return _merge_approved_moves(paths.config_path, keys), None
        except (OSError, ValueError, RuntimeError) as failure:
            problem = str(failure)
            if problem != CONFIG_BUSY:
                break
    return [], problem


def approve_enrolled_moves(paths, sleep=None):
    """Every pair of enrolled accounts, both directions."""
    return approve_moves(paths, _enrolled_identities(paths), sleep)


def _live_identity(paths):
    try:
        with open(paths.config_path) as handle:
            identity = json.load(handle).get("oauthAccount")
    except (OSError, ValueError, AttributeError):
        return None
    return identity if isinstance(identity, dict) else None


def _enrolled_identities(paths):
    found = []
    for entry in accounts.load(paths, []):
        try:
            identity = accounts.read(paths, entry.id).get("oauthAccount")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(identity, dict):
            found.append(identity)
    return found


def _approve_enrolled_moves(paths, on_moves):
    """After an enrolment: every pair of enrolled accounts, both directions."""
    try:
        added, problem = approve_enrolled_moves(paths)
    except Exception as unexpected:  # noqa: BLE001 -- never worth failing an enrolment over
        added, problem = [], str(unexpected)
    if on_moves:
        on_moves(added, problem)


def _approve_swap_moves(paths, arriving, on_moves):
    """Before a swap switches: the move out and the move back, for the login
    Claude is on now and the one arriving. The caller holds the config lock, so
    this merges directly rather than taking it again."""
    added, problem = [], None
    try:
        keys = same_org_moves([_live_identity(paths), arriving])
        if keys:
            added = _merge_approved_moves(paths.config_path, keys)
    except Exception as unexpected:  # noqa: BLE001 -- a failed approval never stops the swap
        problem = str(unexpected)
    if on_moves:
        on_moves(added, problem)

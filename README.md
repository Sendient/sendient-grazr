<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/grazr-logo-dark.svg">
    <img src="docs/grazr-logo.svg" alt="grazr" width="120">
  </picture>
</p>
<h1 align="center">grazr</h1>
<p align="center">Rotational grazing for <a href="https://claude.com/claude-code">Claude Code</a>: moves the herd to a fresh account before the pasture runs out, in the middle of a message and with no restart.<br>A <a href="https://herdr.dev">Herdr</a> plugin.</p>
<br>

<p align="center">
  <a href="https://github.com/wazum/herdr-grazr/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/wazum/herdr-grazr/ci.yml?branch=main&style=for-the-badge&logo=githubactions&logoColor=white&label=CI&labelColor=24273a" alt="CI"></a>
  <img src="https://img.shields.io/badge/Platform-macOS%20%7C%20Linux-ffb997?style=for-the-badge&labelColor=24273a" alt="macOS and Linux">
  <a href="https://www.python.org"><img src="https://img.shields.io/badge/Python-3.9%2B-c3b1e1?style=for-the-badge&logo=python&logoColor=white&labelColor=24273a" alt="Python 3.9 or newer"></a>
  <a href="https://herdr.dev"><img src="https://img.shields.io/badge/Herdr-0.8.0%2B-b5ead7?style=for-the-badge&labelColor=24273a" alt="Herdr 0.8.0 or newer"></a>
  <img src="https://img.shields.io/badge/dependencies-none-ffdac1?style=for-the-badge&labelColor=24273a" alt="no dependencies">
  <a href="LICENSE"><img src="https://img.shields.io/badge/licence-MIT-ffc6d9?style=for-the-badge&logo=opensourceinitiative&logoColor=white&labelColor=24273a" alt="MIT licence"></a>
</p>

A Claude pane goes dead when the 5-hour or weekly limit hits. Getting it back
means logging in as another account by hand. *grazr* does not wait for the wall.
It reads the usage Claude reports after every message, and when a window is
nearly spent it swaps which stored credential the official `claude` binary
reads to a fresh account. Claude picks that up on its next request, so the
switch lands mid-message. No restart, no background daemon on a timer, no
prompt to answer.

**You do nothing.** There is no command to run and no prompt to answer. A pane
mid-task keeps going on the fresh account, and a pane you were not watching
never shows that anything changed. You keep working as if nothing had happened,
because from where you sit, nothing did.

This is best effort. Claude's status line is debounced and a slow update can
be cancelled, so a pane that burns through its last percent inside one message
can still hit the wall. What to do then is under "What it will not do".

**Requires** two or more Claude subscriptions that are all yours. The badges
above carry the rest. Herdr is the comfortable way to run it, with a key, a
toast and a sidebar tag. It also runs on its own, see [Without
Herdr](#without-herdr).

[How it works](#how-it-works) ·
[Install](#install) ·
[Without Herdr](#without-herdr) ·
[Swap on demand](#swap-on-demand) ·
[After a swap](#after-a-swap) ·
[What it will not do](#what-it-will-not-do) ·
[Policy](#policy)

## How it works

<img width="880" src="docs/how-grazr-works.svg"
     alt="Flowchart of grazr's response to each Claude message: it reads the usage Claude hands its status line, stays put while the account has room, and otherwise swaps the stored credential to a fresh account, which Claude picks up on its next request.">

You log in to each account once, with Claude's own `claude auth login`. *grazr*
never sees a password and never mints a token. It copies the credential that a
normal login already produced into a parked copy of its own, then copies it
back when that account's turn comes. The `claude` binary is unmodified, and it
re-reads its credential on its next request. That is what makes the swap
invisible.

*grazr* learns how much is left from Claude itself. After every message Claude
hands its status-line command the session's five-hour and weekly usage. *grazr*
sits in that command. It passes the payload on to the status line you had,
shows that line unchanged, and keeps the reading. When a threshold is crossed,
a separate process makes the swap. Claude cancels the status-line command when
the next update arrives, and a swap must never be caught half done by that.
*grazr* polls nothing and calls no endpoint of its own.

*grazr* keeps parked credentials where Claude keeps the live one. On macOS that
is the keychain, and no secret ever touches the disk. On Linux there is no
keychain: Claude's own login is a file only you can read, and a parked
credential is stored the same way, in the state directory. The other state
files hold only names, identities and the last known headroom.

## This fork

This is Sendient's fork of [wazum/herdr-grazr](https://github.com/wazum/herdr-grazr),
kept because we need fixes sooner than upstream can take them. It is upstream
0.6.0 plus:

- it skips an account whose saved login is missing or visibly dead, and does
  not save a signed-out login over one that still works (upstream issue 16);
- a swap refuses when the live login belongs to another enrolled account and
  not the one `~/.claude.json` names (upstream issue 17).

See the changelog for the details. Our versions carry a `-sendient.N` suffix, so
they never collide with upstream's own. The plugin id is still `wazum.grazr`,
so an existing config and state are found by it. That also means only one of
this fork and upstream can be installed at a time. To install the fork:

```sh
herdr plugin install Sendient/sendient-grazr
```

## Install

```sh
herdr plugin install wazum/herdr-grazr
```

After installing or updating, Herdr puts the plugin in a new folder and does not
run the startup hook. The status line moves to the new version the next time a
Claude pane starts or Herdr restarts. To move it at once, run
`herdr plugin action invoke tag --plugin wazum.grazr`.

Then enrol each account:

```sh
herdr plugin pane open --plugin wazum.grazr --entrypoint enrol
```

Pick `s` for the account you are logged into now. Pick `l` for each extra one.
`l` logs in through a throwaway config directory, so your live session is never
logged out. One keypress, no Return. `q` or `Esc` closes the pane without
changing anything.

Enrolling also connects *grazr* to Claude's status line and keeps the one you
have. If you later change `statusLine` in `~/.claude/settings.json` by hand,
*grazr* sees no usage. It says so in a toast when a Claude pane starts, and the
action `grazr: connect to Claude's status line` puts it back. The disconnect
action restores your previous status line. A plugin update needs nothing from
you: Herdr puts each install in a new directory, and the status line follows
when a Claude pane starts or Herdr does.

Upgrading from 0.2? Remove `LIVE_USAGE_BELOW` from `config.env`.

Then list them in the order you want them used:

```sh
$EDITOR "$(herdr plugin config-dir wazum.grazr)/config.env"
```

```sh
REMAINING_SESSION=15     # rotate when the 5-hour window has less than this left
REMAINING_WEEKLY=10      # what is left below this expires unused at the weekly reset
RETURN_MARGIN=10         # points above its threshold a parked week needs to go back for it
ACCOUNTS="work personal" # preference order, first with headroom wins
ARRIVAL_WAIT=10          # minutes to wait for a swap's first reading before swapping back (0 = off)
HINTS_MAX_AGE=30         # minutes an advice file stays good
ENABLED=1
DRY_RUN=0                # 1 = log the decision, do not swap
```

*grazr* never moves back to an account just because it recovered. The one
exception is a weekly reset. When the week on the account you are on has just
reset, and another account still has at least `RETURN_MARGIN` points (ten by
default) more than the weekly threshold in a week that ends sooner, *grazr*
moves there. What that account has left goes first, or it expires unused at
its reset. Less than that is not worth two swaps.

The same happens in the last day of an account's week. A session swap hours
before a weekly reset leaves that week's remainder parked, so once the parked
account's week ends within 24 hours, its session has room again, and it has
those points, *grazr* goes back for it.

When every account is below the thresholds, *grazr* moves to the one with the
most left on its lowest window, once that is ten points more than the account
you are on. Otherwise it stays, and you keep working until the wall.
`RETURN_MARGIN` does not change these ten points: with three low accounts, a
smaller margin here would swap every few messages.

Whatever an account has left when *grazr* moves off it stays there until that
window resets, so a large weekly margin is a large weekly loss. Raise it only
if you use the same account elsewhere, such as on claude.ai, and want a
reserve for that. To keep the reserve on that account alone, give it
thresholds of its own.

### Thresholds for one account

An account you also chat on, on claude.ai or in a Claude session of your own,
can keep a reserve while the others run nearly dry. Put the account's name, as
it appears in `ACCOUNTS`, after either threshold key:

```sh
REMAINING_SESSION=5
REMAINING_WEEKLY=2
ACCOUNTS="work spare chat"
REMAINING_SESSION_chat=6   # leave 5% of chat's 5-hour window for you
REMAINING_WEEKLY_chat=6    # and 5% of its week
```

Readings are whole percents and *grazr* rotates once a window is below its
threshold, so a threshold of 6 moves off at 5% left and keeps that 5% for you.
The global `REMAINING_WEEKLY=2` runs the other accounts to 99% of their week.

A reserve lasts until the last hour of that account's week, when it is free to
spend, since it would otherwise expire unused.

The name goes in exactly as `ACCOUNTS` has it, case, dots and dashes included,
as in `REMAINING_WEEKLY_me.work=6`. *grazr* reads `config.env` itself, never
through a shell, so the key does not have to be a shell variable name. A name
that is not in `ACCOUNTS` is refused, since a misspelt one would be a reserve
that never holds. Set one key or both. The other comes from the global value.

Each account is held to its own thresholds, whichever one you are on. *grazr*
moves off `chat` once it is down to its reserve, never picks it while it is
inside its reserve, and never holds `work` to `chat`'s reserve. Thresholds an
account sets above the global ones are a floor, also when every account is low: the
fallback above never moves into `chat` below its floor, and moves off `chat`
below its floor to an account without a reserve, even one with less left and
without the ten points. Only when every other account keeps a reserve of its
own does *grazr* stay on `chat`. A swap you ask for by name refuses an account
inside its reserve, as it does any account below its thresholds. The status
pane shows each account's thresholds where they differ from the global ones.

### The return margin

`RETURN_MARGIN` is the ten points a parked week needs above its weekly
threshold before *grazr* goes back for it, when the week on the account you
are on has just reset or the parked one is in its last day. Lower it to spend
leftovers that would otherwise expire at a weekly reset. With
`RETURN_MARGIN=2`, a parked week in its last day with the weekly threshold
plus two left is worth going back for. The fallback when every account is low
keeps its own ten points.

The price is more swaps, and each one costs a token refresh and a cold prompt
cache on every pane. It takes 0 to 50, and it is one value for every account,
since a swap costs the same whichever account it moves to.

Start with `DRY_RUN=1` for a day. Every decision is written to `grazr.log` in
the plugin's state directory, `~/.local/state/herdr/plugins/wazum.grazr`, with a
timestamp, since the status line's own output is the bar. The log also says what
a window had left when it reset. If that is often well above your threshold, the
threshold is higher than it needs to be. After a swap it logs the first reading
on the new account next to what that account had when it was parked. The drop
is what the swap cost: a token refresh and a cold prompt cache on every pane.

### Turn Herdr's toasts on

**Herdr toasts are off by default**, so *grazr*'s notification will not show
until you turn them on. `herdr notification show` also exits 0 when it shows
nothing, so *grazr* reads the JSON to find out. Add this to
`~/.config/herdr/config.toml`:

```toml
[ui.toast]
delivery = "herdr"
delay_seconds = 1

[ui.toast.herdr]
position = "bottom-right"
```

Then run `herdr server reload-config`. Pick `terminal` instead of `herdr` if
you work over SSH, or `system` for macOS Notification Centre.

A plugin toast lasts about three seconds and there is no setting for it, so
*grazr* keeps the text to one short line and plays a sound. Pick `system` or
`terminal` delivery to read it at your own pace, or set
`HERDR_DISABLE_SOUND=1` for silence.

Herdr drops a toast while another one is on screen. For the "every account is
low" message, *grazr* notices and says it again next time instead of assuming
you read it. A rotation is announced once, so a dropped toast still leaves the
swap in `grazr.log`.

## Without Herdr

*grazr* needs Python 3 and the `claude` binary, nothing else. Herdr adds the
install command, the key, the toast and the sidebar tag. Without it, state and
config live in `~/.grazr`, and every entry point is a plain command:

```sh
git clone https://github.com/wazum/herdr-grazr.git
cd herdr-grazr
python3 grazr.py enrol      # once per account: s for this login, l for another
python3 grazr.py install    # connect Claude's status line, keeping yours
$EDITOR ~/.grazr/config.env # thresholds and ACCOUNTS, as above
```

From then on *grazr* rotates on its own. `python3 grazr.py status` shows the
accounts and what they have left, `python3 grazr.py swap` moves to the next
account with headroom, `swap <account>` to the one you name, and `uninstall`
puts your status line back. A `git pull` is the update.

What you do without: a swap is written to `grazr.log` only, since the toast is
Herdr's. Make the swap command a shell alias if you want a key.

## Swap on demand

Sometimes you do not want to wait for the threshold. The session is at 93% and
a long task is about to start, so you would rather be on a fresh account first.
*grazr* has an action for that. Bind it to a key in
`~/.config/herdr/config.toml`:

```toml
[[keys.command]]
key = "prefix+shift+s"
type = "plugin_action"
command = "wazum.grazr.swap"
description = "grazr: swap account now"
```

Then run `herdr server reload-config`. The key moves you to the first account
in `ACCOUNTS` with headroom, which is the choice the automatic path would make,
and announces it in the usual toast. It does not ask whether the account you
are leaving still has room. You asked for the move, so it moves. `DRY_RUN=1`
applies here too. `ENABLED=0` does not, since that flag only quiets the
automatic path. If every other account is spent, the key swaps nothing and says
so in a toast, naming the account that frees up first and the window you are
waiting on, and in `herdr plugin log`.

`wazum.grazr.swap` always takes the first account with headroom, so with
three or more accounts it trades the first two back and forth. To walk through
every account instead, bind the round-robin action, which moves to the next
account after the active one in `ACCOUNTS` order, wrapping round, with the same
checks and toast:

```toml
[[keys.command]]
key = "prefix+shift+n"
type = "plugin_action"
command = "wazum.grazr.swap_next"
description = "grazr: swap to the next account"
```

Outside Herdr it is `python3 grazr.py swap_next`.

To move to one account in particular, name it. Outside Herdr, hand it the
directories Herdr would, as the status line does:

```sh
HERDR_PLUGIN_STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/herdr/plugins/wazum.grazr" \
HERDR_PLUGIN_CONFIG_DIR="$(herdr plugin config-dir wazum.grazr)" \
HERDR_BIN_PATH="$(command -v herdr)" \
python3 path/to/grazr.py swap personal
```

It is the same swap the key makes: same lock, toast, log and `DRY_RUN`. Only
the target is yours. You can name any enrolled account, by name or id, in
`ACCOUNTS` or not. If you name the account you are on, or one that is not
enrolled, nothing happens and *grazr* says so. The same goes for an account
below your thresholds: the next message would move you off it again, so
*grazr* refuses, like the key does, and tells you when that account frees up.
Herdr actions take no arguments, so this one is for scripts and for clients
that let you pick the account.

## After a swap

<p align="center">
  <img src="docs/rotation-toast.png" alt="grazr's toast after a rotation: now on personal" width="606">
</p>

*grazr* says which account it moved to, in a toast and in `grazr.log`. To see
what is enrolled and what each account has left:

```sh
herdr plugin pane open --plugin wazum.grazr --entrypoint status
```

### Remote Control disconnects

Claude's Remote Control belongs to the signed-in account, so it disconnects on
every swap. Restart it with `/remote-control` in each pane you care about.
*grazr* says so in its notification, but it will not type the command for you.
That would mean writing into panes that may be mid-turn, and *grazr* never
touches the screen.

### The account in your sidebar

A toast is gone in three seconds. *grazr* also publishes the active account as
a `$grazr` token on every Claude pane, so the sidebar keeps saying which
account you are on.

<p align="center">
  <img src="docs/sidebar-tag.png" alt="grazr's tag in the Herdr sidebar: this pane is on the account named work" width="574">
</p>

Herdr shows a token only where your own sidebar row asks for it. Add `$grazr`
to a row in `~/.config/herdr/config.toml`, keeping whatever rows you already
have:

```toml
[ui.sidebar.agents]
rows = [
  ["state_icon", "workspace", "tab"],
  [{ token = "agent" }],
  [{ token = "$grazr", fg = "#b5ead7" }],
  [{ token = "terminal_title_stripped" }],
]
```

Each entry in `rows` is one line, and a row with three tokens on it runs out of
width, so give the tag its own.

Then run `herdr server reload-config`. A pane picks up the tag when Claude
starts in it, and a rotation repaints every pane. Panes already open are still
blank, so fill them in once:

```sh
herdr plugin action invoke wazum.grazr.tag
```

A pane you have scrolled up in keeps its old tag until you scroll back down,
because repainting one can jump it to the bottom.

## What it will not do

- Make a network call, hold an API key, or type into a pane. A test reads
  grazr's own source and fails on a network import, on any `herdr` call that is
  not on its short list, and on one that sends text or keys to a pane. A swap
  is also tested to change only the credential store, the label in Claude's
  config and grazr's own state directory.
- Act on a reading from an account it has left. A session keeps reporting the
  old account until its next request, and *grazr* tells those readings apart by
  the window's reset time and drops them.
- Touch a pane that already hit the wall. *grazr* swaps before that. If a pane
  does show a limit, press `Esc` and send again, and it goes out on the new
  account.

## Accounts whose login is gone

*grazr* will not move you onto an account whose parked login is already no
use: one holding no Claude login or neither an access token nor a refresh
token, or whose refresh
token's own expiry has passed. It passes over that account, says why in
`grazr.log` ("Skipped work: ... log it in again with `enrol`"), and picks the
next one. If every candidate is passed over it stays where it is and says so.
`swap <name>` to such an account is refused with the same reason. A login that
carries no refresh expiry at all, as one saved by an older Claude may, is not
skipped.

A leaving account whose live login is signed out does not overwrite the saved
copy of it, if that copy still works.

Before a swap parks anything, *grazr* checks that the live login is not
another enrolled account's. If the label in `~/.claude.json` names one account
and the live login is a copy of another's, it refuses and says which, because
parking it would put one account's login in the other's slot. Copies of one
login are told apart by `refreshTokenExpiresAt`, which they share across a
refresh to within a few milliseconds; a second's difference is allowed. With
no match, no such field, or two accounts matching equally, it swaps as before.

Every way an account can be passed over comes from one local check, used by
the automatic path, `swap`, `swap_next` and `swap <name>` alike, so they give
the same reason. It reads only what is on the machine, makes no network call
and never renews a token. The reasons are:

- `no-login`: no saved login, or one with no tokens;
- `refresh-expired`: the refresh token's own expiry has passed (an expired
  access token is no reason: Claude refreshes it on its next request);
- `window-low`: a window below its threshold that has not reset yet, with the
  earliest reset. A window whose reset time has passed counts as reset;
- `no-reading`: a reading that cannot be understood, which is never an error;
- `never-use`: the account is on your never-use list (below).

### A never-use list

To keep an account out of rotation whatever its headroom, point *grazr* at a
file you keep. It holds `KEY=value` lines, and the keys you name hold account
names or emails (the name from `enrol`, the account's email, or its id),
separated by commas or spaces:

```sh
NEVER_USE_FILE=~/path/to/file    # read-only; unset means nothing is barred
NEVER_USE_KEYS="KEY_ONE KEY_TWO" # the keys in that file that list accounts
```

A barred account is never swapped onto, by the automatic path or any key
(`swap`, `swap_next`, `swap <name>`), and `grazr.log` says it was skipped
because it is on the never-use list. A file that cannot be read, or that lacks
a named key, bars nobody and is logged once; it never stops a swap on its own.

If the label names the wrong account, swaps keep refusing until it is put
right. `python3 grazr.py repair-label` does that: when exactly one enrolled
account's saved login matches the live credential, it rewrites the label's
account to that one, under Claude's config lock, and moves no credential. Other
settings in the config are kept, apart from the caches Claude holds per account
(plan and model access), which it fetches again. With no match, several matches
or an unreadable saved login it changes nothing and says why, and with nothing
wrong it says so. It never runs on its own.

### A login revoked on the server

A login can be revoked on the server and still look valid on disk, so nothing
local shows it. A swap onto one signs every open pane out ("Please run
/login"), and it has happened. Two guards are in force:

- **Arrival check.** A swap records where it came from and when. The first
  status-line reading from the new account proves the login works, however late
  it comes, and the record is cleared (`grazr.log` says "arrived"). If none comes within
  `ARRIVAL_WAIT` minutes (1 to 120, default 10; 0 turns the check off), the
  next thing *grazr* runs swaps back to the account it left, if that can take
  over, and marks the new one as needing a login. The mark keeps it out of
  every later choice until you enrol it again, and `status` shows it. If the
  account it left cannot take over, *grazr* stays and says so. A swap back is
  not itself checked, so it cannot loop.
- **Advice.** See the next section.

There is no timer: "the next thing *grazr* runs" is any pane's status line
(whatever its payload carries), a decision, or a swap key. If every open pane is
dead and none runs a status line, nothing runs the check until you press the
swap key. Whether Claude runs the status line in a pane whose login has been
revoked has not been verified.

### Advice from outside

*grazr* makes no network call and runs no probe of its own. A separate usage
monitor may leave advice in `oracle-hints.json` in *grazr*'s state directory,
which *grazr* only reads:

```json
{"version": 1, "written_at": "2026-12-23T10:00:00+00:00",
 "accounts": {"personal": {"needs_login": true,
                           "reading": [{"kind": "session", "scope": null, "group": "session",
                                        "remaining": 12, "resets_at": "2026-12-23T14:00:00+00:00"}]}}}
```

Accounts are named by their `enrol` name or id. `needs_login: true` keeps that
account out of every choice, like the arrival mark. A `reading` (the shape *grazr* keeps for each account) is used only if the file
is newer than *grazr*'s own record of that account. Advice never clears a mark *grazr* set, never
triggers a swap, and never writes anything. Only those two fields are kept; any
other key, such as a token, is dropped unread. The writer should write the file
atomically. A file older than `HINTS_MAX_AGE` minutes (default 30), larger than
64 KiB, malformed, of another `version` or unreadable is ignored whole and
logged once, and *grazr* behaves exactly as with no file.

### Where *grazr* ends

*grazr* decides and swaps, from local facts. Anything outside it may only
advise through the file above and never swaps.

## Policy

*grazr* rotates between subscriptions that all belong to the person running it.
It never shares credentials, never routes requests through another client, and
never changes the `claude` binary.

Anthropic's public documents do not limit how many accounts one person may
have, and they do not cover switching between two of your own plans. The Claude
Code docs call `CLAUDE_CONFIG_DIR` "Useful for running multiple accounts side
by side", and they list switching accounts as a normal answer to a usage limit.

Two clauses point the other way, and no document settles them. Advertised
limits "assume ordinary, individual usage of Claude Code". The Consumer Terms
forbid reaching the services "through automated or non-human means, whether
through a bot, script, or otherwise". *grazr* is a script on the credential path,
not on the request path. But Anthropic has not said whether chaining personal
plans counts as ordinary use, and it can enforce without notice. Anthropic's
own answer to a limit is usage credits. Read the current terms and decide for
yourself.

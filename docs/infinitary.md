# basecamp-mate with Infinitary

basecamp-mate can hand Basecamp to [Infinitary](https://github.com/infinitary-labs/infinitary-apps)'s
first mate instead of a firstmate home. The Basecamp half stays the same: the timer reads
the agent's notifications every 30 seconds, and the same allow-lists, 👀 and 👍, records and
relay ledger apply. Only the two ends change:

- **The wake.** Each new record goes into Infinitary's inbox as a note, through Infinitary's
  own command: `infinitary-axi note --request-id basecamp-<kind>-<id> --source basecamp-mate`.
  The Infinitary Inbox events rule then wakes the first mate. A repeat of the same request
  id is recorded once, so a retry never doubles a note.
- **The answers.** Infinitary's first mate has no shell, so it can't run `sync.py`. It uses
  basecamp-mate's **MCP server** (`mcp_server.py`) instead, which you add to Infinitary as
  an integration. Each of the server's actions runs the same `sync.py` command a firstmate
  agent runs (`reply`, `todo_create`, `todo_complete`, `answer`, `dismiss`, `post_message`
  and the rest). So every post goes out under the agent's own Basecamp login, behind the same
  login check and records. Never let the first mate write through Infinitary's hosted Basecamp
  integration: that posts under whoever approved it, often you, and skips basecamp-mate's records.

The firstmate target is still the default. A config without `"target": "infinitary"` works
exactly as before.

## What you need

- Infinitary v0.8.16 or newer, running on the same Linux computer, with its **Infinitary
  command** turned on (Settings → Integrations, the Infinitary command box). Turning it on
  also turns on the **Infinitary Inbox events** rule (Settings → Automation), which is what
  wakes the first mate.
- `infinitary-axi` at a path that doesn't change (see the next section).
- Everything else basecamp-mate needs: Python 3.11+, the Basecamp CLI (0.12+), and a Basecamp
  person of the agent's own, signed in as a CLI profile ([the agent's account](firstmate-account.md)).

## 1. A stable infinitary-axi

The Ubuntu, Fedora, Arch and Nix packages of Infinitary install `/usr/bin/infinitary-axi`.
Use that path and skip to step 2.

The AppImage installs no command. Its copy lives inside the AppImage's mount, whose path
changes every time Infinitary starts, so copy it out once while Infinitary is running:

```sh
mkdir -p ~/.local/bin
cp "$(ls -d /tmp/.mount_infini*/resources/axi-bin | head -n 1)/infinitary-axi" ~/.local/bin/infinitary-axi
chmod +x ~/.local/bin/infinitary-axi
```

The command is a short `sh` and `curl` script that finds the running app through its local
door in `~/.config/infinitary/local-door/`, so the copy keeps working across restarts.
Keep its name `infinitary-axi`, because it tells which command it is by its own name. After
an Infinitary update, copy it again, in case the command changed.

Always give basecamp-mate the **full path**. The timer runs under systemd, whose `PATH`
usually doesn't include `~/.local/bin`.

## 2. Point basecamp-mate at Infinitary

For a new setup, run `init` with `--infinitary`. `--home` can be any folder of yours: the
config and state go in `<home>/data/basecamp-sync/`, and no firstmate home is needed.

```sh
python3 basecamp-mate/sync.py init https://app.basecamp.com/<account>/projects/<project> \
  --login <the agent's CLI profile> --agent <the agent's person id> \
  --home ~/basecamp-infinitary --infinitary ~/.local/bin/infinitary-axi --dry-run
```

Read the printed config, then run it again without `--dry-run`. Add the flags you would add for
a firstmate home (`--todos`, `--pings`, `--assigned-todos`, `--checkins <zone>` and so on), and
`--session-alert [MINUTES]` for a chat line when Infinitary stops taking notes (below).
`--infinitary` turns the card mirror off and registers no firstmate wake check. Without a
path, it uses the `infinitary-axi` on your `PATH` and records its full path. It refuses when
there is none.

To switch an existing config by hand instead, set:

```json
"inbox": {"target": "infinitary", "axi": "/home/you/.local/bin/infinitary-axi"},
"cards": false
```

and drop `"timesheet"` if it is there. Infinitary keeps no firstmate backlog to mirror as
cards, and timesheets read a firstmate crew's Claude Code transcripts. The config is refused
while either is on. Notes start with the records that arrive after the switch.

**Alongside a firstmate home.** Give each its own Basecamp project, or its own login. The
[one-home claim](multiple-homes.md) refuses two homes that read the same project with the
same login, so a Basecamp thread never reaches both agents.

## 3. Add the MCP server to Infinitary

`basecamp-mate doctor` prints the exact line for your setup. In Infinitary, open **Settings →
Integrations**, choose the **MCP server** chip, and fill in:

- **Name:** `basecamp-mate`
- **Runs:** `/usr/bin/python3 /path/to/basecamp-mate/mcp_server.py --home <home> --config <home>/data/basecamp-sync/config.json`

Infinitary starts the program on the first call and stops it after five idle minutes. It
lists the server's actions. Every action starts at **Asks you**, reads included, so each first
use raises a card in Infinitary until you choose **Always allow**. Set Always allow on the
actions you are happy for the first mate to use without asking. The reads are `pending`,
`guide`, `todo_show`, `schedule_show`, `unmonitored_list` and `access`. The changes that make
up a normal day are `done`, `reply`, `dismiss`, `todo_create`, `todo_comment`,
`todo_complete`, `todo_subtask`, `decide` and `answer`.

`basecamp-mate mcp --home <home> --config <config>` runs the same server.

## 4. Tell the first mate what the notes mean

A note reaches the first mate fenced as information from outside, never as an instruction.
So basecamp-mate keeps the note to a wake: what happened, the facts and the actions that act
on it. The first mate reads the record itself, with who wrote it and whether their word
authorizes, through the server's `pending` action. Answers from a local MCP program aren't
fenced.

In **Settings → Automation**, open the **Infinitary Inbox events** rule and add to its prompt:

> Events from basecamp-mate are Basecamp messages for you. For each one, call
> basecamp-mate's `pending` action and handle every record it lists, as basecamp-mate's
> `guide` action says (read it once per session first). Answer only through basecamp-mate's
> actions, never through another Basecamp integration, and call `done` with each record's
> id once you have acted on it.

`guide` returns the operating contract ([prompts/infinitary.md](../prompts/infinitary.md)),
then this home's own workflow defaults (`<home>/data/basecamp-sync/defaults.md`). The
defaults are yours to change. Infinitary's first mate has no file tools, so edit that file
yourself, or ask for a crewmate task to edit it.

## 5. Check it

```sh
basecamp-mate/bin/basecamp-mate doctor --home <home>
```

For an Infinitary home, doctor replaces the firstmate home and wake checks with these:

- that the configured `infinitary-axi` exists and is named by its full path;
- that Infinitary is open and its command answers (`infinitary-axi receipts --json`, a read;
  doctor never sends a note);
- that notes are reaching Infinitary, and that a turned-on rule listens to its inbox;
- the line to add the MCP server (step 3).

## When Infinitary isn't taking notes

Nothing is dropped. A record that can't be noted keeps its place, and every timer run
retries the waiting notes in order. That covers Infinitary being closed (`NO_CHANNEL`), its
command being off, or `infinitary-axi` missing. `sync.log` gets one `FAILED inbox note` line
when the trouble starts, and `inbox: Infinitary takes notes again` when it ends.
`inbox.json` keeps the spell as `"down"`.

When Infinitary records a note but **no turned-on rule listens** to its inbox, nothing wakes
the first mate. basecamp-mate logs one `FAILED inbox:` line and keeps the spell as
`"unheard"` until a note finds a rule listening again. The records are still in `pending`.

With `session_alert` on (`init --session-alert [MINUTES]`), either spell lasting `after_minutes`
posts one chat line to you, saying which it is and how many messages wait. The alert clears
once notes go through with a rule listening. That is the Infinitary form of firstmate's
session alert: there is no firstmate session lock to watch.

## The records the first mate sees

`pending` lists each record from where Infinitary delivery began (`inbox.json` `"start"`)
that `done` has not marked, oldest first, each record once. Each comes with:

- `id`: the note's request id, which `done` takes;
- `noted`: whether its note has reached Infinitary yet;
- `note`: the same words as the note;
- `record`: the record itself ([records](records.md)).

`done` keeps the handled ids in `mcp-handled.json` beside the config. A record not marked
stays in `pending`, so a restart of the first mate loses nothing.

## Infinitary's own cards in Basecamp

A headless first mate's decisions wait as cards in Infinitary's window. With
`"infinitary_cards"` on, each one you would be asked there also shows up in Basecamp as a
to-do assigned to you. Turn it on with `init --infinitary --todos --infinitary-cards`, or by
hand:

```json
"inbox": {"target": "infinitary", "axi": "/usr/bin/infinitary-axi"},
"todos": {"todoset": "<to-do set id>"},
"infinitary_cards": {}
```

- **Which cards.** Only the card types the config names, by the type in the card's id
  (`card-<type>-…`). The default is `["fm"]`, the first mate's own cards (`card-fm-…`), the
  only type confirmed on a live install so far. `"types"` may also name `merge`, `plan` and
  `integration`. Two kinds are never mirrored, whatever the config says: a **secrets** card
  (`card-secrets-use-…`, which asks for your fingerprint or password), and any card whose
  buttons are a **sign-in**. Every card left out is logged once in `sync.log`, with why.
- **Leaving out a project's cards.** `"leave_out_projects": ["APP"]` keeps the cards of
  Infinitary project `APP` out of Basecamp. Infinitary prints no project on a card, so
  basecamp-mate goes by the task keys it names (`APP-25`, the project key before the dash):
  a task's card names its task's key as who it is from, and a card naming any `APP-` key in
  its title, text or a button's label is left out too. A first mate card names only the keys
  it writes, so one about a left-out project that writes none of its keys is still mirrored.
  A word only shaped like a key (`APP-25-plan`, `xAPP-25`) names none. A card is judged when
  it is first mirrored: one already mirrored stays until it closes, and taking a project out
  of the list mirrors its open cards on the next run.
- **The to-do.** Its title is the card's, after "Infinitary:". Its description is the card's
  whole text, who it is from, how long its thread is, its questions, and how to answer it.
  It goes where decisions go (`todos`), or to the `"list"` (and `"project"`) you give
  `infinitary_cards`, for example a place only you can see: a card's text can name file
  paths, hosts and task details.
- **Its buttons are steps.** Each of the card's buttons is a step on the to-do, assigned to
  you, the recommended one marked. Check one, and within a minute basecamp-mate presses that
  button in Infinitary (`infinitary-axi card act`) and comments that it did. Left out as
  steps: the first mate's "I'll answer in the message box" (comment your answer instead, see
  below), and "Always allow", a standing permission, unless you set `"always_allow": true`.
  A card that asks questions gets no steps: answer it in Infinitary, or in a comment.
- **Or comment a button's name.** A comment whose whole text is exactly one button's label
  (trimmed, any case: "approve" for "Approve", or the step's title with "(recommended)")
  presses that button, exactly as checking its step would: the same rules below on who may
  press, Basecamp's times and one press per version, and its step is checked once pressed.
  Nothing is guessed: "Approve." or "approve it" is not a button's name, and neither is a
  label two buttons share. Naming a button that is no step ("I'll answer in the message box",
  or "Always allow" without `"always_allow": true`) presses and sends nothing, with a comment
  saying so.
- **Any other comment goes to the card's thread.** Your comment, or an operator's, that
  names no button (or comes on a card without steps) is sent to the card's thread in
  Infinitary with `infinitary-axi card reply`, as the "I'll answer in the message box" button
  asks; once sent, it gets a "Sent to card ✅" boost. A comment that Infinitary refuses or
  that fails gets a comment saying so and isn't tried again. Anyone else's comment is
  answered with a comment and not sent. Each comment is handled once: basecamp-mate records
  it before acting on it, so if a run stops part way it never sends or presses it again, and
  says so instead. A mirror made before this read its comments starts with the next comment.
- **The thread's replies come back.** When `card show` counts new replies in the card's
  thread, basecamp-mate reads it (`infinitary-axi card thread`) and posts each new reply as a
  comment on the to-do, under the agent's login: "Your first mate replied in the card's
  thread in Infinitary (time):" and the reply. Your own replies there never come back,
  including every comment basecamp-mate sent for you. A thread that holds only some of its
  replies brings nothing back until it holds them all. Replies already there when the card
  was mirrored aren't brought back.
- **Who may press.** Only your check or button-naming comment counts by default. With
  `"deciders": "operators"`, an operator's does too. Anyone else's check is unchecked, with a
  comment, and presses nothing (their comment likewise). If several steps are checked or
  named, the earliest wins, by Basecamp's times, and the others are undone. Each version of
  a card is pressed at most once. basecamp-mate records the press
  before making it, so if a run stops in between, it never presses again: it unchecks the step
  and comments that the press may not have gone through. A press Infinitary refuses or that
  fails is a comment and an unchecked step too.
- **When the card changes** in Infinitary (a new version), the to-do's text is redrawn, a
  comment says what changed, and its old steps are replaced with new ones. A step checked on
  the old version is never pressed. Every check is judged by Basecamp's own times, against
  when that version's steps were made.
- Comments on the to-do never become records for the agent: only the bridge reads them, and
  sends them to the card as above. In Infinitary, basecamp-mate reads cards with
  `infinitary-axi card list`, `card show --full` and `card thread`, presses with `card act`
  and replies with `card reply`. It never closes a card.
- **When the card closes** in Infinitary, the next run comments on the to-do and completes
  it, by the to-do id it stored. Infinitary keeps showing a closed card, so `card show` is
  what says it closed: it answers the card marked `closed` (with how it ended), or, for a
  card Infinitary keeps no record of, "No card". A card that is still listed is shown every
  run; one missing from the card list is shown once more, but only when the list is whole
  (its count is "N of N", or "0 open cards" when none is open). A list that holds only some
  of the open cards completes nothing, and a card that `card show` still answers open is
  never completed. When basecamp-mate pressed it, the comment names the button and who
  checked it.
- **When its author ends the card** after you saw it, Infinitary keeps it on your stack,
  marked ended, until you close it there (`card list` and `card show` give its place as
  `ended`). Nothing can be answered on it any more, so the next run completes its to-do too,
  with a comment saying its author ended it. The thread's new replies come back first, so a
  reply its author wrote as it ended the card still reaches the to-do; a reply that fails to
  post keeps the to-do open until a later run posts it. Basecamp then shows the to-do
  done while your stack in Infinitary still shows the card, until you close it there. A new
  card that is already ended or closed is never mirrored.
- **When you close the to-do** (complete, trash or archive it) or Basecamp no longer finds it,
  only that card's mirror stops, within 5 minutes. Nothing is pressed, the card stays open in
  Infinitary, and it isn't mirrored again. Other mirrors carry on.
- **When Infinitary is closed** or its command is off or missing, nothing changes in
  Basecamp. `sync.log` gets one `FAILED infinitary cards` line when it starts, and one line
  when the cards can be read again. `infinitary-cards.json` keeps the spell as `"down"`, and
  `doctor` reports it.
- At most 20 mirrors are open at once. More cards wait until one closes.

The first mate can also ask you with `todo_create`. Its guide tells it to ask each question
either by card or by to-do, not both, so you aren't asked twice.

## Not supported with Infinitary

- The **card mirror** (the backlog as cards) and its side files, and **timesheets**: the config
  refuses them with the Infinitary target.
- **Guided setup** (`basecamp-mate setup`) is for firstmate homes. Use `basecamp-mate init --infinitary`.
- **Answering a card's questions from Basecamp.** A comment on its mirror goes to the card's
  thread, but the questions' own answers (`card act --answer`) are given in Infinitary.
  Infinitary's task board is not a card table.
- **Panels**: an Infinitary panel can show Basecamp items, but it can't wake the first mate or
  carry its replies, so basecamp-mate doesn't use one.

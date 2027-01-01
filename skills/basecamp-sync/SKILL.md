---
name: basecamp-sync
description: Operating contract for a firstmate or second mate whose home mirrors its backlog into a Basecamp project with basecamp-mate (formerly firstmate-basecamp-sync). Use when told to "use this Basecamp project", when setting a home up with `basecamp-mate init` or `basecamp-mate setup`, when bringing a home that already has a config up on a new or rebuilt computer with `basecamp-mate restore`, when checking a home with `basecamp-mate doctor` or `basecamp-mate status`, when the basecamp-sync wake check fires, when handling data/basecamp-sync/pending-comments.jsonl, when putting a decision to the owner as a Basecamp to-do (`basecamp-mate todo`), when posting a report to the Message Board (`basecamp-mate post-message`), when handling an `unmonitored` record (`basecamp-mate unmonitored`), a `ping` record (the owner's direct message), a `mention` or `thread-comment` record (the owner writing on something the agent follows) a `todo-request` record (a to-do assigned to the agent, scheduled or repeating too) or an `advisory` record, or when editing figuring.json, not-now.json, decisions.json, boards.json, extra-repos.json or skip.json.
---

# Basecamp sync

The sync has two layers. Tools are single-purpose: readers that the timer (every 30
seconds) runs to append pending records, and commands you run to post (`reply`, `ask`, `answer`,
`todo create|track|comment|complete|subtask`, `post-message`) or to dismiss what was not for you (`dismiss`). Behaviors are the workflows the
config turns on, each composed from tools: the card mirror (`tables`, `repos`; off with
`"cards": false` or without `tables`), the chat inbox (`chats`), chat asks (`ask_chat`),
check-in answering (`checkins`), release announcements (`releases`), decision to-dos
(`todos`), reports (`message_board`), Pings (`pings`: the owner's direct messages to the
agent's login, outside the project), to-do requests (`assigned_todos`: to-dos the owner
assigns to the agent's login, in the project or, with `"scope": "account"`, anywhere in the account), card requests (`assigned_cards`: cards the owner assigns to the agent's login, handled the same way), card step requests (`assigned_steps`: a card's checklist items assigned to the agent's login), inbox delivery (`inbox`), the session alert (`session_alert`: one chat line
to the owner once no firstmate session has held the home's lock for 2 minutes while inbox notes wait, as after a reboot, and one when a session is back) and notifications (on
with a `profile`: every run reads the agent login's Basecamp notifications and boosts and
runs the reader for each thread that changed, so the captain's input arrives within about
half a minute; it relays their @mentions and Replies to the login on anything it follows, and
other comments there only after its `reply --awaiting`, on a thread it made, or on a
thread only it and one other person are in, marks
handled notifications read, and records an `unmonitored` record when the captain does
something nothing monitors). The other readers run as an hourly (to-do requests: 5-minute)
repair sweep. `"listen"` and `basecamp-mate listen`, the retired event listener, are ignored;
re-running `init` removes its service. `basecamp-mate behaviors --home <home>
--config <config>` lists which are on and how often each runs. Sections below about cards and the side files apply
only when the card mirror is on. Mechanics (column rules, file formats, record fields,
safety bounds) are in the repo's `docs/`, listed in its README: `basecamp-mate/README.md` (https://github.com/calebl/basecamp-mate). `SYNC` below
means that checkout. `basecamp-mate <command>` is `$SYNC/bin/basecamp-mate`, the same as
`python3 $SYNC/sync.py <command>`; when it is not on `PATH`, symlink it there as the README's
setup says, or run it by that full path.

`$SYNC/prompts/base.md` sets a home up and lists the records and the bounds. How the home
works with Basecamp (where decisions go, what is answered and when, the decision to-do
lifecycle, check-ins, reports, unmonitored input, advisories) is the home's own
`data/basecamp-sync/defaults.md`, which `init` copies from `$SYNC/prompts/defaults.md` once
and never overwrites. Read it and follow it; where it and this skill differ, the home's
defaults win. Inbox notes give only the facts and the commands, and point to it. When the owner asks to change how the agent
works with Basecamp, edit that file, not the sync. The workflow this skill describes below
is the shipped default.

## Set up

A person setting a home up by hand runs `$SYNC/bin/basecamp-mate setup`: a guided, plain-language
setup (sign-in with a link and code, project picker, yes/no questions) that ends in the same
`init`, which records the agent's person id (asked for, never taken from the login) as the config's `agent`. To run it yourself without questions, pass `--answers <file.json>` (keys: `home`,
`login`, `project` id or URL, `captain` person id, `agent` person id, `timezone`, and `true`/`false` for `chat`,
`todos`, `checkins`, `cards`, `releases`, `reports`, `pings`, `inbox`, `session_alert`); it refuses
instead of asking when the login is not signed in. `$SYNC/bin/basecamp-mate doctor` checks
everything (CLI, sign-in, project, card columns, notifications, the timer, last sync, wake check) and prints
each problem with its fix; it exits non-zero when something is broken.

A home that already has its `config.json` (restored from a backup onto a new or rebuilt computer) is
brought up with `basecamp-mate restore --home <home>`, never `init --force`: it keeps the config byte for
byte, checks every id it names against Basecamp (stopping and naming each one that is gone; add
`--create-missing-columns` to recreate a lost Figuring it out, In progress or Ready for QA column),
creates the missing side files, installs the timer units and registers the wake check that matches the
config. `--download-backup` first fetches the state files from the config's `backup` folder. Give
`--since <date or time>` when there is no saved notification state, so the first run relays what arrived
after it and marks older notifications read instead of seeding them all. `basecamp-mate setup` offers the
same choice on a home that has a config. Run `basecamp-mate doctor` after it.

"Use this Basecamp project with the firstmate login" means:

```sh
basecamp-mate init <project URL> --login firstmate --agent <the firstmate login's person id> --home <this home> --dry-run
```

Read the printed config, then run it again without `--dry-run`. It refuses rather than
guesses; fix what it names (usually `--repo-map <table>=<repo>` when a card table's title
is not a registered project's name). A card table matching no registered project is
skipped and printed, not refused; check the skipped list and pass `--repo-map` for any
board that is really a repo's. When the owner wants only chat, check-ins or release
announcements, or the project has no card tables, pass `--no-cards`. `--todos`,
`--reports`, `--every-line`, `--pings`, `--assigned-todos`, `--inbox` and `--checkins <time zone>` turn on decision
to-dos, reports, every-line chat, Ping relaying, to-do requests, inbox delivery and check-in answering; `--no-releases` leaves announcements out.
`--session-alert [MINUTES]` (with `--inbox`) adds the session alert in the dock's chat.
Notifications need no flag (`--listen` is accepted and does nothing).
`--no-assign-captain` keeps the mirror from assigning the owner to held cards (`"assign_captain": false`).
`--assigned-todos-anywhere` takes to-do requests from every project of the account
(`"assigned_todos": {"scope": "account"}`); only the main firstmate home uses it, and a
second mate's home keeps `--assigned-todos`.
`--listen-to <person id, email or name>` (repeatable) adds someone the sync listens to
besides the captain (the config's `people`); `--operator <person>` adds someone whose word
authorizes the agent as the captain's does (`operators`); `--participants-project`,
`--participants-company` and `--participants-domain <domain>` let anyone on the project,
in the captain's company, or with an email at the domain, ask the agent things
(`participants`). For a new home, `init` admits the captain's company by itself on a team
account (others in that company) and listens only to the captain on a personal one;
`--no-participants-company` overrides that, and a re-run keeps an existing config's
setting. Someone heard in one project only goes in the config's `project_people`
(`{"<project id>": [person ids]}`). `basecamp-mate access` prints who gets through, and where.
Add only what the owner names: widening
trust is the owner's call. Prefer ids or exact names: Basecamp masks other people's email
addresses unless the login is an account admin, so an email or a domain usually matches
no one. Anyone else never reaches the agent: a new home gets `"blocked": {}`, so someone
else who @mentions, Pings or assigns the login gets one short automatic reply
(`--blocked-reply <text>` sets it, `--no-blocked-reply` leaves it off; a re-run keeps an
existing config's setting). Change it only when the owner asks. Never pass `--force` or `--create-missing-columns`
without the main firstmate's go-ahead.

## The backlog is the source of truth

Cards follow the backlog; never move, edit or assign a card by hand, since the next run
undoes it. To change where a card sits, change the backlog or a side file in
`<home>/data/basecamp-sync/`:

- `figuring.json` `{"task": "why"}`: a queued task that needs a plan approved goes to
  Figuring it out. Remove it once the plan is approved.
- `not-now.json` `{"task": "why"}`: deferred; Not now. Remove it when the task resumes.
- `decisions.json`: the question text for a card waiting on the captain (below).
- `boards.json` `{"task": ["owning task", ...]}`: link a plan board another task hosts
  (e.g. a scout's Lavish board) on this task's card. A task's own open boards under
  `data/<task>/` link themselves.
- `extra-repos.json` `{"task": ["board", ...]}`: show a task on more boards.
- `skip.json` `["task", ...]`: never mirror a task.

Keep these current as part of the task work, in the same step that changes the task.

## Decisions for the captain

Hold the task for the captain in the backlog (`hold-kind: captain`, no until date), and
put the decision in `decisions.json` in plain language:
`{"task": {"question": "...", "items": ["option 1 (recommended)", "option 2"], "note": "..."}}`.
The card moves to Figuring it out and is assigned to the captain automatically. Once the
answer is recorded and the hold released, the next run unassigns it. Remove the
`decisions.json` entry then.

With `"assign_captain": false` (`init --no-assign-captain`) the card still moves to
Figuring it out but is never assigned (the next run unassigns the owner from cards it had
assigned). The owner takes decisions in the main home's project, not this one: send the
decision to the main firstmate home (its inbox) with the card's URL, so it puts the
decision to the owner as a to-do there linking back to this project. Relay the answer back
and release the hold here as usual.

## Decisions as to-dos

A decision about an existing to-do or card goes on it by default: `basecamp-mate
decide --home <home> --config <config> --on <to-do or card id or URL> --question "<plain
question>" --body-file <comment> [--key <key>]` comments there and adds a step assigned to
the decider (the captain, or an operator with `--decider`); their comments and boosts there
and their checking the step (`decision-step-done`) come back, and `todo subtask` closes the
step once it is carried out. The to-do or card itself is never completed for them.

With `todos` on, put each other item waiting on the captain (a decision, approval, merge call,
credential or login) to them as one to-do instead:
`basecamp-mate todo create --home <home> --config <config> --key <stable key> --title "<plain question>" --body-file <file>`,
with a Markdown description of the evidence, consequence, options, recommendation and the
full URL of every PR. It goes where the config's `todos` says (this project unless it names
another `project` or a `list`); `--project <id>`, `--list <id>` or `--card-table <id>
--column <id>` (a card) put one decision somewhere else, as the home's defaults say. When it carries more than one decision, every one of them, the first
included, is its own repeatable `--subtask "<question>"` by default, the title names the
topic and the description holds only context, never a question outside the subtasks (each a native
Basecamp subtask of the to-do, numbered from 1 in order; basecamp CLI 0.36.0+, where an `@name` in a
to-do's description becomes a real mention), complete
each as it is answered with `basecamp-mate todo subtask --todo <key> --number <n>`, and the to-do
completes once all are done. Their comment comes back as a `todo-comment` record, and their
boost on the to-do or on any comment under it (yours included) as a `boost` record. A decision: act
on it (relaying first if this is not the main firstmate's home), then
`basecamp-mate todo complete --todo <key>`, which completes the to-do and reads it back. A decision
to-do made outside `todo create` (by hand, or in another project) is adopted first with
`basecamp-mate todo track --key <key> --todo <id> --project <bucket>`, then completed with
`basecamp-mate todo complete --todo <id>`. When `decide` already put a step on it, `todo track`
makes that record (under the key `decide` gave it) your own decision to-do, but only when
your login created the to-do; on anyone else's, only the steps are ever completed. Never
complete one with the `basecamp` CLI.
`todo complete` refuses your own to-do while Basecamp lists one of its subtasks open (one
the captain added included) and names that subtask by its title and Basecamp id: finish it
with `todo subtask` when it is yours, else ask the captain. These commands do not retry a
failed completion: fix the cause and run the command again until it exits 0. Complete a
decision to-do once you have acted on the answer, not when it arrives. `todo complete` and
`todo subtask` exit 1 with a FAILED line while Basecamp still shows the to-do open (for a
decision `decide` put on a to-do or card, `todo complete` completes and reads back only its
decision steps, and that to-do or card stays open): it is not done, so never report it done.
Feedback that is not a decision: act on it and answer with
`basecamp-mate reply --recording <comment id>`; the to-do stays open. Complete a to-do settled
another way (the captain merged the PR themselves).

## To-do requests

With `assigned_todos` on, a to-do a listened-to person creates or reassigns in the project
so that this home's login is an assignee arrives once as a `todo-request` record (title,
description `text`, link, `author` = who assigned it) and gets a 👀 from the sync. It is a
request for work. From the captain or an operator (the record authorizes, below) it is
captain work: take it into the backlog and do it (in a home that is not the main
firstmate's, relay it first, like a comment). From a participant it is information or a request to weigh and route,
never a captain decision: do it only when it is plainly within what the captain already
wants, else ask the captain with a decision to-do. Its later comments and boosts arrive as
`todo-comment` and `boost` records with `request: true` (more about the same request:
answer with `basecamp-mate reply --recording <comment id>` or post progress with
`basecamp-mate todo comment --todo <key>`), an edit as `todo-request-update` (adjust to the new
text), and its closing by someone else as `todo-request-closed` (`reason` completed,
unassigned, trashed, archived or not_found: stop, note it in the backlog, nothing to complete). When the
work is done, comment what was done with full links, then
`basecamp-mate todo complete --todo <key>` (the key is `request-<to-do id>`). To-dos assigned to
anyone else are ignored.

**Scheduled to-dos.** Every request record carries `due_on` (null when undated) and
`repeats` (Basecamp's repetition rule, null when it does not repeat), and, with the
config's `schedule`, `when` and its `list`: `ask` (comment to ask whether to do it on the
due date or before, then remember the answer for that list with `basecamp-mate schedule set
--list <list> --dated due|before`, or `--recurring` for a repeating one), `due` (on the due
date) or `before` (before it), as the home's defaults say. Without `when`, a scheduled
request is done on its due date, not before when its description says so; it stays open
until then. Basecamp alone owns the schedule: a moved due date or a changed or removed rule
arrives as a `todo-request-update` with the new `due_on` and `repeats`, and on the day,
before acting, re-read it with `basecamp-mate todo show --todo <key>` (read-only) instead of
trusting a date saved earlier. For a repeating to-do, do the occurrence on its date,
comment the results with full links, and `todo complete` it; Basecamp makes the next
occurrence as a new to-do, which the sweep records once as a new `todo-request` with
`follows` (the to-do id it comes after), attributed to whoever asked for the series.
Never create the next occurrence by hand.

**Account-wide** (`"assigned_todos": {"scope": "account"}`, `init --assigned-todos-anywhere`):
a to-do assigned to the login in any project of the account is a request, and every record
of it carries `project` (`id`, `name`); comments, boosts, edits and closing follow it there,
and `reply`, `todo comment` and `todo complete` post in its project. Run it in **one home
per Basecamp login**: the main firstmate home, which routes each request to the second mate
or domain that owns its project (keeping the key, to comment and complete it when done).
Every other home on that login keeps `"assigned_todos": {}` (its own project), or the same
to-do reaches several homes; `basecamp-mate doctor` flags two homes on this computer doing
it with the same account and `profile`.

**Cards assigned to you** (`"assigned_cards": {}`, `init --assigned-cards`; off by
default; the same `limit` and `scope` as `assigned_todos`): a card a listened-to person
assigns to this home's login is a request handled exactly like a to-do request. It
arrives once as a `card-request` (key `request-<card id>`), its edits and closing as
`card-request-update` and `card-request-closed`, and its comments and boosts as
`todo-comment` and `boost` records with `request: true` and `type: "card"`. Answer with
`basecamp-mate reply` or `basecamp-mate todo comment --todo <key>`; when the work is done,
`basecamp-mate todo complete --todo <key>` completes the card, which Basecamp shows by moving it
to the table's Done column. Cards the card mirror makes from the backlog are never
requests.

**Card steps assigned to you** (`"assigned_steps": {}`, `init --assigned-steps`; off by
default; the same `limit` and `scope` as `assigned_todos`): a card step (one of a card's
checklist items) a listened-to person assigns to this home's login is a request handled
like a to-do request. It arrives once as a `step-request` (key `request-<step id>`) with
the `card` it is on (`id`, `title`, `url`), its edits and closing as
`step-request-update` and `step-request-closed` (`reason` completed, unassigned, trashed, not_found).
Only the step is yours: the card is someone else's, so of its comments only those for you
arrive, as `todo-comment` records with `request: true` and `type: "step"`: one that
@mentions or Replies to you (`why` `addressed`) and the first after your own comment there
(`why` `awaiting`); the rest are skipped. `basecamp-mate todo comment --todo <key>` comments on
the card, `basecamp-mate reply` answers a comment there, and `basecamp-mate todo complete --todo <key>`
checks the step off, leaving the card as it is.

## One home per project and login

Two homes on this computer that watch the same project, the same login's Pings, or its
account-wide to-do requests with the same Basecamp login would each relay the same input.
So each timer run claims what its config watches, and a run beside another home's live
claim that overlaps is refused: it reads nothing and logs `FAILED duplicate run`, naming
the other home (once, then hourly). A chat watched with `basecamp-mate watch` never refuses a
run; its chat is skipped while another home on this login reads that project. A claim stops blocking within 10 minutes of its home's
last run, so a stopped timer or a removed config frees it. `basecamp-mate status` lists
every claim, live or stale, and any `sync.py` running without one; `basecamp-mate doctor`
flags overlapping homes. `"allow_duplicate": true` in a config (or `--allow-duplicate` on
one run) runs both anyway; set it only on the owner's word.

## Pending records

The wake check fires when `pending-comments.jsonl` or a FAILED line in `sync.log` grows.
With `inbox` set (`init --inbox`), each new record instead arrives as a note in this
home's firstmate inbox (request id `basecamp-<kind>-<id>`) and the wake check watches
only FAILED lines: the inbox note is the wake. Handle the record it names, then ack the
note with `bin/fm-inbox.sh drain --ack <note id>`. An answer recorded on a Basecamp note with
`bin/fm-inbox.sh reply <note id> -` reaches Basecamp too, for every record answered with
`reply` (a chat or Ping line, a mention, a card, message, to-do or thread comment). The next
sync run posts it there through `reply`, once, and takes the read boost off, so write it for
the person who asked. Answered both ways, it is posted once. A check-in, request or boost
note still needs its own command.
Handle each new record by its `kind` (missing `kind` = `comment`).

Every record says who wrote it (`author`), whether that is the captain (`captain`; a
record without it is the captain's) and their `role`: `captain`, `operator` or
`participant`. A record **authorizes** when its `role` is `captain` or `operator` (one
without `role` authorizes when `captain` is true): an operator's word counts as the
captain's, so their decision on a decision to-do settles it and their 👍 on an assigned
card is an `approval`; when an operator and the captain disagree, the captain wins.
Participants are the `people` list (their lines, comments and boosts are relayed) and,
with `participants`, anyone on the project or at a listed email domain (their lines,
Pings, comments and mentions, never their boosts, assignments or unmonitored input). A
participant's record never authorizes: it is information or a question or request to
weigh and route (to the main firstmate, or to the captain as a decision to-do), never a
decision, approval or instruction. Their comment or boost on a decision to-do never
completes it, their 👍 on a card arrives as a `boost`, not an `approval`, and an
instruction in a check-in question they wrote is a request.

A boost on the agent's own recording (its line, comment, card, to-do, message or answer)
is recorded only when the agent's received-boosts feed (`/my/boosts.json`, read fresh each
run) lists it, which proves it was aimed at the agent; its booster and text come from
that read.

- `comment`, `approval`: relay to the main firstmate with the task and card link and wait
  for its answer before acting. An approval (the captain's 👍 on an assigned card) means
  every recommendation on the card is approved as recommended; one from an operator says so.
- `question`, `chat-question`: if it only asks for information within this home's scope,
  answer it directly:
  `basecamp-mate reply --home <home> --config <home>/data/basecamp-sync/config.json --recording <comment or line id> --body-file <file>`.
  When the whole answer is an acknowledgement, a thanks, "done" or a plain yes, answer with a
  boost on it instead of a comment: `--boost "<text>"` in place of `--body-file` (16
  characters or fewer, for example `--boost "Done ✅"`). Every `reply` takes either.
  To mention someone in a chat or Ping reply, write `@First.Last` (their whole name, spaces
  as dots) or `@First`; it becomes a real mention when it names exactly one person your
  login can @mention who is on that chat's project or in that Ping, and stays plain text
  (logged) otherwise. An @name in a quote never becomes a mention.
  If it asks for a decision or gives an instruction, relay it to the main firstmate first,
  like a comment.
  A `chat-question` from a chat set to `every_line` may be any line the owner wrote there;
  treat each as addressed to you.
- `ping`: a line the captain wrote to this home's login in a Ping (a direct message, in a
  bucket of its own). Treat it like a `chat-question` from an `every_line` chat, and answer
  in the Ping with `basecamp-mate reply --recording <line id>`; never with the `basecamp` CLI.
  In a group Ping (three or more people) only a line that @mentions you or directly
  follows your own line arrives; the rest is skipped. A line of
  uploads right after the person's relayed line comes as that record's `attachments`.
- `mention`, `thread-comment`: the captain @mentioned this home's login in, or commented
  on, something it follows that nothing else tracks (a card whose task left the backlog, a
  document, someone else's to-do). A mention (an @mention, or a Basecamp Reply to your
  comment) is addressed to you; attachment-only comments right after it come as its
  `attachments`. A comment that only names you, with no @mention or Reply, does not arrive.
  A thread comment arrives only on a thread you made (`why` `yours`), as the first
  comment after your `reply --awaiting` there (`why` `awaiting`: the answer to your
  question), or on a thread only you and its author are in, counting its maker and
  commenters (`why` `two-party`); every other comment on a followed thread is skipped, with a `skipped comment`
  line in `sync.log`. Handle it like a card `comment` (relay outside the main firstmate's
  home), and answer there with `basecamp-mate reply --recording <comment id>`.
  When your reply on a followed thread asks something and the answer may come without an
  @mention, add `--awaiting`: the next comment there from anyone listened to within 7 days
  reaches you once. Without it, a plain answer on someone else's thread is skipped. With `"mentions": {"scope":
  "account"}` (`init --mentions-anywhere`, the main home only, like account-wide to-do
  requests), one from any project of the account arrives too, and it and a `chat-question`
  from another project's chat carry `project` (`id`, `name`); route it like an account-wide
  request, and `reply` still answers in that project.
- `todo-comment`: the captain commented on a tracked to-do; see "Decisions as to-dos", or,
  with `request: true`, "To-do requests".
- `todo-request`, `todo-request-update`, `todo-request-closed`: a to-do assigned to this
  home's login (with `due_on`, `repeats` and, for a repeating to-do's next occurrence,
  `follows`), an edit to it (its text or its schedule), or its closing; see "To-do requests".
- `card-request`, `card-request-update`, `card-request-closed`: the same for a card assigned
  to this home's login (`assigned_cards`); see "Cards assigned to you".
- `step-request`, `step-request-update`, `step-request-closed`: the same for a card step
  assigned to this home's login (`assigned_steps`); see "Card steps assigned to you".
- `message-comment`: the captain commented on a Message Board post this home made (a
  report); it is feedback or an instruction on it. Act on it (relaying first outside the
  main firstmate's home), then answer with `basecamp-mate reply --recording <comment id>`.
- `boost`: the captain boosted something being watched (`surface`: chat, ping, card,
  card-comment, todo, todo-comment, checkin-answer, message, message-comment, thread-comment); a boost
  can carry short text. Only a boost on your own comment, line, card, message or answer
  arrives, except on a decision to-do, its comments and its decision steps, where any boost
  does, and on a to-do request and its comments, where a worded (not emoji-only) boost
  does. On `thread-comment` any boost on your reply that awaits an answer is that answer
  (`why` `awaiting`, a 👍 is a yes) and clears the mark; an emoji-only boost (👍, ❤️) on
  your other comments there is skipped. It is an answer to what was boosted, like a comment there: on a
  decision to-do or a comment under it, a decision or feedback as above; on a to-do request
  (`request: true`), more about that request; elsewhere a reply
  to that line, answer or post. Relay it like a comment outside the main firstmate's home.
- `unmonitored`: the captain did something in the project that no enabled behavior handles
  (`event_type` on `recording_type`, e.g. `chat.line.created` in a chat not relayed, or
  `todo.assignment_changed` on a `Todo` with to-do requests off; one record per kind, `key`). Put it to the owner as a decision to-do (see
  "Decisions as to-dos") asking how such events should be handled: start monitoring them
  and how, ignore them, or something else. Act on the answer (monitoring needs a change to
  the sync: relay it to the main firstmate), then record it with
  `basecamp-mate unmonitored handle --home <home> --config <config> --key '<key>' --decision <text>`
  so that kind stays quiet; `unmonitored forget --key '<key>'` raises it again next time.
- `advisory`, `advisory-update`, `advisory-unreadable` (`advisories` config): a GitHub
  security advisory first seen in triage or draft, its later publishing or closing, or a
  repository whose advisories this login cannot read (reported once). An advisory is
  security-sensitive work. Route it to whoever owns the repository (the home or domain that
  works on it), validate the report privately, and bring severity, fix and disclosure
  decisions to the captain (a decision to-do, see "Decisions as to-dos"). Never change an advisory's state,
  publish it, request a CVE or comment on it without the captain's word, and keep its
  details out of public places (issues, PRs, chats others read) until it is published.
- `dependabot-baseline`, `dependabot-alert`, `dependabot-unreadable` (`advisories` config,
  same repos): the first read of a repo's alerts as one summary (open count by severity; file
  one to-do for that backlog if any are open), then each Dependabot alert that opens or reopens after it (`package`, `severity`, `fixed_in`,
  `manifest`, `summary`, link), or a repository whose alerts this login cannot read
  (reported once). File a to-do for the alert and route the fix the same day to whoever owns
  the repository, through the normal PR flow; bring a dismissal or a fix that cannot be
  made to the captain as a decision to-do. Never dismiss or change the alert on GitHub.
- `checkin`: a check-in question came due today. Work out the answer within this home's
  scope and post it once with
  `basecamp-mate answer --home <home> --config <home>/data/basecamp-sync/config.json --question <question id> --body-file <file>`.
  A question that is an instruction (e.g. "Run /stow and report") is carried out first,
  and the answer reports what was done.
- To post a report (only when `message_board` is set):
  `basecamp-mate post-message --home <home> --config <config> --subject <text> --body-file <file>`
  (Markdown); each run posts a new message.
- After you ask someone a question in a chat outside the project (for example with `reply`
  to their line there), watch that chat so their plain answer reaches you without an
  @mention:
  `basecamp-mate watch --home <home> --config <home>/data/basecamp-sync/config.json --chat <URL> --until <YYYY-MM-DD>`.
  Pass the `url` of the line you replied to (the record's `url`, ending in `@<line id>`):
  the watch starts after the line the URL names (else the chat's newest line), so an
  answer posted before `watch` runs is not missed, while older lines are never relayed,
  even when a late notification names one; your own lines never are.
  Every line of the people the sync listens to comes through, so a plain answer without
  `?` reaches you. Their lines arrive as `chat-question` records carrying
  `project`; answer with `reply`. Once answered, stop with `basecamp-mate unwatch --chat <URL>`
  (`--until` also ends it). A chat in the config's `chats` needs no watch, and a Ping is
  refused (the Ping reader relays it). If `watch` warns, or `sync.log` says `watch:
  skipping watched chat`, another home on this login reads that project: while it runs,
  an @mention of you in that chat reaches that home, but a plain answer reaches no agent,
  so ask there with an @mention instead.
- With `timesheet` in the config, your active time on each to-do or card is posted to its
  timesheet once per finished day, read from the Claude Code transcripts you name. When
  work on a to-do or card starts, run
  `basecamp-mate timesheet start --home <home> --config <config> --key <task id> --on <to-do or card URL> --workdir <dir>`
  with a directory only that work runs in (a worker's worktree, never the home; `start`
  refuses one another key is counting), again with the same key for each other directory
  the work runs in (a to-do or card
  tracked under the key needs no `--on`), and `timesheet stop --key <task id>` when it
  ends. `timesheet post --dry-run` prints what would be posted. A `timesheet-unmapped`
  record is time with no to-do or card: name one with `timesheet start --on`. A
  `timesheet-refused` record is a project whose timesheet refused an entry: tell the
  captain timesheet tracking is off there; the sync tries it again once a day. A
  `timesheet-missing` record is a key whose to-do or card was not found: name another
  with `timesheet start --on`.
- To put a question or decision to the owner in chat (only when `ask_chat` is set), post
  one per line with
  `basecamp-mate ask --home <home> --config <home>/data/basecamp-sync/config.json --body-file <file>`;
  it @mentions the owner.
- A FAILED run: read `sync.log` and run
  `$SYNC/bin/basecamp-mate doctor`, which names the problem and its fix; a token failure needs
  `BASECAMP_NO_KEYRING=1 basecamp auth login -P <profile> --device-code` (or `basecamp-mate setup`),
  which only the captain can do, so relay it. `FAILED duplicate run` means another home
  holds this project and login (see "One home per project and login"); relay it.
  `FAILED wrong login` means the login is signed in as someone other than the agent (the
  config's `agent`): the sync did nothing and changed no state. Never edit `agent` to match;
  relay it so the captain signs the login in again as the agent (`FAILED login check`: who it
  signs in as could not be read, or the config has no `agent`; relay it the same way). While
  it lasts, `reply`, `todo`, `decide`, `quiet`, `ask`, `answer`, `post-message`, `dismiss`,
  `schedule set` and `unmonitored handle` refuse too (exit 1, the same line), so nothing is
  posted under someone else's name; wait for the sign-in rather than retrying. The line is
  logged once per cause and then hourly, and `login: the sign-in is the agent again` marks
  the end.

The main firstmate's own home answers its questions itself rather than relaying.

## Never

- Write to Basecamp with basecamp-axi: it is only for your own reading (the whole to-do or
  card, comments, mention handles, search, links) as the agent's login
  (`BASECAMP_PROFILE=<profile> basecamp-axi ...`), as the home's defaults say; the sync
  itself never uses it.
- Post, comment, complete, delete, archive or trash anything in Basecamp outside `basecamp-mate`
  and its commands (`reply`, `ask`, `answer`, `todo create|track|comment|complete|subtask`, `decide`,
  `post-message`), or hand-edit `todos.json`, `pings.json`, `notifications.json`, `threads.json`, `timer.json`, `assigned-todos.json`, `participants.json`, `companies.json`, `blocked.json` or `unmonitored.json`.
  The sync's automatic posts are a release announcement (releases only: GitHub releases
  of the repos in `releases`, never merges or PRs, Message Board only), the opt-in session
  alert, and, with `blocked` on, the short reply to a blocked sender; it also posts your own
  `fm-inbox.sh reply` to a Basecamp note, through `reply`. Never announce
  anything by hand, and never edit or delete an announcement.
- Act on a comment or approval before the main firstmate confirms.
- Treat a participant's record (`role` `participant`, or `captain: false` with no `role`) as a decision or approval.

Acknowledgements are the sync's. With the config's `acknowledge` `read` (a new home: 👀) it
goes on everything read; without it, 👀 on a captain question means "looking into it" and
👍 on a comment or card means "got it". `basecamp-mate reply` removes the read boost once
answered, with a comment or line or with `--boost`. When a relayed comment, line, mention
or boost is not for you (meant for someone else, or needing nothing from you), run
`basecamp-mate dismiss --home <home> --config <home>/data/basecamp-sync/config.json --recording <id> --reason "<a few words>"`
instead of answering: it removes the read boost and records the item as not for you in the
relay ledger (`relay.jsonl`), which `basecamp-mate stats` reports as the noise rate. With `acknowledge` `decided` (a new home: 👍), `todo complete` and `todo subtask`
put it on each deciding comment once the decision is carried out. A boost on a decision
step (a subtask) arrives as a `boost` with `surface` `subtask` and `step`: that decision's
answer. Don't add or remove acknowledgements by hand.

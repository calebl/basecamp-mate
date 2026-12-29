# Ask-only mode

Ask-only mode is for a team that follows many cards and to-dos where agents comment, and is
overwhelmed by the notifications. A person who opts in is sent what asks them something, and
not the agent's other comments, steps and to-dos.

## How a person opts in

One Basecamp document, titled for your agents (for example "<agent names>: asks only"), in a project
every team member is on.
Following it opts a person in; unfollowing it opts them out. Nobody edits a config, and the
sync reads the document's followers on each run, leaving out the agent logins, as the list.

The config names the document (its id) and any other agent logins to leave out of the list:

```json
"ask_only": {"document": 1234567890, "agents": [53286738]}
```

The acting agent is always left out. Without `ask_only`, nothing in this page happens.

## What it does

Just before the agent posts a comment, a step or a decision on a **card or to-do** through
basecamp-mate's commands (`reply` to a comment on a card or to-do, a tracked to-do or a followed thread,
`todo comment`, `decide`), basecamp-mate
removes each opted-in person who follows that card or to-do from its followers
(`PUT /recordings/<id>/subscription.json` with `unsubscriptions`). Basecamp then sends the post
to the followers left. Chat lines, Pings, Message Board messages and the to-dos that mirror
Infinitary cards are not touched.

It keeps a person as a follower when:

- the post @mentions them, or assigns them (`decide` keeps the person it asks);
- the card or to-do is assigned to them;
- they commented on it within the last 24 hours, counted from their comment's own
  `created_at`, so a conversation they joined still reaches them.

A step or to-do assigned to a removed person still notifies them, because Basecamp tells an
assignee directly, whether or not they follow the card. An @mention notifies them too.

What it costs a person who opts in: they no longer see the agent's comments on cards they
follow, unless they join the conversation (comment there) or are asked. They can open the
card any time; the comment is there.

It never holds up the post. When the document or the card's followers cannot be read, or the
removal fails, nobody is removed, the failure is logged in `sync.log` and the post goes out as
it would without ask-only mode.

## For an agent that posts with the `basecamp` CLI itself

The default agent prompts have the agent post only through basecamp-mate's commands. An agent
whose own rules post with the `basecamp` CLI directly can still be quieted: before a comment or a
step it makes that way, it runs

```sh
basecamp-mate quiet --home <home> --config <config> --on <card or to-do id or URL> \
  [--body-file <the post's text, or - for standard input>] [--keep <person id>]...
```

`--body-file` is the text of the post, for its @mentions; `--keep` names each person the post
assigns (repeat it). `--dry-run` prints what would be removed. The command exits 0 whether or
not it removed anyone, and exits 1 only when the login is not the agent's or `--on` holds no id,
so a post is never held for it. Run it before the post, never after: Basecamp decides who to
notify when the post is made. An id that is not a card or to-do removes no one.

## The document

Create the document once, in the project every team member is on, without notifying anyone,
and link it once in that project's chat without @mentions. Say what following it does:

> Follow this document and the agents stop sending you their comments, steps and to-dos on
> cards and to-dos you follow. You still get what asks you something: a step or to-do assigned to
> you, an @mention, and anything on a card where you commented in the last 24 hours. Unfollow it
> to go back to everything.

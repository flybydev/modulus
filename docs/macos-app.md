# Ideas: a macOS app for Modulus

Status: notes from 2026-12-29. Nothing here is planned, built or tested. This isn't part of the user manual.

## In short

The flows, agents and tools stay as they are. The app is another screen on a running session, as `modulus attach` is, and
talks to it over the session's local socket.

```
macOS app <-> local socket <-> Modulus session (no terminal) -> the same flows, agents and tools
```

1. The app starts a session with `modulus start`, which runs the coding agent in the background without a terminal.
2. It attaches to the session's socket and gets a snapshot, then live updates: what the agents do, questions, results.
3. It sends messages, answers and stops back.
4. The terminal and the app can be open on the same session at once.

[The session protocol](protocol.md#attaching) is the spec for this. It has a version, and a client skips types it doesn't know.

## Ways to connect

| Way | What to expect |
| --- | --- |
| The socket | Best for a real app: one connection both ways, with what `modulus attach` can do |
| The commands (`modulus events`, `answer`, `send`) | Good for a prototype: `events` prints JSON lines already |
| A new trigger node, like `terminal.chat` or `web.chat` | Looks natural, but tasks, kept questions, wake-ups and coordination live in the terminal chat: they'd be rebuilt or lost |

## What's in the way

- **The transcript is made for terminals.** Its lines are formatted text. Native diffs and tool cards have to be built from the
  structured events, and those may not hold everything a card needs.
- **History.** The snapshot is the session as it is now. A client that attaches later doesn't get what it missed.
- **`modulus start` starts the coding agent only,** not the default chat that can hand work to a coordinator.
- **Python.** The app has to bundle Modulus or find the installed one.

## What would help in Modulus

Session logic is part of the terminal chat, also when no terminal is open. As a session engine of its own, with the terminal
as one client, it would serve any interface: a macOS app, a phone, or an editor. A first app doesn't need this.

## A first version

A menu bar app:

- the live sessions, and what each is doing
- a macOS notification when one needs an answer
- the question, with Approve and Deny

It's useful by itself, and shows whether a full app is worth it.

## Or use someone else's app: ACP

The [Agent Client Protocol](https://agentclientprotocol.com) is a standard way for an app to drive a coding agent: send a
prompt, stream the work back, ask for approvals. Modulus doesn't speak it. With a command such as `modulus acp`, apps that do
could run Modulus, T3 Code's desktop and phone apps among them, without an interface of our own.

- **What fits.** Prompts, progress, approvals, cancelling and resuming. Routing, tests and reviews run as they do now.
- **What doesn't.** Coordinator jobs, workers, merge queues and wake-ups are more than one chat thread, so the coding agent
  comes first. The session protocol stays for the rest.
- **Approvals.** An app can approve by itself: T3 Code does in its Auto and Full access modes. Questions marked `person_only`
  would have to be refused there, or asked another way.
- **Versions.** Version 2 of the protocol is a preview, so version 1 comes first.
- **The other way round,** Modulus driving other agents over ACP, is less attractive: they run their own tools by their own
  rules, outside Modulus's permissions and budgets.

It may be the cheaper way to find out whether a graphical interface is worth it, before building one.

## Approving from a phone

- **Connection.** Sessions only take connections from their own machine, so a small server on the computer has to pass
  questions and answers on. Over Tailscale, nothing has to be open to the internet.
- **Notifications.** iOS suspends apps in the background, so a closed app can only be woken through Apple's push service. A web
  app on the home screen can get these too, and needs no developer account.
- **Without an app.** A terminal such as Rex already knows when a session is blocked. A script it runs then could send a push
  through a service such as ntfy or Pushover, and the answer is given in the terminal's own phone app.
- **Safety.** An answer from a client counts as the person's own, also for the questions marked `person_only`. Those should take
  more than a tap, such as Face ID. Being on the same private network shouldn't be enough to answer. A push should say only
  that something waits, because a question can hold commands and paths.
- **The computer has to be awake.** Asleep, its agents are stopped too.

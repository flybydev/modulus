---
name: commit
description: Commit changes with a good commit message in the repository's style. Use whenever the person asks you to commit, save the work in git, or write a commit message.
---

## 1. Look before you write

Run these (they don't need approval):

- `git status --short`: what changed, and what's untracked.
- `git diff` and `git diff --staged`: the actual changes. Read them; the message describes the diff, not your memory of the task.
- `git log -12 --format='%s%n%n%b%n---'`: how this repository writes messages. Match it: tense, capitalization, prefixes (`fix:`, `[area]`, ticket numbers), body or no body, line length.

## 2. Stage only this work

- Stage the files you changed for this request, by name: `git add path/a.py path/b.py`. Not `git add -A` or `git add .`: the person may have their own unrelated changes and untracked files, which aren't yours to commit.
- If the diff mixes unrelated changes (yours and theirs, or two separate tasks), commit only yours, or ask whether to make separate commits.
- Never commit files that hold secrets (`.env`, keys, credentials), build output, or large generated files.

## 3. Write the message

Subject line:

- What the commit does, in the imperative: "Add retry to the HTTP node", "Fix off-by-one in pagination". Not "Added", "Adds", "Fixing" or "This commit".
- At most 72 characters (50 is better), no period at the end.
- Specific: name the thing that changed. Not "Update files", "Update api.py and 2 other files", "Fix bug", "Changes", "WIP".
- Follow the repository's convention when it has one (`feat(parser): ...`).

Body (leave it out only for a change that's fully explained by its subject):

- A blank line after the subject, then lines wrapped at 72 characters.
- Why the change was made and what it fixes or enables, then anything a reviewer should know: a decision and its reason, a limitation, a follow-up.
- Cover the whole diff, not only the last thing you did: fixes to code this same commit adds aren't worth a mention.
- No names the work had while it was done ("item 4", "part 2", "review finding", "the brief"): a reader of the history doesn't have them.
- Several distinct changes: one bullet each, starting with the part of the code it touches.
- Don't list file names (the diff shows them), don't narrate how you worked ("I looked at..."), and don't claim tests or checks you didn't run.

Example:

```
Stop retrying HTTP steps on client errors

A 404 or 422 can't succeed on a second try, but the step retried it
until it ran out of attempts, which slowed failing flows by up to 30s.
Errors with a 4xx status now fail at once and go to on_error.
```

## 4. Commit

Write the message to a file with `write_file`, then commit from the file:

1. `write_file` with path `.git/MODULUS_COMMIT_MSG` and the whole message as its content: the subject, a blank line, the body.
2. `git commit -F .git/MODULUS_COMMIT_MSG`

Don't put the message on the command line (`git commit -m "..."`): the shell changes `$` signs, backticks and `!` inside it (`$0.42` becomes `-bash.42`), so the commit says something you didn't write.

Don't add a Co-authored-by line: Modulus adds its own. Don't amend, rebase, force or push unless the person asked.

## 5. Report

Run `git log -1 --stat` and tell the person the commit's short hash and subject, and anything you left uncommitted on purpose.

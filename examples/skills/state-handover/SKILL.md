---
name: state-handover
description: Keep a project's current state in plain Markdown files that any agent client can read, so work can move between Antigravity, Claude Code, Codex or a human without retelling the history. Use at the start of substantial project work, after an important decision, at the end of a phase, and when handing over. Not for casual chat or one-off questions.
---

English | [简体中文](SKILL_ZH.md)

# State handover

Client sessions end, get compacted, or happen in a different tool tomorrow. The project's memory lives in a small set of files instead, outside every client. Any agent that can read Markdown can pick the work up.

## Layout

Put a knowledge root wherever suits you (a notes vault, a docs folder, a private repository) and name it in your rules file so every client finds the same place.

```text
<knowledge-root>/
  Projects/
    Index.md                      routing table: slug, one-line title, path. No progress notes.
    <slug>/
      State.md                    the current state; the only file that says "where we are"
      Notes.md                    lessons and long-lived facts, by topic, each entry dated
      Decisions/
        YYYY-MM-DD-<topic>.md     one decision per file
      Archive/
        State-until-YYYY-MM-DD.md text moved out of State.md, unedited
```

## State.md

Keep it under 8 KB, so a fresh session can read it in full every time.

```markdown
---
type: project-state
title: <short static title>
status: active        # active | dormant | archived
workspace: <repo or folder this project works in>
updated: YYYY-MM-DD
---

## Goal
## Verified state      (each item says when and how it was checked)
## Boundaries          (what the user has ruled in or out)
## Open questions / to verify
## Next step           (one concrete action)
## Pointers            (current decisions, notes, sources, deliverables)
```

Rules:

- One current truth. When new content replaces a paragraph, move the old paragraph to `Archive/` in the same edit, unchanged, in a file named with the cut-off date. Do not leave superseded text in State.md with "old:" in front of it.
- When something stays true beyond the current phase (a technical finding, a lesson, a standing user preference), add it to `Notes.md` under a topic heading with its date, and link to it from State.md.
- Keep evidence apart from claims. Mark each item as verified (with date and method), reported by someone else, inferred (with the basis), or still to confirm.
- Do not copy whole files into each other. State points to decisions and sources; it does not restate them.

## Decisions

One file per decision that will constrain later work:

```markdown
# <decision in one line>
Date: YYYY-MM-DD
Context: what forced the choice
Options considered: short list
Decision: what was chosen
Why: the reasons, with links to evidence
Supersedes: <older decision file>, if any
Superseded by: <newer decision file>, added later if it is replaced
```

When a decision is replaced, keep the old file and its reasoning, add "Superseded by", and point State.md at the new one. Two decisions on the same question should never both look current.

## Starting work

1. Find the project through a direct link in the workspace's rules file, or through `Projects/Index.md`. Read `State.md`, then only the linked files the current task needs.
2. Compare the `updated` date and the dates on verified items with today and with the request.
3. Re-check machine state before acting on it. Paths, running processes, branches and commits, service status, installed versions and scheduled tasks all change without the notes knowing. A note that says "service X runs on host Y" is a lead to check, not a fact to act on.
4. When notes, the request and fresh evidence disagree, say which is which. Mark unconfirmed items as "to verify" rather than overwriting a verified fact with an old note.

## Updating

Update when a decision is made, a phase ends, work is handed over, or the user asks for something to be remembered. Do not update after every turn, and do not write a file when nothing new was learned.

Before editing, re-read the current file. Another session or another machine may have changed it; merge instead of overwriting. Change only what changed and leave the rest as it was.

## Handing over

Write the handover into State.md itself: what is done, what is open, one next step that someone can start on without asking, the sources needed, and which machine state the next person must re-check. Do not write a second, longer summary somewhere else.

## Limits

These files hold what was true when someone wrote it down. They do not replace looking at the system, and they are not a secret store: keep credentials, tokens and personal data out of them, especially if the knowledge root syncs anywhere.

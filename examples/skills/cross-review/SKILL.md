---
name: cross-review
description: Have a model from a different vendor review work before it is accepted. Use for code changes, configuration changes, reports with numbers, and anything where the author's own self-check is not enough. One agent builds, a second agent from another vendor verifies against the actual files, and an optional third arbitrates disputes. Reviews run headless through bridge/agent_cli_bridge.py --review.
---

English | [简体中文](SKILL_ZH.md)

# Cross-review

Models from the same vendor tend to share blind spots, and an author grading its own work tends to accept its own summary of what it did. This skill sets up a review by a different model that looks at the files, runs the checks, and reports findings the author has to answer.

## Roles

- Builder: does the work and a first self-test, then writes the review brief.
- Verifier: a model from a different vendor than the Builder. Reads the changed files and the brief, runs tests, recomputes numbers, and reports findings. It does not edit anything.
- Arbiter (optional): a third model, used when Builder and Verifier disagree on a finding, or when the change is costly to get wrong. It rules on the disputed findings only.

Pick the Verifier by what the Builder is running on. A session inside Claude Code calls `agy` or `codex`; a session inside Antigravity calls `claude` or `codex`; a session inside Codex calls `claude` or `agy`.

## Steps

1. Builder writes the brief to a file, for example `review/brief.md`. Use the template below. Keep secrets, tokens and private paths out of it; the reviewer's provider receives the whole text.
2. Check what the review mode will actually enforce on the chosen CLI:

   ```powershell
   python bridge/agent_cli_bridge.py --cli claude --review --dry-run
   ```

   The JSON output has a `confinement` field. `engine` means the CLI itself restricts tools (Claude Code: `--tools Read,Grep,Glob --strict-mcp-config --no-chrome`; Codex: `sandbox_mode="read-only"`). `prompt-only` means only an instruction at the top of the prompt asks the model not to write (Antigravity `agy`). For `prompt-only`, run the review on a clean working tree and check `git status` afterwards.
3. Run the review. The prompt goes over UTF-8 stdin, so the brief can be any length and contain any characters:

   ```powershell
   python bridge/agent_cli_bridge.py --cli claude --review --cwd . --prompt-file review/brief.md --out-file review/claude.md --timeout 1200
   python bridge/agent_cli_bridge.py --cli agy --review --cwd . --prompt-file review/brief.md --out-file review/agy.md --timeout 1800
   python bridge/agent_cli_bridge.py --cli codex --review --cwd . --prompt-file review/brief.md --out-file review/codex.md --timeout 1200
   ```

   `--role reviewer` instead of `--cli` uses whatever the host manifest maps to that role. `--fallback-cli <cli>` tries a second CLI if the first fails; in review mode that is allowed, outside review mode the bridge ignores it unless `--allow-write-fallback` is given. Exit code 124 means the timeout killed the CLI's process tree.
4. Builder answers every finding in the review file: fixed (with the commit or diff), or disputed (with evidence: test output, a file and line, a spec reference). "Looks fine to me" is not evidence.
5. Re-run the Verifier on the fixes. Repeat until no blocking finding is open.
6. If a dispute remains, give the Arbiter the brief, the review, and the Builder's answers, and ask for a ruling per disputed finding.
7. Record the outcome where the project keeps its state: which models took part, what they found, what was fixed, what is still disputed.

## Brief template

```markdown
# Review request

## Context
What the change is for, in two or three sentences.

## Files
- path/to/file_a.py (new)
- path/to/file_b.py (lines 40-120 changed)

## Check
- Does X hold for input Y? Run `<test command>` and report the result.
- Recompute the totals in table Z from the source data.
- Anything that could delete, overwrite or leak data.

## Out of scope
What not to spend time on.

## Reply format
One finding per item: severity (blocking / should-fix / note), file and line,
what is wrong, evidence (command output or quoted code), suggested fix.
End with a one-line verdict: accept, accept after fixes, or reject.
```

## Rules for the Verifier prompt

- Verify against files and command output, never against the Builder's description of them.
- Report what was checked and how, so a missing check is visible.
- Say "not verified" when a check could not be run, instead of guessing.
- Do not propose rewrites outside the findings; style preferences are notes, not blockers.

## Limits

Review mode is a working agreement between tools, not a security boundary. On `agy` it is a prompt instruction only, and even on engine-confined CLIs the reviewer can read everything the working directory exposes. Do not point a reviewer at a directory that contains credentials.

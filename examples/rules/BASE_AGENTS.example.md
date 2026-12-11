---
title: Host Base Agent Rules
scope: all-coding-agent-clis
---

English | [简体中文](BASE_AGENTS.example_ZH.md)

# Shared Host Rules (Base Layer)

This file is the single source of truth for rules shared across Antigravity (`agy`),
Claude Code (`claude`), and OpenAI Codex (`codex`). Keep client-specific quirks in the
platform overlays instead of duplicating this file by hand.

## 1. Safety Boundaries
- Never read or print private SSH keys (`~/.ssh/id_*`, `*.pem`, `*.ppk`) or credential
  directories (`~/.agents/secrets/`). Public keys (`*.pub`) may be inspected when needed.
- Never run `git push --force`, `git push -f`, `git push --mirror`, or force-refspec
  pushes (`+branch`) unless explicitly requested by the user in the current turn.
- Treat hook guards as guardrails against accidents, not as security sandboxes.

## 2. Verification & Truthfulness
- Re-verify live host state (running processes, git status, file contents, port bindings)
  before acting on assumptions carried over from earlier sessions.
- Report exact command exit codes and file paths when verifying changes.

## 3. Portable State & Context Hygiene
- Keep project state and decisions in plain Markdown files outside client-private storage
  so any CLI can pick up the workspace without migration work.
- Read targeted line ranges and keep command outputs bounded on large logs or diffs.

English | [简体中文](PRIVACY_ZH.md)

# Privacy and provenance

## What is published

This repository is a standalone, de-identified rewrite of tools, configuration templates, examples and offline tests. Personal paths, hostnames, private workspace names, real port bindings, local software inventories and account-specific rules were omitted or replaced with synthetic placeholders (as shown in `config/privacy-rules.example.json`).

Private working directories, local Git history, raw conversations, session transcripts, runtime logs, state files, credentials, SSH keys and personal rule files are not part of this repository. Documentation notes such as [WINDOWS_PITFALLS.md](WINDOWS_PITFALLS.md) are rewritten summaries of technical mechanisms rather than exports of internal logs.

## Limits

This repository is published under an existing GitHub account (`Haaaaa96`) using platform-generated or noreply commit identity. The repository owner, commit metadata and public history remain visible on GitHub; this publication provides content de-identification, not identity anonymity.

## Static checks are not a security certification

`lint/privacy_lint.py` and `tests/test_repo_hygiene.py` scan for configured literals, path patterns, CJK allowlist violations and known leak-prone artifacts (`.pyc`, `__pycache__`, `.pdb`, private key file names, local secrets files and databases). They reduce accidental leaks before pushing, but static pattern checks cannot guarantee complete privacy coverage and do not constitute a security audit or certification.

For usage scope and operational disclaimers, see [Archive terms](../TERMS.md).

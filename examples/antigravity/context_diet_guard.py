#!/usr/bin/env python3
"""Experimental Antigravity PreTurn / transcript context-diet sentinel hook.

Status: EXPERIMENTAL
Tested with: Antigravity (agy) 1.5.x transcript JSONL schema (`CHECKPOINT` and
`PLANNER_RESPONSE` event objects). Transcript event schemas may change across client
versions; this hook fails open (`{}`) on any schema mismatch or IO error.

Configuration:
  AGENT_CONTEXT_DIET_TOKENS  Token threshold since last checkpoint before injecting
                             a one-shot context-hygiene reminder (default: 180000).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

DEFAULT_DIET_THRESHOLD_TOKENS = 180_000


def expand_path(raw: str) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(raw.strip())))


def get_threshold_tokens() -> int:
    raw = os.environ.get("AGENT_CONTEXT_DIET_TOKENS", "").strip()
    if not raw:
        return DEFAULT_DIET_THRESHOLD_TOKENS
    try:
        val = int(raw)
        return val if val > 0 else DEFAULT_DIET_THRESHOLD_TOKENS
    except ValueError:
        return DEFAULT_DIET_THRESHOLD_TOKENS


def analyze_transcript(transcript_path: Path) -> tuple[int, int]:
    """Return (checkpoint_count, latest_total_tokens_since_last_checkpoint)."""
    if not transcript_path.is_file():
        return 0, 0

    cp_count = 0
    latest_tokens = 0

    with transcript_path.open("r", encoding="utf-8", errors="ignore") as fp:
        for line in fp:
            stripped = line.strip()
            if not stripped or not stripped.startswith("{"):
                continue
            try:
                obj = json.loads(stripped)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue

            event_type = obj.get("type")
            if event_type == "CHECKPOINT":
                cp_count += 1
                latest_tokens = 0
                continue
            if event_type == "PLANNER_RESPONSE":
                try:
                    in_tok = int(obj.get("input_tokens") or 0)
                    cache_tok = int(obj.get("cache_read_tokens") or 0)
                except (TypeError, ValueError):
                    continue
                total = in_tok + cache_tok
                if total > 0:
                    latest_tokens = total

    return cp_count, latest_tokens


def evaluate_hook_payload(payload: dict, *, threshold_tokens: int | None = None) -> dict:
    # Only evaluate at the start of a new user turn (invocationNum == 0)
    if int(payload.get("invocationNum") or 0) != 0:
        return {}

    t_raw = str(payload.get("transcriptPath") or "").strip()
    art_raw = str(payload.get("artifactDirectoryPath") or "").strip()
    if not t_raw or not art_raw:
        return {}

    transcript_path = expand_path(t_raw)
    artifact_dir = expand_path(art_raw)
    cp_count, latest_tokens = analyze_transcript(transcript_path)

    threshold = threshold_tokens if threshold_tokens is not None else get_threshold_tokens()
    if latest_tokens < threshold:
        return {}

    marker_dir = artifact_dir / "scratch"
    marker_dir.mkdir(parents=True, exist_ok=True)
    marker_file = marker_dir / f".context_diet_cp_{cp_count}"
    if marker_file.exists():
        return {}

    marker_file.write_text(f"triggered_at_tokens={latest_tokens}\n", encoding="utf-8")

    msg = (
        f"[Context-Diet Reminder: ~{latest_tokens // 1000}k tokens since checkpoint {cp_count}; "
        f"threshold {threshold // 1000}k] "
        "Keep main-thread context lean: "
        "(1) offload broad file searches, doc fetches, and long log scans (>150 lines) to subagents; "
        "(2) read bounded line ranges and cap shell output; "
        "(3) crop GUI screenshots to the target region."
    )
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": msg,
                    "metadata": {"source": "context-diet-sentinel"},
                }
            }
        ]
    }


def main() -> int:
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="ignore")
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    try:
        payload = json.loads(sys.stdin.read() or "{}")
        if not isinstance(payload, dict):
            print("{}")
            return 0
        out = evaluate_hook_payload(payload)
        print(json.dumps(out, ensure_ascii=True))
    except Exception:
        # Fail-open so normal conversation never breaks
        print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

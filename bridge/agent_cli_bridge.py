#!/usr/bin/env python3
"""Unified headless CLI bridge for Antigravity (`agy`), Claude Code (`claude`), and Codex (`codex`).

Standard library only (Python 3.11+). Reads host-manifest.json and invokes any of the
three coding-agent CLIs non-interactively with:
  - File-backed UTF-8 stdin delivery for all three CLIs (avoiding Windows 32,767-char
    CreateProcess limits and quoting/flag-prefix hazards):
      * Antigravity (`agy`): `--input-format stream-json --output-format stream-json` NDJSON
      * Claude Code (`claude`): `-p` plain UTF-8 stdin
      * Codex (`codex`): `exec ... -` plain UTF-8 stdin
  - Review mode (`--review`, alias `--read-only`): unconditionally prepends a sentinel-
    guarded read-only system prompt and reports honest confinement semantics
    (`engine` for Claude/Codex vs `prompt-only` for Antigravity)
  - Atomic last-good manifest caching (skipped on `--dry-run`)
  - Stale-lock recovery with PID + process creation time verification (and max-age cap)
  - Whole-process-tree timeout termination preserving exit code 124
  - Side-effect-safe fallback boundaries and generic `--on-fail-cmd` hook
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CLI_ALIASES: dict[str, str] = {
    "agy": "antigravity",
    "antigravity": "antigravity",
    "claude": "claude",
    "codex": "codex",
}

DEFAULT_SUPPORTED_EFFORTS: dict[str, tuple[str, ...]] = {
    "antigravity": ("low", "medium", "high"),
    "claude": ("low", "medium", "high", "max"),
    "codex": ("low", "medium", "high", "xhigh"),
}

REVIEW_GUARD_SENTINEL = "[AGENT-HOST-TOOLS:REVIEW-MODE-GUARD:v1]"
REVIEW_GUARD_BLOCK = (
    f"{REVIEW_GUARD_SENTINEL}\n"
    "SYSTEM CONSTRAINT (READ-ONLY REVIEW MODE): You are running in review-only mode. "
    "Do NOT modify, create, or delete files, configs, scheduled tasks, or git state, "
    "and do NOT send external network messages or webhooks. "
    "Inspect only and return your findings in your response.\n"
    "--- BEGIN USER PROMPT ---\n"
)

AGY_PRINT_TIMEOUT_HEADROOM_SEC = 15


def expand_path(raw: str | os.PathLike[str]) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(str(raw))))


def resolve_manifest_path(cli_arg: str | None = None) -> Path:
    if cli_arg:
        return expand_path(cli_arg)
    env_val = os.environ.get("AGENT_HOST_MANIFEST", "").strip()
    if env_val:
        return expand_path(env_val)
    return expand_path("~/.agents/host-manifest.json")


def resolve_state_dir(cli_arg: str | None = None) -> Path:
    if cli_arg:
        return expand_path(cli_arg)
    env_val = os.environ.get("AGENT_HOST_STATE_DIR", "").strip()
    if env_val:
        return expand_path(env_val)
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        return Path(local_app_data) / "agent-host-tools" / "bridge"
    return expand_path("~/.agent-host-tools/bridge")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = f".{target.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    tmp_path = target.with_name(tmp_name)
    try:
        tmp_path.write_bytes(data)
        os.replace(tmp_path, target)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def load_manifest_resilient(
    manifest_path: Path,
    state_dir: Path,
    *,
    write_cache: bool = True,
) -> dict:
    cache_path = state_dir / "last-good-manifest.json"
    try:
        raw_bytes = manifest_path.read_bytes()
        data = json.loads(raw_bytes.decode("utf-8-sig"))
        if not isinstance(data, dict) or data.get("schema_version") != 1 or not isinstance(data.get("cli_profiles"), dict):
            raise ValueError("Invalid manifest schema (expected schema_version == 1 and cli_profiles dict)")
        if write_cache:
            try:
                new_hash = _sha256_bytes(raw_bytes)
                existing_hash = _sha256_bytes(cache_path.read_bytes()) if cache_path.is_file() else ""
                if new_hash != existing_hash:
                    _atomic_write_bytes(cache_path, raw_bytes)
            except OSError as cache_exc:
                print(f"WARN: Could not update manifest cache {cache_path}: {cache_exc}", file=sys.stderr)
        return data
    except Exception as exc:
        if cache_path.is_file():
            print(
                f"WARN: Failed reading {manifest_path} ({exc}); falling back to cached {cache_path}",
                file=sys.stderr,
            )
            cached = json.loads(cache_path.read_text(encoding="utf-8-sig"))
            if isinstance(cached, dict) and cached.get("schema_version") == 1 and isinstance(cached.get("cli_profiles"), dict):
                return cached
        raise


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]


def get_process_liveness_and_start_time(pid: int) -> tuple[bool, int | None]:
    """Return (is_alive, start_time_ticks_or_none) for a given PID.

    On Windows, uses Win32 OpenProcess + GetExitCodeProcess + GetProcessTimes
    to detect both dead processes and PID reuse without spawning subprocesses.
    """
    if pid <= 0:
        return False, None

    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_INVALID_PARAMETER = 87
        ERROR_ACCESS_DENIED = 5

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        kernel32.GetExitCodeProcess.restype = ctypes.c_int
        kernel32.GetProcessTimes.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
        ]
        kernel32.GetProcessTimes.restype = ctypes.c_int

        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
        if not handle:
            err = ctypes.get_last_error()
            if err == ERROR_INVALID_PARAMETER:
                return False, None
            if err == ERROR_ACCESS_DENIED:
                return True, None
            # Unknown open failure: conservatively check if process exists via OpenProcess failure
            return False, None
        try:
            exit_code = ctypes.c_uint32(0)
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                if exit_code.value != STILL_ACTIVE:
                    return False, None
            creation = _FILETIME()
            exit_ft = _FILETIME()
            kernel_ft = _FILETIME()
            user_ft = _FILETIME()
            if kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_ft),
                ctypes.byref(kernel_ft),
                ctypes.byref(user_ft),
            ):
                ticks = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
                return True, ticks
            return True, None
        finally:
            kernel32.CloseHandle(handle)

    # POSIX fallback
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False, None
    except PermissionError:
        return True, None
    except OSError:
        return False, None

    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            raw = stat_path.read_text(encoding="utf-8", errors="ignore")
            rparen = raw.rfind(")")
            if rparen != -1:
                fields = raw[rparen + 2 :].split()
                if len(fields) >= 20:
                    return True, int(fields[19])
        except (OSError, ValueError):
            pass
    return True, None


def _is_lock_content_stale(raw_txt: str, stat_age: float, max_age_sec: int) -> bool:
    owner_pid = -1
    recorded_start: int | None = None
    created_epoch: float | None = None

    if raw_txt.startswith("{"):
        try:
            info = json.loads(raw_txt)
            if isinstance(info, dict):
                if isinstance(info.get("pid"), int):
                    owner_pid = info["pid"]
                if isinstance(info.get("proc_start_time"), int):
                    recorded_start = info["proc_start_time"]
                if isinstance(info.get("created_epoch"), (int, float)):
                    created_epoch = float(info["created_epoch"])
        except ValueError:
            pass

    age = max(0.0, time.time() - created_epoch) if created_epoch is not None else stat_age

    if owner_pid > 0:
        alive, live_start = get_process_liveness_and_start_time(owner_pid)
        if not alive:
            return True
        if recorded_start is not None and live_start is not None:
            return live_start != recorded_start
        return age > max_age_sec
    return age > max_age_sec


def acquire_lock_with_stale_recovery(lock_path: Path, max_age_sec: int) -> str | None:
    """Acquire an exclusive lock file, recovering stale locks without clobbering fresh peer locks.

    Uses a short-lived `.recover` mutex plus content re-verification before unlinking a stale
    lock so concurrent waiters cannot unlink another peer's newly created lock.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    recover_path = lock_path.with_name(lock_path.name + ".recover")
    token = secrets.token_hex(12)
    my_pid = os.getpid()
    _, my_start_time = get_process_liveness_and_start_time(my_pid)

    for _ in range(4):
        payload = {
            "pid": my_pid,
            "created_epoch": time.time(),
            "proc_start_time": my_start_time,
            "token": token,
        }
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, (json.dumps(payload, ensure_ascii=True) + "\n").encode("utf-8"))
            finally:
                os.close(fd)
            return token
        except FileExistsError:
            try:
                raw_txt = lock_path.read_text(encoding="utf-8", errors="ignore").strip()
                stat_age = max(0.0, time.time() - lock_path.stat().st_mtime)
                stale = _is_lock_content_stale(raw_txt, stat_age, max_age_sec)
            except FileNotFoundError:
                continue
            except OSError:
                return None

            if not stale:
                return None

            # Serialize stale-lock cleanup with a short-lived recovery mutex
            try:
                rfd = os.open(str(recover_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    os.write(rfd, f"{my_pid}\n".encode("utf-8"))
                finally:
                    os.close(rfd)
            except FileExistsError:
                try:
                    if time.time() - recover_path.stat().st_mtime > 10.0:
                        recover_path.unlink(missing_ok=True)
                except OSError:
                    pass
                time.sleep(0.02)
                continue

            try:
                # Re-read under recovery mutex to guarantee we never unlink a peer's fresh lock
                current_txt = lock_path.read_text(encoding="utf-8", errors="ignore").strip()
                if current_txt == raw_txt:
                    lock_path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                return None
            finally:
                try:
                    recover_path.unlink(missing_ok=True)
                except OSError:
                    pass
    return None


def release_lock(lock_path: Path, token: str) -> None:
    if not lock_path.exists():
        return
    try:
        info = json.loads(lock_path.read_text(encoding="utf-8", errors="ignore"))
        if isinstance(info, dict) and info.get("token") == token and info.get("pid") == os.getpid():
            lock_path.unlink()
    except Exception:
        pass


def resolve_executable(platform_key: str, profile: dict, *, dry_run: bool = False) -> list[str]:
    raw_exe = profile.get("executable")
    extra_args_raw = profile.get("executable_args") or []
    extra_args = [str(expand_path(a)) if isinstance(a, str) and ("~" in a or "%" in a or "$" in a) else str(a) for a in extra_args_raw]
    if isinstance(raw_exe, str) and raw_exe.strip():
        return [str(expand_path(raw_exe.strip())), *extra_args]
    cli_name = str(profile.get("cli_name") or platform_key).strip()
    found = shutil.which(cli_name)
    if found:
        return [found, *extra_args]
    if dry_run:
        return [cli_name, *extra_args]
    raise FileNotFoundError(
        f"Executable for platform '{platform_key}' not found on PATH (cli_name={cli_name!r}; "
        "set cli_profiles.<platform>.executable in host-manifest.json or add it to PATH)"
    )


def confinement_metadata(platform_key: str, review: bool) -> dict[str, str]:
    if not review:
        if platform_key == "antigravity":
            return {
                "confinement": "permissions-skipped",
                "confinement_note": (
                    "Headless agy passes --dangerously-skip-permissions so non-interactive runs "
                    "do not hang on permission prompts."
                ),
            }
        if platform_key == "codex":
            return {
                "confinement": "client-default",
                "confinement_note": (
                    "No bridge-imposed sandbox flag; Codex exec uses its own default sandbox "
                    "(read-only unless configured otherwise in ~/.codex/config.toml)."
                ),
            }
        return {
            "confinement": "client-default",
            "confinement_note": "Standard headless mode (--permission-prompts none on Claude Code).",
        }
    if platform_key == "claude":
        return {
            "confinement": "engine",
            "confinement_note": "Claude Code restricted via --tools Read,Grep,Glob --strict-mcp-config --no-chrome.",
        }
    if platform_key == "codex":
        return {
            "confinement": "engine",
            "confinement_note": 'Codex restricted via sandbox_mode="read-only" and approval_policy="never".',
        }
    if platform_key == "antigravity":
        return {
            "confinement": "prompt-only",
            "confinement_note": (
                "Antigravity headless mode passes --dangerously-skip-permissions (required for "
                "non-interactive execution) and enforces read-only via prepended system prompt only; "
                "no engine-level write sandbox is applied."
            ),
        }
    return {"confinement": "unknown", "confinement_note": ""}


def filter_effort_for_platform(
    platform_key: str,
    profile: dict,
    effort: str | None,
    *,
    is_fallback: bool,
) -> tuple[str | None, list[str]]:
    if not effort:
        return None, []
    supported_raw = profile.get("supported_efforts")
    if isinstance(supported_raw, list) and supported_raw:
        supported = {str(x).lower() for x in supported_raw}
    else:
        supported = set(DEFAULT_SUPPORTED_EFFORTS.get(platform_key, ()))
    if supported and effort.lower() not in supported:
        ctx = "fallback " if is_fallback else ""
        warning = (
            f"WARN: Effort level '{effort}' is not supported by {ctx}platform '{platform_key}' "
            f"(supported: {sorted(supported)}); omitting effort flag."
        )
        return None, [warning]
    return effort, []


def build_command(
    platform_key: str,
    profile: dict,
    *,
    model: str | None,
    effort: str | None,
    review: bool,
    timeout_sec: int,
    session_id: str | None,
    resume_id: str | None,
    add_dirs: list[str] | None = None,
    dry_run: bool = False,
    is_fallback: bool = False,
) -> tuple[list[str], list[str]]:
    """Build the argv command list and collect any compatibility warnings."""
    warnings: list[str] = []
    exe_prefix = resolve_executable(platform_key, profile, dry_run=dry_run)
    chosen_model = model or (
        profile.get("review_model") if review else profile.get("default_model")
    ) or profile.get("default_model")
    if not chosen_model:
        raise ValueError(f"Missing model configuration for platform '{platform_key}'")

    effective_effort, effort_warnings = filter_effort_for_platform(
        platform_key, profile, effort, is_fallback=is_fallback
    )
    warnings.extend(effort_warnings)

    if platform_key == "claude":
        cmd = [*exe_prefix, "-p", "--model", str(chosen_model)]
        if effective_effort:
            cmd += ["--effort", effective_effort]
        if session_id:
            cmd += ["--session-id", session_id]
        if resume_id:
            cmd += ["--resume", resume_id]
        for d in add_dirs or []:
            cmd += ["--add-dir", d]
        if review:
            cmd += [
                "--tools", "Read,Grep,Glob",
                "--permission-prompts", "none",
                "--strict-mcp-config",
                "--no-chrome",
            ]
        else:
            cmd += ["--permission-prompts", "none"]
        return cmd, warnings

    if platform_key == "antigravity":
        if session_id:
            warnings.append(
                "WARN: --session-id is not supported by Antigravity (agy) and will be ignored."
            )
        inner_timeout = timeout_sec + AGY_PRINT_TIMEOUT_HEADROOM_SEC
        cmd = [
            *exe_prefix,
            "--model", str(chosen_model),
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--print-timeout", f"{inner_timeout}s",
        ]
        if effective_effort:
            cmd += ["--effort", effective_effort]
        if resume_id:
            cmd += ["--resume", resume_id]
        for d in add_dirs or []:
            cmd += ["--add-dir", d]
        cmd += ["--dangerously-skip-permissions"]
        return cmd, warnings

    if platform_key == "codex":
        if session_id:
            warnings.append(
                "WARN: --session-id is not supported by Codex exec and will be ignored."
            )
        if resume_id:
            warnings.append(
                "WARN: --resume is not supported by Codex exec and will be ignored."
            )
        if add_dirs:
            warnings.append(
                "WARN: --add-dir is not supported by Codex exec and will be ignored."
            )
        cmd = [*exe_prefix, "exec", "-m", str(chosen_model)]
        if effective_effort:
            cmd += ["-c", f'model_reasoning_effort="{effective_effort}"']
        if review:
            cmd += ["-c", 'approval_policy="never"', "-c", 'sandbox_mode="read-only"']
        cmd.append("-")
        return cmd, warnings

    raise ValueError(f"Unknown platform_key: {platform_key}")


def apply_review_guard(prompt_raw: str) -> str:
    """Unconditionally prepend the review-mode guard block.

    Never skips based on prompt_raw content, preventing user-controlled input from
    bypassing the read-only instruction by forging a matching prefix.
    """
    return REVIEW_GUARD_BLOCK + prompt_raw


def format_stdin_payload(platform_key: str, prompt_text: str) -> bytes:
    if platform_key == "antigravity":
        ndjson_line = json.dumps(
            {"event": "user", "message": {"content": prompt_text}},
            ensure_ascii=False,
        ) + "\n"
        return ndjson_line.encode("utf-8")
    return prompt_text.encode("utf-8")


def parse_platform_output(
    platform_key: str,
    exit_code: int,
    raw_stdout: str,
    raw_stderr: str,
    *,
    allow_empty_output: bool = False,
) -> tuple[int, str, str]:
    if platform_key != "antigravity":
        return exit_code, raw_stdout, raw_stderr

    deltas: list[str] = []
    for line in raw_stdout.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        ev = obj.get("event")
        if ev == "step_update":
            su = obj.get("step_update") or {}
            if isinstance(su, dict) and su.get("step_type") == "agent_response" and su.get("text_delta"):
                deltas.append(str(su["text_delta"]))
        elif ev == "result":
            res = obj.get("result") or {}
            status = str(res.get("status") or "").upper() if isinstance(res, dict) else ""
            resp = str(res.get("response") or "") if isinstance(res, dict) else ""
            err = str(res.get("error") or "") if isinstance(res, dict) else ""
            if status == "SUCCESS":
                final_text = resp if resp.strip() else "".join(deltas)
                return 0, final_text, raw_stderr
            return (exit_code or 1), resp, (err or raw_stderr or f"agy stream-json status={status}")

    joined = "".join(deltas)
    if exit_code == 0 and (joined.strip() or allow_empty_output):
        return 0, joined, raw_stderr
    return (exit_code or 1), joined, (raw_stderr or "agy stream-json missing result event")


def kill_process_tree(pid: int) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill.exe", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=15,
            )
        except Exception:
            pass
    else:
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except Exception:
            try:
                os.kill(pid, signal.SIGKILL)
            except Exception:
                pass


def run_once(
    platform_key: str,
    cmd: list[str],
    stdin_bytes: bytes,
    cwd: Path,
    timeout_sec: int,
    *,
    allow_empty_output: bool = False,
) -> tuple[int, str, str]:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"

    with tempfile.TemporaryDirectory(prefix="agent_bridge_", ignore_cleanup_errors=True) as tmpdir:
        tmp = Path(tmpdir)
        in_path = tmp / "stdin.dat"
        out_path = tmp / "stdout.txt"
        err_path = tmp / "stderr.txt"
        in_path.write_bytes(stdin_bytes)

        popen_kwargs: dict = {
            "cwd": str(cwd),
            "env": env,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            popen_kwargs["start_new_session"] = True

        with in_path.open("rb") as f_in, out_path.open("wb") as f_out, err_path.open("wb") as f_err:
            proc = subprocess.Popen(
                cmd,
                stdin=f_in,
                stdout=f_out,
                stderr=f_err,
                **popen_kwargs,
            )
            try:
                exit_code = proc.wait(timeout=timeout_sec)
            except subprocess.TimeoutExpired:
                kill_process_tree(proc.pid)
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
                return 124, "", f"Timed out after {timeout_sec}s (process tree killed)"

        out_text = out_path.read_text(encoding="utf-8", errors="replace")
        err_text = err_path.read_text(encoding="utf-8", errors="replace")
        return parse_platform_output(
            platform_key,
            exit_code,
            out_text,
            err_text,
            allow_empty_output=allow_empty_output,
        )


def _split_cmd_argv(cmd_str: str) -> list[str]:
    if os.name != "nt":
        return shlex.split(cmd_str, posix=True)
    raw_tokens = shlex.split(cmd_str, posix=False)
    cleaned: list[str] = []
    for tok in raw_tokens:
        if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
            inner = tok[1:-1]
            if tok[0] == '"':
                inner = inner.replace('\\"', '"')
            cleaned.append(inner)
        else:
            cleaned.append(tok)
    return cleaned


def run_on_fail_hook(
    cmd_str: str,
    *,
    task_name: str,
    platform_key: str,
    exit_code: int,
    error_summary: str,
    cwd: Path,
) -> None:
    env = os.environ.copy()
    env["AGENT_BRIDGE_TASK"] = task_name
    env["AGENT_BRIDGE_PLATFORM"] = platform_key
    env["AGENT_BRIDGE_EXIT_CODE"] = str(exit_code)
    env["AGENT_BRIDGE_ERROR"] = error_summary[:500]
    try:
        argv = _split_cmd_argv(cmd_str)
        if not argv:
            return
        subprocess.run(argv, cwd=str(cwd), env=env, capture_output=True, timeout=60)
    except Exception as exc:
        print(f"WARN: --on-fail-cmd failed to execute: {exc}", file=sys.stderr)


def _match_artifact(spec: str) -> list[Path]:
    art_path = expand_path(spec)
    if any(ch in art_path.name for ch in ("*", "?", "[")):
        return sorted(art_path.parent.glob(art_path.name)) if art_path.parent.exists() else []
    return [art_path] if art_path.exists() else []


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Cross-platform headless CLI bridge for agy (Antigravity), claude (Claude Code), "
            "and codex (OpenAI Codex). In --review mode, Claude and Codex enforce engine-level "
            "read-only confinement while Antigravity relies on prompt-only confinement."
        )
    )
    target_grp = parser.add_mutually_exclusive_group(required=True)
    target_grp.add_argument("--cli", choices=list(CLI_ALIASES.keys()), help="Explicit CLI to invoke")
    target_grp.add_argument("--role", help="Role name defined in host-manifest.json (e.g. primary, reviewer, reserve)")

    parser.add_argument(
        "--manifest",
        help="Path to host-manifest.json (priority: --manifest > AGENT_HOST_MANIFEST > ~/.agents/host-manifest.json)",
    )
    parser.add_argument(
        "--state-dir",
        help="Directory for manifest fallback cache (priority: --state-dir > AGENT_HOST_STATE_DIR > %%LOCALAPPDATA%%/agent-host-tools/bridge)",
    )
    parser.add_argument("--fallback-cli", choices=list(CLI_ALIASES.keys()), help="Fallback CLI if primary fails")
    parser.add_argument(
        "--allow-write-fallback",
        action="store_true",
        help="Allow fallback retry outside --review mode (WARNING: may repeat side effects)",
    )
    parser.add_argument("--model", help="Override model alias or ID")
    parser.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"], help="Reasoning effort level")
    parser.add_argument(
        "--review",
        "--read-only",
        dest="review",
        action="store_true",
        help=(
            "Read-only review mode. Unconditionally prepends a read-only system guard. "
            "Confinement: engine-enforced on Claude (--tools Read,Grep,Glob --strict-mcp-config --no-chrome) "
            "and Codex (sandbox_mode='read-only'); prompt-only on Antigravity (agy)."
        ),
    )
    parser.add_argument("--add-dir", action="append", default=[], help="Additional accessible directory (repeatable)")
    parser.add_argument("--session-id", help="Explicit UUID session ID (Claude only)")
    parser.add_argument("--resume", help="Resume existing session ID (Claude / Antigravity)")
    parser.add_argument("--cwd", default=".", help="Working directory for the child CLI (default: current directory)")
    parser.add_argument("--prompt-file", help="UTF-8 prompt file (reads stdin if omitted)")
    parser.add_argument("--out-file", help="Write assistant response atomically to this UTF-8 file")
    parser.add_argument("--timeout", type=int, help="Timeout in seconds (kills whole process tree and returns 124)")
    parser.add_argument("--lock-file", help="Optional single-instance lock file with stale PID/start-time recovery")
    parser.add_argument(
        "--expect-artifact",
        help="File path or glob; skips run if already present, treats run as failed if still missing after exit 0",
    )
    parser.add_argument(
        "--allow-empty-output",
        action="store_true",
        help="Treat exit code 0 with empty stdout as success",
    )
    parser.add_argument(
        "--on-fail-cmd",
        help="Optional command to invoke on total failure (receives AGENT_BRIDGE_* env vars)",
    )
    parser.add_argument("--task-name", default="headless-agent-task", help="Task label for logs and failure hook")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print resolved command and confinement metadata as JSON and exit 0 without writing any files",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

    parser = build_parser()
    args = parser.parse_args(argv)

    manifest_path = resolve_manifest_path(args.manifest)
    state_dir = resolve_state_dir(args.state_dir)
    manifest = load_manifest_resilient(manifest_path, state_dir, write_cache=not args.dry_run)

    if args.role:
        roles = manifest.get("roles") or {}
        if args.role not in roles:
            print(f"ERROR: Role '{args.role}' not found in manifest roles: {sorted(roles.keys())}", file=sys.stderr)
            return 2
        platform_key = CLI_ALIASES.get(str(roles[args.role]), str(roles[args.role]))
    else:
        platform_key = CLI_ALIASES[args.cli]

    cli_profiles = manifest.get("cli_profiles") or {}
    if platform_key not in cli_profiles:
        print(f"ERROR: Platform '{platform_key}' not defined in manifest cli_profiles.", file=sys.stderr)
        return 2

    if args.expect_artifact and not args.dry_run:
        matched = _match_artifact(args.expect_artifact)
        if matched:
            print(f"SKIP: Expected artifact already exists: {matched[0]}")
            return 0

    default_to = int(cli_profiles[platform_key].get("default_timeout_seconds", 1200))
    effective_to = args.timeout if args.timeout is not None else default_to

    lock_path = expand_path(args.lock_file) if (args.lock_file and not args.dry_run) else None
    lock_token: str | None = None
    if lock_path is not None:
        lock_token = acquire_lock_with_stale_recovery(lock_path, max_age_sec=max(effective_to * 2, 60))
        if lock_token is None:
            print(f"SKIP/BUSY: Active lock file held: {lock_path}", file=sys.stderr)
            return 3

    try:
        if args.prompt_file:
            prompt_raw = expand_path(args.prompt_file).read_text(encoding="utf-8-sig")
        elif args.dry_run:
            prompt_raw = "(dry-run prompt)"
        else:
            prompt_raw = sys.stdin.read()

        if args.review:
            prompt_payload_text = apply_review_guard(prompt_raw)
        else:
            prompt_payload_text = prompt_raw

        attempts = [platform_key]
        if args.fallback_cli:
            fb = CLI_ALIASES[args.fallback_cli]
            if args.review:
                if fb not in attempts:
                    attempts.append(fb)
            elif args.allow_write_fallback:
                print(
                    f"WARN: --allow-write-fallback enabled outside --review mode; fallback to '{fb}' may repeat side effects.",
                    file=sys.stderr,
                )
                if fb not in attempts:
                    attempts.append(fb)
            else:
                print(
                    f"WARN: Ignoring --fallback-cli '{fb}' outside --review mode "
                    "(pass --allow-write-fallback to override).",
                    file=sys.stderr,
                )

        cwd = expand_path(args.cwd).resolve()

        if args.dry_run:
            prof = cli_profiles[platform_key]
            timeout_sec = args.timeout if args.timeout is not None else int(prof.get("default_timeout_seconds", 1200))
            cmd, warnings = build_command(
                platform_key,
                prof,
                model=args.model,
                effort=args.effort,
                review=args.review,
                timeout_sec=timeout_sec,
                session_id=args.session_id,
                resume_id=args.resume,
                add_dirs=args.add_dir,
                dry_run=True,
                is_fallback=False,
            )
            for w in warnings:
                print(w, file=sys.stderr)
            conf = confinement_metadata(platform_key, args.review)
            dry_obj = {
                "platform": platform_key,
                "cwd": str(cwd),
                "timeout": timeout_sec,
                "review": bool(args.review),
                "confinement": conf["confinement"],
                "confinement_note": conf["confinement_note"],
                "fallback_attempts": attempts[1:],
                "command": cmd,
            }
            print(json.dumps(dry_obj, ensure_ascii=True, indent=2))
            return 0

        last_err = ""
        last_code = 1
        last_platform = platform_key

        for idx, pkey in enumerate(attempts):
            last_platform = pkey
            if pkey not in cli_profiles:
                last_err = f"Fallback platform '{pkey}' missing from manifest cli_profiles"
                last_code = 2
                print(f"WARN: {last_err}", file=sys.stderr)
                continue
            prof = cli_profiles[pkey]
            timeout_sec = args.timeout if args.timeout is not None else int(prof.get("default_timeout_seconds", 1200))
            try:
                cmd, warnings = build_command(
                    pkey,
                    prof,
                    model=args.model if idx == 0 else None,
                    effort=args.effort,
                    review=args.review,
                    timeout_sec=timeout_sec,
                    session_id=args.session_id if idx == 0 else None,
                    resume_id=args.resume if idx == 0 else None,
                    add_dirs=args.add_dir,
                    dry_run=False,
                    is_fallback=(idx > 0),
                )
            except Exception as exc:
                last_err = f"{pkey} command build failed: {exc}"
                last_code = 1
                print(f"WARN: {last_err}", file=sys.stderr)
                continue

            for w in warnings:
                print(w, file=sys.stderr)

            stdin_bytes = format_stdin_payload(pkey, prompt_payload_text)
            try:
                code, out_txt, err_txt = run_once(
                    pkey,
                    cmd,
                    stdin_bytes,
                    cwd=cwd,
                    timeout_sec=timeout_sec,
                    allow_empty_output=args.allow_empty_output,
                )
            except OSError as exc:
                last_code = 127
                last_err = f"{pkey} failed to launch: {exc}"
                print(f"WARN: {last_err}", file=sys.stderr)
                continue

            output_ok = bool(out_txt.strip()) or args.allow_empty_output
            if code == 0 and output_ok:
                if args.expect_artifact:
                    matched = _match_artifact(args.expect_artifact)
                    if not matched:
                        last_err = f"{pkey} exited 0 but expected artifact missing: {args.expect_artifact}"
                        last_code = 1
                        print(f"WARN: {last_err}", file=sys.stderr)
                        continue
                if args.out_file:
                    out_p = expand_path(args.out_file)
                    _atomic_write_bytes(out_p, out_txt.encode("utf-8"))
                elif out_txt:
                    print(out_txt, end="" if out_txt.endswith("\n") else "\n")
                return 0

            if code == 0 and not output_ok:
                last_code = 1
                last_err = f"{pkey} exited 0 with empty output (pass --allow-empty-output to accept)"
            else:
                last_code = code if code != 0 else 1
                snippet = (err_txt or out_txt).strip()[:300]
                last_err = f"{pkey} failed (code={last_code}): {snippet}"
            print(f"WARN: {last_err}", file=sys.stderr)

        if args.on_fail_cmd:
            run_on_fail_hook(
                args.on_fail_cmd,
                task_name=args.task_name,
                platform_key=last_platform,
                exit_code=last_code,
                error_summary=last_err,
                cwd=cwd,
            )
        return last_code
    finally:
        if lock_path is not None and lock_token is not None:
            release_lock(lock_path, lock_token)


if __name__ == "__main__":
    raise SystemExit(main())

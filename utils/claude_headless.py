"""
claude_headless.py
==================
Run a single structured-output prompt through Claude Code headless (`claude -p`)
so it bills the owner's Claude subscription instead of the Anthropic API key.

Input:  full prompt text, JSON schema dict, model, effort, label
Output: result dict {"success": bool, "data": <structured_output>, ...} or
        {"success": False, "error_type": str, "error": str}
Logs:   logs/claude_headless.log

Notes:
    - The full prompt goes on STDIN; only a short instruction goes on the
      command line (Windows has an ~8K command-line limit for .cmd shims).
    - The child process runs in a fresh temp directory so this repo's
      CLAUDE.md, hooks and settings are not loaded.
    - ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN are stripped from the child
      environment; otherwise `claude` would bill the API key from .env.
    - --bare is deliberately NOT used: it ignores the subscription login.

Error types:
    usage_limit, api_error, no_structured_output, timeout, not_installed,
    bad_output
"""

# 1. Standard library
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from typing import Optional

# 2. Third-party libraries
# (none)

# 3. Local modules
from utils.logger import setup_logger

logger = setup_logger('claude_headless')

# Env vars that would make `claude` bill an API key instead of the subscription.
_STRIPPED_ENV_VARS = ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN')

# Set when this code itself runs inside a Claude Code session; dropping it keeps
# the child from behaving as a nested session.
_NESTED_SESSION_ENV_VARS = ('CLAUDECODE',)

_USAGE_LIMIT_RE = re.compile(r'\blimit\b|\blimits\b|\breset(s|ting)?\b', re.IGNORECASE)

_SHORT_INSTRUCTION = (
    'The full task is provided on stdin. Follow it exactly and answer only '
    'with the structured output it asks for.'
)


def build_child_env() -> dict:
    """
    Copy os.environ and remove credentials that would redirect billing to the API.

    Returns:
        dict: Environment for the `claude` child process.
    """
    env = dict(os.environ)
    for name in _STRIPPED_ENV_VARS + _NESTED_SESSION_ENV_VARS:
        env.pop(name, None)
    return env


def resolve_claude_bin(claude_bin: str) -> Optional[str]:
    """
    Resolve the claude executable via shutil.which, warning on .cmd/.bat shims.

    Args:
        claude_bin: Name or path of the claude binary, e.g. 'claude'.

    Returns:
        str | None: Absolute path to the executable, or None if not found.
    """
    resolved = shutil.which(claude_bin)
    if resolved and resolved.lower().endswith(('.cmd', '.bat')):
        logger.warning(
            f"claude resolves to a {os.path.splitext(resolved)[1]} shim ({resolved}). "
            "Arguments pass through cmd.exe; set headless.claude_bin to the real "
            "claude.exe path if you see quoting problems."
        )
    return resolved


# cmd.exe metacharacters. They can only occur inside JSON strings, where a \uXXXX
# escape means exactly the same thing, so escaping them keeps .cmd shims from
# treating them as redirects, pipes or variables.
_CMD_META_ESCAPES = {c: f'\\u{ord(c):04x}' for c in '<>&|^%!'}


def _cmd_safe_json(obj: dict) -> str:
    """
    Serialise JSON compactly with cmd.exe metacharacters written as \\u escapes.

    Args:
        obj: JSON-serialisable object.

    Returns:
        str: Equivalent JSON text containing none of < > & | ^ % !
    """
    text = json.dumps(obj, separators=(',', ':'), ensure_ascii=True)
    for ch, esc in _CMD_META_ESCAPES.items():
        text = text.replace(ch, esc)
    return text


def _classify_error_text(text: str) -> str:
    """
    Decide whether an error message is a subscription usage limit.

    Args:
        text: Error text from the claude envelope or stderr.

    Returns:
        str: 'usage_limit' or 'api_error'.
    """
    return 'usage_limit' if _USAGE_LIMIT_RE.search(text or '') else 'api_error'


def _fail(label: str, error_type: str, error: str, **extra) -> dict:
    """
    Log and build a failure result dict.

    Args:
        label: Prompt label used in log lines.
        error_type: Machine-readable error category.
        error: Human readable message.
        **extra: Additional fields to include.

    Returns:
        dict: {"success": False, "error_type": ..., "error": ...}
    """
    logger.error(f"[{label}] {error_type}: {error}")
    return {'success': False, 'error_type': error_type, 'error': error, **extra}


def run_prompt(
    prompt: str,
    schema: dict,
    model: str,
    effort: str,
    label: str,
    claude_bin: str = 'claude',
    timeout: int = 600,
) -> dict:
    """
    Run one prompt through `claude -p` with structured JSON output.

    Args:
        prompt: Full prompt text (sent on stdin).
        schema: JSON schema the structured output must match.
        model: Model alias or id, e.g. 'sonnet'.
        effort: Effort level, e.g. 'medium'.
        label: Short label for logs, e.g. 'ideas'.
        claude_bin: Name or path of the claude executable.
        timeout: Seconds before the call is abandoned.

    Returns:
        dict: On success {"success": True, "data", "model", "effort",
              "total_cost_usd", "duration_seconds", "session_id"}.
              On failure {"success": False, "error_type", "error"}.
    """
    resolved = resolve_claude_bin(claude_bin)
    if not resolved:
        return _fail(label, 'not_installed',
                     f"'{claude_bin}' not found on PATH — install Claude Code or set headless.claude_bin")

    schema_arg = _cmd_safe_json(schema)
    cmd = [
        resolved, '-p', _SHORT_INSTRUCTION,
        '--model', model,
        '--effort', effort,
        '--tools', '',
        '--no-session-persistence',
        '--output-format', 'json',
        '--json-schema', schema_arg,
    ]

    logger.info(
        f"[{label}] Calling claude -p — model: {model}, effort: {effort}, "
        f"prompt: {len(prompt)} chars, schema: {len(schema_arg)} chars, timeout: {timeout}s"
    )
    started = time.monotonic()

    with tempfile.TemporaryDirectory(prefix='vf_claude_', ignore_cleanup_errors=True) as workdir:
        try:
            proc = subprocess.run(
                cmd,
                input=prompt.encode('utf-8'),
                capture_output=True,
                cwd=workdir,
                env=build_child_env(),
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return _fail(label, 'timeout', f"claude -p did not finish within {timeout}s")
        except FileNotFoundError as e:
            return _fail(label, 'not_installed', f"could not execute {resolved}: {e}")

    elapsed = time.monotonic() - started
    stdout = proc.stdout.decode('utf-8', errors='replace').strip()
    stderr = proc.stderr.decode('utf-8', errors='replace').strip()
    logger.debug(f"[{label}] exit code {proc.returncode}, stdout {len(stdout)} chars, stderr {len(stderr)} chars")

    # --output-format json prints a single envelope; take the last JSON line defensively.
    envelope = None
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if line.startswith('{'):
            try:
                envelope = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
    if envelope is None:
        try:
            envelope = json.loads(stdout) if stdout else None
        except json.JSONDecodeError:
            envelope = None

    if not isinstance(envelope, dict):
        text = stderr or stdout or f'exit code {proc.returncode}, no output'
        return _fail(label, _classify_error_text(text) if text else 'bad_output',
                     f"unparseable claude output: {text[:500]}")

    if envelope.get('is_error'):
        text = str(envelope.get('result') or envelope.get('subtype') or stderr or 'unknown error')
        return _fail(label, _classify_error_text(text), text[:1000],
                     session_id=envelope.get('session_id'))

    data = envelope.get('structured_output')
    if data is None:
        return _fail(label, 'no_structured_output',
                     f"claude returned no structured_output (subtype={envelope.get('subtype')}): "
                     f"{str(envelope.get('result'))[:300]}",
                     session_id=envelope.get('session_id'))

    cost = envelope.get('total_cost_usd')
    duration = (envelope.get('duration_ms') or elapsed * 1000) / 1000
    logger.info(
        f"[{label}] claude -p success in {elapsed:.1f}s — "
        f"cost (equivalent): ${cost if cost is not None else 0:.4f}, session {envelope.get('session_id')}"
    )
    return {
        'success': True,
        'data': data,
        'model': model,
        'effort': effort,
        'total_cost_usd': cost,
        'duration_seconds': round(duration, 2),
        'session_id': envelope.get('session_id'),
    }

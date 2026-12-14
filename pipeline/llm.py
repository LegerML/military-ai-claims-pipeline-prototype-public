"""
llm.py - the one place where the pipeline asks an LLM a question.

Every call is logged in the llm_calls table, failures included: the prompt
file and its fingerprint, the model, the exact text the LLM read, and its raw
answer. A failure is data, not something to hide.

Which LLM is set in .env (copy .env.example):
    LLM_PROVIDER=claude_code   (for testing) the local Claude Code program, in print mode,
                               on your Claude subscription. No API key needed.
    LLM_PROVIDER=anthropic     the Claude API              - not built yet
    LLM_PROVIDER=azure_openai  Azure OpenAI                - not built yet

How claude_code is called, and why:
    claude -p                      print mode: one question, one answer, then stop
      --tools ""                   no tools: the model can only read the text it is given
      --system-prompt <prompt>     our prompt replaces Claude Code's own instructions
      --json-schema <schema>       the answer must fit this format
      --output-format json         the reply includes the model used and the token counts
      --no-session-persistence     nothing is saved as a Claude Code session
It runs in an empty temporary folder, so no project files are read.
Limits: the temperature cannot be set, and this route is meant for testing
at small scale, not for regular runs.
"""

import glob
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ENV_FILE = ".env"


def load_env(path=ENV_FILE):
    """Reads KEY=VALUE lines from .env into the environment (values already set win)."""
    if not Path(path).exists():
        return
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            if value.strip():
                os.environ.setdefault(key.strip(), value.strip())


def find_claude_cli():
    """The claude program: from .env, from the PATH, or inside the VS Code extension."""
    configured = os.environ.get("CLAUDE_CLI_PATH")
    if configured:
        return configured
    on_path = shutil.which("claude")
    if on_path:
        return on_path
    found = sorted(glob.glob(os.path.expanduser(
        "~/.vscode/extensions/anthropic.claude-code-*/resources/native-binary/claude")))
    if found:
        return found[-1]  # the newest version
    raise SystemExit("Cannot find the claude program. Set CLAUDE_CLI_PATH in .env.")


def ask_llm(conn, run_id, step, prompt_file, input_text, schema, timeout=900):
    """Asks the LLM one question and logs it. Returns (outcome, answer, call_id).

    outcome is ok, invalid_format, refused, api_error or timeout; answer is
    the parsed JSON when outcome is ok, otherwise None.
    """
    call = call_llm(prompt_file, input_text, schema, timeout)
    return call["outcome"], call["answer"], log_call(conn, run_id, step, call)


def call_llm(prompt_file, input_text, schema, timeout=900):
    """Asks the LLM one question, without touching the database, so several
    questions can be asked at the same time (in threads). Returns a dict with
    everything log_call needs."""
    load_env()
    provider = os.environ.get("LLM_PROVIDER", "claude_code")
    model = os.environ.get("LLM_MODEL", "claude-opus-5-5")
    prompt = Path(prompt_file).read_text(encoding="utf-8")
    called_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if provider != "claude_code":
        raise SystemExit(f"LLM_PROVIDER={provider} is not built yet; use claude_code.")

    command = [find_claude_cli(), "-p", "--tools", "", "--system-prompt", prompt,
               "--json-schema", json.dumps(schema), "--output-format", "json",
               "--no-session-persistence", "--model", model]
    raw, answer, detail, reply, stderr = "", None, "", {}, ""
    try:
        with tempfile.TemporaryDirectory() as empty_folder:
            done = subprocess.run(command, input=input_text, capture_output=True, text=True,
                                  timeout=timeout, cwd=empty_folder)
        raw, stderr = done.stdout, done.stderr
        reply = json.loads(raw)
        if reply.get("stop_reason") == "refusal" or reply.get("safety_stops"):
            outcome, detail = "refused", f"stop_reason={reply.get('stop_reason')}"
        elif reply.get("is_error"):
            outcome, detail = "api_error", str(reply.get("result"))[:500]
        elif isinstance(reply.get("structured_output"), dict):
            outcome, answer = "ok", reply["structured_output"]
        else:
            outcome, detail = "invalid_format", "no structured answer in the reply"
    except subprocess.TimeoutExpired:
        outcome, detail = "timeout", f"no answer within {timeout} s"
    except (json.JSONDecodeError, OSError) as error:
        outcome, detail = "api_error", f"{type(error).__name__}: {error} {stderr[:300]}".strip()

    usage = reply.get("usage") or {}
    return {
        "prompt_file": str(prompt_file), "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "provider": provider, "model": model, "models_reported": ", ".join(reply.get("modelUsage") or {}),
        "called_at": called_at, "input_text": input_text, "raw": raw, "outcome": outcome,
        "detail": detail, "answer": answer,
        "tokens_in": sum(usage.get(k) or 0 for k in
                         ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")),
        "tokens_out": usage.get("output_tokens"), "cost": reply.get("total_cost_usd"),
    }


def log_call(conn, run_id, step, call):
    """Stores one question and its answer in llm_calls. Returns the call_id."""
    cursor = conn.execute(
        "INSERT INTO llm_calls (run_id, step, prompt_file, prompt_sha256, provider, model_requested,"
        " models_reported, called_at, input_text, raw_answer, outcome, error_detail, tokens_in,"
        " tokens_out, cost_usd_reported) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (run_id, step, call["prompt_file"], call["prompt_sha256"], call["provider"], call["model"],
         call["models_reported"], call["called_at"], call["input_text"], call["raw"],
         call["outcome"], call["detail"], call["tokens_in"], call["tokens_out"], call["cost"]))
    conn.commit()
    return cursor.lastrowid

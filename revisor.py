#!/usr/bin/env python3
"""
Revises text from the clipboard using a large language model.
"""
import os, sys, time, subprocess, json, datetime
from pathlib import Path
from subprocess import CalledProcessError, TimeoutExpired

PROMPT_FILE = Path.home() / ".revisor"
LOG_FILE    = Path.home() / ".revisor.log"

def _keyring(service, key):
    """Fetch a secret from GNOME Keyring via secret-tool (None if absent)."""
    try:
        r = subprocess.run(["secret-tool", "lookup", "service", service, "key", key],
                           capture_output=True, text=True, timeout=5)
        return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None
    except Exception:
        return None

MODEL   = os.getenv("REVISOR_MODEL", "gpt-6.2-sol")
# Secrets migrated from ~/.secrets to GNOME Keyring (2026-06): use the env var
# if set, else fetch from the keyring (service=revisor key=api-key). The keyring
# path works regardless of launch context (i3, shell, systemd).
API_KEY = os.getenv("OPENAI_API_KEY") or _keyring("revisor", "api-key")
API_BASE= os.getenv("OPENAI_BASE", "https://api.openai.com/v1")
ECHO    = os.getenv("REVISOR_ECHO", "0") == "1"  # also print revised text to stdout

def log(msg):
    """Appends a timestamped message to the log file ~/.revise.log."""
    # NF-SECURITY: the key must never reach the log, whatever the message embeds.
    if API_KEY:
        msg = msg.replace(API_KEY, "<redacted>")
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"[{ts}] {msg}\n")

def whereis(cmd):
    """Checks if a command exists in the user's PATH."""
    return subprocess.run(["bash","-lc", f"command -v {cmd} >/dev/null 2>&1"]).returncode == 0

def run(cmd, timeout=1.0, check=True, text=True, capture_output=True, stdin=None, env=None):
    """Executes a command, captures its output, and handles errors."""
    try:
        return subprocess.run(cmd, timeout=timeout, check=check, text=text,
                              capture_output=capture_output, input=stdin, env=env)
    except TimeoutExpired:
        log(f"TIMEOUT: {' '.join(cmd)}")
        raise
    except CalledProcessError as e:
        log(f"NONZERO EXIT {e.returncode}: {' '.join(cmd)} | stderr={e.stderr!r}")
        if check: raise
        return e

def read_prompt():
    """Reads the system prompt from ~/.revisor, or returns a default."""
    if PROMPT_FILE.exists():
        p = PROMPT_FILE.read_text(encoding="utf-8").strip()
        log(f"Prompt loaded ({len(p)} chars)")
        return p
    default = "Revise the text for clarity and concision. Preserve meaning. Keep same language. Plain text only."
    log("Prompt file missing; using default.")
    return default

def grab_primary_x11():
    """Captures text from the X11 primary selection (middle-click paste) using xclip."""
    if whereis("xclip"):
        try:
            out = run(["xclip","-selection","primary","-o"], timeout=0.3)
            text = out.stdout
            log(f"PRIMARY grabbed: len={len(text)}")
            return text
        except Exception:
            pass
    return ""

def grab_clipboard_x11():
    """Captures text from the X11 clipboard (Ctrl+C/V) using xclip."""
    if whereis("xclip"):
        try:
            out = run(["xclip","-selection","clipboard","-o"], timeout=0.3)
            text = out.stdout
            log(f"CLIPBOARD grabbed: len={len(text)}")
            return text
        except Exception:
            pass
    return ""

def x11_capture():
    """Captures text from X11, prioritizing primary selection then clipboard, using xclip."""
    # Order: PRIMARY → CLIPBOARD
    text = grab_primary_x11()
    if not text.strip():
        text = grab_clipboard_x11()
    log(f"Captured (X11) final len={len(text)}")
    return text

def wayland_capture():
    """Captures text from the Wayland clipboard or primary selection using wl-paste."""
    # Wayland: try clipboard/primary.
    text = ""
    if whereis("wl-paste"):
        for args in (["wl-paste","--no-newline"], ["wl-paste","--primary","--no-newline"]):
            try:
                out = run(args, timeout=0.3)
                if out.stdout.strip():
                    text = out.stdout
                    whereis_primary = "PRIMARY" if "--primary" in args else "CLIPBOARD"
                    log(f"Wayland {whereis_primary} grabbed len={len(text)}")
                    break
            except Exception:
                pass
    log(f"Captured (Wayland) final len={len(text)}")
    return text

def ask_llm(system_prompt, user_text):
    """Sends text to a large language model for revision and returns the result."""
    in_len = len(user_text)
    log_text = user_text[:500]
    if in_len > 500:
        log_text += "..."
    log(f"LLM request: model={MODEL}, in_len={in_len}, text={log_text!r}")
    body = {
        "model": MODEL,
        "input": [
            {"role":"system","content":system_prompt},
            {"role":"user","content":user_text}
        ]
    }
    try:
        json_body = json.dumps(body)
        # NF-SECURITY: the key travels through the environment and a bash process
        # substitution, so it appears neither in argv (ps) nor in logged commands.
        # printf is a bash builtin: it does not spawn a process showing the key.
        curl_cmd = (f'curl -sS -X POST "{API_BASE}/responses" '
                    '-H "Content-Type: application/json" '
                    """-H @<(printf 'Authorization: Bearer %s' "$REVISOR_CURL_KEY") -d @-""")
        out = run(["bash", "-lc", curl_cmd], timeout=120.0, stdin=json_body,
                  env={**os.environ, "REVISOR_CURL_KEY": API_KEY or ""})
        data = json.loads(out.stdout)
        log(f"LLM response keys={list(data.keys())}")

        if isinstance(data.get("text"), str) and data["text"].strip():
            text = data["text"].strip()
            log(f"LLM text len={len(text)} (from .text)")
            return text

        # Responses format
        if "output" in data and isinstance(data["output"], list):
            chunks = []
            for item in data["output"]:
                for blk in item.get("content", []):
                    if blk.get("type") == "output_text":
                        chunks.append(blk.get("text", ""))
            text = ("\n".join(chunks)).strip()
            log(f"LLM text len={len(text)} (/responses)")
            return text
        # Chat Completions fallback
        if "choices" in data and data["choices"]:
            text = data["choices"][0]["message"]["content"].strip()
            log(f"LLM text len={len(text)} (/chat)")
            return text
        log(f"LLM response parse failed. Full response: {json.dumps(data)}")
    except Exception as e:
        log(f"LLM error: {e}")
    return ""


def notify_i3bar(ok):
    """Shows success or failure (ok) in the i3bar via i3blocks, auto-clears after 5s."""
    state_file = Path("/tmp/revisor-notify")
    state_file.write_text("✓ revised" if ok else "✗ failed")
    # Signal i3blocks to refresh (signal=3 → SIGRTMIN+3)
    subprocess.run(["pkill", "-RTMIN+3", "i3blocks"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # Schedule cleanup in background: sleep 5s, remove file, signal again
    subprocess.Popen(
        ["bash", "-c", "sleep 5; rm -f /tmp/revisor-notify; pkill -RTMIN+3 i3blocks"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def paste_x11(text):
    """Pastes text to the X11 clipboard using xclip."""
    # Load text to CLIPBOARD.
    log(f"Paste (X11) len={len(text)}")
    if whereis("xclip"):
        p = subprocess.Popen(["xclip","-selection","clipboard","-in"], stdin=subprocess.PIPE, text=True)
        p.communicate(text)
    else:
        log("xclip missing; cannot set clipboard")

def paste_wayland(text):
    """Pastes text to the Wayland clipboard using wl-copy."""
    log(f"Paste (Wayland) len={len(text)}")
    if whereis("wl-copy"):
        p = subprocess.Popen(["wl-copy"], stdin=subprocess.PIPE, text=True)
        p.communicate(text)

def capture():
    """Captures text from clipboard, trying Wayland then X11."""
    session = os.getenv("XDG_SESSION_TYPE","").lower()
    if session == "wayland" and whereis("wl-paste"):
        return wayland_capture()
    return x11_capture()

def paste(text):
    """Pastes text to clipboard, trying Wayland then X11."""
    session = os.getenv("XDG_SESSION_TYPE","").lower()
    if session == "wayland" and whereis("wl-copy"):
        paste_wayland(text)
    else:
        paste_x11(text)

def main():
    """Main entry point: captures text, sends to LLM, and pastes the revision."""
    if not API_KEY:
        log("ERROR: OPENAI_API_KEY not set."); sys.exit(1)
    session = os.getenv("XDG_SESSION_TYPE","").lower()
    display = os.getenv("DISPLAY", "")
    log(f"Start: session={session}, DISPLAY={display!r}, model={MODEL}")

    sys_prompt = read_prompt()
    src = capture()

    if not src.strip():
        log("No source text captured; abort."); sys.exit(0)

    revised = ask_llm(sys_prompt, src)
    # An empty revision means the call failed: say so, since the source is pasted back.
    notify_i3bar(bool(revised.strip()))

    if not revised.strip():
        log("LLM returned empty; fallback to source.")
        revised = src

    if ECHO:
        print(revised)

    paste(revised)
    log("Done.")

if __name__ == "__main__":
    """Handles script execution and graceful shutdown."""
    try:
        main()
    except KeyboardInterrupt:
        log("Interrupted by user (SIGINT).")
        sys.exit(130)

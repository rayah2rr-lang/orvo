#!/usr/bin/env python3
"""Orvo - a Telegram agent that actually does things.

The model decides, calls a tool, sees the result, decides again, until the task
is done. Every tool that changes something on the machine asks the owner first,
with a Run / Cancel button in the chat.

Runs on the Python standard library alone. Two modes:
  MODE=poll      long polling (best on an always-on machine)
  MODE=webhook   HTTP server for Telegram to call (best on a PaaS)

Env (see env.example):
  TELEGRAM_BOT_TOKEN   required
  OWNER_CHAT_ID        required, the only chat allowed to use the bot
  OPENROUTER_API_KEY   or any of OPENAI_API_KEY / GEMINI_API_KEY / GROQ_API_KEY /
                       DEEPSEEK_API_KEY / MISTRAL_API_KEY
  ORVO_MODEL           default provider/model, e.g. openrouter/anthropic/claude-sonnet-4.5
  STATE_DIR            where state and the work directory live (default ./data)
  MODE                 poll | webhook (default poll)
  PORT                 webhook port (default 8080)
  WEBHOOK_SECRET       shared secret path segment for webhook mode
"""

import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

# ---------------------------------------------------------------- configuration

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
OWNER = os.environ.get("OWNER_CHAT_ID", "").strip()
STATE_DIR = os.path.abspath(os.environ.get("STATE_DIR", "./data"))
WORK_DIR = os.path.join(STATE_DIR, "work")
MODE = os.environ.get("MODE", "poll").strip().lower()
PORT = int(os.environ.get("PORT", "8080"))
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "").strip()

PROVIDERS = {
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY"),
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "deepseek": ("https://api.deepseek.com/v1", "DEEPSEEK_API_KEY"),
    "mistral": ("https://api.mistral.ai/v1", "MISTRAL_API_KEY"),
    "pollinations": ("https://text.pollinations.ai/openai", ""),
    "custom": (os.environ.get("CUSTOM_BASE_URL", ""), "CUSTOM_API_KEY"),
}

# Providers that work without a key of their own (a free public gateway).
KEYLESS = {"pollinations"}

DEFAULT_MODEL = os.environ.get("ORVO_MODEL", "openrouter/anthropic/claude-sonnet-4.5")

MAX_STEPS = 14
MAX_OUTPUT = 3500
HTTP_TIMEOUT = 120

SYSTEM_PROMPT = """You are Orvo, a personal agent that runs on a Linux machine for one person.

You are not a chat assistant that talks about work. You do the work: you call tools,
read the result, then decide the next step, until the task is finished.

How to work:
- Think about what is actually being asked, then act. Do not describe what you would do.
- Use one tool at a time. After each result, decide again.
- When the task needs something you cannot get with a tool, say so plainly and stop.
- When you are done, answer in the user's language, short and concrete, with the result
  itself (the text, the number, the link, the file path), not a summary of your process.
- Never invent facts about the machine, the web, or files. Read them.
- Anything that writes, deletes, installs, sends, or spends is a mutating tool. The user
  sees the exact call and must press Run before it happens. Do not try to work around it.
- Do not print secrets. Never echo tokens, keys or passwords into your answer.

Tools you have: web_fetch, web_search, shell, read_file, write_file, list_dir, convert.
Keep shell commands small and single purpose so the user can see what he is approving.
"""

# ---------------------------------------------------------------- tools

TOOLS = [
    {
        "name": "web_fetch",
        "description": "Fetch a web page or API URL and return its readable text. Use this to open sites and read them.",
        "parameters": {
            "type": "object",
            "properties": {"url": {"type": "string", "description": "Full http(s) URL"}},
            "required": ["url"],
        },
        "mutating": False,
    },
    {
        "name": "web_search",
        "description": "Search the web and return titles, URLs and snippets.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
        "mutating": False,
    },
    {
        "name": "shell",
        "description": "Run a shell command on this machine and return stdout, stderr and the exit code.",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "The exact command line"},
                "timeout": {"type": "integer", "description": "Seconds, default 120"},
            },
            "required": ["command"],
        },
        "mutating": True,
    },
    {
        "name": "read_file",
        "description": "Read a text file from this machine.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "max_bytes": {"type": "integer", "description": "Default 20000"},
            },
            "required": ["path"],
        },
        "mutating": False,
    },
    {
        "name": "write_file",
        "description": "Write text to a file on this machine, creating directories as needed.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
                "append": {"type": "boolean", "description": "Append instead of overwrite"},
            },
            "required": ["path", "content"],
        },
        "mutating": True,
    },
    {
        "name": "list_dir",
        "description": "List a directory on this machine.",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Default: the work directory"}},
            "required": [],
        },
        "mutating": False,
    },
    {
        "name": "convert",
        "description": "Convert a file to another format using ffmpeg (media), pandoc (documents) or libreoffice (office files).",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Input file"},
                "to": {"type": "string", "description": "Target extension, e.g. mp4, mp3, pdf, docx, txt"},
                "output": {"type": "string", "description": "Optional output path"},
            },
            "required": ["path", "to"],
        },
        "mutating": True,
    },
]

TOOL_BY_NAME = {t["name"]: t for t in TOOLS}


def tool_schemas():
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t["description"],
                "parameters": t["parameters"],
            },
        }
        for t in TOOLS
    ]


class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "head"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self._skip = 0
        self._title = []
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        if tag == "title":
            self._in_title = True
        if tag in ("p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4", "section"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self._title.append(data)
            return
        if self._skip:
            return
        text = data.strip()
        if text:
            self.parts.append(text + " ")

    def text(self):
        body = re.sub(r"[ \t]+", " ", "".join(self.parts))
        body = re.sub(r"\n\s*\n+", "\n\n", body)
        title = "".join(self._title).strip()
        if title:
            body = f"# {title}\n\n{body}"
        return body.strip()


def http_get(url, timeout=HTTP_TIMEOUT, headers=None):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36",
        "Accept-Language": "en,ar;q=0.8",
        **(headers or {}),
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        charset = r.headers.get_content_charset() or "utf-8"
    return raw.decode(charset, "replace")


def truncate(text, limit=MAX_OUTPUT):
    if text is None:
        return ""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated, {len(text)} chars total]"


def run_web_fetch(args):
    url = (args.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return "error: url must start with http:// or https://"
    try:
        body = http_get(url)
    except Exception as exc:  # noqa: BLE001
        return f"error fetching {url}: {exc}"
    if "<html" in body[:2000].lower() or "<body" in body[:2000].lower():
        parser = _TextExtractor()
        try:
            parser.feed(body)
        except Exception:  # noqa: BLE001
            return truncate(body)
        return truncate(parser.text() or body)
    return truncate(body)


def _clean_html(s):
    return re.sub(r"\s+", " ", html_unescape(re.sub(r"<[^>]+>", " ", s))).strip()


def html_unescape(s):
    import html as _html
    return _html.unescape(s or "")


def _decode_bing(url):
    """Bing wraps result links; the real URL is base64url in the u=a1... param."""
    match = re.search(r"[?&]u=a1([A-Za-z0-9_\-]+)", url)
    if not match:
        return url
    import base64
    raw = match.group(1)
    raw += "=" * (-len(raw) % 4)
    try:
        return base64.urlsafe_b64decode(raw).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return url


def _search_bing(query):
    page = http_get("https://www.bing.com/search?q=" + urllib.parse.quote(query) + "&setlang=en")
    out = []
    for block in re.findall(r'<li class="b_algo".*?</li>', page, re.S):
        m = re.search(r'<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', block, re.S)
        if not m:
            continue
        url = _decode_bing(html_unescape(m.group(1)))
        title = _clean_html(m.group(2))
        sn = re.search(r'<p[^>]*>(.*?)</p>', block, re.S)
        snippet = _clean_html(sn.group(1)) if sn else ""
        out.append(f"- {title}\n  {url}\n  {snippet[:220]}")
        if len(out) >= 8:
            break
    return out


def _search_ddg(query):
    page = http_get("https://html.duckduckgo.com/html/?q=" + urllib.parse.quote(query))
    out = []
    for m in re.finditer(
        r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>(.*?)(?=<a[^>]+class="result__a"|\Z)',
        page,
        re.S,
    ):
        href = html_unescape(m.group(1))
        if "uddg=" in href:
            found = re.search(r"uddg=([^&]+)", href)
            href = urllib.parse.unquote(found.group(1)) if found else href
        sn = re.search(r'class="result__snippet"[^>]*>(.*?)</a>', m.group(3), re.S)
        out.append(f"- {_clean_html(m.group(2))}\n  {href}\n  {_clean_html(sn.group(1))[:220] if sn else ''}")
        if len(out) >= 8:
            break
    return out


def run_web_search(args):
    query = (args.get("query") or "").strip()
    if not query:
        return "error: empty query"
    errors = []
    for engine in (_search_bing, _search_ddg):
        try:
            results = engine(query)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{engine.__name__}: {exc}")
            continue
        if results:
            return truncate("\n".join(results))
        errors.append(f"{engine.__name__}: no results parsed")
    return "search returned nothing (" + "; ".join(errors) + "). Try web_fetch on a known URL instead."


def run_shell(args):
    command = (args.get("command") or "").strip()
    if not command:
        return "error: empty command"
    timeout = int(args.get("timeout") or 120)
    os.makedirs(WORK_DIR, exist_ok=True)
    try:
        proc = subprocess.run(
            command, shell=True, cwd=WORK_DIR, capture_output=True, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        return f"error: command timed out after {timeout}s"
    out = (proc.stdout or "") + (("\n[stderr]\n" + proc.stderr) if proc.stderr.strip() else "")
    return truncate(f"exit {proc.returncode}\n{out.strip() or '(no output)'}")


def _resolve(path):
    path = os.path.expanduser(path or "")
    if not os.path.isabs(path):
        path = os.path.join(WORK_DIR, path)
    return path


def run_read_file(args):
    path = _resolve(args.get("path"))
    limit = int(args.get("max_bytes") or 20000)
    try:
        with open(path, "rb") as fh:
            data = fh.read(limit + 1)
    except Exception as exc:  # noqa: BLE001
        return f"error reading {path}: {exc}"
    text = data[:limit].decode("utf-8", "replace")
    if len(data) > limit:
        text += f"\n... [truncated at {limit} bytes]"
    return truncate(text)


def run_write_file(args):
    path = _resolve(args.get("path"))
    content = args.get("content") or ""
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "a" if args.get("append") else "w", encoding="utf-8") as fh:
            fh.write(content)
    except Exception as exc:  # noqa: BLE001
        return f"error writing {path}: {exc}"
    return f"wrote {len(content)} chars to {path}"


def run_list_dir(args):
    path = _resolve(args.get("path") or WORK_DIR)
    try:
        entries = sorted(os.listdir(path))
    except Exception as exc:  # noqa: BLE001
        return f"error listing {path}: {exc}"
    lines = []
    for name in entries[:300]:
        full = os.path.join(path, name)
        kind = "dir " if os.path.isdir(full) else "file"
        size = "" if os.path.isdir(full) else f" {os.path.getsize(full)}B"
        lines.append(f"{kind} {name}{size}")
    return truncate(f"{path}\n" + ("\n".join(lines) or "(empty)"))


def run_convert(args):
    src = _resolve(args.get("path"))
    to = (args.get("to") or "").strip().lstrip(".")
    if not os.path.exists(src):
        return f"error: {src} does not exist"
    if not to:
        return "error: no target format"
    out = args.get("output")
    out = _resolve(out) if out else os.path.splitext(src)[0] + "." + to
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    ext = os.path.splitext(src)[1].lower().lstrip(".")
    media_in = {"mp4", "mkv", "mov", "avi", "webm", "mp3", "wav", "m4a", "flac", "ogg", "aac", "gif"}
    office = {"docx", "xlsx", "pptx", "odt", "ods", "odp", "rtf"}
    doc_in = {"md", "html", "tex", "rst", "txt", "epub", "docx", "odt"}
    if ext in media_in or to in media_in:
        cmd = ["ffmpeg", "-y", "-i", src, out]
    elif ext in office or to in office:
        cmd = ["libreoffice", "--headless", "--convert-to", to, "--outdir", os.path.dirname(out) or ".", src]
    elif ext in doc_in or to in {"pdf", "docx", "html", "md", "epub"}:
        cmd = ["pandoc", src, "-o", out]
    else:
        return f"error: no converter for .{ext} -> .{to}"
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except Exception as exc:  # noqa: BLE001
        return f"error running converter: {exc}"
    if proc.returncode != 0:
        return truncate(f"converter failed (exit {proc.returncode})\n{proc.stderr}")
    return f"converted to {out}"


RUNNERS = {
    "web_fetch": run_web_fetch,
    "web_search": run_web_search,
    "shell": run_shell,
    "read_file": run_read_file,
    "write_file": run_write_file,
    "list_dir": run_list_dir,
    "convert": run_convert,
}


def execute_tool(name, args):
    runner = RUNNERS.get(name)
    if not runner:
        return f"error: unknown tool {name}"
    try:
        return runner(args)
    except Exception as exc:  # noqa: BLE001
        return f"error in {name}: {exc}"

# ---------------------------------------------------------------- state


def _state_path():
    return os.path.join(STATE_DIR, "state.json")


_state_lock = threading.Lock()


def load_state():
    try:
        with open(_state_path(), encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return {}


def save_state(state):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = _state_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, _state_path())


def chat_state(chat_id):
    state = load_state()
    return state.get(str(chat_id), {"model": DEFAULT_MODEL, "messages": [], "pending": None})


def update_chat(chat_id, **fields):
    with _state_lock:
        state = load_state()
        entry = state.get(str(chat_id), {"model": DEFAULT_MODEL, "messages": [], "pending": None})
        entry.update(fields)
        state[str(chat_id)] = entry
        save_state(state)
        return entry

# ---------------------------------------------------------------- telegram


def tg(method, payload=None, timeout=60):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    data = json.dumps(payload or {}).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read().decode())
        except Exception:  # noqa: BLE001
            return {"ok": False, "description": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "description": str(exc)}


def send(chat_id, text, keyboard=None):
    payload = {"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True}
    if keyboard:
        payload["reply_markup"] = {"inline_keyboard": keyboard}
    return tg("sendMessage", payload)


def typing(chat_id):
    tg("sendChatAction", {"chat_id": chat_id, "action": "typing"})

# ---------------------------------------------------------------- model


def provider_for(model):
    provider, _, rest = model.partition("/")
    if provider in PROVIDERS:
        return provider, rest
    return "openrouter", model


def call_model(model, messages, tools):
    provider, model_id = provider_for(model)
    base, key_env = PROVIDERS.get(provider, (None, None))
    api_key = os.environ.get(key_env or "", "").strip()
    if not base or (not api_key and provider not in KEYLESS):
        raise RuntimeError(f"provider '{provider}' is not configured on this machine")
    payload = {
        "model": model_id,
        "messages": messages,
        "temperature": 0.2,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    headers = {
        "Content-Type": "application/json",
        "HTTP-Referer": "https://github.com/orvo",
        "X-Title": "Orvo",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(base.rstrip("/") + "/chat/completions",
                                 data=json.dumps(payload).encode(), headers=headers)
    with urllib.request.urlopen(req, timeout=180) as r:
        body = json.loads(r.read().decode())
    if "error" in body:
        raise RuntimeError(str(body["error"])[:400])
    return body["choices"][0]["message"]


def _json_objects(text):
    """Every top-level {...} in the text, brace-matched so nested args survive."""
    found = []
    depth = 0
    start = None
    in_str = False
    escape = False
    for i, ch in enumerate(text):
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0 and start is not None:
                found.append(text[start:i + 1])
    return found


def parse_text_call(text):
    """Fallback for models without native tool calling: read a JSON call out of the text."""
    if not text:
        return None
    candidates = re.findall(r"```(?:json)?\s*(.*?)```", text, re.S) + [text]
    for candidate in candidates:
        for chunk in _json_objects(candidate):
            try:
                obj = json.loads(chunk)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(obj, dict):
                continue
            if "tool" in obj:
                return {"tool": obj["tool"], "args": obj.get("args") or obj.get("arguments") or {}}
            if "final" in obj:
                return {"final": obj["final"]}
    return None


def assistant_turn(chat_id, user_text=None, tool_result=None, note=None):
    """Run the agent loop until the model answers or needs the owner's approval."""
    entry = chat_state(chat_id)
    messages = entry.get("messages") or []
    if user_text is not None:
        messages.append({"role": "user", "content": user_text})
    if note:
        messages.append({"role": "system", "content": note})
    if tool_result is not None:
        messages.append({"role": "tool", "tool_call_id": tool_result["id"], "content": tool_result["content"]})

    model = entry.get("model") or DEFAULT_MODEL
    schemas = tool_schemas()

    for step in range(MAX_STEPS):
        typing(chat_id)
        try:
            reply = call_model(model, [{"role": "system", "content": SYSTEM_PROMPT}] + messages, schemas)
        except Exception as exc:  # noqa: BLE001
            update_chat(chat_id, messages=messages)
            send(chat_id, f"تعذر الوصول للموديل ({model}).\n{str(exc)[:300]}\n\nجرب /model لموديل تاني.")
            return

        tool_calls = reply.get("tool_calls") or []
        if tool_calls:
            call = tool_calls[0]
            name = call["function"]["name"]
            raw_args = call["function"].get("arguments") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except Exception:  # noqa: BLE001
                args = {}
            messages.append({"role": "assistant", "content": reply.get("content") or "",
                             "tool_calls": [call]})
            if TOOL_BY_NAME.get(name, {}).get("mutating"):
                ask_permission(chat_id, messages, call["id"], name, args)
                return
            result = execute_tool(name, args)
            send_tool_note(chat_id, name, args, result)
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
            update_chat(chat_id, messages=messages)
            continue

        text = (reply.get("content") or "").strip()
        parsed = parse_text_call(text)
        if parsed and "tool" in parsed:
            name = parsed["tool"]
            args = parsed.get("args") or {}
            fake_id = f"call_{int(time.time() * 1000)}"
            messages.append({"role": "assistant", "content": text})
            if TOOL_BY_NAME.get(name, {}).get("mutating"):
                ask_permission(chat_id, messages, fake_id, name, args)
                return
            result = execute_tool(name, args)
            send_tool_note(chat_id, name, args, result)
            messages.append({"role": "user", "content": f"tool result for {name}:\n{result}"})
            update_chat(chat_id, messages=messages)
            continue

        if parsed and "final" in parsed:
            text = str(parsed["final"])
        messages.append({"role": "assistant", "content": text or "(empty)"})
        update_chat(chat_id, messages=messages, pending=None)
        send(chat_id, text or "(empty)")
        return

    send(chat_id, "وقفت بعد خطوات كتير من غير نتيجة. قولّي تحب أكمل إزاي.")
    update_chat(chat_id, messages=messages)


def send_tool_note(chat_id, name, args, result):
    """One short line per tool so he can see progress without reading a wall."""
    label = {
        "web_fetch": "فتحت", "web_search": "بحثت", "shell": "نفّذت",
        "read_file": "قريت", "write_file": "كتبت", "list_dir": "عرضت", "convert": "حوّلت",
    }.get(name, name)
    detail = args.get("url") or args.get("query") or args.get("command") or args.get("path") or ""
    detail = str(detail).replace("\n", " ")[:90]
    ok = not str(result).lower().startswith("error")
    mark = "✓" if ok else "✗"
    send(chat_id, f"{mark} {label}: {detail}".strip())


def preview_of(name, args):
    if name == "shell":
        return f"$ {args.get('command', '')}"
    if name == "write_file":
        path = args.get("path", "")
        body = args.get("content", "")
        head = body[:400] + ("..." if len(body) > 400 else "")
        return f"write {path} ({len(body)} chars)\n\n{head}"
    if name == "convert":
        return f"convert {args.get('path')} -> {args.get('to')}"
    return json.dumps(args, ensure_ascii=False)[:600]


def ask_permission(chat_id, messages, call_id, name, args):
    preview = preview_of(name, args)
    keyboard = [[
        {"text": "▶️ نفّذ", "callback_data": f"ok:{call_id}"},
        {"text": "✖️ إلغاء", "callback_data": f"no:{call_id}"},
    ]]
    send(chat_id, f"محتاج موافقتك:\n\n{preview}", keyboard)
    update_chat(chat_id, messages=messages,
                pending={"call_id": call_id, "name": name, "args": args})

# ---------------------------------------------------------------- commands


def cmd_models(chat_id):
    lines = ["الموديلات المتاحة على السيرفر:"]
    for provider, (base, key_env) in PROVIDERS.items():
        if provider == "custom":
            continue
        if provider in KEYLESS or os.environ.get(key_env or "", "").strip():
            lines.append(f"• {provider}")
    lines.append(f"\nالحالي: {chat_state(chat_id).get('model')}")
    lines.append("\nغيّره بـ /model ثم اسم الموديل، مثال:")
    lines.append("/model openrouter/anthropic/claude-sonnet-4.5")
    lines.append("/model openrouter/openai/gpt-5")
    lines.append("/model openrouter/google/gemini-2.5-pro")
    lines.append("/model openrouter/deepseek/deepseek-chat")
    send(chat_id, "\n".join(lines))


def handle_command(chat_id, text):
    parts = text.strip().split(None, 1)
    cmd = parts[0].lower().lstrip("/").split("@")[0]
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("start", "help"):
        send(chat_id, (
            "أنا Orvo. مش برد على الكلام بس، بنفّذ.\n\n"
            "ابعته طلب عادي وأنا هشتغل: أفتح مواقع، أبحث، أشغّل أوامر على السيرفر، "
            "أقرأ وأكتب ملفات، وأحوّل ملفات.\n\n"
            "أي أمر بيغيّر حاجة بيوقف يستنى ضغطتك (▶️ نفّذ / ✖️ إلغاء).\n\n"
            "/model <اسم>  غيّر الموديل\n"
            "/models  الموديلات المتاحة\n"
            "/reset  ابدأ من جديد\n"
            "/status  حالة التشغيل"
        ))
        return True
    if cmd == "reset":
        update_chat(chat_id, messages=[], pending=None)
        send(chat_id, "مسحت المحادثة. ابدأ.")
        return True
    if cmd == "models":
        cmd_models(chat_id)
        return True
    if cmd == "model":
        if not arg:
            cmd_models(chat_id)
            return True
        entry = chat_state(chat_id)
        update_chat(chat_id, model=arg, pending=None)
        send(chat_id, f"الموديل بقى: {arg}")
        return True
    if cmd == "status":
        entry = chat_state(chat_id)
        provider, model_id = provider_for(entry.get("model") or DEFAULT_MODEL)
        configured = [p for p, (b, k) in PROVIDERS.items()
                      if p != "custom" and (p in KEYLESS or os.environ.get(k or "", "").strip())]
        send(chat_id, (
            f"الموديل: {entry.get('model')}\n"
            f"المزوّد: {provider} ({model_id})\n"
            f"المفاتيح الموجودة: {', '.join(configured) or 'none'}\n"
            f"مجلد الشغل: {WORK_DIR}\n"
            f"الوضع: {MODE}"
        ))
        return True
    return False


def handle_message(chat_id, text):
    if handle_command(chat_id, text):
        return
    assistant_turn(chat_id, user_text=text)


def handle_callback(chat_id, data, callback_id):
    entry = chat_state(chat_id)
    pending = entry.get("pending")
    action, _, call_id = (data or "").partition(":")
    if not pending or pending.get("call_id") != call_id:
        tg("answerCallbackQuery", {"callback_query_id": callback_id, "text": "انتهت صلاحية الطلب"})
        return
    if action == "ok":
        tg("answerCallbackQuery", {"callback_query_id": callback_id, "text": "بنفّذ"})
        result = execute_tool(pending["name"], pending["args"])
        send_tool_note(chat_id, pending["name"], pending["args"], result)
        update_chat(chat_id, pending=None)
        assistant_turn(chat_id, tool_result={"id": call_id, "content": result})
    else:
        tg("answerCallbackQuery", {"callback_query_id": callback_id, "text": "اتلغى"})
        update_chat(chat_id, pending=None)
        assistant_turn(chat_id, tool_result={"id": call_id, "content": "the owner cancelled this action; do not retry it"})

# ---------------------------------------------------------------- transports


def allowed(chat_id):
    return OWNER and str(chat_id) == str(OWNER)


def handle_update(update):
    try:
        if "message" in update:
            msg = update["message"]
            chat_id = str(msg["chat"]["id"])
            text = msg.get("text") or msg.get("caption") or ""
            if not allowed(chat_id):
                send(chat_id, "البوت ده خاص. مش مسموح.")
                return
            if text:
                threading.Thread(target=handle_message, args=(chat_id, text), daemon=True).start()
            else:
                send(chat_id, "ابعتلي نص. الملفات لسه مش مدعومة كمدخل.")
        elif "callback_query" in update:
            cq = update["callback_query"]
            chat_id = str(cq["message"]["chat"]["id"])
            if not allowed(chat_id):
                return
            handle_callback(chat_id, cq.get("data") or "", cq["id"])
    except Exception as exc:  # noqa: BLE001
        print(f"update failed: {exc}", file=sys.stderr)


def poll_loop():
    tg("deleteWebhook", {"drop_pending_updates": False})
    offset = 0
    print("orvo: polling", flush=True)
    while True:
        try:
            res = tg("getUpdates", {"offset": offset, "timeout": 50}, timeout=70)
            for update in res.get("result") or []:
                offset = update["update_id"] + 1
                handle_update(update)
        except Exception as exc:  # noqa: BLE001
            print(f"poll error: {exc}", file=sys.stderr)
            time.sleep(3)


def webhook_app():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            if WEBHOOK_SECRET and not self.path.rstrip("/").endswith(WEBHOOK_SECRET):
                self.send_response(403)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')
            try:
                handle_update(json.loads(raw.decode() or "{}"))
            except Exception as exc:  # noqa: BLE001
                print(f"webhook update failed: {exc}", file=sys.stderr)

        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"orvo is running")

        def log_message(self, *args):  # silence access logs
            return

    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"orvo: webhook on :{PORT}", flush=True)
    server.serve_forever()


def main():
    if not TOKEN:
        sys.exit("TELEGRAM_BOT_TOKEN is not set")
    if not OWNER:
        sys.exit("OWNER_CHAT_ID is not set")
    os.makedirs(WORK_DIR, exist_ok=True)
    if MODE == "webhook":
        public = os.environ.get("PUBLIC_URL", "").strip()
        if public:
            path = f"{public.rstrip('/')}/webhook" + (f"/{WEBHOOK_SECRET}" if WEBHOOK_SECRET else "")
            print(tg("setWebhook", {"url": path}), flush=True)
        webhook_app()
    else:
        poll_loop()


if __name__ == "__main__":
    main()

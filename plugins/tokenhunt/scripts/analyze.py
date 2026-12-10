# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""Attribute Claude Code token usage to context components and write a self-contained HTML report.

Reads ~/.claude/projects/**/*.jsonl (CLI and desktop sessions, plus subagent transcripts), then writes
report.html and data.js to the output directory.
Usage: tokenhunt.sh (or uv run --script analyze.py) [--out-dir DIR] [--open] [--days N] [--redact] [--json PATH] [--verbose]
"""

import argparse
import bisect
import heapq
import json
import os
import re
import shutil
import statistics
import webbrowser
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
HOME = str(Path.home())
PROJECTS = Path.home() / ".claude" / "projects"

CPT = 2.5  # characters per token for sizing blocks (median measured on this data is about 2.4)
IMAGE_CHARS = 6400  # an image block counts as about 1,600 tokens
TOOL_REF_CHARS = 2000  # a deferred tool schema loaded by ToolSearch counts as about 500 tokens
CAP = 2.0  # largest scale-up of a step's estimated block sizes; growth beyond it is unattributed
DETAIL_KEEP = 40  # details kept per component; the rest fold into "(other)"
BIG_TOKENS = 5000  # a tool output at least this large counts as large
REBUILD_MIN = 10000  # smallest context checked for cache rebuilds
EVENTS_PER_DAY = 30  # single items kept per day, largest first
EVENTS_PER_COMP = 5  # single items kept per component detail, largest first
LABEL_MAX = 140  # characters kept of a single item's label
ADDED_KEEP = 5  # blocks listed per request in a session's detail, largest first
KINDS = ["tool output", "tool call", "prompt", "skill", "attachment", "thinking", "assistant text", "summary",
         "reminder", "image", "other"]
KIND_IX = {k: i for i, k in enumerate(KINDS)}

# Claude API list prices in USD per million tokens: input, 5-minute cache write, 1-hour cache write, cache read, output.
PRICES_URL = "https://platform.claude.com/docs/en/about-claude/pricing"
PRICES_DATE = "2026-12-10"
_FABLE52 = (8, 10, 16, 0.20, 40)
_FABLE51 = (10, 12.5, 20, 0.25, 50)
_FABLE5 = (10, 12.5, 20, 1, 50)
_OPUS4 = (5, 6.25, 10, 0.50, 25)
_OPUS41 = (15, 18.75, 30, 1.50, 75)
_SONNET4 = (3, 3.75, 6, 0.30, 15)
PRICES = {
    "claude-fable-5-2": _FABLE52, "claude-mythos-5-2": _FABLE52,
    "claude-fable-5-1": _FABLE51, "claude-mythos-5-1": _FABLE51,
    "claude-fable-5": _FABLE5, "claude-mythos-5": _FABLE5,
    "claude-opus-5-5": (4, 5, 8, 0.20, 20),
    "claude-opus-5": _OPUS4, "claude-opus-4-8": _OPUS4, "claude-opus-4-7": _OPUS4, "claude-opus-4-6": _OPUS4,
    "claude-opus-4-5": _OPUS4, "claude-opus-4-1": _OPUS41, "claude-opus-4": _OPUS41,
    "claude-sonnet-5-5": (2, 2.5, 4, 0.10, 10),
    "claude-sonnet-5": (2, 2.5, 4, 0.20, 10),
    "claude-sonnet-4-6": _SONNET4, "claude-sonnet-4-5": _SONNET4, "claude-sonnet-4": _SONNET4,
    "claude-haiku-5-5": (0.10, 0.125, 0.20, 0.01, 0.50),
    "claude-haiku-4-5": (1, 1.25, 2, 0.10, 5),
}
LONG_PROMPT = {"claude-haiku-5-5": (100000, (0.50, 0.625, 1, 0.05, 2.50))}  # prices for prompts over the threshold
FAST = {"claude-opus-5-5": (8, 40), "claude-opus-5": (10, 50), "claude-fable-5-2": (16, 80), "claude-mythos-5-2": (16, 80)}
US_ONLY = 1.1  # multiplier for inference_geo "us"
WEB_SEARCH_USD = 0.01  # per search
SIZE_EDGES = [500, 1000, 2000, 5000, 10000, 20000, 50000, 100000]  # tool output size buckets, in tokens
DATE_SUFFIX_RE = re.compile(r"-\d{8}$")

comps = []
comp_ix = {}


def comp(cat, name, detail=""):
    key = (cat, name, detail or "")
    i = comp_ix.get(key)
    if i is None:
        i = len(comps)
        comp_ix[key] = i
        comps.append(key)
    return i


SYSPROMPT = comp("Startup context", "System prompt")
TOOLDEFS = comp("Startup context", "Tool definitions + other unlogged")
BASE_COMPS = {SYSPROMPT, TOOLDEFS}
THINKING = comp("Conversation", "Thinking")
ASSIST_TEXT = comp("Conversation", "Assistant text")
PROMPTS = comp("Conversation", "Your prompts")
IMAGES = comp("Conversation", "Images")
LOCAL_OUT = comp("Conversation", "Local command output")
META = comp("Injected context", "Meta messages")
REMINDERS = comp("Injected context", "System reminders")
SUMMARY = comp("Compaction", "Summary")
PRESERVED = comp("Compaction", "Preserved recent messages")
UNATTR = comp("Unattributed", "Growth not matched to a logged block")
UNKNOWN_TOOL = comp("Built-in tools", "(unknown tool)")
REFUSED = comp("Conversation", "Refused attempts")
WEB_FEES = comp("Built-in tools", "Server tools", "web search fees")
NOT_ITEMS = BASE_COMPS | {PRESERVED, UNATTR}

ATTACH = {
    "instructions": ("Startup context", "CLAUDE.md & memory files"),
    "mcp_instructions_delta": ("Startup context", "MCP server instructions"),
    "deferred_tools_delta": ("Startup context", "Deferred tool names"),
    "skill_listing": ("Startup context", "Skill list"),
    "agent_listing_delta": ("Startup context", "Agent type list"),
    "environment": ("Startup context", "Environment info"),
    "session_context": ("Startup context", "Session context"),
    "model": ("Startup context", "Model identity"),
    "date": ("Startup context", "Date"),
    "auto_mode": ("Startup context", "Permission mode notes"),
    "file": ("Injected context", "Attached files"),
    "queued_command": ("Conversation", "Your prompts"),
    "invoked_skills": ("Skills", "Re-injected skill bodies"),
}

NAMED_RE = re.compile(r'This connector is named "([^"]+)"')
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
CMD_RE = re.compile(r"<command-name>(.*?)</command-name>")
SKILL_DIR_RE = re.compile(r"Base directory for this skill:\s*(\S+)")
SKIP_WORDS = {"cd", "export", "set", "source", ".", "echo", "true", "sleep", "for", "while", "if", "do", "then", "else", "fi", "done", "exit", "time"}

server_names = {}
facts = defaultdict(lambda: [0.0, 0.0, 0.0, 0, 0.0])  # (day, sess, scope, comp) -> ctx, read, added, count, usd
# (day, sess, scope, model) -> out, requests, ctx, cache_read, cache_write, input, input usd, output usd, other usd,
# thinking tokens, 1-hour cache writes
gen = defaultdict(lambda: [0, 0, 0, 0, 0, 0, 0.0, 0.0, 0.0, 0, 0])
tool_sizes = defaultdict(lambda: [0, 0.0, 0.0] + [0] * (len(SIZE_EDGES) + 1))  # (day, sess, scope, comp) ->
# tool outputs: count, tokens, largest, then counts per size bucket
sessions = {}
scopes = ["Main thread"]
scope_ix = {"Main thread": 0}
models = []
model_ix = {}
days = {}
seen_requests = set()
calib = []
qa = defaultdict(int)
by_day = defaultdict(list)  # day -> min-heap of the largest single items
by_comp = defaultdict(list)  # comp -> min-heap of the largest single items
by_day_usd = defaultdict(list)  # day -> min-heap of the costliest single items
big = defaultdict(lambda: [0, 0.0, 0.0, 0.0])  # (day, sess, scope, comp) -> large tool outputs: count, carried tokens,
# size, usd
rebuilds = defaultdict(lambda: [0, 0, 0, 0, 0, 0, 0, 0.0])  # (day, sess, scope) -> count, tokens written,
# after a model switch, after a pause under 5 min, 5 to 60 min, over 60 min, tokens written with a 1-hour TTL,
# usd paid above cache-read prices
item_seq = [0]


def ix(table, index, value):
    i = index.get(value)
    if i is None:
        i = len(table)
        index[value] = i
        table.append(value)
    return i


unpriced = set()


def unit_prices(model, usage, prompt):
    """USD per token for one request (input, 5-minute write, 1-hour write, cache read, output), or None if unpriced."""
    key = DATE_SUFFIX_RE.sub("", model or "")
    p = PRICES.get(key)
    if p is None:
        unpriced.add(model or "?")
        return None
    tier = LONG_PROMPT.get(key)
    if tier and prompt > tier[0]:
        p = tier[1]
    if usage.get("speed") == "fast" and key in FAST:
        fin, fout = FAST[key]
        r = p[3] / p[0]
        p = (fin, fin * 1.25, fin * 2, fin * r, fout)
    m = US_ONLY if usage.get("inference_geo") == "us" else 1.0
    return tuple(x * m / 1e6 for x in p)


def cache_split(usage, cw):
    """A request's cache writes as (5-minute, 1-hour) tokens."""
    w1 = min(int((usage.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0), cw)
    return cw - w1, w1


def usage_cost(p, inp, cw5, cw1, cr, out):
    return inp * p[0] + cw5 * p[1] + cw1 * p[2] + cr * p[3] + out * p[4]


def refused_cost(usage, model):
    """USD for declined attempts before a fallback answered; attempts declined before any output count as unbilled."""
    its = usage.get("iterations")
    if not isinstance(its, list) or len(its) < 2:
        return 0.0
    usd = 0.0
    for it in its[:-1]:
        if not isinstance(it, dict):
            continue
        out = int(it.get("output_tokens") or 0)
        if out <= 0:
            qa["refused_unbilled"] += 1
            continue
        inp = int(it.get("input_tokens") or 0)
        cw = int(it.get("cache_creation_input_tokens") or 0)
        cr = int(it.get("cache_read_input_tokens") or 0)
        p = unit_prices(it.get("model") or model, usage, inp + cw + cr)
        if p:
            usd += usage_cost(p, inp, *cache_split(it, cw), cr, out)
            qa["refused_billed"] += 1
    return usd


def thinking_tokens(usage):
    v = (usage.get("output_tokens_details") or {}).get("thinking_tokens")
    return int(v) if isinstance(v, (int, float)) else None


def web_searches(usage):
    return int((usage.get("server_tool_use") or {}).get("web_search_requests") or 0)


def short(p):
    if isinstance(p, str) and p.startswith(HOME):
        return "~" + p[len(HOME):]
    return p if isinstance(p, str) else ""


def jlen(v):
    return len(json.dumps(v, ensure_ascii=False))


def clip(s):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s if len(s) <= LABEL_MAX else s[:LABEL_MAX - 1] + "…"


def epoch(ts):
    try:
        return int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp())
    except (ValueError, AttributeError):
        return 0


def content_chars(content):
    """Characters a message content value puts in context; images and tool references get fixed weights."""
    if content is None:
        return 0
    if isinstance(content, str):
        return len(content)
    if not isinstance(content, list):
        return jlen(content)
    n = 0
    for b in content:
        if isinstance(b, str):
            n += len(b)
        elif isinstance(b, dict):
            t = b.get("type")
            if t == "text":
                n += len(b.get("text") or "")
            elif t == "image":
                n += IMAGE_CHARS
            elif t == "tool_reference":
                n += TOOL_REF_CHARS
            elif t == "tool_result":
                n += content_chars(b.get("content"))
            else:
                n += jlen(b.get("content", b.get("text", "")))
    return n


def bash_word(cmd):
    first = ""
    for seg in re.split(r"&&|\|\||[;|\n]", cmd or ""):
        toks = seg.strip().split()
        while toks and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[0]):
            toks.pop(0)
        if not toks:
            continue
        w = os.path.basename(toks[0].strip("()"))
        first = first or w
        if w not in SKIP_WORDS:
            return w
    return first


def mcp_server_of(name):
    t = name.split(":", 1)[0].strip()
    if t.startswith("mcp__"):
        parts = t.split("__", 2)
        if len(parts) >= 2:
            return parts[1]
    return "built-in"


def tool_comp(name, inp):
    inp = inp if isinstance(inp, dict) else {}
    if name.startswith("mcp__"):
        parts = name.split("__", 2)
        return comp("MCP tools", parts[1], parts[2]) if len(parts) == 3 else comp("MCP tools", name)
    if name == "Skill":
        return comp("Skills", str(inp.get("skill") or inp.get("command") or "?"), "Skill tool call")
    if name in ("Agent", "Task"):
        return comp("Built-in tools", "Agent", str(inp.get("subagent_type") or "general-purpose"))
    if name == "Bash":
        return comp("Built-in tools", "Bash", bash_word(inp.get("command")))
    if name in ("Read", "Write", "Edit", "MultiEdit", "NotebookEdit"):
        return comp("Built-in tools", name, short(inp.get("file_path") or inp.get("notebook_path") or ""))
    if name == "WebFetch":
        return comp("Built-in tools", name, urlparse(str(inp.get("url") or "")).netloc)
    if name == "ToolSearch":
        q = str(inp.get("query") or "")
        if q.startswith("select:"):
            return comp("Built-in tools", name, mcp_server_of(q[7:].split(",")[0]))
        return comp("Built-in tools", name, "keyword search")
    return comp("Built-in tools", name)


FILE_TOOLS = {"Read", "Write", "Edit", "MultiEdit", "NotebookEdit"}


def is_sensitive(kind, c):
    """Whether an item's label is free text or tool arguments, rather than a name or a path."""
    cat, name, _ = comps[c]
    if kind in ("tool call", "tool output"):
        return not (cat == "Skills" or (cat == "Built-in tools" and name in FILE_TOOLS))
    if kind == "prompt":
        return c == PROMPTS
    if kind == "other":
        return c == META
    return kind in ("assistant text", "reminder")


def tool_label(name, inp):
    """Short text naming one tool call: its command, path, query or arguments."""
    inp = inp if isinstance(inp, dict) else {}
    if name == "Bash":
        return clip(inp.get("command"))
    if name in ("Read", "Write", "Edit", "MultiEdit", "NotebookEdit"):
        p = short(inp.get("file_path") or inp.get("notebook_path") or "")
        if name == "Read" and (inp.get("offset") or inp.get("limit")):
            p += f" [offset {inp.get('offset') or 0}, limit {inp.get('limit') or '-'}]"
        return clip(p)
    if name in ("Grep", "Glob"):
        return clip(" ".join(str(inp[k]) for k in ("pattern", "path", "glob") if inp.get(k)))
    if name == "WebFetch":
        return clip(inp.get("url"))
    if name in ("WebSearch", "ToolSearch"):
        return clip(inp.get("query"))
    if name in ("Agent", "Task"):
        return clip(f"{inp.get('subagent_type') or 'general-purpose'}: {inp.get('description') or ''}")
    if name == "Skill":
        return clip(inp.get("skill") or inp.get("command"))
    tool = name.split("__", 2)[-1] if name.startswith("mcp__") else name
    return clip(tool + " " + json.dumps(inp, ensure_ascii=False)) if inp else tool


def attachment_parts(att, rendered, has_rendered):
    """(comp, chars) pairs for an attachment, or [] when it is not sent to the model."""
    t = att.get("type") or "?"
    if t == "hook_additional_context":
        cat, name = "Hooks", str(att.get("hookName") or att.get("hookEvent") or "hook")
    else:
        cat, name = ATTACH.get(t, ("Injected context", t))
    parts = []
    if t == "instructions":
        for f in att.get("files") or []:
            if isinstance(f, dict):
                parts.append((comp(cat, name, short(f.get("path"))), len(f.get("content") or "")))
    elif t == "invoked_skills":
        for sk in att.get("skills") or []:
            if isinstance(sk, dict):
                parts.append((comp("Skills", str(sk.get("name") or "?"), "re-injected after compaction"),
                              len(str(sk.get("content") or ""))))
    elif t == "file":
        parts = [(comp(cat, name, short(str(att.get("displayPath") or att.get("filename") or ""))), 1)]
    elif t == "mcp_instructions_delta":
        names = att.get("addedNames") or []
        blocks = att.get("addedBlocks") or []
        for i, b in enumerate(blocks):
            b = b if isinstance(b, str) else json.dumps(b, ensure_ascii=False)
            srv = names[i] if len(names) == len(blocks) else "?"
            m = NAMED_RE.search(b)
            if m and srv != "?":
                server_names[srv] = m.group(1)
            parts.append((comp(cat, name, srv), len(b)))
    elif t == "deferred_tools_delta":
        by = defaultdict(int)
        for line in att.get("addedLines") or []:
            line = line if isinstance(line, str) else json.dumps(line, ensure_ascii=False)
            by[mcp_server_of(line)] += len(line) + 1
        parts = [(comp(cat, name, s), n) for s, n in by.items()]
    elif t == "skill_listing":
        cur = ""
        for line in str(att.get("content") or "").splitlines():
            if line.startswith("- "):
                cur = line[2:].split(": ", 1)[0].strip()
            parts.append((comp(cat, name, cur), len(line) + 1))
    elif t == "hook_additional_context":
        parts = [(comp(cat, name), len(str(att.get("content") or "")))]
    if not has_rendered:
        return parts
    total = len(rendered) if isinstance(rendered, str) else (jlen(rendered) if rendered else 0)
    if total == 0:
        return []
    s = sum(n for _, n in parts)
    if s <= 0:
        return [(comp(cat, name), total)]
    return [(c, n * total / s) for c, n in parts]


def system_prompt_chars(att):
    sp = att.get("systemPrompt")
    if isinstance(sp, str):
        return len(sp)
    if isinstance(sp, list):
        return sum(len(x) if isinstance(x, str) else len((x or {}).get("text") or "") for x in sp)
    return 0


class Thread:
    def __init__(self, sess, scope, main, sref):
        self.sess = sess
        self.scope = scope
        self.main = main
        self.sref = sref
        self.req_fresh = False
        self.req_model = ""
        self.req_pout = 0.0
        self.req_think = None
        self.req_search = 0
        self.prev_think = None
        self.prev_pout = 0.0
        self.live = {}
        self.pending = []
        self.prev_out = 0
        self.prev_parts = []
        self.req = None
        self.req_out = 0
        self.req_parts = []
        self.req_blocks = set()
        self.req_usage = None
        self.req_gen = None
        self.started = False
        self.compacted = False
        self.sys_chars = 0
        self.tool_ids = {}
        self.tool_labels = {}
        self.last_ts = 0
        self.last_model = ""
        # Single items in context: [base, S at entry, N at entry, carried so far, comp, label, kind, day, ts, at, size,
        # SC at entry, usd so far]. An item's current size is base * P; S sums P over counted requests, so carried
        # tokens = base * (S - S at entry). SC sums P times the per-token price of carried content, for usd the same way.
        self.items = []
        self.P = 1.0
        self.S = 0.0
        self.SC = 0.0
        self.N = 0
        # Main thread only: the current request's detail record, and what entered context at the last step.
        self.rec = None
        self.rec_pout = 0.0
        self.prev_live = {}
        self.added = []


def assistant_items(out, parts, think=None):
    """Split a response's exact output tokens: thinking by its recorded count, or else the rest; text and tool calls by size."""
    est = defaultdict(float)
    for c, ch, label, kind in parts:
        est[(c, label, kind)] += ch / CPT
    tot = sum(est.values())
    if think is not None and 0 <= think <= out and tot > 0:
        vis = out - think
        for k in est:
            est[k] *= vis / tot
        tot = vis
    elif tot > out:
        for k in est:
            est[k] *= out / tot
        tot = out
    items = [(c, label, kind, v) for (c, label, kind), v in est.items()]
    if out - tot > 0:
        items.append((THINKING, "thinking", "thinking", out - tot))
    return items


def keep(heap, rec, n):
    if len(heap) < n:
        heapq.heappush(heap, rec)
    elif rec[0] > heap[0][0]:
        heapq.heapreplace(heap, rec)


def finalize(th, end):
    """Close every single item still in context; end is the last main-thread request it was in."""
    for base, s0, n0, acc, c, label, kind, day, ts, at, size, sc0, acc_usd in th.items:
        cost = acc + base * (th.S - s0)
        usd = acc_usd + base * (th.SC - sc0)
        reqs = th.N - n0
        if reqs <= 0 or cost < 1:
            continue
        qa["item_tokens"] += cost
        qa["item_usd"] += usd
        if kind == "tool output" and size >= BIG_TOKENS:
            b = big[(day, th.sess, th.scope, c)]
            b[0] += 1
            b[1] += cost
            b[2] += size
            b[3] += usd
        item_seq[0] += 1
        rec = (cost, item_seq[0], day, th.sess, th.scope, c, kind, size, reqs, at, end if at is not None else None, ts,
               label, usd)
        keep(by_day[day], rec, EVENTS_PER_DAY)
        keep(by_comp[c], rec, EVENTS_PER_COMP)
        keep(by_day_usd[day], (usd, item_seq[0], rec), EVENTS_PER_DAY)
    th.items = []
    th.P = 1.0


def renorm(th):
    for it in th.items:
        it[3] += it[0] * (th.S - it[1])
        it[12] += it[0] * (th.SC - it[11])
        it[0] *= th.P
        it[1] = th.S
        it[11] = th.SC
    th.P = 1.0


def add_fact(day, th, c, ctx, read, added, n, usd):
    f = facts[(day, th.sess, th.scope, c)]
    f[0] += ctx
    f[1] += read
    f[2] += added
    f[3] += n
    f[4] += usd


def step(th, C, cr, day, counted, at, ts, pr=0.0, pn=0.0):
    """Advance a thread to a request whose context is C tokens and attribute those tokens.

    pr and pn are the request's USD per cache-read token and per other input token (cache writes and uncached input).
    """
    new = defaultdict(float)
    counts = defaultdict(int)
    est = defaultdict(float)
    pend = defaultdict(float)
    for c, ch, k, label, kind in th.pending:
        est[c] += ch / CPT
        counts[c] += k
        pend[(c, label, kind)] += ch / CPT
    est_sum = sum(est.values())
    gp = 1.0  # scale applied to the blocks that arrived since the last request
    asst = []  # the previous response's parts as (comp, label, kind, tokens)
    f_old = None  # scale applied to what was already in context, when it shrank
    if not th.started or th.compacted:
        if th.started:
            old = {c: v for c, v in th.live.items() if c in BASE_COMPS}
        else:
            old = {SYSPROMPT: th.sys_chars / CPT} if th.sys_chars else {}
        base_sum = sum(old.values())
        avail = C - base_sum
        if avail >= est_sum:
            for c, v in est.items():
                new[c] += v
            extra = avail - est_sum
            if extra > 0:
                new[PRESERVED if th.started else TOOLDEFS] += extra
        elif avail > 0:
            gp = avail / est_sum
            for c, v in est.items():
                new[c] += v * gp
        else:
            tot = base_sum + est_sum
            f = C / tot if tot else 0.0
            gp = f
            old = {c: v * f for c, v in old.items()}
            for c, v in est.items():
                new[c] += v * f
        if not th.started:
            for c, v in old.items():
                new[c] += v
            old = {}
        th.started = True
        th.compacted = False
        qa["segments"] += 1
    else:
        old = th.live
        base_sum = sum(old.values())
        if th.prev_out > 0:
            asst = assistant_items(th.prev_out, th.prev_parts, th.prev_think)
            for c, _, _, v in asst:
                new[c] += v
        rest = C - base_sum - th.prev_out
        if rest >= 0:
            if est_sum > 0:
                alloc = min(rest, CAP * est_sum)
                gp = alloc / est_sum
                for c, v in est.items():
                    new[c] += v * gp
                if rest > alloc:
                    new[UNATTR] += rest - alloc
                    qa["capped_steps"] += 1
                elif est_sum * CPT >= 400 and alloc > 0:
                    calib.append(est_sum * CPT / alloc)
            elif rest > 0:
                new[UNATTR] += rest
        else:
            for c, v in est.items():
                new[c] += v
            new_sum = sum(new.values())
            target_old = C - new_sum
            if target_old < 0:
                f = C / new_sum if new_sum else 0.0
                for c in new:
                    new[c] *= f
                gp = f
                asst = [(c, label, kind, v * f) for c, label, kind, v in asst]
                target_old = 0
            f_old = target_old / base_sum if base_sum else 0.0
            old = {c: v * f_old for c, v in old.items()}
            qa["shrink_steps"] += 1
            qa["shrink_tokens"] += int(-rest)
    p_old = p_new = 0.0
    if counted:
        O = sum(old.values())
        N = sum(new.values())
        if cr <= O:
            fo, fn = (cr / O if O else 0.0), 0.0
        else:
            fo, fn = 1.0, (min(1.0, (cr - O) / N) if N else 0.0)
        # Cache reads cover the oldest content first; the rest of the context pays the write or uncached price.
        p_old = fo * pr + (1 - fo) * pn
        p_new = fn * pr + (1 - fn) * pn
        for c, v in old.items():
            if v:
                add_fact(day, th, c, v, v * fo, 0.0, 0, v * p_old)
        for c in set(new) | set(counts):
            v = new.get(c, 0.0)
            add_fact(day, th, c, v, v * fn, v, counts.get(c, 0), v * p_new)
        for c, ch, _, _, kind in th.pending:
            if kind == "tool output" and ch > 0:
                v = ch / CPT * gp
                t = tool_sizes[(day, th.sess, th.scope, c)]
                t[0] += 1
                t[1] += v
                t[2] = max(t[2], v)
                t[3 + bisect.bisect_right(SIZE_EDGES, v)] += 1
    live = dict(old)
    for c, v in new.items():
        live[c] = live.get(c, 0.0) + v
    th.live = live
    # Single items: scale those already in context, then add the ones that entered at this request.
    if f_old is not None:
        if f_old <= 0:
            finalize(th, None if at is None else at - 1)
        else:
            th.P *= f_old
            if th.P < 1e-4:
                renorm(th)
    pend_items = [(c, label, kind, v * gp, 0.0) for (c, label, kind), v in pend.items()]
    added = []
    for c, label, kind, v, pout in [(*a, th.prev_pout) for a in asst] + pend_items:
        if v > 0 and c not in NOT_ITEMS:
            th.items.append([v / th.P, th.S, th.N, 0.0, c, label, kind, day, ts, at, v,
                             th.SC, v * (p_new - p_old + pout)])
            added.append((c, label, kind, v))
    if th.main:
        added.extend((c, comps[c][1], "other", v) for c, v in new.items() if c in NOT_ITEMS and v > 0)
        th.added = added
    if counted:
        th.S += th.P
        th.SC += th.P * p_old
        th.N += 1
    th.pending = []
    th.prev_out = 0
    th.prev_parts = []
    th.prev_think = None
    th.prev_pout = 0.0


def close_request(th):
    if th.req is None:
        return
    out_usd = th.req_out * th.req_pout
    fees = th.req_search * WEB_SEARCH_USD if th.req_fresh else 0.0
    if th.req_fresh:
        th.sref["usd"] += out_usd + fees
        th.sref["by_model"][th.req_model][0] += out_usd + fees
    if th.req_gen is not None:
        g = gen[th.req_gen]
        g[0] += th.req_out
        g[7] += out_usd
        g[8] += fees
        if th.req_think is not None:
            g[9] += th.req_think
            qa["thinking_recorded"] += 1
        else:
            qa["thinking_estimated"] += 1
        day, se, sc, _ = th.req_gen
        for c, _, _, v in assistant_items(th.req_out, th.req_parts, th.req_think):
            facts[(day, se, sc, c)][4] += v * th.req_pout
        if fees:
            facts[(day, se, sc, WEB_FEES)][4] += fees
    if th.rec is not None:
        th.rec[7] = th.req_out
        th.rec[8] = th.req_think
        th.rec[9] += th.req_out * th.rec_pout + th.req_search * WEB_SEARCH_USD
        th.rec = None
    th.prev_out = th.req_out
    th.prev_parts = th.req_parts
    th.prev_think = th.req_think
    th.prev_pout = th.req_pout if th.req_gen is not None else 0.0
    th.req = None
    th.req_out = 0
    th.req_parts = []
    th.req_blocks = set()
    th.req_gen = None
    th.req_fresh = False
    th.req_pout = 0.0
    th.req_think = None
    th.req_search = 0


def local_day(ts):
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d")
    except (ValueError, AttributeError):
        return None


def user_parts(th, rec):
    msg = rec.get("message") or {}
    content = msg.get("content")
    meta = bool(rec.get("isMeta"))
    if rec.get("isCompactSummary"):
        return [(SUMMARY, content_chars(content), 1, "compaction summary", "summary")]

    def text_parts(text):
        head = text[:3000]
        m = SKILL_DIR_RE.search(head)
        if m:
            name = os.path.basename(m.group(1).rstrip("/"))
            return comp("Skills", name, "skill body"), name + " skill body", "skill"
        m = CMD_RE.search(head)
        if m:
            return comp("Conversation", "Slash commands", m.group(1).strip()), m.group(1).strip(), "prompt"
        if head.startswith("<local-command"):
            return LOCAL_OUT, "local command output", "other"
        if head.lstrip().startswith("<system-reminder>"):
            return REMINDERS, clip(re.sub(r"</?system-reminder>", " ", head[:400])), "reminder"
        return (META, clip(head[:400]), "other") if meta else (PROMPTS, clip(head[:400]), "prompt")

    out = []
    if isinstance(content, str):
        c, label, kind = text_parts(content)
        out.append((c, len(content), 1, label, kind))
    elif isinstance(content, list):
        for b in content:
            if not isinstance(b, dict):
                continue
            t = b.get("type")
            if t == "tool_result":
                tid = b.get("tool_use_id")
                out.append((th.tool_ids.get(tid, UNKNOWN_TOOL), content_chars(b.get("content")), 1,
                            th.tool_labels.get(tid, "?"), "tool output"))
            elif t == "text":
                txt = b.get("text") or ""
                c, label, kind = text_parts(txt)
                out.append((c, len(txt), 1, label, kind))
            elif t == "image":
                out.append((IMAGES, IMAGE_CHARS, 1, "image", "image"))
            else:
                out.append((META, content_chars([b]), 1, str(t), "other"))
    return out


TITLE_KEYS = {"custom-title": "customTitle", "ai-title": "aiTitle", "agent-name": "agentName"}


def session_title(s):
    """The session's name: a custom title first, then the generated title, then the agent name; never prompt text."""
    for typ in TITLE_KEYS:
        name = clip(s["names"].get(typ))
        if name:
            return name
    return "Untitled session " + s["id"][:8]


def session_meta(sid):
    s = sessions.get(sid)
    if s is None:
        s = {"id": sid, "names": {}, "cwd": "", "entry": "", "first": "", "last": "",
             "req": 0, "peak": 0, "startup": 0, "compactions": 0, "curve": [], "compact_at": [], "idx": len(sessions),
             "usd": 0.0, "by_model": defaultdict(lambda: [0.0, 0]), "cc": None, "reqs": []}
        sessions[sid] = s
    return s


CC_FIELDS = ("costUSD", "inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens",
             "webSearchRequests")


def cost_state(s, rec):
    """Keep the session's own largest running-cost record from Claude Code: usd and token counts per model."""
    total = rec.get("totalCostUSD")
    if rec.get("sessionId") != s["id"] or not isinstance(total, (int, float)):
        return
    if s["cc"] is not None and total <= s["cc"][0]:
        return
    per_model = {}
    for m, v in (rec.get("modelUsage") or {}).items():
        if isinstance(v, dict):
            per_model[m] = [float(v.get(k) or 0) for k in CC_FIELDS]
    s["cc"] = (total, per_model)


def process_file(path, sid, scope_name, is_main, cutoff):
    s = session_meta(sid)
    threads = {}

    def thread_for(rec):
        side = bool(rec.get("isSidechain")) and is_main
        key = "inline" if side else "main"
        th = threads.get(key)
        if th is None:
            sc = ix(scopes, scope_ix, "Subagent: (inline)" if side else scope_name)
            th = Thread(s["idx"], sc, is_main and not side, s)
            threads[key] = th
        return th

    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            qa["lines"] += 1
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                qa["bad_lines"] += 1
                continue
            if not isinstance(rec, dict):
                continue
            typ = rec.get("type")
            if typ in TITLE_KEYS:
                if is_main:
                    s["names"][typ] = rec.get(TITLE_KEYS[typ]) or s["names"].get(typ, "")
                continue
            if typ == "cost-state":
                if is_main:
                    cost_state(s, rec)
                continue
            if typ not in ("assistant", "user", "attachment", "system"):
                continue
            if is_main and not s["cwd"] and rec.get("cwd"):
                s["cwd"] = short(rec["cwd"])
            th = thread_for(rec)
            if typ == "system":
                if rec.get("subtype") == "compact_boundary":
                    close_request(th)
                    finalize(th, len(s["curve"]) - 1 if th.main else None)
                    th.compacted = True
                    th.pending = []
                    th.prev_out = 0
                    th.prev_parts = []
                    th.prev_think = None
                    th.prev_pout = 0.0
                    qa["compactions"] += 1
                    if th.main:
                        s["compactions"] += 1
                        s["compact_at"].append(len(s["curve"]))
                continue
            if typ == "attachment":
                att = rec.get("attachment") or {}
                if att.get("type") == "prompt_snapshot":
                    n = system_prompt_chars(att)
                    if n:
                        th.sys_chars = n
                    continue
                for c, ch in attachment_parts(att, rec.get("rendered"), "rendered" in rec):
                    th.pending.append((c, ch, 1, comps[c][2] or comps[c][1],
                                       "skill" if comps[c][0] == "Skills" else "attachment"))
                continue
            if typ == "user":
                th.pending.extend(user_parts(th, rec))
                continue
            # assistant
            qa["assistant_lines"] += 1
            msg = rec.get("message") or {}
            usage = msg.get("usage") or {}
            rid = rec.get("requestId") or msg.get("id")
            model = msg.get("model") or "?"
            if model == "<synthetic>" or not usage or not rid:
                qa["skipped_synthetic"] += 1
                continue
            inp = int(usage.get("input_tokens") or 0)
            cw = int(usage.get("cache_creation_input_tokens") or 0)
            cr = int(usage.get("cache_read_input_tokens") or 0)
            if rid != th.req:
                close_request(th)
                C = inp + cw + cr
                if C <= 0:
                    qa["skipped_zero_context"] += 1
                    continue
                ts = rec.get("timestamp") or ""
                day = local_day(ts)
                fresh = rid not in seen_requests
                counted = fresh and day is not None and (not cutoff or day >= cutoff)
                if not fresh:
                    qa["requests_copied"] += 1
                seen_requests.add(rid)
                te = epoch(ts)
                cw5, cw1 = cache_split(usage, cw)
                p = unit_prices(model, usage, C)
                if p is None:
                    qa["unpriced_requests"] += 1
                    in_usd = pr = pn = 0.0
                else:
                    in_usd = usage_cost(p, inp, cw5, cw1, cr, 0)
                    pr = p[3]
                    pn = (in_usd - cr * pr) / (C - cr) if C > cr else 0.0
                extra = refused_cost(usage, model) if fresh else 0.0
                if fresh:
                    s["usd"] += in_usd + extra
                    mu = s["by_model"][model]
                    mu[0] += in_usd + extra
                    mu[1] += C + int(usage.get("output_tokens") or 0)
                if counted and th.started and not th.compacted and C >= REBUILD_MIN and cw >= 0.5 * C:
                    r = rebuilds[(day, th.sess, th.scope)]
                    r[0] += 1
                    r[1] += cw
                    gap = te - th.last_ts if te and th.last_ts else None
                    if th.last_model and model != th.last_model:
                        r[2] += 1
                    elif gap is None or gap < 300:
                        r[3] += 1
                    elif gap < 3600:
                        r[4] += 1
                    else:
                        r[5] += 1
                    r[6] += cw1
                    if p:
                        r[7] += cw5 * (p[1] - p[3]) + cw1 * (p[2] - p[3])
                reset = not th.started or th.compacted
                step(th, C, cr, day, counted, len(s["curve"]) if th.main else None, te, pr, pn)
                if th.main:
                    # Detail record: time, model, context, cache read, cache write, 1-hour write, uncached, output,
                    # thinking, usd, flags, context changes by component, blocks that entered.
                    delta = [(c, v) for c, v in th.live.items() if reset or abs(v - th.prev_live.get(c, 0.0)) >= 0.5]
                    th.prev_live = dict(th.live)
                    th.rec = [te, ix(models, model_ix, model), C, cr, cw, cw1, inp, 0, None, in_usd + extra,
                              (1 if reset else 0) | (0 if fresh else 2), delta, th.added]
                    th.rec_pout = p[4] if p else 0.0
                    s["reqs"].append(th.rec)
                th.added = []
                th.last_ts = te
                th.last_model = model
                th.req = rid
                th.req_usage = (inp, cw, cr)
                th.req_out = int(usage.get("output_tokens") or 0)
                th.req_fresh = fresh
                th.req_pout = p[4] if p and fresh else 0.0
                th.req_think = thinking_tokens(usage)
                th.req_search = web_searches(usage)
                th.req_model = model
                if counted:
                    qa["requests"] += 1
                    days[day] = 1
                    m = ix(models, model_ix, model)
                    th.req_gen = (day, th.sess, th.scope, m)
                    g = gen[th.req_gen]
                    g[1] += 1
                    g[2] += C
                    g[3] += cr
                    g[4] += cw
                    g[5] += inp
                    g[6] += in_usd
                    g[8] += extra
                    g[10] += cw1
                    if extra:
                        facts[(day, th.sess, th.scope, REFUSED)][4] += extra
                if th.main:
                    s["curve"].append(C)
                    s["peak"] = max(s["peak"], C)
                    if not s["startup"]:
                        s["startup"] = C
                    if counted:
                        s["req"] += 1
                        s["first"] = s["first"] or ts
                        s["last"] = ts
                        s["entry"] = s["entry"] or rec.get("entrypoint") or ""
            else:
                if (inp, cw, cr) != th.req_usage:
                    qa["usage_mismatch_lines"] += 1
                out = int(usage.get("output_tokens") or 0)
                if out > th.req_out and th.req_fresh:
                    th.sref["by_model"][th.req_model][1] += out - th.req_out
                th.req_out = max(th.req_out, out)
                think = thinking_tokens(usage)
                if think is not None:
                    th.req_think = max(th.req_think or 0, think)
                th.req_search = max(th.req_search, web_searches(usage))
            for i, b in enumerate(msg.get("content") or []):
                if not isinstance(b, dict):
                    continue
                key = (rec.get("apiBlockIndex"), i) if rec.get("apiBlockIndex") is not None else (rec.get("uuid"), i)
                if key in th.req_blocks:
                    continue
                th.req_blocks.add(key)
                t = b.get("type")
                if t == "text":
                    txt = b.get("text") or ""
                    th.req_parts.append((ASSIST_TEXT, len(txt), clip(txt[:400]), "assistant text"))
                elif t == "tool_use":
                    c = tool_comp(b.get("name") or "?", b.get("input"))
                    label = tool_label(b.get("name") or "?", b.get("input"))
                    th.tool_ids[b.get("id")] = c
                    th.tool_labels[b.get("id")] = label
                    th.req_parts.append((c, jlen(b.get("input")), label, "tool call"))
                elif t not in ("thinking", "redacted_thinking"):
                    th.req_parts.append((comp("Built-in tools", "Server tools", t), jlen(b), str(t), "other"))
    for th in threads.values():
        close_request(th)
        finalize(th, len(s["curve"]) - 1 if th.main else None)


def first_ts(path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        for i, line in enumerate(fh):
            if i > 200:
                break
            m = re.search(r'"timestamp":"([^"]+)"', line)
            if m:
                return m.group(1)
    return "9999"


def downsample(curve, n=400):
    if len(curve) <= n:
        return [[i, v] for i, v in enumerate(curve)]
    step_ = len(curve) / n
    out = []
    for k in range(n):
        lo, hi = int(k * step_), max(int((k + 1) * step_), int(k * step_) + 1)
        j = max(range(lo, min(hi, len(curve))), key=lambda x: curve[x])
        out.append([j, curve[j]])
    if out[-1][0] != len(curve) - 1:
        out.append([len(curve) - 1, curve[-1]])
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--days", type=int, default=0, help="only count requests from the last N days (0 = all)")
    ap.add_argument("--out-dir", default="",
                    help="where to write report.html and data.js (default: $CLAUDE_PLUGIN_DATA, else ~/.cache/tokenhunt)")
    ap.add_argument("--open", action="store_true", help="open the report in the default browser")
    ap.add_argument("--json", default="", help="also write the report data as JSON")
    ap.add_argument("--verbose", action="store_true", help="print the run checks")
    ap.add_argument("--redact", action="store_true",
                    help="leave prompt, message and tool-argument text out of the report data")
    args = ap.parse_args()
    # Output files are owner-only, like the transcripts they copy.
    os.umask(0o077)
    out_dir = Path(args.out_dir or os.environ.get("CLAUDE_PLUGIN_DATA") or Path.home() / ".cache" / "tokenhunt").expanduser()
    cutoff = (datetime.now() - timedelta(days=args.days - 1)).strftime("%Y-%m-%d") if args.days else ""

    jobs = []
    for p in PROJECTS.rglob("*.jsonl"):
        rel = p.relative_to(PROJECTS).parts
        if len(rel) == 2:
            jobs.append((first_ts(p), p, p.stem, "Main thread", True))
            qa["files_main"] += 1
        elif len(rel) == 4 and rel[2] == "subagents":
            agent_type = "unknown"
            meta = p.with_suffix(".meta.json")
            if meta.exists():
                try:
                    agent_type = json.loads(meta.read_text()).get("agentType") or agent_type
                except (json.JSONDecodeError, OSError):
                    pass
            jobs.append((first_ts(p), p, rel[1], "Subagent: " + agent_type, False))
            qa["files_subagent"] += 1
        else:
            qa["files_skipped"] += 1
    jobs.sort(key=lambda j: j[0])
    for _, p, sid, scope_name, is_main in jobs:
        sc = ix(scopes, scope_ix, scope_name)
        process_file(p, sid, scopes[sc], is_main, cutoff)

    # Fold long detail tails, then resolve connector ids to their names.
    tot = defaultdict(float)
    for k, v in facts.items():
        tot[k[3]] += v[0]
    groups = defaultdict(list)
    for c, (cat, name, _) in enumerate(comps):
        groups[(cat, name)].append(c)
    remap = {}
    for (cat, name), cs in groups.items():
        cs.sort(key=lambda c: -tot[c])
        for i, c in enumerate(cs):
            remap[c] = (cat, name, comps[c][2] if i < DETAIL_KEEP else "(other)")

    def label(srv):
        if srv in server_names:
            return server_names[srv]
        return srv[:8] + " (connector)" if UUID_RE.match(srv) else srv

    def relabel(key):
        cat, name, det = key
        if cat == "MCP tools":
            name = label(name)
        elif name in ("MCP server instructions", "Deferred tool names") or (cat, name) == ("Built-in tools", "ToolSearch"):
            det = label(det)
        return (cat, name, det)

    out_comps, out_ix = [], {}
    merged = defaultdict(lambda: [0.0, 0.0, 0.0, 0, 0.0])
    for (d, se, sc, c), v in facts.items():
        nc = ix(out_comps, out_ix, relabel(remap[c]))
        m = merged[(d, se, sc, nc)]
        for i in range(5):
            m[i] += v[i]

    def micro(usd):
        return round(usd * 1e6)

    day_list = sorted(days)
    day_pos = {d: i for i, d in enumerate(day_list)}
    sess_list = sorted(sessions.values(), key=lambda s: s["idx"])
    fact_rows = [[day_pos[d], se, sc, c, round(v[0]), round(v[1]), round(v[2]), v[3], micro(v[4])]
                 for (d, se, sc, c), v in merged.items() if d in day_pos and (v[0] >= 0.5 or v[3] or v[4] >= 5e-7)]
    gen_rows = [[day_pos[d], se, sc, m, *v[:6], micro(v[6]), micro(v[7]), micro(v[8]), v[9], v[10]]
                for (d, se, sc, m), v in gen.items() if d in day_pos]

    def out_comp(c):
        return ix(out_comps, out_ix, relabel(remap[c]))

    def day_at(d):
        if d in day_pos:
            return day_pos[d]
        if not d or not day_list:
            return None
        return min(bisect.bisect_left(day_list, d), len(day_list) - 1)

    picked = {}
    for heap in list(by_day.values()) + list(by_comp.values()):
        for rec in heap:
            picked[rec[1]] = rec
    for heap in by_day_usd.values():
        for _, seq, rec in heap:
            picked[seq] = rec
    event_rows = []
    for cost, _, d, se, sc, c, kind, size, reqs, at, end, ts, text, usd in sorted(picked.values(), reverse=True):
        dp = day_at(d)
        if dp is not None:
            sens = is_sensitive(kind, c)
            event_rows.append([dp, se, sc, out_comp(c), KIND_IX[kind], round(size), reqs, round(cost), at, end, ts,
                               "" if sens and args.redact else text, int(sens), micro(usd)])
    big_m = defaultdict(lambda: [0, 0.0, 0.0, 0.0])
    for (d, se, sc, c), v in big.items():
        dp = day_at(d)
        if dp is not None:
            m = big_m[(dp, se, sc, out_comp(c))]
            for i in range(4):
                m[i] += v[i]
    big_rows = [[*k, v[0], round(v[1]), round(v[2]), micro(v[3])] for k, v in big_m.items()]
    rebuild_rows = [[day_pos[d], se, sc, *v[:7], micro(v[7])] for (d, se, sc), v in rebuilds.items() if d in day_pos]
    size_m = defaultdict(lambda: [0, 0.0, 0.0] + [0] * (len(SIZE_EDGES) + 1))
    for (d, se, sc, c), v in tool_sizes.items():
        if d in day_pos:
            m = size_m[(day_pos[d], se, sc, out_comp(c))]
            m[0] += v[0]
            m[1] += v[1]
            m[2] = max(m[2], v[2])
            for i in range(3, len(v)):
                m[i] += v[i]
    size_rows = [[*k, v[0], round(v[1]), round(v[2]), *v[3:]] for k, v in size_m.items()]
    item_base = sum(v[0] for k, v in facts.items() if k[3] not in NOT_ITEMS)
    qa["item_match"] = qa["item_tokens"] / item_base if item_base else 0
    item_usd = sum(v[4] for k, v in facts.items() if k[3] not in NOT_ITEMS | {REFUSED, WEB_FEES})
    qa["item_usd_match"] = qa["item_usd"] / item_usd if item_usd else 0
    qa["items_kept"] = len(event_rows)

    # Price check: Claude Code's own per-model token counts at this report's prices, against its own dollars. Its
    # counts don't split cache writes by duration, so the repriced figure is a range from all 5-minute to all 1-hour.
    check = defaultdict(lambda: [0.0, 0, 0.0, 0.0, 0.0, 0])  # model -> Claude Code usd, tokens, repriced low, high;
    # this report's usd and tokens for the same sessions
    check_sessions = 0
    for s in sess_list:
        if not s["cc"]:
            continue
        check_sessions += 1
        for m, (usd, i, o, r, w, web) in s["cc"][1].items():
            c = check[m]
            c[0] += usd
            c[1] += int(i + o + r + w)
            key = DATE_SUFFIX_RE.sub("", m)
            p = PRICES.get(key)
            if p:
                fees = web * WEB_SEARCH_USD * 1e6
                c[2] += (i * p[0] + w * p[1] + r * p[3] + o * p[4] + fees) / 1e6
                c[3] += (i * p[0] + w * p[2] + r * p[3] + o * p[4] + fees) / 1e6
        for m, (usd, tok) in s["by_model"].items():
            check[m][4] += usd
            check[m][5] += tok
    cost_check = {"sessions": check_sessions,
                  "models": {m: [round(v[0], 4), v[1], round(v[2], 4), round(v[3], 4), round(v[4], 4), v[5]]
                             for m, v in sorted(check.items())}}
    inside = [v for m, v in check.items() if v[0] and v[2] and DATE_SUFFIX_RE.sub("", m) not in LONG_PROMPT]
    qa["price_check_models_in_range"] = sum(1 for v in inside if v[2] * 0.99 <= v[0] <= v[3] * 1.01)
    qa["price_check_models"] = len(inside)
    qa["unpriced_models"] = ", ".join(sorted(unpriced))
    unattr = sum(v[0] for k, v in merged.items() if out_comps[k[3]][0] == "Unattributed")
    all_ctx = sum(v[0] for v in merged.values())
    totals = [sum(g[i] for g in gen.values()) for i in range(9)]
    fact_usd = sum(v[4] for v in merged.values())
    qa.update({
        "unattributed_share": unattr / all_ctx if all_ctx else 0,
        "calibration_chars_per_token": statistics.median(calib) if calib else None,
        "calibration_samples": len(calib),
        "total_output": totals[0], "total_requests": totals[1], "total_context": totals[2],
        "total_cache_read": totals[3], "total_cache_write": totals[4], "total_input": totals[5],
        "total_usd": totals[6] + totals[7] + totals[8],
        "usd_match": fact_usd / (totals[6] + totals[7] + totals[8]) if totals[6] + totals[7] + totals[8] else 0,
    })
    data = {
        "generated": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source": short(str(PROJECTS)),
        "script": short(str(Path(__file__).resolve())),
        "params": {"cpt": CPT, "image_chars": IMAGE_CHARS, "tool_ref_chars": TOOL_REF_CHARS, "cap": CAP,
                   "detail_keep": DETAIL_KEEP, "days": args.days, "big_tokens": BIG_TOKENS, "rebuild_min": REBUILD_MIN,
                   "events_per_day": EVENTS_PER_DAY, "events_per_comp": EVENTS_PER_COMP},
        "days": day_list,
        "comps": [list(c) for c in out_comps],
        "scopes": scopes,
        "models": models,
        "sessions": [{
            "id": s["id"], "title": session_title(s),
            "project": s["cwd"] or "(unknown)", "entry": s["entry"] or "(subagent only)",
            "first": s["first"], "last": s["last"], "req": s["req"], "peak": s["peak"], "startup": s["startup"],
            "compactions": s["compactions"], "curve": downsample(s["curve"]), "compact_at": s["compact_at"],
            "curve_len": len(s["curve"]), "detail": 1 if s["reqs"] else 0,
        } for s in sess_list],
        "facts": fact_rows,
        "gen": gen_rows,
        "kinds": KINDS,
        "events": event_rows,
        "big": big_rows,
        "rebuilds": rebuild_rows,
        "sizes": size_rows,
        "size_edges": SIZE_EDGES,
        "pricing": {"url": PRICES_URL, "date": PRICES_DATE, "per_mtok": PRICES,
                    "long_prompt": LONG_PROMPT, "fast": FAST, "us_only": US_ONLY, "web_search": WEB_SEARCH_USD,
                    "unpriced": sorted(unpriced)},
        "cost_check": cost_check,
        "redacted": args.redact,
        "qa": dict(qa),
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    # Session files first: they can add output components.
    write_details(out_dir / "sessions", sess_list, out_comp, args.redact, data["generated"])
    data["comps"] = [list(c) for c in out_comps]
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    write_private(out_dir / "data.js", "window.USAGE_DATA = " + payload + ";\n")
    report = out_dir / "report.html"
    shutil.copyfile(HERE / "report.html", report)
    os.chmod(report, 0o600)
    if args.json:
        write_private(Path(args.json), json.dumps(data, ensure_ascii=False))

    recent = (datetime.now() - timedelta(days=29)).strftime("%Y-%m-%d")
    by = defaultdict(float)
    by_usd = defaultdict(float)
    for (d, _, _, c), v in merged.items():
        if d >= recent:
            cat, name, _ = out_comps[c]
            by[f"{name} ({cat})"] += v[0]
            by_usd[f"{name} ({cat})"] += v[4]
    ctx30 = sum(by.values())
    usd30 = sum(by_usd.values())
    req30 = sum(v[1] for k, v in gen.items() if k[0] >= recent)
    out30 = sum(v[0] for k, v in gen.items() if k[0] >= recent)
    top = sorted(by.items(), key=lambda kv: -kv[1])[:5]
    top_usd = sorted(by_usd.items(), key=lambda kv: -kv[1])[:5]
    print(f"Report: {report}")
    print(f"Last 30 days: {req30:,} requests, {human(ctx30)} context tokens, {human(out30)} output tokens, "
          f"${usd30:,.2f} at API list prices")
    if usd30:
        print("Top cost: " + "; ".join(f"{k} ${v:,.2f} ({v / usd30:.0%})" for k, v in top_usd))
    if ctx30:
        print("Top context consumers: " + "; ".join(f"{k} {v / ctx30:.0%}" for k, v in top))
    if args.verbose:
        print(json.dumps({k: (round(v, 4) if isinstance(v, float) else v) for k, v in sorted(qa.items())}))
    if args.open:
        webbrowser.open(report.as_uri())


def write_private(path, text):
    """Write text readable by the owner only, also when the file already exists."""
    path.write_text(text, encoding="utf-8")
    os.chmod(path, 0o600)


def write_details(sdir, sess_list, out_comp, redact, run):
    """Write one script per session with its main-thread requests, for the session explorer.

    Each file holds the session id and the run's generated time, so the page can tell it belongs to its data.js.
    Each request: [time, model, context, cache read, cache write, 1-hour write, uncached input, output, thinking (or -1),
    micro-USD, flags (1 = context restarted, 2 = copied from an earlier transcript), changed components as
    [comp, tokens, ...], largest blocks that entered as [comp, kind, tokens, label, hidden by default], blocks entered].
    """
    sdir.mkdir(parents=True, exist_ok=True)
    os.chmod(sdir, 0o700)
    for old in sdir.glob("s*.js"):
        if re.fullmatch(r"s\d+\.js", old.name):
            old.unlink()
    for s in sess_list:
        if not s["reqs"]:
            continue
        rows = []
        cur, prev = {}, {}
        for te, m, C, cr, cw, cw1, inp, out, think, usd, flags, delta, added in s["reqs"]:
            if flags & 1:
                cur, prev = {}, {}
            cur.update(delta)
            mapped = defaultdict(float)
            for c, v in cur.items():
                mapped[out_comp(c)] += v
            now = {c: round(v) for c, v in mapped.items() if round(v) > 0}
            changes = []
            for c in sorted(set(now) | set(prev)):
                if now.get(c, 0) != prev.get(c, 0):
                    changes += [c, now.get(c, 0)]
            prev = now
            top = sorted(added, key=lambda a: -a[3])[:ADDED_KEEP]
            blocks = []
            for c, label, kind, v in top:
                sens = is_sensitive(kind, c)
                blocks.append([out_comp(c), KIND_IX[kind], round(v), "" if sens and redact else clip(label)[:80],
                               int(sens)])
            rows.append([te, m, C, cr, cw, cw1, inp, out, -1 if think is None else think, round(usd * 1e6), flags,
                         changes, blocks, len(added)])
        payload = json.dumps({"id": s["id"], "run": run, "compact_at": s["compact_at"], "reqs": rows},
                             ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
        write_private(sdir / f"s{s['idx']}.js",
                      f"(window.TH_DETAIL = window.TH_DETAIL || {{}})[{s['idx']}] = {payload};\n")


def human(n):
    for div, unit in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(n) >= div:
            return f"{n / div:.1f}{unit}"
    return str(round(n))


if __name__ == "__main__":
    main()

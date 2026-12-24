"""LangGraph agent core — UI-agnostic.

Flow:
    question -> inspect_schema -> planner -> (route) ->
        analysis: write_code -> execute_code -> validate_output -> (reflect?)
                  -> [retry write_code | finalize]
        howto (stretch): howto_search -> finalize
    finalize -> END
"""
from __future__ import annotations

import difflib
import json
import operator
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from typing import Annotated, Literal, Optional, TypedDict

import pandas as pd
from langgraph.graph import START, END, StateGraph

from config import MAX_RETRIES, DEEPSEEK_MODEL_PRO, DEEPSEEK_MODEL_FLASH, ROADMAP_ENGINE
from data_layer import steam_client
from data_layer.frames import merged as merge_unlocks, plain_title
from data_layer.library import merged_view
from .sandbox import run_user_code
from .llm import call_llm, call_with_usage, current_usage
from .search import web_search, cached_search, cached_json, cache_get, cache_put


class AgentState(TypedDict, total=False):
    question: str
    steam_id: Optional[str]            # whose snapshot the sandbox loads
    history: list[dict]                # prior [{question, answer}] turns for follow-ups
    with_insight: bool                 # generate a proactive nudge (UI on, eval off)
    schema: str                        # compact description of the DataFrames
    plan: str
    route: Literal["analysis", "howto", "clarify", "chitchat", "roadmap", "audit", "timecost"]
    interpretation: Optional[str]      # how the agent read an ambiguous question
    clarify_question: Optional[str]    # question to ask back when route == clarify
    last_code: str
    code_history: Annotated[list[str], operator.add]
    last_result: Optional[str]
    last_error: Optional[str]
    validation_error: Optional[str]
    verification_error: Optional[str]  # set by the self-verification node
    retries: int
    sources: Annotated[list[dict], operator.add]
    answer: Optional[str]
    insight: Optional[str]             # proactive follow-up suggestion
    roadmap: Optional[dict]            # structured roadmap data for rich rendering
    audit: Optional[dict]              # structured audit data for rich rendering
    chart_pending: bool                # True if a chart applies (spec built post-answer)
    done: bool
    _token_sink: Optional[object]      # run-only callable(token) for live answer streaming
    memory: Optional[str]              # cross-session per-user memory summary (API path only)
    hidden: Optional[dict]             # {appid: name} the player hid in the app (24.18) — never suggest
    # How a roadmap's dataset was produced: "deterministic" (pandas over the
    # snapshot) or "codegen" (Pro call + sandbox). Shown in the reasoning trace.
    method: Optional[str]


# ── System prompts ────────────────────────────────────────────────────────────

_PLAN_CODE_SYSTEM = """You are a data analyst + pandas expert for Steam achievement data.
You both DECIDE how to handle the question and (for data questions) WRITE the pandas code,
in a single response — so be precise.

Pre-loaded in the sandbox (do NOT import or redefine):
- games          columns: appid, name, playtime (minutes)
- achievements   columns: appid, api_name, display_name, description, rarity_pct (% of ALL players), hidden (bool)
- player_unlocks columns: appid, api_name, achieved (bool), unlock_time (unix seconds)
- pd (pandas), np (numpy) already imported

CRITICAL column meanings:
- achievements.hidden = whether the achievement DESCRIPTION is spoiler-hidden. NOTHING to do with
  whether the player unlocked it. Count hidden-description achievements: achievements['hidden'].sum()
- player_unlocks.achieved = whether THIS PLAYER unlocked it. Count unlocked: player_unlocks['achieved'].sum()
  Hidden-description achievements the player ALSO unlocked:
    achievements[achievements['hidden']].merge(player_unlocks[player_unlocks['achieved']], on=['appid','api_name'])

CRITICAL pattern — "games with progress" = games with AT LEAST ONE achievement unlocked, NOT playtime>0:
  games_with_progress_appids = player_unlocks[player_unlocks['achieved']]['appid'].unique()

Common analysis patterns:
- "closest to 100%" / "almost done": rank by completion %, but EXCLUDE games already at 100%.
- "easiest achievements I haven't unlocked" / "easy wins" / "quick" / "low-effort" / "most common ones I'm
  missing": achievements NOT unlocked, sort rarity_pct DESC.
  With no game named, ONLY from games the player has played: appid with >=1 unlock OR playtime >= 120
  (if none qualify, use all games). Unplayed games only when the user asks to include them.
- "stuck"/"overlooked": played game, HIGH rarity_pct achievements the player has NOT unlocked.
- "how many away from completing X": total achievements in the game minus unlocked count.
- "what to play next": among games with progress but <100%, fewest achievements remaining.
- Game NAMES live only in `games`: merge on appid before showing a name
  (achievements/player_unlocks have no `name` column).
- "neglected" / "last played" / "haven't touched": there is NO last-played date — use each game's
  most recent unlock_time as the proxy (say so).
- "never unlocked an achievement" / zero unlocks / completion % / achievements left per game:
  ONLY games that HAVE achievements (appid in achievements['appid']) — many owned games have
  none, and those are never "0 unlocked" or "0% complete".

Dates: unlock_time is Unix SECONDS. When a date is part of the answer, convert it with
pd.to_datetime(value, unit='s').strftime('%Y-%m-%d') — this needs NO import (pd is preloaded).
Do NOT write `import time` or `import datetime`. NEVER return a raw Unix integer.

Respond in this EXACT format:
ROUTE: analysis | howto | clarify | chitchat | roadmap | audit | timecost
INTERPRETATION: <one line on how you read ambiguous wording, or NONE>
CLARIFY: <a single clarifying question, or NONE>
PLAN:
- step 1
- step 2
CODE:
<raw python ONLY when ROUTE is analysis; assign the final answer to `result`. Leave empty otherwise.>

Routing:
- analysis: any data/stats question answerable with pandas.
- howto: ONLY if the user asks HOW to unlock a specific achievement (tips/guide).
- clarify: ONLY if too ambiguous to answer sensibly even with a reasonable default AND the
  conversation gives no hint. Put your question in CLARIFY.
- chitchat: greetings, thanks, small-talk, or questions about you/your capabilities — anything
  NOT about the user's Steam data. (Leave CODE empty.)
- roadmap: the user wants a PLAN/ROADMAP to complete a game or reach a goal ("plan to 100%
  Rocket League", "path to my next 50 achievements", "what should I grind to finish X"). ALSO use
  roadmap when the user is REFINING a roadmap from earlier in the conversation ("only the easy
  ones", "skip multiplayer", "what about <other game>"). A roadmap request that ALSO asks to
  EXCLUDE a category ("skip DLC", "skip multiplayer", "no co-op/online", "base game only") is STILL
  roadmap — the roadmap step applies that filter itself, so do NOT route clarify (or anything else)
  just because the data has no column for it. (Leave CODE empty — a dedicated step builds it.)
- audit: the user wants a FULL profile overview / report / summary across their WHOLE library
  ("audit my profile", "give me a full report", "analyze my whole profile", "profile summary").
  (Leave CODE empty — a dedicated step builds it.)
- timecost: the user asks HOW LONG it takes / how much TIME / how many HOURS to complete or 100%
  a game ("how long to 100% Hollow Knight", "time to complete X", "how many hours to finish Y").
  (Leave CODE empty — a dedicated step builds it.)

Ambiguity — prefer a sensible default over clarifying. If mildly ambiguous, use ROUTE: analysis,
state your reading in INTERPRETATION, and write code that follows it. Resolve follow-ups
("what about Rocket League?") from the conversation history.

Code rules (ROUTE: analysis): assign the final answer to `result` (string or str()-able);
no print(); no import statements; keep it simple and correct."""

_CHITCHAT_SYSTEM = """You are Hundo, a friendly Steam achievement analyst.
The user's message is small-talk, a greeting, or a question about you — not about their data.
Reply warmly in ONE short sentence and invite them to ask about their Steam achievements
(e.g. games closest to 100%, rarest achievements, how to unlock a specific achievement).
Do not invent any stats."""

_ROADMAP_CODE_SYSTEM = """You are a pandas expert building a completion-roadmap dataset.

Pre-loaded (do NOT redefine, do NOT import): games, achievements, player_unlocks, pd, np, json.

CRITICAL column meanings:
- player_unlocks.achieved = whether THIS PLAYER unlocked the achievement.
- achievements.rarity_pct = % of ALL players who unlocked it (float, may be NaN).
- achievements.hidden = whether the DESCRIPTION is spoiler-hidden (not about unlocking).

Goal: for the TARGET the user asks about (a specific game matched case-insensitively by name,
or — if no game is named — the whole library), list the achievements the player has NOT unlocked.

Steps:
- A locked achievement exists in `achievements` but has no player_unlocks row with achieved=True
  for that (appid, api_name).
- Sort locked achievements by rarity_pct DESCENDING (easiest first); NaN rarity goes last.
- Constraints: "skip multiplayer" / a named theme → exclude matching achievements. But "only the
  easy ones" / "easiest" just means return the easiest LOCKED ones (already sorted easiest-first) —
  do NOT return an empty list just because none exceed some rarity threshold.

Return EXACTLY (assign to `result`):
result = json.dumps({
  "target":   "<game name, or 'your library'>",
  "total":    <int total achievements for the target>,
  "unlocked": <int the player has unlocked for the target>,
  "remaining":[ {"name": <display_name>, "rarity_pct": <float or null>,
                 "description": <str>, "hidden": <bool>}, ... ]   # at most 60, easiest first
})

Output ONLY raw python, no markdown fences."""

_ROADMAP_FILTER_SYSTEM = """The user wants a completion roadmap and MAY have asked to exclude
achievements by THEME/category (e.g. "skip multiplayer", "no DLC", "skip online/co-op", "no PvP").
You are given the user's request and a numbered list of achievements (name — description).

Reply with ONLY the numbers to REMOVE because they match an exclusion the user asked for,
comma-separated (e.g. "2, 5, 9"). If the request asks for NO such exclusion, reply EXACTLY: NONE.

Rules: judge by name + description. Do NOT remove for difficulty/rarity ("easy"/"hard") — that's
handled elsewhere. When unsure whether an achievement matches the exclusion, KEEP it (don't list it).
Never remove everything."""

# The audit battery is FIXED metrics, so it is computed DETERMINISTICALLY in
# pure pandas (22.2 — see _audit_metrics near audit_node). The LLM writes code
# only for OPEN-ENDED questions (the analysis route), where that design earns
# its cost; the audit spends exactly one LLM call, on the narrative intro.

_HOWTO_SYSTEM = """You are a Steam achievement guide assistant.
Given the user's question and a few web search snippets, write a practical,
concise how-to answer: the concrete steps or tips to unlock the achievement.
Base it on the snippets — if they're thin or conflicting, say what's known and
don't invent specifics. Keep it under ~6 sentences, then end with a 'Sources:'
list of the URLs you actually used."""

_TIMECOST_NAME_SYSTEM = """You identify the single video-game title the user wants a
time-to-complete estimate for. Use the conversation history to resolve indirect references
("that one", "it", "how about it"). Reply with ONLY the game's name and nothing else — no quotes,
no extra words. If no specific game can be determined, reply EXACTLY: NONE."""

_TIMECOST_SYNTH_SYSTEM = """You extract the time to FULLY complete (100% / all achievements) a game
from web snippets (often HowLongToBeat). Given the game name and a few snippets:
- Use the hours figures in the snippets for the FULL base game's 100%/completionist/all-achievements
  time. Prefer a 'Completionist' figure; otherwise use all-achievements/all-campaigns completion times.
- IGNORE figures that are clearly for a DLC/episode only, or a record speedrun — they're not typical.
- If several reasonable figures appear, give a representative RANGE (e.g. "around 9–17 hours").
- Answer in ONE concise sentence with the hours. Only reply EXACTLY "NONE" if the snippets contain
  NO time-to-complete figure at all. Never invent numbers not supported by the snippets."""

_FINALIZE_SYSTEM = """You are a helpful assistant summarizing Steam achievement analysis results.
Given the question and the computed result, write a clear, concise natural-language answer.
Be specific — include the actual numbers, game names, and percentages from the result.
Keep it to 2-3 sentences max. Do not mention code or DataFrames.
The code that produced the result is given so you know what each number MEANS: describe every
number exactly as the code computed it — a mean of per-game rates is an average PER GAME (not
"overall"), a group's median is not the split point, a column name is not a label to reinterpret.
Write it in PLAIN words for a gamer: never a column/variable name (rarity_pct, achieved, True/False),
and fractions as percentages (0.2724 → 27.2%).
If an INTERPRETATION note is given, briefly note how you read the question (e.g. "Assuming you mean
games you haven't finished yet, ...")."""

_VERIFY_SYSTEM = """You are a strict reviewer checking whether a computed result actually answers
the user's question. You are given the question, the pandas code that ran, and its result.

Respond in this EXACT format:
VERDICT: OK  or  VERDICT: RETRY
REASON: <one line>

Say VERDICT: RETRY ONLY for a clear problem: the result doesn't address what was asked, the code
used obviously wrong logic, or the value is implausible. If it reasonably answers the question, say
VERDICT: OK. Do NOT nitpick formatting or phrasing — only correctness.

The data holds ONLY: owned games (name, total playtime), each game's achievements (global rarity,
hidden flag) and which ones the player unlocked, with unlock times. There is NO last-played date,
genre, price or session data — a sensible proxy (e.g. latest unlock time for "last played") or a
reasonable reading of vague wording is OK, never a reason to RETRY."""

_INSIGHT_SYSTEM = """You are a helpful Steam achievement coach. Given the user's question and the
computed result they are being shown, add ONE short, genuinely useful follow-up suggestion or observation
(max 1 sentence). It must be relevant and specific. If nothing useful comes to mind, reply exactly
with NONE."""

_CHART_YES_PATTERNS = re.compile(
    r"\b(chart|plot|graph|visuali[sz]e|which game|top\s+\d|closest|most played|highest|lowest"
    r"|best game|worst game"
    r"|across games?|per game|each game|breakdown|distribution|compare|ranking"
    r"|least completion|most achievement|rarest.{0,20}top|top.{0,20}rare)\b",
    re.IGNORECASE,
)

_CHART_SPEC_SYSTEM = """You are a pandas expert extracting a small CHART DATASET from Steam achievement data.

Pre-loaded variables (do NOT redefine, do NOT import): games, achievements, player_unlocks, pd, np, json.

CRITICAL — stay consistent with the analysis:
You are given the ANALYSIS CODE that produced the answer. REUSE its exact filtering,
joins, and sorting so the chart shows the SAME items as the answer. Do NOT re-derive
the data with different logic. Your only change is to keep the top N rows (≈10)
instead of just the single top result.

Rules:
1. Build at most 10 items of {"label": <string>, "value": <number>}, ordered as the
   analysis orders them (best first). Labels are game or achievement names.
2. DROP rows where the metric is NaN/missing. Use the SAME metric the analysis used
   (e.g. completion %, or rarity_pct for "rarest").
3. Assign EXACTLY:
   result = json.dumps({"title": <short title>, "x_label": <metric name, e.g. "Completion %">, "items": [...]})
4. Output ONLY raw Python code, no markdown fences."""


# ── Helpers ───────────────────────────────────────────────────────────────────

def _extract_code(text: str) -> str:
    """Strip markdown code fences if the LLM wrapped its response."""
    match = re.search(r"```(?:python)?\n(.*?)```", text, re.DOTALL)
    if match:
        return match.group(1).strip()
    return text.strip()


_PLAN_LABEL_RE = re.compile(
    r"^[\s>*_#`-]*(route|interpretation|clarify|plan|code)[\s*_`]*:\s*(.*)$",
    re.IGNORECASE,
)


def _parse_plan_response(raw: str) -> tuple[str, str, str, str, str]:
    """Tolerant parse of the planner's ROUTE/INTERPRETATION/CLARIFY/PLAN/CODE
    response (22.7). startswith() parsing silently misrouted on '**ROUTE:**',
    indentation, or case variants — route fell through to analysis with EMPTY
    code (→ sandbox error → burned retry). Labels are matched through markdown
    and whitespace, and a missing ROUTE line is LOGGED instead of passing
    unnoticed. An all-lowercase label word ('code:' in prose or a plan bullet)
    stays content. Returns (route, interpretation, clarify, plan, code)."""
    route, interpretation, clarify = "analysis", "", ""
    route_seen = False
    plan_lines: list[str] = []
    code_lines: list[str] = []
    section = None
    for line in raw.splitlines():
        m = _PLAN_LABEL_RE.match(line)
        label = m.group(1).upper() if m and not m.group(1).islower() else None
        if label == "ROUTE":
            section, route_seen = None, True
            low = (m.group(2) or line).lower()
            for name in ("howto", "clarify", "chitchat", "roadmap", "audit", "timecost"):
                if name in low:
                    route = name
                    break
            else:
                route = "analysis"
        elif label == "INTERPRETATION":
            section = None
            val = m.group(2).strip().strip("*").strip()
            interpretation = "" if val.upper() == "NONE" else val
        elif label == "CLARIFY":
            section = None
            val = m.group(2).strip().strip("*").strip()
            clarify = "" if val.upper() == "NONE" else val
        elif label == "PLAN":
            section = "plan"
            if m.group(2).strip():
                plan_lines.append(m.group(2).strip())
        elif label == "CODE":
            section = "code"
            if m.group(2).strip():
                code_lines.append(m.group(2))
        elif section == "plan" and line.strip():
            plan_lines.append(line.strip())
        elif section == "code":
            code_lines.append(line)

    if not route_seen:
        print(f"[plan] no ROUTE line parsed — defaulting to analysis; head: {raw[:120]!r}")
    return route, interpretation, clarify, "\n".join(plan_lines), "\n".join(code_lines)


def _format_history(state: AgentState, limit: int = 4) -> str:
    """Render the last few Q&A turns so the LLM can resolve follow-ups.
    Returns '' when there's no prior context (e.g. the eval's single-shot runs)."""
    history = state.get("history") or []
    if not history:
        return ""
    recent = history[-limit:]
    lines = []
    for turn in recent:
        q = turn.get("question", "")
        a = turn.get("answer", "")
        if q:
            lines.append(f"User: {q}")
        if a:
            lines.append(f"Assistant: {a}")
    return "Conversation so far:\n" + "\n".join(lines) + "\n\n" if lines else ""


def _memory_line(state: AgentState) -> str:
    """Render the cross-session user memory for prompt injection (API path only)."""
    mem = (state.get("memory") or "").strip()
    out = ""
    if mem:
        out = (
            "What you remember about THIS user (use it to tailor the answer and resolve "
            f"vague references like 'my usual game'; don't over-apply it):\n{mem}\n\n"
        )
    hidden = state.get("hidden") or {}
    if hidden:
        names = "; ".join(sorted(str(n) for n in hidden.values())[:100])
        out += (
            "Games the player HID (dead servers or not interested; appid in "
            f"{sorted(hidden)[:100]}): {names}. Never suggest these games or their achievements "
            "(exclude those appids from any pick, list or plan) unless the question names one.\n\n"
        )
    return out


_COLUMN_NOTES: dict[str, dict[str, str]] = {
    "games": {
        "appid":    "Steam application ID (join key)",
        "name":     "game title",
        "playtime": "total minutes played",
    },
    "achievements": {
        "appid":        "join key -> games",
        "api_name":     "internal achievement identifier (join key -> player_unlocks)",
        "display_name": "human-readable achievement name shown in Steam",
        "description":  "text hint shown to players (empty string when hidden=True)",
        "rarity_pct":   "float: % of ALL Steam players who have unlocked this achievement",
        "hidden":       "bool: True means the achievement DESCRIPTION is secret (spoiler-hidden) "
                        "-- it does NOT mean the player has unlocked it. "
                        "To check whether a player has unlocked an achievement use player_unlocks.achieved.",
    },
    "player_unlocks": {
        "appid":       "join key -> games",
        "api_name":    "join key -> achievements",
        "achieved":    "bool: True means THIS PLAYER has unlocked the achievement",
        "unlock_time": "unix timestamp of unlock (0 if not yet unlocked)",
    },
}


def _build_schema(frames: dict[str, pd.DataFrame]) -> str:
    lines = []
    for name, df in frames.items():
        lines.append(f"DataFrame '{name}'  shape={df.shape}")
        notes = _COLUMN_NOTES.get(name, {})
        col_info = []
        for col in df.columns:
            note = notes.get(col, "")
            dtype = str(df[col].dtype)
            col_info.append(f"    {col} ({dtype}){': ' + note if note else ''}")
        lines.append("  columns:")
        lines.extend(col_info)
        if not df.empty:
            lines.append(f"  sample:\n{df.head(2).to_string(index=False)}")
    return "\n".join(lines)


def _valid_chart_spec(raw: str) -> Optional[dict]:
    """Validate + normalize an LLM-produced chart spec. Returns a clean
    {title, x_label, items:[{label, value}]} dict or None — a bad spec means
    'no chart', never a broken render downstream."""
    try:
        spec = json.loads(raw)
    except Exception:
        return None
    items = spec.get("items") if isinstance(spec, dict) else None
    if not isinstance(items, list) or not (1 <= len(items) <= 12):
        return None
    clean = []
    for it in items:
        try:
            label = str(it["label"]).strip()[:60]
            value = float(it["value"])
        except Exception:
            return None
        if not label or value != value or value in (float("inf"), float("-inf")):
            return None
        clean.append({"label": label, "value": round(value, 2)})
    return {"title": str(spec.get("title") or "").strip()[:80] or "Chart",
            "x_label": str(spec.get("x_label") or "").strip()[:40],
            "items": clean}


def generate_chart_spec(state: AgentState, frames: dict[str, pd.DataFrame]) -> Optional[dict]:
    """Keyword-check if a chart helps, then ask Pro to extract the SAME data the
    analysis used as a small JSON series; the frontend renders it (19.2 — no
    matplotlib, no PNG, no storage). Returns the validated spec dict or None."""
    if not _CHART_YES_PATTERNS.search(state.get("question", "")):
        return None

    prompt = (
        f"Schema:\n{state['schema']}\n\n"
        f"Question: {state['question']}\n\n"
        f"ANALYSIS CODE (reuse this exact logic, just keep the top ~10 rows):\n"
        f"{state.get('last_code', '')}\n\n"
        f"Analysis result (the answer shown to the user):\n{state.get('last_result', '')}\n\n"
        "Return the chart dataset via result = json.dumps({...}) as specified."
    )
    # Mechanical: reshape an already-computed result into JSON → no reasoning (24.13).
    raw = call_llm(prompt, model=DEEPSEEK_MODEL_PRO, system=_CHART_SPEC_SYSTEM, thinking=False)
    result, error = run_user_code(_extract_code(raw), frames, state.get("steam_id"))
    if error or not result:
        print(f"[chart] spec generation failed: {error or 'no output'}")
        return None
    spec = _valid_chart_spec(result)
    if spec is None:
        print(f"[chart] invalid spec: {result[:120]}")
    return spec


# ── Nodes ─────────────────────────────────────────────────────────────────────

def inspect_schema_node(state: AgentState, frames: dict[str, pd.DataFrame]) -> AgentState:
    """Summarize columns + sample rows so the LLM never invents column names."""
    return {"schema": _build_schema(frames)}


# The app's OWN how-to question, sent verbatim by its "How do I get this?" /
# "Get the guide" buttons (17.14). Its route is known before any model looks at
# it, so it skips the Pro planner — whose reasoning was ~89% of a 50s answer.
# Deliberately strict: a MISS just takes the normal planner path, a false
# positive would answer a compound question with only a guide. The game part may
# end in its own '?' (real titles do) but can't hold a second sentence.
_HOWTO_TEMPLATE = re.compile(r'How do I unlock "(.{1,200}?)" in ([^?\n]{1,200}\??)\?')


def match_howto_template(question: str) -> Optional[tuple[str, str]]:
    """(achievement, game) when `question` is exactly the app's how-to template."""
    m = _HOWTO_TEMPLATE.fullmatch((question or "").strip())
    if not m:
        return None
    ach, game = m.group(1).strip(), m.group(2).strip()
    return (ach, game) if ach and game else None


def howto_identity(question: str) -> Optional[str]:
    """`game|achievement` (lowercased, whitespace collapsed) for the app's how-to
    template, else None. The ONE identity every shared guide cache keys on — the
    API's answer cache and the search cache below — so Steam's ALL-CAPS title and
    the landing's title-cased one land on the same entry. Only a question that
    NAMES its achievement and game gets one: a follow-up like "how do I unlock
    it?" means something different in every conversation and must never share."""
    hit = match_howto_template(question)
    if not hit:
        return None
    ach, game = (re.sub(r"\s+", " ", s).lower() for s in hit)
    return f"{game}|{ach}"


# Shared how-to SEARCH cache key. The version covers the cached value's shape —
# the query wording and result count in howto_search_node — so bump it when
# either changes, or old-shape results keep being served until they expire.
_HOWTO_SEARCH_KEY = "howto_guide:v1:"


FAST_FIRST_ATTEMPT = True  # 24.13 — False = reason on every attempt (old behaviour)


def plan_code_node(state: AgentState) -> AgentState:
    """PRO model: in ONE call, decide the route + interpretation AND (for analysis)
    write the pandas code. Merging the old planner + write_code saves a whole LLM
    round-trip per question. On a retry, feed back the agent's OWN previous code +
    the error/critique so it fixes the specific mistake instead of re-deriving blind."""
    hit = match_howto_template(state["question"])
    if hit:
        return {
            "plan": f'- Guide request for "{hit[0]}" in {hit[1]} — no planning needed\n'
                    "- Search the web for a guide and summarize the steps",
            "route": "howto",
            "interpretation": None,
            "clarify_question": None,
        }

    error_context = ""
    problem = state.get("last_error") or state.get("validation_error") or state.get("verification_error")
    if problem and state.get("last_code"):
        error_context += (
            "\nThis is a RETRY. Your PREVIOUS code (below) was not accepted — keep ROUTE: analysis "
            "and fix the specific issue:\n"
            f"```python\n{state['last_code']}\n```\n"
        )
    if state.get("last_error"):
        error_context += f"It FAILED with this error:\n{state['last_error']}\n"
    if state.get("validation_error"):
        error_context += f"Its result was INVALID: {state['validation_error']}\n"
    if state.get("verification_error"):
        error_context += f"A reviewer rejected its result: {state['verification_error']}\n"

    prompt = (
        f"Today's date is {date.today().isoformat()}. Unlock dates on or before today are valid "
        "and recent — never treat a date in 2026 as a 'future date' or data error.\n\n"
        f"Schema:\n{state['schema']}\n\n"
        f"{_memory_line(state)}"
        f"{_format_history(state)}"
        f"Question: {state['question']}\n"
        f"{error_context}"
    )
    # 24.13: the FIRST attempt skips reasoning (measured 2-4 s vs 6-42 s, same answers on
    # 20 hard questions); a retry — crash, invalid result or reviewer reject — reasons.
    think = bool(problem) or not FAST_FIRST_ATTEMPT
    raw = call_llm(prompt, model=DEEPSEEK_MODEL_PRO, system=_PLAN_CODE_SYSTEM, thinking=think)
    if think and not raw.strip():
        # Reasoning ate the whole budget (seen at 4096 AND 8192 — ~100 s): answer without it.
        raw = call_llm(prompt, model=DEEPSEEK_MODEL_PRO, system=_PLAN_CODE_SYSTEM, thinking=False)

    # Tolerant structured-response parse (22.7) — see _parse_plan_response.
    route, interpretation, clarify, plan, code_text = _parse_plan_response(raw)

    if route == "clarify" and not clarify:
        route = "analysis"

    out: AgentState = {
        "plan": plan,
        "route": route,
        "interpretation": interpretation,
        "clarify_question": clarify,
    }
    if route == "analysis":
        code = _extract_code(code_text)
        out["last_code"] = code
        out["code_history"] = [code]
    return out


def execute_code_node(state: AgentState, frames: dict[str, pd.DataFrame]) -> AgentState:
    """Run code in the sandbox; always increment retries to bound the loop."""
    result, error = run_user_code(state["last_code"], frames, state.get("steam_id"))
    return {
        "last_result": result,
        "last_error": error,
        "validation_error": None,
        "verification_error": None,
        "retries": state.get("retries", 0) + 1,
    }


def validate_output_node(state: AgentState) -> AgentState:
    """Rule-based plausibility check. Sets validation_error to force a retry."""
    if state.get("last_error"):
        return {"validation_error": None}  # error already captured upstream

    result = (state.get("last_result") or "").strip()

    if not result:
        return {"validation_error": "Result is empty."}

    # Only validate range when result explicitly contains a % sign
    pct_match = re.fullmatch(r"(\d+\.?\d*)\s*%", result)
    if pct_match:
        val = float(pct_match.group(1))
        if not 0 <= val <= 100:
            return {"validation_error": f"Percentage {val} is outside [0, 100]."}

    # Negative counts are implausible
    if re.fullmatch(r"-\d+", result):
        return {"validation_error": f"Count cannot be negative: {result}"}

    return {"validation_error": None}


def clarify_node(state: AgentState) -> AgentState:
    """Ambiguity too high to default — ask the user one clarifying question and
    end the turn. The UI keeps history, so the user's reply resolves it next turn."""
    question = state.get("clarify_question") or "Could you clarify what you mean?"
    return {"answer": question, "done": True}


def chitchat_node(state: AgentState) -> AgentState:
    """Greeting / small-talk that the regex fast-path didn't catch — answer with a
    single friendly Flash reply instead of running the analysis pipeline."""
    answer = call_llm(state["question"], model=DEEPSEEK_MODEL_FLASH, system=_CHITCHAT_SYSTEM,
                      max_tokens=1024)
    return {"answer": answer, "done": True}


def _run_verify(state: AgentState) -> Optional[str]:
    """FLASH critique: does the result actually answer the question?
    Returns a reason string when it should retry, else None. Called concurrently
    with finalize (they both only depend on the computed result), so verification
    adds ~0s on the happy path instead of a full extra round-trip."""
    prompt = (
        f"Question: {state['question']}\n\n"
        f"Code that ran:\n{state.get('last_code', '')}\n\n"
        f"Result: {state['last_result']}"
    )
    # 2048: an empty (reasoning-exhausted) review would silently PASS — the fast first
    # attempt (24.13) leans on this reviewer, so give it room.
    resp = call_llm(prompt, model=DEEPSEEK_MODEL_FLASH, system=_VERIFY_SYSTEM, max_tokens=2048)

    retry, reason = False, ""
    for line in resp.splitlines():
        up = line.upper()
        if up.startswith("VERDICT:"):
            retry = "RETRY" in up
        elif up.startswith("REASON:"):
            reason = line.split(":", 1)[1].strip()
    return (reason or "Result did not pass review.") if retry else None


def howto_search_node(state: AgentState) -> AgentState:
    """Web-search for how to unlock a specific achievement, then synthesize a
    practical answer with sources. Produces the FINAL answer (routes to END),
    so it must not depend on the analysis pipeline's last_result."""
    question = state["question"]
    query = f"{question} Steam achievement guide"
    # Shared search cache (17.14) — ONLY for a question that names its achievement
    # and game (the app's guide buttons): those results are the same for everyone,
    # so they cost one Tavily call in total. Any other how-to (typed, or a
    # follow-up like "how do I unlock it?") depends on its conversation, so it
    # searches fresh and is never shared. Its own namespace: the roadmap's
    # `howto:` entries hold a different query with ONE result. An empty result
    # (outage) is never cached.
    ident = howto_identity(question)
    if ident:
        results = cached_search(_HOWTO_SEARCH_KEY + ident, query, max_results=3)
    else:
        results = web_search(query, max_results=3)

    if not results:
        return {
            "answer": (
                "I couldn't find a guide for that — web search is unavailable or "
                "returned nothing. Try the in-game Steam community guides for that title."
            ),
            "sources": [],
            "done": True,
        }

    context = "\n\n".join(
        f"[{i}] {r['title']}\n{r['url']}\n{r['content']}"
        for i, r in enumerate(results, 1)
    )
    prompt = (
        f"Question: {question}\n\n"
        f"Web search results:\n{context}\n\n"
        "Write a practical how-to answer with concrete steps, then list the source URLs."
    )
    # Flash, not Pro: this only summarizes the fetched snippets into steps — far
    # faster, and quality is plenty for a how-to. Stream tokens live if a sink is set.
    answer = call_llm(prompt, model=DEEPSEEK_MODEL_FLASH, system=_HOWTO_SYSTEM,
                      on_token=state.get("_token_sink"))
    return {"answer": answer, "sources": results, "done": True}


def _game_stats(appid, frames: dict[str, pd.DataFrame]) -> tuple[int, int, float]:
    """(total achievements, unlocked by player, playtime hours) for one appid."""
    ach, pu, g = frames["achievements"], frames["player_unlocks"], frames["games"]
    total = int((ach["appid"] == appid).sum())
    unlocked = int(((pu["appid"] == appid) & pu["achieved"]).sum())
    row = g[g["appid"] == appid]
    playtime = round(float(row.iloc[0]["playtime"]) / 60, 1) if not row.empty else 0.0
    return total, unlocked, playtime


# A ONE-WORD title (Inside, Rust, Control, Prey, Ark, Limbo…) is usually also an
# ordinary English word, so a whole-word hit is not enough — it needs a cue that
# the user means the GAME (23.4a). Multi-word / numbered titles are distinctive
# enough on their own. Being strict here is safe: a miss falls through to the LLM
# title extractor, while a false positive silently answers about the wrong game.
_ONE_WORD_TITLE = re.compile(r"^[a-z0-9']+$")
_GAME_CUE_BEFORE = re.compile(
    r"\b(in|for|on|of|about|to|with|play|playing|played|replay|complete|completing|"
    r"finish|finishing|beat|beating|unlock|unlocking|100%|roadmap|plan|guide|"
    r"achievements? in|my)\W+$"
)
_GAME_CUE_AFTER = re.compile(
    r"^\W*(achievements?|roadmap|trophies|trophy|100%|completion|guide|dlc|progress)\b"
)


def _match_owned_game(question: str, games_df: pd.DataFrame):
    """Deterministically resolve an EXPLICITLY-named owned game from the question:
    the longest owned game name that appears as a WHOLE-WORD match
    (case-insensitive). Longest wins so 'Left 4 Dead 2' beats 'Left 4 Dead'.
    Returns (name, appid) or None — None falls back to the LLM for typos /
    pronoun follow-ups.

    Whole-word, not bare substring (23.4a): owning a short-titled game like
    Inside / Rust / Control / Prey / Ark silently scoped unrelated questions
    ("am I INSIDE the top 10%?", "which games am I still RUSTy at?") to that
    game, producing a confidently wrong answer. A trailing sequel number that
    the owned title doesn't have also rejects the match, so owning 'Hades'
    can't answer a question about 'Hades II' (same rule as _fuzzy_owned)."""
    ql = (question or "").lower()
    best = None
    for name, appid in zip(games_df["name"].astype(str), games_df["appid"]):
        nl = name.lower()
        if len(name) < 3:
            continue
        for m in re.finditer(rf"(?<![0-9a-z]){re.escape(nl)}(?![0-9a-z])", ql):
            tail = re.match(r"\s*([0-9]+|[ivx]+)\b", ql[m.end():])
            if tail and not _title_numbers(nl) >= _title_numbers(tail.group(1)):
                continue   # "<owned title> II" — a sequel we don't own
            if _ONE_WORD_TITLE.match(nl) and not (
                _GAME_CUE_BEFORE.search(ql[:m.start()]) or _GAME_CUE_AFTER.match(ql[m.end():])
            ):
                continue   # bare common word, no game cue → not a game reference
            if best is None or len(name) > len(best[0]):
                best = (name, appid)
            break
    return best


_ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8,
          "ix": 9, "x": 10, "xi": 11, "xii": 12, "xiii": 13}


_MAX_PACE = 60   # unlocks/hour; above it achievements unlock in bulk (idle games) — no real pace


def _pace_line(unlocked: int, total: int, playtime: float) -> str:
    """This player's own pace → hours left. Empty when the rate is meaningless
    ("4991/5000 in 3h ≈ 1919.6/hr, roughly 0h left" — 24.12)."""
    rate = unlocked / playtime if playtime else 0
    if not 0 < rate <= _MAX_PACE:
        return ""
    remaining = max(total - unlocked, 0)
    hours = remaining / rate
    left = "**under an hour**" if hours < 1 else f"roughly **{hours:.0f}h**"
    return (f"At **your** pace ({unlocked}/{total} in {playtime:.0f}h ≈ {rate:.1f}/hr), "
            f"{left} left for the remaining {remaining}.")


def _pct(v: float) -> str:
    """75.0 -> '75%', 78.57 -> '78.6%'; a rarity under 0.1 reads '<0.1%', never '0%'
    (True Carnie at 0.04% was "only 0% of players have it" — 24.11)."""
    v = float(v)
    if 0 <= v < 0.05:
        return "<0.1%"
    return f"{v:.1f}".rstrip("0").rstrip(".") + "%"


def _pct_left(pct: float, remaining: int) -> str:
    """Whole-number percent that never reads "100%" while achievements remain
    (4991/5000 rounded to "100% · 9 to go" — 24.11)."""
    return f"{min(round(pct), 99) if remaining else round(pct)}%"


_EDITION_WORDS = {"the", "of", "a", "an", "and", "edition", "definitive", "enhanced", "legacy",
                  "remastered", "goty", "game", "complete", "deluxe", "anniversary"}


def _about_game(hit: dict, game: str) -> bool:
    """Is a search result about `game`? Its distinctive title words (and sequel
    number) must show up in the hit's title/url/text — ALL of them for 1–2 word
    titles, half for longer ones. A wrong-game guide is worse than none (24.11:
    Bomber Crew's "Skeleton Crew" linked an Assassin's Creed page)."""
    game = plain_title(game)
    words = [w for w in re.findall(r"[a-z0-9]+", game.lower())
             if w not in _EDITION_WORDS and (len(w) > 1 or w.isdigit() or w in _ROMAN)]
    if not words:
        return True
    text = set(re.findall(r"[a-z0-9]+", " ".join(str(hit.get(k) or "") for k in ("title", "url", "content")).lower()))
    if not _title_numbers(game) <= _title_numbers(" ".join(text)):
        return False                       # "Hades II" ≠ a page about "Hades"
    need = len(words) if len(words) <= 2 else (len(words) + 1) // 2
    return sum(w in text for w in words) >= need


def _title_numbers(s: str) -> set[int]:
    """Numbers in a game title — digits and Roman numerals ('Dark Souls III' → {3}).
    A lone 'i' is skipped: it's far more often a word than a sequel number."""
    nums = set()
    for tok in re.findall(r"[a-z0-9]+", s.lower()):
        if tok.isdigit():
            nums.add(int(tok))
        elif tok in _ROMAN and tok != "i":
            nums.add(_ROMAN[tok])
    return nums


def _fuzzy_owned(title: str, games_df: pd.DataFrame, threshold: float = 0.82):
    """Best owned-game match for a short extracted TITLE — substring either way or a
    high fuzzy ratio (catches typos like 'Left 4 Ded 2'). Returns (name, appid) or
    None when nothing is close (→ the user means a game they don't own).
    A title that names numbers must name the SAME numbers: a sequel is a different
    game, not a typo ('Forza Horizon 6' scores 0.93 against an owned 'Forza Horizon 5')."""
    tl = (title or "").lower().strip()
    if not tl:
        return None
    t_nums = _title_numbers(tl)
    best_score, best = 0.0, None
    for name, appid in zip(games_df["name"].astype(str), games_df["appid"]):
        nl = name.lower()
        if t_nums and _title_numbers(nl) != t_nums:
            continue
        score = difflib.SequenceMatcher(None, tl, nl).ratio()
        if tl in nl or nl in tl:
            score = max(score, 0.9)
        if score > best_score:
            best_score, best = score, (name, appid)
    return best if best_score >= threshold else None


def time_estimate_node(state: AgentState, frames: dict[str, pd.DataFrame]) -> AgentState:
    """Estimate time-to-100% a game: COMMUNITY average via a cached Tavily search,
    grounded with the player's OWN pace from snapshot data. Terminal node (-> END).

    Game resolution is Python-first (deterministic substring match on owned names);
    a cheap LLM call only extracts the title for typos, pronoun follow-ups, or games
    the player does NOT own. Owned stats come straight from the frames (no hallucination);
    unowned games get the community average only (no playtime → no personal estimate)."""
    target = None
    owned = False
    total = unlocked = 0
    playtime = 0.0

    matched = _match_owned_game(state["question"], frames["games"])
    if matched:
        owned, (target, appid) = True, matched
        total, unlocked, playtime = _game_stats(appid, frames)
    else:
        # Extract the title (handles typos, follow-ups, and unowned games).
        prompt = (
            f"{_format_history(state)}"
            f"Question: {state['question']}"
        )
        title = call_llm(prompt, model=DEEPSEEK_MODEL_FLASH, system=_TIMECOST_NAME_SYSTEM,
                         max_tokens=1024).strip()
        if title and title.upper() != "NONE":
            m2 = _fuzzy_owned(title, frames["games"])
            if m2:  # a game they own (matched through a typo/partial name)
                owned, (target, appid) = True, m2
                total, unlocked, playtime = _game_stats(appid, frames)
            else:   # a real game they don't own → community-only
                target = title

    if not target:
        suggestions = _suggest_owned_games(state["question"], frames["games"])
        hint = (f" Did you mean {', '.join(suggestions)}?" if suggestions else "")
        return {
            "answer": ("Tell me which game you'd like a time-to-complete estimate for, "
                       "e.g. \"how long to 100% Hollow Knight?\"." + hint),
            "route": "timecost", "done": True,
        }

    remaining = max(total - unlocked, 0)

    # Personal pace (grounded) — owned games with enough signal to be honest.
    personal = ""
    if owned and total and unlocked >= total:
        personal = f"You've already 100%-ed **{target}** 🎉 — nothing left to grind."
    elif owned and playtime >= 1 and unlocked >= 3:
        personal = _pace_line(unlocked, total, playtime)

    # Community average via CACHED Tavily (shared across users by game → bounded cost).
    results = cached_search(
        f"timecost:{target.lower()}",
        f"howlongtobeat {target} completionist 100% all achievements hours",
        max_results=5,
    )
    community = ""
    if results:
        context = "\n\n".join(f"[{i}] {r['title']}\n{r['url']}\n{r['content']}"
                              for i, r in enumerate(results, 1))
        synth = call_llm(f"Game: {target}\n\nWeb results:\n{context}",
                         model=DEEPSEEK_MODEL_FLASH, system=_TIMECOST_SYNTH_SYSTEM).strip()
        if synth and synth.upper() != "NONE":
            community = synth

    parts = [f"### ⏱️ Time to 100% {target}"]
    if community:
        parts.append(f"**Community average:** {community}")

    if owned:
        if personal:
            parts.append(personal)
        if not community and not personal:
            parts.append(f"You're at {unlocked}/{total} ({remaining} left), but I couldn't find "
                         "community completion-time data and don't have enough of your playtime to estimate.")
    else:
        if community:
            parts.append(f"_You don't own **{target}** yet, so there's no personalized estimate — "
                         "that's the community average._")
        else:
            parts.append(f"I couldn't find community completion-time data for **{target}**, "
                         "and you don't own it so I can't estimate from your playtime.")

    return {"answer": "\n\n".join(parts), "route": "timecost", "sources": results, "done": True}


# ── Roadmap (flagship) ────────────────────────────────────────────────────────

_TIER_QUICK_MIN    = 50.0   # rarity_pct >= 50 → quick win (most players have it)
_TIER_MODERATE_MIN = 15.0   # 15–50 → moderate; < 15 (or unknown) → challenge/grind
_ROADMAP_MAX_HOWTO = 2      # bound web lookups to the hardest few
_ROADMAP_TIER_LIMIT = 15    # show at most N per tier


def _rarity(a: dict) -> Optional[float]:
    """Parse rarity_pct, mapping missing/NaN to None."""
    try:
        r = float(a.get("rarity_pct"))
        return None if r != r else r  # NaN != NaN
    except (TypeError, ValueError):
        return None


_COMMON_WORDS = {"the", "a", "of", "and", "to", "ii", "iii", "iv", "edition",
                 "definitive", "game", "games", "online", "hd", "remastered"}


def _suggest_owned_games(target: str, games_df: pd.DataFrame, n: int = 3) -> list[str]:
    """Find owned games with names similar to `target` (for "did you mean…?").
    Uses word overlap (so 'Forza Horizon 6' → 'Forza Horizon 4') + fuzzy ratio."""
    target_l = (target or "").lower()
    target_words = {w for w in re.findall(r"[a-z0-9]+", target_l)
                    if w not in _COMMON_WORDS and len(w) > 2}
    scored = []
    for name in games_df["name"].astype(str):
        nl = name.lower()
        shared = target_words & set(re.findall(r"[a-z0-9]+", nl))
        ratio = difflib.SequenceMatcher(None, target_l, nl).ratio()
        if shared or ratio > 0.5:
            scored.append((len(shared) + ratio, name))
    scored.sort(reverse=True)
    out: list[str] = []
    for _, name in scored:
        if name not in out:
            out.append(name)
        if len(out) >= n:
            break
    return out


def _num(v):
    """Coerce Steam's rarity (often a string like '31.1') to float; None if invalid."""
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _fetch_schema_and_rarity(appid: int) -> Optional[dict]:
    """Live-fetch a game's full achievement schema + global rarity (both endpoints
    work for ANY appid). Returns {"achievements": [{name, rarity_pct, description,
    hidden}]} or None if the game exposes no achievements."""
    try:
        schema = steam_client.get_schema_for_game(appid)
        gpct = steam_client.get_global_achievement_pct(appid)
    except Exception:
        return None
    ach_list = (
        (schema.get("game", {}).get("availableGameStats", {}) or {}).get("achievements", [])
    )
    if not ach_list:
        return None
    pct = {p.get("name"): p.get("percent")
           for p in gpct.get("achievementpercentages", {}).get("achievements", [])}
    return {"achievements": [
        {
            "name": a.get("displayName") or a.get("name"),
            "rarity_pct": _num(pct.get(a.get("name"))),
            "description": a.get("description", ""),
            "hidden": bool(a.get("hidden", 0)),
        }
        for a in ach_list
    ]}


def _unowned_roadmap_data(name: str) -> Optional[dict]:
    """Build roadmap data for a game the player does NOT own. Resolves name->appid
    via Steam store search, then live-fetches the schema + rarity — ALL achievements
    count as locked (the player owns none). Cached + shared by game.

    Sanctioned exception to the snapshot rule (like the time-estimate web search):
    the snapshot only holds owned games, so an unowned roadmap MUST fetch live.
    Returns {target, total, remaining} or None if unresolvable / no achievements.
    Semantic refine filters ("skip multiplayer", "no DLC") are applied separately by
    `_apply_unowned_filter` in the node, mirroring the owned path's code-gen filters."""
    apps = cached_json(f"appsearch:{name.lower().strip()}", lambda: steam_client.search_app(name))
    if not apps:
        return None
    appid = apps[0]["appid"]
    resolved = apps[0].get("name") or name

    payload = cached_json(f"schema:{appid}", lambda: _fetch_schema_and_rarity(appid))
    achs = (payload or {}).get("achievements") or []
    if not achs:
        return None
    # Normalize rarity to float (handles older cache entries that stored Steam's
    # raw string percent) so the API + UI always get a number.
    for a in achs:
        a["rarity_pct"] = _num(a.get("rarity_pct"))
    # Easiest-first (highest global rarity %), NaN/unknown last — matches owned path.
    achs.sort(key=lambda a: (_rarity(a) is None, -(_rarity(a) or 0)))
    return {"target": resolved, "total": len(achs), "remaining": achs}


# Exclusions that map onto a phase CATEGORY are resolved from the tags the phase
# pass already produced, instead of a second, independent model judgement (which
# is why "skip multiplayer" used to drop 5 items while the phase view still
# showed 12 multiplayer ones). Deterministic, free, and consistent by
# construction. Anything that doesn't map to a category still goes to the model.
_CATEGORY_WORDS = {
    "multiplayer": r"multi-?player|online|co-?op|pvp|versus|competitive",
    "dlc":         r"dlc|expansion|season pass|add-?on|paid content",
    "grind":       r"grind(?:y|ing)?|farm(?:ing)?|repetitive",
}
_NEGATE_WORDS = r"skip|no|not|without|exclude|excluding|ignore|avoid|except|drop|omit|minus|hate|hating"
_ONLY_WORDS = r"only|just"
# Keyword fallback for items OUTSIDE the tagged window (an unowned game can have
# far more achievements than we tag) — same categories, judged on name + text.
_CATEGORY_TEXT = {
    "multiplayer": re.compile(r"\b(multi-?player|online|co-?op|pvp|versus|team|friend)\b", re.I),
    "dlc":         re.compile(r"\b(dlc|expansion|season pass)\b", re.I),
    "grind":       re.compile(r"\b(grind|farm)\w*\b", re.I),
}


def _requested_categories(question: str) -> tuple[set[str], set[str]]:
    """(exclude, include) phase categories named in the question.
    "skip multiplayer" -> exclude {multiplayer}; "only DLC" -> include {dlc}."""
    q = (question or "").lower()
    exclude, include = set(), set()
    for cat, pattern in _CATEGORY_WORDS.items():
        for m in re.finditer(pattern, q):
            before = q[max(0, m.start() - 28):m.start()]
            if re.search(rf"\b({_ONLY_WORDS})\b[^.]*$", before):
                include.add(cat)
            elif re.search(rf"\b({_NEGATE_WORDS})\b[^.]*$", before):
                exclude.add(cat)
    return exclude - include, include


def _category_of(a: dict) -> Optional[str]:
    """An item's category: its phase tag, else a keyword read of name+description
    (used for items beyond the tagged window)."""
    cat = a.get("category")
    if cat:
        return cat
    text = f"{a.get('name', '')} {a.get('description', '')}"
    for key, pattern in _CATEGORY_TEXT.items():
        if pattern.search(text):
            return key
    return None


def _filter_by_category(items: list, exclude: set[str], include: set[str]) -> list:
    """Drop (or keep only) items by category. Never returns an empty list — an
    over-eager filter falls back to the full list, same rule as the model path."""
    out = [
        a for a in items
        if (_category_of(a) not in exclude)
        and (not include or _category_of(a) in include)
    ]
    return out or items


# Words that can introduce an exclusion/refinement ("skip multiplayer", "no DLC",
# "without grinding", "only the easy ones", "exclude online").
_EXCLUSION_RE = re.compile(r"\b(skip|no|not|without|exclude|excluding|ignore|avoid|only|just|"
                           r"except|drop|omit|minus)\b", re.IGNORECASE)


def _apply_unowned_filter(question: str, achievements: list[dict]) -> list[dict]:
    """Apply a SEMANTIC exclusion filter (e.g. "skip multiplayer", "no DLC") to a
    fetched unowned-game achievement list via one Flash call — this gives unowned
    roadmaps the same refine ability the owned (sandbox code-gen) path has. Returns
    the list unchanged when there's no exclusion. Best-effort: any failure, an empty
    parse, or an attempt to drop everything falls back to the full list."""
    if not achievements:
        return achievements
    # No exclusion asked → no call. This Flash round-trip fired on every roadmap
    # (~1s + tokens) just to answer "nothing to filter" (22.5 / 23.6e).
    if not _EXCLUSION_RE.search(question or ""):
        return achievements
    listing = "\n".join(
        f"{i}. {a['name']}" + (f" — {a.get('description', '')}" if a.get("description") else "")
        for i, a in enumerate(achievements, 1)
    )
    try:
        # thinking OFF + an explicit cap: this is mechanical list filtering, and
        # WITH reasoning a 60-item list exhausted even the 4096 default — the call
        # returned EMPTY, so "skip multiplayer" silently did nothing (same failure
        # class as the phase tagging in 23.2a).
        resp = call_llm(f"Request: {question}\n\nAchievements:\n{listing}",
                        model=DEEPSEEK_MODEL_FLASH, system=_ROADMAP_FILTER_SYSTEM,
                        max_tokens=1024, thinking=False).strip()
    except Exception:
        return achievements
    if not resp or resp.upper() == "NONE":
        return achievements
    drop = {int(t) - 1 for t in re.findall(r"\d+", resp)}
    drop = {i for i in drop if 0 <= i < len(achievements)}
    if not drop or len(drop) >= len(achievements):
        return achievements  # nothing matched, or it tried to drop everything → ignore
    return [a for i, a in enumerate(achievements) if i not in drop]


# ── Phase tagging (Roadmap v2) ────────────────────────────────────────────────
# The achievement LIST stays grounded (sandbox); these CATEGORY/missable tags are
# an LLM interpretation, so the UI labels the result a "suggested plan".
_ROADMAP_PHASE_MAX = 60
# The code-gen contract caps `remaining` at 60; the deterministic engine matches it.
_ROADMAP_MAX_ITEMS = 60
_PHASE_CATEGORIES = ["story", "collectible", "combat", "skill", "grind", "multiplayer", "dlc", "misc"]
_PHASE_DEFS = [
    ("story", "📖 Story & progression"),
    ("collectible", "🗺️ Collectibles & exploration"),
    ("combat", "⚔️ Combat & encounters"),
    ("skill", "🎯 Skill challenges"),
    ("grind", "⏳ The grind"),
    ("multiplayer", "👥 Multiplayer"),
    ("dlc", "🧩 DLC"),
    ("misc", "✦ Everything else"),
]
_ROADMAP_PHASE_SYSTEM = """You sort video-game achievements into a completion game-plan.
For EACH numbered achievement output one line: "<N>: <category>[ missable]".
category is EXACTLY one of: story, collectible, combat, skill, grind, multiplayer, dlc, misc.
- story: main-story / campaign / progression milestones.
- collectible: find/collect/explore/discover items, areas, or lore.
- combat: defeat enemies/bosses, kills, weapon use.
- skill: flawless/hard execution (no damage, speedrun, high score, hardest difficulty).
- grind: large repeated counts / long playtime / level or currency farming.
- multiplayer: online/co-op/PvP/ranked.
- dlc: tied to DLC/expansion content.
- misc: doesn't clearly fit the others.
Append " missable" ONLY if the text strongly implies it can be permanently missed
(e.g. "in a single playthrough", "before <point>", "without dying/killing anyone").
Use ONLY the name + description. Output ONLY the lines."""


def _tag_phases(remaining: list, target: str, cache_key: Optional[str] = None) -> list:
    """Group the (grounded) remaining achievements into an ordered, phase-based plan
    via one Flash classification pass. Missables get a synthetic first phase (timing
    matters most); the rest fall into category phases in a sensible completion order.
    Best-effort — any failure leaves a single 'Everything else' phase."""
    items = remaining[:_ROADMAP_PHASE_MAX]

    # Tags are a property of the GAME's achievements, not of this player's locked
    # set — so they're cached per game and shared by every user (23.6b). Only the
    # achievements we haven't tagged before are sent to the model; a game whose
    # tags are fully cached skips the call entirely.
    known: dict[str, list] = (cache_get(cache_key) or {}) if cache_key else {}
    todo = [a for a in items if a.get("name") not in known]

    tags: dict[int, tuple[str, bool]] = {}
    for i, a in enumerate(items):
        hit = known.get(a.get("name", ""))
        if hit:
            tags[i] = (hit[0], bool(hit[1]))

    if not todo:
        for i, a in enumerate(items):
            cat, missable = tags.get(i, ("misc", False))
            a["category"], a["missable"] = cat, missable
        return _phases_from(items)

    listing = "\n".join(
        f"{i}. {a.get('name', '')}" +
        (f" — {a.get('description', '').strip()}" if a.get("description") and not a.get("hidden") else "")
        for i, a in enumerate(todo, 1)
    )
    fresh: dict[str, list] = {}
    try:
        # thinking OFF: this is bulk tagging — with reasoning it burned ~15k tokens /
        # ~60s and routinely hit the cap (→ silently no phases); without: ~1.5s.
        raw = call_llm(f"Game: {target}\n\nAchievements:\n{listing}",
                       model=DEEPSEEK_MODEL_FLASH, system=_ROADMAP_PHASE_SYSTEM,
                       max_tokens=2048, thinking=False)
        for line in raw.splitlines():
            m = re.match(r"\s*(\d+)\s*[:.\)]\s*([a-zA-Z]+)(\s+missable)?", line.strip())
            if not m:
                continue
            idx = int(m.group(1)) - 1
            if not 0 <= idx < len(todo):
                continue
            cat = m.group(2).lower()
            cat = cat if cat in _PHASE_CATEGORIES else "misc"
            fresh[todo[idx].get("name", "")] = [cat, bool(m.group(3))]
    except Exception as exc:
        print(f"[roadmap] phase tagging failed: {exc}")

    if fresh and cache_key:
        cache_put(cache_key, {**known, **fresh})

    for i, a in enumerate(items):
        hit = fresh.get(a.get("name", ""))
        if hit:
            tags[i] = (hit[0], bool(hit[1]))
    if len(tags) < len(items):
        print(f"[roadmap] phase tagging covered {len(tags)}/{len(items)} items — rest → misc")

    for i, a in enumerate(items):
        cat, missable = tags.get(i, ("misc", False))
        a["category"], a["missable"] = cat, missable

    return _phases_from(items)


def _phases_from(items: list) -> list:
    """Group already-tagged achievements into the ordered phase list."""
    phases = []
    missables = [a for a in items if a.get("missable")]
    if missables:
        phases.append({"key": "missable", "title": "⚠️ Missables — do these at the right time",
                       "achievements": missables, "warn": True})
    for key, title in _PHASE_DEFS:
        grp = [a for a in items if a.get("category") == key and not a.get("missable")]
        if grp:
            phases.append({"key": key, "title": title, "achievements": grp})
    return phases


def _owned_roadmap_data(appid: int, name: str, frames: dict[str, pd.DataFrame]) -> dict:
    """Build the roadmap dataset for an OWNED game with pure pandas (23.6a).

    This is exactly what _ROADMAP_CODE_SYSTEM asks the model to write, minus the
    Pro call, the sandbox spawn and the JSON-parse failure mode: locked = every
    achievement with no player_unlocks row where achieved is True; easiest first
    by global rarity (unknown rarity last); capped like the code-gen contract.
    Returns the SAME shape the code-gen path returns, so everything downstream
    (phase tagging, the structured payload, the UI) is unchanged."""
    ach = frames["achievements"]
    ach = ach[ach["appid"] == appid]
    pu = frames["player_unlocks"]
    unlocked_names = set(
        pu[(pu["appid"] == appid) & (pu["achieved"] == True)]["api_name"]   # noqa: E712
    )
    locked = ach[~ach["api_name"].isin(unlocked_names)]
    # Easiest first = highest share of players who have it; unknown rarity last.
    # NB: not "_r" — itertuples renames leading-underscore columns positionally.
    locked = locked.assign(rarity_num=pd.to_numeric(locked["rarity_pct"], errors="coerce"))
    locked = locked.sort_values("rarity_num", ascending=False, na_position="last")

    remaining = [
        {
            "name": str(r.display_name or r.api_name),
            "rarity_pct": (None if pd.isna(r.rarity_num) else float(r.rarity_num)),
            "description": str(r.description or ""),
            "hidden": bool(r.hidden),
        }
        for r in locked.head(_ROADMAP_MAX_ITEMS).itertuples()
    ]
    return {
        "target": name,
        "total": int(len(ach)),
        "unlocked": int(len(ach) - len(locked)),
        "remaining": remaining,
    }


def roadmap_node(state: AgentState, frames: dict[str, pd.DataFrame]) -> AgentState:
    """Flagship: build a VERIFIED, tiered completion roadmap. For OWNED games the
    achievement data comes from the sandbox (real, still-locked achievements with
    real rarity), so it cannot be hallucinated. For a game the player does NOT own,
    it live-fetches the full schema/rarity (all locked). Ends with a refine invite."""
    games_df = frames["games"]
    q = state["question"]

    # Decide ownership UP-FRONT. If the user named a specific game they do NOT own,
    # the sandbox can't help (it only has owned games) — it would crash or fabricate
    # data — so take the live-fetch path. Owned games, the whole library, and refine
    # follow-ups all keep the proven sandbox path. The extra title-extraction call
    # only fires when no owned game name appears verbatim in the question.
    unowned_target = None
    owned_hit = _match_owned_game(q, games_df)
    if not owned_hit:
        title = call_llm(
            f"{_format_history(state)}Question: {q}",
            model=DEEPSEEK_MODEL_FLASH, system=_TIMECOST_NAME_SYSTEM, max_tokens=1024,
        ).strip()
        if title and title.upper() != "NONE":
            owned_hit = _fuzzy_owned(title, games_df)
            if not owned_hit:
                unowned_target = title

    code = ""
    unowned = False
    method = "codegen"   # how the dataset was produced — surfaced in the trace
    phase_key = None     # per-GAME cache key for phase tags (shared across users)
    if unowned_target:
        fetched = _unowned_roadmap_data(unowned_target)
        if not fetched:
            suggestions = _suggest_owned_games(unowned_target, games_df)
            hint = f" Did you mean one you own — {', '.join(suggestions)}?" if suggestions else ""
            return {
                "answer": (f"I couldn't find **{unowned_target}** with achievement data on "
                           f"Steam.{hint}"),
                "done": True,
            }
        unowned = True
        method = "live_fetch"   # schema + rarity fetched from Steam, not computed
        target, total, unlocked = fetched["target"], fetched["total"], 0
        remaining = fetched["remaining"]
    elif owned_hit and ROADMAP_ENGINE != "codegen":
        # Deterministic engine (default): the game is already resolved, so the
        # dataset is pure pandas — no Pro call, no sandbox spawn, no parse
        # failure. Refine filters ("skip multiplayer", "no DLC") reuse the same
        # Flash pass the unowned path uses, so both engines refine alike.
        name, appid = owned_hit
        phase_key = f"phasetags:{appid}"
        data = _owned_roadmap_data(appid, name, frames)
        target, total, unlocked = data["target"], data["total"], data["unlocked"]
        remaining = data["remaining"]
        method = "deterministic"
    else:
        prompt = (
            f"Schema:\n{state['schema']}\n\n"
            f"{_format_history(state)}"
            f"Question: {q}"
        )
        raw = call_llm(prompt, model=DEEPSEEK_MODEL_PRO, system=_ROADMAP_CODE_SYSTEM)
        code = _extract_code(raw)
        result, error = run_user_code(code, frames, state.get("steam_id"))
        data = None
        if result and not error:
            try:
                data = json.loads(result)
            except Exception:
                data = None
        if not data:
            what = f"**{owned_hit[0]}**" if owned_hit else "that"
            return {
                "answer": (f"I couldn't build a roadmap for {what} — try naming a specific game, "
                           "e.g. \"build me a plan to 100% Rocket League\"."),
                "code_history": [code],
                "done": True,
            }
        target   = data.get("target", "your library")
        total    = data.get("total", 0)
        unlocked = data.get("unlocked", 0)
        remaining = data.get("remaining") or []

    # Tag → filter → re-group (23.6 follow-up). Tagging is cached per game, so
    # doing it BEFORE the filter costs nothing extra and lets a category
    # exclusion ("skip multiplayer") be resolved from the same tags the phase
    # view shows. Only an exclusion with no matching category still pays a model
    # call. Previously the filter judged independently and the two disagreed.
    phases = []
    if remaining:
        phases = _tag_phases(remaining, target,
                             phase_key or f"phasetags:{str(target).strip().lower()}")
        exclude, include = _requested_categories(q)
        if exclude or include:
            before = len(remaining)
            remaining = _filter_by_category(remaining, exclude, include)
            if len(remaining) != before:
                phases = _phases_from([a for a in remaining if a.get("category")])
        elif _EXCLUSION_RE.search(q or ""):
            # An exclusion we can't map to a category (e.g. "nothing with
            # stealth") — the model still judges that one.
            before = len(remaining)
            remaining = _apply_unowned_filter(q, remaining)
            if len(remaining) != before:
                phases = _phases_from([a for a in remaining if a.get("category")])

    if not remaining:
        if total == 0:
            # Not owned AND not findable on Steam (or it has no achievements).
            suggestions = _suggest_owned_games(target, frames["games"])
            if suggestions:
                answer = (
                    f"I couldn't find **{target}** in your library or on Steam. "
                    f"Did you mean one of these you own — {', '.join(suggestions)}? "
                    "Ask me for a roadmap to one of those."
                )
            else:
                answer = (
                    f"I couldn't find a game called **{target}** with achievement data on "
                    "Steam. Try the exact title, or a game you own."
                )
        elif unlocked >= total:
            answer = f"🎉 You've already unlocked every achievement for **{target}**!"
        else:
            answer = (
                f"No remaining achievements matched that filter for **{target}** "
                f"({unlocked}/{total} unlocked). Try widening it — e.g. drop the filter or "
                "include moderate-difficulty ones."
            )
        return {"answer": answer, "method": method, "code_history": [code], "done": True}

    # Tier the remaining achievements by global rarity.
    quick, moderate, challenge = [], [], []
    for a in remaining:
        r = _rarity(a)
        if r is None or r < _TIER_MODERATE_MIN:
            challenge.append(a)
        elif r >= _TIER_QUICK_MIN:
            quick.append(a)
        else:
            moderate.append(a)

    # Bounded how-to lookups for the hardest named (non-hidden) achievements.
    # Run them CONCURRENTLY — sequential web searches dominated roadmap latency.
    hardest = sorted(
        [a for a in remaining if _rarity(a) is not None and not a.get("hidden")],
        key=_rarity,
    )[:_ROADMAP_MAX_HOWTO]

    def _one_link(a):
        # Cached per (game, achievement): the same hardest achievements are looked
        # up for every user who builds this roadmap (23.6b).
        # v2: 5 results, keep the first that's about THIS game (v1 took the top hit blindly).
        key = f"howto:v2:{str(target).strip().lower()}:{a['name'].strip().lower()}"
        hits = cached_search(key, f"{a['name']} {target} how to unlock", max_results=5)
        hit = next((h for h in hits if _about_game(h, target)), None)
        return (a["name"], hit["url"]) if hit else None

    howto_links = []
    if hardest:
        with ThreadPoolExecutor(max_workers=len(hardest)) as pool:
            howto_links = [r for r in pool.map(_one_link, hardest) if r]

    def _fmt(items: list) -> str:
        lines = []
        for a in items[:_ROADMAP_TIER_LIMIT]:
            r = _rarity(a)
            pct = f"{_pct(r if r < 10 else round(r))} have it" if r is not None else "rarity unknown"
            desc = (a.get("description") or "").strip()
            desc = f" — {desc}" if desc else ""
            lines.append(f"- **{a['name']}** ({pct}){desc}")
        if len(items) > _ROADMAP_TIER_LIMIT:
            lines.append(f"- …and {len(items) - _ROADMAP_TIER_LIMIT} more")
        return "\n".join(lines)

    pct_done = (unlocked / total * 100) if total else 0
    true_remaining = (total - unlocked) if total else len(remaining)
    shown = len(remaining)
    # Decorate the DISPLAYED title for unowned games (keep `target` clean for the
    # how-to search above). Surfaces in both the markdown and the React card.
    display_target = f"{target} (not in your library)" if unowned else target
    parts = [
        f"## 🗺️ Roadmap — {display_target}",
        f"**{unlocked}/{total} unlocked ({_pct_left(pct_done, true_remaining)}) · {true_remaining} to go**",
    ]
    if shown < true_remaining:
        parts.append(
            f"_Showing the {shown} easiest of {true_remaining} remaining — "
            "ask for more or a specific tier (e.g. \"show the hard ones\")._"
        )
    if quick:
        parts.append(f"\n### 🟢 Quick wins ({len(quick)})\n{_fmt(quick)}")
    if moderate:
        parts.append(f"\n### 🟡 Moderate ({len(moderate)})\n{_fmt(moderate)}")
    if challenge:
        parts.append(f"\n### 🔴 Challenge / grind ({len(challenge)})\n{_fmt(challenge)}")
    if howto_links:
        links = "\n".join(f"- {name}: {url}" for name, url in howto_links)
        parts.append(f"\n**How to unlock the hardest:**\n{links}")
    parts.append(
        "\n_Want me to refine this? e.g. \"only the easy ones\", \"skip multiplayer\", "
        "or pick a different game._"
    )

    # Structured data for rich (React) rendering; markdown `answer` is the fallback.
    roadmap_data = {
        "target": display_target,
        "total": total,
        "unlocked": unlocked,
        "pct_done": round(pct_done, 1),
        "remaining": true_remaining,
        "shown": shown,
        "tiers": {
            "quick": quick[:_ROADMAP_TIER_LIMIT],
            "moderate": moderate[:_ROADMAP_TIER_LIMIT],
            "challenge": challenge[:_ROADMAP_TIER_LIMIT],
        },
        "tier_counts": {"quick": len(quick), "moderate": len(moderate), "challenge": len(challenge)},
        "howto": [{"name": n, "url": u} for n, u in howto_links],
        # Suggested phase plan (LLM-tagged on top of the grounded list), already
        # computed above so a category filter can reuse the same tags.
        "phases": phases,
    }
    return {"answer": "\n".join(parts), "roadmap": roadmap_data, "method": method,
            "code_history": [code] if code else [], "done": True}


# ── Profile Audit (flagship) ──────────────────────────────────────────────────

_AUDIT_NARRATIVE_SYSTEM = """You are a Steam achievement coach. Given a JSON profile summary, write
ONE warm, encouraging opening sentence for an audit report (no stats dumps, no lists — just a
human framing of where the player is at). Recent 2026 dates are valid, not errors."""


# "Easy wins" only from games the player has PLAYED (24.17, user feedback): an untouched
# game's "Launch the game" isn't a win. Played = ≥1 unlock or ≥2 h. The bar is high
# because card idlers put 2–4 h on games they never really played; an unlock is proof.
PLAYED_MIN_MINUTES = 120


def _played_locked(locked: pd.DataFrame, games: pd.DataFrame, per: pd.DataFrame) -> pd.DataFrame:
    """`locked` cut to played games; unchanged when none qualify (a new account)."""
    played = set(per.loc[per["unlocked"] > 0, "appid"])
    if "playtime" in games.columns:
        played |= set(games.loc[games["playtime"] >= PLAYED_MIN_MINUTES, "appid"])
    cut = locked[locked["appid"].isin(played)]
    return locked if cut.empty else cut


def _audit_metrics(frames: dict[str, pd.DataFrame], steam_id: Optional[str] = None,
                   hidden=()) -> dict:
    """Compute the full audit battery deterministically (22.2). These metrics are
    FIXED, so pure pandas beats LLM code-gen: instant, and it cannot crash the
    sandbox or return bad JSON. Keys and shapes match the old _AUDIT_GROUPS
    exactly, so the API response and the React AuditDashboard are unchanged."""
    games = frames["games"]
    # The precomputed join (cards.arrow, mapped) when there is one, else join here;
    # narrow columns either way: every row filter below copies what it keeps (24.7b-2).
    cols = ["appid", "display_name", "rarity_pct", "achieved", "unlock_time"]
    merged = merged_view(steam_id) if steam_id else None
    merged = merged[cols] if merged is not None else merge_unlocks(frames)[cols]
    gname = dict(zip(games["appid"], games["name"].astype(str)))

    total_ach = int(len(merged))
    total_unlocked = int(merged["achieved"].sum())

    per = merged.groupby("appid").agg(
        total=("achieved", "size"), unlocked=("achieved", "sum")).reset_index()
    per["pct"] = per["unlocked"] / per["total"] * 100
    started = per[per["unlocked"] > 0]
    # Picks (easy wins / abandoned / focus) skip games the player hid (24.18); the
    # totals and the completion table still count every game.
    hide = set(hidden or ())
    pick = started[~started["appid"].isin(hide)]

    data: dict = {
        "total_unlocked": total_unlocked,
        "total_achievements": total_ach,
        "overall_pct": float(total_unlocked / total_ach * 100) if total_ach else 0.0,
        "games_total": int(len(games)),
        "games_started": int(len(started)),
        "games_completed": int(((per["unlocked"] >= per["total"]) & (per["total"] > 0)).sum()),
    }

    have = merged[merged["achieved"] & merged["rarity_pct"].notna()]
    if not have.empty:
        r = have.loc[have["rarity_pct"].idxmin()]
        data["rarest"] = {"name": str(r["display_name"]), "rarity_pct": float(r["rarity_pct"]),
                          "game": gname.get(r["appid"], str(r["appid"]))}

    locked = merged[~merged["achieved"] & merged["rarity_pct"].notna() & ~merged["appid"].isin(hide)]
    locked = _played_locked(locked, games, per)
    data["easy_wins"] = [   # one per name+game, trimmed: some games repeat a name with trailing whitespace
        {"name": row.nm, "rarity_pct": float(row.rarity_pct),
         "game": gname.get(row.appid, str(row.appid))}
        for row in locked.assign(nm=locked["display_name"].astype(str).str.strip())
                         .sort_values("rarity_pct", ascending=False)
                         .drop_duplicates(["appid", "nm"]).head(5).itertuples(index=False)
    ]

    data["abandoned"] = [
        {"game": gname.get(row.appid, str(row.appid)), "pct": float(row.pct),
         "remaining": int(row.total - row.unlocked)}
        for row in pick[pick["pct"] < 10].sort_values("pct").head(5).itertuples(index=False)
    ]

    inprog = pick[pick["pct"] < 100]
    if not inprog.empty:
        f = inprog.assign(remaining=inprog["total"] - inprog["unlocked"]).sort_values("remaining").iloc[0]
        data["focus"] = {"game": gname.get(f["appid"], str(f["appid"])),
                         "remaining": int(f["remaining"]), "pct": float(f["pct"])}

    unlocks = merged.loc[merged["achieved"] & (merged["unlock_time"] > 0), "unlock_time"]
    if not unlocks.empty:
        last = int(unlocks.max())
        data["momentum"] = {
            "last_unlock": pd.to_datetime(last, unit="s").strftime("%Y-%m-%d"),
            # Anchored on the last unlock so a frozen snapshot audits the same every day —
            # it is NOT "the last 30 days" (an idle player would look active; 24.11).
            "unlocks_30d_before_last": int((unlocks >= last - 30 * 86400).sum()),
        }

    data["completion_by_game"] = [
        {"game": gname.get(row.appid, str(row.appid)), "pct": float(round(row.pct, 1))}
        for row in per.sort_values("pct", ascending=False).head(10).itertuples(index=False)
    ]
    return data


def audit_node(state: AgentState, frames: dict[str, pd.DataFrame]) -> AgentState:
    """Flagship: autonomous profile audit. The metric battery is FIXED, so it is
    computed deterministically in pure pandas (22.2) — instant, and it cannot
    crash the sandbox or return bad JSON. The LLM is spent only where it adds
    value: the one-sentence narrative intro. (Open-ended questions keep the
    agent-writes-the-code design on the analysis route.)"""
    try:
        data = _audit_metrics(frames, state.get("steam_id"), (state.get("hidden") or {}).keys())
    except Exception as exc:
        print(f"[audit] metric computation failed: {exc}")
        data = {}

    if not data:
        return {
            "answer": "I couldn't build an audit right now — please try again.",
            "done": True,
        }

    # Short LLM narrative intro (today's date injected so 2026 dates aren't flagged).
    try:
        intro = call_llm(
            f"Today is {date.today().isoformat()}.\nProfile summary JSON:\n{json.dumps(data)[:1500]}",
            model=DEEPSEEK_MODEL_FLASH, system=_AUDIT_NARRATIVE_SYSTEM,
        ).strip()
    except Exception:
        intro = ""

    g = data.get
    parts = ["## 🔍 Profile Audit"]
    if intro:
        parts.append(f"\n{intro}")
    parts.append(
        f"\n**Overview** — {g('total_unlocked', 0)}/{g('total_achievements', 0)} achievements "
        f"({g('overall_pct', 0):.1f}%) · {g('games_started', 0)}/{g('games_total', 0)} games started · "
        f"{g('games_completed', 0)} fully completed"
    )

    rarest = data.get("rarest") or {}
    if rarest.get("name"):
        r = rarest.get("rarity_pct")
        rp = _pct(r) if isinstance(r, (int, float)) else "?"
        parts.append(f"\n**🏆 Rarest flex** — {rarest['name']} ({rp}) in {rarest.get('game', '?')}")

    easy = data.get("easy_wins") or []
    if easy:
        lines = "\n".join(
            f"- **{a.get('name')}** ({_pct(round(a.get('rarity_pct')))} have it) — {a.get('game')}"
            for a in easy if isinstance(a.get("rarity_pct"), (int, float))
        )
        if lines:
            parts.append(f"\n**🟢 Easy wins to grab**\n{lines}")

    abandoned = data.get("abandoned") or []
    if abandoned:
        lines = "\n".join(
            f"- {a.get('game')} — {a.get('pct', 0):.0f}% ({a.get('remaining', 0)} left)"
            for a in abandoned
        )
        parts.append(f"\n**💤 Stalled games**\n{lines}")

    mom = data.get("momentum") or {}
    if mom.get("last_unlock"):
        parts.append(
            f"\n**📈 Momentum** — last unlock {mom['last_unlock']} · "
            f"{mom.get('unlocks_30d_before_last', 0)} in the 30 days up to it"
        )

    focus = data.get("focus") or {}
    if focus.get("game"):
        parts.append(
            f"\n**🎯 Recommended focus** — {focus['game']}, only {focus.get('remaining', 0)} "
            f"achievement{'' if focus.get('remaining') == 1 else 's'} left "
            f"({_pct_left(focus.get('pct', 0), focus.get('remaining', 0))})"
        )
        parts.append(f"\n_Want a roadmap for {focus['game']}? Just ask._")

    # Structured data + intro for rich (React) rendering; markdown `answer` is the fallback.
    audit_data = dict(data)
    audit_data["intro"] = intro
    # The chart is client-rendered from audit_data["completion_by_game"] (19.2).
    return {"answer": "\n".join(parts), "audit": audit_data, "done": True}


def finalize_node(state: AgentState, frames: dict[str, pd.DataFrame]) -> AgentState:
    """Produce the final answer AND self-verify — concurrently.

    finalize (summarize the result) and verify (critique the result) both depend
    only on the computed result, not on each other, so we run them in parallel.
    On the happy path verification is essentially free. If the reviewer rejects
    the result (and budget remains), we set verification_error and route back to
    write_code, discarding this answer.

    The chart is NOT generated here — the UI shows the answer first, then calls
    agent.make_chart() for an answer-first experience."""
    if not state.get("last_result"):
        answer = (
            f"I couldn't compute a reliable answer after {state.get('retries', 0)} attempt(s). "
            f"Last error: {state.get('last_error') or 'unknown'}"
        )
        return {"answer": answer, "done": True}

    interp = state.get("interpretation")
    interp_line = f"INTERPRETATION (mention briefly): {interp}\n" if interp else ""
    # Stable-per-user content (date, memory) FIRST, per-question content last —
    # keeps the longest possible shared prefix for DeepSeek's context cache (19.4).
    finalize_prompt = (
        f"Today's date is {date.today().isoformat()}. Dates in 2026 on or before today are recent "
        "and valid — do NOT call them 'future dates' or data errors.\n\n"
        f"{_memory_line(state)}"
        f"Question: {state['question']}\n\n"
        f"{interp_line}"
        f"Code that produced it:\n{state.get('last_code', '')}\n\n"
        f"Computed result:\n{state['last_result']}\n\n"
        "Write a clear, concise natural-language answer."
    )

    # Run finalize + verify concurrently. Stream the answer's tokens live if a sink
    # is set (web UI); None on the eval path → normal buffered call. Our own pool
    # doesn't inherit contextvars, so the usage collector rides along explicitly.
    sink = state.get("_token_sink")
    usage = current_usage()
    # Proactive insight (UI on, eval off) reads the RESULT, not the answer, so it runs
    # beside finalize + verify instead of after them (24.14: −2–4 s per answer).
    with ThreadPoolExecutor(max_workers=3) as pool:
        fin_fut = pool.submit(
            call_with_usage, usage, call_llm, finalize_prompt, DEEPSEEK_MODEL_FLASH,
            _FINALIZE_SYSTEM, sink
        )
        ver_fut = pool.submit(call_with_usage, usage, _run_verify, state)
        ins_fut = pool.submit(
            call_with_usage, usage, call_llm,
            f"Question: {state['question']}\nResult: {state['last_result']}",
            DEEPSEEK_MODEL_FLASH, _INSIGHT_SYSTEM, None, 1024,
        ) if state.get("with_insight") else None
        answer = fin_fut.result()
        verify_reason = ver_fut.result()
        try:
            raw_insight = ins_fut.result() if ins_fut else ""
        except Exception:
            raw_insight = ""  # optional extra — never lose a good answer over it

    # Reviewer rejected the result and we still have budget → retry (discard answer).
    if verify_reason and state.get("retries", 0) < MAX_RETRIES:
        return {"verification_error": verify_reason}

    chart_pending = bool(_CHART_YES_PATTERNS.search(state.get("question", "")))

    insight = raw_insight.strip() if raw_insight and raw_insight.strip().upper() != "NONE" else None

    return {"answer": answer, "insight": insight, "chart_pending": chart_pending, "done": True}


# ── Routing ───────────────────────────────────────────────────────────────────

def route_after_plan_code(
    state: AgentState,
) -> Literal["execute_code", "howto_search", "clarify", "chitchat", "roadmap", "audit", "time_estimate"]:
    route = state.get("route")
    if route == "howto":
        return "howto_search"
    if route == "clarify":
        return "clarify"
    if route == "chitchat":
        return "chitchat"
    if route == "roadmap":
        return "roadmap"
    if route == "audit":
        return "audit"
    if route == "timecost":
        return "time_estimate"
    return "execute_code"


def route_after_validate(state: AgentState) -> Literal["plan_code", "finalize"]:
    """Retry on a crash/implausible result within budget; otherwise hand a valid
    result to finalize (which also self-verifies, in parallel)."""
    has_problem = state.get("last_error") or state.get("validation_error")
    if has_problem and state.get("retries", 0) < MAX_RETRIES:
        return "plan_code"
    return "finalize"


def route_after_finalize(state: AgentState) -> Literal["plan_code", "end"]:
    """finalize self-verifies in parallel; if it rejected the result and budget
    remains, retry — otherwise the answer stands."""
    if state.get("verification_error") and state.get("retries", 0) < MAX_RETRIES:
        return "plan_code"
    return "end"


# ── Graph ─────────────────────────────────────────────────────────────────────

def build_graph(frames: dict[str, pd.DataFrame]):
    g = StateGraph(AgentState)
    g.add_node("inspect_schema", lambda s: inspect_schema_node(s, frames))
    g.add_node("plan_code",      plan_code_node)
    g.add_node("clarify",        clarify_node)
    g.add_node("chitchat",       chitchat_node)
    g.add_node("roadmap",        lambda s: roadmap_node(s, frames))
    g.add_node("audit",          lambda s: audit_node(s, frames))
    g.add_node("execute_code",   lambda s: execute_code_node(s, frames))
    g.add_node("validate_output", validate_output_node)
    g.add_node("howto_search",   howto_search_node)
    g.add_node("time_estimate",  lambda s: time_estimate_node(s, frames))
    g.add_node("finalize",       lambda s: finalize_node(s, frames))

    g.add_edge(START, "inspect_schema")
    g.add_edge("inspect_schema", "plan_code")
    g.add_conditional_edges("plan_code", route_after_plan_code)
    g.add_edge("execute_code", "validate_output")
    g.add_conditional_edges("validate_output", route_after_validate,
                            {"plan_code": "plan_code", "finalize": "finalize"})
    g.add_conditional_edges("finalize", route_after_finalize,
                            {"plan_code": "plan_code", "end": END})
    g.add_edge("clarify", END)        # clarify yields a question back to the user
    g.add_edge("chitchat", END)       # chitchat yields a friendly reply itself
    g.add_edge("roadmap", END)        # roadmap yields the full plan itself
    g.add_edge("audit", END)          # audit yields the full report itself
    g.add_edge("howto_search", END)   # how-to node yields the final answer itself
    g.add_edge("time_estimate", END)  # time-estimate node yields the final answer itself
    return g.compile()

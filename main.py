"""
BolKhata server: one FastAPI app.

  GET  /               -> the web page (static/index.html)
  POST /api/chat       -> one user turn (text from browser speech recognition) -> agent reply
  POST /api/tts        -> reply text -> mp3 (Edge neural voice); browser falls back to speechSynthesis
  GET  /api/ledger     -> table data for the live ledger
  POST /api/reset      -> forget the conversation (the khata itself stays)

Run:  uvicorn main:app --reload
"""

import json
import os
import re
from pathlib import Path

import edge_tts
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from openai import OpenAI, RateLimitError
from pydantic import BaseModel

import tools

load_dotenv()
HERE = Path(__file__).parent

# Any OpenAI-compatible endpoint works. Default: Groq free tier (fast, supports tool calls).
# max_retries=0: on a rate limit we switch model ourselves instead of the SDK waiting silently (dead air).
llm = OpenAI(api_key=os.getenv("LLM_API_KEY", "missing"),
             base_url=os.getenv("LLM_BASE_URL", "https://api.groq.com/openai/v1"), max_retries=0, timeout=20)
# Groq free tier: EACH model gets 100 requests/day and 8k tokens/minute. Listing several models
# (comma-separated) means when one hits its limit the next one answers, instead of the bot going silent.
MODELS = [m.strip() for m in os.getenv(
    "LLM_MODEL", "openai/gpt-oss-120b,openai/gpt-oss-20b,qwen/qwen3.8-27b").split(",") if m.strip()]
# gpt-oss is a reasoning model: "low" keeps replies ~1 s (only sent to gpt-oss models).
REASONING_EFFORT = os.getenv("LLM_REASONING_EFFORT", "low")
TTS_VOICE = os.getenv("TTS_VOICE", "en-IN-NeerjaNeural")  # Indian-English voice reads Roman Hinglish best
SYSTEM_PROMPT = (HERE / "system_prompt.md").read_text(encoding="utf-8")

MAX_HISTORY = 14          # messages resent per turn: Groq free tier is 8k tokens/minute, so keep this small
MAX_TOOL_ROUNDS = 4       # safety stop for tool-call loops
sessions: dict[str, list[dict]] = {}

tools.init_db()
app = FastAPI(title="BolKhata")


# ------------------------------------------------------ confirmation guard
# The prompt TELLS the model to read the amount back and wait for "haan".
# This makes it a hard rule: a money-writing tool only runs if
#   (a) the previous assistant message contained that exact number, and
#   (b) the latest user message is a yes (and not a no).
# So "pachaas" misheard as "pachis" can't reach the database unconfirmed.

# Deliberately NOT counting "likh do" / "kar do" as yes: those appear in the original request too.
YES = re.compile(r"\b(haan|haa|han|ha|hanji|haanji|yes|yeah|yep|yup|ok|okay|theek|thik|sahi|correct|right|"
                 r"bilkul|confirm)\b|हाँ|हां|हा|ठीक|सही|बिल्कुल", re.IGNORECASE)
MAX_YES_WORDS = 6  # a confirmation is short; a long sentence is a new request, even if it contains "ok"
NO = re.compile(r"\b(nahi|nahin|nai|no|nope|galat|wrong|mat|ruko|cancel)\b|नहीं|नही|गलत|मत", re.IGNORECASE)


def numbers_in(text: str) -> list[float]:
    return [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text or "")]


def confirmation_problem(history: list[dict], amount: float) -> str | None:
    """Return None if the write is allowed, else a reason (sent back to the model)."""
    users = [m for m in history if m["role"] == "user"]
    last_user = users[-1]["content"] if users else ""
    # last assistant *text* message before the latest user message
    idx = max(i for i, m in enumerate(history) if m["role"] == "user")
    prev_bot = next((m.get("content") or "" for m in reversed(history[:idx])
                     if m["role"] == "assistant" and m.get("content")), "")
    if NO.search(last_user) or not YES.search(last_user) or len(last_user.split()) > MAX_YES_WORDS:
        return "User has not said yes yet."
    if not any(abs(n - amount) < 0.01 for n in numbers_in(prev_bot)):
        return f"Your last message did not read back the amount {amount:g} in digits."
    return None


# ------------------------------------------------------------- agent loop

def complete(messages: list[dict]):
    """One LLM call; on a rate limit, fall through to the next model in MODELS."""
    for model in MODELS:
        extra = {"reasoning_effort": REASONING_EFFORT} if REASONING_EFFORT and "gpt-oss" in model else {}
        try:
            resp = llm.chat.completions.create(
                model=model, messages=messages, tools=tools.TOOL_SCHEMAS, temperature=0.2,
                max_tokens=1024,  # includes hidden reasoning tokens; 200 cut replies off mid-sentence
                **extra)
            return resp.choices[0].message
        except RateLimitError as e:
            print(f"{model} rate-limited, trying next model")
            last = e
    raise last


def clean_reply(text: str) -> str:
    """Reasoning models occasionally repeat a sentence; never speak the same sentence twice."""
    seen, out = set(), []
    for s in re.split(r"(?<=[.?!])\s+|\.{3,}|\n+", text.strip()):
        s = s.strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return " ".join(out)


def trimmed(history: list[dict]) -> list[dict]:
    """Last MAX_HISTORY messages, cut at a user message so no tool result loses its tool call."""
    recent = history[-MAX_HISTORY:]
    first_user = next((i for i, m in enumerate(recent) if m["role"] == "user"), 0)
    return recent[first_user:]


def run_agent(session_id: str, user_text: str) -> tuple[str, list[dict]]:
    history = sessions.setdefault(session_id, [])
    history.append({"role": "user", "content": user_text})
    actions = []  # tool calls that happened this turn, shown in the UI

    for _ in range(MAX_TOOL_ROUNDS):
        msg = complete([{"role": "system", "content": SYSTEM_PROMPT}] + trimmed(history))
        if not msg.tool_calls:
            reply = clean_reply(msg.content or "") or "Sorry, phir se boliye?"
            history.append({"role": "assistant", "content": reply})
            return reply, actions

        history.append({"role": "assistant", "content": msg.content or "",
                        "tool_calls": [tc.model_dump() for tc in msg.tool_calls]})
        says = []
        for tc in msg.tool_calls:
            name = tc.function.name
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            if name not in tools.TOOL_FUNCTIONS:
                result = {"status": "error", "message": f"Unknown tool {name}"}
            elif name in tools.WRITE_TOOLS and (problem := confirmation_problem(
                    history, float(args.get(tools.WRITE_TOOLS[name], 0) or 0))):
                result = {"status": "not_saved", "message": problem +
                          " Read back name and amount in digits and ask 'sahi hai?' first."}
            else:
                try:
                    result = tools.TOOL_FUNCTIONS[name](**args)
                except TypeError as e:  # model sent a bad/missing argument
                    result = {"status": "error", "message": str(e)}
            actions.append({"tool": name, "args": args, "result": result})
            history.append({"role": "tool", "tool_call_id": tc.id, "content": json.dumps(result)})
            says.append(tools.spoken_reply(name, result))

        # Every tool succeeded -> speak the fixed sentence(s), no second LLM call.
        # Anything else (blocked, unclear name, error) -> loop: the LLM asks the user.
        if all(says):
            reply = " ".join(says)
            history.append({"role": "assistant", "content": reply})
            return reply, actions

    reply = "Kuch gadbad ho gayi, ek baar phir boliye."
    history.append({"role": "assistant", "content": reply})
    return reply, actions


# --------------------------------------------------------------- routes

class ChatIn(BaseModel):
    session_id: str
    text: str


class TtsIn(BaseModel):
    text: str


@app.post("/api/chat")
def chat(body: ChatIn):
    text = body.text.strip()
    if not text:
        raise HTTPException(400, "empty text")
    try:
        reply, actions = run_agent(body.session_id, text)
    except Exception as e:  # LLM down / rate-limited: say so out loud instead of hanging
        print("LLM error:", repr(e))
        history = sessions.get(body.session_id, [])
        while history and history[-1]["role"] != "user":  # drop this half-finished turn
            history.pop()
        if history:
            history.pop()
        if isinstance(e, RateLimitError):
            reply = "Free limit poori ho gayi, bas 20-30 second ruk ke phir boliye."
        else:
            reply = "Server se jawab nahi aaya, ek second baad phir boliye."
        actions = []
    return {"reply": reply, "actions": actions, "ledger": tools.ledger_snapshot()}


@app.post("/api/tts")
async def tts(body: TtsIn):
    audio = b""
    async for chunk in edge_tts.Communicate(body.text, TTS_VOICE, rate="+8%").stream():
        if chunk["type"] == "audio":
            audio += chunk["data"]
    return Response(audio, media_type="audio/mpeg")


@app.get("/api/ledger")
def ledger():
    return tools.ledger_snapshot()


@app.post("/api/reset")
def reset(body: ChatIn):
    sessions.pop(body.session_id, None)
    return {"ok": True}


app.mount("/", StaticFiles(directory=HERE / "static", html=True), name="static")

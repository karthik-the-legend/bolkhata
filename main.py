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
from openai import OpenAI
from pydantic import BaseModel

import tools

load_dotenv()
HERE = Path(__file__).parent

# Any OpenAI-compatible endpoint works. Default: Groq free tier (fast, supports tool calls).
llm = OpenAI(api_key=os.getenv("LLM_API_KEY", "missing"),
             base_url=os.getenv("LLM_BASE_URL", "https://api.groq.com/openai/v1"))
MODEL = os.getenv("LLM_MODEL", "llama-3.3-70b-versatile")
TTS_VOICE = os.getenv("TTS_VOICE", "en-IN-NeerjaNeural")  # Indian-English voice reads Roman Hinglish best
SYSTEM_PROMPT = (HERE / "system_prompt.md").read_text(encoding="utf-8")

MAX_HISTORY = 24          # messages kept per session (keeps the prompt short = low latency)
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

def run_agent(session_id: str, user_text: str) -> tuple[str, list[dict]]:
    history = sessions.setdefault(session_id, [])
    history.append({"role": "user", "content": user_text})
    actions = []  # tool calls that happened this turn, shown in the UI

    for _ in range(MAX_TOOL_ROUNDS):
        resp = llm.chat.completions.create(
            model=MODEL,
            messages=[{"role": "system", "content": SYSTEM_PROMPT}] + history[-MAX_HISTORY:],
            tools=tools.TOOL_SCHEMAS,
            temperature=0.2,
            max_tokens=200,
        )
        msg = resp.choices[0].message
        if not msg.tool_calls:
            reply = (msg.content or "").strip() or "Sorry, phir se boliye?"
            history.append({"role": "assistant", "content": reply})
            return reply, actions

        history.append({"role": "assistant", "content": msg.content or "",
                        "tool_calls": [tc.model_dump() for tc in msg.tool_calls]})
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
        sessions.get(body.session_id, []).pop()  # drop the unanswered user turn
        reply, actions = "Server se jawab nahi aaya, ek second baad phir boliye.", []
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

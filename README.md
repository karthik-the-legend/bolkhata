# BolKhata - bol ke hisaab

A voice-first khata (ledger) for hostel roommates and kirana shops. You speak in Hinglish -
*"Raju ke khate mein 65 rupaye chai-samosa likh do"*, *"Rohan aur Amit ke saath 180 ka dinner split kar do"* -
the agent reads the amount back, waits for your "haan", writes the entry to a SQLite ledger, and tells you the new balance.
The ledger table on the same page updates live.

**Why voice:** the person logging udhaar is usually busy: a shopkeeper with a customer in front of them and hands full,
or a roommate splitting the bill at the table. Opening a spreadsheet and typing "Raju / 65 / chai" in that moment is why
paper khatas still win. Saying one sentence is faster than any form.

## Run it (5 minutes)

```powershell
cd D:\bolkhata
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy .env.example .env      # then paste a free Groq key from https://console.groq.com/keys
.venv\Scripts\python -m uvicorn main:app --port 8000
```

Open **http://localhost:8000 in Chrome or Edge**, allow the mic, press the mic button once and talk.
It keeps listening after each reply (press again to stop; press while it is talking to interrupt).

To let a friend try it on their phone: `cloudflared tunnel --url http://localhost:8000` gives a temporary https link
(the browser mic only works on https or localhost).

## Stack and why

| Piece | Choice | Why |
|---|---|---|
| Speech-to-text | Browser Web Speech API (`en-IN` or `hi-IN`) | Free, no key, streams words while you talk, `en-IN` returns Hinglish in Roman script with digits ("180"). |
| Brain + tools | Groq `openai/gpt-oss-120b` (falls back to `gpt-oss-20b`, then `qwen3.8-27b`) via the OpenAI SDK | Free tier, ~1 s per turn, reliable function calling. Any OpenAI-compatible endpoint works by changing `.env`. |
| Text-to-speech | `edge-tts` (`en-IN-NeerjaNeural`), fallback to the browser voice | Free neural Indian voice that reads Roman Hinglish naturally. |
| Backend | FastAPI + SQLite, one process | Nothing to deploy or configure. |

**Deliberately not built**
1. **Login / multiple khatas** - one ledger per server. Auth adds hours and nothing to the voice problem.
2. **Real-time speech-to-speech models (OpenAI Realtime / Gemini Live)** - lower latency, but paid or quota-limited, and harder to put a hard confirmation guard in front of the database. A turn-based pipeline lets code check every write.
3. **WhatsApp / SMS reminders to people who owe money** - the obvious next feature, but it needs a paid number and consent handling.
4. Also skipped: receipt OCR, multi-currency, editing old entries (undo covers the last one), splits where someone else paid.

## Files

| File | What it is |
|---|---|
| `main.py` | FastAPI routes, the agent loop (LLM -> tool call -> spoken reply), model fallback, and the **confirmation guard** |
| `tools.py` | The 4 tools (`log_transaction`, `split_expense`, `get_balance`, `undo_last_transaction`), their JSON schemas, SQLite, name matching, and the fixed sentences spoken after a successful tool call |
| `system_prompt.md` | The agent's prompt (loaded at startup, edit and restart) |
| `static/index.html` | The whole UI: mic loop, chat, live ledger table |

**Adding a tool live:** write a function in `tools.py`, add a `_fn(...)` schema to `TOOL_SCHEMAS`, add it to `TOOL_FUNCTIONS`. If it moves money, also add it to `WRITE_TOOLS` so it gets the confirmation guard.

## How it handles the things that go wrong

**1. Mishearing a number ("pachaas" -> "pachis", "65" -> "75").**
The prompt says: always read back name + amount in digits and ask "sahi hai?". But prompts are suggestions, so
`main.py::confirmation_problem` enforces it in code: a money-writing tool only runs if the *previous* bot message
contained that exact number **and** the user's latest message is a yes ("haan", "ok", "sahi", "हाँ") and not a no.
Otherwise the tool returns `not_saved` and the model has to ask. The UI shows each tool call (✓ saved / ⏸ blocked), so
you can see the guard working.

**2. Similar or misheard names (Rohan / Rohit, Amit / Ameet, "Raju bhai" / "Raju").**
`tools.py::resolve_person` strips honorifics (bhai, ji, bhaiya), normalises Hinglish spellings (ee->i, sh->s ...) and
fuzzy-matches against people already in the khata. A close-but-not-exact name is **never** silently created; the tool
returns `name_unclear` with suggestions and the agent asks "Rohan ya Rohit, ya naya naam?". A split is all-or-nothing,
so one unclear name writes nothing.
Cost: genuinely different similar names (Karan / Kiran) need one extra "naya naam" the first time.

**3. Fan noise, pauses mid-sentence, talking over the bot.**
- Noise: transcripts under 2 characters are dropped; the prompt says to answer "samjha nahi, phir se boliye" to nonsense instead of guessing.
- Pauses: the page waits 1.5 s of silence after the last word before sending, so "Raju ke khate mein... 65 rupaye" stays one sentence.
- Echo/barge-in: the mic is **off** while the bot speaks, so the bot never hears itself. To interrupt, tap the mic: speech stops and it listens. (Hands-free barge-in would need echo cancellation; see "next week".)
- Noisy place: there is a type box as a fallback; same agent, same guard.

Also: if the LLM is down or rate-limited, the bot *says* so instead of hanging; if Edge TTS fails, it falls back to the browser voice.

**4. The bot claiming something it didn't do.**
After a successful tool call, the spoken reply ("Likh diya. Ab Raju se 65 rupaye lene hain.") is built by code from the
database result (`tools.py::spoken_reply`), not written by the LLM. The LLM only talks when it has to ask something.
So a balance the bot says out loud always came from SQLite.

## Failure log (from my own testing, before the friend test)

| What broke | Why | Fix |
|---|---|---|
| Every reply was "Server se jawab nahi aaya" | Groq had retired the model I picked (`llama-3.3-70b-versatile`, 404) | Switched to `openai/gpt-oss-120b` |
| Replies came back empty or cut mid-sentence ("180 ka dinner, aap, Rohan aur Amit mein,") | gpt-oss is a reasoning model; its hidden thinking used up my 200-token limit | `reasoning_effort=low`, `max_tokens=1024` |
| Turns took 16-37 s | Free tier = 8,000 tokens/minute; each turn sent the prompt twice; the SDK silently waited and retried | Spoken reply built in code after a save (1 LLM call instead of 2), shorter history, no silent retries |
| The model's reasoning was spoken aloud ("Likh diya. Rhis? User wants balance? Actually...") | Leak in the second LLM call after a tool result | Same fix: that second call no longer happens on success |
| A reply repeated itself ("...sahi hai?...Raju ke khate mein 17 rupaye, sahi hai?") | Reasoning-model glitch | `clean_reply` drops repeated sentences |
| Free key allows only **100 requests/day per model** | Groq free-tier limit; my tests used 62 in an hour | Fallback chain over 3 models (each has its own quota) |
| The model tried to save a split before asking | Prompt rules are not guarantees | The code guard blocked it (`not_saved`); the model then asked "sahi hai?" |

## Known limitations (honest list)

- After a name clarification ("Amit ya Ameet?" -> "Amit"), the guard makes the bot read the amount back once more, because the clarifying question didn't contain the amount. One extra "haan", but safe.
- Free-tier quota: roughly 100-150 spoken turns a day across the 3 models. Enough for a demo, not for a real shop.

- Voice only works in Chrome / Edge (Web Speech API). Firefox gets the type box. Chrome sends the audio to Google for recognition.
- The ledger and conversation are not per-user: anyone with the link writes to the same khata.
- Edge TTS is an unofficial endpoint; first reply can take ~1-2 s of audio generation.
- Only "I paid" splits. "Rohan paid for all three of us" has to be logged as a `received` entry.

## Submission note (fill in after real tests)

- **Who it is for:** _..._
- **What broke and what I did:** _..._
- **What the other person said / did:** _..._
- **Next week:** WhatsApp "aapka 245 baaki hai" reminders with a one-tap UPI link; per-shop login; streaming TTS for faster replies; a 50-sentence Hinglish test set run on every prompt change.
- **Tools / AI used:** Claude Code (pair-programming), Groq (gpt-oss-120b / gpt-oss-20b / Qwen), Web Speech API, Microsoft Edge TTS, FastAPI, SQLite.

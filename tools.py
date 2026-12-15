"""
BolKhata tools: everything the voice agent can *do*.

Each tool is:
  1. a plain Python function (the real work, talks to SQLite), and
  2. a JSON schema in TOOL_SCHEMAS (what the LLM sees).

To add a tool live: write the function, add its schema to TOOL_SCHEMAS,
add it to TOOL_FUNCTIONS. That's it - main.py picks it up automatically.

Sign convention (from the khata owner's point of view):
  balance > 0  -> that person owes ME
  balance < 0  -> I owe THEM
"""

import difflib
import re
import sqlite3
import time
from pathlib import Path

DB_PATH = Path(__file__).parent / "khata.db"


# ---------------------------------------------------------------- database

def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with db() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS entries (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                batch      INTEGER NOT NULL,      -- one voice command = one batch (a split writes several rows)
                person     TEXT    NOT NULL,
                amount     REAL    NOT NULL,      -- signed: + they owe me, - I owe them / they paid back
                note       TEXT    NOT NULL DEFAULT '',
                created_at REAL    NOT NULL,
                undone     INTEGER NOT NULL DEFAULT 0
            )"""
        )


def known_people() -> list[str]:
    with db() as conn:
        rows = conn.execute("SELECT DISTINCT person FROM entries WHERE undone = 0").fetchall()
    return [r["person"] for r in rows]


def balance_of(person: str) -> float:
    with db() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS bal FROM entries WHERE person = ? AND undone = 0",
            (person,),
        ).fetchone()
    return round(row["bal"], 2)


def write_batch(rows: list[tuple[str, float, str]]) -> int:
    """Insert several (person, amount, note) rows as one undoable batch."""
    now = time.time()
    with db() as conn:
        batch = (conn.execute("SELECT COALESCE(MAX(batch), 0) + 1 FROM entries").fetchone()[0])
        conn.executemany(
            "INSERT INTO entries (batch, person, amount, note, created_at) VALUES (?, ?, ?, ?, ?)",
            [(batch, p, round(a, 2), n, now) for p, a, n in rows],
        )
    return batch


# ------------------------------------------------------- name resolution
# The #1 real-world failure: STT hears "Rohit" when you said "Rohan", or the
# user says "Raju bhai" one day and "Raju" the next. We never silently create
# a near-duplicate person: we ask the model to clarify instead.

HONORIFICS = r"\b(bhai|bhaiya|bhaiyya|ji|sir|didi|uncle|aunty|bro)\b"


def clean_name(name: str) -> str:
    name = re.sub(HONORIFICS, "", name.strip(), flags=re.IGNORECASE)
    return " ".join(name.split()).title()


def sound_key(name: str) -> str:
    """Rough Hinglish spelling normaliser so 'Ameet'~'Amit', 'Shaurya'~'Sorya'."""
    k = name.lower()
    for a, b in (("ee", "i"), ("oo", "u"), ("aa", "a"), ("sh", "s"), ("ph", "f"), ("w", "v"), ("z", "j")):
        k = k.replace(a, b)
    return re.sub(r"([bcdfgjklmnpqrstvxy])h", r"\1", k)  # 'Bharat' ~ 'Barat', 'Rohit' keeps the h after a vowel


def similar_people(name: str, people: list[str]) -> list[str]:
    keys = {sound_key(p): p for p in people}
    hits = difflib.get_close_matches(sound_key(name), list(keys), n=3, cutoff=0.6)
    return [keys[h] for h in hits]


def resolve_person(name: str, new_person: bool = False) -> tuple[str | None, dict | None]:
    """Return (canonical_name, None) or (None, error_for_the_model)."""
    wanted = clean_name(name)
    if not wanted:
        return None, {"status": "error", "message": "Naam samajh nahi aaya. Ask the user for the name."}
    people = known_people()
    for p in people:
        if p.lower() == wanted.lower():
            return p, None
    if new_person:
        return wanted, None
    close = similar_people(wanted, people)
    if close:
        return None, {
            "status": "name_unclear",
            "heard": wanted,
            "did_you_mean": close,
            "message": "Not saved. Ask the user which person they meant, or if it is a new person "
                       "(then call again with new_person=true).",
        }
    return wanted, None  # genuinely new name, nothing similar on record


# ------------------------------------------------------------------ tools

def log_transaction(person: str, amount: float, direction: str, note: str = "",
                    new_person: bool = False) -> dict:
    """direction: 'gave' = I gave them money / goods on udhaar (they owe more).
                  'received' = they paid me back / paid on my behalf (they owe less)."""
    if amount <= 0:
        return {"status": "error", "message": "Amount must be positive."}
    if direction not in ("gave", "received"):
        return {"status": "error", "message": "direction must be 'gave' or 'received'."}
    name, err = resolve_person(person, new_person)
    if err:
        return err
    signed = amount if direction == "gave" else -amount
    write_batch([(name, signed, note)])
    return {"status": "saved", "person": name, "amount": amount, "direction": direction,
            "note": note, "new_balance": balance_of(name)}


def split_expense(total: float, people: list[str], note: str = "", include_me: bool = True,
                  new_people: list[str] | None = None) -> dict:
    """I paid `total`; split equally between me (if include_me) and `people`.
    Each person then owes me their share."""
    if total <= 0 or not people:
        return {"status": "error", "message": "Need a positive total and at least one person."}
    new_people = [clean_name(n).lower() for n in (new_people or [])]
    names = []
    for p in people:
        name, err = resolve_person(p, clean_name(p).lower() in new_people)
        if err:
            return err  # nothing written: a split is all-or-nothing
        names.append(name)
    share = round(total / (len(names) + (1 if include_me else 0)), 2)
    write_batch([(n, share, f"{note} (split {total:g})".strip()) for n in names])
    return {"status": "saved", "total": total, "share_each": share,
            "balances": {n: balance_of(n) for n in names}}


def get_balance(person: str = "") -> dict:
    """One person's balance, or everyone's if person is empty."""
    if not person:
        return {"status": "ok", "balances": {p: balance_of(p) for p in known_people()}}
    name, err = resolve_person(person)
    if err:
        return err
    if name not in known_people():
        return {"status": "ok", "person": name, "balance": 0, "message": "No entries for this person yet."}
    return {"status": "ok", "person": name, "balance": balance_of(name)}


def undo_last_transaction() -> dict:
    """Soft-delete the most recent batch (so even 'undo' can be audited)."""
    with db() as conn:
        row = conn.execute("SELECT MAX(batch) AS b FROM entries WHERE undone = 0").fetchone()
        if row["b"] is None:
            return {"status": "error", "message": "Khata khaali hai, undo karne ko kuch nahi."}
        undone = conn.execute("SELECT person, amount, note FROM entries WHERE batch = ?",
                              (row["b"],)).fetchall()
        conn.execute("UPDATE entries SET undone = 1 WHERE batch = ?", (row["b"],))
    return {"status": "undone", "removed": [dict(r) for r in undone],
            "balances": {r["person"]: balance_of(r["person"]) for r in undone}}


# --------------------------------------------- what the bot says back
# After a successful tool call the spoken reply is built HERE from the database
# result, not by the LLM. So the bot can never say a balance the DB didn't
# return, and we save a second LLM call per turn (half the latency + tokens).

def rs(x: float) -> str:
    return str(int(x)) if float(x).is_integer() else f"{x:.2f}"


def balance_sentence(name: str, bal: float, now: str = "Ab ") -> str:
    if bal > 0:
        return f"{now}{name} se {rs(bal)} rupaye lene hain."
    if bal < 0:
        return f"{now}aapko {name} ko {rs(-bal)} rupaye dene hain."
    return f"{name} ka hisaab barabar hai."


def spoken_reply(tool: str, result: dict) -> str | None:
    """Fixed Hinglish sentence for a successful result, or None to let the LLM handle it."""
    s = result.get("status")
    if tool == "log_transaction" and s == "saved":
        return "Likh diya. " + balance_sentence(result["person"], result["new_balance"])
    if tool == "split_expense" and s == "saved":
        return (f"Likh diya, sabka hissa {rs(result['share_each'])} rupaye. "
                + " ".join(balance_sentence(n, b) for n, b in result["balances"].items()))
    if tool == "undo_last_transaction" and s == "undone":
        return "Cancel kar diya. " + " ".join(balance_sentence(n, b) for n, b in result["balances"].items())
    if tool == "get_balance" and s == "ok":
        if "balances" in result:
            if not result["balances"]:
                return "Khata abhi khaali hai."
            return " ".join(balance_sentence(n, b, "") for n, b in result["balances"].items())
        return balance_sentence(result["person"], result["balance"], "")
    return None


# ---------------------------------------------------- what the LLM sees

TOOL_FUNCTIONS = {
    "log_transaction": log_transaction,
    "split_expense": split_expense,
    "get_balance": get_balance,
    "undo_last_transaction": undo_last_transaction,
}

# Tools that change money. main.py refuses to run these unless the user has
# just said "haan" to a read-back that contained the exact amount.
WRITE_TOOLS = {"log_transaction": "amount", "split_expense": "total"}


def _fn(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": required}}}


TOOL_SCHEMAS = [
    _fn("log_transaction",
        "Save ONE entry in the khata. Only call after the user said yes to your read-back of name + amount.",
        {"person": {"type": "string", "description": "Person's name in Roman script, e.g. 'Raju'"},
         "amount": {"type": "number", "description": "Amount in rupees, positive"},
         "direction": {"type": "string", "enum": ["gave", "received"],
                       "description": "'gave' = I gave money / they took goods on udhaar (they owe me more). "
                                      "'received' = they paid me back or paid for me (they owe me less)."},
         "note": {"type": "string", "description": "Short item/reason, e.g. 'chai-samosa'"},
         "new_person": {"type": "boolean", "description": "true only if the user confirmed this is a NEW person"}},
        ["person", "amount", "direction"]),
    _fn("split_expense",
        "I paid a bill; split it equally. Each listed person then owes me their share. "
        "Only call after the user said yes to your read-back of the total and the names.",
        {"total": {"type": "number", "description": "Full bill amount in rupees"},
         "people": {"type": "array", "items": {"type": "string"}, "description": "Other people (not me)"},
         "note": {"type": "string"},
         "include_me": {"type": "boolean", "description": "Whether I also take a share (default true)"},
         "new_people": {"type": "array", "items": {"type": "string"},
                        "description": "Names the user confirmed are new people"}},
        ["total", "people"]),
    _fn("get_balance",
        "Read balances. Positive = they owe me, negative = I owe them. Empty person = everyone.",
        {"person": {"type": "string"}}, []),
    _fn("undo_last_transaction", "Remove the most recent saved command (a whole split counts as one).", {}, []),
]


# ------------------------------------------------- for the web page table

def ledger_snapshot(limit: int = 15) -> dict:
    with db() as conn:
        rows = conn.execute(
            "SELECT id, batch, person, amount, note, created_at FROM entries WHERE undone = 0 "
            "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return {"entries": [dict(r) for r in rows],
            "balances": {p: balance_of(p) for p in sorted(known_people())}}

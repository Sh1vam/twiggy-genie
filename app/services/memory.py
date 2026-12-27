"""Per-user memory for personalisation: short notes taken from what the user says about themselves.

Only code writes it, and only from the user's own chat message, never from the model or from restaurant text, so an injected
description cannot plant a lasting "preference". Notes can only narrow choices or rank them; diet, allergen, budget and
confirmation rules are enforced elsewhere and cannot be loosened by anything stored here.
"""
from __future__ import annotations

import asyncio
import re

from sqlalchemy import delete, select

from ..db import SessionLocal
from ..models import UserMemory
from . import safety

MAX_NOTES = 30
_ORDERING = re.compile(r"\b(order|get|add|show|menu|find|suggest|recommend|want|under|below|hungry|usual|last|reorder|eat (now|today|tonight)|please)\b")
_END = r"(?=[.,!;?]|\s+(?:so|but|and (?:order|get|add|show|find))\b|$)"
_LIKE = re.compile(r"\bi (?:really |always )?(?:like|love|prefer|enjoy|am a fan of) (?!to (?:order|get|have|see))(.{2,60}?)" + _END)
_DISLIKE = re.compile(r"\bi (?:really )?(?:hate|dislike|don'?t like|do not like|can'?t stand|never eat|don'?t eat|do not eat|avoid) (.{2,60}?)" + _END)
_ALWAYS = re.compile(r"^\s*(?:please )?(?:remember|note|keep in mind)(?: that)?[:,]? (.{3,140}?)[.!]*$|^\s*(always .{3,100}?)[.!]*$")
_NAME = re.compile(r"\bcall me ([a-z]{2,20})\b(?! (?:a|an|the)\b)")
_ALLERGY = re.compile(r"\bi(?:'m| am)(?: badly| severely)? allergic to [^.!?;]+|\bi have (?:a |an )?[a-z ]{2,30}allerg(?:y|ies)")
_RECALL = re.compile(r"\bwhat (?:do|did) you (?:remember|know)\b|\bmy preferences\b|\b(?:show|list) (?:my )?(?:memory|preferences)\b")
_FORGET_ALL = re.compile(r"\bforget (?:everything|all(?: about me)?|my (?:preferences|memory))\b|\bclear (?:my )?(?:preferences|memory)\b")
_FORGET = re.compile(r"^\s*(?:please )?forget (?:that |about )?(?!it\b)(.{2,80}?)[.!]*$")
_NOISE = {"that", "i", "like", "love", "prefer", "my", "the", "a", "about", "am", "to", "of", "dont", "don't", "food", "it", "is", "me"}


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip(" .,!;:'\"")[:150]


def extract(text: str) -> list[tuple[str, str]]:
    """(kind, note) pairs stated in one message."""
    low = (text or "").lower().replace("\u2019", "'")
    out: list[tuple[str, str]] = []
    likes = [m.group(1) for m in _LIKE.finditer(low)]
    dislikes = [m.group(1) for m in _DISLIKE.finditer(low)]
    if m := _ALWAYS.match(low):
        note = _clean(m.group(1) or m.group(2))
        if not (likes or dislikes or _ALLERGY.search(low)):
            out.append(("note", note))
    for kind, found in (("like", likes), ("dislike", dislikes)):
        for item in found:
            item = _clean(re.sub(r"^(?:it |my food |the food |food )+", "", item))
            if re.search(r"spic|chilli|teekha", item):
                mild = kind == "dislike" or re.search(r"less|not|mild|low|no ", item)
                out.append(("spice", "mild" if mild else "spicy"))
            elif item and item not in ("it", "that", "this", "them"):
                out.append((kind, item))
    if m := _ALLERGY.search(low):
        out += [("allergy", a) for a in sorted(safety.stated_allergens(m.group(0)))]
    if m := _NAME.search(low):
        out.append(("name", m.group(1).title()))
    return out


def notes(db, user_id: str) -> list[str]:
    rows = db.scalars(select(UserMemory).where(UserMemory.user_id == user_id).order_by(UserMemory.id))
    return [f"{r.kind}: {r.text}" for r in rows]


def save(db, user_id: str, found: list[tuple[str, str]]) -> None:
    for kind, text in found:
        same = select(UserMemory).where(UserMemory.user_id == user_id, UserMemory.kind == kind)
        if kind not in ("spice", "name"):          # spice level and name have one current value
            same = same.where(UserMemory.text == text)
        for old in db.scalars(same):
            db.delete(old)
        opposite = {"like": "dislike", "dislike": "like"}.get(kind)
        if opposite:
            db.execute(delete(UserMemory).where(UserMemory.user_id == user_id, UserMemory.kind == opposite, UserMemory.text == text))
        db.add(UserMemory(user_id=user_id, kind=kind, text=text))
    db.flush()
    ids = list(db.scalars(select(UserMemory.id).where(UserMemory.user_id == user_id).order_by(UserMemory.id.desc()).offset(MAX_NOTES)))
    if ids:
        db.execute(delete(UserMemory).where(UserMemory.id.in_(ids)))
    db.commit()


def handle(db, user_id: str, text: str) -> tuple[str | None, list[str]]:
    """Apply a message to memory. Returns (reply, saved): a reply means the message was only about memory."""
    low = (text or "").lower().replace("\u2019", "'")
    if _FORGET_ALL.search(low):
        db.execute(delete(UserMemory).where(UserMemory.user_id == user_id))
        db.commit()
        return "Done. I've forgotten what you told me about yourself.", []
    if _RECALL.search(low):
        have = notes(db, user_id)
        return ("Here is what I remember:\n" + "\n".join(f"- {n}" for n in have) + "\nSay \"forget ...\" to remove anything." if have
                else "Nothing yet. Tell me things like \"I like it less spicy\" or \"remember that I love paneer\"."), []
    if m := _FORGET.match(low):
        words = {w for w in re.findall(r"[a-z']+", m.group(1)) if w not in _NOISE}
        rows = list(db.scalars(select(UserMemory).where(UserMemory.user_id == user_id)))
        gone = [r for r in rows if words and any(w.rstrip("s") in f"{r.kind} {r.text}" for w in words)]
        for r in gone:
            db.delete(r)
        db.commit()
        return (f"Forgotten: {', '.join(r.text for r in gone)}." if gone else "I don't have anything like that saved."), []
    found = extract(low)
    if not found:
        return None, []
    save(db, user_id, found)
    saved = [f"{k}: {t}" for k, t in found]
    only_about_memory = bool(re.match(r"^\s*(please )?(remember|note|keep in mind|always|call me)\b", low)) or not _ORDERING.search(low)
    return (f"Got it, I'll remember that ({'; '.join(saved)})." if only_about_memory else None), saved


class DbMemory:
    """What the agent runtime talks to (kept out of MCP on purpose: only the user's own words may write here)."""

    def __init__(self, user_id: str):
        self.user_id = user_id

    def _run(self, text: str):
        with SessionLocal() as db:
            return handle(db, self.user_id, text)

    async def process(self, text: str) -> tuple[str | None, list[str]]:
        return await asyncio.to_thread(self._run, text)

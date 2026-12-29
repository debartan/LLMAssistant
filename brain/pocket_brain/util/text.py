"""Text helpers: the device font covers printable ASCII plus a few symbols,
so anything the brain sends is mapped to ASCII first. Also the sentence
splitter that feeds text-to-speech while a reply is still streaming."""

from __future__ import annotations

import json
import re
import unicodedata

_REPLACEMENTS = {
    "‘": "'", "’": "'", "‚": "'", "‛": "'",
    "“": '"', "”": '"', "„": '"',
    "–": "-", "—": "-", "―": "-", "−": "-",
    "…": "...", "•": "*", "·": "*", "●": "*", "▶": ">",
    "→": "->", "←": "<-", "↑": "^", "↓": "v",
    " ": " ", " ": " ", "​": "",
    "×": "x", "÷": "/", "°": " deg", "±": "+/-",
    "€": "EUR", "£": "GBP", "¥": "JPY",
    "✓": "v", "✔": "v", "✗": "x", "✘": "x",
}


def ascii_fallback(text: str) -> str:
    """Map punctuation and accented letters to ASCII; drop what is left."""
    if text.isascii():
        return text
    out = []
    for ch in text:
        if ch.isascii():
            out.append(ch)
            continue
        rep = _REPLACEMENTS.get(ch)
        if rep is not None:
            out.append(rep)
            continue
        base = unicodedata.normalize("NFKD", ch)
        stripped = "".join(c for c in base if c.isascii() and not unicodedata.combining(c))
        out.append(stripped if stripped else "?")
    return "".join(out)


def chunk_text(text: str, limit: int) -> list[str]:
    """Split ``text`` into pieces of at most ``limit`` characters, breaking
    at whitespace when a break is available in the last third of a piece.
    Joining the pieces gives the input back unchanged."""
    if limit <= 0:
        raise ValueError("limit must be positive")
    pieces: list[str] = []
    rest = text
    while len(rest) > limit:
        cut = limit
        # Index ``limit`` is excluded: a space exactly there used to yield a
        # piece of limit + 1 characters, which the encoder then clipped.
        window = rest[limit - limit // 3:limit]
        space = window.rfind(" ")
        if space >= 0:
            cut = min(limit - limit // 3 + space + 1, limit)
        pieces.append(rest[:cut])
        rest = rest[cut:]
    if rest or not pieces:
        pieces.append(rest)
    return pieces


def json_len(text: str) -> int:
    """Bytes ``text`` occupies inside a JSON string on the wire (escapes
    included, the surrounding quotes excluded), as ``encode_dict`` counts
    them. Quotes, backslashes and control characters cost two bytes or
    more, so size budgets must use this, not ``len()``."""
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8")) - 2


def chunk_json_text(text: str, byte_limit: int) -> list[str]:
    """Like ``chunk_text`` but every piece's JSON-escaped form fits
    ``byte_limit`` bytes. Lossless: the pieces join back to ``text``."""
    if byte_limit < 6:
        raise ValueError("byte_limit must allow one escaped character")
    pieces: list[str] = []
    rest = text
    while json_len(rest) > byte_limit:
        limit = min(len(rest) - 1, byte_limit)         # every character costs at least one byte
        piece = chunk_text(rest, limit)[0]
        while json_len(piece) > byte_limit:            # proportional shrink; converges in a few rounds
            limit = max(1, limit * byte_limit // json_len(piece))
            piece = chunk_text(rest, limit)[0]
        pieces.append(piece)
        rest = rest[len(piece):]
    if rest or not pieces:
        pieces.append(rest)
    return pieces


def slugify(text: str, max_len: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_fallback(text).lower()).strip("-")
    return slug[:max_len].rstrip("-") or "note"


# ------------------------------------------------------------ sentences

_SENTENCE_END = re.compile(r"(.*?[.!?](?:[\"')\]]*)(?:\s+|$))", re.S)
_CLAUSE_END = re.compile(r"[,;:]\s+")

MIN_SENTENCE_CHARS = 12
FIRST_CLAUSE_CHARS = 40


def take_sentences(buffer: str, min_chars: int = MIN_SENTENCE_CHARS, *,
                   first_chunk: bool = False) -> tuple[list[str], str]:
    """Split complete sentences off the front of ``buffer``.

    Returns ``(sentences, remainder)``. Very short fragments ("Dr.", "e.g.")
    are merged into the next sentence so speech gets natural chunks. A
    paragraph break ends a chunk even without punctuation. With
    ``first_chunk`` (nothing spoken yet in this reply) a clause boundary
    after ``FIRST_CLAUSE_CHARS`` characters also counts, so the first
    speech starts earlier.
    """
    sentences: list[str] = []
    pos = 0
    pending = ""
    for m in _SENTENCE_END.finditer(buffer):
        if m.end() == m.start():
            break
        chunk = m.group(1).strip()
        pos = m.end()
        if not chunk:
            continue
        pending = f"{pending} {chunk}".strip() if pending else chunk
        if len(pending) >= min_chars:
            sentences.append(pending)
            pending = ""
    remainder = (pending + " " + buffer[pos:]).strip() if pending else buffer[pos:]
    if "\n\n" in remainder:
        head, _, tail = remainder.partition("\n\n")
        if head.strip():
            sentences.append(head.strip())
        remainder = tail
    if first_chunk and not sentences and len(remainder) >= FIRST_CLAUSE_CHARS:
        best = None
        for cm in _CLAUSE_END.finditer(remainder):
            if cm.end() >= FIRST_CLAUSE_CHARS:
                best = cm
                break
        if best is not None:
            sentences.append(remainder[:best.end()].strip())
            remainder = remainder[best.end():]
    return sentences, remainder


def strip_code_fence(text: str) -> str:
    """``json ... `` fences around a model's JSON answer are removed."""
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else ""
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]
    return t.strip()

"""Language-run splitting and fluent chunk planning for neural (Hebrew/bilingual) speech.

Text is first split into contiguous *language runs* (Hebrew vs. English) so each run can be
spoken by a native voice. Each run is then cut into sentence/clause sized *chunks*: the first
chunk is kept small so audio starts quickly, later chunks are larger so prosody stays
continuous and there are few transitions.

All offsets refer to the original (logical-order) text, so chunk ordering always follows the
text order produced by TextCapturer (including terminal visual-order normalization).
"""

import re
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

_HEB = "\u0590-\u05FF\uFB1D-\uFB4F"  # Hebrew block + presentation forms
_LAT = "A-Za-z\u00C0-\u024F"  # Basic + extended Latin letters
HEBREW_RE = re.compile(f"[{_HEB}]")
LATIN_RE = re.compile(f"[{_LAT}]")

# Letter runs of each script, whitespace, and everything else (digits, punctuation, symbols).
_TOKEN_RE = re.compile(rf"[{_HEB}]+|[{_LAT}]+|\s+|[^\s{_HEB}{_LAT}]+")

# Sentence end: terminal punctuation (optionally followed by closing quotes/brackets) before
# whitespace or end of text, or a line break. "3.11" and "e.g.x" are not sentence ends.
_SENTENCE_END_RE = re.compile(r"(?:[.!?…]+[\"'”’)\]]*)$")
_CLAUSE_END_RE = re.compile(r"[,;:–—]$")

# Default chunk size ramp (max words per chunk by chunk position).
# A modest first chunk starts fast (local Piper: ~0.1-0.3s to synthesize 10 words);
# larger later chunks keep prosody continuous and are synthesized while earlier ones play.
DEFAULT_CHUNK_RAMP: Tuple[int, ...] = (10, 20, 35)

BREAK_NONE = 0
BREAK_CLAUSE = 1
BREAK_SENTENCE = 2


@dataclass(frozen=True)
class LanguageRun:
    lang: str  # "he" or "en"
    start: int
    end: int


@dataclass(frozen=True)
class SpeechChunk:
    lang: str  # "he" or "en"
    text: str  # stripped text to synthesize
    char_start: int  # offset of first non-space char in source text
    char_end: int  # offset after last non-space char in source text
    break_after: int  # BREAK_SENTENCE / BREAK_CLAUSE / BREAK_NONE (mid-clause, e.g. language switch)


def token_language(token: str) -> Optional[str]:
    """Return 'he', 'en' or None (neutral: digits, punctuation, whitespace, symbols)."""
    if HEBREW_RE.search(token):
        return "he"
    if LATIN_RE.search(token):
        return "en"
    return None


def has_speakable(text: str) -> bool:
    return any(c.isalnum() for c in text)


def split_language_runs(text: str, default_lang: str = "he") -> List[LanguageRun]:
    """Split text into contiguous Hebrew/English runs covering the whole string.

    Neutral tokens (spaces, punctuation, digits, symbols such as '+') attach to the run that
    precedes them; leading neutral tokens attach to the first lettered run. So
    "Ctrl + Alt + R" stays a single English run and "גרסה 3.11" stays Hebrew.
    """
    if not text:
        return []

    boundaries: List[Tuple[int, str]] = []  # (start offset, lang)
    current: Optional[str] = None
    for m in _TOKEN_RE.finditer(text):
        lang = token_language(m.group(0))
        if lang is None or lang == current:
            continue
        boundaries.append((m.start() if boundaries else 0, lang))
        current = lang

    if not boundaries:
        return [LanguageRun(default_lang, 0, len(text))]

    runs = []
    for i, (start, lang) in enumerate(boundaries):
        end = boundaries[i + 1][0] if i + 1 < len(boundaries) else len(text)
        runs.append(LanguageRun(lang, start, end))
    return runs


def _break_strength(word: str, following: str) -> int:
    """Strength of the break after `word`, given the whitespace that follows it."""
    if "\n" in following:
        return BREAK_SENTENCE
    if _SENTENCE_END_RE.search(word):
        return BREAK_SENTENCE
    if _CLAUSE_END_RE.search(word):
        return BREAK_CLAUSE
    return BREAK_NONE


def plan_speech_chunks(
    text: str,
    ramp: Sequence[int] = DEFAULT_CHUNK_RAMP,
    default_lang: str = "he",
) -> List[SpeechChunk]:
    """Plan natural, ordered speech chunks for neural synthesis.

    - Chunks never cross a language switch (each is spoken by one native voice).
    - Chunk i holds at most ramp[min(i, len(ramp)-1)] words: small first chunk for a fast
      start, larger later chunks for fluent prosody.
    - When a run must be cut, the cut is placed at the last sentence end within the limit,
      else at the last clause end (, ; : -), else at the word limit.
    - Chunks are adjacent same-language sentences merged together, so short sentences do
      not each pay a separate synthesis call and pause.
    """
    if not text or not text.strip():
        return []
    ramp = tuple(max(1, int(r)) for r in ramp) or DEFAULT_CHUNK_RAMP

    chunks: List[SpeechChunk] = []
    word_re = re.compile(r"\S+")

    for run in split_language_runs(text, default_lang):
        run_text = text[run.start : run.end]
        words = [(run.start + m.start(), run.start + m.end()) for m in word_re.finditer(run_text)]
        if not words:
            continue
        strengths = []
        for k, (ws, we) in enumerate(words):
            nxt = words[k + 1][0] if k + 1 < len(words) else run.end
            strengths.append(_break_strength(text[ws:we], text[we:nxt]))

        pos = 0
        while pos < len(words):
            limit = ramp[min(len(chunks), len(ramp) - 1)]
            remaining = len(words) - pos
            if remaining <= limit:
                cut = len(words)
            else:
                window = range(pos + 1, pos + limit + 1)  # candidate cut = number of words consumed
                cut = None
                for want in (BREAK_SENTENCE, BREAK_CLAUSE):
                    cands = [c for c in window if strengths[c - 1] >= want]
                    # Do not cut so early that a 1-word fragment is produced, unless the first chunk.
                    cands = [c for c in cands if c - pos >= min(2, limit)]
                    if cands:
                        cut = cands[-1]
                        break
                if cut is None:
                    cut = pos + limit

            c_start = words[pos][0]
            c_end = words[cut - 1][1]
            chunk_text = text[c_start:c_end]
            if cut == len(words):
                # End of a language run: sentence end if punctuated, otherwise a mid-clause switch.
                brk = strengths[cut - 1]
                if brk == BREAK_NONE and run.end >= len(text.rstrip()):
                    brk = BREAK_SENTENCE  # end of whole text
            else:
                brk = strengths[cut - 1]
            if has_speakable(chunk_text):
                chunks.append(SpeechChunk(run.lang, chunk_text, c_start, c_end, brk))
            elif chunks:
                # Pure punctuation fragment: fold its pause strength into the previous chunk.
                prev = chunks[-1]
                chunks[-1] = SpeechChunk(prev.lang, prev.text, prev.char_start, prev.char_end, max(prev.break_after, brk))
            pos = cut

    return chunks

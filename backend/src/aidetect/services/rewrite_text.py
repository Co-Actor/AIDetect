"""Text helpers for the rewriter: what must survive a rewrite, and how edits are applied."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_FENCED_RE = re.compile(r"```[\s\S]*?```")
# A shell command alone on its line, as people paste it into posts without backticks.
_COMMAND_RE = re.compile(
    r"^(?:npm|npx|pnpm|yarn|pip3?|brew|docker|git|curl|cargo) \S+.*[^.!?:\s]$", re.MULTILINE
)
_INLINE_RE = re.compile(r"`[^`\n]+`")
_URL_RE = re.compile(r"https?://\S*[^\s.,;:!?)\]»\"']")
_EMOJI_TAIL_RE = re.compile(r"(?:[ \t]*[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]+)+")

# Latin and Russian letters, lower and upper case.
_LOW = r"a-z\u0430-\u044F\u0451"
_UP = r"A-Z\u0410-\u042F\u0401"

_HASHTAG_RE = re.compile(r"[#@]\w[\w/.-]*\w")
_NUMBER_RE = re.compile(r"\d[\d.,]*\d|\d")
_CAMEL_RE = re.compile(
    rf"\b\w*[{_LOW}][{_UP}]\w*\b|\b[A-Za-z]+\.(?:js|py|ai|io|dev)\b|\b[A-Z][A-Z\d]{{2,}}\b"
)
_NAME_RE = re.compile(rf"(?<=[{_LOW},;] )[{_UP}][\w-]{{2,}}(?: [{_UP}][\w-]+)*")
_EMPHASIS = {"AND", "NOT", "BUT", "ALL", "ANY", "NEVER", "ALWAYS"}


def protect(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Swap code, commands and links for placeholders the model has to carry over."""
    saved: list[tuple[str, str]] = []
    for prefix, pattern in (
        ("CODE", _FENCED_RE), ("CMD", _COMMAND_RE), ("INLINE", _INLINE_RE), ("URL", _URL_RE),
    ):
        def _save(m: re.Match[str], prefix: str = prefix) -> str:
            token = f"__AIDETECT_{prefix}_{len(saved)}__"
            saved.append((token, m.group(0)))
            return token

        text = pattern.sub(_save, text)
    return text, saved


def restore(text: str, saved: list[tuple[str, str]]) -> str:
    """Put the originals back; code blocks and commands always get lines of their own."""
    for token, _ in saved:
        if token.startswith(("__AIDETECT_CODE_", "__AIDETECT_CMD_")):
            text = re.sub(rf"\s*{token}(?:[.,;:](?=\s|$))?\s*", f"\n\n{token}\n\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    for token, content in saved:
        text = text.replace(token, content)
    return text


def split_hook(text: str) -> tuple[str, str, str]:
    """The first paragraph, the gap after it, and the rest, which is all a rewrite may change.

    A text in one paragraph keeps its first sentence. A single sentence has no hook,
    otherwise there would be nothing left to rewrite.
    """
    text = text.strip()
    fences = [m.span() for m in _FENCED_RE.finditer(text)]
    for gap, min_words in ((r"\n[ \t]*\n\s*", 1), (r"\n\s*", 1), (r"(?<=[.!?…])\s+", 3)):
        for m in re.finditer(gap, text):
            hook, rest = text[: m.start()], text[m.end() :]
            if any(a < m.start() < b for a, b in fences) or len(hook.split()) < min_words:
                continue
            if re.fullmatch(r"#{1,6} .*", hook):  # a Markdown title, the hook comes after it
                continue
            if re.search(r"\w", _HASHTAG_RE.sub("", _URL_RE.sub("", rest))):
                return hook, m.group(0), rest
    return "", "", text


@dataclass
class Facts:
    """What the source contains that a rewrite may not lose."""

    blocks: list[str]  # code, commands and links: must be there word for word
    numbers: list[str]
    names: list[str]

    @property
    def listed(self) -> list[str]:
        return [*self.numbers, *self.names]


@dataclass
class Losses:
    broken: bool  # code, a command or a link is missing, doubled or mangled
    numbers: list[str] = field(default_factory=list)
    names: list[str] = field(default_factory=list)


def _is_headline(line: str) -> bool:
    """Every Word Starts With a Capital, so capitals say nothing about names."""
    words = re.findall(r"[^\W\d_]{4,}", line)
    return not line.rstrip().endswith(".") and len(words) > 2 and sum(w[0].isupper() for w in words) > len(words) / 2


def _unique(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def find_facts(text: str, language: str | None = None) -> Facts:
    plain, saved = protect(text)
    names = [content for token, content in saved if token.startswith("__AIDETECT_INLINE_")]
    plain = re.sub(r"__AIDETECT_[A-Z]+_\d+__", " ", plain)
    names += _HASHTAG_RE.findall(plain)
    plain = _HASHTAG_RE.sub(" ", plain)
    # Single digits are often written out as words, so they are not checked.
    numbers = [n for n in _NUMBER_RE.findall(plain) if len(n) > 1]
    plain = "\n".join(line for line in plain.splitlines() if not _is_headline(line))
    names += [n for n in _CAMEL_RE.findall(plain) if n not in _EMPHASIS]
    if language != "de":  # German capitalises every noun
        names += _NAME_RE.findall(plain)
    return Facts(
        blocks=[c for token, c in saved if not token.startswith("__AIDETECT_INLINE_")],
        numbers=_unique(numbers),
        names=_unique(names),
    )


def _has_number(number: str, text: str) -> bool:
    bare = re.sub(r"[.,]", "", number)  # 1,500 may come back as 1500 or 1 500
    joined = re.sub(r"(?<=\d)[.,\s](?=\d)", "", text)
    return any(
        re.search(rf"(?<!\d){re.escape(n)}(?!\d)", where)
        for n, where in ((number, text), (bare, joined))
    )


def _has_name(name: str, lowered: str) -> bool:
    if re.search(r"[\u0430-\u044F\u0451]", name.lower()):  # case endings change, so compare the stems
        return all(w[: max(3, len(w) - 2)] in lowered for w in name.lower().split())
    return name.lower().strip("`") in lowered


def find_losses(facts: Facts, source: str, text: str) -> Losses:
    lowered = text.lower()
    return Losses(
        broken="__AIDETECT_" in text
        or any(text.count(block) != source.count(block) for block in facts.blocks),
        numbers=[n for n in facts.numbers if not _has_number(n, text)],
        names=[n for n in facts.names if not _has_name(n, lowered)],
    )


@dataclass
class Sentence:
    index: int
    text: str
    start: int
    end: int  # includes emoji that follow the sentence on the same line


def locate(text: str, sentences: list[str]) -> list[Sentence]:
    """Positions of the sentences (numbered from 1), leaving out code and commands."""
    closed = [m.span() for p in (_FENCED_RE, _COMMAND_RE) for m in p.finditer(text)]
    out: list[Sentence] = []
    cursor = 0
    for index, sentence in enumerate(sentences, start=1):
        start = text.find(sentence, cursor)
        if start < 0:
            continue
        end = cursor = start + len(sentence)
        if any(start < b and a < end for a, b in closed):
            continue
        tail = _EMOJI_TAIL_RE.match(text, end)
        out.append(Sentence(index, sentence, start, tail.end() if tail else end))
    return out


def apply_edits(text: str, sentences: list[Sentence], edits: dict[int, str]) -> str:
    """Replace the sentences by index; an empty replacement removes the sentence."""
    for s in sorted(sentences, key=lambda s: -s.start):
        if s.index not in edits:
            continue
        new = edits[s.index].strip()
        before, after = text[: s.start], text[s.end :]
        if new:
            emoji = text[s.start + len(s.text) : s.end]
            text = before + new + ("" if emoji.strip() in new else emoji) + after
            continue
        gap = before[len(before.rstrip()) :] + after[: len(after) - len(after.lstrip())]
        joint = "\n\n" if gap.count("\n") > 1 else "\n" if "\n" in gap else " "
        text = (before.rstrip() + joint + after.lstrip()).strip()
    return text

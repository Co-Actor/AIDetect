"""What a rewrite may not lose, and how single sentences are replaced."""
from __future__ import annotations

import pytest

from aidetect.services.rewrite_text import (
    apply_edits,
    find_facts,
    find_losses,
    locate,
    protect,
    restore,
    split_hook,
)

_POST = """Our API is ready. 🚀

npm install --save-exact @scope/pkg@preview

```python
print("one. two. three.")
```

Run `make test` first. Docs: https://example.com/a?b=1#c. Done."""


def test_protected_parts_come_back_unchanged() -> None:
    text, saved = protect(_POST)
    for part in ("npm install", "print(", "make test", "example.com"):
        assert part not in text
    assert restore(text, saved) == _POST


def test_code_put_into_a_sentence_gets_its_own_lines() -> None:
    _, saved = protect(_POST)
    code, command = saved[0][0], saved[1][0]
    out = restore(f"First run {command}. Then {code} and done.", saved)
    assert out.startswith("First run\n\nnpm install --save-exact @scope/pkg@preview\n\nThen\n\n```")
    assert out.endswith("```\n\nand done.")


def test_a_sentence_about_a_tool_is_not_a_command() -> None:
    assert protect("git makes it easy to go back.")[1] == []


@pytest.mark.parametrize(
    "text",
    [
        _POST.replace("https://example.com/a?b=1#c", "the docs"),
        _POST.replace("@preview", ""),
        _POST + "\n\nhttps://example.com/a?b=1#c",
        _POST + " __AIDETECT_CODE_7__",
    ],
)
def test_damaged_code_and_links_are_noticed(text) -> None:
    facts = find_facts(_POST)
    assert find_losses(facts, _POST, _POST).broken is False
    assert find_losses(facts, _POST, text).broken is True


def test_lost_numbers_and_names_are_noticed() -> None:
    source = "We moved 1,500 users to PostgreSQL in 2024, and Anna Petrova led 3 teams. #devops"
    facts = find_facts(source)
    assert facts.numbers == ["1,500", "2024"]  # 3 may come back as "three"
    same = "Anna Petrova led it: 1500 users are on postgresql since 2024 #devops"
    assert find_losses(facts, source, same).numbers == []
    assert find_losses(facts, source, same).names == []
    lost = find_losses(facts, source, "Anna moved 15000 users in 2024.")
    assert lost.numbers == ["1,500"]
    assert set(lost.names) == {"#devops", "PostgreSQL", "Anna Petrova"}


def test_russian_names_are_compared_without_endings() -> None:
    source = "Мы обсудили это вместе, Анной Петровой всё одобрено."
    facts = find_facts(source, "ru")
    assert facts.names == ["Анной Петровой"]
    assert find_losses(facts, source, "Анна Петрова была против.").names == []
    assert find_losses(facts, source, "Коллега была против.").names == ["Анной Петровой"]


def test_headlines_are_not_names_but_their_numbers_count() -> None:
    facts = find_facts("How To Save 40 Hours Every Month\n\nwe started small.")
    assert facts.names == []
    assert facts.numbers == ["40"]


def test_edits_replace_and_remove_only_the_given_sentences() -> None:
    text = "One is here. Two is here. 🎉\n\nThree is here.\n\nFour is here. Five is here."
    parts = ["One is here.", "Two is here.", "Three is here.", "Four is here.", "Five is here."]
    found = locate(text, parts)
    assert [s.index for s in found] == [1, 2, 3, 4, 5]
    out = apply_edits(text, found, {2: "Second.", 3: "", 5: ""})
    assert out == "One is here. Second. 🎉\n\nFour is here."


def test_an_emoji_is_not_doubled() -> None:
    text = "That is ironic. 😄 Next."
    out = apply_edits(text, locate(text, ["That is ironic."]), {1: "Pretty ironic 😄"})
    assert out == "Pretty ironic 😄 Next."


def test_sentences_inside_code_are_never_offered() -> None:
    parts = ["Our API is ready.", "two.", "Done."]
    assert [s.text for s in locate(_POST, parts)] == ["Our API is ready.", "Done."]


@pytest.mark.parametrize(
    ("text", "hook"),
    [
        ("What if? 🤔\n\nSecond part.\n\nThird part.", "What if? 🤔"),
        ("Line one,\nline two.\n\nThe rest.", "Line one,\nline two."),
        ("First line\nSecond line\nThird line", "First line"),
        ("# Title\n\nThe hook itself.\n\nThe rest.", "# Title\n\nThe hook itself."),
        ("One paragraph starts here. It goes on. #tag", "One paragraph starts here."),
        ("One paragraph starts here. It goes on.\n\n#tag #more", "One paragraph starts here."),
        ("```\na = 1\n\nb = 2\n```\n\nThe rest.", "```\na = 1\n\nb = 2\n```"),
        ("Only one sentence here.", ""),
    ],
)
def test_the_hook_is_the_first_paragraph(text, hook) -> None:
    found, gap, rest = split_hook(f"\n{text}\n")
    assert found == hook
    assert found + gap + rest == text

"""Свойства очистки текста протокола (hypothesis)."""

import re

from hypothesis import given
from hypothesis import strategies as st
from shared.protocol import ItemResult, clean_line, clean_text
from shared.statuses import ItemStatus

CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff]")

# все кодовые точки, включая управляющие, NUL и одиночные суррогаты
anything = st.text(alphabet=st.characters(codec=None), max_size=60)


@given(anything)
def test_cleaned_text_has_no_unsafe_characters_and_encodes_to_utf8(text: str) -> None:
    for cleaned in (clean_text(text), clean_line(text)):
        assert not CONTROL.search(cleaned)
        cleaned.encode("utf-8")


@given(anything)
def test_cleaning_twice_changes_nothing(text: str) -> None:
    assert clean_text(clean_text(text)) == clean_text(text)
    assert clean_line(clean_line(text)) == clean_line(text)


@given(anything)
def test_a_line_has_no_line_breaks_or_tabs(text: str) -> None:
    assert not re.search(r"[\t\n\r]", clean_line(text))


@given(st.text(alphabet=st.characters(blacklist_categories=("Cc", "Cs")), max_size=60))
def test_text_without_control_characters_is_left_alone(text: str) -> None:
    assert clean_text(text) == text
    assert clean_line(text) == text


@given(anything)
def test_cleaning_never_grows_the_text(text: str) -> None:
    assert len(clean_text(text)) <= len(text)
    assert len(clean_line(text)) <= len(text)


@given(anything)
def test_a_title_from_an_agent_is_always_safe_for_postgres(text: str) -> None:
    title = ItemResult(external_id=1, status=ItemStatus.FOUND, title=text[:2000]).title
    assert title is not None
    assert "\x00" not in title
    title.encode("utf-8")

"""Эвристическая очистка русской расшифровки в пределах одного сегмента."""

import re
from functools import lru_cache

from natasha import Doc, NewsEmbedding, NewsNERTagger, Segmenter


_NAME = r"[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)?"
_NAMED_PERSON = re.compile(
    r"(?i:\b(?:меня зовут|моё имя|мое имя|фамилия)\s*[:—-]?\s*)"
    rf"(?P<name>{_NAME}(?:[ \t]+{_NAME}){{0,2}})(?![а-яё-])"
)
_RULES = (
    (
        "[EMAIL]",
        r"(?<![\w.%+-])[\w.%+-]+@[\w-]+(?:\.[\w-]+)*\.[a-zа-яё]{2,}(?![\w-])",
    ),
    (
        "[EMAIL]",
        r"(?<![\w.-])[\w.-]+\s+собака\s+[\w.-]+\s+точка\s+[a-zа-яё]{2,}(?!\w)",
    ),
    (
        "[ДОКУМЕНТ]",
        r"(?<![\d-])\d{3}[- ]\d{3}[- ]\d{3}[ -]\d{2}(?!\d)"
        r"|(?<!\d)(?:\d{2}[ -]\d{2}|\d{4})[ -]\d{6}(?!\d)"
        r"|(?<!\w)(?:паспорт\s*(?:№|номер)?|инн)\s*[:№-]?\s*\d{10}(?:\d{2})?(?!\d)",
    ),
    (
        "[ТЕЛЕФОН]",
        r"(?<![\d+])(?:\+\s*7|8)[ \t().-]*\d{3}[ \t().-]*\d{3}"
        r"[ \t.-]*\d{2}[ \t.-]*\d{2}(?!\d)",
    ),
    (
        "[АДРЕС]",
        r"(?:(?:\b(?:г\.|город)\s*[а-яё-]+|\b[а-яё-]+)\s*,\s*)?"
        r"\b(?:ул\.|улица\s+|проспект\s+|пр-т\.?\s+|переулок\s+|наб\.)\s*"
        r"[а-яё\d-]+(?:[ \t]+[а-яё\d-]+){0,3}?[ \t]*,?[ \t]*"
        r"(?:(?:дом|д\.)\s*)?\d{1,5}[а-яё]?(?:[/\-]\d{1,5})?(?!\w)"
        r"(?:\s*,?\s*(?:корпус|корп\.|строение|стр\.|кв\.|квартира)\s*\d+[а-яё]?){0,3}",
    ),
)
_PATTERNS = tuple((mask, re.compile(pattern, re.IGNORECASE)) for mask, pattern in _RULES)


class Redactor:
    def __init__(self) -> None:
        self.segmenter = Segmenter()
        self.tagger = NewsNERTagger(NewsEmbedding())

    def redact(self, text: str) -> str:
        if not text.strip():
            return ""
        spans = [
            (match.start(), match.end(), mask)
            for mask, pattern in _PATTERNS
            for match in pattern.finditer(text)
        ]
        spans.extend(
            (*match.span("name"), "[ФИО]") for match in _NAMED_PERSON.finditer(text)
        )
        document = Doc(text)
        document.segment(self.segmenter)
        document.tag_ner(self.tagger)
        spans.extend((span.start, span.stop, "[ФИО]") for span in document.spans if span.type == "PER")

        merged: list[tuple[int, int, str]] = []
        for start, end, mask in sorted(spans, key=lambda span: (span[0], -span[1])):
            if merged and start < merged[-1][1]:
                start_before, end_before, mask_before = merged[-1]
                merged[-1] = (start_before, max(end_before, end), mask_before)
            else:
                merged.append((start, end, mask))

        parts = []
        cursor = 0
        for start, end, mask in merged:
            parts.extend((text[cursor:start], mask))
            cursor = end
        parts.append(text[cursor:])
        return " ".join("".join(parts).split())


@lru_cache(maxsize=1)
def default_redactor() -> Redactor:
    return Redactor()


def redact(text: str) -> str:
    return default_redactor().redact(text)

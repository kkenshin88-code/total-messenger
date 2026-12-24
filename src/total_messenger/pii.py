"""발신 전 PII 검사: 주민등록번호, 외국인등록번호, Luhn을 통과하는 카드번호."""

from __future__ import annotations

import re

_RRN = re.compile(r"(?<!\d)(\d{2})(\d{2})(\d{2})[-\s]?([1-8])\d{6}(?!\d)")
_CARD = re.compile(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)")


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def find_pii(text: str) -> list[str]:
    """찾은 PII 종류 목록(중복 없음). 값 자체는 돌려주지 않는다."""
    kinds: list[str] = []
    for m in _RRN.finditer(text):
        month, day, gender = int(m.group(2)), int(m.group(3)), m.group(4)
        if 1 <= month <= 12 and 1 <= day <= 31:
            kind = "foreigner_id" if gender in "5678" else "resident_id"
            if kind not in kinds:
                kinds.append(kind)
    for m in _CARD.finditer(text):
        digits = re.sub(r"\D", "", m.group(0))
        if 13 <= len(digits) <= 19 and _luhn_ok(digits) and "card" not in kinds:
            kinds.append("card")
    return kinds

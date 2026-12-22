"""Deterministic grounding check of a final answer against this run's tool records.

It verifies two things a language model cannot be trusted to self-report: every
evidence ID the answer cites was really returned by a tool in this run, and the
numbers the answer states appear in the tool results (or the user's request),
allowing for Vietnamese or English separators, rounding and ratio-to-percent. It cannot judge reasoning quality; it only refuses fabricated references.
"""

from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal, InvalidOperation
import json
import re

EVIDENCE_ID = re.compile(r"\bev_[0-9a-f]{20}\b")
_TOKEN = r"\d+(?:[.,]\d+)*(?!\d)"
# An answer's claims stand alone ("eNB123" is a name). In tool data, digits inside names
# and timestamps ("2026-06-30T23:59") count too, because an answer may quote them apart.
CLAIM = re.compile(r"(?<![\w.,])" + _TOKEN)
EVIDENCE_NUMBER = re.compile(r"(?<![\d.,])" + _TOKEN)
IPV4 = re.compile(r"(?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}")
MAX_REPORTED = 10


def _values(token):
    """Numbers a token may mean: "1,234.5" and Vietnamese "1.234,5" are both accepted."""
    readings = set()
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", token):
        readings.add(token.replace(",", ""))
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:,\d+)?", token):
        readings.add(token.replace(".", "").replace(",", "."))
    if re.fullmatch(r"\d+(?:[.,]\d+)?", token):
        readings.add(token.replace(",", "."))
    return {Decimal(reading) for reading in readings}


def _places(value):
    return max(0, -value.as_tuple().exponent)


class _Evidence:
    """Every number in this run's tool results and user messages."""

    def __init__(self, text):
        self.tokens = set(EVIDENCE_NUMBER.findall(EVIDENCE_ID.sub(" ", text)))
        self.values, self.rounded = set(), {}
        for token in self.tokens:
            for part in {token, *token.split(",")}:
                for value in _values(part):
                    self.values.add(value)
                    # A ratio such as 0.96 may be stated as 96%. Whole numbers are not
                    # ratios: scaling them would let "1" support a made-up "100".
                    if _places(value) and value <= 1:
                        self.values.add(value * 100)

    def supports(self, token):
        if token in self.tokens:
            return True
        if IPV4.fullmatch(token):
            return False  # an address is quoted or invented, never rounded
        if any(self._has(value) for value in _values(token)):
            return True
        parts = token.split(",")  # "12,15,18" may be a list written without spaces
        return len(parts) > 1 and all(self.supports(part) for part in parts)

    def _has(self, value):
        if value in self.values:
            return True
        places = _places(value)
        if places not in self.rounded:
            quantum, rounded = Decimal(1).scaleb(-places), set()
            for item in self.values:
                if _places(item) > places:
                    for mode in (ROUND_HALF_UP, ROUND_HALF_EVEN):
                        try:
                            rounded.add(item.quantize(quantum, rounding=mode))
                        except InvalidOperation:  # more digits than the context holds
                            pass
            self.rounded[places] = rounded
        return value in self.rounded[places]


def _is_trivial(token):
    # List markers and tiny counts are too common to be meaningful claims.
    return token.isdigit() and int(token) < 10


def tool_evidence(messages):
    """(evidence_ids, pooled_text) from tool messages of this run."""
    ids, pool = set(), []
    for message in messages:
        if message.role != "tool" or message.is_error:
            continue
        content = message.content or ""
        pool.append(content)
        try:
            body = json.loads(content)
        except (TypeError, ValueError):
            continue
        if isinstance(body, dict) and isinstance(body.get("evidence"), dict):
            evidence_id = body["evidence"].get("evidence_id")
            if isinstance(evidence_id, str):
                ids.add(evidence_id)
    return ids, "\n".join(pool)


def check_answer(answer, messages, user_message=""):
    known, pool = tool_evidence(messages)
    cited = set(EVIDENCE_ID.findall(answer or ""))
    unknown = sorted(cited - known)
    if not known and not cited:
        return {"status": "not_applicable", "cited": [], "unknown_ids": [], "unsupported_numbers": []}
    evidence = _Evidence(pool + "\n" + (user_message or ""))
    claims = dict.fromkeys(CLAIM.findall(EVIDENCE_ID.sub(" ", answer or "")))
    unsupported = [
        claim for claim in claims if not _is_trivial(claim) and not evidence.supports(claim)
    ][:MAX_REPORTED]
    if unknown:
        status = "invalid_citation"
    elif known and not cited:
        status = "uncited"
    elif unsupported:
        status = "unsupported_numbers"
    else:
        status = "grounded"
    return {
        "status": status,
        "cited": sorted(cited & known),
        "unknown_ids": unknown[:MAX_REPORTED],
        "unsupported_numbers": unsupported,
    }

"""Split streamed model text into pieces that can be redacted one at a time.

Every output boundary redacts one event, so a credential cut in half between two
events would pass through. A piece therefore ends only after whitespace, and only
where no redaction pattern could still extend over the cut. Text that might belong
to a credential is held until more text settles it or the stream ends.
"""

from bisect import bisect_right
import re
import time

from core.redaction import SECRET_SETTINGS
from core.config import settings

_KEY = r"\b(?:password|passwd|secret|[\w-]*token|api[_-]?key|private[_-]?key|authorization)\b"
# Each pattern matches text whose ending could be continued into a credential.
_OPEN = (
    re.compile(r"\bBearer\s+$", re.I),
    re.compile(r"\b(?:password|passwd|passphrase)\s+(?:(?:is|was)\s+)?$", re.I),
    re.compile(_KEY + r"""["']?\s*(?:[:=]\s*)?$""", re.I),
    re.compile(_KEY + r"""["']?\s*[:=]\s*"(?:\\.|[^"\\\n])*$""", re.I),
    re.compile(_KEY + r"""["']?\s*[:=]\s*'(?:\\.|[^'\\\n])*$""", re.I),
    re.compile(r"-----BEGIN [^-]*$"),
)
_PRIVATE_KEY_START = re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----")
_PRIVATE_KEY_END = re.compile(r"-----END [^-]*PRIVATE KEY-----")
_WHITESPACE = re.compile(r"\s+")


def _configured_secrets():
    values = (getattr(settings, name, "") for name in SECRET_SETTINGS)
    return [value for value in values if value and len(value) >= 6]


def _open_credential(prefix, secrets):
    """Where a credential starts that may end after `prefix`, or None."""
    starts = [match.start() for pattern in _OPEN if (match := pattern.search(prefix))]
    position = 0
    while key := _PRIVATE_KEY_START.search(prefix, position):
        end = _PRIVATE_KEY_END.search(prefix, key.end())
        if end is None:
            starts.append(key.start())
            break
        position = end.end()
    starts += [
        len(prefix) - size
        for secret in secrets
        for size in range(1, min(len(secret), len(prefix) + 1))
        if prefix.endswith(secret[:size])
    ]
    return min(starts, default=None)


def safe_cut(text):
    """Length of the longest prefix that may be sent on its own (0 = hold all)."""
    cuts = [match.end() for match in _WHITESPACE.finditer(text)]
    secrets = _configured_secrets()
    while cuts:
        start = _open_credential(text[: cuts[-1]], secrets)
        if start is None:
            return cuts[-1]
        cuts = cuts[: bisect_right(cuts, start)]
    return 0


class TextSegmenter:
    """Batches chunks: one piece per interval, because each piece is a database write."""

    def __init__(self, interval=0.15, clock=time.monotonic):
        self.interval, self.clock = interval, clock
        self.pending = ""
        self.last = None
        self.retry_length = 0

    def feed(self, chunk):
        """The next piece to send, or an empty string."""
        self.pending += chunk
        now = self.clock()
        if self.last is not None and now - self.last < self.interval:
            return ""
        if len(self.pending) < self.retry_length:
            return ""
        cut = safe_cut(self.pending)
        # Held text is rechecked only after it grew by a quarter, so a long open
        # credential does not cost a full scan for every chunk.
        self.retry_length = 0 if cut else len(self.pending) * 5 // 4
        piece, self.pending = self.pending[:cut], self.pending[cut:]
        self.last = now
        return piece

    def flush(self):
        """Everything left, once the provider has confirmed the output is complete."""
        piece, self.pending = self.pending, ""
        return piece

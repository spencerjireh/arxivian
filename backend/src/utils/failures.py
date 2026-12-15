"""Describe a failure by its root cause and say whether a retry could change it.

Stage 2 wraps errors twice on the way up (client -> ingest -> scoring node), and each
wrapper used to keep only its own message. On 2026-12-14 that left `Failed to generate
embeddings` in the log for two different bugs (a lone UTF-16 surrogate, an input over the
model's token limit), each found only by re-running a paper by hand. Both were also
retried three times although the same input could only fail the same way.
"""

import httpx
import openai

from src.exceptions import InsufficientChunksError, PDFProcessingError

# HTTP statuses that a retry can change, among the 4xx.
_RETRYABLE_4XX = {408, 425, 429}
_MAX_CHAIN = 8
_MAX_PART_CHARS = 300


def cause_chain(exc: BaseException) -> list[BaseException]:
    """`exc` followed by its `__cause__` / `__context__` chain, outermost first."""
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(chain) < _MAX_CHAIN:
        chain.append(current)
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return chain


def describe_failure(exc: BaseException) -> str:
    """One line naming every error in the chain, outermost first."""
    parts: list[str] = []
    for item in cause_chain(exc):
        text = f"{type(item).__name__}: {item}"[:_MAX_PART_CHARS]
        # A wrapper that already quotes its cause would say everything twice.
        if not any(text in earlier for earlier in parts):
            parts.append(text)
    return " <- ".join(parts)


def root_cause_type(exc: BaseException) -> str:
    """Class name of the innermost error."""
    return type(cause_chain(exc)[-1]).__name__


def is_permanent_failure(exc: BaseException) -> bool:
    """True when the same paper would fail the same way on every retry."""
    for item in cause_chain(exc):
        if isinstance(item, UnicodeError | InsufficientChunksError):
            return True
        if isinstance(item, openai.BadRequestError | openai.UnprocessableEntityError):
            return True
        if isinstance(item, httpx.HTTPStatusError):
            status = item.response.status_code
            if 400 <= status < 500 and status not in _RETRYABLE_4XX:
                return True
        if (
            isinstance(item, PDFProcessingError)
            and (getattr(item, "details", None) or {}).get("stage") == "parsing"
        ):
            return True
    return False

"""Custom exception hierarchy for the application.

One class per HTTP status the API raises, plus the external-service errors that callers
branch on (rate limits carry `retry_after`). Every exception carries a stable `error_code`
that the error handler returns and the frontend may switch on.
"""

from typing import Any


class BaseAPIException(Exception):
    """Base exception for all API errors."""

    def __init__(
        self,
        message: str,
        status_code: int = 500,
        error_code: str | None = None,
        details: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.error_code = error_code or self.__class__.__name__
        self.details = details or {}


# --- 400 / 422 ---------------------------------------------------------------


class ValidationError(BaseAPIException):
    """Client input did not validate."""

    def __init__(
        self,
        message: str,
        details: dict[str, Any] | None = None,
        error_code: str = "VALIDATION_ERROR",
    ):
        super().__init__(message, status_code=400, error_code=error_code, details=details)


class InvalidParameterError(ValidationError):
    """A parameter value is out of range or malformed."""

    def __init__(self, parameter: str, value: Any, reason: str):
        super().__init__(
            f"Invalid value for parameter '{parameter}': {reason}",
            details={"parameter": parameter, "value": value, "reason": reason},
            error_code="INVALID_PARAMETER",
        )


class InsufficientChunksError(BaseAPIException):
    """Document processing yielded too few chunks to index."""

    def __init__(self, arxiv_id: str, chunks_count: int, min_required: int = 1):
        super().__init__(
            f"Insufficient chunks generated for paper {arxiv_id}",
            status_code=422,
            error_code="INSUFFICIENT_CHUNKS",
            details={
                "arxiv_id": arxiv_id,
                "chunks_count": chunks_count,
                "min_required": min_required,
            },
        )


# --- 401 / 403 / 404 / 409 / 429 ---------------------------------------------


class AuthenticationError(BaseAPIException):
    """Request is not authenticated."""

    def __init__(self, message: str, error_code: str = "AUTHENTICATION_ERROR"):
        super().__init__(message, status_code=401, error_code=error_code)


class InvalidTokenError(AuthenticationError):
    def __init__(self, reason: str = "Token is invalid or expired"):
        super().__init__(reason, error_code="INVALID_TOKEN")


class MissingTokenError(AuthenticationError):
    def __init__(self):
        super().__init__("Authentication required", error_code="MISSING_TOKEN")


class InvalidApiKeyError(AuthenticationError):
    def __init__(self):
        super().__init__("Invalid or missing API key", error_code="INVALID_API_KEY")


class ForbiddenError(BaseAPIException):
    """The caller's tier or ownership does not allow the action."""

    def __init__(self, message: str):
        super().__init__(message, status_code=403, error_code="FORBIDDEN")


class ResourceNotFoundError(BaseAPIException):
    def __init__(self, resource_type: str, resource_id: str):
        super().__init__(
            f"{resource_type} not found",
            status_code=404,
            error_code="RESOURCE_NOT_FOUND",
            details={"resource_type": resource_type, "resource_id": resource_id},
        )


class ConflictError(BaseAPIException):
    def __init__(
        self,
        message: str,
        error_code: str = "CONFLICT",
        details: dict[str, Any] | None = None,
    ):
        super().__init__(message, status_code=409, error_code=error_code, details=details)


class PaperNotIngestedError(ConflictError):
    """A paper-scoped chat targets a paper with no ingested full text."""

    def __init__(self, arxiv_id: str):
        super().__init__(
            f"Paper {arxiv_id} is not ingested yet",
            error_code="PAPER_NOT_INGESTED",
            details={"arxiv_id": arxiv_id},
        )


class ScopeMismatchError(ConflictError):
    """A request names a different paper than the conversation is scoped to."""

    def __init__(self, session_id: str, arxiv_id: str):
        super().__init__(
            f"Conversation {session_id} is scoped to a different paper",
            error_code="SCOPE_MISMATCH",
            details={"session_id": session_id, "arxiv_id": arxiv_id},
        )


class UsageLimitExceededError(BaseAPIException):
    def __init__(self, current: int, limit: int):
        super().__init__(
            f"Daily limit reached ({current}/{limit}). Resets at midnight UTC.",
            status_code=429,
            error_code="USAGE_LIMIT_EXCEEDED",
            details={"current": current, "limit": limit},
        )


class ScoringLimitExceededError(BaseAPIException):
    """Today's on-demand scoring budget is spent (ARX-35): per user or across all users."""

    def __init__(self, scope: str, current: int, limit: int):
        if scope == "user":
            message = (
                f"You reached today's limit of {limit} on-demand scores. Resets at midnight UTC."
            )
        else:
            message = "On-demand scoring is paused for today; the weekly digest is unaffected."
        super().__init__(
            message,
            status_code=429,
            error_code="SCORING_LIMIT_EXCEEDED",
            details={"scope": scope, "current": current, "limit": limit},
        )


# --- 500 / 502 / 504 ----------------------------------------------------------


class DatabaseError(BaseAPIException):
    def __init__(self, message: str, details: dict[str, Any] | None = None):
        super().__init__(message, status_code=500, error_code="DATABASE_ERROR", details=details)


class ExternalServiceError(BaseAPIException):
    """An upstream service failed. `details["service"]` names it."""

    def __init__(
        self,
        service_name: str,
        message: str,
        status_code: int = 502,
        error_code: str = "EXTERNAL_SERVICE_ERROR",
        details: dict[str, Any] | None = None,
    ):
        details = {**(details or {}), "service": service_name}
        super().__init__(message, status_code=status_code, error_code=error_code, details=details)


class _RateLimited:
    """Mixin: records `retry_after` (seconds) on a rate-limit error."""

    retry_after: float | None

    @staticmethod
    def _with_retry(details: dict[str, Any] | None, retry_after: float | None) -> dict:
        details = dict(details or {})
        if retry_after is not None:
            details["retry_after"] = retry_after
        return details


class ArxivAPIError(ExternalServiceError):
    def __init__(self, message: str, details: dict[str, Any] | None = None):
        super().__init__("arXiv", message, error_code="ARXIV_API_ERROR", details=details)


class ArxivBlockedError(ArxivAPIError):
    """arXiv answered 403, or a 403 is on record and no request was sent.

    arXiv's terms treat requests that continue after a 403 as an attack, so this is never
    retried. See `src/clients/arxiv_block.py` for the shared record and its probe schedule.
    """


class ArxivRateLimitedError(ArxivAPIError):
    """arXiv answered 429/503 outside the crawl, or a cooldown from one is still running.

    Not retried in place: the 429 starts a shared cooldown (`arxiv_block.COOLDOWN_KEY`) and
    every worker sends nothing to the search API or the PDF host until it ends.
    `retry_after` is the seconds left, so a caller can come back once it is over.
    """

    def __init__(self, message: str, retry_after: float, details: dict[str, Any] | None = None):
        super().__init__(message, details={**(details or {}), "retry_after": retry_after})
        self.retry_after = retry_after


class PaperMetadataUnavailableError(ExternalServiceError):
    """arXiv could not supply a paper's metadata in time for a read (503, retryable)."""

    def __init__(self, arxiv_id: str):
        super().__init__(
            "arXiv",
            f"arXiv metadata for {arxiv_id} is unavailable right now",
            status_code=503,
            error_code="ARXIV_UNAVAILABLE",
            details={"arxiv_id": arxiv_id},
        )


class EmbeddingServiceError(ExternalServiceError):
    def __init__(
        self,
        message: str,
        details: dict[str, Any] | None = None,
        error_code: str = "EMBEDDING_SERVICE_ERROR",
    ):
        super().__init__("OpenAI Embeddings", message, error_code=error_code, details=details)


class EmbeddingRateLimitError(EmbeddingServiceError, _RateLimited):
    def __init__(
        self,
        message: str = "Embedding API rate limit exceeded",
        retry_after: float | None = None,
        details: dict[str, Any] | None = None,
    ):
        super().__init__(
            message, self._with_retry(details, retry_after), error_code="EMBEDDING_RATE_LIMIT"
        )
        self.retry_after = retry_after


class SemanticScholarError(ExternalServiceError):
    def __init__(
        self,
        message: str,
        details: dict[str, Any] | None = None,
        error_code: str = "SEMANTIC_SCHOLAR_ERROR",
    ):
        super().__init__("Semantic Scholar", message, error_code=error_code, details=details)


class SemanticScholarRateLimitError(SemanticScholarError, _RateLimited):
    def __init__(
        self,
        message: str = "Semantic Scholar API rate limit exceeded",
        retry_after: float | None = None,
        details: dict[str, Any] | None = None,
    ):
        super().__init__(
            message,
            self._with_retry(details, retry_after),
            error_code="SEMANTIC_SCHOLAR_RATE_LIMIT",
        )
        self.retry_after = retry_after


class TypeSafeError(ExternalServiceError):
    """The TypeSafe (Jev) API returned an error.

    Carries the upstream HTTP status and request id so a failed scoring judgment can be
    traced in the TypeSafe console. Non-retryable by default (4xx other than 429).
    """

    def __init__(
        self,
        message: str,
        status: int | None = None,
        request_id: str | None = None,
        details: dict[str, Any] | None = None,
        error_code: str = "TYPESAFE_ERROR",
    ):
        details = dict(details or {})
        if status is not None:
            details["typesafe_status"] = status
        if request_id is not None:
            details["request_id"] = request_id
        super().__init__("TypeSafe", message, error_code=error_code, details=details)
        self.status = status
        self.request_id = request_id


class TypeSafeRateLimitError(TypeSafeError, _RateLimited):
    """TypeSafe returned 429. `retry_after` is in seconds (may be absent)."""

    def __init__(
        self,
        message: str = "TypeSafe API rate limit exceeded",
        retry_after: float | None = None,
        request_id: str | None = None,
        details: dict[str, Any] | None = None,
    ):
        super().__init__(
            message,
            status=429,
            request_id=request_id,
            details=self._with_retry(details, retry_after),
            error_code="TYPESAFE_RATE_LIMIT",
        )
        self.retry_after = retry_after


class TypeSafeConnectionError(TypeSafeError):
    """TypeSafe cannot be reached or timed out (after SDK retries); the scoring task retries."""

    def __init__(self, message: str, details: dict[str, Any] | None = None):
        super().__init__(message, details=details, error_code="TYPESAFE_CONNECTION_ERROR")


class PDFProcessingError(ExternalServiceError):
    def __init__(self, arxiv_id: str, stage: str, message: str):
        super().__init__(
            "PDF Processing",
            f"PDF processing failed at {stage}: {message}",
            error_code="PDF_PROCESSING_ERROR",
            details={"arxiv_id": arxiv_id, "stage": stage, "underlying_error": message},
        )


class LLMTimeoutError(ExternalServiceError):
    def __init__(self, provider: str, timeout_seconds: float):
        super().__init__(
            f"LLM-{provider}",
            f"LLM call to {provider} timed out after {timeout_seconds}s",
            status_code=504,
            error_code="LLM_TIMEOUT",
            details={"provider": provider, "timeout_seconds": timeout_seconds},
        )


class PaperUnscorableError(Exception):
    """A paper cannot be scored and a retry would not change that.

    For example its PDF link answers 404, or its text cannot be embedded. Deliberately not
    a `ScoringError`: the scoring task retries those, and this one must fail at once.
    """

    def __init__(self, arxiv_id: str, reason: str):
        super().__init__(f"Cannot score {arxiv_id}: {reason}")
        self.arxiv_id = arxiv_id
        self.reason = reason


class ScoringError(Exception):
    """The Stage 2 scoring graph cannot score a paper.

    Not HTTP-facing (scoring runs in a Celery task). Raising this from a node aborts the
    graph invocation so Celery's autoretry re-runs the paper -- used for hard failures like
    'no usable full text', where partial scoring is not meaningful.
    """

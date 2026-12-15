"""Tests for describing a failure by its root cause and classifying it as permanent."""

import httpx
import openai
import pytest

from src.exceptions import EmbeddingServiceError, InsufficientChunksError, PDFProcessingError
from src.utils.failures import describe_failure, is_permanent_failure, root_cause_type


def _wrapped(cause: BaseException, wrapper: Exception) -> Exception:
    try:
        try:
            raise cause
        except BaseException as inner:
            raise wrapper from inner
    except Exception as outer:
        return outer


def _status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://arxiv.org/pdf/2611.00001")
    return httpx.HTTPStatusError(
        f"{status}", request=request, response=httpx.Response(status, request=request)
    )


def _bad_request() -> openai.BadRequestError:
    request = httpx.Request("POST", "https://api.openai.com/v1/embeddings")
    return openai.BadRequestError(
        "maximum input length is 8192 tokens",
        response=httpx.Response(400, request=request),
        body=None,
    )


class TestDescribeFailure:
    def test_names_the_root_cause_behind_two_wrappers(self):
        # The shape of the 2026-12-14 failures: client wrapper, then ingest wrapper.
        inner = _wrapped(
            UnicodeEncodeError("utf-8", "\ud835", 0, 1, "surrogates not allowed"),
            EmbeddingServiceError("Embedding request failed on batch 1"),
        )
        outer = _wrapped(inner, EmbeddingServiceError("Failed to generate embeddings for X"))

        text = describe_failure(outer)

        assert "Failed to generate embeddings for X" in text
        assert "UnicodeEncodeError" in text
        assert "surrogates not allowed" in text
        assert root_cause_type(outer) == "UnicodeEncodeError"

    def test_a_wrapper_that_quotes_its_cause_is_not_repeated(self):
        cause = ValueError("boom")
        outer = _wrapped(cause, RuntimeError("failed: ValueError: boom"))

        assert describe_failure(outer) == "RuntimeError: failed: ValueError: boom"

    def test_a_bare_error_is_its_own_root_cause(self):
        assert describe_failure(ValueError("x")) == "ValueError: x"
        assert root_cause_type(ValueError("x")) == "ValueError"


class TestIsPermanentFailure:
    @pytest.mark.parametrize(
        "cause",
        [
            UnicodeEncodeError("utf-8", "\ud835", 0, 1, "surrogates not allowed"),
            _bad_request(),
            _status_error(404),
            _status_error(403),
            InsufficientChunksError(arxiv_id="2611.00001", chunks_count=0),
            PDFProcessingError(arxiv_id="2611.00001", stage="parsing", message="not a PDF"),
        ],
    )
    def test_the_same_input_would_fail_again(self, cause):
        assert is_permanent_failure(cause)
        assert is_permanent_failure(_wrapped(cause, EmbeddingServiceError("wrapped")))

    @pytest.mark.parametrize(
        "cause",
        [
            _status_error(429),
            _status_error(408),
            _status_error(503),
            httpx.ConnectError("refused"),
            TimeoutError("slow"),
            PDFProcessingError(arxiv_id="2611.00001", stage="download", message="reset"),
            ValueError("unknown"),
        ],
    )
    def test_a_retry_could_succeed(self, cause):
        assert not is_permanent_failure(cause)
        assert not is_permanent_failure(_wrapped(cause, EmbeddingServiceError("wrapped")))

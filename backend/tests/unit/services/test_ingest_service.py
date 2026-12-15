"""Tests for IngestService - meaningful logic tests only."""

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.exc import OperationalError

from src.exceptions import (
    ArxivRateLimitedError,
    EmbeddingServiceError,
    InsufficientChunksError,
    PDFProcessingError,
)
from src.services.ingest_service import IngestRequest, IngestService

TEST_USER_ID = str(uuid.uuid4())


class TestIngestPapersErrorHandling:
    """Tests for error handling in ingest_papers."""

    @pytest.fixture
    def ingest_service(
        self,
        mock_arxiv_client,
        mock_pdf_parser,
        mock_embeddings_client,
        mock_chunking_service,
        mock_paper_repository,
        mock_chunk_repository,
    ):
        return IngestService(
            arxiv_client=mock_arxiv_client,
            pdf_parser=mock_pdf_parser,
            embeddings_client=mock_embeddings_client,
            chunking_service=mock_chunking_service,
            paper_repository=mock_paper_repository,
            chunk_repository=mock_chunk_repository,
            ingested_by=TEST_USER_ID,
        )

    @pytest.mark.asyncio
    async def test_ingest_papers_handles_arxiv_failure(self, ingest_service, mock_arxiv_client):
        """Verify failed status on arxiv error."""
        mock_arxiv_client.search_papers.side_effect = Exception("API error")
        request = IngestRequest(query="test")

        response = await ingest_service.ingest_papers(request)

        assert response.status == "failed"
        assert response.papers_fetched == 0
        assert len(response.errors) > 0
        assert "API error" in str(response.errors[0])

    @pytest.mark.asyncio
    async def test_ingest_papers_collects_processing_errors(
        self,
        ingest_service,
        mock_arxiv_client,
        mock_paper_repository,
        sample_arxiv_paper,
    ):
        """Verify errors list is populated on processing failures."""
        mock_arxiv_client.search_papers.return_value = [sample_arxiv_paper]
        mock_paper_repository.get_by_arxiv_id.return_value = None
        ingest_service.arxiv_client.download_pdf.side_effect = Exception("Download failed")

        request = IngestRequest(query="test")
        response = await ingest_service.ingest_papers(request)

        assert len(response.errors) == 1
        assert response.errors[0].arxiv_id == sample_arxiv_paper.arxiv_id


class TestIngestByIds:
    """Tests for ingest_by_ids error handling."""

    @pytest.fixture
    def ingest_service(
        self,
        mock_arxiv_client,
        mock_pdf_parser,
        mock_embeddings_client,
        mock_chunking_service,
        mock_paper_repository,
        mock_chunk_repository,
    ):
        return IngestService(
            arxiv_client=mock_arxiv_client,
            pdf_parser=mock_pdf_parser,
            embeddings_client=mock_embeddings_client,
            chunking_service=mock_chunking_service,
            paper_repository=mock_paper_repository,
            chunk_repository=mock_chunk_repository,
            ingested_by=TEST_USER_ID,
        )

    @pytest.mark.asyncio
    async def test_ingest_by_ids_handles_arxiv_failure(self, ingest_service, mock_arxiv_client):
        """Verify errors collected on arxiv failure."""
        mock_arxiv_client.get_papers_by_ids.side_effect = Exception("API error")

        response = await ingest_service.ingest_by_ids(["2301.00001"])

        assert response.status == "failed"
        assert len(response.errors) > 0
        assert "API error" in str(response.errors[0])

    @staticmethod
    def _row(arxiv_id: str, *, processed: bool = False) -> Mock:
        row = Mock()
        row.arxiv_id = arxiv_id
        row.title = "Stored title"
        row.authors = ["A"]
        row.abstract = "Stored abstract"
        row.categories = ["cs.LG"]
        row.published_date = datetime(2026, 11, 17, tzinfo=UTC)
        row.pdf_url = f"https://arxiv.org/pdf/{arxiv_id}"
        row.pdf_processed = processed
        return row

    @pytest.mark.asyncio
    async def test_a_stored_row_is_not_looked_up_on_arxiv(
        self, ingest_service, mock_arxiv_client, mock_paper_repository
    ):
        """Triage writes a metadata row per survivor; Stage 2 must not ask arXiv again."""
        mock_paper_repository.get_by_arxiv_id.return_value = self._row("2611.20537")
        ingest_service._process_single_paper = AsyncMock(return_value=None)

        await ingest_service.ingest_by_ids(["2611.20537"])

        mock_arxiv_client.get_papers_by_ids.assert_not_awaited()
        meta = ingest_service._process_single_paper.await_args.args[0]
        assert meta.arxiv_id == "2611.20537"
        assert meta.pdf_url == "https://arxiv.org/pdf/2611.20537"
        assert meta.title == "Stored title"

    @pytest.mark.asyncio
    async def test_only_ids_without_a_row_are_looked_up_in_one_request(
        self, ingest_service, mock_arxiv_client, mock_paper_repository
    ):
        rows = {"2611.00001": self._row("2611.00001")}
        mock_paper_repository.get_by_arxiv_id.side_effect = lambda i: rows.get(i)
        ingest_service._process_single_paper = AsyncMock(return_value=None)

        await ingest_service.ingest_by_ids(["2611.00001", "2611.00002", "2611.00003"])

        mock_arxiv_client.get_papers_by_ids.assert_awaited_once_with(["2611.00002", "2611.00003"])

    @pytest.mark.asyncio
    async def test_a_rate_limit_is_raised_not_reported(self, ingest_service, mock_arxiv_client):
        """The scoring task waits out the cooldown only if it sees the rate limit."""
        mock_arxiv_client.get_papers_by_ids.side_effect = ArxivRateLimitedError(
            "429", retry_after=300
        )

        with pytest.raises(ArxivRateLimitedError):
            await ingest_service.ingest_by_ids(["2611.20537"])

    @pytest.mark.asyncio
    async def test_a_failure_reports_its_root_cause_and_whether_it_is_permanent(
        self, ingest_service, mock_embeddings_client, mock_paper_repository, mock_chunking_service
    ):
        """`Failed to generate embeddings` alone hid two bugs on 2026-12-14."""
        mock_paper_repository.get_by_arxiv_id.return_value = self._row("2611.29156")
        mock_chunking_service.chunk_document.return_value = [Mock(text="x = y")]
        mock_embeddings_client.embed_documents.side_effect = UnicodeEncodeError(
            "utf-8", "\ud835", 0, 1, "surrogates not allowed"
        )

        response = await ingest_service.ingest_by_ids(["2611.29156"])

        (error,) = response.errors
        assert error.arxiv_id == "2611.29156"
        assert "Failed to generate embeddings for 2611.29156" in error.error
        assert "surrogates not allowed" in error.error
        assert error.error_type == "UnicodeEncodeError"
        assert error.permanent is True

    @pytest.mark.asyncio
    async def test_a_pdf_rate_limit_is_raised_not_reported(
        self, ingest_service, mock_arxiv_client, mock_paper_repository
    ):
        mock_paper_repository.get_by_arxiv_id.return_value = self._row("2611.20537")
        mock_arxiv_client.download_pdf.side_effect = ArxivRateLimitedError("429", retry_after=300)

        with pytest.raises(ArxivRateLimitedError):
            await ingest_service.ingest_by_ids(["2611.20537"])


class TestProcessSinglePaper:
    """Tests for _process_single_paper business logic."""

    @pytest.fixture
    def ingest_service(
        self,
        mock_arxiv_client,
        mock_pdf_parser,
        mock_embeddings_client,
        mock_chunking_service,
        mock_paper_repository,
        mock_chunk_repository,
    ):
        @asynccontextmanager
        async def mock_begin_nested():
            yield

        mock_paper_repository.session.begin_nested = mock_begin_nested

        return IngestService(
            arxiv_client=mock_arxiv_client,
            pdf_parser=mock_pdf_parser,
            embeddings_client=mock_embeddings_client,
            chunking_service=mock_chunking_service,
            paper_repository=mock_paper_repository,
            chunk_repository=mock_chunk_repository,
            ingested_by=TEST_USER_ID,
        )

    @pytest.mark.asyncio
    async def test_process_skips_existing_paper(
        self,
        ingest_service,
        mock_paper_repository,
        sample_arxiv_paper,
    ):
        """Verify skip when paper exists with full text and not force_reprocess."""
        existing_paper = Mock()
        existing_paper.pdf_processed = True
        mock_paper_repository.get_by_arxiv_id.return_value = existing_paper

        result = await ingest_service._process_single_paper(
            sample_arxiv_paper, force_reprocess=False
        )

        assert result is None
        mock_paper_repository.get_by_arxiv_id_for_update.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_process_fills_metadata_only_row_in_place(
        self,
        ingest_service,
        mock_paper_repository,
        mock_chunk_repository,
        mock_pdf_parser,
        mock_chunking_service,
        mock_embeddings_client,
        sample_arxiv_paper,
        sample_parsed_pdf,
        sample_chunks,
    ):
        """A row written by the public score endpoint (pdf_processed=False) is not a skip:
        it is updated in place, never re-inserted."""
        stub = Mock()
        stub.id = uuid.uuid4()
        stub.arxiv_id = sample_arxiv_paper.arxiv_id
        stub.title = sample_arxiv_paper.title
        stub.pdf_processed = False
        mock_paper_repository.get_by_arxiv_id.return_value = stub
        mock_paper_repository.get_by_arxiv_id_for_update.return_value = stub
        mock_paper_repository.update.return_value = stub
        mock_pdf_parser.parse_pdf.return_value = sample_parsed_pdf
        mock_chunking_service.chunk_document.return_value = sample_chunks
        mock_embeddings_client.embed_documents.return_value = [[0.1] * 1024] * len(sample_chunks)

        result = await ingest_service._process_single_paper(
            sample_arxiv_paper, force_reprocess=False
        )

        assert result is not None and result.status == "success"
        mock_paper_repository.create.assert_not_awaited()
        mock_paper_repository.update.assert_awaited_once()
        paper_id, data = mock_paper_repository.update.await_args.args
        assert paper_id == str(stub.id)
        assert data["pdf_processed"] is True and data["raw_text"] == sample_parsed_pdf.raw_text
        mock_chunk_repository.delete_by_paper_id.assert_awaited_once_with(str(stub.id))
        mock_chunk_repository.create_bulk.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_process_handles_download_failure(
        self,
        ingest_service,
        mock_arxiv_client,
        mock_paper_repository,
        sample_arxiv_paper,
    ):
        """Verify PDFProcessingError raised on download failure."""
        mock_paper_repository.get_by_arxiv_id.return_value = None
        mock_arxiv_client.download_pdf.side_effect = Exception("Download failed")

        with pytest.raises(PDFProcessingError):
            await ingest_service._process_single_paper(sample_arxiv_paper, force_reprocess=False)

    @pytest.mark.asyncio
    async def test_process_handles_empty_chunks(
        self,
        ingest_service,
        mock_paper_repository,
        mock_pdf_parser,
        mock_chunking_service,
        sample_arxiv_paper,
        sample_parsed_pdf,
    ):
        """Verify InsufficientChunksError raised when no chunks."""
        mock_paper_repository.get_by_arxiv_id.return_value = None
        mock_pdf_parser.parse_pdf.return_value = sample_parsed_pdf
        mock_chunking_service.chunk_document.return_value = []

        with pytest.raises(InsufficientChunksError):
            await ingest_service._process_single_paper(sample_arxiv_paper, force_reprocess=False)

    @pytest.mark.asyncio
    async def test_process_handles_embedding_failure(
        self,
        ingest_service,
        mock_paper_repository,
        mock_pdf_parser,
        mock_chunking_service,
        mock_embeddings_client,
        sample_arxiv_paper,
        sample_parsed_pdf,
        sample_chunks,
    ):
        """Verify EmbeddingServiceError raised on embedding failure."""
        mock_paper_repository.get_by_arxiv_id.return_value = None
        mock_pdf_parser.parse_pdf.return_value = sample_parsed_pdf
        mock_chunking_service.chunk_document.return_value = sample_chunks
        mock_embeddings_client.embed_documents.side_effect = Exception("Embedding failed")

        with pytest.raises(EmbeddingServiceError):
            await ingest_service._process_single_paper(sample_arxiv_paper, force_reprocess=False)

    @pytest.mark.asyncio
    async def test_process_handles_concurrent_lock(
        self,
        ingest_service,
        mock_paper_repository,
        mock_pdf_parser,
        mock_chunking_service,
        mock_embeddings_client,
        sample_arxiv_paper,
        sample_parsed_pdf,
        sample_chunks,
    ):
        """Verify OperationalError handling when row locked by another process."""
        mock_paper_repository.get_by_arxiv_id.return_value = None
        mock_pdf_parser.parse_pdf.return_value = sample_parsed_pdf
        mock_chunking_service.chunk_document.return_value = sample_chunks
        mock_embeddings_client.embed_documents.return_value = [[0.1] * 1024] * len(sample_chunks)
        mock_paper_repository.get_by_arxiv_id_for_update.side_effect = OperationalError(
            "could not obtain lock", None, None
        )

        result = await ingest_service._process_single_paper(
            sample_arxiv_paper, force_reprocess=False
        )

        assert result is None

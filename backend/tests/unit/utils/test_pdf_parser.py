"""Tests for PDFParser null byte handling."""

from unittest.mock import MagicMock, patch

import pytest

from src.utils.pdf_parser import PDFParser, clean_page_text


def _make_page(text: str) -> MagicMock:
    """Build a mock pypdf page that returns the given text."""
    page = MagicMock()
    page.extract_text.return_value = text
    return page


@pytest.fixture
def parser() -> PDFParser:
    return PDFParser()


class TestNullByteStripping:
    """pypdf sometimes returns \\x00 from malformed font tables.

    PostgreSQL TEXT columns reject null bytes, so the parser must strip
    them before any downstream consumer sees the text.
    """

    @pytest.mark.asyncio
    async def test_null_bytes_stripped_from_raw_text(self, parser: PDFParser):
        pages = [_make_page("Hello\x00 world\x00")]
        reader = MagicMock()
        reader.pages = pages

        with patch("pypdf.PdfReader", return_value=reader):
            result = await parser.parse_pdf("/fake/path.pdf")

        assert "\x00" not in result.raw_text
        assert "Hello world" in result.raw_text

    @pytest.mark.asyncio
    async def test_null_bytes_stripped_from_sections(self, parser: PDFParser):
        pages = [_make_page("Section\x00 content")]
        reader = MagicMock()
        reader.pages = pages

        with patch("pypdf.PdfReader", return_value=reader):
            result = await parser.parse_pdf("/fake/path.pdf")

        assert "\x00" not in result.sections[0]["content"]
        assert "Section content" in result.sections[0]["content"]

    @pytest.mark.asyncio
    async def test_clean_text_unchanged(self, parser: PDFParser):
        pages = [_make_page("No null bytes here")]
        reader = MagicMock()
        reader.pages = pages

        with patch("pypdf.PdfReader", return_value=reader):
            result = await parser.parse_pdf("/fake/path.pdf")

        assert "No null bytes here" in result.raw_text

    @pytest.mark.asyncio
    async def test_multiple_pages_all_stripped(self, parser: PDFParser):
        pages = [
            _make_page("Page\x00 one"),
            _make_page("Page\x00 two"),
        ]
        reader = MagicMock()
        reader.pages = pages

        with patch("pypdf.PdfReader", return_value=reader):
            result = await parser.parse_pdf("/fake/path.pdf")

        assert "\x00" not in result.raw_text
        assert "Page one" in result.raw_text
        assert "Page two" in result.raw_text
        assert len(result.sections) == 2
        for section in result.sections:
            assert "\x00" not in section["content"]


class TestCleanPageText:
    """Text with UTF-16 surrogates could not be sent to the embeddings API (2026-12-14)."""

    def test_a_lone_surrogate_becomes_a_replacement_character(self):
        cleaned = clean_page_text("x = \ud835 y")

        assert cleaned == "x = " + chr(0xFFFD) + " y"
        cleaned.encode("utf-8")  # would raise before the fix

    def test_a_split_pair_is_joined_back_into_its_character(self):
        assert clean_page_text(chr(0xD835) + chr(0xDC61)) == chr(0x1D461)

    def test_ordinary_text_and_real_characters_are_unchanged(self):
        text = "Rollout " + chr(0x2013) + " " + chr(0x1D461) + " caf" + chr(0xE9)

        assert clean_page_text(text) == text

    def test_null_bytes_are_removed(self):
        assert clean_page_text("a\x00b") == "ab"

    async def test_parsed_pages_are_cleaned(self, parser: PDFParser):
        page = MagicMock()
        page.extract_text.return_value = "lone \ud835 half"
        reader = MagicMock(pages=[page])

        with patch("pypdf.PdfReader", return_value=reader):
            parsed = await parser.parse_pdf("/x.pdf", arxiv_id="2611.29156")

        parsed.raw_text.encode("utf-8")
        parsed.sections[0]["content"].encode("utf-8")

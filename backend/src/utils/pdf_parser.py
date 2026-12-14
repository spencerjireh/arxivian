"""PDF parser service using Docling."""

import asyncio
from dataclasses import dataclass

from src.exceptions import PDFProcessingError


@dataclass
class ParsedDocument:
    """Parsed PDF document with structure."""

    raw_text: str
    sections: list[dict]
    references: list[str]
    metadata: dict


def clean_page_text(text: str) -> str:
    """Make extracted text safe to store and to send as JSON.

    pypdf can return NUL bytes, which PostgreSQL text rejects, and UTF-16 surrogates, which
    UTF-8 cannot encode: a math alphanumeric symbol such as U+1D461 sometimes comes back as
    its two halves, and sometimes as one half alone. A lone half made the embeddings request
    fail before it was sent (`'utf-8' codec can't encode character '\\ud835'`), so 8 of 277
    papers re-scored on 2026-12-14 could not be scored. A pair is joined back into its
    character; a lone half becomes U+FFFD.
    """
    text = text.replace("\x00", "")
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


class PDFParser:
    """Parser for extracting text and structure from PDFs."""

    def __init__(self):
        """Initialize PDF parser."""
        pass

    async def parse_pdf(self, pdf_path: str, arxiv_id: str = "unknown") -> ParsedDocument:
        """
        Parse PDF and extract structured content.

        Args:
            pdf_path: Path to PDF file
            arxiv_id: arXiv ID for error reporting

        Returns:
            ParsedDocument with text, sections, and metadata

        Raises:
            PDFProcessingError: If PDF parsing fails
        """
        # Run blocking operation in thread pool
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, self._parse_pdf_sync, pdf_path, arxiv_id)

    def _parse_pdf_sync(self, pdf_path: str, arxiv_id: str = "unknown") -> ParsedDocument:
        """
        Synchronous PDF parsing (runs in thread pool).

        This is a simplified implementation. In production, you would use
        Docling library for advanced parsing of academic papers.

        Args:
            pdf_path: Path to PDF file
            arxiv_id: arXiv ID for error reporting

        Raises:
            PDFProcessingError: If PDF parsing fails
        """
        try:
            # For now, use simple pypdf fallback
            from pypdf import PdfReader

            reader = PdfReader(pdf_path)
            raw_text = ""
            sections = []

            # Extract text from all pages
            for page_num, page in enumerate(reader.pages, start=1):
                page_text = page.extract_text()
                page_text = clean_page_text(page_text)
                raw_text += page_text + "\n\n"

                # Simple section detection (in production, use Docling)
                sections.append(
                    {
                        "title": f"Page {page_num}",
                        "content": page_text,
                        "page_start": page_num,
                        "page_end": page_num,
                    }
                )

            # Extract metadata
            metadata = {"parser": "pypdf", "pages": len(reader.pages), "file_path": pdf_path}

            # Simple reference extraction (look for common patterns)
            references = self._extract_references(raw_text)

            return ParsedDocument(
                raw_text=raw_text.strip(),
                sections=sections,
                references=references,
                metadata=metadata,
            )

        except Exception as e:
            raise PDFProcessingError(
                arxiv_id=arxiv_id,
                stage="parsing",
                message=str(e),
            ) from e

    def _extract_references(self, text: str) -> list[str]:
        """
        Extract references from text.

        This is a simplified implementation. In production, use
        proper citation parsing.
        """
        references = []

        # Look for common reference patterns
        lines = text.split("\n")
        in_references = False

        for line in lines:
            line = line.strip()

            # Detect references section
            if line.lower() in ["references", "bibliography", "works cited"]:
                in_references = True
                continue

            # Extract reference lines
            # Simple heuristic: lines that start with [number] or author names
            if in_references and line and (line[0].isdigit() or line[0] == "["):
                references.append(line)

        return references[:50]  # Limit to first 50 references

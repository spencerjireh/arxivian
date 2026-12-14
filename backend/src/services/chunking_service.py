"""Text chunking service for splitting documents into retrievable chunks."""

from dataclasses import dataclass

# Longest chunk text, in characters. The embeddings model takes at most 8192 tokens per
# input and a token is at least about one character of ordinary text, so 6000 characters
# stays under the limit however the text tokenizes. A chunk is 600 words and normally
# about 4000 characters; the cap only bites when PDF extraction loses the spaces (tables,
# formulas), which made a 21813-character chunk on 2611.28736 and a 400 from OpenAI
# (2026-12-14).
MAX_CHUNK_CHARS = 6000


@dataclass
class TextChunk:
    """A chunk of text with metadata."""

    text: str
    chunk_index: int
    section_name: str | None = None
    page_number: int | None = None
    word_count: int = 0


class ChunkingService:
    """Service for chunking documents into overlapping text segments."""

    def __init__(
        self,
        target_words: int = 600,
        overlap_words: int = 100,
        min_chunk_words: int = 100,
        max_chunk_chars: int = MAX_CHUNK_CHARS,
    ):
        """
        Initialize chunking service.

        Args:
            target_words: Target words per chunk
            overlap_words: Words to overlap between chunks
            min_chunk_words: Minimum words for a valid chunk
            max_chunk_chars: Longest chunk text; a longer window is split into several chunks
        """
        self.max_chunk_chars = max_chunk_chars
        self.target_words = target_words
        self.overlap_words = overlap_words
        self.min_chunk_words = min_chunk_words

    def chunk_document(self, text: str, sections: list[dict] | None = None) -> list[TextChunk]:
        """
        Chunk document with section-awareness.

        Args:
            text: Full document text
            sections: Optional list of sections with {title, content, page_start, page_end}

        Returns:
            List of TextChunk objects
        """
        if sections:
            return self._chunk_with_sections(sections)
        else:
            return self._chunk_plain_text(text)

    def _fit(self, words: list[str]) -> list[list[str]]:
        """Split one window of words into pieces whose joined text fits `max_chunk_chars`.

        Almost always returns the window unchanged. A single "word" longer than the cap
        (text extracted with no spaces) is cut into cap-sized slices.
        """
        cap = self.max_chunk_chars
        if sum(len(w) for w in words) + len(words) - 1 <= cap:
            return [words]
        pieces: list[list[str]] = []
        current: list[str] = []
        size = 0
        for word in words:
            parts = [word[i : i + cap] for i in range(0, len(word), cap)] or [word]
            for part in parts:
                added = len(part) + (1 if current else 0)
                if current and size + added > cap:
                    pieces.append(current)
                    current, size, added = [], 0, len(part)
                current.append(part)
                size += added
        if current:
            pieces.append(current)
        return pieces

    def _chunk_plain_text(self, text: str) -> list[TextChunk]:
        """Chunk plain text without section boundaries."""
        words = text.split()
        chunks = []
        chunk_index = 0

        i = 0
        while i < len(words):
            # Get chunk of target size
            chunk_words = words[i : i + self.target_words]

            # Skip if too small (unless it's the last chunk)
            if len(chunk_words) < self.min_chunk_words and i + self.target_words < len(words):
                i += self.target_words - self.overlap_words
                continue

            for piece in self._fit(chunk_words):
                chunks.append(
                    TextChunk(text=" ".join(piece), chunk_index=chunk_index, word_count=len(piece))
                )
                chunk_index += 1

            # Move forward with overlap
            i += self.target_words - self.overlap_words

        return chunks

    def _chunk_with_sections(self, sections: list[dict]) -> list[TextChunk]:
        """Chunk text respecting section boundaries."""
        chunks = []
        chunk_index = 0

        for section in sections:
            section_name = section.get("title", "Unknown")
            section_content = section.get("content", "")
            page_start = section.get("page_start")

            # Chunk this section
            words = section_content.split()

            i = 0
            while i < len(words):
                chunk_words = words[i : i + self.target_words]

                # Skip tiny chunks unless last in section
                if len(chunk_words) < self.min_chunk_words and i + self.target_words < len(words):
                    i += self.target_words - self.overlap_words
                    continue

                for piece in self._fit(chunk_words):
                    chunks.append(
                        TextChunk(
                            text=" ".join(piece),
                            chunk_index=chunk_index,
                            section_name=section_name,
                            page_number=page_start,
                            word_count=len(piece),
                        )
                    )
                    chunk_index += 1
                i += self.target_words - self.overlap_words

        return chunks

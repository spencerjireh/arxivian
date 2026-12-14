"""Tests for ChunkingService: the chunk length cap."""

from src.services.chunking_service import MAX_CHUNK_CHARS, ChunkingService


class TestChunkLengthCap:
    """A chunk must fit the embeddings model's 8192-token input.

    Text extracted with few spaces made a 21813-character chunk on 2611.28736 and OpenAI
    answered 400, so the paper could not be scored (2026-12-14).
    """

    def test_ordinary_text_is_chunked_as_before(self):
        text = " ".join(f"word{i}" for i in range(1300))

        chunks = ChunkingService().chunk_document(text)

        assert [c.word_count for c in chunks] == [600, 600, 300]
        assert chunks[0].text.split()[0] == "word0"
        assert chunks[1].text.split()[0] == "word500"

    def test_a_window_of_long_words_is_split_under_the_cap(self):
        # One 500-word window (no overlap window follows), about 25500 characters.
        words = ["x" * 50 for _ in range(500)]

        chunks = ChunkingService().chunk_document(" ".join(words))

        assert len(chunks) > 1
        assert all(len(c.text) <= MAX_CHUNK_CHARS for c in chunks)
        assert [w for c in chunks for w in c.text.split()] == words
        assert [c.chunk_index for c in chunks] == list(range(len(chunks)))

    def test_one_word_longer_than_the_cap_is_cut(self):
        blob = "y" * 21813

        chunks = ChunkingService().chunk_document(blob)

        assert all(len(c.text) <= MAX_CHUNK_CHARS for c in chunks)
        assert "".join(c.text for c in chunks) == blob

    def test_sections_are_capped_too_and_keep_their_metadata(self):
        section = {"title": "Page 3", "content": "z" * 15000, "page_start": 3}

        chunks = ChunkingService().chunk_document("", sections=[section])

        assert len(chunks) == 3
        assert all(len(c.text) <= MAX_CHUNK_CHARS for c in chunks)
        assert {(c.section_name, c.page_number) for c in chunks} == {("Page 3", 3)}

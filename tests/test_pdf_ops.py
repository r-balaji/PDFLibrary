import asyncio
import io
import threading

import pikepdf
import pytest

from app.pdf_ops import ChunkSpec, PdfPageTooLargeError, chunk_pdf, compute_chunks, compute_chunks_by_size, compute_split_page_groups, extract_pages, get_page_count, run_pdf_work, split_by_pages


def make_pdf(page_count: int) -> bytes:
    pdf = pikepdf.Pdf.new()
    for _ in range(page_count):
        page = pikepdf.Page(pikepdf.Dictionary(
            Type=pikepdf.Name('/Page'),
            MediaBox=[0, 0, 612, 792],
            Resources=pikepdf.Dictionary(),
        ))
        pdf.pages.append(page)
    buf = io.BytesIO()
    pdf.save(buf)
    return buf.getvalue()


class TestComputeChunks:
    def test_single_chunk_when_pages_lte_chunk_size(self):
        chunks = compute_chunks(5, 8, 2)
        assert len(chunks) == 1
        assert chunks[0].chunk_index == 0
        assert chunks[0].start_page == 1
        assert chunks[0].end_page == 5

    def test_overlapping_chunks_for_larger_docs(self):
        chunks = compute_chunks(14, 8, 2)
        assert len(chunks) == 2
        assert chunks[0].start_page == 1 and chunks[0].end_page == 8
        assert chunks[1].start_page == 7 and chunks[1].end_page == 14

    def test_clamps_overlap_when_equal_to_chunk_size(self):
        chunks = compute_chunks(20, 8, 8)
        assert chunks[0].start_page == 1
        assert chunks[1].start_page == 2  # stride = 1

    def test_invalid_input(self):
        assert compute_chunks(0, 8, 2) == []
        assert compute_chunks(-1, 8, 2) == []
        assert compute_chunks(10, 0, 2) != []  # chunk_size clamped to 1


class TestComputeChunksBySize:
    def test_packs_all_pages_when_under_byte_target(self):
        source = make_pdf(14)
        chunks = compute_chunks_by_size(source, len(source) + 1024, 0)

        assert chunks == [ChunkSpec(chunk_index=0, start_page=1, end_page=14)]

    def test_splits_by_saved_pdf_byte_size(self):
        source = make_pdf(4)
        two_page_size = len(chunk_pdf(source, [ChunkSpec(chunk_index=0, start_page=1, end_page=2)])[0])

        chunks = compute_chunks_by_size(source, two_page_size, 0)

        assert chunks == [
            ChunkSpec(chunk_index=0, start_page=1, end_page=2),
            ChunkSpec(chunk_index=1, start_page=3, end_page=4),
        ]

    def test_emits_single_page_when_one_page_exceeds_target(self):
        source = make_pdf(2)
        one_page_size = len(chunk_pdf(source, [ChunkSpec(chunk_index=0, start_page=1, end_page=1)])[0])

        chunks = compute_chunks_by_size(source, one_page_size - 1, 0)

        assert chunks[0] == ChunkSpec(chunk_index=0, start_page=1, end_page=1)

    def test_zero_or_missing_byte_target_returns_empty(self):
        assert compute_chunks_by_size(make_pdf(2), 0, 0) == []

    @pytest.mark.parametrize('pages_per_chunk', [1, 2, 3, 5])
    def test_incremental_sizing_respects_saved_output_size(self, pages_per_chunk):
        source = make_pdf(7)
        target = len(extract_pages(source, range(1, pages_per_chunk + 1)))
        specs = compute_chunks_by_size(source, target, 0)
        pages = []
        for spec in specs:
            page_numbers = list(range(spec.start_page, spec.end_page + 1))
            pages.extend(page_numbers)
            output = extract_pages(source, page_numbers)
            assert len(output) <= target or len(page_numbers) == 1
        assert pages == list(range(1, 8))


class TestComputeSplitPageGroups:
    def test_keeps_an_under_limit_segment_together(self):
        source = make_pdf(5)
        pages = [5, 1, 4]
        target = len(extract_pages(source, pages))
        assert compute_split_page_groups(source, pages, target) == [pages]

    def test_size_limited_parts_preserve_non_contiguous_page_order(self):
        with pikepdf.open(io.BytesIO(make_pdf(5))) as pdf, io.BytesIO() as buffer:
            for index, page in enumerate(pdf.pages):
                page.MediaBox = [0, 0, 100 + index, 200]
            pdf.save(buffer)
            source = buffer.getvalue()
        pages = [5, 1, 4, 2]
        target = len(extract_pages(source, pages[:2]))

        groups = compute_split_page_groups(source, pages, target)

        assert groups == [[5, 1], [4, 2]]
        actual_pages = []
        for group in groups:
            output = extract_pages(source, group)
            assert len(output) <= target
            with pikepdf.open(io.BytesIO(output)) as pdf:
                actual_pages.extend(int(page.MediaBox[2]) for page in pdf.pages)
        assert actual_pages == [104, 100, 103, 101]

    def test_rejects_a_single_page_over_the_limit(self):
        source = make_pdf(2)
        target = len(extract_pages(source, [1])) - 1
        with pytest.raises(PdfPageTooLargeError):
            compute_split_page_groups(source, [1, 2], target)


class TestGetPageCount:
    def test_returns_page_count(self):
        assert get_page_count(make_pdf(7)) == 7


class TestChunkPdf:
    def test_produces_n_pdfs_with_expected_page_counts(self):
        source = make_pdf(14)
        specs = compute_chunks(14, 8, 2)
        chunks = chunk_pdf(source, specs)
        assert len(chunks) == 2
        assert get_page_count(chunks[0]) == 8
        assert get_page_count(chunks[1]) == 8


class TestSplitByPages:
    def test_one_output_per_segment(self):
        source = make_pdf(10)
        segments = [
            {'pages': [1, 2, 3]},
            {'pages': [4, 5, 6]},
            {'pages': [7, 8, 9, 10]},
        ]
        outs = split_by_pages(source, segments)
        assert len(outs) == 3
        assert get_page_count(outs[0]) == 3
        assert get_page_count(outs[1]) == 3
        assert get_page_count(outs[2]) == 4

    def test_non_contiguous_pages(self):
        source = make_pdf(12)
        segments = [
            {'pages': [1, 10]},    # license front + back
            {'pages': [3, 4, 5]},  # bank statement
        ]
        outs = split_by_pages(source, segments)
        assert get_page_count(outs[0]) == 2
        assert get_page_count(outs[1]) == 3

    def test_preserves_page_order_as_given(self):
        with pikepdf.open(io.BytesIO(make_pdf(5))) as pdf, io.BytesIO() as buffer:
            for index, page in enumerate(pdf.pages):
                page.MediaBox = [0, 0, 100 + index, 200]
            pdf.save(buffer)
            source = buffer.getvalue()
        outs = split_by_pages(source, [{'pages': [5, 1]}])
        assert get_page_count(outs[0]) == 2
        for output in (outs[0], extract_pages(source, [5, 1])):
            with pikepdf.open(io.BytesIO(output)) as pdf:
                assert [int(page.MediaBox[2]) for page in pdf.pages] == [104, 100]


def test_cancelled_pdf_work_waits_for_the_worker():
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def work():
        started.set()
        release.wait(timeout=5)
        finished.set()

    async def scenario():
        task = asyncio.create_task(run_pdf_work(work))
        try:
            async def wait_for_worker():
                while not started.is_set():
                    await asyncio.sleep(0.001)
            await asyncio.wait_for(wait_for_worker(), timeout=2)
            task.cancel()
            await asyncio.sleep(0.01)
            assert not task.done()
            assert not finished.is_set()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2)
            assert finished.is_set()
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())

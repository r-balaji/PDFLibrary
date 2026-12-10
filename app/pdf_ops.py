import asyncio
import io
from dataclasses import dataclass
from typing import Iterable, List, Sequence

import pikepdf


class PdfPageTooLargeError(ValueError):
    pass


@dataclass
class ChunkSpec:
    chunk_index: int
    start_page: int  # 1-based
    end_page: int    # 1-based, inclusive


async def run_pdf_work(operation, *args):
    task = asyncio.create_task(asyncio.to_thread(operation, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # A cancelled request must not release its slot while PDF work still uses memory.
        await asyncio.gather(task, return_exceptions=True)
        raise


def compute_chunks(total_pages: int, chunk_size: int = 8, overlap: int = 2) -> List[ChunkSpec]:
    """Mirror of pdfUtil.computeChunks (LWC). Overlapping 8-page chunks by default."""
    if not isinstance(total_pages, int) or total_pages < 1:
        return []
    chunk_size = max(1, chunk_size)
    overlap = max(0, overlap)
    if overlap >= chunk_size:
        overlap = chunk_size - 1

    stride = chunk_size - overlap
    chunks: List[ChunkSpec] = []
    chunk_index = 0
    start_page = 1
    while start_page <= total_pages:
        end_page = min(start_page + chunk_size - 1, total_pages)
        chunks.append(ChunkSpec(chunk_index=chunk_index, start_page=start_page, end_page=end_page))
        if end_page >= total_pages:
            break
        start_page += stride
        chunk_index += 1
    return chunks


def compute_chunks_by_size(source_bytes: bytes, max_chunk_bytes: int, overlap: int = 0) -> List[ChunkSpec]:
    """Pack contiguous page ranges by saved PDF byte size.

    max_chunk_bytes is treated as the primary boundary. If one page alone exceeds
    the limit, emit that single-page chunk so callers get a deterministic service
    response and can surface/provider-handle the oversized file.
    """
    if not isinstance(max_chunk_bytes, int) or max_chunk_bytes < 1:
        return []

    with io.BytesIO(source_bytes) as stream, pikepdf.open(stream) as source:
        total_pages = len(source.pages)
        if total_pages < 1:
            return []

        overlap = max(0, overlap)
        chunks: List[ChunkSpec] = []
        chunk_index = 0
        start_page = 1
        while start_page <= total_pages:
            end_page = _find_largest_chunk_end(source.pages, start_page, total_pages, max_chunk_bytes)
            chunks.append(ChunkSpec(chunk_index=chunk_index, start_page=start_page, end_page=end_page))
            if end_page >= total_pages:
                break
            pages_in_chunk = end_page - start_page + 1
            safe_overlap = min(overlap, max(0, pages_in_chunk - 1))
            start_page = end_page - safe_overlap + 1
            chunk_index += 1
        return chunks


def compute_split_page_groups(source_bytes: bytes, pages: List[int], max_output_bytes: int) -> List[List[int]]:
    """Plan size-limited parts without changing the requested source-page order."""
    with io.BytesIO(source_bytes) as stream, pikepdf.open(stream) as source:
        selected_pages = [source.pages[page_number - 1] for page_number in pages]
        groups = []
        start_page = 1
        while start_page <= len(selected_pages):
            end_page = _find_largest_chunk_end(selected_pages, start_page, len(selected_pages), max_output_bytes, allow_oversized_page=False)
            groups.append(pages[start_page - 1:end_page])
            start_page = end_page + 1
        return groups


def _find_largest_chunk_end(source_pages: Sequence[pikepdf.Page], start_page: int, total_pages: int, max_chunk_bytes: int, allow_oversized_page: bool = True) -> int:
    best_end_page = start_page
    with pikepdf.Pdf.new() as candidate:
        for end_page in range(start_page, total_pages + 1):
            candidate.pages.append(source_pages[end_page - 1])
            with io.BytesIO() as buffer:
                candidate.save(buffer)
                candidate_size = buffer.tell()
            if candidate_size > max_chunk_bytes and end_page > start_page:
                return best_end_page
            best_end_page = end_page
            if candidate_size > max_chunk_bytes:
                if not allow_oversized_page:
                    raise PdfPageTooLargeError('A single PDF page exceeds the output size limit.')
                return end_page
    return best_end_page


def _copy_pages(source: pikepdf.Pdf, pages: Iterable[int]) -> bytes:
    with pikepdf.Pdf.new() as output, io.BytesIO() as buffer:
        for page_number in pages:
            output.pages.append(source.pages[page_number - 1])
        output.save(buffer)
        return buffer.getvalue()


def extract_pages(source_bytes: bytes, pages: Iterable[int]) -> bytes:
    """Create one output PDF so callers can upload and release it before the next."""
    with io.BytesIO(source_bytes) as stream, pikepdf.open(stream) as source:
        return _copy_pages(source, pages)


def chunk_pdf(source_bytes: bytes, chunks: List[ChunkSpec]) -> List[bytes]:
    """Build one sub-PDF per chunk. Returns raw bytes per chunk in chunk order."""
    with io.BytesIO(source_bytes) as stream, pikepdf.open(stream) as source:
        out = []
        for chunk in chunks:
            out.append(_copy_pages(source, range(chunk.start_page, chunk.end_page + 1)))
        return out


def split_by_pages(source_bytes: bytes, segments: List[dict]) -> List[bytes]:
    """Slice the source PDF into one sub-PDF per segment using each segment's
    absolute page list. Non-contiguous pages (e.g. license front + back on
    scattered pages) work natively since pikepdf accepts arbitrary index lists."""
    with io.BytesIO(source_bytes) as stream, pikepdf.open(stream) as source:
        out = []
        for seg in segments:
            out.append(_copy_pages(source, seg['pages']))
        return out


def get_page_count(source_bytes: bytes) -> int:
    """Page count of a PDF without copying it."""
    with io.BytesIO(source_bytes) as stream, pikepdf.open(stream) as pdf:
        return len(pdf.pages)

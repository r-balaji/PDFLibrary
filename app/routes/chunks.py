import logging
from typing import Optional

import httpx
import pikepdf
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from ..errors import ServiceError
from ..pdf_ops import compute_chunks, compute_chunks_by_size, extract_pages, get_page_count, run_pdf_work
from ..sf_client import SalesforceContext, SalesforceFilesClient, UploadOptions, validate_salesforce_id

router = APIRouter()
log = logging.getLogger(__name__)


class ChunkBody(BaseModel):
    jobId: str
    sourceContentVersionId: str
    sfInstanceUrl: str
    sfAccessToken: str
    sfApiVersion: Optional[str] = '60.0'
    libraryId: Optional[str] = None
    maxChunkBytes: Optional[int] = Field(default=None, gt=0)
    chunkSize: Optional[int] = Field(default=8, gt=0)
    overlap: Optional[int] = Field(default=None, ge=0)


class ChunkOutput(BaseModel):
    chunkIndex: int
    contentDocumentId: str
    contentVersionId: str
    pageOffset: int
    pageCount: int


@router.post('/v1/chunks')
async def chunks_route(body: ChunkBody, request: Request):
    config = request.app.state.config
    job_log = log.getChild(body.jobId)

    ctx = SalesforceContext(
        instance_url=body.sfInstanceUrl,
        access_token=body.sfAccessToken,
        api_version=body.sfApiVersion or '60.0',
    )
    sf = SalesforceFilesClient(ctx, job_log)

    failure_code = 'SF_ORG_VERIFICATION_FAILED'
    try:
        for record_id in (body.sourceContentVersionId, body.libraryId):
            if record_id is not None:
                validate_salesforce_id(record_id)
        async with request.app.state.pdf_semaphore:
            try:
                await sf.verify_org_domain()
                failure_code = 'SOURCE_DOWNLOAD_FAILED'
                source_bytes = await sf.download_version_data(body.sourceContentVersionId)
                if len(source_bytes) > config.max_source_bytes:
                    raise ServiceError('SOURCE_TOO_LARGE')

                total_pages = await run_pdf_work(get_page_count, source_bytes)
                if total_pages < 1:
                    raise ServiceError('PDF_NO_PAGES')

                failure_code = 'PDF_OUTPUT_FAILED'
                if body.maxChunkBytes is not None:
                    overlap = body.overlap if body.overlap is not None else 0
                    chunk_specs = await run_pdf_work(compute_chunks_by_size, source_bytes, body.maxChunkBytes, overlap)
                    job_log.info(
                        f'computed {len(chunk_specs)} byte-sized chunks from '
                        f'{total_pages} pages with maxChunkBytes={body.maxChunkBytes}'
                    )
                else:
                    overlap = body.overlap if body.overlap is not None else 2
                    chunk_size = body.chunkSize if body.chunkSize is not None else 8
                    chunk_specs = compute_chunks(total_pages, chunk_size, overlap)
                    job_log.info(f'computed {len(chunk_specs)} page-sized chunks from {total_pages} pages')

                outputs = []
                for spec in chunk_specs:
                    failure_code = 'PDF_OUTPUT_FAILED'
                    chunk_bytes = await run_pdf_work(extract_pages, source_bytes, range(spec.start_page, spec.end_page + 1))
                    failure_code = 'SF_UPLOAD_FAILED'
                    up = await sf.upload_content_version(chunk_bytes, UploadOptions(
                        title=f'bundle_chunk_{spec.chunk_index}',
                        file_name=f'bundle_chunk_{spec.chunk_index}.pdf',
                        first_publish_location_id=body.libraryId,
                    ))
                    chunk_bytes = None
                    outputs.append(ChunkOutput(
                        chunkIndex=spec.chunk_index,
                        contentDocumentId=up.content_document_id,
                        contentVersionId=up.content_version_id,
                        pageOffset=spec.start_page,
                        pageCount=spec.end_page - spec.start_page + 1,
                    ))

                job_log.info(f'{len(outputs)} chunks uploaded')
                return {'totalPages': total_pages, 'chunks': [o.model_dump() for o in outputs]}
            finally:
                source_bytes = None
                chunk_bytes = None

    except HTTPException:
        raise
    except pikepdf.PasswordError as exc:
        job_log.error('PDF password is required')
        raise ServiceError('PDF_PASSWORD_REQUIRED') from exc
    except pikepdf.PdfError as exc:
        job_log.error('Source PDF could not be read')
        raise ServiceError('PDF_UNREADABLE') from exc
    except httpx.TimeoutException as exc:
        job_log.error('Salesforce connection timed out')
        raise ServiceError('CONNECTION_TIMEOUT') from exc
    except httpx.RequestError as exc:
        job_log.error('Salesforce connection failed: code=%s', failure_code)
        raise ServiceError(failure_code) from exc
    except Exception as exc:
        code = 'PDF_OUTPUT_FAILED' if failure_code == 'PDF_OUTPUT_FAILED' else 'UNEXPECTED_ERROR'
        job_log.error('PDF chunk processing failed: code=%s', code)
        raise ServiceError(code) from exc

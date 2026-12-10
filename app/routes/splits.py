import logging
from typing import List, Optional

import httpx
import pikepdf
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from ..errors import ServiceError
from ..pdf_ops import PdfPageTooLargeError, compute_split_page_groups, extract_pages, get_page_count, run_pdf_work
from ..sf_client import SalesforceContext, SalesforceFilesClient, UploadOptions, validate_salesforce_id

router = APIRouter()
log = logging.getLogger(__name__)


class SegmentInput(BaseModel):
    documentType: str
    pages: List[int]   # 1-based absolute page numbers
    fileName: str      # already built by Apex


class SplitBody(BaseModel):
    jobId: str
    sourceContentVersionId: str
    sfInstanceUrl: str
    sfAccessToken: str
    sfApiVersion: Optional[str] = '60.0'
    libraryId: Optional[str] = None
    targetFolderId: Optional[str] = None
    linkToRecordId: Optional[str] = None
    maxOutputBytes: int = Field(default=10_000_000, gt=0)
    segments: List[SegmentInput]


class SplitOutput(BaseModel):
    fileName: str
    contentDocumentId: str
    contentVersionId: str
    documentType: str
    pages: List[int]


@router.post('/v1/splits')
async def splits_route(body: SplitBody, request: Request):
    if not body.segments:
        raise ServiceError('SPLIT_SEGMENTS_REQUIRED')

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
        for record_id in (body.sourceContentVersionId, body.libraryId, body.targetFolderId, body.linkToRecordId):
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

                planned_segments = []
                for seg in body.segments:
                    if not seg.pages:
                        raise ServiceError('SEGMENT_PAGES_REQUIRED')
                    invalid_pages = [p for p in seg.pages if p < 1 or p > total_pages]
                    if invalid_pages:
                        raise ServiceError('PAGE_RANGE_INVALID')

                    failure_code = 'PDF_OUTPUT_FAILED'
                    page_groups = await run_pdf_work(compute_split_page_groups, source_bytes, seg.pages, body.maxOutputBytes)
                    stem = seg.fileName[:-4] if seg.fileName.lower().endswith('.pdf') else seg.fileName
                    for part_index, pages in enumerate(page_groups, start=1):
                        file_name = f'{stem}_{part_index}.pdf' if len(page_groups) > 1 else seg.fileName
                        planned_segments.append(SegmentInput(documentType=seg.documentType, pages=pages, fileName=file_name))

                outputs = []
                warnings = []
                for seg in planned_segments:
                    failure_code = 'PDF_OUTPUT_FAILED'
                    seg_bytes = await run_pdf_work(extract_pages, source_bytes, seg.pages)
                    if len(seg_bytes) > body.maxOutputBytes:
                        raise ServiceError('PDF_OUTPUT_TOO_LARGE')
                    title = seg.fileName[:-4] if seg.fileName.lower().endswith('.pdf') else seg.fileName
                    failure_code = 'SF_UPLOAD_FAILED'
                    up = await sf.upload_content_version(seg_bytes, UploadOptions(
                        title=title,
                        file_name=seg.fileName,
                        first_publish_location_id=body.libraryId,
                    ))
                    seg_bytes = None
                    if body.targetFolderId:
                        failure_code = 'FOLDER_MOVE_FAILED'
                        warning_code = await sf.move_to_folder(up.content_document_id, body.targetFolderId)
                        if warning_code and warning_code not in warnings:
                            warnings.append(warning_code)
                    if body.linkToRecordId:
                        failure_code = 'RECORD_LINK_FAILED'
                        await sf.link_to_record(up.content_document_id, body.linkToRecordId)
                    outputs.append(SplitOutput(
                        fileName=seg.fileName,
                        contentDocumentId=up.content_document_id,
                        contentVersionId=up.content_version_id,
                        documentType=seg.documentType,
                        pages=seg.pages,
                    ))

                job_log.info(f'{len(outputs)} splits uploaded')
                result = {'outputs': [o.model_dump() for o in outputs]}
                if warnings:
                    result['warnings'] = []
                    for code in warnings:
                        result['warnings'].append({'code': code, 'detail': ServiceError(code).detail})
                return result
            finally:
                source_bytes = None
                seg_bytes = None

    except HTTPException:
        raise
    except PdfPageTooLargeError as exc:
        job_log.error('A PDF page exceeds the output size limit')
        raise ServiceError('PDF_PAGE_TOO_LARGE') from exc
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
        job_log.error('PDF split processing failed: code=%s', code)
        raise ServiceError(code) from exc

import asyncio
import logging
from typing import List, Optional

import httpx
import pikepdf
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from ..errors import ServiceError
from ..pdf_ops import get_page_count, split_by_pages
from ..sf_client import SalesforceContext, SalesforceFilesClient, UploadOptions, validate_salesforce_id

router = APIRouter()
log = logging.getLogger(__name__)


class SegmentInput(BaseModel):
    documentType: str
    sourceInstitution: Optional[str] = None
    namedParty: Optional[str] = None
    instanceLabel: Optional[str] = None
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

    failure_code = 'SOURCE_DOWNLOAD_FAILED'
    try:
        for record_id in (body.sourceContentVersionId, body.libraryId, body.targetFolderId, body.linkToRecordId):
            if record_id is not None:
                validate_salesforce_id(record_id)
        source_bytes = await sf.download_version_data(body.sourceContentVersionId)

        if len(source_bytes) > config.max_source_bytes:
            raise ServiceError('SOURCE_TOO_LARGE')

        async with request.app.state.pdf_semaphore:
            total_pages = await asyncio.to_thread(get_page_count, source_bytes)
        if total_pages < 1:
            raise ServiceError('PDF_NO_PAGES')

        for seg in body.segments:
            if not seg.pages:
                raise ServiceError('SEGMENT_PAGES_REQUIRED')
            invalid_pages = [p for p in seg.pages if p < 1 or p > total_pages]
            if invalid_pages:
                raise ServiceError('PAGE_RANGE_INVALID')

        failure_code = 'PDF_OUTPUT_FAILED'
        async with request.app.state.pdf_semaphore:
            sliced = await asyncio.to_thread(
                split_by_pages,
                source_bytes,
                [{'pages': s.pages} for s in body.segments],
            )

        outputs = []
        warnings = []
        for seg, seg_bytes in zip(body.segments, sliced):
            title = seg.fileName[:-4] if seg.fileName.lower().endswith('.pdf') else seg.fileName
            failure_code = 'SF_UPLOAD_FAILED'
            up = await sf.upload_content_version(seg_bytes, UploadOptions(
                title=title,
                file_name=seg.fileName,
                first_publish_location_id=body.libraryId,
            ))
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

    except HTTPException:
        raise
    except pikepdf.PasswordError as exc:
        job_log.exception('PDF password is required')
        raise ServiceError('PDF_PASSWORD_REQUIRED') from exc
    except pikepdf.PdfError as exc:
        job_log.exception('Source PDF could not be read')
        raise ServiceError('PDF_UNREADABLE') from exc
    except httpx.TimeoutException as exc:
        job_log.exception('Salesforce connection timed out')
        raise ServiceError('CONNECTION_TIMEOUT') from exc
    except httpx.RequestError as exc:
        job_log.exception('Salesforce connection failed')
        raise ServiceError(failure_code) from exc
    except Exception as exc:
        job_log.exception('PDF split processing failed')
        code = 'PDF_OUTPUT_FAILED' if failure_code == 'PDF_OUTPUT_FAILED' else 'UNEXPECTED_ERROR'
        raise ServiceError(code) from exc

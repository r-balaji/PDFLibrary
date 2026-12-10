import asyncio
import io
import json
import logging
import random
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from .errors import ServiceError


QUERY_TIMEOUT_SECONDS = 30.0
DOWNLOAD_TIMEOUT_SECONDS = 60.0
UPLOAD_TIMEOUT_SECONDS = 120.0
UPLOAD_LOCK_RETRY_DELAYS_SECONDS = (1.0, 2.0)
SALESFORCE_ID_PATTERN = re.compile(r'[A-Za-z0-9]{15}(?:[A-Za-z0-9]{3})?')
SALESFORCE_HOST_PATTERN = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+my\.salesforce\.com')
PRODUCTION_IDENTITY_URL = 'https://login.salesforce.com/services/oauth2/userinfo'
SANDBOX_IDENTITY_URL = 'https://test.salesforce.com/services/oauth2/userinfo'


def validate_salesforce_instance_url(instance_url: str) -> str:
    if not isinstance(instance_url, str) or any(ord(char) <= 32 or ord(char) == 127 for char in instance_url):
        raise ServiceError('SF_INSTANCE_URL_INVALID')
    try:
        parts = urlsplit(instance_url)
        if (parts.scheme != 'https' or not parts.hostname
                or SALESFORCE_HOST_PATTERN.fullmatch(parts.hostname) is None
                or parts.username is not None or parts.password is not None
                or parts.port not in (None, 443) or parts.path not in ('', '/')
                or parts.query or parts.fragment or '?' in instance_url or '#' in instance_url):
            raise ServiceError('SF_INSTANCE_URL_INVALID')
    except ValueError as exc:
        raise ServiceError('SF_INSTANCE_URL_INVALID') from exc
    return f'https://{parts.hostname}'


def validate_salesforce_id(record_id: str, error_code: str = 'INVALID_REQUEST') -> str:
    if not isinstance(record_id, str) or SALESFORCE_ID_PATTERN.fullmatch(record_id) is None:
        raise ServiceError(error_code)
    return record_id


def _is_upload_lock_error(response: httpx.Response) -> bool:
    if response.status_code != 400:
        return False
    try:
        errors = response.json()
    except ValueError:
        return False
    if not isinstance(errors, list) or not errors:
        return False
    for error in errors:
        if not isinstance(error, dict) or error.get('errorCode') != 'UNABLE_TO_LOCK_ROW':
            return False
    return True


@dataclass
class SalesforceContext:
    instance_url: str
    access_token: str
    api_version: str  # e.g. '60.0'


@dataclass
class UploadOptions:
    title: str
    file_name: str
    first_publish_location_id: str | None = None


@dataclass
class UploadResult:
    content_version_id: str
    content_document_id: str


class SalesforceFilesClient:
    """Download, upload, and place Salesforce Files through the REST API."""

    def __init__(self, ctx: SalesforceContext, log: logging.Logger | None = None):
        self.ctx = ctx
        self.log = log or logging.getLogger(__name__)
        self._instance_url = validate_salesforce_instance_url(ctx.instance_url)
        self._base_url = f'{self._instance_url}/services/data/v{ctx.api_version}'
        self._auth_header = {'Authorization': f'Bearer {ctx.access_token}'}

    async def verify_org_domain(self) -> None:
        # Authenticate only with fixed Salesforce endpoints before trusting the supplied domain.
        identity_url = PRODUCTION_IDENTITY_URL
        if self._instance_url.endswith(('.sandbox.my.salesforce.com', '.scratch.my.salesforce.com')):
            identity_url = SANDBOX_IDENTITY_URL
        async with httpx.AsyncClient() as client:
            response = await client.get(identity_url, headers=self._auth_header, timeout=QUERY_TIMEOUT_SECONDS, follow_redirects=False)
        self._check_response(response, 200, 'SF_ORG_VERIFICATION_FAILED')
        try:
            org_url = validate_salesforce_instance_url(response.json()['urls']['custom_domain'])
        except (ValueError, KeyError, TypeError, ServiceError) as exc:
            self.log.error('Salesforce org domain could not be verified')
            raise ServiceError('SF_ORG_VERIFICATION_FAILED') from exc
        if org_url != self._instance_url:
            self.log.error('Salesforce org domain does not match the requested domain')
            raise ServiceError('SF_ORG_DOMAIN_MISMATCH')

    async def download_version_data(self, content_version_id: str) -> bytes:
        validate_salesforce_id(content_version_id)
        url = f'{self._base_url}/sobjects/ContentVersion/{content_version_id}/VersionData'
        async with httpx.AsyncClient() as client:
            async with client.stream('GET', url, headers=self._auth_header, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
                if response.status_code in (403, 404):
                    raise ServiceError('SOURCE_NOT_FOUND')
                self._check_response(response, 200, 'SOURCE_DOWNLOAD_FAILED')

                # Keep the PDF buffer separate from HTTPX response cycles.
                with io.BytesIO() as buffer:
                    async for chunk in response.aiter_bytes():
                        buffer.write(chunk)
                    return buffer.getvalue()

    async def resolve_latest_version(self, content_document_id: str) -> str:
        validate_salesforce_id(content_document_id)
        soql = f"SELECT Id FROM ContentVersion WHERE ContentDocumentId='{content_document_id}' AND IsLatest=true LIMIT 1"
        records = await self._query_records(soql, 'SOURCE_NOT_FOUND')

        if not records:
            raise ServiceError('SOURCE_NOT_FOUND')

        return validate_salesforce_id(records[0]['Id'], 'SOURCE_NOT_FOUND')

    async def upload_content_version(self, data: bytes, opts: UploadOptions) -> UploadResult:
        if opts.first_publish_location_id is not None:
            validate_salesforce_id(opts.first_publish_location_id)
        metadata = {'Title': opts.title, 'PathOnClient': opts.file_name}
        if opts.first_publish_location_id:
            metadata['FirstPublishLocationId'] = opts.first_publish_location_id

        max_attempts = len(UPLOAD_LOCK_RETRY_DELAYS_SECONDS) + 1
        async with httpx.AsyncClient() as client:
            for attempt in range(max_attempts):
                # Each attempt needs the complete PDF, and must close its buffer before waiting.
                with io.BytesIO(data) as upload_buffer:
                    multipart_files = {
                        'entity_content': (None, json.dumps(metadata), 'application/json'),
                        'VersionData': (opts.file_name, upload_buffer, 'application/pdf'),
                    }
                    response = await client.post(
                        f'{self._base_url}/sobjects/ContentVersion',
                        headers=self._auth_header,
                        files=multipart_files,
                        timeout=UPLOAD_TIMEOUT_SECONDS,
                    )
                if not _is_upload_lock_error(response):
                    break
                self.log.warning('Salesforce upload locked: code=UNABLE_TO_LOCK_ROW attempt=%s/%s', attempt + 1, max_attempts)
                if attempt == max_attempts - 1:
                    break
                delay = UPLOAD_LOCK_RETRY_DELAYS_SECONDS[attempt] + random.uniform(0.0, 0.25)
                await asyncio.sleep(delay)

        self._check_response(response, 201, 'SF_UPLOAD_FAILED')

        try:
            content_version_id = validate_salesforce_id(response.json()['id'], 'SAVED_FILE_UNCONFIRMED')
        except (ValueError, KeyError, TypeError) as exc:
            self.log.error('Saved file response could not be read: code=SAVED_FILE_UNCONFIRMED')
            raise ServiceError('SAVED_FILE_UNCONFIRMED') from exc
        content_document_id = await self._get_content_document_id(content_version_id)
        return UploadResult(content_version_id=content_version_id, content_document_id=content_document_id)

    async def _get_content_document_id(self, content_version_id: str) -> str:
        validate_salesforce_id(content_version_id)
        soql = f"SELECT ContentDocumentId FROM ContentVersion WHERE Id='{content_version_id}'"
        records = await self._query_records(soql, 'SAVED_FILE_UNCONFIRMED')

        if not records or not records[0].get('ContentDocumentId'):
            raise ServiceError('SAVED_FILE_UNCONFIRMED')

        return validate_salesforce_id(records[0]['ContentDocumentId'], 'SAVED_FILE_UNCONFIRMED')

    async def move_to_folder(self, content_document_id: str, target_folder_id: str) -> str | None:
        validate_salesforce_id(content_document_id)
        validate_salesforce_id(target_folder_id)
        soql = f"SELECT Id, ParentContentFolderId FROM ContentFolderMember WHERE ChildRecordId='{content_document_id}' LIMIT 1"
        records = await self._query_records(soql, 'FOLDER_MOVE_FAILED')

        if not records:
            self.log.warning('No ContentFolderMember found; file stays at library root')
            return 'FOLDER_MOVE_FAILED'

        folder_member = records[0]
        if folder_member['ParentContentFolderId'] == target_folder_id:
            return

        folder_member_id = validate_salesforce_id(folder_member['Id'], 'FOLDER_MOVE_FAILED')
        async with httpx.AsyncClient() as client:
            response = await client.patch(
                f'{self._base_url}/sobjects/ContentFolderMember/{folder_member_id}',
                headers=self._auth_header,
                json={'ParentContentFolderId': target_folder_id},
                timeout=QUERY_TIMEOUT_SECONDS,
            )

        if not 200 <= response.status_code < 300:
            self.log.warning('ContentFolderMember move failed; file stays at library root', extra={'status': response.status_code})
            return 'FOLDER_MOVE_FAILED'

    async def link_to_record(self, content_document_id: str, linked_entity_id: str, share_type: str = 'V') -> None:
        validate_salesforce_id(content_document_id)
        validate_salesforce_id(linked_entity_id)
        link = {
            'ContentDocumentId': content_document_id,
            'LinkedEntityId': linked_entity_id,
            'ShareType': share_type,
            'Visibility': 'AllUsers',
        }

        async with httpx.AsyncClient() as client:
            response = await client.post(
                f'{self._base_url}/sobjects/ContentDocumentLink',
                headers=self._auth_header,
                json=link,
                timeout=QUERY_TIMEOUT_SECONDS,
            )

        if response.status_code == 201 or 'DUPLICATE_VALUE' in response.text:
            return

        self._check_response(response, 201, 'RECORD_LINK_FAILED')

    async def _query_records(self, soql: str, error_code: str) -> list[dict]:
        async with httpx.AsyncClient() as client:
            response = await client.get(
                f'{self._base_url}/query',
                headers=self._auth_header,
                params={'q': soql},
                timeout=QUERY_TIMEOUT_SECONDS,
            )

        self._check_response(response, 200, error_code)

        try:
            return response.json()['records']
        except (ValueError, KeyError, TypeError) as exc:
            self.log.error('Salesforce query response could not be read: code=%s', error_code)
            raise ServiceError(error_code) from exc

    def _check_response(self, response: httpx.Response, expected_status: int, error_code: str) -> None:
        if response.status_code == expected_status:
            return
        self.log.error('Salesforce request failed: status=%s code=%s', response.status_code, error_code)
        if response.status_code == 401:
            raise ServiceError('SF_AUTH_FAILED')
        raise ServiceError(error_code)

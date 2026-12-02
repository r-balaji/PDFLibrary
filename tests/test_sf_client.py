import asyncio
import json

import httpx
import pytest

import app.sf_client as sf_client_module
from app.errors import ERRORS, ServiceError
from app.sf_client import SalesforceContext, SalesforceFilesClient, UploadOptions, validate_salesforce_id


class FakeResponse:
    status_code = 201
    text = ''

    def json(self):
        return {'id': '068000000000001AAA'}


class FakeAsyncClient:
    last_post = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        return False

    async def post(self, url, **kwargs):
        FakeAsyncClient.last_post = (url, kwargs)
        return FakeResponse()


def test_upload_content_version_uses_httpx_multipart(monkeypatch):
    client = SalesforceFilesClient(SalesforceContext('https://example.my.salesforce.com', 'token', '60.0'))

    async def get_content_document_id(content_version_id):
        assert content_version_id == '068000000000001AAA'
        return '069000000000001AAA'

    monkeypatch.setattr(sf_client_module.httpx, 'AsyncClient', FakeAsyncClient)
    monkeypatch.setattr(client, '_get_content_document_id', get_content_document_id)

    result = asyncio.run(client.upload_content_version(
        b'%PDF-test-bytes',
        UploadOptions(title='Output', file_name='Output.pdf', first_publish_location_id='058000000000001AAA'),
    ))

    url, request = FakeAsyncClient.last_post
    metadata_part = request['files']['entity_content']
    pdf_part = request['files']['VersionData']

    assert url.endswith('/sobjects/ContentVersion')
    assert json.loads(metadata_part[1]) == {
        'Title': 'Output',
        'PathOnClient': 'Output.pdf',
        'FirstPublishLocationId': '058000000000001AAA',
    }
    assert pdf_part == ('Output.pdf', b'%PDF-test-bytes', 'application/pdf')
    assert request['headers'] == {'Authorization': 'Bearer token'}
    assert result.content_version_id == '068000000000001AAA'
    assert result.content_document_id == '069000000000001AAA'


@pytest.mark.parametrize('operation,status,body,code', [
    ('download', 401, 'PRIVATE_DIAGNOSTIC', 'SF_AUTH_FAILED'),
    ('download', 403, 'PRIVATE_DIAGNOSTIC', 'SOURCE_NOT_FOUND'),
    ('download', 404, 'PRIVATE_DIAGNOSTIC', 'SOURCE_NOT_FOUND'),
    ('download', 500, 'PRIVATE_DIAGNOSTIC', 'SOURCE_DOWNLOAD_FAILED'),
    ('upload', 401, 'PRIVATE_DIAGNOSTIC', 'SF_AUTH_FAILED'),
    ('upload', 400, 'PRIVATE_DIAGNOSTIC', 'SF_UPLOAD_FAILED'),
    ('upload', 201, 'PRIVATE_DIAGNOSTIC', 'SAVED_FILE_UNCONFIRMED'),
    ('upload', 201, '{}', 'SAVED_FILE_UNCONFIRMED'),
    ('confirm', 200, '{"records":[]}', 'SAVED_FILE_UNCONFIRMED'),
    ('confirm', 500, 'PRIVATE_DIAGNOSTIC', 'SAVED_FILE_UNCONFIRMED'),
    ('confirm', 200, 'PRIVATE_DIAGNOSTIC', 'SAVED_FILE_UNCONFIRMED'),
    ('link', 400, 'PRIVATE_DIAGNOSTIC', 'RECORD_LINK_FAILED'),
    ('link', 401, 'PRIVATE_DIAGNOSTIC', 'SF_AUTH_FAILED'),
])
def test_salesforce_failures_have_safe_messages(monkeypatch, operation, status, body, code):
    original_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(status, text=body))
    monkeypatch.setattr(sf_client_module.httpx, 'AsyncClient', lambda: original_client(transport=transport))
    client = SalesforceFilesClient(SalesforceContext('https://example.my.salesforce.com', 'synthetic-token', '60.0'))
    if operation == 'download':
        call = client.download_version_data('068000000000001AAA')
    elif operation == 'upload':
        call = client.upload_content_version(b'%PDF-test', UploadOptions('Output', 'Output.pdf'))
    elif operation == 'confirm':
        call = client._get_content_document_id('068000000000002AAA')
    else:
        call = client.link_to_record('069000000000002AAA', '001000000000001AAA')
    with pytest.raises(ServiceError) as caught:
        asyncio.run(call)
    assert caught.value.code == code
    assert caught.value.status_code == ERRORS[code][0]
    assert caught.value.detail == ERRORS[code][1]
    assert 'PRIVATE_DIAGNOSTIC' not in caught.value.detail


@pytest.mark.parametrize('has_members', [True, False])
def test_failed_folder_moves_return_warning(monkeypatch, has_members):
    def handler(request):
        if request.method == 'GET':
            members = [{'Id': '07I000000000001AAA', 'ParentContentFolderId': '07H000000000001AAA'}] if has_members else []
            return httpx.Response(200, json={'records': members})
        return httpx.Response(403, text='PRIVATE_DIAGNOSTIC')

    original_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(sf_client_module.httpx, 'AsyncClient', lambda: original_client(transport=transport))
    client = SalesforceFilesClient(SalesforceContext('https://example.my.salesforce.com', 'synthetic-token', '60.0'))
    assert asyncio.run(client.move_to_folder('069000000000002AAA', '07H000000000002AAA')) == 'FOLDER_MOVE_FAILED'


@pytest.mark.parametrize('record_id', ['069000000000001', '069000000000001AAA'])
def test_accepts_salesforce_id_shapes(record_id):
    assert validate_salesforce_id(record_id) == record_id


@pytest.mark.parametrize('record_id', [
    '', None, 123456789012345, '069000000000001A', '069000000000001AAAA',
    "069000000000001' OR Id != null", '069000000000001\\', '../query',
    '069000000000001\n', '069000000000001\r', '069000000000001 ',
    '06900000000000/', '06900000000000%', '\u0661' * 15,
])
def test_rejects_invalid_salesforce_id_shapes(record_id):
    with pytest.raises(ServiceError) as caught:
        validate_salesforce_id(record_id)
    assert caught.value.code == 'INVALID_REQUEST'
    assert caught.value.detail == ERRORS['INVALID_REQUEST'][1]


@pytest.mark.parametrize('operation', ['download', 'resolve', 'confirm', 'upload', 'move_source', 'move_target', 'link_source', 'link_target'])
def test_invalid_ids_are_rejected_before_http(monkeypatch, operation):
    def unexpected_http():
        pytest.fail('Invalid IDs must be rejected before creating an HTTP client')

    monkeypatch.setattr(sf_client_module.httpx, 'AsyncClient', unexpected_http)
    client = SalesforceFilesClient(SalesforceContext('https://example.my.salesforce.com', 'synthetic-token', '60.0'))
    invalid_id = "069000000000001' OR Id != null"
    if operation == 'download':
        call = client.download_version_data(invalid_id)
    elif operation == 'resolve':
        call = client.resolve_latest_version(invalid_id)
    elif operation == 'confirm':
        call = client._get_content_document_id(invalid_id)
    elif operation == 'upload':
        call = client.upload_content_version(b'%PDF-test', UploadOptions('Output', 'Output.pdf', invalid_id))
    elif operation == 'move_source':
        call = client.move_to_folder(invalid_id, '07H000000000001AAA')
    elif operation == 'move_target':
        call = client.move_to_folder('069000000000001AAA', invalid_id)
    elif operation == 'link_source':
        call = client.link_to_record(invalid_id, '001000000000001AAA')
    else:
        call = client.link_to_record('069000000000001AAA', invalid_id)
    with pytest.raises(ServiceError) as caught:
        asyncio.run(call)
    assert caught.value.code == 'INVALID_REQUEST'


@pytest.mark.parametrize('operation,code', [
    ('upload', 'SAVED_FILE_UNCONFIRMED'), ('confirm', 'SAVED_FILE_UNCONFIRMED'),
    ('resolve', 'SOURCE_NOT_FOUND'), ('move', 'FOLDER_MOVE_FAILED'),
])
def test_invalid_salesforce_response_ids_are_not_reused(monkeypatch, operation, code):
    calls = []
    invalid_id = "069000000000001' OR Id != null"

    def handler(request):
        calls.append(request.method)
        if operation == 'upload':
            return httpx.Response(201, json={'id': invalid_id})
        record = {'Id': invalid_id, 'ContentDocumentId': invalid_id, 'ParentContentFolderId': '07H000000000001AAA'}
        return httpx.Response(200, json={'records': [record]})

    original_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(sf_client_module.httpx, 'AsyncClient', lambda: original_client(transport=transport))
    client = SalesforceFilesClient(SalesforceContext('https://example.my.salesforce.com', 'synthetic-token', '60.0'))
    if operation == 'upload':
        call = client.upload_content_version(b'%PDF-test', UploadOptions('Output', 'Output.pdf'))
    elif operation == 'confirm':
        call = client._get_content_document_id('068000000000001AAA')
    elif operation == 'resolve':
        call = client.resolve_latest_version('069000000000001AAA')
    else:
        call = client.move_to_folder('069000000000001AAA', '07H000000000002AAA')
    with pytest.raises(ServiceError) as caught:
        asyncio.run(call)
    assert caught.value.code == code
    assert len(calls) == 1

import asyncio
import io
import logging
import os
import threading

import httpx
import pikepdf
import pytest
from fastapi.testclient import TestClient

os.environ.setdefault('PDF_SERVICE_API_KEY', 'dev-secret')

from app.main import app, config, lifespan  # noqa: E402
from app.errors import ERRORS, ServiceError  # noqa: E402
from app.sf_client import UploadResult  # noqa: E402
import app.routes.chunks as chunks_module  # noqa: E402
import app.routes.splits as splits_module  # noqa: E402


AUTH_HEADERS = {'Authorization': 'Bearer dev-secret'}


@pytest.fixture(autouse=True)
def stub_org_verification(monkeypatch):
    original = chunks_module.SalesforceFilesClient.verify_org_domain

    async def verified(self):
        pass

    monkeypatch.setattr(chunks_module.SalesforceFilesClient, 'verify_org_domain', verified)
    return original


@pytest.mark.parametrize('route,module', [
    ('/v1/chunks', chunks_module),
    ('/v1/splits', splits_module),
])
def test_processing_errors_return_generic_message(monkeypatch, caplog, route, module):
    async def fail_download(self, version_id):
        raise RuntimeError('PRIVATE_DIAGNOSTIC /internal/pdf.py')

    monkeypatch.setattr(module.SalesforceFilesClient, 'download_version_data', fail_download)
    payload = {'jobId': 'error-test', 'sourceContentVersionId': '068000000000001AAA',
               'sfInstanceUrl': 'https://example.my.salesforce.com', 'sfAccessToken': 'synthetic-token'}
    if route == '/v1/splits':
        payload['segments'] = [{'documentType': 'OTHER', 'pages': [1], 'fileName': 'synthetic.pdf'}]
    with TestClient(app) as client:
        response = client.post(route, headers=AUTH_HEADERS, json=payload)

    assert response.status_code == 500
    assert response.json() == {'code': 'UNEXPECTED_ERROR', 'detail': ERRORS['UNEXPECTED_ERROR'][1]}
    assert 'PRIVATE_DIAGNOSTIC' not in caplog.text
    assert 'processing failed' in caplog.text


@pytest.mark.parametrize('route,module', [('/v1/chunks', chunks_module), ('/v1/splits', splits_module)])
@pytest.mark.parametrize('error_type,status', [(httpx.LocalProtocolError, 502), (httpx.ReadTimeout, 504), (RuntimeError, 500)])
def test_processing_errors_do_not_log_tokens_or_exception_causes(monkeypatch, caplog, route, module, error_type, status):
    token = 'SYNTHETIC_SESSION_LOG_REGRESSION'

    async def fail_download(self, version_id):
        try:
            raise ValueError(f'Illegal header value: Bearer {self.ctx.access_token!r}')
        except ValueError as cause:
            raise error_type('Synthetic processing failure') from cause

    monkeypatch.setattr(module.SalesforceFilesClient, 'download_version_data', fail_download)
    payload = error_payload(route)
    payload['sfAccessToken'] = token + '\n'
    with TestClient(app) as client:
        response = client.post(route, headers=AUTH_HEADERS, json=payload)

    assert response.status_code == status
    assert token not in response.text
    assert token not in caplog.text
    assert 'Synthetic processing failure' not in caplog.text
    records = [record for record in caplog.records if record.name.startswith('app.routes.')]
    assert records
    assert all(record.exc_info is None for record in records)


def test_http_client_debug_traces_stay_disabled(caplog):
    caplog.set_level(logging.DEBUG)
    token = 'SYNTHETIC_HTTP_DEBUG_TOKEN'
    for name in ('httpx', 'httpcore.connection', 'httpcore.http11', 'httpcore.http2'):
        logging.getLogger(name).debug('Authorization: Bearer %s', token)
    logging.getLogger('app.routes.chunks').debug('Synthetic application diagnostic')
    assert token not in caplog.text
    assert 'Synthetic application diagnostic' in caplog.text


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


class FakeChunksSalesforceClient:
    uploads = []

    def __init__(self, ctx, log):
        self.ctx = ctx
        self.log = log

    async def verify_org_domain(self):
        pass

    async def download_version_data(self, content_version_id):
        assert content_version_id == '068000000000001AAA'
        return make_pdf(14)

    async def upload_content_version(self, data, opts):
        self.__class__.uploads.append((data, opts))
        index = len(self.__class__.uploads)
        return UploadResult(
            content_version_id=f'chunk-cv-{index}',
            content_document_id=f'chunk-cd-{index}',
        )


class FakeSplitsSalesforceClient:
    uploads = []
    moves = []
    links = []

    def __init__(self, ctx, log):
        self.ctx = ctx
        self.log = log

    async def verify_org_domain(self):
        pass

    async def download_version_data(self, content_version_id):
        assert content_version_id == '068000000000001AAA'
        return make_pdf(5)

    async def upload_content_version(self, data, opts):
        self.__class__.uploads.append((data, opts))
        index = len(self.__class__.uploads)
        return UploadResult(
            content_version_id=f'split-cv-{index}',
            content_document_id=f'split-cd-{index}',
        )

    async def move_to_folder(self, content_document_id, target_folder_id):
        self.__class__.moves.append((content_document_id, target_folder_id))

    async def link_to_record(self, content_document_id, linked_entity_id):
        self.__class__.links.append((content_document_id, linked_entity_id))


def test_healthz_is_public(monkeypatch):
    monkeypatch.setenv('RENDER_GIT_COMMIT', '0123456789abcdef')
    with TestClient(app) as client:
        response = client.get('/healthz')

    assert response.status_code == 200
    assert response.json()['ok'] is True
    assert response.json()['revision'] == '0123456789ab'
    assert response.json()['workerConcurrency'] == max(1, config.worker_concurrency)


def test_auth_required_for_work_routes():
    with TestClient(app) as client:
        response = client.post('/v1/chunks', json={})

    assert response.status_code == 401
    assert response.json() == {'code': 'UNAUTHORIZED', 'detail': 'You are not authorized to use this service.'}


def test_chunks_route_uploads_overlapping_chunks(monkeypatch):
    FakeChunksSalesforceClient.uploads = []
    monkeypatch.setattr(chunks_module, 'SalesforceFilesClient', FakeChunksSalesforceClient)

    with TestClient(app) as client:
        response = client.post('/v1/chunks', headers=AUTH_HEADERS, json={
            'jobId': 'job-1',
            'sourceContentVersionId': '068000000000001AAA',
            'sfInstanceUrl': 'https://example.my.salesforce.com',
            'sfAccessToken': 'token',
            'libraryId': '058000000000001AAA',
        })

    assert response.status_code == 200
    assert response.json() == {
        'totalPages': 14,
        'chunks': [
            {
                'chunkIndex': 0,
                'contentDocumentId': 'chunk-cd-1',
                'contentVersionId': 'chunk-cv-1',
                'pageOffset': 1,
                'pageCount': 8,
            },
            {
                'chunkIndex': 1,
                'contentDocumentId': 'chunk-cd-2',
                'contentVersionId': 'chunk-cv-2',
                'pageOffset': 7,
                'pageCount': 8,
            },
        ],
    }
    assert [upload[1].file_name for upload in FakeChunksSalesforceClient.uploads] == [
        'bundle_chunk_0.pdf',
        'bundle_chunk_1.pdf',
    ]
    assert all(upload[1].first_publish_location_id == '058000000000001AAA' for upload in FakeChunksSalesforceClient.uploads)


def test_chunks_route_preserves_explicit_zero_overlap(monkeypatch):
    FakeChunksSalesforceClient.uploads = []
    monkeypatch.setattr(chunks_module, 'SalesforceFilesClient', FakeChunksSalesforceClient)

    with TestClient(app) as client:
        response = client.post('/v1/chunks', headers=AUTH_HEADERS, json={
            'jobId': 'job-1',
            'sourceContentVersionId': '068000000000001AAA',
            'sfInstanceUrl': 'https://example.my.salesforce.com',
            'sfAccessToken': 'token',
            'chunkSize': 8,
            'overlap': 0,
        })

    assert response.status_code == 200
    chunks = response.json()['chunks']
    assert [(chunk['pageOffset'], chunk['pageCount']) for chunk in chunks] == [(1, 8), (9, 6)]


def test_chunks_route_uses_max_chunk_bytes_when_present(monkeypatch):
    FakeChunksSalesforceClient.uploads = []
    monkeypatch.setattr(chunks_module, 'SalesforceFilesClient', FakeChunksSalesforceClient)

    with TestClient(app) as client:
        response = client.post('/v1/chunks', headers=AUTH_HEADERS, json={
            'jobId': 'job-1',
            'sourceContentVersionId': '068000000000001AAA',
            'sfInstanceUrl': 'https://example.my.salesforce.com',
            'sfAccessToken': 'token',
            'chunkSize': 8,
            'maxChunkBytes': 10 * 1024 * 1024,
            'overlap': 0,
        })

    assert response.status_code == 200
    chunks = response.json()['chunks']
    assert [(chunk['pageOffset'], chunk['pageCount']) for chunk in chunks] == [(1, 14)]
    assert len(FakeChunksSalesforceClient.uploads) == 1


def test_splits_route_uploads_moves_and_links_outputs(monkeypatch):
    assert set(splits_module.SegmentInput.model_fields) == {'documentType', 'pages', 'fileName'}
    FakeSplitsSalesforceClient.uploads = []
    FakeSplitsSalesforceClient.moves = []
    FakeSplitsSalesforceClient.links = []
    monkeypatch.setattr(splits_module, 'SalesforceFilesClient', FakeSplitsSalesforceClient)

    with TestClient(app) as client:
        response = client.post('/v1/splits', headers=AUTH_HEADERS, json={
            'jobId': 'job-2',
            'sourceContentVersionId': '068000000000001AAA',
            'sfInstanceUrl': 'https://example.my.salesforce.com',
            'sfAccessToken': 'token',
            'libraryId': '058000000000001AAA',
            'targetFolderId': '07H000000000001AAA',
            'linkToRecordId': '001000000000001AAA',
            'segments': [
                {
                    'documentType': 'BANK_STATEMENT',
                    'pages': [1, 3],
                    'fileName': 'BankStatement_Chase.pdf',
                },
                {
                    'documentType': 'DRIVERS_LICENSE',
                    'pages': [2],
                    'fileName': 'DriversLicense.PDF',
                },
            ],
        })

    assert response.status_code == 200
    assert response.json()['outputs'] == [
        {
            'fileName': 'BankStatement_Chase.pdf',
            'contentDocumentId': 'split-cd-1',
            'contentVersionId': 'split-cv-1',
            'documentType': 'BANK_STATEMENT',
            'pages': [1, 3],
        },
        {
            'fileName': 'DriversLicense.PDF',
            'contentDocumentId': 'split-cd-2',
            'contentVersionId': 'split-cv-2',
            'documentType': 'DRIVERS_LICENSE',
            'pages': [2],
        },
    ]
    assert [upload[1].title for upload in FakeSplitsSalesforceClient.uploads] == [
        'BankStatement_Chase',
        'DriversLicense',
    ]
    assert FakeSplitsSalesforceClient.moves == [('split-cd-1', '07H000000000001AAA'), ('split-cd-2', '07H000000000001AAA')]
    assert FakeSplitsSalesforceClient.links == [('split-cd-1', '001000000000001AAA'), ('split-cd-2', '001000000000001AAA')]


def test_splits_route_rejects_pages_outside_source(monkeypatch):
    monkeypatch.setattr(splits_module, 'SalesforceFilesClient', FakeSplitsSalesforceClient)

    with TestClient(app) as client:
        response = client.post('/v1/splits', headers=AUTH_HEADERS, json={
            'jobId': 'job-2',
            'sourceContentVersionId': '068000000000001AAA',
            'sfInstanceUrl': 'https://example.my.salesforce.com',
            'sfAccessToken': 'token',
            'segments': [
                {
                    'documentType': 'BANK_STATEMENT',
                    'pages': [1, 6],
                    'fileName': 'BankStatement_Chase.pdf',
                },
            ],
        })

    assert response.status_code == 422
    assert response.json() == {'code': 'PAGE_RANGE_INVALID', 'detail': ERRORS['PAGE_RANGE_INVALID'][1]}


@pytest.mark.parametrize('file_name', ['BankStatement_Chase.pdf', 'BankStatement_Chase.PDF', 'BankStatement_Chase'])
def test_splits_route_numbers_size_limited_parts(monkeypatch, file_name):
    FakeSplitsSalesforceClient.uploads = []
    FakeSplitsSalesforceClient.moves = []
    FakeSplitsSalesforceClient.links = []
    monkeypatch.setattr(splits_module, 'SalesforceFilesClient', FakeSplitsSalesforceClient)
    source = make_pdf(5)
    target = len(splits_module.extract_pages(source, [5, 1]))
    payload = error_payload('/v1/splits')
    payload.update({'maxOutputBytes': target, 'targetFolderId': '07H000000000001AAA', 'linkToRecordId': '001000000000001AAA'})
    payload['segments'] = [{'documentType': 'BANK_STATEMENT', 'pages': [5, 1, 4, 2], 'fileName': file_name}]

    with TestClient(app) as client:
        response = client.post('/v1/splits', headers=AUTH_HEADERS, json=payload)

    assert response.status_code == 200
    outputs = response.json()['outputs']
    assert [output['fileName'] for output in outputs] == ['BankStatement_Chase_1.pdf', 'BankStatement_Chase_2.pdf']
    assert [output['pages'] for output in outputs] == [[5, 1], [4, 2]]
    assert all(output['documentType'] == 'BANK_STATEMENT' for output in outputs)
    assert all(len(data) <= target for data, _ in FakeSplitsSalesforceClient.uploads)
    assert [opts.title for _, opts in FakeSplitsSalesforceClient.uploads] == ['BankStatement_Chase_1', 'BankStatement_Chase_2']
    assert len(FakeSplitsSalesforceClient.moves) == len(FakeSplitsSalesforceClient.links) == 2


@pytest.mark.parametrize('include_small_segment', [False, True])
def test_splits_route_rejects_an_oversized_page_before_any_upload(monkeypatch, include_small_segment):
    FakeSplitsSalesforceClient.uploads = []
    monkeypatch.setattr(splits_module, 'SalesforceFilesClient', FakeSplitsSalesforceClient)
    with pikepdf.open(io.BytesIO(make_pdf(2))) as pdf, io.BytesIO() as buffer:
        pdf.pages[1].Contents = pdf.make_stream(b'0 0 m 10 10 l S\n' * 100)
        pdf.save(buffer)
        source = buffer.getvalue()

    async def download(self, version_id):
        return source

    monkeypatch.setattr(FakeSplitsSalesforceClient, 'download_version_data', download)
    payload = error_payload('/v1/splits')
    payload['maxOutputBytes'] = len(splits_module.extract_pages(source, [1]))
    payload['segments'] = [{'documentType': 'OTHER', 'pages': [2], 'fileName': 'TooLarge.pdf'}]
    if include_small_segment:
        payload['segments'].insert(0, {'documentType': 'OTHER', 'pages': [1], 'fileName': 'Small.pdf'})
    with TestClient(app) as client:
        response = client.post('/v1/splits', headers=AUTH_HEADERS, json=payload)
    assert response.status_code == 422
    assert response.json() == {'code': 'PDF_PAGE_TOO_LARGE', 'detail': ERRORS['PDF_PAGE_TOO_LARGE'][1]}
    assert FakeSplitsSalesforceClient.uploads == []


def test_splits_route_checks_actual_generated_size_before_upload(monkeypatch):
    FakeSplitsSalesforceClient.uploads = []
    monkeypatch.setattr(splits_module, 'SalesforceFilesClient', FakeSplitsSalesforceClient)
    source = make_pdf(5)
    payload = error_payload('/v1/splits')
    payload['maxOutputBytes'] = len(splits_module.extract_pages(source, [1]))
    monkeypatch.setattr(splits_module, 'extract_pages', lambda *args: source)
    with TestClient(app) as client:
        response = client.post('/v1/splits', headers=AUTH_HEADERS, json=payload)
    assert response.status_code == 422
    assert response.json() == {'code': 'PDF_OUTPUT_TOO_LARGE', 'detail': ERRORS['PDF_OUTPUT_TOO_LARGE'][1]}
    assert FakeSplitsSalesforceClient.uploads == []


@pytest.mark.parametrize('limit', [0, -1])
def test_splits_route_rejects_invalid_output_size(limit):
    payload = error_payload('/v1/splits')
    payload['maxOutputBytes'] = limit
    with TestClient(app) as client:
        response = client.post('/v1/splits', headers=AUTH_HEADERS, json=payload)
    assert response.status_code == 422
    assert response.json()['code'] == 'INVALID_REQUEST'


def error_payload(route):
    payload = {'jobId': 'error-test', 'sourceContentVersionId': '068000000000001AAA',
               'sfInstanceUrl': 'https://example.my.salesforce.com', 'sfAccessToken': 'synthetic-token'}
    if route == '/v1/splits':
        payload['segments'] = [{'documentType': 'OTHER', 'pages': [1], 'fileName': 'synthetic.pdf'}]
    return payload


@pytest.mark.parametrize('route,module', [('/v1/chunks', chunks_module), ('/v1/splits', splits_module)])
@pytest.mark.parametrize('scenario,status', [('matching', 200), ('mismatched', 403), ('redirect', 502), ('unauthorized', 502), ('unavailable', 502)])
def test_routes_verify_the_org_before_any_file_api(monkeypatch, caplog, stub_org_verification, route, module, scenario, status):
    calls = []
    payload = error_payload(route)
    if scenario == 'mismatched':
        payload['sfInstanceUrl'] = 'https://different-org.my.salesforce.com'

    def handler(request):
        calls.append(request)
        assert request.headers['Authorization'] == 'Bearer synthetic-token'
        if request.url.path == '/services/oauth2/userinfo':
            assert request.url.host == 'login.salesforce.com'
            if scenario == 'redirect':
                return httpx.Response(302, headers={'Location': 'https://attacker.example/collect'})
            if scenario == 'unauthorized':
                return httpx.Response(401)
            if scenario == 'unavailable':
                raise httpx.ConnectError('PRIVATE_DIAGNOSTIC')
            return httpx.Response(200, json={'urls': {'custom_domain': 'https://example.my.salesforce.com'}})
        assert scenario == 'matching', 'File APIs must not run before successful org verification'
        assert request.url.host == 'example.my.salesforce.com'
        if request.url.path.endswith('/VersionData'):
            return httpx.Response(200, content=make_pdf(1))
        if request.method == 'POST':
            return httpx.Response(201, json={'id': '068000000000002AAA'})
        return httpx.Response(200, json={'records': [{'ContentDocumentId': '069000000000002AAA'}]})

    monkeypatch.setattr(module.SalesforceFilesClient, 'verify_org_domain', stub_org_verification)
    original_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(httpx, 'AsyncClient', lambda: original_client(transport=transport))
    with TestClient(app) as client:
        response = client.post(route, headers=AUTH_HEADERS, json=payload)
    assert response.status_code == status
    assert calls[0].url.host == 'login.salesforce.com'
    if scenario == 'matching':
        assert len(calls) == 4
    else:
        assert len(calls) == 1
        expected = {'mismatched': 'SF_ORG_DOMAIN_MISMATCH', 'redirect': 'SF_ORG_VERIFICATION_FAILED', 'unauthorized': 'SF_AUTH_FAILED', 'unavailable': 'SF_ORG_VERIFICATION_FAILED'}
        assert response.json()['code'] == expected[scenario]
    assert 'synthetic-token' not in caplog.text
    assert 'PRIVATE_DIAGNOSTIC' not in caplog.text


@pytest.mark.parametrize('route', ['/v1/chunks', '/v1/splits'])
@pytest.mark.parametrize('url', ['http://example.my.salesforce.com', 'https://attacker.example', 'https://example.my.salesforce.com@127.0.0.1'])
def test_routes_reject_unsafe_instance_urls_before_http(monkeypatch, route, url):
    def unexpected_http():
        pytest.fail('Unsafe instance URLs must be rejected before any HTTP client is created')

    monkeypatch.setattr(httpx, 'AsyncClient', unexpected_http)
    payload = error_payload(route)
    payload['sfInstanceUrl'] = url
    with TestClient(app) as client:
        response = client.post(route, headers=AUTH_HEADERS, json=payload)
    assert response.status_code == 422
    assert response.json()['code'] == 'SF_INSTANCE_URL_INVALID'


@pytest.mark.parametrize('route,module', [('/v1/chunks', chunks_module), ('/v1/splits', splits_module)])
@pytest.mark.parametrize('scenario,code', [
    ('damaged', 'PDF_UNREADABLE'),
    ('password', 'PDF_PASSWORD_REQUIRED'),
    ('no_pages', 'PDF_NO_PAGES'),
    ('too_large', 'SOURCE_TOO_LARGE'),
    ('timeout', 'CONNECTION_TIMEOUT'),
    ('connection', 'SOURCE_DOWNLOAD_FAILED'),
    ('output', 'PDF_OUTPUT_FAILED'),
    ('upload', 'SF_UPLOAD_FAILED'),
])
def test_processing_failure_messages(monkeypatch, caplog, route, module, scenario, code):
    async def download(self, version_id):
        if scenario == 'damaged':
            return b'PRIVATE_DIAGNOSTIC not a PDF'
        if scenario == 'timeout':
            raise httpx.ReadTimeout('PRIVATE_DIAGNOSTIC')
        if scenario == 'connection':
            raise httpx.ConnectError('PRIVATE_DIAGNOSTIC')
        if scenario == 'no_pages':
            return make_pdf(0)
        if scenario == 'password':
            with pikepdf.open(io.BytesIO(make_pdf(1))) as pdf:
                output = io.BytesIO()
                pdf.save(output, encryption=pikepdf.Encryption(owner='test-owner', user='test-password'))
                return output.getvalue()
        return make_pdf(2)

    def fail_output(*args):
        raise ValueError('PRIVATE_DIAGNOSTIC')

    async def fail_upload(self, data, opts):
        raise httpx.ConnectError('PRIVATE_DIAGNOSTIC')

    monkeypatch.setattr(module.SalesforceFilesClient, 'download_version_data', download)
    if scenario == 'output':
        monkeypatch.setattr(module, 'extract_pages', fail_output)
    if scenario == 'upload':
        monkeypatch.setattr(module.SalesforceFilesClient, 'upload_content_version', fail_upload)
    with TestClient(app) as client:
        if scenario == 'too_large':
            monkeypatch.setattr(app.state.config, 'max_source_bytes', 1)
        response = client.post(route, headers=AUTH_HEADERS, json=error_payload(route))

    assert response.status_code == ERRORS[code][0]
    assert response.json() == {'code': code, 'detail': ERRORS[code][1]}
    assert 'PRIVATE_DIAGNOSTIC' not in response.text
    assert 'PRIVATE_DIAGNOSTIC' not in caplog.text
    assert app.state.pdf_semaphore._value == config.worker_concurrency


@pytest.mark.parametrize('route', ['/v1/chunks', '/v1/splits'])
def test_request_validation_hides_input_values(route):
    payload = error_payload(route)
    payload['sfAccessToken'] = {'private': 'PRIVATE_DIAGNOSTIC'}
    with TestClient(app) as client:
        response = client.post(route, headers=AUTH_HEADERS, json=payload)
    assert response.status_code == 422
    assert response.json() == {'code': 'INVALID_REQUEST', 'detail': ERRORS['INVALID_REQUEST'][1]}


@pytest.mark.parametrize('route,field,module', [
    ('/v1/chunks', 'sourceContentVersionId', chunks_module),
    ('/v1/chunks', 'libraryId', chunks_module),
    ('/v1/splits', 'sourceContentVersionId', splits_module),
    ('/v1/splits', 'libraryId', splits_module),
    ('/v1/splits', 'targetFolderId', splits_module),
    ('/v1/splits', 'linkToRecordId', splits_module),
])
def test_invalid_request_ids_are_rejected_before_download(monkeypatch, route, field, module):
    async def unexpected_download(self, version_id):
        pytest.fail('Invalid request IDs must be rejected before downloading a file')

    monkeypatch.setattr(module.SalesforceFilesClient, 'download_version_data', unexpected_download)
    payload = error_payload(route)
    payload[field] = "069000000000001' OR Id != null"
    with TestClient(app) as client:
        response = client.post(route, headers=AUTH_HEADERS, json=payload)
    assert response.status_code == 422
    assert response.json() == {'code': 'INVALID_REQUEST', 'detail': ERRORS['INVALID_REQUEST'][1]}


@pytest.mark.parametrize('field,value', [('maxChunkBytes', 0), ('chunkSize', 0), ('overlap', -1)])
def test_invalid_chunk_settings_have_safe_message(field, value):
    payload = error_payload('/v1/chunks')
    payload[field] = value
    with TestClient(app) as client:
        response = client.post('/v1/chunks', headers=AUTH_HEADERS, json=payload)
    assert response.status_code == 422
    assert response.json() == {'code': 'INVALID_REQUEST', 'detail': ERRORS['INVALID_REQUEST'][1]}


@pytest.mark.parametrize('segments,code', [
    ([], 'SPLIT_SEGMENTS_REQUIRED'),
    ([{'documentType': 'OTHER', 'pages': [], 'fileName': 'synthetic.pdf'}], 'SEGMENT_PAGES_REQUIRED'),
])
def test_split_instructions_have_safe_messages(monkeypatch, segments, code):
    monkeypatch.setattr(splits_module, 'SalesforceFilesClient', FakeSplitsSalesforceClient)
    payload = error_payload('/v1/splits')
    payload['segments'] = segments
    with TestClient(app) as client:
        response = client.post('/v1/splits', headers=AUTH_HEADERS, json=payload)
    assert response.status_code == ERRORS[code][0]
    assert response.json() == {'code': code, 'detail': ERRORS[code][1]}


def test_saved_files_include_folder_warning(monkeypatch):
    async def failed_move(self, content_document_id, target_folder_id):
        return 'FOLDER_MOVE_FAILED'

    monkeypatch.setattr(splits_module, 'SalesforceFilesClient', FakeSplitsSalesforceClient)
    monkeypatch.setattr(FakeSplitsSalesforceClient, 'move_to_folder', failed_move)
    payload = error_payload('/v1/splits')
    payload['targetFolderId'] = '07H000000000001AAA'
    with TestClient(app) as client:
        response = client.post('/v1/splits', headers=AUTH_HEADERS, json=payload)
    assert response.status_code == 200
    assert len(response.json()['outputs']) == 1
    assert response.json()['warnings'] == [{'code': 'FOLDER_MOVE_FAILED', 'detail': ERRORS['FOLDER_MOVE_FAILED'][1]}]


def test_saved_file_link_failure_has_safe_message(monkeypatch):
    async def failed_link(self, content_document_id, linked_entity_id):
        raise ServiceError('RECORD_LINK_FAILED')

    monkeypatch.setattr(splits_module, 'SalesforceFilesClient', FakeSplitsSalesforceClient)
    monkeypatch.setattr(FakeSplitsSalesforceClient, 'link_to_record', failed_link)
    payload = error_payload('/v1/splits')
    payload['linkToRecordId'] = '001000000000001AAA'
    with TestClient(app) as client:
        response = client.post('/v1/splits', headers=AUTH_HEADERS, json=payload)
    assert response.status_code == 502
    assert response.json() == {'code': 'RECORD_LINK_FAILED', 'detail': ERRORS['RECORD_LINK_FAILED'][1]}


@pytest.mark.parametrize('route,module', [('/v1/chunks', chunks_module), ('/v1/splits', splits_module)])
@pytest.mark.parametrize('job_limit', [2, 5])
def test_job_slot_covers_download_through_upload(monkeypatch, route, module, job_limit):
    source = make_pdf(2)
    monkeypatch.setattr(config, 'worker_concurrency', job_limit)

    async def scenario():
        downloads = 0
        admitted_jobs_downloaded = asyncio.Event()
        release_uploads = asyncio.Event()

        class SlowUploadClient:
            def __init__(self, ctx, log):
                pass

            async def verify_org_domain(self):
                pass

            async def download_version_data(self, version_id):
                nonlocal downloads
                downloads += 1
                if downloads == job_limit:
                    admitted_jobs_downloaded.set()
                return source

            async def upload_content_version(self, data, opts):
                await release_uploads.wait()
                return UploadResult('068000000000002AAA', '069000000000002AAA')

        monkeypatch.setattr(module, 'SalesforceFilesClient', SlowUploadClient)
        payload = error_payload(route)
        payload.update({'chunkSize': 1, 'overlap': 0})
        if route == '/v1/splits':
            payload['segments'] *= 2
        async with lifespan(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                tasks = [asyncio.create_task(client.post(route, headers=AUTH_HEADERS, json=payload)) for _ in range(job_limit + 3)]
                try:
                    await asyncio.wait_for(admitted_jobs_downloaded.wait(), timeout=2)
                    await asyncio.sleep(0.02)
                    assert downloads == job_limit
                finally:
                    release_uploads.set()
                    responses = await asyncio.gather(*tasks)
                assert all(response.status_code == 200 for response in responses)
                assert downloads == job_limit + 3

    asyncio.run(scenario())


@pytest.mark.parametrize('route,module', [('/v1/chunks', chunks_module), ('/v1/splits', splits_module)])
def test_pdf_work_is_threaded_and_outputs_are_uploaded_one_at_a_time(monkeypatch, route, module):
    source = make_pdf(2)
    events = []
    loop_thread = []
    original_extract = module.extract_pages
    target = len(original_extract(source, [1]))

    def extract(data, pages):
        assert threading.get_ident() != loop_thread[0]
        events.append('extract')
        return original_extract(data, pages)

    class OrderedClient:
        def __init__(self, ctx, log):
            pass

        async def verify_org_domain(self):
            pass

        async def download_version_data(self, version_id):
            loop_thread.append(threading.get_ident())
            return source

        async def upload_content_version(self, data, opts):
            events.append('upload')
            return UploadResult('068000000000002AAA', '069000000000002AAA')

    monkeypatch.setattr(module, 'SalesforceFilesClient', OrderedClient)
    monkeypatch.setattr(module, 'extract_pages', extract)
    compute_name = 'compute_chunks_by_size' if route == '/v1/chunks' else 'compute_split_page_groups'
    original_compute = getattr(module, compute_name)

    def compute(*args):
        assert threading.get_ident() != loop_thread[0]
        return original_compute(*args)

    monkeypatch.setattr(module, compute_name, compute)
    payload = error_payload(route)
    payload.update({'maxChunkBytes': target, 'overlap': 0})
    if route == '/v1/splits':
        payload['segments'] *= 2
    with TestClient(app) as client:
        response = client.post(route, headers=AUTH_HEADERS, json=payload)
    assert response.status_code == 200
    assert events == ['extract', 'upload', 'extract', 'upload']

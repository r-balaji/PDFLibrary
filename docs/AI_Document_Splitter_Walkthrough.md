# AI Document Splitter PDF Service Walkthrough

This document explains the headless PDF worker in this repo: what Apex sends to it, what it does with Salesforce Files, and how it fits into the larger AI Document Splitter pipeline.

## 1. What this service does

The Salesforce side owns classification, orchestration, job records, Prompt Builder calls, and user experience. This service owns only the binary PDF work that Apex cannot do safely:

1. Download a source PDF from Salesforce Files using `ContentVersion.VersionData`.
2. Count pages and optionally create overlapping chunk PDFs for AI classification.
3. Split the original source PDF into final output PDFs from page lists.
4. Upload generated PDFs back to Salesforce as `ContentVersion` records.
5. Optionally move outputs into a `ContentFolder` and link outputs to a Salesforce record.

The service runs without a browser and never receives large PDF bytes directly from Apex. Apex sends IDs, metadata, and the running user's full Salesforce session token in `sfAccessToken`.

## 2. Big picture

```text
Salesforce Apex
  |
  | POST /v1/chunks or /v1/splits
  | Authorization: Bearer <PDF_SERVICE_API_KEY>
  | Body: job id, ContentVersion id, Salesforce instance URL, full user session token, metadata
  v
FastAPI service
  |
  | GET /services/data/vXX.X/sobjects/ContentVersion/<id>/VersionData
  | Authorization: Bearer <sfAccessToken>
  v
Salesforce Files
  |
  | raw PDF bytes
  v
pikepdf in memory
  |
  | generated chunk or split PDFs
  v
Salesforce Files
  |
  | POST /services/data/vXX.X/sobjects/ContentVersion
  | Authorization: Bearer <sfAccessToken>
  v
FastAPI service returns new ContentVersion and ContentDocument IDs to Apex
```

## 3. Authentication model

There are two auth layers:

| Layer | Purpose |
|---|---|
| `Authorization: Bearer <PDF_SERVICE_API_KEY>` | Lets the service reject unknown callers. Configure this shared secret in Render and Salesforce. |
| `sfAccessToken` in the JSON body | The running user's complete Salesforce session ID, obtained through `UserInfo.getSessionId()` and forwarded unchanged. It authenticates the service's Salesforce identity and Files API calls as that user. |

`/` and `/healthz` are public. `/v1/chunks` and `/v1/splits` require the service API key.

**The user's full Salesforce session token is sent to the external PDF service over HTTPS.** It is not a file-specific or job-specific credential. Only the token is forwarded, not the user's password or browser cookies. The Named Credential's PDF service API key is a separate credential and does not replace or restrict this Salesforce session.

The token retains the originating session's permissions, OAuth scopes where applicable, and Salesforce session restrictions. Although the service uses it only for identity verification and Files operations, the token itself is not reduced to those operations. The service does not create a shorter-lived replacement or change the running user; Salesforce controls expiry and revocation.

Before any file operation, the service verifies the token through Salesforce's fixed login/test user-info endpoint and requires the returned My Domain to match `sfInstanceUrl`. Redirects and mismatches are rejected. This verifies the destination org; it does not reduce the session token's privileges.

The application keeps the token in process memory, does not persist it to files or a database, and does not log raw exception traces or HTTP-client debug traces. The deployment owner must separately verify that AWS runtime, proxy, and tracing logs do not capture request bodies, `sfAccessToken`, or authentication headers. The runtime handling the full session token is part of the credential's trust boundary.

## 4. `/v1/chunks`

Use this before AI classification when the source file is too large for a single Prompt Builder file input.

### Request shape

```json
{
  "jobId": "a01...",
  "sourceContentVersionId": "068...",
  "sfInstanceUrl": "https://example.my.salesforce.com",
  "sfAccessToken": "<RUNNING_USER_SALESFORCE_SESSION_ID>",
  "sfApiVersion": "60.0",
  "libraryId": "058...",
  "maxChunkBytes": 10485760,
  "overlap": 0
}
```

### Processing

1. Download source bytes from `ContentVersion.VersionData`.
2. Reject the file if it exceeds `MAX_SOURCE_BYTES`.
3. Count PDF pages with pikepdf.
4. Compute chunks. When `maxChunkBytes` is present, chunks are packed by saved PDF byte size. Legacy `chunkSize` page-count chunking is used only when `maxChunkBytes` is absent.
5. Create each chunk PDF in memory.
6. Upload each chunk as `bundle_chunk_<index>.pdf`.

### Response shape

```json
{
  "totalPages": 14,
  "chunks": [
    {
      "chunkIndex": 0,
      "contentDocumentId": "069...",
      "contentVersionId": "068...",
      "pageOffset": 1,
      "pageCount": 8
    },
    {
      "chunkIndex": 1,
      "contentDocumentId": "069...",
      "contentVersionId": "068...",
      "pageOffset": 7,
      "pageCount": 8
    }
  ]
}
```

Apex uses `pageOffset` to translate chunk-local AI page numbers back into absolute source page numbers.

## 5. `/v1/splits`

Use this after classification and segment merging, when Apex knows which absolute source pages belong to each output document.

### Request shape

```json
{
  "jobId": "a01...",
  "sourceContentVersionId": "068...",
  "sfInstanceUrl": "https://example.my.salesforce.com",
  "sfAccessToken": "<RUNNING_USER_SALESFORCE_SESSION_ID>",
  "sfApiVersion": "60.0",
  "libraryId": "058...",
  "targetFolderId": "05H...",
  "linkToRecordId": "a02...",
  "segments": [
    {
      "documentType": "BANK_STATEMENT",
      "sourceInstitution": "Chase",
      "namedParty": "Jane Smith",
      "instanceLabel": "January",
      "pages": [1, 3, 4],
      "fileName": "BankStatement_Chase_Jane_Smith.pdf"
    }
  ]
}
```

### Processing

1. Download source bytes from `ContentVersion.VersionData`.
2. Reject the file if it exceeds `MAX_SOURCE_BYTES`.
3. Count pages and validate that every requested page is within the source PDF.
4. Create one output PDF per segment using the segment's page list.
5. Upload each output as a `ContentVersion`.
6. If `targetFolderId` is present, update the auto-created `ContentFolderMember` to move the file into that folder.
7. If `linkToRecordId` is present, create a `ContentDocumentLink`.

Page lists are 1-based absolute source page numbers. They may be non-contiguous, so a driver's license front and back can be represented as `[1, 10]`.

### Response shape

```json
{
  "outputs": [
    {
      "fileName": "BankStatement_Chase_Jane_Smith.pdf",
      "contentDocumentId": "069...",
      "contentVersionId": "068...",
      "documentType": "BANK_STATEMENT",
      "pages": [1, 3, 4]
    }
  ]
}
```

## 6. Runtime configuration

| Env var | Default | Description |
|---|---:|---|
| `PDF_SERVICE_API_KEY` | none | Required shared secret for service callers. |
| `PORT` | `8080` | HTTP port. |
| `LOG_LEVEL` | `info` | Python logging level. |
| `WORKER_CONCURRENCY` | `2` | Max concurrent pikepdf work in the FastAPI process. |
| `MAX_SOURCE_BYTES` | `104857600` | Defensive cap for source PDFs. |

## 7. Important implementation notes

- PDF work happens in memory through pikepdf and is guarded by an asyncio semaphore.
- `ContentVersion` uploads use multipart/form-data with a JSON `entity_content` part and binary `VersionData` part.
- Moving a file into a Salesforce folder updates the existing `ContentFolderMember`; inserting another membership for the same file can hit Salesforce uniqueness constraints.
- Duplicate `ContentDocumentLink` errors are treated as success because the desired link already exists.
- Route tests use fake Salesforce clients, so the local test suite never reaches the network.

## 8. Verification

Run local tests:

```bash
python3 -m pytest tests/ -v
```

For a Salesforce sandbox smoke test:

1. Deploy the service with a known `PDF_SERVICE_API_KEY`.
2. Configure the Salesforce Named Credential or callout code with the service URL and key.
3. Send a known multi-page PDF through `/v1/chunks` and verify generated `bundle_chunk_*.pdf` files.
4. Send known segments through `/v1/splits` and verify output files, folder placement, record links, and page counts.
5. Confirm large source files are rejected above `MAX_SOURCE_BYTES` with HTTP 413.

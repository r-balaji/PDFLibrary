# Salesforce Error Handling Handover

## Scope

Address the error-disclosure finding (GD-11826, CWE-209/CWE-497). The Python PDF service now returns specific, controlled messages instead of raw exceptions. Salesforce source and tests are unchanged; the Apex work below is pending.

Keep the Salesforce fix small. Use existing methods and tests. Do not add fields, permission sets, an error framework, or correlation-ID infrastructure for this change.

## Python Response Contract

The code, HTTP status, and message are defined together in `app/errors.py`. A failure response looks like this:

```json
{
  "code": "PDF_UNREADABLE",
  "detail": "Unable to open this file. It may be damaged or not a valid PDF."
}
```

`detail` remains a string. The top-level `code` is new. Handle all non-success responses, not just HTTP 500.

Salesforce record IDs must contain exactly 15 or 18 ASCII letters or digits. Invalid IDs return `INVALID_REQUEST` (HTTP 422) before processing starts. This covers `sourceContentVersionId`, `libraryId`, `targetFolderId`, and `linkToRecordId` when supplied. IDs returned by Salesforce are also checked before reuse in queries, URLs, or request bodies; invalid upstream IDs return the appropriate controlled service error. Valid existing Salesforce IDs do not require a request-format change. These checks validate format, not record access or ownership.

| Code | HTTP Status | Message |
| --- | --- | --- |
| UNAUTHORIZED | 401 | You are not authorized to use this service. |
| INVALID_REQUEST | 422 | Required information is missing or invalid. |
| SF_AUTH_FAILED | 502 | Unable to access Salesforce. Please reconnect and try again. |
| SOURCE_NOT_FOUND | 404 | The source document could not be found or accessed. |
| SOURCE_DOWNLOAD_FAILED | 502 | Unable to download the source document. |
| CONNECTION_TIMEOUT | 504 | The connection timed out. Please try again. |
| SOURCE_TOO_LARGE | 413 | The document exceeds the supported file size. |
| PDF_PASSWORD_REQUIRED | 422 | This PDF requires a password. Please upload an unlocked copy. |
| PDF_UNREADABLE | 422 | Unable to open this file. It may be damaged or not a valid PDF. |
| PDF_NO_PAGES | 422 | The PDF contains no pages to process. |
| SPLIT_SEGMENTS_REQUIRED | 400 | No document sections were provided for splitting. |
| SEGMENT_PAGES_REQUIRED | 422 | Each document section must contain at least one page. |
| PAGE_RANGE_INVALID | 422 | The requested pages are outside the document's page range. |
| PDF_OUTPUT_FAILED | 500 | Unable to create the requested PDF documents. |
| SF_UPLOAD_FAILED | 502 | Unable to save the processed document to Salesforce. |
| SAVED_FILE_UNCONFIRMED | 502 | Unable to confirm the saved document. |
| FOLDER_MOVE_FAILED | 502 | The document was saved, but could not be moved to the requested folder. |
| RECORD_LINK_FAILED | 502 | The document was saved, but could not be attached to the requested record. |
| UNEXPECTED_ERROR | 500 | Unable to process the document. Please contact support. |

PDF parsing and password errors are distinguished by exception type, not by searching exception text. A PDF that the library can repair may still process successfully. The service does not assess the visual readability or document type of a scanned page.

Unexpected technical exceptions are logged on the service side. Salesforce HTTP failures are logged with status and operation code, without returning the upstream body. Logs must remain restricted to support staff.

Successful chunk responses are unchanged. Successful split responses can now include an optional `warnings` array when no folder membership exists or the folder-move request is rejected:

```json
{
  "outputs": [],
  "warnings": [
    {
      "code": "FOLDER_MOVE_FAILED",
      "detail": "The document was saved, but could not be moved to the requested folder."
    }
  ]
}
```

The example omits actual output records. In this case the HTTP status is 200 and the generated files remain available; the warning must not turn the completed split into a failure. Folder lookup or connection failures can still terminate processing with a controlled error.

An upload can succeed before a later confirmation, folder, or linking operation fails. Do not automatically retry the whole job: earlier outputs may already exist. A server crash or gateway timeout may not have this JSON format, so callers still need a safe fallback.

## Salesforce Changes To Make

Use the end-to-end source under `force-app/main/default/classes/`, not the slim V1 package. Inspect the current code before editing.

1. **PdfServiceClient.post**: Parse the service error code and select its approved message from an allowlist. Do not append the raw response body. Use a safe fallback for unknown codes, invalid JSON, or an unreachable service. Preserve specific messages such as the password and unreadable-file errors instead of replacing every failure with the same text.

2. **PdfServiceChunkQueueable.execute and PdfServiceSplitQueueable.execute**: Stop prefixing caller-facing errors with `getTypeName()`. Pass only controlled messages to the existing failure path.

3. **SplitJobService.failJob**: Do not add internal stage or class names to `Error_Detail__c`. Preserve approved messages while masking unexpected technical text. Keep the current failure status, intake notification, and temporary-file cleanup behavior.

4. **AIDocIntakeService.startSplitForFile and buildFileResults**: Avoid storing exception type/message strings from unexpected exceptions. Return approved messages for failed files and mask older stored technical errors at the response boundary. Preserve the existing response structure and normal status information.

5. **SplitJobController.getJobProgress**: Return safe messages for UI progress, including older failed jobs. Do not append exception text when status loading fails.

6. **AIDocGlobalFacade intake error handling**: Check `submitDocument` and `getSubmissionStatus` error paths. Return controlled messages and a stable error category rather than exception class names. File errors copied from the intake service must already be safe.

7. **PdfServiceClient split response and its caller**: Read optional warnings when present and surface them without discarding the saved output files. Successful responses without warnings must continue to work.

Do not sanitize by removing class-name prefixes with a regular expression. The remaining exception text may still contain internal paths or other technical details. Keep raw diagnostics in an existing restricted logging facility, if available; do not introduce new diagnostic storage for this fix.

## Verification

The existing Python route, PDF-operation, and Salesforce-client test files use synthetic PDFs and mocked network responses only. The focused run passes 108 tests, including ID validation, whole-job concurrency admission at limits of two and five, sequential output uploads, and cancellation cleanup. Bandit is not installed locally, so a scanner rerun remains pending. Deployment and live load-test evidence are recorded separately in the performance results.

For Salesforce, update existing tests to cover:

- Approved error codes retain their useful messages; unknown or malformed responses use a safe fallback.
- A synthetic class name, internal path, or upstream response body does not reach callers.
- Failed split jobs and intake files retain their existing failure statuses.
- REST `GET /document-submissions/{intakeJobId}`, `AIDocGlobalFacade.getSubmissionStatus`, and UI progress mask old stored technical errors.
- Folder warnings do not discard successfully saved files or fail an otherwise completed split.
- Normal chunk/split processing and temporary-file cleanup still work.

Run the affected Apex tests and security analyzer before deployment. No Apex test run or Salesforce deployment was performed for this handover.

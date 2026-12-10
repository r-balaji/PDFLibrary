from fastapi import HTTPException
from fastapi.responses import JSONResponse


ERRORS = {
    'UNAUTHORIZED': (401, 'You are not authorized to use this service.'),
    'INVALID_REQUEST': (422, 'Required information is missing or invalid.'),
    'SF_AUTH_FAILED': (502, 'Unable to access Salesforce. Please reconnect and try again.'),
    'SF_INSTANCE_URL_INVALID': (422, 'Use the HTTPS Salesforce My Domain URL for your org, without credentials, a custom port, or a path.'),
    'SF_ORG_DOMAIN_MISMATCH': (403, 'The Salesforce instance URL does not match the authenticated Salesforce org.'),
    'SF_ORG_VERIFICATION_FAILED': (502, 'Unable to verify the Salesforce org domain. Please reconnect and try again.'),
    'SOURCE_NOT_FOUND': (404, 'The source document could not be found or accessed.'),
    'SOURCE_DOWNLOAD_FAILED': (502, 'Unable to download the source document.'),
    'CONNECTION_TIMEOUT': (504, 'The connection timed out. Please try again.'),
    'SOURCE_TOO_LARGE': (413, 'The document exceeds the supported file size.'),
    'PDF_PASSWORD_REQUIRED': (422, 'This PDF requires a password. Please upload an unlocked copy.'),
    'PDF_UNREADABLE': (422, 'Unable to open this file. It may be damaged or not a valid PDF.'),
    'PDF_NO_PAGES': (422, 'The PDF contains no pages to process.'),
    'SPLIT_SEGMENTS_REQUIRED': (400, 'No document sections were provided for splitting.'),
    'SEGMENT_PAGES_REQUIRED': (422, 'Each document section must contain at least one page.'),
    'PAGE_RANGE_INVALID': (422, "The requested pages are outside the document's page range."),
    'PDF_OUTPUT_FAILED': (500, 'Unable to create the requested PDF documents.'),
    'PDF_PAGE_TOO_LARGE': (422, 'A single PDF page exceeds the output size limit and cannot be split further. Reduce its size and try again.'),
    'PDF_OUTPUT_TOO_LARGE': (422, 'The processed PDF exceeds the output size limit. Reduce its size and try again.'),
    'SF_UPLOAD_FAILED': (502, 'Unable to save the processed document to Salesforce.'),
    'SAVED_FILE_UNCONFIRMED': (502, 'Unable to confirm the saved document.'),
    'FOLDER_MOVE_FAILED': (502, 'The document was saved, but could not be moved to the requested folder.'),
    'RECORD_LINK_FAILED': (502, 'The document was saved, but could not be attached to the requested record.'),
    'UNEXPECTED_ERROR': (500, 'Unable to process the document. Please contact support.'),
}


class ServiceError(HTTPException):
    def __init__(self, code: str):
        self.code = code
        status_code, message = ERRORS[code]
        super().__init__(status_code=status_code, detail=message)

    def response(self) -> JSONResponse:
        return JSONResponse(status_code=self.status_code, content={'code': self.code, 'detail': self.detail})

import asyncio
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError

from .config import load_config
from .errors import ServiceError
from .routes.chunks import router as chunks_router
from .routes.splits import router as splits_router

config = load_config()

logging.basicConfig(
    level=config.log_level.upper(),
    format='%(asctime)s %(levelname)s %(name)s %(message)s',
)
# HTTP client debug traces can include credential-bearing headers.
logging.getLogger('httpx').setLevel(logging.WARNING)
logging.getLogger('httpcore').setLevel(logging.WARNING)


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.config = config
    app.state.pdf_semaphore = asyncio.Semaphore(max(1, config.worker_concurrency))
    yield


app = FastAPI(lifespan=lifespan)


@app.exception_handler(ServiceError)
async def service_error_handler(request: Request, error: ServiceError):
    return error.response()


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, error: RequestValidationError):
    return ServiceError('INVALID_REQUEST').response()


@app.middleware('http')
async def auth_middleware(request: Request, call_next):
    if request.url.path in ('/healthz', '/'):
        return await call_next(request)
    if request.headers.get('authorization', '') != f'Bearer {config.api_key}':
        return ServiceError('UNAUTHORIZED').response()
    return await call_next(request)


@app.get('/healthz')
async def healthz():
    return {'ok': True, 'name': 'pdf-lib-service', 'version': '0.1.0',
            'revision': os.environ.get('RENDER_GIT_COMMIT', '')[:12],
            'workerConcurrency': max(1, config.worker_concurrency)}


@app.get('/')
async def root():
    return {'name': 'pdf-lib-service', 'endpoints': ['/v1/chunks', '/v1/splits', '/healthz']}


app.include_router(chunks_router)
app.include_router(splits_router)

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.core.errors import ApiError
from app.routers import auth, exec, fs, servers, terminal, transfer
from app.services import session_store, terminal_session_store


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    terminal_session_store.close_all()
    session_store.close_all()


app = FastAPI(title="OpsDeck API", lifespan=lifespan)

app.include_router(auth.router)
app.include_router(servers.router)
app.include_router(fs.router)
app.include_router(transfer.router)
app.include_router(exec.router)
app.include_router(terminal.router)


@app.exception_handler(ApiError)
async def api_error_handler(_: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content={
            "code": int(exc.code),
            "message": exc.message,
            "data": None,
        },
    )

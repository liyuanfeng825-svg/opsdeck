from typing import Annotated

from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.errors import ApiError, ErrorCode
from app.services import AuthSession, session_store


bearer_scheme = HTTPBearer(auto_error=False)


def require_session(
    credentials: Annotated[
        HTTPAuthorizationCredentials | None,
        Depends(bearer_scheme),
    ],
) -> AuthSession:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise ApiError(ErrorCode.SESSION_EXPIRED)
    return session_store.get(credentials.credentials)

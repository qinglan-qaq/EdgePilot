from __future__ import annotations

import hmac

from fastapi import Depends, Header, HTTPException, Request, status

from .config import Settings


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


async def require_token(
    request: Request,
    x_vision_token: str | None = Header(default=None, alias="X-Vision-Token"),
    settings: Settings = Depends(get_settings),
) -> None:
    """Shared-secret guard.

    Empty tokens are only accepted when the service was explicitly configured
    for local development/test; otherwise requests fail closed. Comparisons use
    constant time.
    """

    if not settings.token:
        if settings.unauthenticated_allowed:
            return
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="vision auth is not configured",
        )
    provided = x_vision_token or ""
    if not hmac.compare_digest(provided.encode("utf-8"), settings.token.encode("utf-8")):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid vision token")

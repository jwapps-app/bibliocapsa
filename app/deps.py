"""
Request-scoped helpers shared by every router: who is calling, and the base URL
absolute links are built from. Each is usable directly (`current_user(request)`)
or as a FastAPI dependency (`user: dict = Depends(current_user)`).
"""

from fastapi import HTTPException, Request


def optional_user(request: Request):
    """The authenticated user the auth gate attached to this request, or None.
    Only the gate-exempt routes can see None."""
    return getattr(request.state, "user", None)


def current_user(request: Request) -> dict:
    """The authenticated user. Fails closed: a data route reached without one is
    a bug in the auth gate, never an anonymous caller."""
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user


def base_url(request: Request) -> str:
    """Scheme + host the client reached us on, without a trailing slash."""
    return str(request.base_url).rstrip("/")

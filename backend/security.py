import hmac
import os

from fastapi import Header, HTTPException


def _matches(given: str | None, expected: str) -> bool:
    # bytes, so a header with non-ASCII characters is a plain mismatch rather than a TypeError (500)
    return bool(given) and hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))


def require_admin(x_admin_key: str | None = Header(default=None)) -> None:
    """Product changes need the X-Admin-Key header to match ADMIN_API_KEY. With no ADMIN_API_KEY set, they are off."""
    expected = os.getenv("ADMIN_API_KEY")
    if not expected:
        raise HTTPException(status_code=403, detail="Product changes are switched off on this server.")
    if not _matches(x_admin_key, expected):
        raise HTTPException(status_code=401, detail="Missing or wrong admin key.")


async def require_staff(x_staff_key: str | None = Header(default=None),
                        authorization: str | None = Header(default=None)) -> None:
    """The staff quote needs a CRM login (Authorization: Bearer, any active person), or the X-Staff-Key header to
    match STAFF_API_KEY (the shared staff password). With neither, it is off."""
    if authorization and authorization.lower().startswith("bearer "):
        from .crm.auth import _current
        await _current(authorization)   # 401 with the reason if the login has ended
        return
    expected = os.getenv("STAFF_API_KEY")
    if not expected:
        raise HTTPException(status_code=403, detail="Staff quotes are switched off on this server.")
    if not _matches(x_staff_key, expected):
        raise HTTPException(status_code=401, detail="Wrong staff password.")

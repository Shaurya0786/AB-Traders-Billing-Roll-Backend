from fastapi import APIRouter, Depends

from ..security import require_staff
from .schemas import QuoteRequest
from .service import QuoteService

# Staff only: every route needs the X-Staff-Key header (backend/security.py).
router = APIRouter(prefix="/staff/quote", tags=["staff"], dependencies=[Depends(require_staff)])


@router.get("/options")
async def quote_options():
    """Sizes, materials and box counts for the staff quote page. No rates."""
    return await QuoteService().options()


@router.post("")
async def make_quote(q: QuoteRequest):
    """A worked-out quote: the price of a unit and, for a quantity, the amount, freight and total, all before GST."""
    return await QuoteService().quote(q)

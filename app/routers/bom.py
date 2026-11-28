from fastapi import APIRouter, Depends

from ..auth import require_auth
from ..deps import get_catalog
from ..entitlements import require_feature
from ..ratelimit import rate_limit
from ..schemas.bom import BomRequest, BomResponse
from ..schemas.catalog import Material
from ..services.bom import compute_bom, compute_material_summary, panels_for_bom

router = APIRouter(prefix="/v1", tags=["bom"], dependencies=[Depends(require_auth), Depends(rate_limit)])


@router.post("/bom", response_model=BomResponse, dependencies=[Depends(require_feature("bom"))])
def bom(req: BomRequest, catalog: list[Material] = Depends(get_catalog)):
    """RAW graph -> server-side resolve -> BOM. Client-supplied sizes are never used."""
    panels = panels_for_bom(req.panels)
    return BomResponse(rows=compute_bom(panels, catalog), material_summary=compute_material_summary(panels))

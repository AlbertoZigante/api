from concurrent.futures.process import BrokenProcessPool

from fastapi import APIRouter, Depends, Request

from ..auth import require_auth
from ..config import Settings, get_settings
from ..deps import get_catalog
from ..entitlements import require_feature
from ..errors import OVERLOAD_RESPONSES, ApiError
from ..ratelimit import rate_limit, rate_limit_heavy
from ..schemas.bom import BomResponse
from ..schemas.catalog import Material
from ..schemas.nesting import NestingRequest, NestingResponse
from ..services.bom import compute_bom, compute_material_summary, panels_for_bom
from ..services.nesting import NestingTimeout, summarize

router = APIRouter(prefix="/v1", tags=["nesting"], dependencies=[Depends(require_auth), Depends(rate_limit)])


@router.post("/nesting", response_model=NestingResponse, responses=OVERLOAD_RESPONSES,
             dependencies=[Depends(rate_limit_heavy), Depends(require_feature("nesting"))])
async def nesting(
    req: NestingRequest,
    request: Request,
    catalog: list[Material] = Depends(get_catalog),
    settings: Settings = Depends(get_settings),
):
    # Guard rails for CPU-heavy work: a concurrency cap (fail fast, never queue) and a cooperative deadline.
    slots = request.app.state.nesting_slots
    if not slots.acquire():
        raise ApiError(
            503, "busy", "Too many nesting requests in progress; retry shortly", headers={"Retry-After": "1"}
        )
    try:
        panels = panels_for_bom(req.panels)  # raw graph -> server-side resolve (sizes are never the client's)
        rows = compute_bom(panels, catalog)
        try:
            results = await request.app.state.nesting_runner.run(
                rows, catalog, req.options.kerf_mm, req.options.edge_banding_margin_mm, settings.nesting_timeout_s)
        except BrokenProcessPool:  # a worker died (OOM-killed...): the runner already replaced the pool
            raise ApiError(503, "busy", "Nesting worker restarted; retry shortly",
                           headers={"Retry-After": "1"}) from None
        except NestingTimeout:
            raise ApiError(503, "nesting_timeout", f"Nesting exceeded {settings.nesting_timeout_s:g}s") from None
        return NestingResponse(
            bom=BomResponse(rows=rows, material_summary=compute_material_summary(panels)),
            results=results,
            summary=summarize(results, catalog),
        )
    finally:
        slots.release()

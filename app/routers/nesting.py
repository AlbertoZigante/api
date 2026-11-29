from concurrent.futures.process import BrokenProcessPool

from fastapi import APIRouter, Depends, Request

from ..auth import require_auth
from ..clientip import client_ip
from ..config import Settings, get_settings
from ..deps import get_catalog
from ..entitlements import entitlement_for, require_feature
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
    # Cheap first: resolve the raw graph and build the cut list (milliseconds), then see whether this exact job was
    # done.
    panels = panels_for_bom(req.panels)  # raw graph -> server-side resolve (sizes are never the client's)
    rows = compute_bom(panels, catalog)
    cache = request.app.state.nesting_cache
    key = cache.key([r.model_dump(mode="json") for r in rows], req.options.kerf_mm, req.options.edge_banding_margin_mm)
    results = cache.get(key)
    if results is None:
        results = await _run_nesting(request, settings, catalog, rows, req)
        cache.put(key, results)
    return NestingResponse(
        bom=BomResponse(rows=rows, material_summary=compute_material_summary(panels)),
        results=results,
        summary=summarize(results, catalog),
    )


async def _run_nesting(request: Request, settings: Settings, catalog, rows, req: NestingRequest):
    """The CPU-heavy part: admission (fair, per instance) -> worker process -> deadline."""
    principal = request.state.principal
    klass = limit = None
    if settings.entitlements_enabled:
        plan = entitlement_for(principal, settings).plan
        klass, limit = plan.name, plan.nesting_slots
    ticket = await request.app.state.nesting_admission.acquire(
        request.app.state.nesting_slots, principal.label, client_ip(request, settings), klass, limit)
    try:
        try:
            return await request.app.state.nesting_runner.run(
                rows, catalog, req.options.kerf_mm, req.options.edge_banding_margin_mm, settings.nesting_timeout_s)
        except BrokenProcessPool:  # a worker died (OOM-killed...): the runner already replaced the pool
            raise ApiError(503, "busy", "Nesting worker restarted; retry shortly",
                           headers={"Retry-After": "1"}) from None
        except NestingTimeout:
            raise ApiError(503, "nesting_timeout", f"Nesting exceeded {settings.nesting_timeout_s:g}s") from None
    finally:
        ticket.release()

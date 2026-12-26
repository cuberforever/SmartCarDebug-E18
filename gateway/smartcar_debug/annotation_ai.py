"""Local model controls and a separate, non-generating paired Edge endpoint."""

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from .annotation_target import scope_from
from .api_access import read_command, require_direct


def annotation_ai_router(access):
    router = APIRouter(prefix="/api/v1/annotation-ai")

    def operator(request, *, navigation=False):
        access.require_local(request)
        require_direct(request, navigation=navigation)
        return request.app.state.annotation_jobs

    def response(data):
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    async def command(request, maximum=2 * 1024 * 1024):
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            raise HTTPException(415, "模型任务需要 JSON 请求")
        return await read_command(request, maximum=maximum)

    @router.get("")
    async def status(request: Request):
        return response(operator(request, navigation=True).status())

    @router.post("/jobs")
    async def create(request: Request):
        jobs = operator(request)
        return response(jobs.create(await command(request)))

    @router.get("/jobs")
    async def recent(request: Request):
        return response(operator(request).recent(scope_from(request.query_params)))

    @router.get("/jobs/{job_id}")
    async def detail(request: Request, job_id: str, offset: int = Query(0, ge=0),
                     limit: int = Query(0, ge=0, le=500)):
        jobs = operator(request)
        return response(jobs.describe(jobs.get(job_id), offset, limit))

    @router.post("/jobs/{job_id}/{action}")
    async def modify(request: Request, job_id: str, action: str):
        jobs = operator(request)
        if action not in ("cancel", "apply", "undo"):
            raise HTTPException(404, "没有此标注操作")
        return response(jobs.action(job_id, action, await command(request)))

    @router.post("/edge")
    async def edge(request: Request):
        if not access.principal(request):
            raise HTTPException(403, "需要通过 HTTPS 配对的 Edge")
        access.require_edit(request)
        jobs = request.app.state.annotation_jobs
        return response(await jobs.target.local(await command(request)))

    return router

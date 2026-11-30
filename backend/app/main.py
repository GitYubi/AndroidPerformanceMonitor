"""本地性能监测 API：仅绑定 127.0.0.1，由浏览器控制台调用。"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, AsyncIterator

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse

from .adb import AdbError, enrich_device, list_devices, list_surface_layers
from .fps_probe import PAGE_HTML, probe_status
from .frame_sources import probe_frame_capabilities
from .models import StartSessionRequest
from .monitor import MonitorManager
from .interaction import InteractionError, InteractionTraceManager
from .report import ReportMetric, ReportTheme, generate_report
from .record_cleanup import stage_directory, finish_directory
from .storage import MAX_SESSION_IMPORT_BYTES
from .ui_testing import UIManager, router as ui_router
from .ui_map import MapStore, router as map_router
from .ui_stream import router as stream_router
from .monkey import MonkeyManager, router as monkey_router
from .can_service import CanService, router as can_router
from .qnx_performance import QnxMonitor, router as qnx_router


DATA_ROOT = Path(__file__).resolve().parents[1] / "data"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    async with AsyncExitStack() as shutdown:
        app.state.can = CanService()
        shutdown.push_async_callback(asyncio.to_thread, app.state.can.close)
        manager = MonitorManager(DATA_ROOT)
        shutdown.push_async_callback(manager.close)
        manager.store.recover_interrupted_sessions()
        app.state.manager = manager
        app.state.interactions = InteractionTraceManager(DATA_ROOT)
        shutdown.push_async_callback(app.state.interactions.close)
        app.state.ui = UIManager(DATA_ROOT.parent / 'ui-data', manager, app.state.can)
        shutdown.push_async_callback(app.state.ui.close)
        app.state.ui_drafts = {}
        app.state.ui_map = MapStore(DATA_ROOT.parent / 'ui-data')
        manager.ui_manager = app.state.ui
        app.state.monkey = MonkeyManager(DATA_ROOT.parent / 'monkey-data', manager, app.state.ui, app.state.interactions)
        shutdown.push_async_callback(app.state.monkey.close)
        await app.state.monkey.recover()
        app.state.qnx = QnxMonitor(DATA_ROOT.parent / "qnx-data")
        manager.qnx_manager = app.state.qnx
        shutdown.push_async_callback(app.state.qnx.close)
        yield


app = FastAPI(title="Android 车机性能监测 API", version="0.1.0", lifespan=lifespan)
app.include_router(ui_router)
app.include_router(map_router)
app.include_router(stream_router)
app.include_router(monkey_router)
app.include_router(can_router)
app.include_router(qnx_router)
app.add_middleware(
    CORSMiddleware,
    # 前端 dev server 可能落在 localhost 任意端口（3000 被占用时自动顺延），
    # 因此按回环地址 + 任意端口放行；后端本身仅绑定 127.0.0.1，不会暴露给外部。
    allow_origin_regex=r"https?://(localhost|127\.0\.0\.1)(:\d+)?",
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)


def manager_from(request: Request) -> MonitorManager:
    return request.app.state.manager  # type: ignore[no-any-return]


@app.get("/api/health")
async def health(request: Request) -> dict[str, object]:
    try:
        devices = await list_devices()
        return {"status": "ok", "adb": "available", "device_count": len(devices), "active_sessions": len(manager_from(request).active)}
    except AdbError as exc:
        return {"status": "degraded", "adb": "unavailable", "detail": str(exc), "device_count": 0}


@app.get("/api/devices")
async def devices(request: Request) -> list[dict[str, object]]:
    try:
        found = await list_devices()
        _, *enriched = await asyncio.gather(
            request.app.state.monkey.clean_connected_devices(found),
            *(enrich_device(device) for device in found),
        )
        return [asdict(device) for device in enriched]
    except AdbError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/api/surface-layers")
async def surface_layers(serial: str = Query(min_length=1, max_length=128)) -> dict[str, object]:
    try:
        return {"layers": await list_surface_layers(serial)}
    except AdbError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/api/frame-capabilities")
async def frame_capabilities(serial: str = Query(min_length=1, max_length=128)) -> dict[str, object]:
    """探测车机支持的帧率数据源（FrameTimeline / framestats / SF latency）。"""
    try:
        capabilities = await probe_frame_capabilities(serial)
    except AdbError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return capabilities.serializable()


@app.post("/api/sessions", status_code=201)
async def start_session(payload: StartSessionRequest, request: Request) -> dict[str, object]:
    manager = manager_from(request)
    try:
        ui = request.app.state.ui
        async with ui.lock, (ui.device_lock(payload.serial) if payload.serial else nullcontext()):
            ui.store.images.require_project(payload.project_id)
            project = next(item for item in ui.store.images.projects() if item['id'] == payload.project_id)
            if payload.serial and not ui.has_active_device(payload.serial):
                await request.app.state.monkey.clean_stale_temp(payload.serial)
            session_id = await manager.start(payload.model_copy(update={'project_name': project['name']}))
            if payload.serial and ui.has_active_device(payload.serial):
                manager.active[session_id].preserve_device_logs = True
                ui.link_performance(payload.serial, session_id)
    except (AdbError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return manager.store.get_session(session_id) or {"session_id": session_id, "state": "running"}


@app.get("/fps-probe", response_class=HTMLResponse)
async def fps_probe_page() -> HTMLResponse:
    """FPS 数据链路巡检页面（自包含，不依赖前端构建）。"""
    return HTMLResponse(content=PAGE_HTML)


@app.get("/api/fps-probe/status")
async def fps_probe_status(serial: str = Query(min_length=1, max_length=128)) -> dict[str, object]:
    """巡检当前前台界面的 R / P / Jank 可测状态。"""
    try:
        return await probe_status(serial)
    except AdbError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/api/sessions")
async def list_sessions(request: Request, project_id: str | None = None) -> dict[str, object]:
    """列出本地全部历史会话（按修改时间倒序）。"""
    return {"sessions": manager_from(request).store.list_sessions(project_id=project_id)}


@app.post("/api/sessions/import", status_code=201)
async def import_session(request: Request, file: UploadFile = File(...),
                         project_id: str = Form(default="default")) -> dict[str, object]:
    """导入外部会话数据库文件（monitor.db 二进制）。"""
    store = manager_from(request).store
    if file.size is not None and file.size > MAX_SESSION_IMPORT_BYTES:
        raise HTTPException(status_code=413, detail="会话数据库最大为 256 MiB")
    try:
        with store.import_stage() as directory:
            stage = Path(directory)
            total = 0
            with (stage / "monitor.db").open("wb") as output:
                while chunk := await file.read(1024 * 1024):
                    total += len(chunk)
                    if total > MAX_SESSION_IMPORT_BYTES:
                        raise HTTPException(status_code=413, detail="会话数据库最大为 256 MiB")
                    output.write(chunk)
            if not total:
                raise ValueError("文件为空")
            async with request.app.state.ui.lock:
                images = request.app.state.ui.store.images
                images.require_project(project_id)
                project = next(item for item in images.projects() if item['id'] == project_id)
                operation = asyncio.create_task(asyncio.to_thread(
                    store.publish_import, stage, project_id, project['name']))
                try:
                    session_id = await asyncio.shield(operation)
                except asyncio.CancelledError:
                    await asyncio.gather(operation, return_exceptions=True)
                    raise
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return store.get_session(session_id) or {"session_id": session_id, "state": "imported"}


# 注意：必须在 /api/sessions/{session_id} 之前注册，否则 "active" 会被当作 session_id。
@app.get("/api/sessions/active")
async def active_session(request: Request) -> dict[str, object] | None:
    """返回当前正在运行的会话；前端刷新页面后据此恢复接管，而不是显示未开始状态。"""
    manager = manager_from(request)
    for session_id in manager.active:
        session = manager.store.get_session(session_id)
        if session is not None:
            return session
    return None


@app.post("/api/sessions/{session_id}/stop")
async def stop_session(session_id: str, request: Request) -> dict[str, object]:
    manager = manager_from(request)
    try:
        await manager.stop(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="会话不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return manager.store.get_session(session_id) or {"session_id": session_id, "state": "stopped"}


@app.post("/api/sessions/{session_id}/delete")
async def delete_session(session_id: str, request: Request):
    manager = manager_from(request)
    async with request.app.state.ui.lock:
        session = manager.store.get_session(session_id)
        if session is None:
            raise HTTPException(404, "会话不存在")
        if session_id in manager.active or session.get("state") == "running":
            raise HTTPException(409, "运行中的会话不能删除")
        monkey = request.app.state.monkey
        for run_id in monkey.active:
            run = monkey.store.get(run_id)
            if session_id in (run.get('current_session_id'), run.get('pending_session_id')):
                raise HTTPException(409, "该会话正在被 Monkey 归档")
        path = manager.store.database_path(session_id)
        directory = path.parent
        if directory.parent.resolve() != manager.store.data_root.resolve() or directory.is_symlink():
            raise HTTPException(409, "会话目录无效，无法删除")
        try:
            staged = stage_directory(directory)
        except (OSError, ValueError) as error:
            raise HTTPException(409, f"删除会话失败：{error}") from error
        return {"deleted": True, "cleanupErrors": finish_directory(staged)}


@app.get("/api/sessions/{session_id}")
async def session_detail(session_id: str, request: Request) -> dict[str, object]:
    session = manager_from(request).store.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    return session


@app.get("/api/sessions/{session_id}/qnx")
def session_qnx(session_id: str, request: Request, metric: str = Query("cpu", pattern="^(cpu|sysram)$"),
                full: bool = False) -> dict:
    store = manager_from(request).store
    if store.get_session(session_id) is None:
        raise HTTPException(404, "会话不存在")
    return store.get_qnx(session_id, metric, full=full)


@app.get("/api/sessions/{session_id}/series")
async def session_series(
    session_id: str,
    request: Request,
    limit: int = Query(default=180, ge=1, le=1000),
    full: bool = Query(default=False),
) -> dict[str, object]:
    store = manager_from(request).store
    if store.get_session(session_id) is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    points = store.get_all_samples(session_id) if full else store.get_series(session_id, limit)
    return {"points": points}


@app.get("/api/sessions/{session_id}/processes")
async def session_processes(
    session_id: str,
    request: Request,
    metric: str = Query(default="cpu", pattern="^(cpu|pss|rss|rss_growth)$"),
    limit: int = Query(default=10, ge=1, le=100),
) -> dict[str, object]:
    store = manager_from(request).store
    if store.get_session(session_id) is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    return {"processes": await asyncio.to_thread(store.get_processes, session_id, metric, limit)}


@app.get("/api/sessions/{session_id}/events")
async def session_events(session_id: str, request: Request) -> dict[str, object]:
    store = manager_from(request).store
    if store.get_session(session_id) is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    return {"events": store.get_events(session_id)}


@app.get("/api/sessions/{session_id}/report")
async def session_report(
    session_id: str,
    request: Request,
    download: int = Query(default=0, ge=0, le=1),
    metrics: Annotated[list[ReportMetric] | None, Query()] = None,
    theme: ReportTheme = "dark",
) -> HTMLResponse:
    """生成会话的 HTML 性能测试报告（当前或历史会话均可）。"""
    store = manager_from(request).store
    session = store.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    try:
        content = generate_report(session_id, store, metrics=metrics, theme=theme)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"报告生成失败：{exc}") from exc
    headers = {}
    if download:
        serial = str(session.get("serial", "device")).replace(":", "_")
        headers["Content-Disposition"] = f'attachment; filename="report_{serial}_{session_id[:8]}.html"'
    return HTMLResponse(content=content, headers=headers)


@app.get("/api/sessions/{session_id}/export", response_class=StreamingResponse)
async def export_session(session_id: str, request: Request) -> StreamingResponse:
    store = manager_from(request).store
    if store.get_session(session_id) is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    return StreamingResponse(
        store.iter_csv(session_id),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{session_id}-samples.csv"'},
    )
def interactions_from(request: Request) -> InteractionTraceManager:
    return request.app.state.interactions  # type: ignore[no-any-return]


@app.post("/api/interactions", status_code=201)
async def start_interaction(payload: dict[str, object], request: Request) -> dict[str, object]:
    serial = payload.get("serial")
    duration = payload.get("duration_seconds", 15)
    if not isinstance(serial, str) or not serial.strip():
        raise HTTPException(status_code=422, detail="serial 不能为空")
    if not isinstance(duration, int):
        raise HTTPException(status_code=422, detail="duration_seconds 必须为整数")
    manager = interactions_from(request)
    try:
        async with request.app.state.ui.device_lock(serial.strip()):
            if serial.strip() in request.app.state.ui.external_busy:
                raise InteractionError("设备正在运行 Monkey，请先停止任务")
            interaction_id = await manager.start(serial.strip(), duration)
    except (InteractionError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return manager.get(interaction_id) or {"interaction_id": interaction_id, "state": "queued"}


@app.get("/api/interactions/{interaction_id}")
async def interaction_detail(interaction_id: str, request: Request) -> dict[str, object]:
    detail = interactions_from(request).get(interaction_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="交互诊断不存在")
    return detail


@app.get("/api/interactions/{interaction_id}/trace")
async def download_interaction_trace(interaction_id: str, request: Request) -> FileResponse:
    trace_path = interactions_from(request).trace_file(interaction_id)
    if trace_path is None:
        raise HTTPException(status_code=409, detail="trace 尚未完成或不可用")
    return FileResponse(trace_path, media_type="application/octet-stream", filename=trace_path.name)

"""受限时长的异步 ADB 采样会话管理器。"""

from __future__ import annotations

import asyncio
import logging
import shlex
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path

from .adb import (
    AdbError,
    FrameStats,
    choose_surface_layer,
    get_foreground_package,
    get_sdk_version,
    list_devices,
    list_surface_layers,
    merge_processes,
    parse_cpuinfo,
    parse_gfxinfo_summary,
    parse_meminfo,
    parse_proc_stat_cpu,
    parse_proc_meminfo,
    parse_process_rss,
    parse_surface_latency_stats,
    parse_top,
    run_adb,
)
from .device_logs import DeviceLogConfig, export_and_clean_device_logs
from .frame_sources import (
    FRAME_SOURCE_FRAMESTATS,
    FRAME_SOURCE_FRAMETIMELINE,
    FRAME_SOURCE_SF_LATENCY,
    SOURCE_LABELS,
    capture_frame_metrics,
)
from .models import ProcessSample, SamplePayload, StartSessionRequest, SystemMemorySample
from .qnx_performance import QnxMonitor, QnxProfile, capture_qnx
from .storage import SessionStore, SessionWriter

# 项目根目录（backend/app 的上级的上级）：设备日志默认导出到 <root>/DevicesLogs
PROJECT_ROOT = Path(__file__).resolve().parents[2]


@dataclass(slots=True)
class RuntimeSession:
    session_id: str
    request: StartSessionRequest
    writer: SessionWriter
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    selected_surface_layer: str | None = None
    reported_error_codes: set[str] = field(default_factory=set)
    render_baselines: dict[str, tuple[int, int, float]] = field(default_factory=dict)
    sdk_version: int | None = None
    active_frame_source: str | None = None
    sample_cycle: int = 0
    # 前台包名缓存：每 FOREGROUND_REFRESH_CYCLES 个周期刷新一次，
    # 避免 fps/render 两条链路每周期各自查询 dumpsys activity。
    foreground_package: str | None = None
    foreground_checked_cycle: int = -1
    # 帧率数据源失败冷却：frametimeline/framestats 持续失败时暂停尝试。
    frame_source_cooldowns: dict[tuple[str, str | None], int] = field(default_factory=dict)
    # 异步内存采样：worker 完成后更新结果，不阻塞主采样循环
    memory_task: asyncio.Task[tuple[int | None, int | None, int | None, list[ProcessSample]]] | None = None
    memory_result: tuple[int | None, int | None, int | None, list[ProcessSample]] | None = None
    memory_updated_monotonic: float = 0
    system_memory_task: asyncio.Task[SystemMemorySample] | None = None
    system_memory_result: SystemMemorySample | None = None
    system_memory_updated_monotonic: float = 0
    process_rss_task: asyncio.Task[list[ProcessSample]] | None = None
    next_system_memory_at: float | None = None
    next_memory_at: float | None = None
    next_process_rss_at: float | None = None
    memory_detail_supported: bool | None = None
    cpu_baseline: tuple[int, int] | None = None
    cpu_proc_supported: bool | None = None
    preserve_device_logs: bool = False
    inflight: set[asyncio.Task] = field(default_factory=set)
    export_device_logs: bool = True
    qnx_profile: QnxProfile | None = None


# 前台包名刷新周期（0.5s 间隔下 ≈ 2s 检测一次应用切换）
FOREGROUND_REFRESH_CYCLES = 4
MEMORY_DETAIL_INTERVAL_FACTOR = 3


def _next_capture_at(deadline: float, now: float, interval: float) -> float:
    """Advance the schedule past now, without replaying missed samples."""
    return deadline + (int((now - deadline) / interval) + 1) * interval


class MonitorManager:
    """只允许单个采样会话，以限定系统负载与 SQLite 写入压力。"""

    def __init__(self, data_root: Path):
        self.store = SessionStore(data_root)
        self.active: dict[str, RuntimeSession] = {}
        self.ui_manager = None
        self.qnx_manager: QnxMonitor | None = None
        self.reserved_by: str | None = None
        self.start_lock = asyncio.Lock()

    def reserve(self, owner: str) -> None:
        if self.active or self.reserved_by or self.start_lock.locked():
            raise ValueError("已有性能采样或 Monkey 任务，请先停止当前任务")
        self.reserved_by = owner

    async def start(self, request: StartSessionRequest, *, owner: str | None = None) -> str:
        async with self.start_lock:
            if self.reserved_by and owner != self.reserved_by:
                raise ValueError("性能采样由 Monkey 管理，请在 Monkey 页面停止任务")
            return await self._start(request, export_device_logs=self.reserved_by is None)

    async def _start(self, request: StartSessionRequest, *, export_device_logs: bool) -> str:
        if self.active:
            raise ValueError("已有测试会话运行中；请先停止当前会话")
        if not request.metrics.qnx:
            return await self._start_runtime(request, export_device_logs=export_device_logs)
        if self.qnx_manager is None:
            raise ValueError("QNX 采样服务不可用")
        profile = await self.qnx_manager.attach(request.project_id)
        try:
            return await self._start_runtime(request, export_device_logs=export_device_logs, profile=profile)
        except BaseException:
            self.qnx_manager.attached_project = None
            raise

    async def _start_runtime(self, request: StartSessionRequest, *, export_device_logs: bool,
                             profile: QnxProfile | None = None) -> str:
        android = request.metrics.android_enabled
        serial = request.serial
        if android or (profile and profile.transport == "adb_ssh"):
            if not serial:
                raise ValueError("请选择已授权的 ADB 设备")
            devices = await list_devices()
            matched = next((device for device in devices if device.serial == serial), None)
            if matched is None:
                raise ValueError("未发现指定 ADB 设备")
            if matched.state != "device":
                raise ValueError(f"设备当前状态为 {matched.state}，请确认调试授权后重试")

        session_id = str(uuid.uuid4())
        created_at_ms = int(time.time() * 1000)
        sdk_version = await get_sdk_version(serial) if android and serial else None
        metadata = {
            "session_id": session_id,
            "serial": serial or (profile.host if profile else ""),
            "project_id": request.project_id,
            "project_name": request.project_name,
            "created_at_ms": created_at_ms,
            "duration_seconds": request.duration_seconds,
            "interval_ms": request.interval_ms,
            "memory_cycle_skip": request.memory_cycle_skip,
            "memory_interval_ms": request.memory_interval_ms,
            "memory_detail_interval_ms": request.memory_interval_ms * MEMORY_DETAIL_INTERVAL_FACTOR,
            "enabled_metrics": request.metrics.model_dump(exclude=set() if profile else {"qnx"}),
            "surface_layer": request.surface_layer,
            "sdk_version": sdk_version,
            "app_version": "0.2.0",
            "owner": self.reserved_by,
        }
        writer = self.store.create_session(session_id, metadata)
        runtime = RuntimeSession(
            session_id=session_id,
            request=request,
            writer=writer,
            selected_surface_layer=request.surface_layer,
            sdk_version=sdk_version,
            export_device_logs=export_device_logs and android,
            qnx_profile=profile,
        )
        if android and sdk_version is None:
            writer.add_event("warning", "sdk_probe_failed", "无法读取设备 SDK 版本；帧率数据源将按未知版本探测并降级。")
        self.active[session_id] = runtime
        runtime.task = asyncio.create_task(self._run(runtime), name=f"monitor-{session_id}")
        return session_id

    async def stop(self, session_id: str, *, owner: str | None = None) -> None:
        if self.reserved_by and owner != self.reserved_by:
            raise ValueError("性能采样由 Monkey 管理，请在 Monkey 页面停止任务")
        runtime = self.active.get(session_id)
        if runtime is None:
            session = self.store.get_session(session_id)
            if session is None:
                raise KeyError(session_id)
            return
        runtime.stop_event.set()
        if runtime.task:
            try:
                # 60s：等待采样循环结束并完成 finally 中的设备日志导出。
                await asyncio.wait_for(asyncio.shield(runtime.task), timeout=60)
            except TimeoutError:
                runtime.task.cancel()
                try:
                    await runtime.task
                except asyncio.CancelledError:
                    pass

    async def _run(self, runtime: RuntimeSession) -> None:
        started_monotonic = time.monotonic()
        deadline = started_monotonic + runtime.request.duration_seconds
        interval_seconds = runtime.request.interval_ms / 1000
        next_tick = started_monotonic
        final_state = "completed"
        qnx_task = None
        if runtime.qnx_profile:
            qnx_task = asyncio.create_task(capture_qnx(
                runtime.qnx_profile, runtime.request.serial, 5, deadline, runtime.stop_event,
                runtime.writer.write_qnx_sample, rankings=True,
            ))

        try:
            while time.monotonic() < deadline:
                if runtime.stop_event.is_set():
                    final_state = "stopped"
                    break

                if runtime.request.metrics.android_enabled:
                    payload = await self._capture_once(runtime)
                    runtime.sample_cycle += 1
                    runtime.writer.write_sample(payload)
                    next_tick = max(next_tick + interval_seconds, time.monotonic() + min(0.1, interval_seconds / 10))
                else:
                    next_tick = deadline
                delay = max(0.0, min(next_tick, deadline) - time.monotonic())
                try:
                    await asyncio.wait_for(runtime.stop_event.wait(), timeout=delay)
                except TimeoutError:
                    pass
            if runtime.stop_event.is_set():
                final_state = "stopped"
        except asyncio.CancelledError:
            final_state = "stopped"
            raise
        except Exception as exc:  # 防止单次未知实现错误泄露为悬挂会话。
            final_state = "failed"
            runtime.writer.add_event("error", "runtime_failure", str(exc))
        finally:
            try:
                if qnx_task:
                    runtime.stop_event.set()
                    result, = await asyncio.gather(qnx_task, return_exceptions=True)
                    if isinstance(result, Exception):
                        runtime.writer.add_event("warning", "qnx_capture_failed", f"QNX 采样异常：{result}")
                pending = set(runtime.inflight)
                pending.update(task for task in (
                    runtime.memory_task, runtime.system_memory_task, runtime.process_rss_task
                ) if task is not None)
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                if runtime.export_device_logs:
                    try:
                        await self._export_device_logs(runtime)
                    except asyncio.CancelledError:
                        final_state = "stopped"
                        try:
                            runtime.writer.add_event("warning", "log_export_cancelled", "会话停止时设备日志导出未完成。")
                        except Exception:
                            logging.getLogger(__name__).exception("Could not record log export cancellation for %s", runtime.session_id)
                        raise
                    except Exception as exc:
                        runtime.writer.add_event("warning", "log_export_failed", f"设备日志导出异常：{exc}")
            finally:
                try:
                    runtime.writer.finish(final_state)
                except Exception:
                    logging.getLogger(__name__).exception("Could not finalize monitor session %s", runtime.session_id)
                    raise
                finally:
                    if runtime.qnx_profile and self.qnx_manager:
                        self.qnx_manager.attached_project = None
                    self.active.pop(runtime.session_id, None)

    def _spawn(self, runtime: RuntimeSession, coroutine) -> asyncio.Task:
        task = asyncio.create_task(coroutine)
        runtime.inflight.add(task)
        def settled(done):
            runtime.inflight.discard(done)
            if not done.cancelled():
                done.exception()
        task.add_done_callback(settled)
        return task

    async def close(self) -> None:
        for session_id in list(self.active):
            await self.stop(session_id, owner=self.reserved_by)

    async def _export_device_logs(self, runtime: RuntimeSession) -> None:
        """会话结束后拉取日志，并按会话配置决定能否清理。"""
        if self.ui_manager:
            async with self.ui_manager.device_lock(runtime.request.serial):
                ui_active = self.ui_manager.has_active_device(runtime.request.serial)
                await self._export_device_logs_impl(runtime, ui_active)
        else:
            await self._export_device_logs_impl(runtime, False)

    async def _export_device_logs_impl(self, runtime: RuntimeSession, ui_active: bool) -> None:
        preserve = not runtime.request.delete_device_logs or runtime.preserve_device_logs or ui_active
        runtime.writer.add_event(
            "info", "log_cleanup_policy",
            "本次导出保留车机源日志。" if preserve else "本次导出后清理已核验的车机源日志。",
        )
        config = DeviceLogConfig(
            anr=runtime.request.anr_path,
            crash=runtime.request.crash_path,
            tombstone=runtime.request.tombstone_path,
            export_root=runtime.request.log_export_root,
        )
        await export_and_clean_device_logs(
            runtime.request.serial,
            config,
            PROJECT_ROOT,
            lambda code, severity, message: runtime.writer.add_event(severity, code, message),
            preserve=preserve,
        )
    async def _capture_once(self, runtime: RuntimeSession) -> SamplePayload:
        statuses: dict[str, str] = {}
        cpu_total: float | None = None
        pss_kb: int | None = None
        rss_kb: int | None = None
        total_ram_kb: int | None = None
        system_memory = SystemMemorySample()
        frame_stats: FrameStats | None = None
        app_render_fps: float | None = None
        app_jank_pct: float | None = None
        process_sets: list[list[ProcessSample]] = []
        jobs: list[tuple[str, asyncio.Task[object]]] = []
        if runtime.request.metrics.cpu:
            jobs.append(("cpu", self._spawn(runtime, self._capture_cpu(runtime))))
        # 前台包名缓存刷新（dumpsys activity 每 FOREGROUND_REFRESH_CYCLES 周期一次；
        # 首周期立即刷新，避免缓存初始为 None 导致 render 链路误报）
        if runtime.request.metrics.fps and (runtime.foreground_checked_cycle < 0 or runtime.sample_cycle - runtime.foreground_checked_cycle >= FOREGROUND_REFRESH_CYCLES):
            try:
                runtime.foreground_package = await get_foreground_package(runtime.request.serial)
            except AdbError:
                pass
            runtime.foreground_checked_cycle = runtime.sample_cycle
        if runtime.request.metrics.memory:
            if runtime.sample_cycle == 0 and runtime.next_system_memory_at is None:
                now = time.monotonic()
                runtime.next_system_memory_at = runtime.next_memory_at = now
                runtime.next_process_rss_at = now + runtime.request.memory_interval_ms / 2000
            system_memory = self._update_system_memory(runtime, statuses)
            pss_kb, rss_kb, total_ram_kb = self._update_process_memory(runtime, process_sets, statuses)
        if runtime.request.metrics.fps:
            frame_output: list[str] = []
            fps_job = self._spawn(runtime, self._capture_fps(runtime, frame_output))
            jobs.append(("fps", fps_job))
            jobs.append(("render", self._spawn(runtime, self._capture_app_render(runtime, fps_job, frame_output))))
        for metric, job in jobs:
            try:
                result = await job
                statuses[metric] = "ok"
                if metric == "cpu":
                    cpu_total, processes = result  # type: ignore[misc]
                    process_sets.append(processes)
                elif metric == "fps":
                    frame_stats = result  # type: ignore[assignment]
                    if frame_stats is None or frame_stats.fps is None:
                        statuses[metric] = "unavailable" if frame_stats is None else "limited"
                        if frame_stats is None:
                            self._record_error_once(runtime, "fps_no_present_samples", "所选帧率数据源暂无可计算的呈现时间戳；静态画面不会持续产生新帧，请操作正在变化的界面。")
                else:
                    app_render_fps, app_jank_pct = result  # type: ignore[misc]
                    if app_render_fps is None:
                        statuses[metric] = "warming_up" if runtime.render_baselines else "unavailable"
                        if not runtime.render_baselines:
                            self._record_error_once(runtime, "render_fps_unavailable", "当前前台应用未提供可增量计算的 gfxinfo 帧统计；该指标仅支持部分 View/Canvas 渲染路径。")
            except AdbError as exc:
                statuses[metric] = "unavailable"
                self._record_error_once(runtime, f"{metric}_adb", str(exc))
            except Exception as exc:
                statuses[metric] = "error"
                self._record_error_once(runtime, f"{metric}_parse", str(exc))
        return SamplePayload(
            ts_ms=int(time.time() * 1000),
            cpu_total_pct=cpu_total,
            pss_kb=pss_kb,
            rss_kb=rss_kb,
            total_ram_kb=total_ram_kb,
            mem_total_kb=system_memory.mem_total_kb,
            mem_available_kb=system_memory.mem_available_kb,
            mem_used_kb=system_memory.mem_used_kb,
            memory_used_pct=system_memory.memory_used_pct,
            fps=frame_stats.fps if frame_stats else None,
            app_render_fps=app_render_fps,
            app_jank_pct=app_jank_pct,
            frame_source=frame_stats.source if frame_stats else None,
            frame_count=frame_stats.frame_count if frame_stats else None,
            jank_count=frame_stats.jank_count if frame_stats else None,
            jank_pct=frame_stats.jank_pct if frame_stats else None,
            avg_frame_time_ms=frame_stats.avg_frame_time_ms if frame_stats else None,
            p95_frame_time_ms=frame_stats.p95_frame_time_ms if frame_stats else None,
            p99_frame_time_ms=frame_stats.p99_frame_time_ms if frame_stats else None,
            input_latency_ms=frame_stats.input_latency_ms if frame_stats else None,
            statuses=statuses,
            processes=merge_processes(*process_sets),
        )

    async def _capture_app_render(self, runtime: RuntimeSession, fps_job: asyncio.Task | None = None, frame_output: list[str] | None = None) -> tuple[float | None, float | None]:
        package = runtime.foreground_package
        if not package:
            raise AdbError("无法识别当前前台应用包名")
        # 窗口起点取命令执行前：车机上 adb 命令耗时可达 1-2s，
        # 若取命令完成时刻会拉长窗口、低估渲染帧率。
        now = time.monotonic()
        if fps_job is not None:
            try:
                await fps_job
            except Exception:
                pass  # 逐帧采集失败时仍独立尝试摘要。
        counters = parse_gfxinfo_summary(frame_output[0]) if frame_output else None
        if counters is None:
            output = await run_adb("shell", "dumpsys", "gfxinfo", package, serial=runtime.request.serial, timeout_seconds=7)
            counters = parse_gfxinfo_summary(output)
        if counters is None:
            return None, None
        total_frames, janky_frames = counters
        previous = runtime.render_baselines.get(package)
        if previous is None and len(runtime.render_baselines) >= 64:
            runtime.render_baselines.pop(next(iter(runtime.render_baselines)))
        runtime.render_baselines[package] = (total_frames, janky_frames, now)
        if previous is None:
            runtime.writer.add_event("info", "render_fps_warmup", f"开始采集 {package} 的 gfxinfo 增量帧统计")
            return None, None
        previous_total, previous_janky, previous_time = previous
        delta_frames = total_frames - previous_total
        delta_janky = janky_frames - previous_janky
        elapsed = now - previous_time
        if elapsed <= 0:
            return None, None
        if delta_frames <= 0:
            # 计数器未增长：该窗口应用没有渲染（静态界面/空闲）或计数器重置。
            # 返回 0.0 而非 None，让 R 线能区分“空闲”与“无数据”，
            # 前端据此以虚线保持最后活跃值。
            return 0.0, 0.0
        delta_janky = max(0, delta_janky)
        return round(delta_frames / elapsed, 2), round(delta_janky / delta_frames * 100, 2)

    def _record_error_once(self, runtime: RuntimeSession, code: str, message: str) -> None:
        if code not in runtime.reported_error_codes:
            runtime.writer.add_event("warning", code, message)
            runtime.reported_error_codes.add(code)

    async def _capture_cpu(self, runtime: RuntimeSession) -> tuple[float | None, list[ProcessSample]]:
        serial = runtime.request.serial
        if runtime.cpu_proc_supported is False:
            top_output = await run_adb("shell", "top", "-b", "-n", "1", serial=serial, timeout_seconds=6)
            return parse_top(top_output)

        stat_output, cpuinfo_output = await asyncio.gather(
            run_adb("shell", "cat", "/proc/stat", serial=serial, timeout_seconds=6),
            run_adb("shell", "dumpsys", "cpuinfo", serial=serial, timeout_seconds=6),
            return_exceptions=True,
        )
        current = parse_proc_stat_cpu(stat_output) if isinstance(stat_output, str) else None
        if current is None:
            runtime.cpu_proc_supported = False
            self._record_error_once(runtime, "cpu_proc_unavailable", "无法读取 /proc/stat，已回退到 top 采集 CPU。")
            top_output = await run_adb("shell", "top", "-b", "-n", "1", serial=serial, timeout_seconds=6)
            return parse_top(top_output)

        runtime.cpu_proc_supported = True
        previous = runtime.cpu_baseline
        runtime.cpu_baseline = current
        total = None
        if previous is not None:
            elapsed = current[0] - previous[0]
            idle = current[1] - previous[1]
            if elapsed > 0 and 0 <= idle <= elapsed:
                total = round((elapsed - idle) / elapsed * 100, 2)
        if isinstance(cpuinfo_output, str):
            processes = parse_cpuinfo(cpuinfo_output)
        else:
            processes = []
            self._record_error_once(runtime, "cpu_process_unavailable", "进程 CPU 采集失败，整机 CPU 仍使用 /proc/stat。")
        return total, processes

    def _update_system_memory(self, runtime: RuntimeSession, statuses: dict[str, str]) -> SystemMemorySample:
        now = time.monotonic()
        interval = runtime.request.memory_interval_ms / 1000
        if runtime.system_memory_task is not None and runtime.system_memory_task.done():
            try:
                runtime.system_memory_result = runtime.system_memory_task.result()
                runtime.system_memory_updated_monotonic = now
                if runtime.system_memory_result.memory_used_pct is None:
                    self._record_error_once(runtime, "mem_available_unavailable", "未取得有效的 MemTotal / MemAvailable；系统内存率不使用 PSS 或 MemFree 推算。")
            except Exception as exc:
                self._record_error_once(runtime, "system_memory_adb", f"系统内存读取失败：{exc}")
            runtime.system_memory_task = None
        if runtime.next_system_memory_at is not None and now >= runtime.next_system_memory_at:
            runtime.next_system_memory_at = _next_capture_at(runtime.next_system_memory_at, now, interval)
            if runtime.system_memory_task is None:
                runtime.system_memory_task = self._spawn(runtime, self._capture_system_memory(runtime.request.serial))
        result = runtime.system_memory_result
        if result is None or now - runtime.system_memory_updated_monotonic > max(30, interval * 3):
            result = SystemMemorySample()
        statuses["system_memory"] = "ok" if result.memory_used_pct is not None else "unavailable"
        return result

    def _update_process_memory(
        self, runtime: RuntimeSession, process_sets: list[list[ProcessSample]], statuses: dict[str, str]
    ) -> tuple[int | None, int | None, int | None]:
        now = time.monotonic()
        interval = runtime.request.memory_interval_ms / 1000
        detail_interval = interval * MEMORY_DETAIL_INTERVAL_FACTOR
        if runtime.memory_task is not None and runtime.memory_task.done():
            try:
                runtime.memory_result = runtime.memory_task.result()
                runtime.memory_updated_monotonic = now
                processes = runtime.memory_result[3]
                # Keep one consistent per-process RSS series. Detailed RSS is retained
                # in the existing aggregate and in historical process rows.
                process_sets.append([replace(item, rss_kb=None) for item in processes
                                     if item.pss_kb is not None or item.uss_kb is not None])
                statuses["memory"] = "ok"
                if not any(item.uss_kb is not None for item in processes):
                    self._record_error_once(runtime, "uss_unavailable", "当前设备未提供应用 USS 明细；整机 PSS 采样不受影响。")
            except Exception as exc:
                self._record_error_once(runtime, "memory_adb", f"内存采样失败：{exc}")
            runtime.memory_task = None
        if runtime.process_rss_task is not None and runtime.process_rss_task.done():
            try:
                process_sets.append(runtime.process_rss_task.result())
                statuses["process_rss"] = "ok"
            except Exception as exc:
                statuses["process_rss"] = "unavailable"
                self._record_error_once(runtime, "process_rss_unavailable", f"全进程 RSS 采集失败：{exc}")
            runtime.process_rss_task = None
        if runtime.next_memory_at is not None and now >= runtime.next_memory_at:
            runtime.next_memory_at = _next_capture_at(runtime.next_memory_at, now, detail_interval)
            if runtime.memory_task is None:
                runtime.memory_task = self._spawn(runtime, self._capture_memory(runtime))
        if runtime.next_process_rss_at is not None and now >= runtime.next_process_rss_at:
            runtime.next_process_rss_at = _next_capture_at(runtime.next_process_rss_at, now, interval)
            if runtime.process_rss_task is None:
                runtime.process_rss_task = self._spawn(runtime, self._capture_process_rss(runtime.request.serial))
        # Retain the snapshot through the next scheduled refresh plus one main-loop tick.
        max_age = max(30, detail_interval + runtime.request.interval_ms / 1000)
        if runtime.memory_result is not None and now - runtime.memory_updated_monotonic <= max_age:
            pss, rss, total_ram, _ = runtime.memory_result
            return pss, rss, total_ram
        return None, None, None

    async def _capture_process_rss(self, serial: str) -> list[ProcessSample]:
        output = await run_adb("shell", "ps", "-A", "-o", "PID,RSS,NAME", serial=serial, timeout_seconds=5)
        processes = parse_process_rss(output)
        if not processes:
            raise AdbError("设备未返回可用的 ps RSS 进程列表")
        return processes

    async def _capture_system_memory(self, serial: str) -> SystemMemorySample:
        output = await run_adb("shell", "cat", "/proc/meminfo", serial=serial, timeout_seconds=5)
        return parse_proc_meminfo(output)

    async def _capture_memory(self, runtime: RuntimeSession) -> tuple[int | None, int | None, int | None, list[ProcessSample]]:
        # 内存已异步化，超时放宽到 15s（部分车机全量 meminfo 在负载下可达 8s+）；
        # worker 独立运行，不阻塞主采样循环。
        # --local 不回调各应用进程；详细表中的 Private Dirty + Private Clean
        # 可计算 USS，同时仍保留整机 PSS 汇总。实测耗时与原命令接近。
        if runtime.memory_detail_supported is False:
            output = await run_adb("shell", "dumpsys", "meminfo", serial=runtime.request.serial, timeout_seconds=15)
            return parse_meminfo(output)
        try:
            output = await run_adb(
                "shell", "dumpsys", "meminfo", "-a", "--local",
                serial=runtime.request.serial,
                timeout_seconds=15,
            )
            parsed = parse_meminfo(output)
            if parsed[0] is not None:
                runtime.memory_detail_supported = True
                return parsed
        except AdbError:
            if runtime.memory_detail_supported is True:
                raise
        # 旧系统或 OEM 不支持详细本地模式时只探测一次，之后沿用原 PSS 命令。
        runtime.memory_detail_supported = False
        output = await run_adb("shell", "dumpsys", "meminfo", serial=runtime.request.serial, timeout_seconds=15)
        return parse_meminfo(output)
    async def _capture_fps(self, runtime: RuntimeSession, frame_output: list[str] | None = None) -> FrameStats | None:
        """按版本与可用性自动选择逐帧数据源，全部失败时回退 SF --latency。"""
        package = runtime.foreground_package
        per_frame = await capture_frame_metrics(runtime.request.serial, package, runtime.sdk_version, runtime.frame_source_cooldowns,
                                                on_framestats=frame_output.append if frame_output is not None else None)
        if per_frame is not None:
            self._switch_frame_source(runtime, per_frame.source)
            return per_frame
        self._switch_frame_source(runtime, FRAME_SOURCE_SF_LATENCY)
        if runtime.sdk_version is None or runtime.sdk_version >= 24:
            self._record_error_once(runtime, "frame_perframe_unavailable", "逐帧数据源（FrameTimeline / framestats）不可用或暂未产生数据，已回退为 SurfaceFlinger layer 呈现节奏采样。")
        return await self._capture_sf_latency_fallback(runtime, package)

    def _switch_frame_source(self, runtime: RuntimeSession, source: str) -> None:
        if runtime.active_frame_source == source:
            return
        previous = runtime.active_frame_source
        runtime.active_frame_source = source
        detail = f"帧率数据源切换为 {SOURCE_LABELS.get(source, source)}"
        if previous:
            detail += f"（原：{SOURCE_LABELS.get(previous, previous)}）"
        runtime.writer.add_event("info", "frame_source_switch", detail)

    async def _capture_sf_latency_fallback(self, runtime: RuntimeSession, foreground_package: str | None = None) -> FrameStats | None:
        if runtime.request.surface_layer is None:
            if foreground_package is None:
                layers, foreground_package = await asyncio.gather(
                    list_surface_layers(runtime.request.serial),
                    get_foreground_package(runtime.request.serial),
                )
            else:
                layers = await list_surface_layers(runtime.request.serial)
            candidate = choose_surface_layer(layers, foreground_package)
            if candidate is None:
                raise AdbError("未找到可用的 SurfaceFlinger layer")
            if runtime.selected_surface_layer != candidate:
                previous = runtime.selected_surface_layer
                runtime.selected_surface_layer = candidate
                detail = f"自动跟踪前台应用 layer：{candidate}"
                if previous:
                    detail += f"（已替换：{previous}）"
                runtime.writer.add_event("info", "fps_auto_layer_switch", detail)
        elif runtime.selected_surface_layer is None:
            runtime.selected_surface_layer = runtime.request.surface_layer

        output = await run_adb(
            "shell",
            "dumpsys",
            "SurfaceFlinger",
            "--latency",
            # ADB joins the arguments again for the device's shell.
            shlex.quote(runtime.selected_surface_layer),
            serial=runtime.request.serial,
            timeout_seconds=7,
        )
        stats = parse_surface_latency_stats(output)
        if stats is not None:
            stats.layer = runtime.selected_surface_layer
        return stats

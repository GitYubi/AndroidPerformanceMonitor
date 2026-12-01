"""Read-only QNX performance sampling through project-specific SSH connections."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import csv
from io import StringIO
import json
import logging
import os
from pathlib import Path
import re
import shlex
import sqlite3
import time
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .adb import AdbError, list_devices, run_adb, run_cli
from .models import StartSessionRequest
from .ui_images import PROJECT_ID

router = APIRouter(prefix="/api/qnx", tags=["QNX 性能监控"])
GPU_PERIOD = 15
SYSPROFILER_PERIOD = 30
DEFAULT_PROFILES_PATH = Path(__file__).resolve().parents[1] / "config/qnx-profiles.local.json"
CPU_MEM_COMMAND = """printf '__ACPM_CPU__\\n'
LC_ALL=C top -b -i 2 -D 1
printf '__ACPM_MEM__\\n'
LC_ALL=C showmem -s
"""
PROCESS_COMMAND = """LC_ALL=C hogs -i 2 -s 1 -l 80
printf '__ACPM_PROCESS_MEM__\\n'
LC_ALL=C showmem
"""
GPU_COMMAND = """printf '__ACPM_GPU__\\n'
date +%s
{ LC_ALL=C slog2info -b KGSL,kgsl -f; printf '__ACPM_GPU_RC__ %s\\n' "$?"; } |
    awk '/^__ACPM_GPU_RC__/ { print; next } tolower($0) ~ /busy|utilization|utilisation/ { print }' |
    tail -n 200
"""
SYSPROFILER_COMMAND = """ulimit -c 0 || exit 1
work=$(mktemp -d /var/log/acpm-gpu.XXXXXX) || exit 1
trap 'rm -rf "$work"' 0
trap 'exit 130' HUP INT TERM
cd "$work" || exit 1
# The B31CS-C09 firmware runs one GPU profiler at a time.
sample_gpu() {
    printf '__ACPM_GPU_DEVICE__ %s\\n' "$1"
    mkdir "$1" || return 1
    LC_ALL=C /mnt/bin/sysprofiler_app "$2" --live --total-time 2 --dir "$work/$1" --log 1 2>&1
    printf '__ACPM_GPU_RC__ %s\\n' "$?"
}
sample_gpu GPU0 --gpu
sample_gpu GPU1 --gpu1
"""
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
CPU_LINE = re.compile(r"^CPU states:\s*(.+)$", re.M)
CPU_FIELD = re.compile(r"(\d+(?:\.\d+)?)%\s*(idle|user|kernel)\b")
SYSRAM = re.compile(r"^\s*sysram[ \t]+(\d+)[ \t]+(\d+)[ \t]+(\d+)\s*$", re.M)
MEM_HEADER = re.compile(r"^\s*Mem[ \t]+Total\(KB\)[ \t]+Used\(KB\)[ \t]+Free\(KB\)", re.M | re.I)
GPU_LINE = re.compile(r"^(\d+\.\d+)\s+kgsl(?:\.[\w.]+)?\s+\S+\s+\d+\s+(.+)$", re.I)
GPU_LABEL = re.compile(r"\|gpu(\d+)\|", re.I)
GPU_METRIC = re.compile(
    r"^(?:(GPU(?:[ _-]?\d+)?)\s+)?(?:busy(?:\s+percent)?|utili[sz]ation)\s*[:=]\s*(\d+(?:\.\d+)?)\s*%(?!\w)",
    re.I,
)
PROFILER_AVERAGE = re.compile(
    r"^\s*(GPU1?) Utilization\s*\|\s*\d+(?:\.\d+)?\s*\|\s*(\d+(?:\.\d+)?)\s*\|",
    re.M,
)


class QnxProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transport: Literal["adb_ssh", "ssh"]
    host: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}$")
    port: int = Field(default=22, ge=1, le=65535)
    username: str = Field(pattern=r"^[a-zA-Z_][a-zA-Z0-9_.-]{0,63}$")
    identity_file: str | None = Field(default=None, min_length=1, max_length=512)
    known_hosts_file: str | None = Field(default=None, min_length=1, max_length=512)
    host_key_check: Literal["strict", "skip"] = "strict"
    gpu_source: Literal["kgsl_logs", "sysprofiler"] = "kgsl_logs"

    @field_validator("identity_file", "known_hosts_file")
    @classmethod
    def safe_path(cls, value: str | None) -> str | None:
        if value is not None and (value.startswith("-") or any(c in value for c in '\r\n\x00"')):
            raise ValueError("SSH 文件路径含非法字符")
        return value

    @model_validator(mode="after")
    def validate_bridge(self):
        if self.transport == "adb_ssh":
            if not self.identity_file or not self.identity_file.startswith("/"):
                raise ValueError("ADB 转 SSH 的 identity_file 必须是车机内绝对路径")
            if self.known_hosts_file and not self.known_hosts_file.startswith("/"):
                raise ValueError("ADB 转 SSH 的 known_hosts_file 必须是车机内绝对路径")
        if self.host_key_check == "skip" and self.transport != "adb_ssh":
            raise ValueError("直接 SSH 必须核验主机密钥")
        return self

    def command(self, remote: str) -> list[str]:
        args = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4", "-o", "LogLevel=ERROR",
                "-o", f"StrictHostKeyChecking={'yes' if self.host_key_check == 'strict' else 'no'}"]
        if self.host_key_check == "skip":
            args += ["-o", "UserKnownHostsFile=/dev/null"]
        elif self.known_hosts_file:
            args += ["-o", f'UserKnownHostsFile="{self.known_hosts_file}"']
        if self.identity_file:
            args += ["-i", self.identity_file, "-o", "IdentitiesOnly=yes"]
        return [*args, "-p", str(self.port), f"{self.username}@{self.host}", remote]


class QnxRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str = Field(pattern=PROJECT_ID)
    serial: str | None = Field(default=None, min_length=1, max_length=128)
    interval_seconds: int = Field(default=5, ge=3, le=30)
    duration_minutes: int = Field(default=15, ge=1, le=60)

    @field_validator("serial")
    @classmethod
    def safe_serial(cls, value: str | None) -> str | None:
        return StartSessionRequest.serial_is_safe(value) if value is not None else None


def parse_cpu(output: str) -> float | None:
    frames = CPU_LINE.findall(ANSI.sub("", output))
    if not frames:
        return None
    fields = {name: float(value) for value, name in CPU_FIELD.findall(frames[-1])}
    if any(value > 100 for value in fields.values()):
        return None
    if "idle" in fields:
        return round(100 - fields["idle"], 2)
    if "user" in fields and "kernel" in fields:
        busy = fields["user"] + fields["kernel"]
        return round(busy, 2) if busy <= 100 else None
    return None


def parse_sysram(output: str) -> dict[str, int] | None:
    row = SYSRAM.search(output)
    if not row or not MEM_HEADER.search(output):
        return None
    total, used, free = map(int, row.groups())
    if total <= 0 or used + free != total:
        return None
    return {"total_kib": total, "used_kib": used, "free_kib": free}


def parse_gpu(output: str) -> tuple[dict[str, float], str]:
    clock, _, logs = output.strip().partition("\n")
    if not clock.isdecimal() or "__ACPM_GPU_RC__ 0" not in logs.splitlines():
        return {}, "KGSL 日志读取失败"
    now = int(clock)
    samples: dict[str, tuple[float, float]] = {}
    for line in logs.splitlines():
        entry = GPU_LINE.fullmatch(line.strip())
        if not entry:
            continue
        stamp, data = float(entry[1]), entry[2]
        if not now - GPU_PERIOD <= stamp <= now + 2:
            continue
        label = GPU_LABEL.search(data)
        message = data.split("]:", 1)[-1].strip()
        metric = GPU_METRIC.match(message)
        if not metric or (not metric[1] and not label) or float(metric[2]) > 100:
            continue
        gpu = f"GPU{label[1]}" if label and (not metric[1] or metric[1].upper() == "GPU") else metric[1]
        gpu = re.sub(r"[ _-]", "", gpu).upper()
        if gpu not in samples or stamp >= samples[gpu][0]:
            samples[gpu] = stamp, float(metric[2])
    if not samples:
        return {}, "KGSL 未提供近期 GPU 利用率样本"
    return {gpu: value for gpu, (_, value) in samples.items()}, "已采集"


def parse_sysprofiler_gpu(output: str) -> tuple[dict[str, float], str]:
    values = {}
    for device, block in re.findall(r"^__ACPM_GPU_DEVICE__ (GPU[01])\s*\n(.*?)(?=^__ACPM_GPU_DEVICE__|\Z)",
                                    ANSI.sub("", output), re.M | re.S):
        if "__ACPM_GPU_RC__ 0" not in block.splitlines():
            continue
        row = PROFILER_AVERAGE.search(block)
        expected = "GPU" if device == "GPU0" else "GPU1"
        if row and row[1] == expected and (value := float(row[2])) <= 100:
            values[device] = value
    missing = [device for device in ("GPU0", "GPU1") if device not in values]
    return values, "Sysprofiler 未取得 " + "、".join(missing) + " 利用率" if missing else "已采集"


async def run_qnx(profile: QnxProfile, serial: str | None, remote: str, timeout: int = 9) -> str:
    command = profile.command(remote)
    if profile.transport == "adb_ssh":
        return await run_adb("shell", shlex.join(command), serial=serial, timeout_seconds=timeout)
    return await run_cli(command, label="QNX SSH", timeout_seconds=timeout)


async def read_qnx(profile: QnxProfile, serial: str | None, include_gpu: bool) -> dict:
    output = await run_qnx(profile, serial, CPU_MEM_COMMAND + (GPU_COMMAND if include_gpu else ""))
    _, _, output = output.partition("__ACPM_CPU__")
    cpu, _, output = output.partition("__ACPM_MEM__")
    memory, _, gpu = output.partition("__ACPM_GPU__")
    gpu_values, gpu_status = parse_gpu(gpu) if include_gpu else ({}, None)
    point = {"cpu_pct": parse_cpu(cpu), "memory": parse_sysram(memory), "gpu": gpu_values, "gpu_status": gpu_status}
    if point["cpu_pct"] is None and point["memory"] is None:
        point["error"] = "QNX 未返回可识别的 top 或 showmem 数据"
    return point


def parse_processes(output: str) -> dict:
    cpu, _, memory = output.partition("__ACPM_PROCESS_MEM__")
    frames = re.split(r"\r?\n[ \t]*\r?\n", cpu.strip())
    cpu_rows = []
    for line in (frames[-1] if len(frames) > 1 else "").splitlines():
        row = re.fullmatch(r"\s*(\d+)\s+(.+?)\s+(\d+)\s+\d+%\s+\d+%\s+\S+\s+\S+\s*", line)
        if row and int(row[1]) > 1 and row[2] != "[idle]":
            cpu_rows.append({"pid": int(row[1]), "name": row[2], "value": int(row[3]) / 10})
    memory_rows = []
    total_column = None
    for line in memory.splitlines():
        fields = [field.strip() for field in line.split("|")]
        if "Total mem (KB)" in fields and fields[:2] == ["name", "pid"]:
            total_column = fields.index("Total mem (KB)")
        elif total_column is not None and len(fields) > total_column and fields[1].isdigit():
            value = fields[total_column]
            if value.isdecimal() or value == "0(bytes)":
                memory_rows.append({"pid": int(fields[1]), "name": fields[0],
                                    "value": 0 if value == "0(bytes)" else int(value)})
    return {"sample_kind": "process", "cpu": cpu_rows, "sysram": memory_rows}


async def capture_qnx(profile: QnxProfile, serial: str | None, interval: int, deadline: float,
                      stop: asyncio.Event, save, *, rankings: bool = False) -> None:
    async def periodic(period: int, capture) -> None:
        while not stop.is_set() and (started := time.monotonic()) < deadline:
            save(await capture(started))
            delay = min(started + period, deadline) - time.monotonic()
            if delay > 0:
                try:
                    await asyncio.wait_for(stop.wait(), delay)
                except TimeoutError:
                    pass

    next_gpu = 0.

    async def system(started: float) -> dict:
        nonlocal next_gpu
        include_gpu = profile.gpu_source == "kgsl_logs" and started >= next_gpu
        if include_gpu:
            next_gpu = started + GPU_PERIOD
        try:
            return await read_qnx(profile, serial, include_gpu)
        except AdbError as exc:
            return {"cpu_pct": None, "memory": None, "gpu": {}, "gpu_status": None,
                    "error": f"采集失败：{str(exc)[:350]}"}

    async def gpu(_started: float) -> dict:
        try:
            values, status = parse_sysprofiler_gpu(await run_qnx(profile, serial, SYSPROFILER_COMMAND, timeout=24))
        except AdbError as exc:
            values, status = {}, f"Sysprofiler 采集失败：{str(exc)[:240]}"
        return {"sample_kind": "gpu", "cpu_pct": None, "memory": None, "gpu": values, "gpu_status": status}

    async def processes(_started: float) -> dict:
        try:
            return parse_processes(await run_qnx(profile, serial, PROCESS_COMMAND))
        except AdbError as exc:
            return {"sample_kind": "process", "error": f"QNX 进程采集失败：{str(exc)[:240]}"}

    workers = [asyncio.create_task(periodic(interval, system))]
    if profile.gpu_source == "sysprofiler":
        workers.append(asyncio.create_task(periodic(SYSPROFILER_PERIOD, gpu)))
    if rankings:
        workers.append(asyncio.create_task(periodic(15, processes)))
    try:
        await asyncio.gather(*workers)
    finally:
        for task in workers:
            if not task.done():
                task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


class QnxMonitor:
    def __init__(self, root: Path):
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / "monitor.db"
        self.profiles_path = Path(os.environ.get("ACPM_QNX_PROFILES", str(DEFAULT_PROFILES_PATH)))
        self.task: asyncio.Task | None = None
        self.run_id: str | None = None
        self.project_id: str | None = None
        self.attached_project: str | None = None
        self.last_sample_ms = 0
        self.stop_event = asyncio.Event()
        self.lock = asyncio.Lock()
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS run (
                    id TEXT PRIMARY KEY, serial TEXT NOT NULL, state TEXT NOT NULL,
                    started_at_ms INTEGER NOT NULL, interval_seconds INTEGER NOT NULL, duration_minutes INTEGER NOT NULL,
                    project_id TEXT NOT NULL DEFAULT 'default'
                );
                CREATE TABLE IF NOT EXISTS sample (
                    run_id TEXT NOT NULL, ts_ms INTEGER NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY (run_id, ts_ms)
                );
                UPDATE run SET state='interrupted' WHERE state='running';
            """)
            if "project_id" not in {row[1] for row in db.execute("PRAGMA table_info(run)")}:
                db.execute("ALTER TABLE run ADD COLUMN project_id TEXT NOT NULL DEFAULT 'default'")

    def profile(self, project_id: str) -> QnxProfile | None:
        try:
            data = json.loads(self.profiles_path.read_text(encoding="utf-8"))
            if data["version"] != 1 or not isinstance(data["profiles"], dict):
                raise ValueError("invalid config")
            profile = data["profiles"].get(project_id)
            return QnxProfile.model_validate(profile) if profile is not None else None
        except FileNotFoundError:
            return None
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise HTTPException(409, "QNX 项目配置无效，请核对配置文件和字段") from exc

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def runs(self, project_id: str) -> list[dict]:
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM run WHERE project_id=? ORDER BY started_at_ms DESC LIMIT 30", (project_id,),
            )]

    @property
    def active_project(self) -> str | None:
        return self.attached_project or (self.project_id if self.task and not self.task.done() else None)

    async def attach(self, project_id: str) -> QnxProfile:
        async with self.lock:
            if self.active_project:
                raise ValueError("已有 QNX 采集任务运行中")
            profile = self.profile(project_id)
            if profile is None:
                raise ValueError("当前项目尚未配置 QNX 登录方式")
            self.attached_project = project_id
            return profile

    def detail(self, run_id: str, *, limit: int) -> dict:
        with self.connect() as db:
            run = db.execute("SELECT * FROM run WHERE id=?", (run_id,)).fetchone()
            if run is None:
                raise HTTPException(404, "未找到 QNX 采集任务")
            rows = db.execute(
                "SELECT ts_ms,payload FROM sample WHERE run_id=? ORDER BY ts_ms DESC LIMIT ?", (run_id, limit)
            ).fetchall()
        return {**dict(run), "points": [{"ts_ms": row[0], **json.loads(row[1])} for row in reversed(rows)]}

    async def start(self, config: QnxRequest) -> dict:
        async with self.lock:
            if self.active_project:
                raise HTTPException(409, "已有 QNX 采集任务运行中")
            profile = self.profile(config.project_id)
            if profile is None:
                raise HTTPException(409, "当前项目尚未配置 QNX 登录方式")
            if profile.transport == "adb_ssh":
                if not config.serial or not any(d.serial == config.serial and d.state == "device" for d in await list_devices()):
                    raise HTTPException(409, "请选择已授权的 Android ADB 设备")
            elif config.serial is not None:
                raise HTTPException(400, "直接 SSH 项目无需选择 Android ADB 设备")
            run_id = uuid4().hex
            with self.connect() as db:
                db.execute("INSERT INTO run VALUES (?,?,?,?,?,?,?)", (
                    run_id, config.serial or profile.host, "running", time.time_ns() // 1_000_000,
                    config.interval_seconds, config.duration_minutes, config.project_id,
                ))
            self.run_id = run_id
            self.project_id = config.project_id
            self.stop_event = asyncio.Event()
            self.task = asyncio.create_task(self.collect(run_id, config, profile), name=f"qnx-{run_id}")
            return self.detail(run_id, limit=1)

    async def collect(self, run_id: str, config: QnxRequest, profile: QnxProfile) -> None:
        state = "completed"
        deadline = time.monotonic() + config.duration_minutes * 60
        try:
            await capture_qnx(profile, config.serial, config.interval_seconds, deadline, self.stop_event,
                              lambda point: self.save_point(run_id, point))
            if self.stop_event.is_set():
                state = "stopped"
        except asyncio.CancelledError:
            state = "interrupted"
            raise
        except Exception:
            state = "failed"
            logging.getLogger(__name__).exception("QNX sampling failed")
        finally:
            self.stop_event.set()
            with self.connect() as db:
                db.execute("UPDATE run SET state=? WHERE id=?", (state, run_id))

    def save_point(self, run_id: str, point: dict) -> None:
        self.last_sample_ms = max(self.last_sample_ms + 1, time.time_ns() // 1_000_000)
        with self.connect() as db:
            db.execute("INSERT INTO sample VALUES (?,?,?)",
                       (run_id, self.last_sample_ms, json.dumps(point, ensure_ascii=False)))

    async def stop(self, run_id: str) -> dict:
        async with self.lock:
            if self.run_id == run_id and self.task:
                self.stop_event.set()
                await self.task
            return self.detail(run_id, limit=1500)

    async def close(self) -> None:
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            with self.connect() as db:
                db.execute("UPDATE run SET state='interrupted' WHERE id=? AND state='running'", (self.run_id,))


def require_project(request: Request, project_id: str) -> None:
    try:
        request.app.state.ui.store.images.require_project(project_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/projects/{project_id}")
def project_connection(project_id: str, request: Request):
    require_project(request, project_id)
    monitor = request.app.state.qnx
    result = {"transport": None, "active_project_id": monitor.active_project}
    try:
        profile = monitor.profile(project_id)
    except HTTPException as exc:
        return {**result, "config_error": exc.detail}
    return {**result, "transport": profile.transport, "gpu_source": profile.gpu_source} if profile else result


@router.get("/runs")
def list_runs(project_id: str, request: Request):
    require_project(request, project_id)
    return request.app.state.qnx.runs(project_id)


@router.post("/runs", status_code=201)
async def start_run(config: QnxRequest, request: Request):
    try:
        async with request.app.state.ui.lock:
            require_project(request, config.project_id)
            return await request.app.state.qnx.start(config)
    except AdbError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/runs/{run_id}")
def read_run(run_id: str, request: Request):
    return request.app.state.qnx.detail(run_id, limit=1500)


@router.post("/runs/{run_id}/stop")
async def stop_run(run_id: str, request: Request):
    return await request.app.state.qnx.stop(run_id)


@router.get("/runs/{run_id}/csv")
def download_csv(run_id: str, request: Request):
    run = request.app.state.qnx.detail(run_id, limit=-1)
    keys = sorted({key for sample in run["points"] for key in sample["gpu"]}) or ["GPU"]
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(["timestamp_ms", "cpu_pct", "sysram_total_kib", "sysram_used_kib", "sysram_free_kib",
                     *keys, "gpu_status", "error", "sample_kind"])
    for point in run["points"]:
        memory = point["memory"] or {}
        writer.writerow([point["ts_ms"], point["cpu_pct"], memory.get("total_kib"), memory.get("used_kib"),
                         memory.get("free_kib"), *(point["gpu"].get(key) for key in keys),
                         point["gpu_status"], point.get("error"), point.get("sample_kind", "system")])
    return Response(output.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="qnx-{run_id}.csv"'})

import asyncio
from contextlib import closing
import json
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import main, monitor, qnx_performance as qnx
from app.adb import AdbError, AdbDevice
from app.models import SamplePayload
from app.ui_images import UIImages


def project_setup(tmp_path, monkeypatch):
    images = UIImages(tmp_path, tmp_path / "ui.db")
    project = images.create_project("B31CS-C09")["id"]
    other = images.create_project("其他项目")["id"]
    profiles = tmp_path / "profiles.json"
    profiles.write_text(json.dumps({"version": 1, "profiles": {project: {
        "transport": "adb_ssh", "host": "192.0.2.1", "username": "root", "identity_file": "/etc/qnx.key",
    }}}))
    monkeypatch.setenv("ACPM_QNX_PROFILES", str(profiles))
    return SimpleNamespace(lock=asyncio.Lock(), store=SimpleNamespace(images=images)), project, other


def test_cpu_uses_last_frame_and_sysram_excludes_carveouts():
    cpu = "\x1b[HCPU states: 97.8% user, 1.8% kernel\x1b[K\nCPU states: 13.7% user, 1.5% kernel"
    assert qnx.parse_cpu(cpu) == 15.2
    assert qnx.parse_cpu("CPU states: 67.3% idle, 29.9% user, 2.7% kernel") == 32.7
    assert qnx.parse_cpu("CPU states: 13.7% user") is None
    memory = "Mem\tTotal(KB)\tUsed(KB)\tFree(KB)\n sysram 28680672 10665432 18015240\n pmem 100 40 60"
    assert qnx.parse_sysram(memory) == {"total_kib": 28680672, "used_kib": 10665432, "free_kib": 18015240}
    assert qnx.parse_sysram(memory.replace("18015240", "18015241")) is None
    assert qnx.parse_sysram(memory.replace("KB", "MB")) is None


def test_gpu_uses_only_fresh_explicit_percentages_from_kgsl():
    def line(stamp, message):
        return f"{stamp} kgsl.225333..0 kgsl 2544 {message}"
    result, _ = qnx.parse_gpu("\n".join([
        "1795586665",
        line("1795586620.000", "GPU2 busy: 43%"),
        line("1795586661.000", "GPU1 busy: 42.5%"),
        line("1795586662.022", "[Adreno-RGS|gpu0|DEBUG]: BUSY=0%"),
        line("1795586663.010", "GPU busy timeout: 99%"),
        line("1795586664.000", "GPU1 utilisation: 57%"),
        line("1795586664.200", "GPU2 busy: 111%"),
        "__ACPM_GPU_RC__ 0",
    ]))
    assert result == {"GPU0": 0, "GPU1": 57}
    assert qnx.parse_gpu("1795586665\n__ACPM_GPU_RC__ 0") == ({}, "KGSL 未提供近期 GPU 利用率样本")
    assert qnx.parse_gpu("1795586665\n__ACPM_GPU_RC__ 1") == ({}, "KGSL 日志读取失败")


def test_processes_use_last_cpu_interval_and_named_sysram_column():
    result = qnx.parse_processes(
        "PID NAME MSEC PIDS SYS MEMORY\r\n31 app 800 80% 50% 100K 1%\r\n\r\n"
        "PID NAME MSEC PIDS SYS MEMORY\r\n12 [idle] 1000 50% 40% 0 0%\r\n"
        "1 procnto 900 25% 10% 999K 0%\r\n31 app 1230 60% 15% 100K 1%\r\n"
        "__ACPM_PROCESS_MEM__\nname | pid | AS (KB) | Total mem (KB) | Private (KB)\n"
        " app | 31 | 204800 | 12500 | 6000\n broken | 35 | 200 | unavailable | 20\n"
    )
    assert result["cpu"] == [{"pid": 31, "name": "app", "value": 123.0}]
    assert result["sysram"] == [{"pid": 31, "name": "app", "value": 12500}]


def test_sysprofiler_parses_each_successful_gpu_average_and_preserves_zero():
    output = (
        "__ACPM_GPU_DEVICE__ GPU0\n"
        "GPU GPUBusBusy% | 7.88 | 7.90 | 7.91 |\n"
        "GPU Utilization | 5.03 | 5.06 | 5.07 |\n"
        "__ACPM_GPU_RC__ 0\n"
        "__ACPM_GPU_DEVICE__ GPU1\n"
        "GPU1 Utilization | 0.00 | 0.00 | 0.00 |\n"
        "__ACPM_GPU_RC__ 0\n"
    )
    assert qnx.parse_sysprofiler_gpu(output) == ({"GPU0": 5.06, "GPU1": 0.0}, "已采集")
    failed = output.rstrip().rsplit(" ", 1)[0] + " 139\n"
    values, status = qnx.parse_sysprofiler_gpu(failed)
    assert values == {"GPU0": 5.06} and "GPU1" in status
    assert qnx.parse_sysprofiler_gpu(output.replace("5.06", "101.0"))[0] == {"GPU1": 0.0}


def test_profiler_runs_independently_and_failure_keeps_cpu_memory(tmp_path, monkeypatch):
    _, project, _ = project_setup(tmp_path, monkeypatch)
    manager = qnx.QnxMonitor(tmp_path)
    manager.profiles_path.write_text(json.dumps({"version": 1, "profiles": {project: {
        "transport": "ssh", "host": "192.0.2.23", "username": "diag", "gpu_source": "sysprofiler",
    }}}))
    cpu_mem = "__ACPM_CPU__\nCPU states: 12% user, 2% kernel\n__ACPM_MEM__\nMem Total(KB) Used(KB) Free(KB)\n sysram 1000 350 650"

    async def check():
        release = asyncio.Event()
        system_sampled = asyncio.Event()
        gpu_started = asyncio.Event()
        async def collect(profile, serial, command, timeout=9):
            if command == qnx.CPU_MEM_COMMAND:
                system_sampled.set()
                return cpu_mem
            assert command == qnx.SYSPROFILER_COMMAND and "--gpu --gpu1" not in command
            gpu_started.set()
            await release.wait()
            raise AdbError("fixture")

        monkeypatch.setattr(qnx, "run_qnx", collect)
        run = await manager.start(qnx.QnxRequest(project_id=project))
        await asyncio.wait_for(system_sampled.wait(), 1)
        point, = manager.detail(run["id"], limit=5)["points"]
        assert point["cpu_pct"] == 14 and point["memory"]["used_kib"] == 350
        await asyncio.wait_for(gpu_started.wait(), 1)
        release.set()
        points = (await manager.stop(run["id"]))["points"]
        assert points[0] == point
        assert points[1]["sample_kind"] == "gpu" and points[1]["gpu"] == {} and "fixture" in points[1]["gpu_status"]

    asyncio.run(check())


def test_session_endpoint_records_partial_samples_and_downloads_csv(tmp_path, monkeypatch):
    ui, project, other = project_setup(tmp_path, monkeypatch)
    cpu_mem = "__ACPM_CPU__\nCPU states: 10% user, 2% kernel\n__ACPM_MEM__\nMem Total(KB) Used(KB) Free(KB)\n sysram 1000 350 650"
    adb = AsyncMock(return_value=cpu_mem + "\n__ACPM_GPU__\n1795586665\n__ACPM_GPU_RC__ 0")
    monkeypatch.setattr(qnx, "run_adb", adb)
    monkeypatch.setattr(qnx, "list_devices", AsyncMock(return_value=[AdbDevice("fixture", "device")]))
    app = FastAPI()
    app.state.ui = ui
    app.state.qnx = qnx.QnxMonitor(tmp_path)
    app.include_router(qnx.router)
    with TestClient(app) as client:
        assert client.get(f"/api/qnx/projects/{other}").json()["transport"] is None
        assert client.post("/api/qnx/runs", json={"project_id": other, "serial": "fixture"}).status_code == 409
        response = client.post("/api/qnx/runs", json={"project_id": project, "serial": "fixture", "duration_minutes": 1, "interval_seconds": 3})
        assert response.status_code == 201
        endpoint = f"/api/qnx/runs/{response.json()['id']}"
        assert client.post("/api/qnx/runs", json={"project_id": project, "serial": "fixture"}).status_code == 409
        app.state.qnx.profiles_path.write_text("{")
        connection = client.get(f"/api/qnx/projects/{project}").json()
        assert connection["active_project_id"] == project and connection["config_error"]
        run = client.post(endpoint + "/stop").json()
        assert run["state"] == "stopped"
        point, = run["points"]
        assert point["cpu_pct"] == 12 and point["memory"]["used_kib"] == 350
        assert point["gpu"] == {} and "未提供" in point["gpu_status"]
        csv = client.get(endpoint + "/csv").text.splitlines()
        assert csv[0].split(",")[5:] == ["GPU", "gpu_status", "error", "sample_kind"]
        assert csv[1].split(",")[5] == ""
        assert client.get(f"/api/qnx/runs?project_id={project}").json()[0]["id"] == run["id"]
        assert client.get(f"/api/qnx/runs?project_id={other}").json() == []
        assert "root@192.0.2.1" in adb.call_args.args[1]
        adb.assert_awaited_once()
    assert qnx.QnxMonitor(tmp_path).detail(run["id"], limit=1)["state"] == "stopped"


def test_connection_error_is_recorded_as_missing_not_zero(tmp_path, monkeypatch):
    _, project, _ = project_setup(tmp_path, monkeypatch)
    manager = qnx.QnxMonitor(tmp_path)
    monkeypatch.setattr(qnx, "list_devices", AsyncMock(return_value=[AdbDevice("fixture", "device")]))
    async def check():
        attempted = asyncio.Event()

        async def offline(*args):
            attempted.set()
            raise AdbError("offline")

        monkeypatch.setattr(qnx, "read_qnx", offline)
        run = await manager.start(qnx.QnxRequest(project_id=project, serial="fixture"))
        await asyncio.wait_for(attempted.wait(), 1)
        point, = (await manager.stop(run["id"]))["points"]
        assert point["cpu_pct"] is None and point["memory"] is None and point["gpu"] == {}
        assert "offline" in point["error"]

    asyncio.run(check())


def test_direct_ssh_uses_local_client_with_strict_host_key_validation(monkeypatch):
    runner = AsyncMock(return_value="")
    monkeypatch.setattr(qnx, "run_cli", runner)
    profile = qnx.QnxProfile(transport="ssh", host="192.0.2.23", username="diag", port=2222)
    asyncio.run(qnx.read_qnx(profile, None, False))
    command, = runner.call_args.args
    assert command[0] == "ssh" and "StrictHostKeyChecking=yes" in command
    assert command[-4:-1] == ["-p", "2222", "diag@192.0.2.23"]


def test_performance_session_records_android_and_qnx_and_excludes_standalone(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DATA_ROOT", tmp_path / "data")
    monkeypatch.setenv("ACPM_QNX_PROFILES", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(main.MonkeyManager, "clean_stale_temp", AsyncMock())
    monkeypatch.setattr(monitor, "list_devices", AsyncMock(return_value=[AdbDevice("fixture", "device")]))
    monkeypatch.setattr(monitor, "get_sdk_version", AsyncMock(return_value=33))
    monkeypatch.setattr(monitor.MonitorManager, "_capture_once", AsyncMock(return_value=SamplePayload(
        ts_ms=1700000000000, cpu_total_pct=26.3, memory_used_pct=40,
    )))
    monkeypatch.setattr(monitor.MonitorManager, "_export_device_logs", AsyncMock())

    async def collect(profile, serial, command, timeout=9):
        assert profile.host == "192.0.2.23"
        if command == qnx.SYSPROFILER_COMMAND:
            return "__ACPM_GPU_DEVICE__ GPU0\nGPU Utilization | 9.5 | 10.0 | 10.5 |\n__ACPM_GPU_RC__ 0\n"
        if command == qnx.PROCESS_COMMAND:
            return (
                "PID NAME MSEC PIDS SYS MEMORY\n\n31 app 110 20% 10% 100K 1%\n"
                "32 other 20 6% 2% 200K 1%\n__ACPM_PROCESS_MEM__\n"
                "name | pid | Total mem (KB)\napp | 31 | 1234\nother | 32 | 4567\n"
            )
        assert command == qnx.CPU_MEM_COMMAND
        return "__ACPM_CPU__\nCPU states: 5% user, 3% kernel\n__ACPM_MEM__\nMem Total(KB) Used(KB) Free(KB)\n sysram 1000 350 650"

    monkeypatch.setattr(qnx, "run_qnx", collect)
    with TestClient(main.app) as client:
        project = client.post("/api/ui/projects", json={"name": "B31CS-C09"}).json()["id"]
        client.app.state.qnx.profiles_path.write_text(json.dumps({"version": 1, "profiles": {project: {
            "transport": "ssh", "host": "192.0.2.23", "username": "diag", "gpu_source": "sysprofiler",
        }}}))
        request = {"serial": "fixture", "project_id": project, "metrics": {"cpu": True, "memory": True, "fps": False}}
        android = client.post("/api/sessions", json=request)
        assert android.status_code == 201
        android_id = android.json()["session_id"]
        android_endpoint = f"/api/sessions/{android_id}"
        assert "qnx" not in android.json()["enabled_metrics"]
        assert client.get(android_endpoint + "/qnx").json() == {"points": [], "processes": []}
        assert client.post(android_endpoint + "/stop").status_code == 200
        android_db = client.app.state.manager.store.database_path(android_id)
        with closing(sqlite3.connect(android_db)) as db:
            db.execute("DROP TABLE qnx_sample")
            db.commit()
        assert client.get(android_endpoint + "/qnx").json() == {"points": [], "processes": []}
        request["metrics"]["qnx"] = True
        response = client.post("/api/sessions", json=request)
        assert response.status_code == 201
        assert response.json()["enabled_metrics"]["qnx"]
        endpoint = f"/api/sessions/{response.json()['session_id']}"
        assert client.post("/api/qnx/runs", json={"project_id": project}).status_code == 409
        for _ in range(30):
            data = client.get(endpoint + "/qnx").json()
            if len(data["points"]) == 2 and data["processes"]:
                break
            time.sleep(0.02)
        system, gpu = data["points"]
        assert system["cpu_pct"] == 8 and system["memory"]["used_kib"] == 350
        assert gpu["sample_kind"] == "gpu" and gpu["gpu"] == {"GPU0": 10.0}
        assert data["processes"][0]["process_name"] == "app" and data["processes"][0]["average"] == 11
        memory = client.get(endpoint + "/qnx?metric=sysram").json()["processes"]
        assert memory[0]["process_name"] == "other" and memory[0]["peak"] == 4567
        assert client.get(endpoint + "/series").json()["points"][0]["cpu_total_pct"] == 26.3
        assert client.post(endpoint + "/stop").json()["state"] == "stopped"
        assert client.get(endpoint + "/qnx?full=true").json() == data
        assert client.app.state.qnx.active_project is None

        direct = client.post("/api/sessions", json={"project_id": project, "metrics": {
            "cpu": False, "memory": False, "fps": False, "qnx": True,
        }})
        assert direct.status_code == 201 and direct.json()["serial"] == "192.0.2.23"
        direct_endpoint = f"/api/sessions/{direct.json()['session_id']}"
        assert client.post(direct_endpoint + "/stop").json()["state"] == "stopped"


def test_project_deletion_preserves_other_qnx_records_and_checks_active_run(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DATA_ROOT", tmp_path / "data")
    monkeypatch.setenv("ACPM_QNX_PROFILES", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(qnx, "read_qnx", AsyncMock(return_value={
        "cpu_pct": 10, "memory": None, "gpu": {}, "gpu_status": "未采集",
    }))
    with TestClient(main.app) as client:
        project = client.post("/api/ui/projects", json={"name": "B31CS-C09"}).json()["id"]
        other = client.post("/api/ui/projects", json={"name": "其他车型"}).json()["id"]
        client.app.state.qnx.profiles_path.write_text(json.dumps({"version": 1, "profiles": {
            project: {"transport": "ssh", "host": "192.0.2.1", "username": "diag"},
            other: {"transport": "ssh", "host": "192.0.2.2", "username": "diag"},
        }}))
        other_run = client.post("/api/qnx/runs", json={"project_id": other}).json()["id"]
        assert client.post(f"/api/qnx/runs/{other_run}/stop").status_code == 200
        run = client.post("/api/qnx/runs", json={"project_id": project}).json()["id"]
        delete = f"/api/ui/projects/{project}/delete"
        assert client.post(delete).status_code == 409
        assert len(client.post(f"/api/qnx/runs/{run}/stop").json()["points"]) == 1
        assert client.post(delete).json()["deleted"]
        assert client.get(f"/api/qnx/runs/{run}").status_code == 404
        assert client.get(f"/api/qnx/runs/{other_run}").status_code == 200

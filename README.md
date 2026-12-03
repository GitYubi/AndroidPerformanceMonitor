# Android 车机性能监测工具

这是一个**在测试主机本地运行**的前后端分离性能采集工具。它通过已授权的 ADB 连接 Android 车机，最长连续采样 60 分钟，可分别开启 CPU、Memory 和帧率模块，把原始会话数据存为本机 SQLite 文件；并在测试结束时自动导出车机 ANR / Crash / Tombstone 日志。前端提供实时曲线、平均值与峰值汇总、进程排行、采样倒计时、历史会话查看与 CSV 导出。

## 工程结构

```text
android-car-performance-monitor/
├── client/                       # React + TypeScript 实时控制台
├── backend/
│   ├── app/
│   │   ├── main.py                # FastAPI 入口与 REST 接口
│   │   ├── monitor.py             # 采样会话编排（多源降级、日志导出触发）
│   │   ├── adb.py                 # ADB 执行与文本解析器
│   │   ├── frame_sources.py       # 帧率数据源能力探测与自动降级
│   │   ├── device_logs.py         # ANR/Crash/Tombstone 导出与清理
│   │   ├── storage.py             # SQLite 会话数据层（含导入）
│   │   └── interaction.py         # Perfetto 交互诊断
│   ├── data/<设备号>_<日期>[_序号]/  # 运行时生成：每会话 monitor.db / metadata.json
│   ├── DevicesLogs/<结束时间>/     # 运行时生成：导出的车机日志（ANR/Crash/Tombstone）
│   └── tests/                     # 解析器与存储层单元测试
├── docs/ARCHITECTURE.md           # 架构、数据模型、API 契约和内存策略
├── ideas.md                       # 界面设计语言与品牌规则
└── run-local.sh                   # Unix/Linux 一键本地启动入口
```

## 环境要求

如果使用 Windows 10 / 11 x64，可以直接使用便携包，无需安装下面的开发运行时。
参见“Windows 免安装便携包”。

当前工程已在 MacOS 通过 Python 3.12、Node 22、ADB Platform-Tools 的构建和解析测试。运行前，需要在**实际连接车机的主机**上安装以下运行时。

| 依赖 | 建议版本 | 用途 |
| --- | --- | --- |
| Android SDK Platform-Tools | 最新稳定版 | 提供 `adb` 命令。 |
| Python | 3.11 或更高 | 运行本地 FastAPI 采样后端。 |
| Node.js | 20 或更高 | 编译和运行 React 控制台。 |
| pnpm | 10 或更高 | 安装前端依赖。 |

## 本地运行

在 Linux 或 macOS 的项目根目录执行：

```bash
python3 -m venv backend/.venv
backend/.venv/bin/pip install -r backend/requirements.txt
pnpm install
chmod +x run-local.sh
./run-local.sh
```

脚本检查 `adb` 和已安装的依赖。在 `127.0.0.1:8090` 的后端通过健康检查后，启动只监听回环地址的 Vite 前端。访问 Vite 打印的本地地址。端口冲突时可用 `BACKEND_PORT=8091 ./run-local.sh` 更换后端端口。

在 Windows 上，请分别启动两个终端；PowerShell 示例：

```powershell
# 终端 A：后端
cd backend
py -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
$env:PYTHONPATH = (Get-Location).Path
.\.venv\Scripts\uvicorn app.main:app --host 127.0.0.1 --port 8090

# 终端 B：前端（项目根目录）
pnpm install
$env:VITE_BACKEND_URL = "http://127.0.0.1:8090"
pnpm dev --host 127.0.0.1
```

## Windows 免安装便携包

打包产物为 `release/AndroidCarMonitor-Windows-x64.zip`。把 ZIP **完整解压**到可写目录，
双击 `Start.cmd`，浏览器会自动打开工具；保留运行窗口，先停止采样，再按 `Ctrl+C` 退出。
包内含 Windows x64 的 Python、Node.js、ADB、scrcpy server、后端依赖和 UI 自动化依赖。
正常启动无需联网安装依赖；AI UI 用例仍需模型服务与 API Key，USB 连接可能需要厂商驱动。
周立功硬件模式使用单独提供的 Windows x64 SDK。按供应商的许可和安装说明取得 SDK 后，将同一套 x64 DLL 和依赖目录放在解压目录的 `backend/zlgcan_x64/`，主 DLL 为 `zlgcan.dll`。运行 `Start.cmd --check` 可检查架构并实际加载 SDK。若提示 `WinError 193`，请确认主 DLL 及其依赖都来自同一份 x64 SDK。

默认使用 `http://127.0.0.1:8090`，被占用时自动尝试后续端口；前端与 API 共用地址。
重复双击会打开当前实例。可执行 `Start.cmd --port 8190` 指定端口，
`Start.cmd --no-browser` 禁止自动打开浏览器，`Start.cmd --check` 检查 Windows 原生运行时与依赖。

历史会话保存在解压目录的 `backend/data/`，UI 数据保存在 `backend/ui-data/`，
默认车机日志保存在 `DevicesLogs/`，启动日志在 `logs/launcher.log`。
升级时先退出旧版本，再把上述数据目录复制到新版本；运行包不会带入开发机的历史数据或密钥。

开发者可在 macOS、Linux 或 Windows 上组装此包（需要 Python 3.12+、pip、Node 22+、pnpm、npm）：

```bash
pnpm install
python3 tools/windows/build.py
python3 tools/windows/smoke.py
```

Windows 构建主机可将 `python3` 换成 `py -3.12`。打包脚本从官方源下载并校验固定版本的运行时，
安装 Windows x64 wheel 与 Node 原生依赖，校验 PE 架构，并生成文件清单及 ZIP 的 SHA-256。
跨平台组装不等于 Windows 实机验证：`smoke.py` 在 Windows 使用包内 Python，检查 Node / ADB /
Midscene / Sharp 后启动服务；在其他系统使用开发虚拟环境，仅验证服务与启动行为。
实际 USB 采样需在 Windows 测试机上连接车机验证。用户操作说明也包含在 ZIP 中。

便携包附带 BE14 IBUS VPC 网段的 VDC 节点仿真实例，包含匹配 DBC 和可直接导入的节点配置。 [实例说明](docs/can-node-simulation/README.md)

## 配置方式

### 1. 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `BACKEND_PORT` | `8090` | 后端监听端口。与本地其他服务冲突时改为其他值（`BACKEND_PORT=8091 ./run-local.sh`）。 |
| `VITE_BACKEND_URL` | `http://127.0.0.1:8090` | 前端调用后端的地址；`run-local.sh` 会自动随 `BACKEND_PORT` 设置，手动起前端时需要与后端端口保持一致。 |

CORS 已放行 `localhost` / `127.0.0.1` 任意端口（后端本身仅绑定回环地址，不暴露给外部）。

### 2. 前端控制台配置（会话骨架侧边栏）

启动后先在**会话骨架**侧边栏完成配置（各分区可点击标题折叠，折叠状态会保存）：

| 分区 | 配置项 | 说明 |
| --- | --- | --- |
| 目标车机 | 设备下拉框 | 选择状态为 `device` 的设备；刷新按钮重新扫描 ADB 设备。 |
| 采样窗口 | 时长 5/15/30/60 分钟、采样间隔 0.5/1/2/5 秒 | 默认 2s；较短间隔提高时间分辨率，也会增加设备负载。 |
| 采样模块 | CPU / Memory / 帧率 / QNX 开关 | 至少启用一项。QNX 开关随项目配置启用。 |
| 帧率数据源 | SurfaceFlinger layer 选择（可选） | 默认自动选择活跃 layer；下方自动显示设备支持的帧率数据源（FrameTimeline / framestats / SF latency）与推荐源。 |
| 设备日志导出 | ANR / Crash / Tombstone 路径、导出根目录 | 见下文“设备日志导出”。路径配置会**持久化到浏览器本地**，下次打开自动回填。 |
| 交互诊断 | Perfetto 诊断时长 | 录制真实操作 trace，可下载 `.pftrace` 文件离线分析。 |

### 3. 配置持久化

浏览器 `localStorage` 会保存以下内容，刷新页面不丢失：

- 设备日志路径配置（ANR / Crash / Tombstone / 导出根目录）
- 侧边栏各分区折叠状态

## 连接车机并开始测试

首先在车机的开发者选项中开启调试，并在车机弹窗上授权测试主机的 RSA 指纹。Android 官方文档给出了 USB 调试、无线调试与 `adb devices -l` 查询设备状态的标准流程。[1]

```bash
adb devices -l
# 期望状态包含：<serial> device ...
```

随后在控制台中选择设备、配置采样窗口与指标，点击**开始连续采样**。采样过程中：

- 曲线区实时展示最近 180 个采样点；右上角显示**倒计时**与剩余采样时间
- 应用渲染（R 线）在应用空闲（静态界面不渲染）时以**虚线保持**最后一次活跃值，操作时恢复实线
- 每个采样点记录实际使用的帧率数据源（`frame_source`）与逐帧 Jank / P95 统计

手动点击**停止并汇总**或达到时长上限后，后端关闭任务并写入平均值与峰值，同时导出设备日志，结果以 toast 与会话事件提示。

## 设备日志导出

性能测试和 Monkey 的「导出后删除车机源日志」默认关闭，导出时保留车机原件。开启后，仅清理已经保存且与拉取前文件身份和本地内容一致的源文件。性能采集与 UI 自动化并行时保留车机原件。

性能测试可点击「填入常用车机路径」。Crash 路径留空时使用 `/data/system/dropbox`，填写时仅拉取填写的目录。ANR 和 Tombstone 留空时不导出。导出结果和清理策略写入会话事件，默认导出目录为 `DevicesLogs/<结束时间>/ANR|Crash|Tombstone/`。

Monkey 在任务停止、到期或运行异常退出时统一导出日志，包括关闭性能采集的任务。ANR 使用 `/data/anr`，Tombstone 使用 `/data/tombstones`，Crash 路径规则与性能测试相同。任务详情提供 ZIP 下载、导出结果和已确认的清理数量。ZIP 内的 `manifest.json` 记录各类状态、来源和清理选项。启用清理时先保存并读取核验 ZIP，拉取期间新建或改写且无法核验的文件保留。

## QNX 性能监控

在「性能测试 → 性能监控」的「采样模块」开启 QNX，可在同一会话查看 Android 和 QNX 的 CPU、内存曲线，以及独立的 QNX GPU 曲线。进程排行可切换 Android 和 QNX，QNX 提供 CPU 和 sysram。QNX 数据与该性能会话一起存入 SQLite。

「性能测试 → QNX 性能监控」也支持独立运行和导出 QNX CSV，其记录保存在 `backend/qnx-data/`。每个项目独立配置登录入口。配置格式、B31CS-C09 示例和接口见 [QNX 项目接入与接口](docs/QNX-PERFORMANCE-API.md)。

- CPU 取 `top -b -i 2 -D 1` 最后一帧的整机数据。若固件不显示 idle，使用 user + kernel。
- 内存记录 `showmem -s` 的 `sysram` 行，保留总量、已用、空闲，画已用比例。供应商输出里的保留内存区域不计入 sysram 曲线。
- B31CS-C09 的 GPU 使用车机自带的 Sysprofiler，约每 30 秒分别采集 GPU0/GPU1 的利用率，缺测时 CSV 留空。其他项目也可以选择 KGSL 日志作为数据源。

## UI 用例压测

在「UI 自动化 → 压测执行」选择项目、已保存用例、设备和次数（1–2000，默认 500）。批次开始后固定使用当时的用例、参数和基准图，逐轮执行。各轮重置脚本变量，但沿用车机当前状态；需要固定起点时，把复位动作写进用例。普通断言失败默认继续，可勾选失败后停止；执行异常会停止。切换页面不影响后台执行，后端重启会保留已记录轮次并标为中断，不会自动续跑。

每批生成一份进度和汇总报告，可分页查看各轮耗时、筛选失败、下载 JSON 或删除批次。每轮最多保留 5 条失败或异常步骤及其截图（含轮内循环位置），优先保留导致中止的异常；通过步骤和通过轮次不留图。截图最长边 1024 px，单张最多 128 KiB，每批最多 250 MiB；取不到画面、达到预算或用例有敏感参数时仅保留文字记录。磁盘剩余空间低于 128 MiB 时停止。不会生成每轮 Midscene HTML、全量步骤截图或重复保存基准图。普通单次执行的报告保留原样。

## FPS 数据链路巡检

排查"车机哪个界面拿不到 FPS 信息"的独立界面工具。后端启动后访问：

```
http://127.0.0.1:8090/fps-probe
```

**不自动操作**：你自己在车机上打开目标界面并操作（滑动/点击触发渲染），页面每秒检测并显示当前前台包名，以及三个参数是否可测：

| 参数 | 判定 | 显示 |
| --- | --- | --- |
| R · 应用渲染 | gfxinfo 计数器在操作时是否增长（增量判定） | ✓ / ✗ |
| P · 呈现帧率 | 逐帧数据源（FrameTimeline / framestats）是否产出呈现 FPS | ✓ / ✗ |
| J · 逐帧 Jank | 逐帧数据源是否有帧数据（frame_count > 0） | ✓ / ✗ |

每个参数旁附实时详情（计数增量、当前 FPS、帧数与 Jank 占比）。典型结果解读：

- **R ✗ 且操作后持续 ✗**：该界面渲染不经过 gfxinfo（纯合成动画如桌面滑动、SurfaceView 视频），R 线拿不到属正常；
- **R ✓**：走 View/HWUI 渲染，实时 R 曲线可用；
- **P / J ✗**：无可用逐帧数据源（权限受限或设备不支持）。

> 页面由后端直接返回（自包含 HTML + 1s 轮询），不依赖前端构建；巡检状态按前台包名自动重置。

## 历史会话

- 点击状态栏的**历史会话**按钮，可查看本地 `data/` 目录中全部会话（时间、设备、状态、时长、样本数），选择"查看"后曲线、进程排行、事件与汇总随之加载，并可导出 CSV。
- 会话目录按 `<设备号>_<日期>[_序号]` 命名（如 `42b86e9c_2026_08_17_2`），方便在文件系统中定位；旧版 UUID 目录同样兼容。
- **导入**：点击弹窗中的文件选择器，可导入不超过 256 MiB 的 `monitor.db`。数据库通过结构、内容及兼容性检查后才会进入会话列表。遇到已有 session_id 时为导入副本生成新 ID。

## Monkey 压测与性能联动

启动本地服务后，从左侧 **Monkey 压测** 进入 `/monkey`。原生模式下选择已授权的设备后可配置：

- **名单**：黑名单排除指定应用，白名单仅进入指定应用，无名单不限制应用。每行一个完整包名；黑名单可载入 `tools/monkey/android_system_blacklist.txt`，白名单启动前校验应用是否安装。
- **事件占比**：点击、滑动、双指缩放、应用切换、方向导航、主要导航、系统按键、轨迹球、旋转、键盘翻转和其他事件，合计必须为 100%。这是 Monkey 的事件生成概率，不保证实际耗时比例。Android Monkey 参数说明见 [官方文档](https://developer.android.com/studio/test/other-testing-tools/monkey)。
- **时长**：持续执行（手动停止）、1–24 小时快捷档位（包含 1 / 8 小时），也支持 1–8760 的自定义整小时。
- **负载**：默认事件间隔 300 ms（最小 50 ms），CPU 采样 2 秒，内存约 10 秒；FPS 默认关闭，可按需要开启。可设置随机种子，以及 Crash / ANR 后是否继续。

多屏模式在「执行方式」中选择 **多屏随机**，扫描设备后先浏览各屏截图，再勾选参与屏幕。每块屏分别以完整包名配置白名单或黑名单。白名单允许指定应用，黑名单跳过列出的应用，只对可确认归属的当前应用窗口执行。黑名单预填原生系统排除项以及已知车机桌面和车控设置包，也可单独配置应用切换候选。需要测试系统区域时，在对应屏幕的截图上框选范围并填写该窗口的包名。

每轮按随机种子重新打乱已选屏幕顺序，每块屏各调度一个动作。支持点击、长按、滑动、双指缩放和应用切换。应用切换只记录启动指令的结果，后续手势按屏幕当时的触摸范围执行。Android 权限弹窗和同屏符合名单的应用均可接收触摸。暂时找不到符合范围的窗口时跳过当前动作。仅可浏览的屏幕会在选择和报告里显示原因。多屏任务单独记录每屏的计划、成功、跳过和失败次数，整机性能仍采一份。项目的设备实测范围见 [多屏验收记录](tasks/MONKEY-MULTISCREEN-001.md)。

原生和多屏模式均默认勾选「采集性能数据」。取消勾选后仍会执行 Monkey，保留任务历史、日志和多屏统计，但不采集 CPU、内存或 FPS，也不生成性能文件或图表。开启采集时，采样按最多一小时分段，段结束后立即开始下一段，并完整导出该段的 CSV、增量合并到总 SQLite。停止、到期和异常退出都会尝试保存不足一小时的末段，**不自动生成 HTML 性能报告**。关闭浏览器不会停止任务；请从 Monkey 页面停止。普通性能页面不能单独停止 Monkey 管理的采样。

记录位于 `backend/monkey-data/<任务ID>/`：

```text
combined/monitor.db    全程合并记录：session / sample / process_sample / event / monkey_segment
hour-0001.csv         第一个分段的全部采样点（不受实时曲线 1000 点限制）
hour-0002.csv         后续分段，最后一段可不足一小时
summary.json          任务汇总，开启采集时包含全程资源统计
monkey.log[.1]        设备输出，两份轮转日志，各最多 8 MiB
display-summary.json  多屏任务的按屏统计、最近动作和故障上下文
device-logs.zip      车机 ANR / Crash / Tombstone 日志及目录导出清单（有成功拉取的文件时）
```

任务结束后自动生成全程合并 CSV，可在 Monkey 页面下载；手动停止时也包含不足一小时的最后一段。点击“导出全程性能图”可按需打开与性能监控相同的报告，再点击“保存为图片 (PNG)”导出一张长图；长时间曲线会抽稀，短时峰值以原始记录为准。每小时不会自动生成报告。历史任务的合并 CSV 可在下载时生成。CSV 保存全程性能采样，合并 SQLite 另保留全部进程明细；任务页展示 CPU 采样累计值最高的 50 个进程，以及相邻 RSS 快照间最大新增 / 增长排行。CPU / 内存均值与资源区间时长占比按实际采样时间间隔加权，单点最多计入三个采样间隔，缺失数据不按 0 计算。系统内存主指标为 **`(MemTotal - MemAvailable) / MemTotal × 100%`**，从同一份 `/proc/meminfo` 快照计算；`MemTotal` 是内核可管理内存，`MemAvailable` 包含可回收缓存的可用内存估计。缺失、权限不足或字段无效时显示“未记录”，不使用 PSS 或 MemFree 替代。PSS / RAM 仍保留用于进程内存分析；进程 CPU 份额是该进程 CPU 采样总量占全部已采到进程 CPU 总量的比例，不等于整机 CPU 容量占比。整机 CPU 保留原有归一化占用率口径。

普通性能曲线、会话汇总、手动生成的报告、Monkey 全程汇总与 CSV / SQLite 均保存系统内存口径。新增字段为 `mem_total_kb`、`mem_available_kb`、`mem_used_kb`、`memory_used_pct`，其中已用量为 `MemTotal - MemAvailable`。默认每 10 秒采集整机内存和全进程 RSS，每 30 秒采集全量 PSS / USS。RSS 扫描相对整机内存错开半个周期，三条采集各允许一个在途任务。普通采样和 Monkey 使用同一策略，CPU / FPS 周期独立。Monkey 可显式设置每 N 个 CPU 周期采一次轻量内存，留空沿用 10 秒自动周期，全量周期始终是轻量周期的 3 倍。旧版历史记录没有这些字段时保持未记录；合并旧、新小时片段时仅用有该指标的片段计算系统内存统计，不补造历史数据。

长期运行中，原始样本直接写 SQLite，CSV 使用游标逐行导出，合并使用 SQL 复制，不把全程采样装入内存；合并连接的 SQLite 页缓存限制为约 2 MiB，排序临时数据允许落盘。各内存采集最多一个在途任务，过期快照不继续充当有效数据，前台包统计缓存最多 64 项。页面每 3 秒串行刷新，隐藏页面暂停任务详情轮询，每页最多 24 段或 50 个任务。

设备端使用独立守护进程：上位机每 15 秒续约，约 90 秒未续约时停止本次 Monkey；设备端也检查有限时长的到期时间，守护检查周期约 5 秒。停止时只处理本任务 PID，并校验进程创建时间，避免误杀其他进程。启动至少需要 512 MiB 空闲，运行中低于 128 MiB 自动停止；持续执行会持续产生数据，请预留磁盘空间。服务重启会清理遗留任务、恢复未归档片段并标记中断，不自动恢复随机输入。

该任务会占用全局性能采样器和目标设备的 UI 操作，与 UI 自动化、页面工作台及交互诊断互斥。设备需支持 `app_process`、`stat`、`awk`。原生模式使用 Android 标准的 `monkey.jar`，多屏模式要求 ROM 能按逻辑屏幕及窗口 UID 定向注入触摸。不支持的 ROM 会显示诊断。

后端验证命令：`PYTHONPATH=backend backend/.venv/bin/python -m pytest backend/tests -q`。新增测试覆盖配置校验、进程生命周期、完整 CSV / 幂等合并、时间加权统计、分段轮换、持续执行停止、启动失败、断联、重启恢复、磁盘保护与日志上限。已在 Android 11 模拟器对白名单 WebView 浏览器完成约 20 秒的真实 Monkey 联调；真实 1 / 8 小时耐久测试尚未执行。

## 帧率数据源兼容矩阵

车机 Android 版本在 10–12 之间不确定时，帧率模块会**启动时探测 SDK 版本与数据源可用性，采样中失败自动降级**，保证任意版本都有可用读数。控制台在配置面板会显示探测结果与将使用的数据源。

| 优先级 | 数据源 | Android 版本 | 提供维度 | 说明 |
| --- | --- | --- | --- | --- |
| 1 | FrameTimeline（`dumpsys SurfaceFlinger --frametimeline -all`） | 12+ (API 31+) | 显示帧呈现节奏、卡顿分类（App/SurfaceFlinger/DisplayHAL 原因） | 逐帧 jank 判定最贴近感知；部分 OEM（如三星）present 时间与 Jank Type 不可用时会自动回退。 |
| 2 | framestats（`dumpsys gfxinfo <pkg> framestats`） | 7+ (API 24+) | 应用逐帧渲染/呈现时间戳、输入延迟 | 覆盖 View/Canvas 渲染路径；需前台应用正在产生帧。 |
| 3 | SurfaceFlinger `--latency <layer>` | 4.2+ (API 17+) | 单 layer 呈现节奏 | 全版本兜底；静态画面读数会保持不变。 |
| 4 | gfxinfo 累计计数器 | 4.2+ (API 17+) | 渲染 FPS / Jank 增量 | 最后兜底；随 `app_render_fps` 输出。 |

每个采样点都会记录实际使用的数据源（`frame_source` 列），并随 CSV 导出；数据源切换会写入会话事件。逐帧统计（`frame_count` / `jank_count` / `jank_pct` / `avg_frame_time_ms` / `p95_frame_time_ms` / `p99_frame_time_ms` / `input_latency_ms`）只在逐帧源可用时落盘。

> 帧耗时口径：framestats 采用 `FrameCompleted − IntendedVsync`，卡顿判定为耗时超过两倍帧间隔（与 gfxinfo 的 Janky frames 口径一致）；FrameTimeline 直接采用其显示帧级 Jank Type。

## 数据口径与限制

| 项目 | 口径 | 注意事项 |
| --- | --- | --- |
| CPU 整体 | `/proc/stat` 相邻快照的非空闲时间占比，空闲包含 iowait | 首个采样点用于建立基线；无法读取时回退到 `top`。 |
| CPU 进程 | `dumpsys cpuinfo` 的进程 CPU；无法读取 `/proc/stat` 时使用 `top` | 不同采集方式的统计窗口和进程覆盖可能不同，短进程可能无法完整记录。 |
| PSS/USS | `dumpsys meminfo -a --local` 的整机 PSS 汇总与进程 Private Dirty/Clean，默认 30 秒 | 保留 PSS 排行与各应用 USS 趋势。旧系统或 OEM 裁剪输出时 USS 可能不可用。 |
| 进程 RSS | `ps -A -o PID,RSS,NAME`，默认 10 秒 | 普通监控、Monkey 汇总及报告可查看 RSS 新增 / 增长。首次快照作基线，相邻快照比较，新出现的 PID 按其当次 RSS 计入。RSS 包含共享页，与整机内存占用率独立。历史会话继续读取其已有 RSS。 |
| 呈现 FPS | FrameTimeline 显示帧呈现时间 / framestats `DisplayPresentTime` / SF `--latency` present 时间戳 | 是显示 layer 的呈现速率估计，不等同于应用渲染线程耗时或全链路掉帧率。SurfaceFlinger 的职责是组合并发送显示 buffer，围绕显示刷新节奏工作。[3] |
| 应用渲染 FPS | gfxinfo `Total frames rendered` 计数器增量 / 窗口时长 | 静态界面不重绘时计数器不增长，读数回落为 0（界面以虚线保持），属正常现象而非卡顿。 |
| 逐帧 Jank | 逐帧源窗口内的卡顿帧占比（超过两倍帧间隔） | 是窗口内“卡顿密度”的估计；单次采样窗口内的帧数取决于采样间隔，0.5 秒间隔下每点约 15–60 帧。 |

## 内存与可靠性设计

工具不会把 60 分钟历史采样不断放在内存中。后端每个周期直接写入会话 SQLite 数据库，运行内存只保留当前任务与短窗口；前端只渲染最近 180 点。每条 ADB 子进程均带 3–8 秒超时，单模块故障写入事件表后继续下一个周期。启动时会恢复扫描遗留的 `running` 会话并改标为 `interrupted`，从而保留崩溃前已写入的数据；前端刷新页面后会自动恢复接管仍在运行的会话，不会出现"无法停止"或"无法重新开始"的状态。

## 数据保留策略

- 会话数据：`backend/data/<设备号>_<日期>[_序号]/`（`monitor.db` + `metadata.json`），建议按项目周期清理。
- 导出的车机日志：项目根目录 `DevicesLogs/<结束时间>/`（已被 `.gitignore` 排除）。
- 会话历史列表会扫描 `data/` 目录下的所有会话，手动删除目录即可移除对应会话。

## 验证结果

| 验证项 | 结果 |
| --- | --- |
| 后端文本解析与存储层测试（framestats / FrameTimeline / SF latency / 目录命名 / 导入） | 22 项通过。 |
| 前端 TypeScript 静态检查 | 通过。 |
| 前端生产构建 | 通过。 |
| 本地 API 健康检查 | 通过；无连接设备时控制台保持空状态。 |
| 真机验证 | 三星 Android 13 手机、高通 qcm6125 Android 10 车机：帧率多源降级、R 线空闲虚线、设备日志导出均验证通过。 |

> FrameTimeline 文本解析基于 AOSP `FrameTimeline.cpp` 的 dump 格式实现，并在三星固件上做过 OEM 兼容适配；不同车机 ROM 的输出差异可通过 `/api/frame-capabilities` 与会话事件排查。framestats 解析按列头索引取值，兼容 Android 7–12 的列数差异。

## References

[1] [Android Debug Bridge (adb) — Android Developers](https://developer.android.com/tools/adb)  
[2] [dumpsys — Android Developers](https://developer.android.com/tools/dumpsys)  
[3] [SurfaceFlinger and WindowManager — Android Open Source Project](https://source.android.com/docs/core/graphics/surfaceflinger-windowmanager)

# ZLG USB-CAN MCP Server

零依赖（纯 Python 标准库）的 **MCP Server**，把周立功 ZLG USB-CAN 设备的二次开发 SDK
（`zlgcan.dll` 的 `ZCAN_*` 统一接口、`ControlCAN.dll` 的 `VCI_*` 传统接口）封装成 25 个
`can_*` 工具，让任何支持 MCP 的 AI Agent 都能进行**自动 CAN 协议分析与开发**：
打开设备 → 建立通道 → 后台采集 → 统计/计数器/CRC 启发式分析 → 保存日志 → （受控）发送。

![测试工具运行截图](/dist/测试软件界面截图.png)

## 目录结构

```
zlgcan-mcp\
├─ run_server.py          启动器（AI Agent 配置里就填这个）
├─ can_mcp\
│  ├─ types.py            数据模型 / 设备类型表 / SJA1000 波特率表
│  ├─ zlgcan.py           zlgcan.dll (ZCAN_*，CAN + CAN FD) ctypes 绑定
│  ├─ controlcan.py       VCI_* 经典 CAN 绑定（Windows: ControlCAN.dll / Linux: libusbcan.so）
│  ├─ simulated.py        模拟后端（无硬件演示 / 测试，虚拟 USBCAN-II + 车辆风格报文）
│  ├─ device_manager.py   设备/通道管理、后台采集线程、环形缓冲、周期发送
│  ├─ analysis.py         ID 统计、字节变化掩码、滚动计数器、CRC-8 候选、多路复用/UDS 提示
│  ├─ dbc.py              可选 DBC（装 cantools 后启用）
│  ├─ tools.py            25 个 MCP 工具定义（含 JSON Schema）
│  ├─ mcp_server.py       零依赖 stdio JSON-RPC 2.0 MCP 服务器
│  └─ server.py           命令行入口
├─ sdk\                   厂商运行库副本（Windows: zlgcan.dll + kerneldlls\；Linux: linux\libusbcan.so）
└─ tests\                 单元测试 + stdio 端到端测试
```

## AI Agent 配置（Claude Code / 任意 MCP 客户端）

在 MCP 配置（如 `.mcp.json` / `claude_desktop_config.json`）里加：

```json
{
  "mcpServers": {
    "zlg-can": {
      "command": "C:\\Users\\dyson\\AppData\\Local\\Programs\\Python\\Python312\\python.exe",
      "args": [
        "-I",
        "C:\\Users\\dyson\\Downloads\\CAN-DEV\\zlgcan-mcp\\run_server.py",
        "--dll-dir", "C:\\Users\\dyson\\Downloads\\CAN-DEV\\zlgcan-mcp\\sdk"
      ]
    }
  }
}
```

> **务必用 64 位 Python 的完整路径**（`python312.exe`）。Windows 商店的 `python.exe` 占位符
> 和 32 位 Python 都无法加载 x64 SDK。当前环境验证过的路径：
> `C:\Users\dyson\AppData\Local\Programs\Python\Python312\python.exe`（Python 3.12.10 x64）。

### 启动参数

| 参数 | 说明 |
|---|---|
| `--dll-dir DIR` | 含 `zlgcan.dll`+`kerneldlls\`（Windows）或 `sdk\linux\libusbcan.so`（Linux）的目录（默认本目录 `sdk\`） |
| `--lib auto\|zlgcan\|controlcan\|sim` | 后端选择，auto=zlgcan→controlcan→sim（Linux 上 zlgcan 自动跳过） |
| `--sim`（或环境变量 `CAN_MCP_SIM=1`） | 强制模拟后端，无硬件演示/测试 |
| `--allow-tx`（或 `CAN_MCP_ALLOW_TX=1`） | 解锁发送类工具（发送仍需 `confirm=true` 双保险） |
| `--ring-size N` | 每通道环形缓冲帧数（默认 10000） |
| `--log-file FILE` / `-v` | 日志落盘 / 调试输出（只进 stderr，不污染协议通道） |

## 工具清单（tools/list 返回 25 个）

**诊断**：`can_sdk_info`（DLL 健康 + 每个内核 DLL 的可加载性与确切 Windows 错误）、
`can_get_bitrates`（官方 SJA1000 / CAN FD 波特率表）

**设备**：`can_list_devices`、`can_open_device`、`can_get_device_info`、`can_close_device`

**通道**：`can_init_channel`（自动选波特率实现：SJA1000 timing / E-U baud_rate 属性 / FD abit+dbit+60MHz 时钟；
`mode=normal|listen_only|loopback`）、`can_list_channels`、`can_read_frames`（按 seq 增量流式读取，
json/candump 两种格式）、`can_capture`（一次拿到原始帧+即时分析）、`can_get_status`（SJA1000 状态寄存器
解码：bus_on、REC/TEC、错误码捕获、仲裁丢失位）、`can_clear_buffer`、`can_reset_channel`、`can_close_channel`

**发送**：`can_transmit`、`can_start_periodic_tx`、`can_stop_periodic_tx`、`can_list_periodic_tx`
（三重安全闸：`--allow-tx` 启动开关 + `confirm=true` 逐次确认 + listen_only 模式拒绝发送）

**分析**：`can_analyze`（对在线采集/日志文件/内联帧做逐 ID 周期·抖动·Hz 统计、逐字节变化掩码、
滚动计数器检测（+1 mod 256/16）、CRC-8 候选检测（SAE J1850 等 6 种变体）、多路复用/UDS/ASCII 提示）、
`can_save_log` / `can_load_log`（candump / csv / json 三种格式）

**DBC（可选）**：`can_dbc_load`、`can_dbc_messages`、`can_dbc_decode`、`can_dbc_encode`
（需 `pip install cantools`；未安装时报错并给出安装命令）

## 典型逆向分析流程（Agent 自动执行）

1. `can_sdk_info` — 确认后端与内核 DLL 健康；
2. `can_open_device {device_type: 4}` → `can_init_channel {mode: "listen_only"}` —— **先只听不动**；
3. `can_capture {duration_ms: 2000}` 或循环 `can_read_frames`（记下 `last_seq` 增量拉取）；
4. `can_analyze` — 找周期、找计数器字节、找 CRC 字节、识别多路复用和 UDS 报文；
5. `can_save_log` 存证（`.log` candump 格式可直接被其他工具链消费）；
6. 需要 DBC 时 `can_dbc_load` + `can_dbc_decode` 直接得到物理量；
7. 验证猜想时才 `can_transmit`（需 `--allow-tx` + `confirm=true`）。

## Linux（Ubuntu）支持（v1.1.0+）

同一个包在 Windows 和 Linux 上都能跑，Agent 配置完全相同（把 `command` 换成 python3 的
完整路径即可，模板见 [config-example-linux.json](config-example-linux.json)）：

- **后端自动适配**：Windows 用 `zlgcan.dll`（ZCAN_* API，CAN + CAN FD）；Linux 自动切到
  `sdk/linux/libusbcan.so`（**VCI_* API，纯 libusb 用户态驱动，无需安装内核模块**）。
  对外暴露的 25 个 `can_*` 工具完全一致，切换对 Agent 透明。
- **Linux 支持的设备**：USBCAN-I / II / I+ / II+ / 2A / I-mini（设备类型 3/4），**仅经典 CAN**。
  **CAN FD 在 Linux 上不可用**——厂商这只 Linux 驱动包只含经典 CAN 的 VCI 库，USBCANFD
  系列请用 Windows；`.so` 只有 x86/x86-64 两种，ARM 板（树莓派等）不可用。
- **依赖**：`sudo apt-get install libusb-1.0-0`
- **设备权限**（否则打不开设备）：把随包的 udev 规则装上，然后重新插拔设备：
  ```bash
  sudo cp sdk/linux/50-usbcan.rules /etc/udev/rules.d/
  sudo udevadm control --reload
  ```
  （规则内容：USBCAN 的 VID/PID `0471:1200` → `MODE="0666"`）
- **驱动库的自定义位置**：默认依次找 `sdk/linux/libusbcan.so` → `sdk/libusbcan.so` →
  系统加载路径（兼容厂商"把库拷到 /lib"的用法）；也可用环境变量
  `CAN_MCP_LIBUSBCAN=/path/to/libusbcan.so` 直接指定。
- **Ubuntu 上自检**：`python3 -I install_check.py --device`——会检查 libusb、`libusbcan.so`
  可加载性（位数/libusb 依赖）、udev 规则，失败时直接打印修复命令；真机探测与 Windows 相同。
- 诚实说明：绑定按厂商 `controlcan.h` 逐字段实现（Windows x64/x86 头文件与 Linux 头文件的
  `VCI_CAN_OBJ` 布局一致——都带 `TimeFlag`/`SendType`，同一结构体两平台通用，
  `transmit_type` 经 `SendType` 生效），但 **Linux 路径尚未在真实 Ubuntu 上验收**——请在
  Ubuntu 上跑一次 `install_check.py --device` 确认；如遇问题把输出贴给 Agent 即可自诊断。

## 本机状态（2026-12-22 真机验证）

- ✅ 已安装 Microsoft Visual C++ 2008 SP1 Redistributable (x64) 9.0.30729.6161，
  `kerneldlls\USBCAN.dll` 正常加载（此前报 WinError 14001 的问题已解决）。
- ✅ 真机 USBCAN-II（type 4）验证通过：open→设备信息（硬件 V1.02 / 固件 V10.06 /
  序列号 00000000022 / 2 通道 / online）→ listen_only 500k 通道启动 → 采集线程运行 →
  SJA1000 状态读取 → 干净关闭，全程未发送任何帧。
- 说明：listen-only 冒烟时若总线上没有其他活动节点（无人发报文/无人应答），
  控制器停留在 bus_off、0 帧属正常物理现象；把设备接到有流量的总线后 `can_capture`
  即可看到真实报文。
- `CANDevice.dll`（CANSCOPE，type 45）是 32 位 DLL，64 位 Python 报 WinError 193 —— 属正常。
- USBCANFD（41/42/43）、CANFDNET（48-53）等内核 DLL 本机可加载。
- SDK 此版 `zlgcan.dll` 未导出 `ZCAN_GetVersion`，版本号显示 unknown（不影响功能）。
- 如需 32 位工具链或 ControlCAN.dll（VCI_* 传统接口），另装
  "Microsoft Visual C++ 2008 SP1 Redistributable Package (x86)" 即可。

## 测试

```bat
C:\Users\dyson\AppData\Local\Programs\Python\Python312\python.exe -I tests\test_units.py
C:\Users\dyson\AppData\Local\Programs\Python\Python312\python.exe -I tests\test_e2e.py
```

Linux/Ubuntu 上同样两条（`python3 -I tests/test_units.py`、`python3 -I tests/test_e2e.py`），
两套测试都不需要硬件。

单元测试覆盖数据模型/CRC8（校验值 0x4B）/分析启发式/三种日志格式往返/MCP 帧协议；
端到端测试以子进程方式拉起服务器，按真实 MCP 客户端的方式走完
initialize → tools/list → 设备 → 通道 → 采集 → 分析 → 日志 → 关闭 的全流程（模拟后端）。

## 独立桌面应用（可选）

网页测试台可以包装成独立桌面窗口，甚至打包成免 Python 环境的 exe：

```bat
pip install pywebview        # 一次性安装（使用 Windows 自带 Edge WebView2，无浏览器依赖）
start_app.bat                # 双击 → 弹出独立桌面窗口（关闭窗口即退出并释放设备）
python web_test.py --no-app  # 回到浏览器模式
```

打包免安装发行包（需 `pip install pyinstaller`）：双击 `build_exe.bat`，产物为
`dist\CANTestBench\CANTestBench.exe`——整个 `CANTestBench` 文件夹即独立发行包，可直接拷贝到
其他 x64 Windows 机器运行（sdk 驱动已一并打包；目标机器需装对应设备驱动，或用 `--sim`）。
多开也安全：默认端口被占用时自动顺延到下一个空闲端口（最多 +20）。

## 帧模型

```json
{"seq": 42, "t": 1700000000.123456, "id": 416, "id_hex": "0x000001A0", "ext": true,
 "dlc": 8, "data": "0A 1B 2C 3D 00 FF 00 CRC", "t_dev_us": 12345678,
 "rtr": false, "fd": false, "brs": false, "dir": "rx"}
```

candump 输出形如 `(1700000000.123456) 0 1A0#0A1B2C3D00FF00C5`。

## 安全模型

- 发送默认**完全禁用**（服务端拒绝，即使 Agent 误调用也不会上总线）；
- `--allow-tx` 后仍需每次调用 `confirm=true`；
- `listen_only` 模式的通道物理上不发送；
- 全部日志只写 stderr，stdout 是纯 JSON-RPC（中文 Windows GBK 控制台也已验证安全：协议输出强制 ASCII 转义）。

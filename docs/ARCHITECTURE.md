# ZLG USB-CAN MCP Server — 功能架构与调用流程图

> 本文是给人和 Agent 看的完整地图：分层架构、典型调用时序、发送安全闸、采集线程内部循环。
> Mermaid 源码可在 GitHub / VSCode / Typora 等任何支持 Mermaid 的地方直接渲染。

## 1. 分层架构总览

```mermaid
flowchart TB
    subgraph AGENT["AI Agent（任意 MCP 客户端）"]
        A1["Claude Code / Cursor / Claude Desktop / 自研 Agent"]
    end

    subgraph TRANSPORT["stdio 传输层"]
        T1["换行分隔 JSON-RPC 2.0<br/>stdout=纯协议 / stderr=日志"]
    end

    subgraph MCP["mcp_server.py — McpServer"]
        M1["initialize → capabilities+instructions"]
        M2["ping / tools/list / tools/call"]
        M3["错误映射: -32601 未知方法, -32700 坏JSON,<br/>-32602 未知工具, 工具内异常→isError=true"]
    end

    subgraph TOOLS["tools.py — 25 个 can_* 工具 (JSON Schema + 分派)"]
        direction LR
        T_D("诊断 2<br/>can_sdk_info<br/>can_get_bitrates")
        T_DEV("设备 4<br/>open/info/list/close")
        T_CH("通道 7<br/>init/list/read/capture/<br/>status/clear/reset/close")
        T_TX("发送 4<br/>transmit/periodic×3")
        T_AN("分析 3<br/>analyze/save_log/load_log")
        T_DBC("DBC 4 (可选)<br/>load/messages/decode/encode")
    end

    subgraph CORE["核心层"]
        DM["device_manager.py — DeviceManager<br/>设备/通道登记 · 采集线程×N<br/>环形缓冲 deque(10000) · seq 增量读<br/>周期发送任务 · 发送三重安全闸"]
        AN["analysis.py<br/>ID周期/抖动/Hz · 字节变化掩码<br/>滚动计数器(+1 mod256/16)<br/>CRC-8候选(6变体) · 多路复用/UDS提示"]
        DBC["dbc.py（需 pip install cantools）<br/>.dbc 解析/解码/编码"]
        TY["types.py — 数据模型<br/>Frame / TxFrame / ChannelInitConfig<br/>SJA1000·FD 波特率表 · 50+设备类型表"]
    end

    subgraph BACKENDS["后端层（--lib auto 兜底链: zlgcan→controlcan→simulated）"]
        ZB["zlgcan.py<br/>ZCAN_* 统一接口<br/>CAN + CAN FD"]
        CB["controlcan.py<br/>VCI_* 传统接口<br/>仅经典CAN"]
        SB["simulated.py<br/>虚拟 USBCAN-II<br/>内置车辆风格流量"]
    end

    subgraph VENDOR["厂商运行库 sdk\\"]
        DLL1["zlgcan.dll"]
        DLL2["kerneldlls\\USBCAN.dll / USBCANFD.dll / ...<br/>+ dll_cfg.ini + devices_property\\"]
    end

    HW["USB-CAN 硬件 → CAN 总线"]

    A1 <--> T1 <--> M1
    M2 --> TOOLS
    T_D --> DM
    T_DEV --> DM
    T_CH --> DM
    T_TX --> DM
    T_AN --> AN
    T_AN --> DM
    T_DBC --> DBC
    TOOLS -.-> TY
    AN -.-> TY
    DM --> BACKENDS
    ZB --> DLL1 --> DLL2 --> HW
    CB -.->|"需 VC++2008 x86"| DLL2
    SB -.->|"无硬件演示/测试"| DM
    DM -.->|"每帧回调入环形缓冲"| AN
```

## 2. 典型调用时序（逆向分析全流程）

```mermaid
sequenceDiagram
    participant AG as AI Agent
    participant SR as McpServer(stdio)
    participant DM as DeviceManager
    participant ZB as zlgcan后端
    participant HW as USBCAN-II 硬件
    participant AN as analysis

    AG->>SR: ① initialize(protocolVersion)
    SR-->>AG: capabilities.tools + instructions(内置工作流)
    AG->>SR: notifications/initialized（无回复）
    AG->>SR: ② tools/list
    SR-->>AG: 25 个 can_* 工具 + JSON Schema
    AG->>SR: ③ tools/call can_sdk_info
    SR->>ZB: probe_kernel_dlls(逐个 LoadLibrary 体检)
    ZB-->>AG: 后端/版本/每个内核DLL可加载性+修复提示

    AG->>SR: ④ can_open_device {device_type:4}
    SR->>ZB: ZCAN_OpenDevice(4,0,0)
    ZB->>HW: 打开设备
    HW-->>AG: device_id=1 + 硬件/固件/序列号

    AG->>SR: ⑤ can_init_channel {mode:"listen_only", bitrate:"500k"}
    SR->>ZB: 查官方波特率表→timing0/1 (或E-U属性/FD abit+dbit)
    SR->>ZB: ZCAN_InitCAN → ZCAN_StartCAN
    ZB->>HW: 控制器上总线(只听不发)
    SR->>DM: 启动该通道后台采集线程

    loop 采集线程（每通道独立, 10ms 轮询）
        DM->>ZB: ZCAN_GetReceiveNum(CAN/CANFD)
        ZB->>HW: 读硬件缓冲计数
        alt n > 0
            DM->>ZB: ZCAN_Receive(精确 n 条)
            ZB-->>DM: 原始帧
            DM->>DM: Frame(seq++写时间戳) → 环形缓冲
        end
    end

    AG->>SR: ⑥ can_capture {duration_ms:2000}（或循环 can_read_frames after_seq 增量）
    DM-->>AG: 原始帧(前200) + 即时 analyze 结果
    AG->>SR: ⑦ can_analyze
    AN-->>AG: ID周期/抖动/Hz · 字节变化掩码 · 计数器/CRC候选 · 复用/UDS提示
    AG->>SR: ⑧ can_save_log (.log candump / .csv / .json)
    AG->>SR: ⑨ (可选) can_dbc_load + can_dbc_decode → 物理量

    opt 验证猜想（需两道钥匙）
        AG->>SR: ⑩ can_transmit {confirm:true}
        Note over SR: 三重安全闸见 §3
        SR->>ZB: ZCAN_Transmit
        ZB->>HW: 上总线
    end

    AG->>SR: ⑪ can_get_status（SJA1000寄存器解码 REC/TEC/错误码捕获）
    AG->>SR: ⑫ can_close_channel → can_close_device
    SR->>ZB: ZCAN_ResetCAN → ZCAN_CloseDevice
    ZB->>HW: 干净释放
```

## 3. 发送安全闸（三重，全部通过才上总线）

```mermaid
flowchart TD
    A["can_transmit / can_start_periodic_tx"] --> G1{"服务器启动带<br/>--allow-tx ?"}
    G1 -->|否| R1["❌ 服务端硬拒绝<br/>（默认状态, Agent 误调用也不上总线）"]
    G1 -->|是| G2{"本次调用<br/>confirm=true ?"}
    G2 -->|否| R2["❌ 拒绝, 提示需确认"]
    G2 -->|是| G3{"通道 mode ==<br/>listen_only ?"}
    G3 -->|是| R3["❌ 拒绝（只听模式物理不发）"]
    G3 -->|否| V["TxFrame 校验: id范围/数据长度≤8或≤64/dlc/hex格式"]
    V -->|非法| R4["❌ 逐条报错"]
    V -->|合法| T["ZCAN_Transmit / TransmitFD<br/>transmit_type: 0正常 1单发 2自发自收 3单发自收"]
    T --> OK["✅ 返回 sent 计数 + 回显帧"]
```

## 4. 采集线程内部循环（增量读取的关键）

```mermaid
flowchart LR
    subgraph CT["后台采集线程 ×N (每通道一个)"]
        L["loop 每 10ms"] --> N["ZCAN_GetReceiveNum(CANFD,CAN)"]
        N -->|n=0| L
        N -->|n>0| R["ZCAN_Receive / ReceiveFD<br/>按精确可用数取, 从不 wait=-1"]
        R --> F["Frame: seq 自增 · t 主机时钟<br/>t_dev_us 设备时间戳"]
        F --> RB["环形缓冲 deque(maxlen=10000)"]
        RB --> L
    end
    RB -->|"can_read_frames(after_seq)<br/>seq > after_seq 增量拉取"| AG2["AI Agent 轮询流式消费"]
    RB -->|"can_capture / can_analyze<br/>can_save_log"| AN2["分析/存盘"]
```

**要点**：`seq` 每通道单调递增，Agent 记住上次 `last_seq`，下次带 `after_seq` 只取新帧——不丢、不重、可断点续传；缓冲满 10000 帧自动淘汰最旧。

## 5. 后端选择与兜底

```mermaid
flowchart TD
    S["server 启动 --lib auto"] --> Z{"zlgcan.dll 加载成功?"}
    Z -->|是| ZOK["后端=zlgcan (CAN+FD, 推荐)"]
    Z -->|否| C{"ControlCAN.dll 加载成功?"}
    C -->|是| COK["后端=controlcan (VCI_*, 经典CAN)"]
    C -->|否| SIM["后端=simulated 虚拟 USBCAN-II<br/>服务器照常提供全部 25 工具<br/>can_sdk_info 如实报告降级原因"]
    ZOK -.->|"打开设备仍失败?"| HINT["can_sdk_info / 错误消息给出确切<br/>Windows 错误码 + 修复建议<br/>(如 14001→装 VC++2008 运行库)"]
```

## 6. ASCII 速查版（终端/纯文本环境）

```
AI Agent (任意 MCP 客户端)
   │ stdin/stdout: 换行分隔 JSON-RPC 2.0（日志→stderr, stdout 纯协议）
   ▼
mcp_server.McpServer ── initialize / ping / tools/list / tools/call / 错误映射(-32601/-32700/-32602/isError)
   │
   ▼
tools.py: 25 个 can_* 工具（JSON Schema + 分派）
   ├──诊断→ can_sdk_info, can_get_bitrates
   ├──设备→ can_open_device, can_get_device_info, can_list_devices, can_close_device
   ├──通道→ can_init_channel, can_list_channels, can_read_frames, can_capture,
   │        can_get_status, can_clear_buffer, can_reset_channel, can_close_channel
   ├──发送→ can_transmit, can_start/stop_periodic_tx, can_list_periodic_tx   [安全闸×3]
   ├──分析→ can_analyze, can_save_log, can_load_log                          [走 analysis.py]
   └──DBC → can_dbc_load/messages/decode/encode                              [可选 cantools]
   │
   ▼
device_manager.DeviceManager ── 设备/通道登记 · 采集线程×N · 环形缓冲(10000帧,seq增量读) · 周期发送任务
   │  统一后端接口（鸭子类型）
   ▼
后端三选一: zlgcan(ZCAN_*, CAN+FD) | controlcan(VCI_*) | simulated(虚拟设备)
   │ ctypes WinDLL(stdcall) + os.add_dll_directory + kerneldlls 注入 PATH
   ▼
zlgcan.dll ── ZCAN_OpenDevice/InitCAN/StartCAN/GetReceiveNum/Receive/Transmit/ReadChannelStatus/...
   └─ kerneldlls\USBCAN.dll(本机已修复) / USBCANFD.dll / ... + dll_cfg.ini
   ▼
USB-CAN 硬件 ⇄ CAN 总线
```

# 部署指南（分发版）

把整个 `zlgcan-mcp` 文件夹（保持目录结构原样）拷贝到目标机器任意路径，然后：

## 1. 目标机器要求

| 项目 | 要求 |
|---|---|
| 操作系统 | **Windows 10/11 x64 或 Ubuntu 20.04+ x64** |
| Python | **64 位** Python ≥ 3.10（Windows 用 python.org AMD64 安装包；Ubuntu 用系统 `python3` 即可），标准库足够，无需 pip 安装任何东西 |
| 可选依赖 | `pip install cantools` 才能用 DBC 四件套工具；不装则其它 21 个工具照常工作 |
| 驱动 | Windows：装过 ZLG USB-CAN 驱动＋VC++ 2008 运行库；Linux：`sudo apt-get install libusb-1.0-0` ＋ udev 权限规则（见下），**无需内核模块** |

### Ubuntu 附加步骤（一次性）

```bash
sudo apt-get install libusb-1.0-0
# 给普通用户访问设备的权限（USBCAN 的 VID/PID = 0471:1200）——规则文件已随包提供：
sudo cp sdk/linux/50-usbcan.rules /etc/udev/rules.d/
sudo udevadm control --reload
# 然后重新插拔设备，再自检：
python3 -I install_check.py --device
```

（如果包被裁剪过、没有 `sdk/linux/50-usbcan.rules`，等价命令是
`echo 'SUBSYSTEMS=="usb", ATTRS{idVendor}=="0471", ATTRS{idProduct}=="1200", MODE="0666"' | sudo tee /etc/udev/rules.d/50-usbcan.rules`。）

Linux 上 `--lib auto` 自动使用 `sdk/linux/libusbcan.so`（VCI_* 后端，经典 CAN，支持的
型号：USBCAN-I / II / I+ / II+ / 2A / I-mini）；zlgcan.dll（CAN FD）是 Windows 专属。
Linux 仅支持 x86/x86-64（ARM 板不可用）。

## 2. 一次性自检（强烈建议）

```bat
"C:\路径\到\Python312\python.exe" -I "C:\路径\到\zlgcan-mcp\install_check.py" --device
```

它会依次检查：Python 版本/位数 → SDK 文件完整性 → 后端与内核 DLL 可加载性 →
（`--device` 时）只读打开真机读设备信息 → 最后**直接打印本机可用的 MCP 配置 JSON**。

常见问题的修复提示都会直接打印在 `[FAIL]` 行下面：

| 症状 | 修复 |
|---|---|
| 内核 DLL 报 WinError 14001（并行配置不正确） | 安装 Microsoft Visual C++ 2008 SP1 Redistributable (x64)，x86 按需加装 |
| `32-bit Python` | 装 64 位 Python，配置里用完整 python.exe 路径 |
| 打开设备失败但 DLL 正常 | 插好设备、关掉 ZCANPRO/CANTest 等占用程序、装厂商驱动 |
| 无法安装运行库/无法用真机 | 在 args 里追加 `"--sim"`，用模拟后端演示全部分析流程 |

## 3. 接入 AI Agent

把自检打印的 JSON 合并进对应配置文件，重启客户端：

- **Claude Code / 其它 CLI Agent**：项目根目录 `.mcp.json`，或 `claude mcp add`
- **Claude Desktop**：`%APPDATA%\Claude\claude_desktop_config.json`
- **Cursor**：`%USERPROFILE%\.cursor\mcp.json`
- 参考：本包内 [config-example.json](config-example.json)（Windows）、
  [config-example-linux.json](config-example-linux.json)（Ubuntu，把 `/opt/zlgcan-mcp`
  换成你实际的安装路径）

## 4. 验证接入成功

在 Agent 里说「用 can_sdk_info 检查 CAN 环境」——它应返回 backend、DLL 路径和内核
DLL 体检表；再「用 can_list_devices 看看设备」。之后 Agent 按 instructions 的标准流程
工作：listen_only 观察 → 分析 → 存日志 →（需 `--allow-tx` + `confirm=true` 才发送）。

## 5. 发送功能默认关闭

`can_transmit` / 周期发送需要两个条件同时满足才会上总线：
1. 启动参数加 `--allow-tx`（或环境变量 `CAN_MCP_ALLOW_TX=1`）；
2. 每次调用带 `confirm: true`。
`listen_only` 模式的通道物理上不发送。**在别人的车辆/产线总线上发送前，务必确认这是你自己的测试总线。**

## 6. 目录内容

```
zlgcan-mcp\
├─ run_server.py        MCP 服务器启动器（Agent 配置指向这里）
├─ install_check.py     环境自检 + 打印本机 MCP 配置
├─ config-example.json  配置模板
├─ README.md            功能总览 / 工具清单 / 工作流
├─ INSTALL.md           本文件
├─ can_mcp\             服务器源码（纯标准库，无 pip 依赖）
├─ sdk\                 ZLG 运行库副本（Windows: zlgcan.dll + kerneldlls\；Linux: linux\libusbcan.so + 50-usbcan.rules，来自你设备的官方驱动包，随设备使用）
└─ tests\               自检测试（python -I tests\test_units.py / test_e2e.py）
```

> 注意：`sdk\` 内是周立功官方驱动 DLL（随你的设备分发），仅限配合你自己的 ZLG
> 设备使用；请勿单独再分发该目录。

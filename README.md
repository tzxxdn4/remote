# Remote — 自研远程桌面 / WireGuard Mesh

一个以 Python 实现的跨平台中继 + Windows 主控端 / 被控端远程控制方案，包含自研 DC1 桌面差分编码引擎、自研 DXGI 桌面复制采集、P2P 打洞与中继兜底、自研 WireGuard Mesh 虚拟组网，以及 SYSTEM 级锁屏 / UAC 解锁服务。

> **法律与安全声明**：本软件仅供您在**已获得明确授权**的设备上使用。请自行部署并保管中继服务器、配对码；默认开启的远程执行（`T_EXEC`）必须显式配置 `allow_exec=1` 才可用。作者不对未授权访问或不当配置承担任何责任。

## 功能概览

- **连接**：STUN 多服务器 / 多端口、UPnP、对称 NAT 端口预测、IPv6 候选、P2P 直连优先 + 中继兜底，路径一致性确认，断连快速重连与静默断流检测。
- **画面**：自研 DC1 差分编码（块脏矩形 + 调色板无损 + 4:4:4/4:2:0 JPEG + RAW + 同帧字典缓存）、自研 `DxgiSelfCapture`（硬件脏矩形，静止帧零带宽）、原生/4K/2K/1080p/720p 五档分辨率、30/60/120fps 可选。
- **输入**：相对位移拖拽精确坐标映射、高频鼠标轮询、CapsLock/NumLock 同步、剪贴板、文件传输、远程执行（默认关闭）、隐私屏。
- **音频与弱网**：优先级队列（控制 > 音频 > 画面）、音频快通道与 120ms 时间分集 FEC-lite。
- **Mesh 组网**：`wgmesh.py` 独立实现 WireGuard `Noise_IKpsk2_25519_ChaChaPoly_BLAKE2s`（X25519 / ChaCha20Poly1305 / XChaCha20Poly1305 / BLAKE2s / 64 位滑动重放窗口），内置官方签名 Wintun 0.14.1 DLL，SYSTEM 计划任务 `RemoteMeshSvc` 一次提权后自动安装驱动并常驻，开机自启。
- **解锁服务**：`RemoteUnlockSvc` 以 SYSTEM 注入交互会话，支持 Winlogon 安全桌面的 UAC / 锁屏点击与 Enter 注入（仅 SYSTEM 可打开 Winlogon 桌面，管理员提权不足）。
- **诊断**：`doctor` 自检 DNS / Fake-IP / IPv6 / 中继 TCP+UDP / 出站 / 时钟偏移；`--mesh-svc-status` 查看内置 DLL、驱动版本与服务状态。

## 目录结构

```
remote.py                     主控端 / 被控端 / 中继 / GUI / DC1 / DXGI / MeshService
wgmesh.py                     自研 WireGuard 协议栈与 Wintun 数据面
deploy/remote_server.py       Linux 中继服务端（含 Mesh 分组转发与统计）
deploy/remote-relay.service   systemd 单元示例
remote_host.spec / remote_view.spec   PyInstaller 打包配置（内置 wintun.dll）
wintun/                       官方签名 Wintun 0.14.1 amd64 DLL 与 LICENSE
app.ico                       应用图标
tests/                        v3.39–v3.55.1 回归测试套件
docs/ARCHITECTURE.md          架构设计（C++/Rust 重写规划）
```

## 快速开始

### 1. 安装依赖（Windows，Python 3.12 x64）

```bash
pip install -r requirements.txt
```

### 2. 启动中继（有公网 IP 的 Linux 服务器）

```bash
python3 deploy/remote_server.py 59666
# 或安装服务：sudo cp deploy/remote-relay.service /etc/systemd/system/
# sudo systemctl enable --now remote-relay
```

防火墙需放行 `59666/TCP` 与 `59666-59668/UDP`（多端口 STUN）。

### 3. 配置并启动被控端 / 主控端

复制 `remote.cfg.example` 为 `remote.cfg`，写入您的中继地址与配对码；或设置环境变量 `REMOTE_SERVER` / `REMOTE_PORT`。

```bash
# 被控端（优先读 remote.cfg 的 ip/port，也可用 --server 覆盖）
python remote.py host --server your.relay.example --code 123456

# 主控端
python remote.py view --server your.relay.example --code 123456

# 三合一 GUI（可启动中继 / 被控 / 主控）
python remote.py
```

`remote.cfg` 中 `role` 字段优先于 exe 文件名，支持 `host` / `view` / `all` / `server`。

### 4. 打包为单文件 exe

```bash
pip install pyinstaller
pyinstaller remote_host.spec
pyinstaller remote_view.spec
```

两个 spec 均已通过 `WINTUN_DATAS` 将 `wintun/wintun.dll` 打入 `_MEIPASS/wintun/`，并指定 `app.ico`。构建产物在 `dist/`。如需 UPX 压缩，请自行安装 UPX 并确保在 `PATH` 中。

### 5. 使用 Mesh 组网

1. 两端打开程序，展开「🌐 Mesh 组网」，填写**相同组 ID**、**不同虚拟 IP**（例如 `10.99.0.1` 与 `10.99.0.2`），保存参数。
2. 点「⚙ 一键安装 Mesh」，确认一次 UAC。SYSTEM 服务 `RemoteMeshSvc` 会自动安装内嵌 Wintun 驱动并常驻；以后普通权限即可启停，开机自启。
3. 验证：`ping <对端虚拟 IP>`，或查看 `mesh_svc_state.json` 的 `peers[].connected` / `last_handshake` / `bytes_tx`；也可执行 `remote.exe --mesh-svc-status`。
4. 卸载：GUI「🗑 卸载服务」或 `remote.exe --uninstall-mesh-svc`。

### 6. 使用 SYSTEM 解锁服务（被控端）

被控端「运行设置」→「⚙ 安装 SYSTEM 解锁服务」，或 CLI `remote.exe --install-unlock-svc --code <配对码>`。支持 `--uninstall-unlock-svc`、`--unlock-svc-status`。注意：Winlogon 安全桌面仅向 `NT AUTHORITY\SYSTEM` 开放，管理员提权不足。

## 测试

```bash
python tests/test_v3551_no_console_popup.py
python tests/test_v355_mesh_ready.py
python tests/test_v353_wgmesh.py
python tests/test_v352_features.py
```

各测试直接用 `python <file>.py` 运行，输出 `N passed, 0 failed`；部分测试需要 Windows 环境与项目根目录作为工作目录。

## 许可

本项目采用 **GNU AGPL-3.0**（见 `LICENSE`）。第三方组件与衍生来源见 `THIRD-PARTY-NOTICES.md`。

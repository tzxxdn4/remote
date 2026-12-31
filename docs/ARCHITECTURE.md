# 远程控制软件架构设计（C++/Rust 重写版）

> 目标架构：客户端 A / C ──→ 自建服务器（ID/公钥注册表 + 打洞协调 + 中继）──→ 客户端 B
>
> 技术栈：C++/Rust · DXGI 采集 · FFmpeg 硬编/硬解 · WebRTC 传输 · Slint UI
>
> 状态：设计稿 v0.1，供评审与分阶段落地。现有 `remote.py`（Python）保持不变，本设计是下一代版本。

---

## 1. 设计目标与原则

| 目标 | 说明 |
|---|---|
| 安全可信 | 服务器持有 ID→公钥注册表，连接基于身份认证与端到端加密，服务器无法解密画面 |
| 低延迟 | DXGI GPU 采集 + 硬件编解码 + WebRTC 传输，端到端目标 < 80ms（局域网 < 30ms） |
| 高连通率 | STUN 打洞优先，失败自动 TURN 中继；对称 NAT / 防火墙下仍可连 |
| 跨平台 UI | Slint 声明式 UI，一套 `.slint` 复刻 CrossDesk 视觉，Windows 首发 |
| 可演进 | 核心引擎（Rust/C++）与 UI 解耦；编解码器按能力自动选择，可插拔 |

设计原则：
1. **控制面与数据面分离**：信令/注册/打洞走 TCP（可靠），音视频/输入走 WebRTC（低延迟）。
2. **零信任服务器**：服务器只做注册、协调、转发，端到端密钥只在两个客户端之间协商。
3. **能力探测而非硬编码**：编解码器逐档试运行，选中真能出帧的那一档。

---

## 2. 整体架构

```mermaid
flowchart LR
    A[客户端 A] --> S[自建服务器]
    C[客户端 C] --> S
    S --> B[客户端 B]

    subgraph S[自建服务器]
      REG[ID/公钥注册表]
      SIG[信令与打洞协调]
      TURN[TURN 中继]
      STUN[STUN 服务]
    end

    A -.P2P 直连.-> B
    A -.失败经中继.-> TURN -.-> B
```

三层的职责：

- **接入层**：客户端用长期 ID 登录服务器，注册公钥，保持一条信令长连接。
- **协调层**：服务器按 ID 查公钥、下发对端公钥、转发 WebRTC 信令（SDP/ICE）、提供 STUN。
- **数据层**：两个客户端建立 WebRTC PeerConnection，音视频与输入走 SRTP/DataChannel；打洞失败走 TURN 中继。

---

## 3. 语言与技术分工

推荐 **Rust 主导业务 + C++ 承担性能敏感模块**，通过 FFI 桥接：

| 模块 | 语言 | 理由 |
|---|---|---|
| 服务器（注册表/信令/TURN） | Rust | 并发安全、内存安全、适合长连接服务；tokio 生态成熟 |
| 客户端业务逻辑 / 状态机 | Rust | 与服务器共用协议/加密 crate，类型安全 |
| UI 层 | Rust + Slint | Slint 原生 Rust 绑定，复用参考目录的 `.slint` 文件 |
| 屏幕采集（DXGI） | C++ | DXGI Desktop Duplication 是 COM API，C++ 最直接 |
| 编解码（FFmpeg） | C++ | FFmpeg 是 C API，NVENC/WMF/D3D11VA 在 C++ 侧最稳 |
| WebRTC | C++（libwebrtc） | 用官方 C++ 实现，自定义 VideoEncoder/Decoder Factory 接入 FFmpeg |
| 加密 | Rust | `ring` / `rusqlite`，Ed25519 + X25519 + AES-GCM |

> 取舍：也可全 Rust（webrtc-rs + scru（DXGI）+ ffmpeg-next），但 libwebrtc 的 WebRTC 实现（尤其 ICE/TURN/拥塞控制）成熟度明显更高，首版建议 C++ WebRTC，后续再评估迁移。

### crate / 模块划分

```
crossdesk/
├── crates/
│   ├── cd-protocol/     # 信令协议定义（protobuf），客户端与服务器共用
│   ├── cd-crypto/       # 密钥对生成、ECDH、签名、AES-GCM 端到端加密
│   ├── cd-registry/     # ID/公钥注册表（服务端，SQLite + 内存缓存）
│   ├── cd-server/       # 服务器主进程：接入、信令、STUN、TURN
│   ├── cd-client/       # 客户端核心：登录、会话、状态机
│   ├── cd-ffi/          # C++ 桥接：DXGI 采集 + FFmpeg 编解码
│   ├── cd-media/        # WebRTC 封装 + 自定义编码器工厂
│   ├── cd-input/        # 输入注入（SendInput）
│   ├── cd-transfer/     # 文件传输 / 剪贴板同步
│   └── cd-ui/           # Slint UI（复用参考目录 .slint）
├── cpp/
│   ├── capture_dxgi/    # C++ DXGI 采集
│   ├── ffmpeg_codec/    # C++ FFmpeg 编解码 + 硬编硬解
│   └── webrtc_bridge/   # C++ libwebrtc 封装
├── proto/               # .proto 信令协议
├── ui/                  # .slint 文件（来自 CrossDesk 参考）
└── docs/
```

---

## 4. 服务器设计

服务器是整个架构的信任中心，四个子系统：

### 4.1 ID/公钥注册表（新增，当前 Python 版缺失）

每个客户端在首次启动时生成**长期身份密钥对**：

- 签名密钥：Ed25519（用于登录时证明身份）
- 加密密钥：X25519（用于 ECDH 协商会话密钥）
- 设备 ID：由加密公钥派生（如 `base32(sha256(pubkey)[:10])`），保证 ID 与密钥绑定、不可伪造；也可由服务器分配自增数字 ID 并绑定公钥

注册表数据结构：

```
DeviceRecord {
    id: String,              # 设备 ID（主键）
    sign_pub: [u8; 32],      # Ed25519 公钥
    enc_pub: [u8; 32],       # X25519 公钥
    alias: String,           # 用户自定义名称
    created_at: i64,
    last_seen: i64,          # 最后在线时间
    status: Online | Offline,
    signaling_conn: Option<ConnId>,  # 当前信令连接
}
```

- 持久化：SQLite（单机）或 PostgreSQL（多机）。
- 内存缓存：`id -> DeviceRecord`，热路径 O(1)。
- 注册流程：客户端用签名私钥对 `{id, pubkeys, timestamp, nonce}` 签名 → 服务器验签 → 写入/更新注册表 → 返回带服务器签名的 `注册凭证`，防止公钥被篡改。

### 4.2 信令与打洞协调

服务器作为 WebRTC signaling：

1. 客户端 A 请求连接 B：发 `ConnectRequest{target_id}`。
2. 服务器查注册表，取 B 的公钥（**连同服务器签名**），下发给 A；同时向 B 推送 `IncomingCall{caller_id, caller_pub}`。
3. B 接受后，双方通过服务器转发 WebRTC 信令：`SDP offer/answer` + `ICE candidate`。
4. 服务器同时提供 STUN（UDP），回射客户端公网端点，辅助打洞。
5. 两端各自连公共 STUN（如 `stun.l.google.com:19302`）收集更多候选。

服务器**始终转发的信令是明文元信息**（ID、公钥、SDP），但不含会话密钥，无法解密媒体。

### 4.3 TURN 中继与打洞失败回退

**核心原则：中继是默认态与保底，P2P 是优化态。** 会话建立时先走中继保证连通，同时后台打洞；成功才切 P2P，失败就一直留在中继——这样任何网络环境下都能连上。

- P2P（含 STUN）失败时走 TURN：媒体流由服务器中继。
- 实现选择：内嵌 `coturn`（成熟、支持 UDP/TCP/TLS）或用 Rust `turn` crate 自建。首版建议直接部署 coturn，服务器仅负责签发临时 TURN 凭证（HMAC，时效 10 分钟）。
- TURN 流量的认证：`username = id:timestamp`，`credential = HMAC(server_secret, username)`，与注册表账号体系解耦。

**带宽账（选服务器配置的依据）**：

| 维度 | P2P 直连 | 中继 |
|---|---|---|
| 客户端 A 上行 | 1× 码率（直发 B） | 1× 码率（发服务器，量不变） |
| 客户端 B 下行 | 1× 码率 | 1× 码率（量不变） |
| 服务器带宽 | ≈ 0（仅信令） | 每对会话 2× 码率（收 1 + 发 1） |
| 延迟 | 直连 RTT | 多一跳，约 +20~60ms |

服务器总带宽需求 = `2 × 单路码率 × 并发中继会话数`。例：1080p H264 按 4Mbps 算，10 对并发 = 80Mbps。客户端侧带宽**不翻倍**，只有延迟增加。

**中继不是终点——后台重试自动回切**：

对称 NAT 的 UDP 映射会超时/变化，原本失败的打洞过几分钟可能成功。因此：

1. 会话以 `link_mode = relay` 起步（复用现有 Python 版 `Host._punch()` 的初始态设计）。
2. 中继期间后台低频重试打洞（建议每 30 秒一次，指数退避到 2 分钟上限）。
3. 打洞成功时**不立即切换**，暂存候选通道，经服务器与对端双向确认（移植现有 `T_ICE_OK` 机制），防止"一端 P2P / 一端中继"的通道不对称。
4. 双方都确认后原子切到 P2P（`_commit_p2p()` 逻辑），并通知对端；失败则关闭候选 socket，继续中继。
5. 只有**音视频流**需要改走中继；控制信令本就走服务器 TCP，输入事件数据极小，中继成本可忽略。

这样"中继"始终是保底，长期运行的会话能自动回到低延迟直连，同时服务器带宽压力随会话回切而下降。

### 4.4 部署形态

- 单机：一个进程同时提供注册/信令/STUN，TURN 用 coturn 旁挂。
- 多机：注册表用共享 DB，信令节点无状态（连接粘滞或用 Redis 广播），TURN 集群独立扩容。

---

## 5. 安全模型

### 5.1 信任建立流程（A 连接 B）

```mermaid
sequenceDiagram
    participant A as 客户端A
    participant S as 服务器
    participant B as 客户端B

    A->>S: 登录(id_a, 签名)
    B->>S: 登录(id_b, 签名)
    A->>S: ConnectRequest(id_b)
    S->>A: 下发 B 的公钥(服务器签名)
    S->>B: IncomingCall(id_a, A 的公钥)
    B->>B: 用户确认接受
    B->>S: Accept
    S->>A: Accept
    A->>A: X25519(A私钥, B公钥) → 会话密钥
    B->>B: X25519(B私钥, A公钥) → 同一会话密钥
    Note over A,B: 之后 WebRTC DTLS-SRTP + 应用层 AES-GCM 双重加密
    A->>B: WebRTC 媒体/输入(经 P2P 或 TURN)
```

关键点：
- **会话密钥不在服务器生成、不经过服务器**：服务器只提供公钥，双方本地 ECDH 得到同一密钥。
- **公钥下发带服务器签名**：防止恶意节点冒充 ID。
- **DTLS-SRTP**：WebRTC 自带的传输层加密；应用层再对输入/文件做 AES-GCM，纵深防御。
- **中间人防护**：首次连接展示对端公钥指纹（类似 SSH），用户可核对；可选引入"信任-on-first-use"本地缓存。

### 5.2 与当前 Python 版的对比

| 维度 | 当前 Python 版 | 新设计 |
|---|---|---|
| 身份 | 6 位临时配对码 | 长期设备 ID + 密钥对 |
| 密钥来源 | PBKDF2(配对码) | X25519 ECDH 协商 |
| 服务器可见性 | 中继不解密（对称密钥） | 同样不解密，且公钥可验证 |
| 冒充风险 | 猜码可接入 | 无私钥无法冒充 |
| 持久化 | 无账号体系 | 注册表持久化设备 |

---

## 6. 协议设计

### 6.1 传输分层

| 层 | 协议 | 用途 |
|---|---|---|
| 接入/信令 | TCP + protobuf | 登录、注册、查公钥、SDP/ICE 转发、状态 |
| 媒体 | WebRTC SRTP | 视频/音频，UDP 优先 |
| 输入/控制 | WebRTC DataChannel（有序可靠） | 鼠标、键盘、剪贴板、文件分块 |
| 中继 | TURN（coturn） | 打洞失败时的媒体回退 |

### 6.2 核心消息（protobuf 摘要）

```protobuf
message Envelope {
  MsgType type = 1;
  bytes payload = 2;
  string request_id = 3;     // 用于请求-响应配对
}

message LoginReq {
  string id = 1;
  bytes sign_pub = 2;        // Ed25519
  bytes enc_pub = 3;         // X25519
  int64 timestamp = 4;
  bytes signature = 5;       // 对前四字段签名
}
message LoginResp { bool ok = 1; bytes server_sig = 2; string error = 3; }

message ConnectReq { string target_id = 1; }
message PeerPubkey {
  string id = 1;
  bytes enc_pub = 2;
  bytes server_sig = 3;      // 服务器对 (id, enc_pub) 签名
}
message Signal {              // SDP / ICE，透传给对端
  string from_id = 1;
  string to_id = 2;
  oneof data {
    Sdp sdp = 3;
    IceCandidate ice = 4;
  }
}

message InputEvent {          // DataChannel
  InputKind kind = 1;        // move/down/up/wheel/key
  int32 x = 2; int32 y = 3;
  int32 delta = 4;           // 滚轮格数（见第 8 节）
  string key = 5;
}
```

### 6.3 会话状态机

```
Offline → Registered → Signaling → Connecting → Connected(P2P)
                                        ↓（打洞失败/超时）
                                     Relayed
                                        ↓（后台重试打洞成功+双向确认）
                                     Connected(P2P)
         Connected/Relayed → Reconnecting → Connected
         任意状态 → Disconnected
```

- `Connecting` 超时（如 8s）自动切 `Relayed`，保证连通优先。
- `Relayed` 状态下后台每 30s 重试打洞（退避上限 2min），成功经双向确认后自动回切 P2P（见 4.3）。
- 网络抖动走 ICE restart，不重建会话密钥。

---

## 7. 采集与渲染管线

### 7.1 被控端（发送侧）

```
DXGI Desktop Duplication (C++)
   → GPU 纹理 → D3D11 共享纹理
   → FFmpeg 硬编 (NVENC/WMF/AV1)
   →  AnnexB H264/H265/AV1
   → 自定义 VideoEncoderFactory 注入 WebRTC
   → SRTP 发送
```

要点：
- DXGI 采集零拷贝：抓到的纹理直接交给编码器，避免 GPU→CPU→GPU 往返。
- 帧率档位 30/60，分辨率档位原生/1080p，运行时可调（沿用现有协议语义）。
- 编码参数由主控端下发（见第 8 节），被控端按偏好重建编码器。

### 7.2 主控端（接收侧）

```
WebRTC 接收 → 自定义 VideoDecoderFactory (FFmpeg)
   →  NVDEC/D3D11VA/WMF/dav1d 硬解或软解
   →  BGR/RGBA 帧 → Slint 视频控件渲染（GPU 纹理）
```

### 7.3 编解码器自动选择链（沿用既定结论）

编码（逐档试运行，失败即降级，要求至少一帧有输出）：

| 格式 | 链 |
|---|---|
| H.264 | `h264_nvenc` → `h264_mf`(WMF) → `libx264` 软编兜底 |
| H.265 | `hevc_nvenc` → `hevc_mf`(WMF) → `libx265` 软编兜底 |
| AV1 | `av1_nvenc` → `av1_mf`(WMF) → `libsvtav1`（SVT-AV1 实时无输出则跳过，上层回退 H264） |

解码（自动选择，失败降级）：

| 格式 | 链 |
|---|---|
| H.264 | `h264_cuvid`(NVDEC) → `h264_mf`(WMF) → 软解 `h264` |
| H.265 | `hevc_cuvid`(NVDEC/D3D11VA) → `hevc_mf`(WMF) → 软解 `hevc` |
| AV1 | `av1_cuvid`(NVDEC) → `libdav1d` → 软解 `av1` |

约束（来自实测，务必遵守）：
- OpenH264 未编入当前 FFmpeg 构建，软编兜底用 libx264；如新构建编入则按需求优先。
- D3D11VA 是 FFmpeg 的 hwaccel 后端而非独立 codec 名，不能作为 `CodecContext` 名创建；NVDEC 的 `cuvid` 路径已覆盖其硬解场景。
- 不能只看 `open()` 成功：WMF 可能 open 成功但编码报错，SVT-AV1 可能连续多帧输出 0 字节。必须**实编多帧自检**。

### 7.4 WebRTC 集成难点

libwebrtc 默认只支持 VP8/VP9/H264（通过内置编码器）。要接入 FFmpeg 的 H265/AV1 与硬编：

- 实现自定义 `VideoEncoderFactory` / `VideoDecoderFactory`，把 FFmpeg 编码后的 AnnexB 包装成 WebRTC 的 `EncodedImage`，并正确设置 `VideoCodecType`（H265/AV1 需要扩展 RTP payload 协商）。
- 或者：WebRTC 只承载传输（DataChannel 自定义分块），音视频走自建 RTP 栈——灵活但失去 WebRTC 的拥塞控制与 ICE，不推荐。
- 建议首版：H264 用 libwebrtc 内置硬编（OpenH264/NVENC 由 WebRTC 自己选），H265/AV1 通过自定义 Factory 接入 FFmpeg 作为 v2 增量。

---

## 8. 输入与控制

- **鼠标滚轮**：透传真实格数而非固定 ±1。与现有 Python 版一致：`EVENT_MOUSEWHEEL` 的高 16 位是格数（`3<<16` = 向上 3 格），经协议 `delta: int8` 传对被控端，被控端按格注入。协议字段已在 6.2 `InputEvent.delta` 预留。
- **键盘**：WebRTC DataChannel 传按键事件，被控端用 `SendInput` 注入；组合键按修饰键 down/up 顺序发送。
- **延迟优化**：输入事件到达时唤醒采集循环（复用现有 `_activity_evt` 思路），跳过 idle sleep 立即抓帧。

---

## 9. 文件传输与剪贴板

- 走 WebRTC DataChannel，分块 + 序号 + ACK + 超时重传（参考现有 `UdpChan` 的可靠机制）。
- 拖放语义沿用现有版本：从远程画面拖出文件 → 落到主控端任意位置复制到默认目录；拖入 → 发到对端。
- 传输与会话密钥共用：文件分块用 AES-GCM 加密。
- 断点续传（v2）：记录已确认分块编号。

---

## 10. UI 设计

- 用 Slint，直接复用 `F:/CrossDesk/crossdesk/apps/desktop/src/gui/ui/` 的 `.slint` 文件与配色体系（品牌蓝 `#3564e3`、白底卡片、圆角 6/12px、字体层级）。
- 主控端与被控端共用一套组件库（PrimaryButton / SecondaryButton / FlatSurface / SectionTitle 等）。
- 画面渲染：Slint 支持自定义纹理控件，FFmpeg 解码后的帧上传为 GPU 纹理显示，避免 CPU 拷贝。
- 编码器选择 UI：与现有 Python 版一致——格式（H264/H265/AV1）+ 编码器偏好（自动/NVENC/WMF/软编），改动实时下发被控端。

---

## 11. 分阶段实施路线

| 阶段 | 交付 | 关键验证 |
|---|---|---|
| P0 基础 | crate 骨架、protobuf 协议、注册/登录、注册表 | 客户端能用 ID 登录，服务器存公钥，验签正确 |
| P1 控制通道 | 信令转发、WebRTC 连接、DataChannel 输入 | A 能连 B，鼠标键盘可用，E2E 加密成立 |
| P2 视频 | DXGI 采集 + FFmpeg H264 编码 + WebRTC 传输 + 解码渲染 | 画面流畅，延迟达标，编解码器自动选择正确 |
| P3 连通性 | STUN + coturn 中继 + 打洞失败回退 | 对称 NAT / 防火墙下能连通 |
| P4 功能完善 | 文件传输、剪贴板、音频、画质调节实时同步 | 双向文件、编码器偏好实时生效 |
| P5 UI | Slint 复刻 CrossDesk 视觉、多显示器、画质自适应 | 视觉对齐参考，多屏切换正常 |
| P6 加固 | 公钥指纹校验、TURN 凭证时效、审计日志、断线重连 | 安全评审通过，长时间稳定性 |

建议顺序理由：先把"身份 + 控制通道"打通（P0/P1）再上视频（P2），因为视频依赖 WebRTC 会话，而会话依赖身份认证；中继（P3）放在视频之后，因为需要真实媒体流才能验证打洞与回退。

---

## 12. 关键决策点与风险

| 决策点 | 建议 | 风险 |
|---|---|---|
| 语言分工 | Rust 业务 + C++ 引擎（FFmpeg/WebRTC/DXGI） | FFI 边界需仔细设计，跨语言调试复杂 |
| WebRTC 实现 | 首版 libwebrtc C++ | 构建体积大；自定义编码器Factory工作量 |
| H265/AV1 传输 | 自定义 Factory（v2） | 需扩展 RTP payload 协商，客户端双方都要支持 |
| ID 分配 | 公钥派生 ID（自认证） | 用户可读性差；可叠加服务器分配的数字 ID |
| 注册表存储 | SQLite 单机起步 | 多机部署需迁 PostgreSQL + 缓存 |
| 中继 | 直接部署 coturn | 需运维公网服务器与凭证签发 |
| 编解码器自检 | 实编多帧、要求有输出 | 增加启动耗时（毫秒级，可接受） |

---

## 13. 与现有 Python 版的关系

- 现有 `remote.py` 继续维护，作为稳定版本交付。
- 本设计是独立的新项目（`crossdesk/`），协议不兼容（新签名/公钥体系），但**业务语义保持一致**：设备码概念 → 设备 ID；画质设置 → 编码偏好下发；拖放文件 → 相同交互。
- 可复用现有代码逻辑作为参考：编解码器自动选择、滚轮格数透传、文件拖放落点判定。

---

## 附录 A：命名与术语

- **ID**：设备唯一标识，与公钥绑定。
- **注册表（Registry）**：服务器维护的 `ID → 公钥 + 状态` 映射。
- **信令（Signaling）**：建立 WebRTC 连接前交换 SDP/ICE 的控制消息。
- **STUN**：获取公网端点，辅助打洞。
- **TURN**：打洞失败时的媒体中继。
- **E2EE**：端到端加密，服务器无法解密媒体内容。

## 附录 B：参考

- 现有 Python 实现：`remote.py`（DXGI 采集、FFmpeg 编解码、P2P/中继、文件传输）
- UI 参考：`F:/CrossDesk/crossdesk/apps/desktop/src/gui/ui/`（Slint `.slint`）
- 实测结论：见 `.workbuddy/memory/2026-12-09.md`（编解码器能力探测）

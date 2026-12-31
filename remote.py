#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
remote.py — 单文件远程桌面 v2（性能优先 + 加密 + 自适应）
双击 → 图形界面；命令行 → server / host / view

v2 改进：
  * 二进制帧（不再 JSON+base64），单 tile 开销 ~16字节
  * AES-CTR 加密：密钥 = PBKDF2(配对码)，中继看不见画面
  * 脏矩形 + 连通域找变化块
  * 自适应帧率 5~30FPS + 网络感知画质（按 RTT 调 JPEG 质量）
  * 心跳 + 自动重连 + 会话恢复
  * 剪贴板同步 / 文件传输 / 多显示器切换

v3 新增：
  * UDP 打洞 P2P 直连（失败自动回退中继）
  * H.264 硬件编码（NVENC/QSV/AMF，软件 libx264 回退），帧间压缩大幅省带宽
  * 音频传输（winmm 采集播放 + ADPCM 压缩，无设备自动禁用）
"""

import argparse
import array
import atexit
import base64
import ctypes
import uuid
import hashlib
import heapq
import json
import os
import queue
import random
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import zlib
from collections import deque
from email.utils import parsedate_to_datetime
import urllib.request

# ---- 重依赖懒加载：server 模式只要标准库；host 不要 cv2 GUI；view 不要 mss/pyautogui ----
np = cv2 = mss = pyautogui = AES = av = dxcam = None
_GPU_RENDER = False   # v3.8: OpenCL GPU 渲染是否可用（cv2 resize/叠加加速）


def _patch_win32_ptr_api():
    """32 位 Windows 的 user32.dll 没有 *LongPtrW 函数（它们是编译期宏，
    实际导出的是 SetWindowLongW/GetWindowLongW/SetClassLongW）。
    这里在 32 位下把 Ptr 版本别名到非 Ptr 版本，让同一份源码两端通用。"""
    if sys.platform != "win32" or struct.calcsize("P") != 4:
        return
    u32 = ctypes.windll.user32
    pairs = [("SetWindowLongPtrW", "SetWindowLongW"),
             ("GetWindowLongPtrW", "GetWindowLongW"),
             ("SetClassLongPtrW", "SetClassLongW"),
             ("GetClassLongPtrW", "GetClassLongW")]
    for ptr, plain in pairs:
        if not hasattr(u32, ptr):
            try:
                setattr(u32, ptr, getattr(u32, plain))
            except Exception:
                pass


_patch_win32_ptr_api()


def _load_deps():
    global np, cv2, mss, pyautogui, AES, av, dxcam
    if np is not None:
        return
    # 按可执行文件名只装当前端需要的库，让 PyInstaller 排除另一个
    is_host = is_view = True
    if getattr(sys, "frozen", False):
        exe_name = os.path.basename(sys.executable).lower()
        if "host" in exe_name:
            is_view = False
        elif "view" in exe_name or "control" in exe_name:
            is_host = False
    import numpy as _np
    import cv2 as _cv2  # 两端都用 cv2.imencode/imdecode
    from Crypto.Cipher import AES as _AES
    # PyAV 可选：缺库时自动回退 JPEG，不让整个程序起不来
    try:
        import av as _av
    except Exception:
        _av = None
    _mss = _pag = _dxcam = None
    if is_host:
        import mss as _m
        import pyautogui as _p
        _mss, _pag = _m, _p
        # v3.8: DXGI 采集库（Desktop Duplication），核显也支持；失败回退 mss
        try:
            import dxcam as _d
            _dxcam = _d
        except Exception:
            _dxcam = None
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass
        _pag.FAILSAFE = False
        _pag.PAUSE = 0
    np, cv2, mss, pyautogui, AES, av, dxcam = (
        _np, _cv2, _mss, _pag, _AES, _av, _dxcam)
    # v3.8.2: OpenCL 渲染【默认关闭】——cv2.UMat 与 imshow 交互在部分
    # 环境不稳定，导致"窗口不显示画面/要试几次"。resize 加速收益很小，
    # 远不值得冒黑屏风险。CPU 路径久经考验，保持稳定。
    global _GPU_RENDER
    _GPU_RENDER = False


TILE = 64
HELLO_TIMEOUT = 8.0        # 等 WELCOME 的秒数，超时就当配对码没对上
QUALITY_MIN, QUALITY_MAX, QUALITY_DEF = 60, 95, 88  # 调高画质档位（文字清晰度优先）
FPS_IDLE, FPS_BUSY, FPS_MAX = 5, 30, 30
# v3.7: 帧率档位（30/60/120）与分辨率档位。
# v3.46: 旧版 RES_NATIVE="2k" 是"原生"别名，导致 4K 屏上 2K/4K 都是
# 3840x2160、1080p 屏上三档全无变化（只做上限约束、不放大）。现拆成
# 明确五档：原生=不降采样；4K/2K/1080P/720P=各自上限，屏幕本身更小
# 则不放大并在状态栏明确告知，避免"选了没反应"的困惑。
FPS_30, FPS_60, FPS_120 = 30, 60, 120
RES_NATIVE, RES_4K, RES_2K, RES_1080P, RES_720P = (
    "原生", "4k", "2k", "1080p", "720p")
CAP_720 = (1280, 720)
CAP_1080 = (1920, 1080)
CAP_2K = (2560, 1440)
CAP_4K = (3840, 2160)
CAP_BY_RES = {RES_4K: CAP_4K, RES_2K: CAP_2K,
              RES_1080P: CAP_1080, RES_720P: CAP_720}
# 帧率字符串→数值的唯一映射（UI / 配置 / Host / apply_quality 共用，避免遗漏）
FPS_MAP = {"30": FPS_30, "60": FPS_60, "120": FPS_120}
RES_MODES = (RES_NATIVE, RES_4K, RES_2K, RES_1080P, RES_720P)
KEYFRAME_SEC = 4.0
DEF_PORT = 59666
# 开源版：默认中继为本地回环；可通过环境变量 REMOTE_SERVER 或
# remote.cfg 的 ip/port 指定自建中继，主控端也可在 GUI 里直接输入。
HOST_SERVER = os.environ.get("REMOTE_SERVER", "").strip() or "127.0.0.1"
HOST_PORT = int(os.environ.get("REMOTE_PORT", "").strip() or 59666)
# v3.14: 智能 P2P——打洞成功后经中继双向确认(T_ICE_OK)，双方都成功
# 才切换 UDP，杜绝"一端p2p/一端relay"的通道不对称。确认失败自动留中继。
# 关闭则纯中继（最稳）。历史：v3.12.5 因不对称 bug 强制关过 P2P。
P2P_ENABLED = True
FORCE_RELAY = not P2P_ENABLED   # 兼容旧引用
PING_SEC = 3.0
STALE_TIMEOUT = 12.0       # 超过此秒数没收到对端任何数据 → 判定链路断（UDP 无 EOF，只能靠心跳）
RECONNECT_GAP = 1.5
SEND_TIMEOUT = 10.0        # sendall 单帧最长时间（秒），过短会误杀大帧

T_HELLO, T_FRAME, T_MOUSE, T_KEY, T_HOTKEY = 0x01, 0x02, 0x03, 0x04, 0x05
T_CLIP, T_FILE, T_PING, T_PONG, T_KF_REQ, T_MONITOR, T_WELCOME = \
    0x06, 0x07, 0x08, 0x09, 0x0A, 0x0B, 0x0C
# v3 新增
T_FRAME264 = 0x0D          # H264 整帧：4seq | 2w | 2h | 4len | annexb
T_AUDIO = 0x0E             # ADPCM 音频帧
T_ICE = 0x0F               # P2P 打洞：明文 JSON 交换 UDP 端点（经中继转发）
T_ICE_OK = 0x10            # P2P 打洞成功通知
T_CODEC = 0x11             # 编码能力协商（主端→被控）
# v3.6: 远程文件拖出（画面里拖文件到本地）
# v3.18.3: 用户要求移除整套"移动/拖拽手势传文件"机制，只保留点 📎 按钮发文件。
# 下列协议号与相关处理代码保留备查，但由 PULL_ENABLED=False 统一禁用；
# 想恢复时把它改回 True 即可（勿删协议号，避免与旧端协议错位）。
PULL_ENABLED = False
T_PULL_QUERY = 0x12        # 控制端→被控端：查光标(x,y)下选中的文件
T_PULL_REPLY = 0x13        # 被控端→控制端：返回文件路径列表(JSON)
T_PULL_FILE = 0x14         # 控制端→被控端：请求把指定文件发过来（带目标落点）
# v3.15: 控制端→被控端：画质设置请求（帧率/分辨率/编码），远端执行
T_QUALITY_REQ = 0x15
# v3.39: 控制端→被控端：远程解锁请求（锁屏/UAC 安全桌面上点击/按键）
T_UNLOCK_REQ = 0x18
# v3.45: 自研 DC1 桌面差分编码帧（调色板无损 + 内容自适应 JPEG）
T_FRAME_DESK = 0x19
# v3.48: 大小写/数字锁状态同步（payload=2字节: caps, num；0/1）
# 物理 VK 轮询拿不到"按下即切换"的锁定态，必须显式同步，否则两端
# CapsLock 错位导致大小写输入异常
T_CAPS = 0x1A
# v3.18.4: 远程目录浏览（选文件后选择对方保存位置）
T_DIR_REQ = 0x16           # 主控→被控：请求目录列表（payload=路径UTF8；空=常用根目录）
T_DIR_REPLY = 0x17         # 被控→主控：返回 JSON {path, dirs:[{name,path}], error}
# v3.52: 移植 Peteroooooooo/remote-control 四类设计（独立等价实现，不复制 AGPL 源码）
T_PRIVACY = 0x1B           # 主控→被控：隐私屏开关（payload=1B 0/1）
T_PATH_FALLBACK = 0x1C     # P2P 路径故障 → 通知对端一起退回中继（payload=1B 原因码）
T_EXEC_REQ = 0x1D          # CLI/AI Agent：远程执行命令（payload=utf8 命令）
T_EXEC_REPLY = 0x1E        # 命令输出（payload=json {rc,out,err}）
T_SHOT_REQ = 0x1F          # CLI/AI Agent：单次截屏请求
T_SHOT_REPLY = 0x20        # 单次截屏应答（payload=png bytes）
# v3.53: 自研 WireGuard Mesh 控制平面
T_MESH_HELLO = 0x21        # Mesh 节点身份广播（json: pub/vip/endpoint/group）
T_MESH_PKT = 0x22          # Mesh 加密 WireGuard 包经中继兜底（32B target_pub + wg packet）
MESH_SVC_TASK = "RemoteMeshSvc"  # v3.55: SYSTEM Mesh 服务计划任务名
CREATE_NO_WINDOW = 0x08000000    # v3.55.1: 阻止子进程弹出控制台黑窗


def _sub_nw(**kw):
    """Windows 下为子进程统一加 CREATE_NO_WINDOW，避免反复弹出命令窗口。"""
    if sys.platform == "win32":
        kw["creationflags"] = kw.get("creationflags", 0) | CREATE_NO_WINDOW
    return kw
MESH_GROUP_DEF = "666666"
MESH_VIP_DEF = "10.99.0.1"
# 弱网优先级：0=控制/心跳，1=音频，2=画面（数值小者优先）
PRIO_CTRL = frozenset((T_MOUSE, T_KEY, T_HOTKEY, T_CAPS, T_KF_REQ, T_PING,
                       T_PONG, T_WELCOME, T_ICE, T_ICE_OK, T_CODEC,
                       T_QUALITY_REQ, T_UNLOCK_REQ, T_PRIVACY, T_PATH_FALLBACK,
                       T_EXEC_REQ, T_EXEC_REPLY, T_SHOT_REQ, T_SHOT_REPLY,
                       T_DIR_REQ, T_DIR_REPLY, T_CLIP))
PRIO_AUDIO = frozenset((T_AUDIO,))
PRIO_VIDEO = frozenset((T_FRAME, T_FRAME264, T_FRAME_DESK))
RELAY_PROBE_TIMEOUT = 1.5  # 多中继延迟探测单次超时
PATH_PROBE_MS = 500        # 会话中 P2P 路径探测间隔（移植原项目 500ms 探测）
PATH_DEAD_SEC = 2.0        # 约 2s 无响应即判定死路径并切回中继
PRIO_VIDEO_MAX_Q = 4       # 画面消息队列上限，防止积压拖慢控制/音频
# UDP STUN：中继兼做 STUN 服务器，回射客户端 NAT 映射后的真实公网端点。
# 请求 "RS?"+tag(8)，应答 "RS!"+tag(8)+inet_aton(ip)(4)+port(2,大端)。
STUN_Q, STUN_A = b"RS?", b"RS!"
# v3.20: 移植 nps 多端口探测——服务端在 [port, port+STUN_PORT_SPAN] 连续
# UDP 端口上都跑 STUN 回射。对称NAT对"不同目标端口"会分配不同映射端口，
# 客户端据此推断端口增量、预测对端端口（见 _nat_port_interval）。
# 服务端/客户端必须一致；改这里要同时重部署服务端。
STUN_PORT_SPAN = 2          # 额外监听 port+1, port+2（共3个端口）
MOUSE_MOVE, MOUSE_DOWN, MOUSE_UP, MOUSE_WHEEL, MOUSE_DBLCLICK, MOUSE_CLICK = \
    0, 1, 2, 3, 4, 5

# 编码模式：auto=优先硬编(帧率优先)，quality=强制软编4:4:4(画质优先)，
# jpeg=强制JPEG(兼容弱机)。v3.8 增加 quality 供有 GPU 设备按需保画质。
CODEC_AUTO, CODEC_JPEG, CODEC_QUALITY, CODEC_DESK = "auto", "jpeg", "quality", "desk"


def log(*a):
    """状态日志：同时写 debug.log（exe 同目录），便于 windowed/GUI 模式排障。"""
    try:
        print(*a, flush=True)
    except Exception:
        pass
    try:
        msg = " ".join(str(x) for x in a)
        base = (os.path.dirname(sys.executable) if getattr(sys, "frozen", False)
                else os.path.dirname(os.path.abspath(sys.argv[0])))
        with open(os.path.join(base, "debug.log"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
    except Exception:
        pass


def debug(tag):
    """轻量诊断埋点，只写 debug.log。"""
    try:
        base = (os.path.dirname(sys.executable) if getattr(sys, "frozen", False)
                else os.path.dirname(os.path.abspath(sys.argv[0])))
        with open(os.path.join(base, "debug.log"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')} [DBG] {tag}\n")
    except Exception:
        pass


def win32_dropped_files(hdrop):
    """从 WM_DROPFILES 的 HDROP 句柄提取全部路径；非 Windows/异常返回 []。"""
    if sys.platform != "win32" or not hdrop:
        return []
    try:
        sh32 = ctypes.windll.shell32
        sh32.DragQueryFileW.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                        ctypes.c_wchar_p, ctypes.c_uint]
        sh32.DragQueryFileW.restype = ctypes.c_uint
        sh32.DragFinish.argtypes = [ctypes.c_void_p]
        cnt = sh32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
        out = []
        for i in range(cnt):
            n = sh32.DragQueryFileW(hdrop, i, None, 0)
            buf = ctypes.create_unicode_buffer(n + 1)
            sh32.DragQueryFileW(hdrop, i, buf, n + 1)
            if buf.value:
                out.append(buf.value)
        return out
    except Exception:
        return []
    finally:
        try:
            ctypes.windll.shell32.DragFinish(hdrop)
        except Exception:
            pass


def win32_drop_point(hdrop):
    """取 WM_DROPFILES 的拖放点（屏幕坐标）。必须在 DragFinish 之前调用。
    非 Windows / 异常返回 None。"""
    if sys.platform != "win32" or not hdrop:
        return None
    try:
        import ctypes.wintypes as wt
        sh32 = ctypes.windll.shell32
        sh32.DragQueryPoint.argtypes = [ctypes.c_void_p,
                                        ctypes.POINTER(wt.POINT)]
        sh32.DragQueryPoint.restype = ctypes.c_int
        pt = wt.POINT()
        if sh32.DragQueryPoint(ctypes.c_void_p(hdrop), ctypes.byref(pt)):
            return (int(pt.x), int(pt.y))
    except Exception:
        pass
    return None


def explorer_path_at(x, y):
    """按【目标屏幕坐标】定位其下方的文件夹窗口，返回该文件夹真实路径。

    用于 ToDesk 式"拖到哪个文件夹窗口就存到哪"：控制端拖放坐标换算成
    被控端屏幕坐标后，被控端调用本函数。
    - 落在资源管理器窗口(CabinetWClass/ExploreWClass) → 其当前目录；
    - 落在桌面 → 桌面路径；
    - 落在自己进程窗口(被控端 GUI) / 其它窗口 / 读不到 → None（回退默认目录）。
    """
    if sys.platform != "win32":
        return None
    try:
        import ctypes.wintypes as wt
        u32 = ctypes.windll.user32
        u32.WindowFromPoint.argtypes = [wt.POINT]
        u32.WindowFromPoint.restype = wt.HWND
        u32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
        u32.GetAncestor.restype = wt.HWND
        u32.GetWindowThreadProcessId.argtypes = [
            wt.HWND, ctypes.POINTER(wt.DWORD)]
        u32.GetWindowThreadProcessId.restype = wt.DWORD
        u32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]

        pt = wt.POINT(int(x), int(y))
        hwnd = u32.WindowFromPoint(pt)
        if not hwnd:
            return None
        # 排除自身进程的窗口（拖到被控端 GUI 上不算目标文件夹）
        pid = wt.DWORD()
        try:
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value == os.getpid():
                return None
        except Exception:
            pass
        GA_ROOT = 2
        root = u32.GetAncestor(hwnd, GA_ROOT) or hwnd
        cls = ctypes.create_unicode_buffer(256)
        u32.GetClassNameW(root, cls, 256)
        cname = cls.value
        # 桌面：拖到桌面空白处 → 存桌面
        if cname in ("Progman", "WorkerW", "SHELLDLL_DefView"):
            desktop = os.path.join(os.path.expanduser("~"), "Desktop")
            return desktop if os.path.isdir(desktop) else None
        if cname not in ("CabinetWClass", "ExploreWClass"):
            return None
        # 读资源管理器当前目录（pywin32 + Shell.Application）
        # 本函数在被控端接收子线程执行，COM 必须先初始化。
        # 注意：故意不 CoUninitialize——接收线程长期存活，保持 COM 初始化
        # 即可；若调用方线程已初始化过，反初始化反而会破坏其 COM 状态。
        try:
            import pythoncom
            from win32com.client import Dispatch
            try:
                pythoncom.CoInitialize()
            except Exception:
                pass
            shell = Dispatch("Shell.Application")
            for w in shell.Windows():
                try:
                    if int(w.HWND) != int(root):
                        continue
                    path = w.Document.Folder.Self.Path
                    if path and os.path.isdir(path):
                        return path
                except Exception:
                    continue
        except Exception:
            return None
        return None
    except Exception:
        return None


def selected_files_at(x, y):
    """查询【被控端屏幕坐标 (x,y)】所在窗口里选中的文件，返回路径列表。

    用于远程文件拖出：控制端用户在远程画面的文件图标上按下鼠标，
    被控端据此找到该位置选中的文件。优先取 Shell.Application 的
    SelectedItems（资源管理器里最可靠）；桌面图标用 ListView 命中测试。
    排除了任何目录（只要文件），最多返回 16 个。
    """
    if sys.platform != "win32":
        return []
    try:
        import ctypes.wintypes as wt
        u32 = ctypes.windll.user32
        u32.WindowFromPoint.argtypes = [wt.POINT]
        u32.WindowFromPoint.restype = wt.HWND
        u32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
        u32.GetAncestor.restype = wt.HWND
        hwnd = u32.WindowFromPoint(wt.POINT(int(x), int(y)))
        GA_ROOT = 2
        root = u32.GetAncestor(hwnd, GA_ROOT) or hwnd

        import pythoncom
        from win32com.client import Dispatch
        try:
            pythoncom.CoInitialize()
        except Exception:
            pass
        shell = Dispatch("Shell.Application")

        # 桌面：SHELLDLL_DefView / WorkerW / Progman → 用桌面命名空间选中项
        cls = ctypes.create_unicode_buffer(256)
        u32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        u32.GetClassNameW(root, cls, 256)
        cname = cls.value
        out = []
        if cname in ("Progman", "WorkerW", "SHELLDLL_DefView"):
            # 桌面图标的精确命中（LVM_HITTEST 跨进程）在多数 Windows 版本
            # 不稳定，返回"全部桌面文件"会导致在桌面空白处按下就误触发拖出。
            # 因此桌面不参与文件拖出；用户从资源管理器选中文件再拖即可。
            return []

        # 资源管理器窗口：按 HWND 精确匹配，取选中/聚焦文件
        for w in shell.Windows():
            try:
                if int(w.HWND) != int(root):
                    continue
                doc = w.Document
                items = []
                try:
                    for it in doc.SelectedItems():
                        if not it.IsFolder:
                            items.append(it.Path)
                except Exception:
                    pass
                if not items:
                    try:
                        it = doc.FocusedItem
                        if it is not None and not it.IsFolder:
                            items.append(it.Path)
                    except Exception:
                        pass
                for p in items:
                    if p and os.path.isfile(p) and p not in out:
                        out.append(p)
                    if len(out) >= 16:
                        break
                break
            except Exception:
                continue
        return out
    except Exception:
        return []


def list_dirs_for_peer(path_text):
    """v3.18.4: 生成目录浏览应答（两端共用，主控端/被控端都可被浏览）。
    只返回目录（不含文件），且限制在用户目录/公共目录下，防止被当作
    任意文件系统探测器。返回 dict {path, dirs:[{name,path}], error}。"""
    out = {"path": "", "dirs": [], "error": ""}
    try:
        home = os.path.expanduser("~")
        public = os.path.join(home, "Public")
        roots = []
        for name in ("Desktop", "Documents", "Downloads", "Pictures"):
            p = os.path.join(home, name)
            if os.path.isdir(p):
                roots.append({"name": name, "path": p})
        if not path_text:
            out["path"] = home
            out["dirs"] = roots
        else:
            req = os.path.abspath(os.path.expanduser(path_text))
            out["path"] = req
            allowed = (req == home or req.startswith(home + os.sep)
                       or req == public or req.startswith(public + os.sep))
            if not allowed:
                out["error"] = "仅可浏览用户目录及其子目录"
            elif not os.path.isdir(req):
                out["error"] = "目录不存在"
            else:
                dirs = []
                for n in sorted(os.listdir(req)):
                    p = os.path.join(req, n)
                    try:
                        if os.path.isdir(p) and not os.path.islink(p):
                            dirs.append({"name": n, "path": p})
                    except Exception:
                        pass
                out["dirs"] = dirs[:200]   # 上限防超大响应
    except Exception as e:
        out["error"] = str(e)[:80]
    return out


# ========================= 加密通道 =========================
class Crypto:
    """AES-CTR 包级加密：每条消息带 16 字节随机 nonce，双方无需同步计数"""

    def __init__(self, code):
        self.key = hashlib.pbkdf2_hmac(
            "sha256", code.encode(), b"remote-salt-v2", 100_000, dklen=32)

    def enc(self, data):
        nonce = os.urandom(8)                 # CTR 模式 nonce 必须 <=15，用8留64位计数
        c = AES.new(self.key, AES.MODE_CTR, nonce=nonce, initial_value=0)
        return nonce + c.encrypt(data)

    def dec(self, data):
        nonce, ct = data[:8], data[8:]
        c = AES.new(self.key, AES.MODE_CTR, nonce=nonce, initial_value=0)
        return c.decrypt(ct)


class Chan:
    """5字节头 (4长+1型) + 加密负载；中继只转发不解密。
    v3.52: 可选优先级发送队列——控制/音频优先于画面，积压时丢弃过期画面帧，
    避免弱网下大关键帧把鼠标/键盘堵在 TCP 发送缓冲里。"""

    def __init__(self, conn, crypto=None, priority=False):
        self.conn, self.c = conn, crypto
        self.lock = threading.Lock()
        self.alive = True
        self.priority = bool(priority)
        self._pq = []                 # (prio, tick, mtype, payload) heap
        self._pq_tick = 0
        self._pq_cv = threading.Condition()
        if self.priority:
            threading.Thread(target=self._sender_loop, daemon=True).start()

    @staticmethod
    def _prio_of(mtype):
        if mtype in PRIO_CTRL:
            return 0
        if mtype in PRIO_AUDIO:
            return 1
        return 2

    def send(self, mtype, payload):
        if self.c:
            payload = self.c.enc(payload)
        if self.priority and self.alive:
            prio = self._prio_of(mtype)
            with self._pq_cv:
                if not self.alive:
                    return
                # 弱网积压：只保留最新画面帧，控制/音频永不丢弃
                if prio == 2:
                    while sum(1 for p in self._pq if p[0] == 2) >= PRIO_VIDEO_MAX_Q:
                        for i, p in enumerate(self._pq):
                            if p[0] == 2:
                                self._pq.pop(i)
                                break
                heapq.heappush(self._pq, (prio, self._pq_tick, mtype, payload))
                self._pq_tick += 1
                self._pq_cv.notify()
            return
        self._send_raw(mtype, payload)

    def _send_raw(self, mtype, payload):
        try:
            with self.lock:
                # 大帧发送可能耗时几秒，不能沿用 conn 的短读 timeout，
                # 否则 sendall 也会被 socket.timeout 打断误杀连接
                saved_to = self.conn.gettimeout()
                try:
                    self.conn.settimeout(SEND_TIMEOUT)
                    self.conn.sendall(struct.pack(">IB", len(payload), mtype) + payload)
                finally:
                    try:
                        self.conn.settimeout(saved_to)
                    except OSError:
                        pass
                self.on_send(len(payload))          # 带宽统计钩子
        except (OSError, socket.timeout):
            self.alive = False

    def _sender_loop(self):
        while self.alive:
            with self._pq_cv:
                while self.alive and not self._pq:
                    self._pq_cv.wait(0.1)
                if not self.alive:
                    return
                prio, _, mtype, payload = heapq.heappop(self._pq)
            self._send_raw(mtype, payload)
            self.q_depth = len(self._pq)

    def on_send(self, n):                            # 被子类覆盖做统计
        pass

    def send_json(self, mtype, obj):
        self.send(mtype, json.dumps(obj).encode())

    def recv(self, timeout=None):
        """timeout 秒数内拿不到一条完整消息就抛 socket.timeout；
        timeout=None 阻塞等。返回 (mtype, bytes)"""
        if timeout is not None:
            saved = self.conn.gettimeout()
            self.conn.settimeout(timeout)
            try:
                hdr = self._recvn(5, timeout)
                n, mtype = struct.unpack(">IB", hdr)
                data = self._recvn(n, timeout)
            finally:
                try:
                    self.conn.settimeout(saved)
                except OSError:
                    pass
        else:
            hdr = self._recvn(5, None)
            n, mtype = struct.unpack(">IB", hdr)
            data = self._recvn(n, None)
        if self.c:
            data = self.c.dec(data)
        return mtype, data

    def _recvn(self, n, timeout=None):
        buf = b""
        while len(buf) < n:
            try:
                chunk = self.conn.recv(n - len(buf))
            except ConnectionError:
                # v3.43: ConnectionAborted/Reset 是 TCP 硬断连，不是抖动；
                # 不置 alive=False 会让 _net 每 50ms 刷一次错并空等 20s 看门狗
                self.alive = False
                raise
            if not chunk:
                self.alive = False          # EOF = 对端/中继已关闭连接
                raise ConnectionError
            buf += chunk
        return buf

    def close(self):
        self.alive = False
        with self._pq_cv:
            self._pq.clear()
            self._pq_cv.notify_all()
        try:
            self.conn.close()
        except Exception:
            pass


# ========================= v3: UDP 打洞 P2P 可靠通道 =========================
class UdpChan:
    """基于 UDP 的可靠消息通道，接口兼容 Chan（send/recv/close/alive）。
    分片 + 序号 + 选择性 ACK + 超时重传。作为 P2P 直连的数据通道。"""
    MTU = 1180                       # 单包负载上限（<1500 避免 IP 分片）
    _HDR = struct.Struct(">BIIHH")   # flags | seq | 子包序号 | 子包总数 | mtype
    F_DATA, F_ACK = 1, 2
    # v3.22: 快速通道标志——鼠标/键盘是"最新状态覆盖"型小消息，丢旧的没意义、
    # 也不该被可靠层的按序缺口卡住。带此标志的包不进重传表、不回ACK、不按序，
    # 接收端收到立即交付，缩短"手→光标"延迟。旧端不认此标志会当普通包按序
    # 交付（正常但无加速），故向后兼容。
    F_FAST = 4
    RETRY = 0.35                     # 重传间隔
    MAX_RETRY = 60                   # 最多重传次数（~21s）：大文件需更久容忍拥塞
    WINDOW = 12                      # 发送窗口：最多同时在途这么多条消息，
                                     # 防止大文件(近2000片)瞬间灌爆接收缓冲导致丢包雪崩
    RCVBUF_MB = 16                   # 接收缓冲加大到 16MB

    def __init__(self, sock, peer, crypto=None, punch_tag=None):
        self.sock, self.peer, self.c = sock, peer, crypto
        self._punch_tag = punch_tag     # 打洞确认标签：接管后仍响应迟到方的 PUNCH
        self.alive = True
        self.on_send = lambda n: None
        self.lock = threading.Lock()
        self._seq = 0
        self._send_q = {}            # seq -> (deadline, retry, [bytes...])
        self._rx = {}                # seq -> {frag_idx: bytes}
        self._rx_meta = {}           # seq -> (mtype, total)
        self._ready = queue.Queue()  # 已完整重组的 (seq, mtype, data)
        self._fast_q = queue.Queue() # v3.22: 快速通道（鼠标/键盘），免按序免ACK
        # v3.52: 控制/音频优先子队列——同一快通道内再分级，音频/键鼠永不被其他快包拖后
        self._prio_q = queue.Queue()
        self._sent_msgs = 0
        self.retry_count = 0
        self._fast_seq = 0x70000000  # fast 包独立序号段，避免与可靠消息 seq 冲突
        # v3.29: fast 包按序过滤——UDP 不保证按序，250Hz拖拽时乱序包会让
        # 文本选区终点来回跳。记录已接受的最大seq，只放行更新的包。
        self._fast_last_seq = None
        self._next = 0               # 期望交付的下一个消息序号
        self._pending = {}           # seq -> (mtype, data)：乱序到达先缓存，等缺口补齐
        self._gap_since = {}         # seq -> 单调时间：记录缺口出现时刻，超时跳过防假死
        self._win_cv = threading.Condition()   # 发送窗口：等待 ACK 释放槽位
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF,
                                 self.RCVBUF_MB * 1024 * 1024)
            # 打洞阶段是 non-blocking；接管后必须切回阻塞，否则 recvfrom 空转即退出
            self.sock.setblocking(True)
        except Exception:
            pass
        threading.Thread(target=self._rx_loop, daemon=True).start()
        threading.Thread(target=self._retry_loop, daemon=True).start()

    def send(self, mtype, payload, fast=False):
        if not self.alive:
            return
        if self.c:
            payload = self.c.enc(payload)
        chunks = [payload[i:i + self.MTU]
                  for i in range(0, max(1, len(payload)), self.MTU)]
        # v3.22: 鼠标/键盘自动走快速通道——这些是"最新状态覆盖"型小消息，
        # 丢旧的没意义、也不该被可靠层的按序缺口卡住。按 mtype 自动识别，
        # 所有 send(T_MOUSE/T_KEY/T_HOTKEY, ...) 调用点无需改动。
        # 用独立高位 seq 段与可靠消息隔离；接收端识别 F_FAST 立即交付。
        # v3.52: 音频也是"最新状态覆盖"型实时数据，走快速通道避免被
        # 可靠层按序缺口或大文件重传卡住（ADPCM 每包独立解码，丢包不累积）
        if mtype in (T_MOUSE, T_KEY, T_HOTKEY, T_CAPS, T_AUDIO):
            fast = True
        if fast and len(chunks) == 1:
            seq = self._fast_seq
            self._fast_seq = (self._fast_seq + 1) & 0xFFFFFFFF
            try:
                self.sock.sendto(self._HDR.pack(
                    self.F_DATA | self.F_FAST, seq, 0, 1, mtype) + chunks[0],
                    self.peer)
            except Exception:
                self.alive = False
            self._sent_msgs += 1
            self.on_send(len(payload))
            return
        # 【发送窗口流控】多分片大消息（文件分片约 55 个子包）必须限流：
        # 否则近 2000 个分片瞬间注入上十万 UDP 包，冲垮接收缓冲 → 丢包雪崩 →
        # 重传次数耗尽 → 部分片永久丢失 → 接收卡在 90%。单分片小消息(心跳/鼠标)不等待。
        if len(chunks) > 1:
            with self._win_cv:
                while self.alive and len(self._send_q) >= self.WINDOW:
                    self._win_cv.wait(0.05)
        if not self.alive:
            return
        with self.lock:
            seq = self._seq
            self._seq += 1
            self._send_q[seq] = [time.time() + self.RETRY, 0, chunks, mtype]
        self._sent_msgs += 1
        self._emit(seq, mtype, chunks)
        self.on_send(len(payload))

    def loss_ratio(self):
        """v3.52: 重传次数 / 已发消息数，用于弱网分级（控制优先策略的输入）。"""
        sent = getattr(self, "_sent_msgs", 0)
        if sent <= 0:
            return 0.0
        return min(1.0, getattr(self, "retry_count", 0) / float(sent))

    def send_json(self, mtype, obj):
        """与 Chan 接口一致：P2P(UdpChan) 下文件传输/组合键也走这里。"""
        self.send(mtype, json.dumps(obj).encode())

    def _emit(self, seq, mtype, chunks):
        for i, c in enumerate(chunks):
            if not c:
                continue                   # 已 ACK 的分片不再重发（置空）
            hdr = self._HDR.pack(self.F_DATA, seq, i, len(chunks), mtype)
            try:
                self.sock.sendto(hdr + c, self.peer)
            except Exception:
                self.alive = False

    def _rx_loop(self):
        while self.alive:
            try:
                pkt, addr = self.sock.recvfrom(65535)
            except Exception:
                break
            # 迟到的打洞包：接管 socket 后仍回 PONG，让后到的对端也能完成打洞
            if self._punch_tag:
                if pkt.startswith(b"PU" + self._punch_tag):
                    try:
                        self.sock.sendto(b"PO" + self._punch_tag, addr)
                    except Exception:
                        pass
                    continue
                if pkt.startswith(b"PO" + self._punch_tag):
                    continue
            if len(pkt) < self._HDR.size:
                continue
            flags, seq, idx, total, mtype = self._HDR.unpack_from(pkt)
            body = pkt[self._HDR.size:]
            # v3.22: 快速通道包——解密后立即交付，不回ACK、不进按序重组。
            # 鼠标移动丢一个无所谓（下一个位置覆盖），但不能被可靠层的缺口卡住。
            # v3.29: 但必须按序——UDP 乱序会让文本选区终点跳。用 seq 过滤，
            # 只放行比已收最大 seq 更新的包（32位有符号差值处理回绕），
            # 迟到的旧包直接丢弃（位置覆盖型数据，丢旧的正是我们想要的）。
            if flags & self.F_FAST:
                last = self._fast_last_seq
                if last is not None:
                    diff = ctypes.c_int32((seq - last) & 0xFFFFFFFF).value
                    if diff <= 0:          # 乱序/重复/迟到旧包 → 丢弃
                        continue
                self._fast_last_seq = seq
                if self.c:
                    try:
                        body = self.c.dec(body)
                    except Exception:
                        continue
                # v3.52: 控制/音频优先子队列，recv 先取这里
                if mtype in PRIO_CTRL or mtype in PRIO_AUDIO:
                    self._prio_q.put((mtype, body))
                else:
                    self._fast_q.put((mtype, body))
                continue
            if flags & self.F_ACK:
                # 对方确认收到 seq 的 idx 分片：从重传表移除该分片
                with self.lock:
                    item = self._send_q.get(seq)
                if item:
                    with self.lock:
                        item[1] = 0
                        if idx < len(item[2]):
                            item[2][idx] = b""   # 置空表示已确认
                    if not any(item[2]):
                        with self.lock:
                            self._send_q.pop(seq, None)
                        with self._win_cv:
                            self._win_cv.notify_all()   # 释放一个发送窗口槽位
                continue
            if flags & self.F_DATA:
                # 回 ACK
                try:
                    self.sock.sendto(self._HDR.pack(self.F_ACK, seq, idx, total, mtype),
                                     self.peer)
                except Exception:
                    pass
                if seq not in self._rx_meta:
                    self._rx_meta[seq] = (mtype, total)
                    self._rx[seq] = {}
                if idx in self._rx[seq]:
                    continue                       # 重复包
                self._rx[seq][idx] = body
                mt, tot = self._rx_meta[seq]
                if len(self._rx[seq]) >= tot:
                    data = b"".join(self._rx[seq][i] for i in range(tot))
                    self._rx_meta.pop(seq, None)
                    self._rx.pop(seq, None)
                    if self.c:
                        try:
                            data = self.c.dec(data)
                        except Exception:
                            continue
                    self._ready.put((seq, mt, data))

    def recv(self, timeout=None):
        """返回 (mtype, data)；超时抛 socket.timeout。

        【严格按序】UdpChan 是可靠通道，文件传输把每个 48KB 块当作一条
        独立消息(seq)，依赖"消息不丢不倒序"。旧实现用 seq>=next 宽松交付，
        一旦某块重传延迟、后续块先到齐，next 就被推进过去，那块永久丢失，
        导致大文件缺块损坏。现在乱序消息先缓存，只按序交付 next。
        仅当确有后续消息在等、且缺口超过 GAP_TIMEOUT（对端已放弃重传）
        才跳过该 seq，避免链路假死。"""
        deadline = None if timeout is None else time.time() + timeout
        GAP_TIMEOUT = 6.0
        while True:
            # 0) v3.52: 控制/音频快包最高优先级，其次其余快包
            for q in (self._prio_q, self._fast_q):
                try:
                    fm, fb = q.get_nowait()
                    return fm, fb
                except queue.Empty:
                    pass
            # 1) 目标 seq 已在缓存里 → 按序交付
            if self._next in self._pending:
                mt, data = self._pending.pop(self._next)
                self._gap_since.pop(self._next, None)
                self._next += 1
                return mt, data
            # 2) 真有缺口（后续消息在等）且长时间补不齐 → 跳过，防假死
            if self._pending:
                now = time.time()
                gap_at = self._gap_since.get(self._next)
                if gap_at is None:
                    self._gap_since[self._next] = now
                elif now - gap_at > GAP_TIMEOUT:
                    self._gap_since.pop(self._next, None)
                    self._next += 1
                    continue
            # 3) 取新到达的完整消息
            try:
                seq, mt, data = self._ready.get(timeout=0.05)
            except queue.Empty:
                pass
            else:
                if seq == self._next:
                    self._gap_since.pop(seq, None)
                    self._next += 1
                    return mt, data
                if seq > self._next:
                    self._pending[seq] = (mt, data)   # 乱序缓存，等缺口补齐
                # seq < self._next：迟到重复包，丢弃
            if not self.alive:
                raise ConnectionError("udp closed")
            if deadline is not None and time.time() >= deadline:
                raise socket.timeout

    def _retry_loop(self):
        while self.alive:
            time.sleep(0.05)
            now = time.time()
            with self.lock:
                items = list(self._send_q.items())
            for seq, item in items:
                if now >= item[0]:
                    if item[1] >= self.MAX_RETRY:
                        with self.lock:
                            self._send_q.pop(seq, None)
                        with self._win_cv:
                            self._win_cv.notify_all()   # 放弃也释放窗口，避免永久卡住
                        continue
                    with self.lock:
                        item[0] = now + self.RETRY
                        item[1] += 1
                        chunks = list(item[2])
                    # v3.14: 重传统计，供上层估算丢包率做弱网自适应
                    self.retry_count = getattr(self, "retry_count", 0) + 1
                    self._emit(seq, item[3], chunks)

    def wait_drained(self, timeout=30):
        """等待在途消息全部被对方 ACK（或放弃）。返回是否排空。
        用于文件发送完成后确认对方真的收齐，而不是只把数据塞进 socket。"""
        deadline = time.time() + timeout
        while self.alive and time.time() < deadline:
            with self.lock:
                pending = len(self._send_q)
            if pending == 0:
                return True
            with self._win_cv:
                self._win_cv.wait(0.05)
        with self.lock:
            return len(self._send_q) == 0

    def close(self):
        self.alive = False
        with self._win_cv:
            self._win_cv.notify_all()
        try:
            self.sock.close()
        except Exception:
            pass


class UPnP:
    """纯标准库 UPnP IGD：发现家用路由器 → 把 UDP 打洞端口映射到公网。

    为什么有用：对称 NAT 会给不同目标分配不同端口，导致打洞必失败；
    UPnP 在路由器上建立一个固定端口映射（外部端口=内部端口），相当于
    手动做 DMZ 的单端口版，让对端能直接打进来。

    v3.3 增强（针对"路由器开了 UPnP 却提示未开"）：
      1. 同时搜 IGD v1/v2 + WANIPConnection 服务 + ssdp:all（老代码只搜 v1）
      2. 多播之外再对默认网关单播 M-SEARCH（不少路由器禁用多播响应）
      3. 超时 1.2s → 2.8s，多轮重发，收集全部 location 逐个尝试
      4. 同端口被占用时用 AddAnyPortMapping(v2) 拿一个空闲外部端口
      5. 记录每步诊断到 self.diag，便于定位到底卡在哪一步

    任何一步失败都静默（返回 None），绝不影响中继回退路径。
    """
    SEARCH_TARGETS = (
        "urn:schemas-upnp-org:device:InternetGatewayDevice:1",
        "urn:schemas-upnp-org:device:InternetGatewayDevice:2",
        "urn:schemas-upnp-org:service:WANIPConnection:1",
        "urn:schemas-upnp-org:service:WANIPConnection:2",
        "ssdp:all",
    )
    UA = "RemoteP2P/3.3"

    def __init__(self, on_status=log):
        self.on_status = on_status
        self.control_url = None
        self.service_type = None
        self.external_ip = None
        self.mapped_port = None
        self.desc_url = None
        self.diag = []                # 诊断步骤，失败时一次性输出
        self._ok = False

    def _note(self, msg):
        self.diag.append(msg)
        try:
            self.on_status(f"[UPnP] {msg}")
        except Exception:
            pass

    @staticmethod
    def _local_ip():
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("223.5.5.5", 80))     # 不发包，只让它选出出口网卡
            return s.getsockname()[0]
        except Exception:
            return ""
        finally:
            s.close()

    @staticmethod
    def _gateways():
        """返回默认网关 IP 列表，用于单播 M-SEARCH 回退。"""
        gws = []
        if sys.platform == "win32":
            try:
                import subprocess
                out = subprocess.check_output(
                    ["route", "print", "0.0.0.0"],
                    creationflags=0x08000000, timeout=3).decode("gbk", "ignore")
                import re
                for line in out.splitlines():
                    if "0.0.0.0" not in line:
                        continue
                    ips = re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", line)
                    # 列顺序：目标 掩码 网关 接口 跃点；跳过 0.0.0.0/255.255.255.255
                    for ip in ips[2:]:
                        if ip not in ("0.0.0.0", "255.255.255.255") and ip not in gws:
                            gws.append(ip)
                            break
            except Exception:
                pass
        else:
            try:
                with open("/proc/net/route") as f:
                    for line in f.readlines()[1:]:
                        p = line.split()
                        if len(p) >= 3 and p[1] == "00000000":
                            gw = socket.inet_ntoa(struct.pack("<I", int(p[2], 16)))
                            if gw not in gws:
                                gws.append(gw)
            except Exception:
                pass
        # 兜底：本地 IP 同段的 .1 / .254
        local = UPnP._local_ip()
        if local and local.count(".") == 3:
            prefix = local.rsplit(".", 1)[0]
            for host in (".1", ".254"):
                gw = prefix + host
                if gw not in gws:
                    gws.append(gw)
        return gws[:4]

    @staticmethod
    def _service_rank(st):
        s = (st or "").lower()
        if "wanipconnection:2" in s:
            return 4
        if "wanipconnection:1" in s:
            return 3
        if "wanpppconnection:2" in s:
            return 2
        if "wanpppconnection:1" in s:
            return 1
        return 0

    def _find_igd(self, timeout=2.8):
        """SSDP M-SEARCH：多播 + 默认网关单播，IGD v1/v2 全搜，取最优服务。"""
        import urllib.request
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM,
                             socket.IPPROTO_UDP)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            local_ip = self._local_ip()
            if local_ip:
                try:
                    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                                    socket.inet_aton(local_ip))
                except Exception:
                    pass
            sock.settimeout(0.3)
            gws = self._gateways()
            self._note(f"本机 {local_ip or '?'}，网关 {','.join(gws) or '未取到'}")
            dests = [("239.255.255.250", 1900)] + [(g, 1900) for g in gws]
            msgs = [("M-SEARCH * HTTP/1.1\r\n"
                     "HOST: 239.255.255.250:1900\r\n"
                     'MAN: "ssdp:discover"\r\n'
                     "MX: 1\r\n"
                     f"ST: {st}\r\n"
                     f"USER-AGENT: {self.UA}\r\n\r\n").encode("ascii")
                    for st in self.SEARCH_TARGETS]
            urls = []
            end = time.time() + timeout
            while time.time() < end and not urls:
                for dest in dests:
                    for msg in msgs:
                        try:
                            sock.sendto(msg, dest)
                        except Exception:
                            pass
                recv_end = min(end, time.time() + 1.0)
                while time.time() < recv_end:
                    try:
                        data, _ = sock.recvfrom(8192)
                    except socket.timeout:
                        continue
                    except Exception:
                        break
                    text = data.decode("utf-8", "ignore")
                    if "200 OK" not in text.upper():
                        continue
                    for line in text.splitlines():
                        if line.lower().startswith("location:"):
                            u = line.split(":", 1)[1].strip()
                            if u.lower().startswith("http") and u not in urls:
                                urls.append(u)
            if not urls:
                self._note("SSDP 无应答（多播被禁 / 网关不应答 / 防火墙拦 UDP 1900）")
                return False
            self._note(f"发现 {len(urls)} 个设备描述，逐个解析")
            best = None
            for u in urls:
                try:
                    req = urllib.request.Request(u, headers={"User-Agent": self.UA})
                    xml = urllib.request.urlopen(req, timeout=1.5).read()
                    if self._parse_service(u, xml):
                        rank = self._service_rank(self.service_type)
                        if best is None or rank > best[0]:
                            best = (rank, self.service_type,
                                    self.control_url, u)
                except Exception:
                    continue
            if best:
                _, self.service_type, self.control_url, self.desc_url = best
                self._note(f"选中服务 {self.service_type.split(':')[-1]}")
                return True
            self._note("设备描述里没有 WANIPConnection/WANPPPConnection")
        finally:
            sock.close()
        return False

    def _parse_service(self, base_url, xml_bytes):
        """从设备描述 XML 找最优 WANIPConnection/WANPPPConnection controlURL。"""
        import xml.etree.ElementTree as ET
        from urllib.parse import urljoin
        root = ET.fromstring(xml_bytes)
        best = None
        for svc in root.iter():
            if svc.tag.split("}")[-1] != "service":
                continue
            st = ctl = None
            for ch in svc:
                t = ch.tag.split("}")[-1]
                if t == "serviceType":
                    st = (ch.text or "").strip()
                elif t == "controlURL":
                    ctl = (ch.text or "").strip()
            rank = self._service_rank(st)
            if st and ctl and rank > 0 and (best is None or rank > best[0]):
                best = (rank, st, urljoin(base_url, ctl))
        if best:
            self.service_type, self.control_url = best[1], best[2]
            return True
        return False

    def _soap(self, action, params, timeout=3.0):
        import urllib.request
        body = "".join(f"<{k}>{v}</{k}>" for k, v in params)
        env = ('<?xml version="1.0"?>'
               '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
               's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
               '<s:Body>'
               f'<u:{action} xmlns:u="{self.service_type}">{body}</u:{action}>'
               '</s:Body></s:Envelope>').encode("utf-8")
        req = urllib.request.Request(
            self.control_url, data=env, method="POST",
            headers={"Content-Type": 'text/xml; charset="utf-8"',
                     "SOAPACTION": f'"{self.service_type}#{action}"',
                     "User-Agent": self.UA})
        return urllib.request.urlopen(req, timeout=timeout).read().decode(
            "utf-8", "ignore")

    @staticmethod
    def _soap_fault(text):
        import re
        m = re.search(r"<faultstring>([^<]+)</faultstring>", text, re.I)
        return m.group(1).strip() if m else ""

    def add_udp(self, port, desc="RemoteP2P"):
        """成功返回公网 IP，失败返回 None。优先外部端口=内部端口。"""
        try:
            if not self._find_igd():
                return None
            local_ip = self._local_ip()
            if not local_ip:
                self._note("取不到本机出口 IP")
                return None
            # 外部端口设成与内部一致：旧版中继只把 TCP 源 IP + 自报 udp_port
            # 当端点时也能命中这个映射。冲突时回退 AddAnyPortMapping(v2)。
            try:
                self._soap("AddPortMapping", [
                    ("NewRemoteHost", ""), ("NewExternalPort", str(port)),
                    ("NewProtocol", "UDP"), ("NewInternalPort", str(port)),
                    ("NewInternalClient", local_ip), ("NewEnabled", "1"),
                    ("NewPortMappingDescription", desc),
                    ("NewLeaseDuration", "0")])
                self.mapped_port = port
            except Exception as e:
                fault = self._soap_fault(str(e)) or str(e)[:60]
                self._note(f"AddPortMapping({port}) 失败：{fault}")
                try:
                    r = self._soap("AddAnyPortMapping", [
                        ("NewRemoteHost", ""), ("NewExternalPort", "0"),
                        ("NewProtocol", "UDP"), ("NewInternalPort", str(port)),
                        ("NewInternalClient", local_ip), ("NewEnabled", "1"),
                        ("NewPortMappingDescription", desc),
                        ("NewLeaseDuration", "0")])
                    import re
                    m = re.search(r"<NewReservedPort>(\d+)</NewReservedPort>", r)
                    if not m:
                        return None
                    self.mapped_port = int(m.group(1))
                    self._note(f"AddAnyPortMapping 分配外部端口 {self.mapped_port}")
                except Exception:
                    return None
            try:
                import re
                r = self._soap("GetExternalIPAddress", [])
                m = re.search(r"<NewExternalIPAddress>([^<]+)</NewExternalIPAddress>", r)
                if m:
                    self.external_ip = m.group(1).strip()
            except Exception:
                pass
            self._ok = True
            return self.external_ip or "127.0.0.1"
        except Exception:
            return None

    def delete(self):
        if not self._ok or not self.mapped_port:
            return
        try:
            self._soap("DeletePortMapping", [
                ("NewRemoteHost", ""),
                ("NewExternalPort", str(self.mapped_port)),
                ("NewProtocol", "UDP")])
        except Exception:
            pass
        self._ok = False
        self.mapped_port = None


def _stun_tag(code):
    return hashlib.md5(("stun:" + code).encode()).digest()[:8]


def stun_reply(sock, data, addr):
    """服务端：收到 STUN 探测就回射它 UDP 层看到的公网端点。
    返回 True 表示已处理（调用方应 continue）。任何异常都静默。"""
    try:
        if not data.startswith(STUN_Q) or len(data) < 10:
            return False
        tag = data[3:11]
        # 应答：magic + 同一 tag + 看到的公网 IP + 端口
        resp = (STUN_A + tag + socket.inet_aton(addr[0]) +
                struct.pack(">H", int(addr[1])))
        sock.sendto(resp, addr)
        return True
    except Exception:
        return False


def _stun_probe(sock, server, port, code, timeout=1.2):
    """客户端：用【打洞 socket 本身】向中继发 STUN 探测，拿到 NAT 映射后的
    真实公网 IP:端口。复用同一个 socket 是关键——STUN 在 NAT 上打开的映射
    与随后打洞用的是同一个端口，对端打这个端点才能进来。
    失败返回 (None, None)，静默回退到上报 relay 源 IP 的老路径。"""
    if sock is None:
        return None, None
    try:
        host = socket.gethostbyname(server) if server else server
        if not host:
            return None, None
        tag = _stun_tag(code)
        req = STUN_Q + tag
        peer = (host, int(port))
        old = sock.gettimeout()
        sock.setblocking(True)
        sock.settimeout(0.4)
        end = time.time() + timeout
        ip = port_ = None
        while time.time() < end:
            try:
                sock.sendto(req, peer)
            except Exception:
                break
            # 可能收到别的包（如对方迟到 PUNCH），循环过滤出 STUN 应答
            deadline = min(end, time.time() + 0.4)
            while time.time() < deadline:
                try:
                    data, _ = sock.recvfrom(512)
                    if (data.startswith(STUN_A) and len(data) >= 17 and
                            data[3:11] == tag):
                        ip = socket.inet_ntoa(data[11:15])
                        port_ = struct.unpack(">H", data[15:17])[0]
                        break
                except socket.timeout:
                    break
                except Exception:
                    break
            if ip and port_:
                break
        sock.settimeout(old)
        sock.setblocking(False)   # 打洞阶段需要非阻塞
        if ip and port_:
            return ip, port_
    except Exception:
        pass
    return None, None


# ---- v3.3: 公共 STUN 兜底（中继 UDP 被防火墙封时仍能拿到公网端点） ----
# 标准 RFC5389 STUN，Binding Request → XOR-MAPPED-ADDRESS。
# 注意：用打洞 socket 本身发，NAT 映射端口与随后打洞一致；公共 STUN 拿到的
# 公网 IP 通常准，但对称 NAT 下端口只对"该 STUN 服务器"有效——所以它主要
# 用来判断 NAT 类型和提供端点候选，不强行当作打洞端点。
PUBLIC_STUN = (
    ("stun.miwifi.com", 3478),       # 小米，国内可达性好
    ("stun.qq.com", 3478),           # 腾讯
    ("stun.l.google.com", 19302),    # Google（国外/代理环境）
)


def _std_stun_probe(sock, host, port, timeout=1.0):
    """标准 STUN 探测，返回 NAT 映射后的 (ip, port)，失败 (None, None)。"""
    if sock is None:
        return None, None
    try:
        server = (socket.gethostbyname(host), int(port))
        tx = os.urandom(12)
        # Binding Request: type=0x0001 len=0 magic-cookie + transaction-id
        req = struct.pack(">HHI", 0x0001, 0, 0x2112A442) + tx
        old = sock.gettimeout()
        sock.setblocking(True)
        sock.settimeout(0.35)
        end = time.time() + timeout
        ip = port_ = None
        while time.time() < end and not ip:
            try:
                sock.sendto(req, server)
            except Exception:
                break
            deadline = min(end, time.time() + 0.4)
            while time.time() < deadline:
                try:
                    data, _ = sock.recvfrom(1024)
                except socket.timeout:
                    break
                except Exception:
                    break
                if len(data) < 20 or data[:2] != b"\x01\x01":   # Binding Success
                    continue
                if data[4:8] != struct.pack(">I", 0x2112A442):
                    continue
                # 遍历属性找 XOR-MAPPED-ADDRESS (0x0020)
                pos = 20
                while pos + 4 <= len(data):
                    atype, alen = struct.unpack(">HH", data[pos:pos + 4])
                    val = data[pos + 4:pos + 4 + alen]
                    pos += 4 + ((alen + 3) // 4) * 4
                    if atype == 0x0020 and len(val) >= 8:
                        p = struct.unpack(">H", val[2:4])[0] ^ 0x2112
                        raw = bytearray(val[4:8])
                        magic = b"\x21\x12\xa4\x42"
                        for i in range(4):
                            raw[i] ^= magic[i]
                        ip = socket.inet_ntoa(bytes(raw))
                        port_ = p
                        break
                    if atype == 0x0001 and len(val) >= 8:       # MAPPED-ADDRESS
                        port_ = struct.unpack(">H", val[2:4])[0]
                        ip = socket.inet_ntoa(val[4:8])
                        break
        sock.settimeout(old)
        sock.setblocking(False)
        return ip, port_
    except Exception:
        try:
            sock.setblocking(False)
        except Exception:
            pass
    return None, None


def _nat_port_interval(ports):
    """v3.19: 移植 nps 的 NAT 端口增量推断。
    对称 NAT 给不同目标分配映射端口时有规律（多为递增固定步长）。
    给 >=2 个映射端口，返回推断出的步长 interval（带符号）；否则 0。
    nps 原算法：interval = min(|p3-p2|, |p2-p1|)，p3<p1 时取负。"""
    ps = [int(p) for p in ports if p]
    if len(ps) < 2:
        return 0
    if len(ps) >= 3:
        step = min(abs(ps[-1] - ps[-2]), abs(ps[-2] - ps[-3]))
    else:
        step = abs(ps[1] - ps[0])
    if step <= 0 or step > 65535:
        return 0
    return -step if ps[-1] < ps[0] else step


def _predict_port_candidates(cands, interval, max_predict=6):
    """v3.19: 移植 nps 的端口预测——对已知公网端点，按其映射端口增量
    推算对端可能的后续端口，生成额外打洞候选。
    nps 会扫描 p3 ~ p3+interval*50（51个），这里收敛到每个端点 ±若干步长，
    避免候选爆炸拖慢打洞；interval 可信时才预测。"""
    if not interval:
        return []
    out = []
    seen = {(c["ip"], c["port"]) for c in cands}
    for c in cands:
        ip, p = c.get("ip"), int(c.get("port", 0))
        if not ip or not p:
            continue
        # 沿 interval 方向预测若干步；同时试反方向一步（对称NAT方向不定）
        offsets = [interval * k for k in (1, 2, 3, -1)]
        for off in offsets:
            np = p + off
            if 1 <= np <= 65535 and (ip, np) not in seen:
                seen.add((ip, np))
                out.append({"ip": ip, "port": np, "src": "predict"})
                if len(out) >= max_predict:
                    return out
    return out


def _discover_endpoints(sock, relay_host, relay_port, code, on_status=log):
    """v3.3 端点发现：中继 STUN + 公共 STUN，收集多个公网候选。
    返回 (stun_ip, stun_port, candidates)；candidates 为
    [{"ip":..., "port":..., "src":...}]，供多端点打洞逐个尝试。
    全部失败返回 (None, None, [])，不影响中继回退。"""
    cands = []
    stun_ip = stun_port = None
    # 1) 中继 STUN 多端口（v3.20 nps 核心）：向中继的 [port, port+1, port+2]
    #    各探一次。对称NAT对不同目标端口分配不同映射端口，据此算端口增量。
    #    服务端未升级（只监听主端口）时，额外端口探测静默失败，不影响主流程。
    probe_ports = []
    ip, p = _stun_probe(sock, relay_host, relay_port, code, timeout=1.4)
    if ip and p:
        stun_ip, stun_port = ip, p
        cands.append({"ip": ip, "port": p, "src": "relay-stun"})
        probe_ports.append(p)
        try:
            on_status(f"STUN(中继) 反射 → {ip}:{p}")
        except Exception:
            pass
        # 相邻端口探测（服务端需监听这些端口才有效）
        for off in range(1, STUN_PORT_SPAN + 1):
            ip2, p2 = _stun_probe(sock, relay_host, relay_port + off,
                                  code, timeout=0.8)
            if ip2 and p2:
                probe_ports.append(p2)
                try:
                    on_status(f"STUN(中继+{off}) 反射 → {ip2}:{p2}")
                except Exception:
                    pass
    # 2) 公共 STUN（v3.19 移植 nps）：
    #    旧版"第一个成功就 break"；现在全部探测，收集多个映射端口——
    #    不同 STUN 服务器=不同目标，对称 NAT 会给不同映射端口，
    #    据此推断端口增量并预测对端端口（nps 的核心穿透技巧）。
    # probe_ports 已在上面初始化（含中继端口）；收集所有映射端口算 interval
    for host, rport in PUBLIC_STUN[:3]:
        # 优化：已拿到2个相同映射端口=锥形NAT（无需端口预测），提前收手，
        # 避免为绝大多数用户平白多花 2 秒探测时间。
        if len(probe_ports) >= 2 and len(set(probe_ports)) == 1:
            break
        ip, p = _std_stun_probe(sock, host, rport, timeout=0.9)
        if ip and p:
            if stun_ip is None:      # 主端点仍取第一个成功的（兼容）
                stun_ip, stun_port = ip, p
            cands.append({"ip": ip, "port": p, "src": f"stun:{host}"})
            probe_ports.append(p)
            try:
                on_status(f"STUN(公共 {host}) 反射 → {ip}:{p}")
            except Exception:
                pass
    # 3) 端口预测：用收集到的多个映射端口推断 NAT 增量，生成预测候选
    if len(probe_ports) >= 2:
        interval = _nat_port_interval(probe_ports)
        if interval:
            preds = _predict_port_candidates(cands, interval)
            cands.extend(preds)
            try:
                on_status(f"NAT端口增量={interval}，预测 {len(preds)} 个候选端口")
            except Exception:
                pass
    return stun_ip, stun_port, cands


def _hole_punch(code, peer_ip, peer_port, sock=None, timeout=3.0,
                extra_peers=None, rounds=2, on_status=log):
    """UDP 打洞（带双向确认 + 多候选 + 多轮）：双方同时向所有候选端点发
    PUNCH，收到后回 PONG；只有收到对方 PONG 才算双向可达。

    v3.3 增强：
      * extra_peers：除主端点外的候选（UPnP 公网 / STUN / TCP 源 IP），
        同时打，谁先回 PONG 用谁——避免"只试一个端点、错了就失败"。
      * rounds：多轮重试，每轮间隔 0.6s。UDP 丢包或双方启动错开时，
        第二轮往往就成功了。

    返回 (sock, peer_addr) 成功，或 (None, None) 失败。"""
    own = sock is None
    if own:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("0.0.0.0", 0))
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
    except Exception:
        pass
    sock.setblocking(False)
    # 主端点 + 候选，去重保序（v3.41: 主端点可空，允许纯候选列表打洞）
    peers = []
    if peer_ip and int(peer_port):
        peers.append((peer_ip, int(peer_port)))
    for ep in (extra_peers or []):
        try:
            p = (ep.get("ip"), int(ep.get("port", 0)))
            if p[0] and p[1] and p not in peers:
                peers.append(p)
        except Exception:
            continue
    tag = hashlib.md5(code.encode()).digest()
    PUNCH, PONG = b"PU" + tag, b"PO" + tag
    state = {"pong": False, "addr": None, "seen": set()}

    def rx(deadline):
        while time.time() < deadline and not state["pong"]:
            try:
                data, addr = sock.recvfrom(64)
                if data.startswith(PUNCH):
                    state["seen"].add(addr)
                    try:
                        sock.sendto(PONG, addr)   # 回确认
                    except Exception:
                        pass
                elif data.startswith(PONG):
                    # PONG 带 md5(code) 标签，收到即证明对端能收到本端包且
                    # 身份正确，直接采信。不要等 PUNCH 先到（有竞态会误弃）。
                    state["addr"] = addr
                    state["pong"] = True
            except BlockingIOError:
                time.sleep(0.008)
            except Exception:
                break

    per_round = max(timeout, 1.0) / max(rounds, 1)
    for rnd in range(max(rounds, 1)):
        deadline = time.time() + per_round
        t = threading.Thread(target=rx, args=(deadline,), daemon=True)
        t.start()
        while time.time() < deadline and not state["pong"]:
            for peer in peers:
                try:
                    sock.sendto(PUNCH, peer)
                except OSError:
                    # 某个候选不可达（Windows 上对私网/不可路由地址抛 10051）
                    # 只跳过该候选，绝不能中断其余候选的打洞
                    continue
                except Exception:
                    continue
            time.sleep(0.1)
        t.join(timeout=0.2)
        if state["pong"] and state["addr"]:
            try:
                on_status(f"P2P 打洞成功（第 {rnd + 1} 轮，{len(peers)} 个候选）")
            except Exception:
                pass
            return sock, state["addr"]
        if rnd + 1 < rounds:
            time.sleep(0.5)               # 让双方错开的打洞节奏对齐
    if own:
        sock.close()
    return None, None


def p2p_confirm(ch, timeout=4.0, tag="v4"):
    """v3.14: 经中继通道与对端交换 P2P 成功确认（双向）。
    打洞成功后调用：先发 T_ICE_OK，再等对端的 T_ICE_OK。
    只有双方都成功（都发了 OK）才会都收到 → 都切换，杜绝通道不对称。
    打洞期间辅助消息线程尚未启动，所以必须在这里【主动收】，否则确认丢失。

    v3.41: T_ICE_OK 负载携带路径标签（"v4"/"v6"），双方必须选中同一地址族
    才切换。否则一端 IPv6 成功、一端 IPv4 成功时会出现通道不对称而黑屏；
    标签不一致时双方都退回中继。旧端发送 b"ok" 视为 "v4"，保持兼容。
    返回 True=对端确认成功且路径一致；False=超时/失败（保持中继）。"""
    if ch is None:
        return False
    want = (tag or "v4").encode()
    try:
        ch.send(T_ICE_OK, want)
    except Exception:
        return False
    ch.settimeout(timeout) if hasattr(ch, "settimeout") else None
    deadline = time.time() + timeout
    try:
        while time.time() < deadline:
            try:
                mt, data = ch.recv(timeout=max(0.1, deadline - time.time()))
            except (socket.timeout, TimeoutError):
                continue
            except Exception:
                return False
            if mt == T_ICE_OK:
                if data == want or (want == b"v4" and data == b"ok"):
                    return True
                debug(f"P2P confirm path mismatch: local={want!r} peer={data!r}")
                return False
            # 其它消息（打洞期一般没有）忽略，继续等确认
    finally:
        pass
    return False


def send_magic_packet(mac, port=9):
    """v3.39: Wake-on-LAN 魔包（6×0xFF + 16×MAC）发往广播地址。
    先发定向广播（网卡 WoL 通常只认广播帧），失败再试受限广播。
    返回 True=至少一个包发出。"""
    import struct as _st
    b = b"\xff" * 6 + mac.to_bytes(6, "big") * 16
    targets = []
    try:
        ifaces = socket.getaddrinfo(socket.gethostname(), None)
        seen = set()
        for item in ifaces:
            ip = item[4][0]
            if ip in seen or not ip or ip == "127.0.0.1" or ip.startswith("169.254"):
                continue
            seen.add(ip)
            parts = ip.split(".")
            if len(parts) == 4 and all(p.isdigit() for p in parts):
                targets.append(f"{parts[0]}.{parts[1]}.{parts[2]}.255:{port}")
    except Exception:
        pass
    targets.append(f"255.255.255.255:{port}")
    for t in targets:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.sendto(b, (t.split(":")[0], int(t.split(":")[1])))
            s.close()
            return True
        except Exception:
            continue
    return False


PIPE_PREFIX = "RemoteUnlock__"


def _is_system_process():
    """判断当前进程是否以 NT AUTHORITY\\SYSTEM（SID S-1-5-18）运行。"""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        a = ctypes.WinDLL("advapi32", use_last_error=True)
        k.GetCurrentProcess.restype = wintypes.HANDLE
        k.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                       ctypes.POINTER(wintypes.HANDLE)]
        tok = wintypes.HANDLE()
        if not k.OpenProcessToken(k.GetCurrentProcess(), 0x00000008,
                                  ctypes.byref(tok)):
            return False
        class SID_AND_ATTR(ctypes.Structure):
            _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]
        tu = SID_AND_ATTR()
        n = wintypes.DWORD()
        if not a.GetTokenInformation(tok, 1, ctypes.byref(tu),
                                     ctypes.sizeof(tu), ctypes.byref(n)):
            return False
        psid = tu.Sid
        rev = ctypes.c_ubyte.from_address(psid).value
        cnt = ctypes.c_ubyte.from_address(psid + 1).value
        auth = bytes((ctypes.c_ubyte * 6).from_address(psid + 2))
        subs = [ctypes.c_uint32.from_address(psid + 8 + 4 * i).value
                for i in range(cnt)]
        return rev == 1 and auth == b"\x00\x00\x00\x00\x00\x05" and subs == [18]
    except Exception:
        return False


def _active_desktop_name():
    """返回当前输入桌面名（'Winlogon' = 锁屏或 UAC 安全桌面已激活）。"""
    if sys.platform != "win32":
        return ""
    try:
        import ctypes
        from ctypes import wintypes
        u = ctypes.WinDLL("user32", use_last_error=True)
        u.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL,
                                       wintypes.DWORD]
        u.OpenInputDesktop.restype = wintypes.HANDLE
        u.GetUserObjectInformationW.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
            wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        u.CloseDesktop.argtypes = [wintypes.HANDLE]
        h = u.OpenInputDesktop(0, False, 0x0001)
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(256)
            n = wintypes.DWORD()
            if u.GetUserObjectInformationW(h, 2, buf, 512,
                                           ctypes.byref(n)):
                return buf.value
        finally:
            u.CloseDesktop(h)
    except Exception:
        pass
    return ""


def _secure_send_input(x, y, vk=None, click=True):
    """v3.39: 在 Winlogon 安全桌面（锁屏/UAC 弹窗所在桌面）注入输入。
    OpenDesktop("Winlogon") + SetThreadDesktop 后，本线程的 SendInput 就落在
    安全桌面——不 SwitchDesktop、不影响当前显示。返回 (ok, err)。
    v3.53.2: Winlogon 桌面 DACL 仅向 SYSTEM 开放，管理员提权（无
    SeTcbPrivilege）必然 ERROR_ACCESS_DENIED(5)。
    v3.54: 仅在 Winlogon 桌面真正激活时注入，并在独立线程中限时执行，
    避免无 UAC/锁屏时向不可见安全桌面 SendInput 挂起。"""
    # 安全桌面未激活时注入会阻塞等待输入队列，直接给出明确提示
    desk = _active_desktop_name()
    if desk != "Winlogon":
        return False, (f"当前未处于 Winlogon 安全桌面"
                       f"（活动桌面：{desk or '未知'}），无需注入")

    def _inject():
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.OpenDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                                        wintypes.BOOL, wintypes.DWORD]
        user32.OpenDesktopW.restype = wintypes.HANDLE
        user32.SetThreadDesktop.argtypes = [wintypes.HANDLE]
        user32.CloseDesktop.argtypes = [wintypes.HANDLE]
        user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        user32.SendInput.argtypes = [wintypes.UINT, ctypes.c_void_p,
                                     ctypes.c_int]
        # DESKTOP_READOBJECTS|ENUMERATE|WRITEOBJECTS|SWITCHDESKTOP
        hDesk = user32.OpenDesktopW("Winlogon", 0, False,
                                     0x0001 | 0x0040 | 0x0080 | 0x0100)
        if not hDesk:
            err = ctypes.get_last_error()
            if err in (5, 1314):
                why = ("Winlogon 安全桌面仅允许 NT AUTHORITY\\SYSTEM"
                       "（需 SeTcbPrivilege），管理员提权不足，须以 SYSTEM 运行助手")
            elif err == 2:
                why = "当前会话无 Winlogon 桌面"
            else:
                why = f"系统错误 {err}"
            return False, f"OpenDesktop(Winlogon) 失败：{why}（err={err}）"
        try:
            if not user32.SetThreadDesktop(hDesk):
                return False, "SetThreadDesktop 失败"
            # SendInput 坐标是安全桌面的客户区坐标（与物理屏幕一致）
            if click:
                user32.SetCursorPos(int(x), int(y))
                down = wintypes.DWORD(0x0002)   # MOUSEEVENTF_LEFTDOWN
                up = wintypes.DWORD(4)          # MOUSEEVENTF_LEFTUP
                for ev in (down, up):
                    ie = ctypes.wintypes.INPUT(
                        type=0, union=ctypes.wintypes.INPUT_UNION(
                            mi=ctypes.wintypes.MOUSEINPUT(
                                dx=0, dy=0, mouseData=0,
                                dwFlags=ev.value, time=0, dwExtraInfo=0)))
                    user32.SendInput(1, ctypes.byref(ie), ctypes.sizeof(ie))
            if vk:
                for flag in (0, 2):            # keydown + keyup
                    ie = ctypes.wintypes.INPUT(
                        type=1, union=ctypes.wintypes.INPUT_UNION(
                            ki=ctypes.wintypes.KEYBDINPUT(
                                wVk=vk, wScan=0, dwFlags=flag,
                                time=0, dwExtraInfo=0)))
                    user32.SendInput(1, ctypes.byref(ie), ctypes.sizeof(ie))
            return True, ""
        finally:
            try:
                user32.CloseDesktop(hDesk)
            except Exception:
                pass

    res = []
    t = threading.Thread(target=lambda: res.append(_inject()), daemon=True)
    t.start()
    t.join(3.0)
    if not res:
        return False, "安全桌面注入超时（桌面未响应）"
    return res[0]


def _unlock_helper_running(code, timeout=0.3):
    """仅检测解锁助手命名管道是否存在，不建立连接、不干扰助手。"""
    if sys.platform != "win32":
        return False
    try:
        import win32pipe
        win32pipe.WaitNamedPipe("\\\\.\\pipe\\" + PIPE_PREFIX + str(code),
                                int(timeout * 1000))
        return True
    except Exception:
        return False


def _pipe_unlock_send(code, cmd, timeout=3.0):
    """v3.39: 向本机解锁助手发指令的模块级实现（Host/App 共用）。
    返回 (ok, msg)。"""
    if sys.platform != "win32":
        return False, "仅 Windows 支持"
    try:
        import win32pipe, win32file
        full = "\\\\.\\pipe\\" + PIPE_PREFIX + str(code)
        # pywin32 的 WaitNamedPipe 成功时返回 None（不能当布尔用），
        # 失败/超时才抛异常——用异常驱动
        try:
            win32pipe.WaitNamedPipe(full, int(timeout * 1000))
        except Exception:
            return False, "解锁助手未运行（需先以管理员启动）"
        pipe = win32file.CreateFile(
            full, win32file.GENERIC_READ | win32file.GENERIC_WRITE,
            0, None, win32file.OPEN_EXISTING, 0, None)
        try:
            import json as _json
            win32file.WriteFile(pipe, _json.dumps(cmd).encode())
            _hr, resp = win32file.ReadFile(pipe, 64)
            msg = resp.decode("utf-8", "ignore")
            return msg == "OK", msg
        finally:
            win32file.CloseHandle(pipe)
    except Exception as e:
        # WaitNamedPipe 在管道不存在时抛异常（pywin32 行为），
        # 统一映射为"未运行"——其余异常保留原文
        if "WaitNamedPipe" in str(e) or "找不到" in str(e):
            return False, "解锁助手未运行（需先以管理员启动）"
        return False, str(e)[:60]


def _enum_display_names():
    """v3.39: 枚举本机显示设备（EnumDisplayDevicesW），返回
    [(设备名, 是否主显示器, 是否启用)]。失败返回 []。"""
    if sys.platform != "win32":
        return []
    try:
        import ctypes
        from ctypes import sizeof, byref, windll
        user32 = windll.user32
        names = []
        for i in range(8):
            class DISPLAY_DEVICEW(ctypes.Structure):
                _fields_ = [("cb", ctypes.c_ulong),
                            ("DeviceName", ctypes.c_wchar * 32),
                            ("DeviceString", ctypes.c_wchar * 128),
                            ("StateFlags", ctypes.c_ulong),
                            ("DeviceID", ctypes.c_wchar * 128),
                            ("DeviceKey", ctypes.c_wchar * 128)]
            d = DISPLAY_DEVICEW()
            d.cb = sizeof(d)
            if not user32.EnumDisplayDevicesW(None, i, byref(d), 0):
                break
            if not d.DeviceName:
                break
            active = bool(d.StateFlags & 0x00000001)   # DISPLAY_DEVICE_ACTIVE
            primary = bool(d.StateFlags & 0x00000004)  # DISPLAY_DEVICE_PRIMARY
            names.append((d.DeviceName, primary, active))
        return names
    except Exception:
        return []


def _set_extend_topology():
    """v3.39: 把所有已接显示器设为扩展模式（SetDisplayConfig
    SDC_TOPOLOGY_EXTEND|SDC_APPLY）——虚拟显示器装好后用它启用。
    返回 (ok, msg)。"""
    if sys.platform != "win32":
        return False, "仅 Windows"
    try:
        import ctypes
        user32 = ctypes.windll.user32
        # SDC_TOPOLOGY_EXTEND=0x4, SDC_APPLY=0x80
        ret = user32.SetDisplayConfig(0, None, 0, None, 0x4 | 0x80)
        if ret == 0:  # ERROR_SUCCESS
            return True, "已切换为扩展模式（全部显示器启用）"
        return False, f"SetDisplayConfig 返回 {ret}"
    except Exception as e:
        return False, str(e)[:60]


def run_unlock_helper(code):
    r"""v3.39: 锁屏/UAC 远程解锁助手（管理员运行）。
    监听命名管道 \\.\pipe\RemoteUnlock__<code>，收到 JSON 命令后在
    Winlogon 安全桌面执行点击/按键，供远程点 UAC"是"、唤醒后解锁等场景。
    用法：remote_host.exe --unlock-helper --code 666666（需管理员）。"""
    import json as _json
    if sys.platform != "win32":
        print("解锁助手仅支持 Windows")
        return 1
    pipename = PIPE_PREFIX + str(code)
    full = "\\\\.\\pipe\\" + pipename
    # v3.53.2: 单实例保护——重复启动会导致多个 onefile exe 各自解压
    # 一份 _MEIxxxxx 并争抢同一管道，退出时触发 PyInstaller 临时目录清理警告
    if _unlock_helper_running(code, timeout=0.2):
        print(f"解锁助手已在运行（{pipename}），本次退出以避免重复实例。",
              flush=True)
        return 0
    import time as _t
    import win32pipe, win32file
    if not _is_system_process():
        print("提示：当前不是 SYSTEM。Winlogon 安全桌面仅向 SYSTEM 开放，"
              "解锁测试会返回 ERROR_ACCESS_DENIED(5)；请以 SYSTEM 方式运行助手。",
              flush=True)
    print(f"解锁助手就绪：{pipename}（等待指令… Ctrl+C 退出）", flush=True)
    while True:
        try:
            pipe = win32pipe.CreateNamedPipe(
                full, win32pipe.PIPE_ACCESS_DUPLEX,
                # v3.39: 用字节模式（消息模式在并发读写下偶发
                # ERROR_NO_DATA 竞态，字节模式实测稳定）
                win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_READMODE_BYTE
                | win32pipe.PIPE_WAIT, 1, 65536, 65536, 0, None)
            if pipe == win32file.INVALID_HANDLE_VALUE:
                print("创建管道失败（是否已有助手在运行？）", flush=True)
                _t.sleep(1)
                continue
            win32pipe.ConnectNamedPipe(pipe, None)
            # 读一条命令（最多 4KB）——pywin32 ReadFile 返回 (hr, data)
            hr, raw = win32file.ReadFile(pipe, 4096)
            cmd = _json.loads(raw.decode("utf-8", "ignore"))
            action = cmd.get("action", "")
            ok, err = False, ""
            if action == "click":
                ok, err = _secure_send_input(int(cmd.get("x", 0)),
                                             int(cmd.get("y", 0)))
            elif action == "key":
                ok, err = _secure_send_input(0, 0, vk=int(cmd.get("vk", 0)))
            elif action == "enter":
                ok, err = _secure_send_input(0, 0, vk=0x0D)
            elif action == "quit":
                ok, err = True, ""
            else:
                err = f"未知指令 {action}"
            win32file.WriteFile(pipe, ("OK" if ok else "ERR:" + err).encode())
            win32pipe.DisconnectNamedPipe(pipe)
            win32file.CloseHandle(pipe)
            if action == "quit":
                print("解锁助手收到退出指令，正常关闭。", flush=True)
                return 0
        except Exception as e:
            print(f"助手异常（{e}），1 秒后重试", flush=True)
            _t.sleep(1)


# ========================= v3.54: SYSTEM 解锁服务 =========================
UNLOCK_SVC_TASK = "RemoteUnlockSvc"


def _unlock_svc_stop_flag():
    return os.path.join(
        os.path.dirname(os.path.abspath(cfg_path())), "unlock_svc.stop")


def _is_admin_win():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _wts_console_session():
    try:
        s = int(ctypes.WinDLL("kernel32").WTSGetActiveConsoleSessionId())
        return s if s > 0 and s != 0xFFFFFFFF else 0
    except Exception:
        return 0


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_uint32), ("lpReserved", ctypes.c_wchar_p),
                ("lpDesktop", ctypes.c_wchar_p), ("lpTitle", ctypes.c_wchar_p),
                ("dwX", ctypes.c_uint32), ("dwY", ctypes.c_uint32),
                ("dwXSize", ctypes.c_uint32), ("dwYSize", ctypes.c_uint32),
                ("dwXCountChars", ctypes.c_uint32),
                ("dwYCountChars", ctypes.c_uint32),
                ("dwFillAttribute", ctypes.c_uint32), ("dwFlags", ctypes.c_uint32),
                ("wShowWindow", ctypes.c_uint16), ("cbReserved2", ctypes.c_uint16),
                ("lpReserved2", ctypes.c_void_p),
                ("hStdInput", ctypes.c_void_p),
                ("hStdOutput", ctypes.c_void_p),
                ("hStdError", ctypes.c_void_p)]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", ctypes.c_void_p), ("hThread", ctypes.c_void_p),
                ("dwProcessId", ctypes.c_uint32), ("dwThreadId", ctypes.c_uint32)]


def _start_helper_as_system(exe, code, session):
    """把自身 SYSTEM 令牌的 SessionId 改为活动交互会话，再以 SYSTEM
    启动解锁助手。创建出的助手位于用户会话中，可打开 Winlogon 安全桌面。
    返回 (done_event, proc_info)。"""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    a = ctypes.WinDLL("advapi32", use_last_error=True)
    k.GetCurrentProcess.restype = ctypes.c_void_p
    k.OpenProcessToken.argtypes = [ctypes.c_void_p, ctypes.c_uint32,
                                   ctypes.POINTER(ctypes.c_void_p)]
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    a.DuplicateTokenEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32,
                                   ctypes.c_void_p, ctypes.c_uint32,
                                   ctypes.c_uint32,
                                   ctypes.POINTER(ctypes.c_void_p)]
    a.SetTokenInformation.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                      ctypes.c_void_p, ctypes.c_uint32]
    a.CreateProcessAsUserW.argtypes = [
        ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_uint32,
        ctypes.c_void_p, ctypes.c_wchar_p,
        ctypes.POINTER(_STARTUPINFOW), ctypes.POINTER(_PROCESS_INFORMATION)]
    tok = ctypes.c_void_p()
    dup = ctypes.c_void_p()
    if not k.OpenProcessToken(k.GetCurrentProcess(), 0x000F01FF,
                              ctypes.byref(tok)):
        raise OSError(f"OpenProcessToken err={ctypes.get_last_error()}")
    try:
        if not a.DuplicateTokenEx(tok, 0x000F01FF, None, 2, 1,
                                  ctypes.byref(dup)):
            raise OSError(f"DuplicateTokenEx err={ctypes.get_last_error()}")
        sid = ctypes.c_uint32(int(session))
        # TokenSessionId = 12
        if not a.SetTokenInformation(dup, 12, ctypes.byref(sid),
                                     ctypes.sizeof(sid)):
            raise OSError(f"SetTokenInformation err={ctypes.get_last_error()}")
        si = _STARTUPINFOW()
        si.cb = ctypes.sizeof(si)
        pi = _PROCESS_INFORMATION()
        cmd = ctypes.create_unicode_buffer(
            f'"{exe}" --unlock-helper --code {code}')
        if not a.CreateProcessAsUserW(dup, None, cmd, None, None,
                                      False, 0, None, None,
                                      ctypes.byref(si), ctypes.byref(pi)):
            raise OSError(f"CreateProcessAsUserW err={ctypes.get_last_error()}")
    finally:
        if dup.value:
            k.CloseHandle(dup)
        if tok.value:
            k.CloseHandle(tok)
    done = threading.Event()

    def _wait():
        k.WaitForSingleObject(pi.hProcess, 0xFFFFFFFF)
        done.set()

    threading.Thread(target=_wait, daemon=True).start()
    return done, pi


def run_unlock_svc_boot(code, on_status=log):
    """由 SYSTEM 计划任务 RemoteUnlockSvc 启动（Session 0）：
    持续把解锁助手注入当前交互会话并守护其运行。"""
    if sys.platform != "win32":
        return 1
    import time as _t
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    k.CreateMutexW.restype = ctypes.c_void_p
    mtx = k.CreateMutexW(None, 0, "Global\\RemoteUnlockBoot_" + str(code))
    if mtx and ctypes.get_last_error() == 183:   # ERROR_ALREADY_EXISTS
        return 0
    stop_flag = _unlock_svc_stop_flag()
    try:
        if os.path.exists(stop_flag):
            os.remove(stop_flag)
    except Exception:
        pass
    while True:
        if os.path.exists(stop_flag):
            break
        sess = _wts_console_session()
        if not sess:
            _t.sleep(2)
            continue
        try:
            done, pi = _start_helper_as_system(sys.executable, code, sess)
            on_status(f"SYSTEM 解锁助手已注入会话 {sess}，pid={pi.dwProcessId}")
            while not done.wait(1):
                if os.path.exists(stop_flag):
                    _pipe_unlock_send(code, {"action": "quit"}, timeout=0.5)
                    done.wait(3)
                    break
        except Exception as e:
            on_status(f"SYSTEM 解锁助手启动失败：{e}")
        _t.sleep(2)
    try:
        if os.path.exists(stop_flag):
            os.remove(stop_flag)
    except Exception:
        pass
    return 0


def install_unlock_svc(code, on_status=log):
    """安装以 SYSTEM 运行的解锁计划任务（需管理员），并立即启动一次。"""
    if sys.platform != "win32":
        return False, "仅 Windows 支持"
    if not _is_admin_win():
        return False, "需要以管理员身份运行"
    exe = sys.executable
    tr = f'"{exe}" --unlock-svc-boot --code {code}'
    if not getattr(sys, "frozen", False):
        tr = (f'"{exe}" "{os.path.abspath(__file__)}" '
              f'--unlock-svc-boot --code {code}')
    try:
        r = subprocess.run(
            ["schtasks", "/Create", "/TN", UNLOCK_SVC_TASK, "/TR", tr,
             "/SC", "ONSTART", "/RU", "SYSTEM", "/RL", "HIGHEST", "/F"],
            capture_output=True, text=True, encoding="gbk",
            errors="replace", timeout=15, **_sub_nw())
        if r.returncode:
            return False, (r.stderr or r.stdout).strip()[:120]
        r2 = subprocess.run(
            ["schtasks", "/Run", "/TN", UNLOCK_SVC_TASK],
            capture_output=True, text=True, encoding="gbk",
            errors="replace", timeout=15, **_sub_nw())
        if r2.returncode:
            return False, (r2.stderr or r2.stdout).strip()[:120]
        _cfg_update(unlock_svc_code=str(code))
        on_status(f"SYSTEM 解锁服务已安装并启动（任务 {UNLOCK_SVC_TASK}）")
        return True, "已安装并启动"
    except Exception as e:
        return False, str(e)[:120]


def uninstall_unlock_svc(code=None):
    """停止并卸载 SYSTEM 解锁计划任务，通知助手优雅退出。"""
    if sys.platform != "win32":
        return False, "仅 Windows 支持"
    if not code:
        code = _cfg_read().get("unlock_svc_code", MESH_GROUP_DEF)
    try:
        with open(_unlock_svc_stop_flag(), "w", encoding="utf-8") as f:
            f.write("stop")
    except Exception:
        pass
    _pipe_unlock_send(code, {"action": "quit"}, timeout=0.8)
    out = []
    for args in (["/End", "/TN", UNLOCK_SVC_TASK],
                 ["/Delete", "/TN", UNLOCK_SVC_TASK, "/F"]):
        try:
            r = subprocess.run(["schtasks"] + args,
                               capture_output=True, text=True,
                               encoding="gbk", errors="replace", timeout=15,
                               **_sub_nw())
            if r.returncode and "找不到" not in (r.stderr + r.stdout):
                out.append((r.stderr or r.stdout).strip()[:80])
        except Exception as e:
            out.append(str(e)[:80])
    return not out, ("；".join(out) if out else "已卸载")


def unlock_svc_status(code=None):
    """返回 SYSTEM 解锁任务与助手运行状态。"""
    if sys.platform != "win32":
        return {"installed": False, "helper": False}
    if not code:
        code = _cfg_read().get("unlock_svc_code", MESH_GROUP_DEF)
    try:
            r = subprocess.run(["schtasks", "/Query", "/TN", UNLOCK_SVC_TASK],
                               capture_output=True, text=True,
                               encoding="gbk", errors="replace", timeout=8,
                               **_sub_nw())
            installed = r.returncode == 0
    except Exception:
        installed = False
    return {"installed": installed, "helper": _unlock_helper_running(code, 0.3),
            "code": str(code)}


# ==================== v3.55: SYSTEM Mesh 服务（一次解决权限+驱动） ====================
def _mesh_svc_stop_flag():
    return os.path.join(os.path.dirname(os.path.abspath(cfg_path())),
                        "mesh_svc.stop")


def _mesh_svc_state_path():
    return os.path.join(os.path.dirname(os.path.abspath(cfg_path())),
                        "mesh_svc_state.json")


def _mesh_svc_write_state(d):
    try:
        d = dict(d or {})
        d["ts"] = time.time()
        with open(_mesh_svc_state_path(), "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
    except Exception:
        pass


def _mesh_svc_read_state():
    try:
        with open(_mesh_svc_state_path(), encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def run_mesh_svc_boot(group=None, vip=None, wg_port=None, on_status=debug):
    """以 SYSTEM 常驻运行 Mesh：自动装内嵌 Wintun 驱动，按 cfg.mesh 启停。"""
    if sys.platform != "win32":
        return 1
    import re as _re
    group = str(group or _cfg_read().get("mesh_group", MESH_GROUP_DEF))
    vip = str(vip or _cfg_read().get("mesh_vip", MESH_VIP_DEF))
    wg_port = int(wg_port or _cfg_read().get("mesh_wg_port", 51820) or 51820)
    try:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        mtx_name = "Global\\RemoteMeshBoot_" + _re.sub(r"\W", "_", group)
        mtx = k.CreateMutexW(None, 0, mtx_name)
        if mtx and ctypes.get_last_error() == 183:
            on_status("Mesh SYSTEM 服务已在运行，跳过重复实例")
            return 0
    except Exception:
        pass
    stop_flag = _mesh_svc_stop_flag()
    try:
        if os.path.exists(stop_flag):
            os.remove(stop_flag)
    except Exception:
        pass
    diag = {}
    try:
        import wgmesh as W
        diag = W.WintunAdapter.diagnose()
    except Exception as e:
        on_status(f"Mesh SYSTEM：wgmesh 加载失败 {e}")
    on_status(f"Mesh SYSTEM 服务已启动：组={group} vip={vip} "
              f"dll={diag.get('dll')} driver={diag.get('driver')} "
              f"admin={diag.get('admin')} system={diag.get('system')}")
    svc = None
    try:
        while not os.path.exists(stop_flag):
            try:
                want = int(_cfg_read().get("mesh", 1))
            except Exception:
                want = 1
            try:
                if want and (not svc or not svc.alive):
                    svc = MeshService(
                        group=group, vip=vip, server=HOST_SERVER, port=HOST_PORT,
                        wg_port=wg_port, on_status=on_status)
                    ok = svc.start()
                    on_status(f"Mesh SYSTEM 数据面：{'已启动' if ok else '启动失败'}"
                              f"（组 {group} · {vip}）")
                    if not ok:
                        svc = None
                elif not want and svc:
                    svc.stop()
                    svc = None
                try:
                    import wgmesh as W
                    diag = W.WintunAdapter.diagnose()
                except Exception:
                    pass
                st = svc.status() if (svc and svc.alive) else {"running": False}
                st.update({"group": group, "vip": vip,
                           "driver": diag.get("driver", 0),
                           "system": True})
                _mesh_svc_write_state(st)
            except Exception as e:
                # v3.55.2: 单次异常不得让 SYSTEM 计划任务退出（上次结果=1）
                on_status(f"Mesh SYSTEM 守护异常：{str(e)[:120]}，2s 后自愈")
                try:
                    if svc:
                        svc.stop()
                except Exception:
                    pass
                svc = None
                _mesh_svc_write_state({"running": False, "group": group,
                                       "vip": vip, "error": str(e)[:120]})
            time.sleep(1.5)
    finally:
        if svc:
            try:
                svc.stop()
            except Exception:
                pass
        _mesh_svc_write_state({"running": False, "group": group, "vip": vip})
        try:
            if os.path.exists(stop_flag):
                os.remove(stop_flag)
        except Exception:
            pass
    return 0


def install_mesh_svc(group=None, vip=None, wg_port=None, on_status=debug):
    """安装 SYSTEM Mesh 计划任务（需管理员）；SYSTEM 自动装驱动并常驻。"""
    if sys.platform != "win32":
        return False, "仅 Windows 支持"
    if not _is_admin_win():
        return False, "需要管理员权限（点击「一键安装」会自动请求 UAC）"
    c = _cfg_read()
    group = str(group or c.get("mesh_group", MESH_GROUP_DEF))
    vip = str(vip or c.get("mesh_vip", MESH_VIP_DEF))
    wg_port = int(wg_port or c.get("mesh_wg_port", 51820) or 51820)
    exe = sys.executable
    tr = (f'"{exe}" --mesh-svc-boot --group {group} '
          f'--vip {vip} --wg-port {wg_port}')
    if not getattr(sys, "frozen", False):
        tr = f'"{exe}" "{os.path.abspath(__file__)}" ' + tr
    try:
        r = subprocess.run(
            ["schtasks", "/Create", "/TN", MESH_SVC_TASK, "/TR", tr,
             "/SC", "ONSTART", "/RU", "SYSTEM", "/RL", "HIGHEST", "/F"],
            capture_output=True, text=True, encoding="gbk",
            errors="replace", timeout=15, **_sub_nw())
        if r.returncode:
            return False, (r.stderr or r.stdout).strip()[:160]
        r2 = subprocess.run(
            ["schtasks", "/Run", "/TN", MESH_SVC_TASK],
            capture_output=True, text=True, encoding="gbk",
            errors="replace", timeout=15, **_sub_nw())
        if r2.returncode:
            return False, (r2.stderr or r2.stdout).strip()[:160]
        _cfg_update(mesh=1, mesh_service=1, mesh_group=group,
                    mesh_vip=vip, mesh_wg_port=wg_port)
        _MESH_SVC_CACHE.update({"ts": time.time(), "installed": True})
        on_status(f"Mesh SYSTEM 服务已安装并启动（任务 {MESH_SVC_TASK}）")
        return True, f"已安装并启动（驱动由 SYSTEM 自动安装）"
    except Exception as e:
        return False, str(e)[:160]


def uninstall_mesh_svc():
    """停止并卸载 SYSTEM Mesh 服务。"""
    if sys.platform != "win32":
        return False, "仅 Windows 支持"
    try:
        with open(_mesh_svc_stop_flag(), "w", encoding="utf-8") as f:
            f.write("stop")
    except Exception:
        pass
    out = []
    for args in (["/End", "/TN", MESH_SVC_TASK],
                 ["/Delete", "/TN", MESH_SVC_TASK, "/F"]):
        try:
            r = subprocess.run(["schtasks"] + args,
                               capture_output=True, text=True,
                               encoding="gbk", errors="replace", timeout=15,
                               **_sub_nw())
            if r.returncode and "找不到" not in (r.stderr + r.stdout):
                out.append((r.stderr or r.stdout).strip()[:80])
        except Exception as e:
            out.append(str(e)[:80])
    _cfg_update(mesh=0, mesh_service=0)
    _MESH_SVC_CACHE.update({"ts": time.time(), "installed": False})
    return (not out), ("已卸载 Mesh SYSTEM 服务" if not out else "；".join(out))


_MESH_SVC_CACHE = {"ts": 0.0, "installed": False}


def _mesh_svc_query_installed():
    """查询计划任务是否存在（带 20 秒缓存，避免 GUI 高频调用 schtasks）。"""
    now = time.time()
    if now - _MESH_SVC_CACHE["ts"] < 20.0:
        return _MESH_SVC_CACHE["installed"]
    installed = False
    if sys.platform == "win32":
        try:
            r = subprocess.run(["schtasks", "/Query", "/TN", MESH_SVC_TASK],
                               capture_output=True, text=True,
                               encoding="gbk", errors="replace", timeout=8,
                               **_sub_nw())
            installed = r.returncode == 0
        except Exception:
            installed = False
    _MESH_SVC_CACHE.update({"ts": now, "installed": installed})
    return installed


def mesh_svc_status(quick=False):
    """返回 Mesh SYSTEM 服务、Wintun DLL/驱动与权限状态。

    quick=True 供 GUI 轮询：只读状态文件 + 缓存，不启动 schtasks / 不重复加载 DLL。
    """
    installed = _mesh_svc_query_installed()
    st = _mesh_svc_read_state()
    fresh = (time.time() - float(st.get("ts", 0))) < 6.0
    running = bool(installed and fresh and st.get("running"))
    d = {"installed": installed, "running": running, "state": st}
    if not quick:
        try:
            import wgmesh as W
            d.update(W.WintunAdapter.diagnose())
        except Exception:
            pass
    else:
        d["driver"] = st.get("driver", 0)
    return d


def _elevate_mesh_svc(group=None, vip=None, wg_port=None):
    """GUI 一键安装：已是管理员直接装；否则拉起一次 UAC 提权安装。"""
    if sys.platform != "win32":
        return False, "仅 Windows 支持"
    c = _cfg_read()
    group = str(group or c.get("mesh_group", MESH_GROUP_DEF))
    vip = str(vip or c.get("mesh_vip", MESH_VIP_DEF))
    wg_port = int(wg_port or c.get("mesh_wg_port", 51820) or 51820)
    if _is_admin_win():
        return install_mesh_svc(group, vip, wg_port)
    exe = sys.executable
    params = (f'--install-mesh-svc --group {group} '
              f'--vip {vip} --wg-port {wg_port}')
    if not getattr(sys, "frozen", False):
        params = f'"{os.path.abspath(__file__)}" ' + params
    try:
        ret = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", exe, params, None, 1)
        if ret > 32:
            return True, "已请求以管理员安装 Mesh 服务（UAC 确认一次即可）"
        return False, "UAC 提权被取消或失败"
    except Exception as e:
        return False, str(e)[:120]


# ========================= v3: H264 编解码（PyAV） =========================
class H264Encoder:
    """H264 整帧编码器：优先硬件（NVENC/QSV/AMF），失败回退 libx264 软件。

    v3.4 清晰度增强（文字/UI 优先，对标 ToDesk）：
      * libx264 用 yuv444p（4:4:4，无色度抽样）——基准测试同一文字画面
        PSNR 从 35.6dB(yuv420p) 升到 45.1dB，且帧更小、带宽更低。
      * CRF 18（视觉近无损）+ veryfast（比 ultrafast 压缩率高很多）。
      * 硬件编码器不支持 444，用 yuv420p + 高码率 + 高质量档位。
      * 解码端是软件 PyAV，已验证能解 yuv444p 的 High 4:4:4 流。
    """
    # v3.17.7: 编码器自动选择降级链。
    #   H.264 : NVENC → libx264 软编
    #   H.265 : NVENC → QSV → AMF → libx265 软编（v3.39: 补齐 Intel/AMD
    #           硬编——此前只有 NVENC，Intel/AMD 机器 HEVC 只能落软编，
    #           被自动探测跳过，等于 HEVC 形同虚设）
    #   AV1   : NVENC → QSV → AMF → SVT-AV1（v3.18.7: 按硬件自动识别，
    #           哪个能编能回解用哪个；全失败则上层回退 H264）
    # 【重要】WMF(h264_mf/hevc_mf/av1_mf) 已从【自动链】移除：实测它能
    # 随机 open、能输出字节、自检阶段甚至能解出探测帧，但真实 1080p 推流
    # 时主控端解不出任何画面 → 黑屏。首次初始化还随机失败。不可靠的硬编
    # 宁可不用，自动链只保留确定能工作的编码器，保证不黑屏。
    # WMF 仍可通过"编码器"下拉手动选择（实验性），供有合适环境的机器尝试。
    # 本 PyAV 构建未编入 libopenh264，软编兜底用 libx264。
    HW = ["h264_nvenc", "libx264"]
    CODEC_FAMILY = {
        "h264": {"hw": ["h264_nvenc"], "sw": "libx264"},
        "h265": {"hw": ["hevc_nvenc", "hevc_qsv", "hevc_amf"], "sw": "libx265"},
        # v3.18.7: AV1 硬编按硬件自动识别——NVIDIA→Intel QSV→AMD AMF，
        # 逐个试"实编+回解"自检，谁可用用谁；都不可用才落软编 libsvtav1。
        "av1":  {"hw": ["av1_nvenc", "av1_qsv", "av1_amf"], "sw": "libsvtav1"},
    }
    # 手动可选但默认不自动用的实验性编码器（UI 下拉会标注）
    EXPERIMENTAL = {"h264": "h264_mf", "h265": "hevc_mf", "av1": "av1_mf"}
    # 画质档位 → (libx264 CRF, 软件 pix_fmt)。CRF 越小越清晰。
    QUALITY_CRF = {95: 16, 90: 18, 78: 21, 60: 25}

    def __init__(self, w, h, fps=30, quality=90, force_sw=False, codec="h264",
                 prefer="auto"):
        if av is None:
            raise RuntimeError("PyAV 不可用")
        self.w, self.h = w, h
        self.name = None
        self.ctx = None
        self.quality = quality
        self.force_sw = force_sw     # v3.8: quality 模式强制软编 4:4:4
        self.codec = codec if codec in self.CODEC_FAMILY else "h264"
        # v3.17.6: 具体编码器偏好（主控端可选、实时同步给被控端）。
        # 'auto'=走降级链；否则为具体编码器名（如 h264_nvenc/h264_mf/libx264）。
        # 指定的编码器若不可用，仍降级到软编兜底，保证连通。
        self.prefer = prefer or "auto"
        self._init(fps, quality)

    def _bitrate(self, pix_fmt):
        """按分辨率估算码率(bps)：桌面 4:4:4 需要更高码率保文字。
        基准 1280x720@444 CRF18 ≈ 55KB/帧 ≈ 13Mbps；留足余量。
        v3.39: HEVC 压缩效率比 H.264 高约 35%（同画质），码率按 0.065
        bit/px/frame 估算即可达到 H.264 0.10 的画质——4K 场景直接省
        约三分之一带宽（参考 TailRemote 的 HEVC 优先策略）。"""
        px = self.w * self.h
        factor = 0.065 if self.codec == "h265" else 0.10
        base_bps = max(2_000_000, int(px * 30 * factor))
        if pix_fmt != "yuv420p":
            base_bps = int(base_bps * 1.25)
        return base_bps

    def _make_ctx(self, name, fps, quality):
        ctx = av.codec.CodecContext.create(name, "w")
        ctx.width, ctx.height = self.w, self.h
        ctx.framerate = fps
        crf = self.QUALITY_CRF.get(quality, 18)
        fam = self.CODEC_FAMILY[self.codec]
        sw_name = fam["sw"]
        if name == sw_name:
            # 4:4:4 无色度抽样，文字/细线边缘锐利。
            # v3.16.4: h264 软编 preset veryfast→ultrafast——本机实测
            # 1080p 4:4:4 单帧 22.5ms(45fps)→15ms(67fps)，流畅度大幅提升；
            # 仍是 4:4:4（文字锐利度靠色度抽样保证，不受 preset 影响），
            # 代价仅压缩率略低、码率略高，带宽充足时纯赚。硬编设备不受影响。
            ctx.pix_fmt = "yuv444p" if self.codec != "av1" else "yuv420p"
            if self.codec == "h264":
                # ultrafast 下 aq-mode/aq-strength 基本失效却拖慢编码，
                # 去掉它们拿到完整提速（实测 17.5ms→15ms）。
                ctx.options = {
                    "preset": "ultrafast", "tune": "zerolatency", "crf": str(crf),
                    "qpmin": "0",
                }
            elif self.codec == "h265":
                ctx.options = {
                    "preset": "veryfast", "tune": "zerolatency", "crf": str(crf),
                    "x265-params": "keyint=60:min-keyint=1:no-scenecut=1",
                }
            else:  # libsvtav1 —— v3.17.5 纳入 AV1 自动链，用最低延迟档
                # preset 8 = 最快；latency-mode 尽量压低缓冲，避免实时远控黑屏。
                ctx.options = {
                    "preset": "8", "crf": str(crf + 8),
                    "g": "60", "cpu-used": "8", "end-usage": "q",
                    "latency-mode": "1",
                }
        else:
            # 硬件编码器普遍不支持 444，用 420 + 高码率 + 低延迟高质量档
            ctx.pix_fmt = "yuv420p"
            br = self._bitrate("yuv420p")
            if "nvenc" in name:
                ctx.options = {
                    "preset": "p4", "tune": "ll",
                    "rc": "vbr", "b:v": str(br),
                    "maxrate": str(int(br * 1.5)), "bufsize": str(br * 2),
                }
            elif "_mf" in name:
                # WMF (Media Foundation)：支持 b:v / rc-buffer-size，用低延迟 VBR
                ctx.options = {
                    "b:v": str(br), "maxrate": str(int(br * 1.5)),
                    "bufsize": str(br * 2), "rc-buffer-size": str(br * 2),
                }
            elif "qsv" in name:
                ctx.options = {
                    "low_delay": "1", "b:v": str(br), "maxrate": str(int(br * 1.5)),
                }
            else:  # amf
                ctx.options = {
                    "usage": "low_latency", "b:v": str(br),
                    "maxrate": str(int(br * 1.5)),
                }
        ctx.open()                        # create 成功不代表 open 成功
        return ctx

    def _init(self, fps, quality):
        tried = []
        fam = self.CODEC_FAMILY[self.codec]
        sw_name = fam["sw"]
        # v3.8: force_sw 时只用软编（保 4:4:4 画质，避开硬编 4:2:0）
        names = [sw_name] if self.force_sw else fam["hw"] + [sw_name]
        # v3.17.7: 手动指定具体编码器时加入候选链最前（含实验性 WMF），
        # 但必须过下面的编解码往返自检；失败自动降级。不指定则只用可靠链。
        if self.prefer != "auto" and self.prefer not in names:
            names = [self.prefer] + names
        for name in names:
            # v3.17.7: WMF 首次初始化有随机冷启动失败——同一编码器隔几百毫秒
            # 重建第二次往往成功。给硬编 2 次机会，软编 1 次即可。
            attempts = 2 if ("_mf" in name or "nvenc" in name) else 1
            for attempt in range(attempts):
                ctx = None
                try:
                    ctx = self._make_ctx(name, fps, quality)
                    # v3.17.7关键：实编【并回解】自检。只看"有字节输出"不够——
                    # WMF(h264_mf) 能输出字节，但输出流软解解不出任何帧，
                    # 真用它当编码器会导致主控端黑屏。必须编码后立刻用同
                    # codec 的软解码器解回画面，解出非空帧才算这个编码器可用。
                    # v3.17.7: 必须用【真实分辨率】探测——WMF 在小尺寸
                    # (320x180) 能编解码，1080p 却输出软解不了的流；小尺寸
                    # 探测会误放行导致真推流黑屏。
                    pw, ph = self.w, self.h
                    probe_dec = av.codec.CodecContext.create(
                        {"h264": "h264", "h265": "hevc", "av1": "av1"}[self.codec], "r")
                    probe_dec.open()
                    decoded_ok = False
                    try:
                        for i in range(16):
                            img = np.full((ph, pw, 3), (i * 16) % 256, np.uint8)
                            img[10:ph//2, 10:pw//2] = (i * 23) % 256
                            probe = av.VideoFrame.from_ndarray(img, format="bgr24")
                            out = list(ctx.encode(probe))
                            if not out:
                                continue
                            # 把这几帧喂给软解码器，能解出画面才算真可用
                            for p in out:
                                try:
                                    frames = probe_dec.decode(av.Packet(bytes(p)))
                                    for fr in frames:
                                        arr = fr.to_ndarray(format="bgr24")
                                        if arr is not None and arr.size > 0:
                                            decoded_ok = True
                                            break
                                except Exception:
                                    continue
                                if decoded_ok:
                                    break
                            if decoded_ok:
                                break
                    finally:
                        probe_dec = None
                    if not decoded_ok:
                        raise RuntimeError("编码无法回解(流不兼容/黑屏风险)")
                    self.ctx = ctx
                    self.name = name
                    return
                except Exception as e:
                    tried.append(f"{name}#{attempt}:{str(e)[:24]}")
                    ctx = None   # PyAV CodecContext 无 close()，置 None 释放
                    if attempt + 1 < attempts:
                        time.sleep(0.02)   # 短暂等待后重建，冷启动多能恢复
        # v3.18.7: 友好提示——AV1 全链失败时说明原因（显卡/驱动不支持
        # AV1 硬编），上层会自动回退 H264，不必甩一长串英文错误码吓人。
        if self.codec == "av1":
            raise RuntimeError(
                "本机无可用 AV1 编码器（NVIDIA/Intel/AMD 硬编均不可用，"
                "软编也无法实时输出）——将自动回退 H264")
        raise RuntimeError(f"无可用 {self.codec} 编码器 " + ";".join(tried))

    def set_quality(self, quality):
        """运行时网络自适应：重建编码器以切换 CRF/码率。返回是否成功。"""
        if quality == self.quality or self.ctx is None:
            return False
        try:
            new_ctx = self._make_ctx(self.name, self.ctx.framerate, quality)
            self.ctx = new_ctx
            self.quality = quality
            return True
        except Exception:
            return False

    def encode(self, bgr, force_key=False):
        frame = av.VideoFrame.from_ndarray(bgr, format="bgr24")
        if force_key:
            try:
                frame.pict_type = av.picture.PictureType.I
            except Exception:
                pass
        pkts = self.ctx.encode(frame)
        return b"".join(bytes(p) for p in pkts)

    def close(self):
        self.ctx = None


def _probe_h264_sample():
    """生成一小段自检用 H264 Annex-B 流（libx264 现场编码一帧）。"""
    try:
        c = av.codec.CodecContext.create("libx264", "w")
        c.width, c.height = 64, 64
        c.pix_fmt = "yuv420p"
        c.framerate = 30
        c.options = {"preset": "ultrafast"}
        c.open()
        img = np.zeros((64, 64, 3), np.uint8)
        img[:, :, 0] = 128
        pkts = c.encode(av.VideoFrame.from_ndarray(img, format="bgr24"))
        pkts += c.encode(None)
        return b"".join(bytes(p) for p in pkts)
    except Exception:
        return None


class H264Decoder:
    """H264 解码器。
    解码器创建【零探测】：默认软解瞬间完成，绝不在这里做 PyAV 硬解自检。
    可用 `exe --probe-hw` 查本机硬解能力，确认后手动设置 _preferred 启用；
    程序绝不自动探测——历史上自动探测曾两次导致严重故障：
      · v3.8 在 __init__ 现场跑 cuvid/qsv/amf 自检 → C 扩展阻塞不释放 GIL
        → 控制端全部线程(含心跳)卡死 → 黑屏 + 心跳超时重连。
      · v3.8.1 改子进程探测 → PyInstaller 打包后 sys.executable 指向 exe 自身，
        `-c` 变成启动新 GUI 进程 → 多窗口/闪退/连不上。
    """
    HW_DECODERS = ["h264_cuvid", "h264_qsv", "h264_amf"]
    _preferred = "h264"          # 子进程探测结果；默认软解

    def __init__(self, name=None):
        if av is None:
            raise RuntimeError("PyAV 不可用")
        # 只用缓存结果，绝不现场探测
        choice = name or H264Decoder._preferred or "h264"
        if choice not in self.HW_DECODERS:
            choice = "h264"
        try:
            self.ctx = av.codec.CodecContext.create(choice, "r")
            self.ctx.open()
            self.name = choice
        except Exception:
            self.ctx = av.codec.CodecContext.create("h264", "r")
            self.name = "h264"

    def decode(self, data):
        """返回 BGR ndarray 或 None"""
        frames = self.ctx.decode(av.Packet(data))
        for fr in frames:
            return fr.to_ndarray(format="bgr24")
        return None

    def close(self):
        self.ctx = None


def probe_best_codec(w, h, fps=30, on_status=None):
    """v3.18.8: 自动探测本机最合适的编码格式。
    按 AV1 → H265 → H264 顺序，复用 H264Encoder 的完整自检（实编+回解，
    真实分辨率），第一个真正能用的就是本机最优（越新码率越低）。
    返回 (codec, encoder_name)；全失败回退 ('h264', ...)。
    探测在【后台线程】调用——AV1 多候选自检可能耗时数百ms到数秒。"""
    def note(m):
        if on_status:
            try:
                on_status(m)
            except Exception:
                pass

    if av is None:
        return "h264", "libx264"
    tried = []
    # 软编器名单：这些能编能解但【很慢】（本机实测 libx265 仅 4.6fps、
    # libsvtav1 编不出），绝不能当"最优"自动选中，否则画面从30fps掉到个位数。
    # 只有【硬编】才算 AV1/H265 真可用；软编场景一律用最快的 libx264。
    SW_NAMES = ("libsvtav1", "libx265", "libx264")
    # AV1 码率最低但兼容性最差，H265 居中，H264 最通用——从优到劣试
    for codec in ("av1", "h265", "h264"):
        try:
            enc = H264Encoder(w, h, fps=fps, quality=90,
                              force_sw=False, codec=codec, prefer="auto")
            name = getattr(enc, "name", None) or ""
            is_sw = any(s in name for s in SW_NAMES)
            # 释放探测用的编码器上下文
            try:
                enc.ctx = None
            except Exception:
                pass
            if codec != "h264" and is_sw:
                # AV1/H265 只落到软编 → 慢，跳过，不用它
                note(f"自动编码探测：{codec.upper()} 仅软编({name})，跳过保流畅")
                continue
            note(f"自动编码探测：{codec.upper()} 可用（{name}）")
            return codec, name
        except Exception as e:
            tried.append(f"{codec.upper()}:{str(e)[:28]}")
    note("自动编码探测：仅 H264 兜底可用")
    return "h264", "libx264"


class VideoDecoder:
    """v3.17.5: 通用视频解码器——按用户指定优先级自动选择，逐个 try open 失败即降级。
       H.264 : NVDEC(h264_cuvid) → WMF(h264_mf) → 软解(h264)
       H.265 : NVDEC(hevc_cuvid) → WMF(hevc_mf) → 软解(hevc)
       AV1   : NVDEC(av1_cuvid) → dav1d(libdav1d) → 软解(av1)
    说明：
      · D3D11VA 在 FFmpeg/PyAV 里是 hwaccel 后端，不是独立 codec 名，无法作为
        CodecContext 名创建；NVDEC 的 *_cuvid 已覆盖 D3D11VA 硬解路径。
      · 本构建未编入 libopenh264 解码器，用内置软解 h264 兜底。
      · 历史硬解探测卡死坑（v3.8）：本机实测 create+open 均毫秒级返回、失败快速
        跳过（cuvid 受限时抛 Operation not permitted，mf 无环境时 open 失败），
        不会阻塞。仍严格逐个 try，任何失败都降级到下一档，最后软解保底。
    """
    SOFT = {"h264": "h264", "h265": "hevc", "av1": "av1"}
    HW = {
        "h264": ["h264_cuvid", "h264_mf"],
        "h265": ["hevc_cuvid", "hevc_mf"],
        "av1":  [ "av1_cuvid", "libdav1d"],
    }

    def __init__(self, codec="h264", prefer_hw=False):
        if av is None:
            raise RuntimeError("PyAV 不可用")
        codec = codec if codec in self.SOFT else "h264"
        self.codec = codec
        # v3.17.5: 总是先试硬解链（自动选择），失败降级到软解。
        # prefer_hw 参数保留兼容，但不再需要显式开启。
        names = list(self.HW[codec]) + [self.SOFT[codec]]
        self.ctx = None
        self.name = None
        for name in names:
            try:
                self.ctx = av.codec.CodecContext.create(name, "r")
                self.ctx.open()
                self.name = name
                break
            except Exception:
                continue
        if self.ctx is None:
            raise RuntimeError(f"无可用 {codec} 解码器")

    def decode(self, data):
        try:
            frames = self.ctx.decode(av.Packet(data))
            for fr in frames:
                return fr.to_ndarray(format="bgr24")
        except Exception:
            # 硬解帧格式转换偶尔失败（hwaccel 帧需显式下载）——不崩，
            # 返回 None 让上层忽略该帧，关键帧到达后自然恢复。
            return None
        return None

    def close(self):
        self.ctx = None


# ========================= v3: 音频（winmm，零第三方依赖） =========================
class AudioIO:
    """麦克风采集 + 扬声器播放，16kHz/16bit/mono，ADPCM 压缩。
    无设备时 available=False，调用方自动禁用音频，不影响主功能。"""
    RATE, BITS, CH = 16000, 16, 1
    FRAME_MS = 40
    FRAME_BYTES = RATE * CH * BITS // 8 * FRAME_MS // 1000   # 1280B

    def __init__(self, on_status=log):
        self.on_status = on_status
        self.available = False
        self.capture_on = False
        self._cap_thread = None
        self._wavein = None
        self._waveout = None
        self._out_queue = queue.Queue(maxsize=20)
        self._out_thread = None
        self._u32 = ctypes.windll.user32
        if sys.platform == "win32":
            self._init_winmm()

    def _init_winmm(self):
        try:
            from ctypes import wintypes
            self.winmm = ctypes.windll.winmm
            # 探测是否有录音设备
            n = self.winmm.waveInGetNumDevs()
            if n > 0:
                self.available = True
            else:
                self.on_status("音频：未检测到麦克风，已禁用")
        except Exception as e:
            self.on_status(f"音频初始化失败：{e}")

    @staticmethod
    def _wfx():
        from ctypes import wintypes
        class WAVEFORMATEX(ctypes.Structure):
            _fields_ = [("wFormatTag", wintypes.WORD), ("nChannels", wintypes.WORD),
                        ("nSamplesPerSec", wintypes.DWORD),
                        ("nAvgBytesPerSec", wintypes.DWORD),
                        ("nBlockAlign", wintypes.WORD),
                        ("wBitsPerSample", wintypes.WORD), ("cbSize", wintypes.WORD)]
        return WAVEFORMATEX(1, AudioIO.CH, AudioIO.RATE,
                            AudioIO.RATE * AudioIO.CH * AudioIO.BITS // 8,
                            AudioIO.CH * AudioIO.BITS // 8, AudioIO.BITS, 0)

    def start_capture(self, on_frame):
        """采集线程：把压缩后的音频帧交给 on_frame(bytes) 回调发送。"""
        if not self.available or self.capture_on:
            return
        try:
            from ctypes import wintypes
            wf = self._wfx()
            hwi = ctypes.c_size_t()
            r = self.winmm.waveInOpen(ctypes.byref(hwi), wintypes.UINT(-1),
                                      ctypes.byref(wf), None, 0, 0)
            if r != 0:
                self.on_status(f"音频：麦克风打开失败({r})")
                return
            self._wavein = hwi
            self.winmm.waveInStart(hwi)
            self.capture_on = True
            self.on_status("音频：麦克风已开启")

            def loop():
                while self.capture_on and self._wavein is not None:
                    buf = ctypes.create_string_buffer(self.FRAME_BYTES)
                    # 用 buffering 轮询采样（waveInRead 在部分驱动不支持，用 header 方式）
                    hdr = self._make_hdr(buf)
                    rr = self.winmm.waveInAddBuffer(hwi, ctypes.byref(hdr),
                                                    ctypes.sizeof(hdr))
                    if rr != 0:
                        break
                    t0 = time.time()
                    while self.capture_on and not (hdr.dwFlags & 0x1):  # WHDR_DONE
                        if time.time() - t0 > 0.5:
                            break
                        time.sleep(0.005)
                    if hdr.dwFlags & 0x1 and hdr.dwBytesRecorded > 0:
                        pcm = buf.raw[:hdr.dwBytesRecorded]
                        try:
                            on_frame(adpcm_encode(pcm))
                        except Exception:
                            pass
                    else:
                        time.sleep(0.01)
                try:
                    self.winmm.waveInStop(hwi)
                    self.winmm.waveInClose(hwi)
                except Exception:
                    pass

            self._cap_thread = threading.Thread(target=loop, daemon=True)
            self._cap_thread.start()
        except Exception as e:
            self.on_status(f"音频采集异常：{e}")

    def _make_hdr(self, buf):
        from ctypes import wintypes
        class WAVEHDR(ctypes.Structure):
            _fields_ = [("lpData", ctypes.c_char_p),
                        ("dwBufferLength", wintypes.DWORD),
                        ("dwBytesRecorded", wintypes.DWORD),
                        ("dwUser", ctypes.c_size_t), ("dwFlags", wintypes.DWORD),
                        ("dwLoops", wintypes.DWORD), ("lpNext", ctypes.c_void_p),
                        ("reserved", ctypes.c_size_t)]
        h = WAVEHDR(ctypes.cast(buf, ctypes.c_char_p), len(buf), 0, 0, 0, 0, None, 0)
        # 准备头（录制方向）
        self.winmm.waveInPrepareHeader(self._wavein, ctypes.byref(h), ctypes.sizeof(h))
        return h

    def play(self, compressed):
        """把压缩音频帧加入播放队列"""
        if not self.available:
            return
        try:
            pcm = adpcm_decode(compressed)
            self._out_queue.put_nowait(pcm)
        except Exception:
            pass
        if self._out_thread is None:
            self._start_playback()

    def _start_playback(self):
        try:
            from ctypes import wintypes
            wf = self._wfx()
            hwo = ctypes.c_size_t()
            r = self.winmm.waveOutOpen(ctypes.byref(hwo), wintypes.UINT(-1),
                                       ctypes.byref(wf), None, 0, 0)
            if r != 0:
                return
            self._waveout = hwo
            def loop():
                while self._waveout is not None:
                    try:
                        pcm = self._out_queue.get(timeout=0.3)
                    except queue.Empty:
                        continue
                    buf = ctypes.create_string_buffer(pcm, len(pcm))
                    hdr = self._make_out_hdr(buf)
                    if self.winmm.waveOutWrite(hwo, ctypes.byref(hdr),
                                               ctypes.sizeof(hdr)) != 0:
                        continue
                    t0 = time.time()
                    while not (hdr.dwFlags & 0x1) and time.time() - t0 < 1.0:
                        time.sleep(0.003)
                try:
                    self.winmm.waveOutClose(self._waveout)
                except Exception:
                    pass
            self._out_thread = threading.Thread(target=loop, daemon=True)
            self._out_thread.start()
        except Exception:
            pass

    def _make_out_hdr(self, buf):
        from ctypes import wintypes
        class WAVEHDR(ctypes.Structure):
            _fields_ = [("lpData", ctypes.c_char_p),
                        ("dwBufferLength", wintypes.DWORD),
                        ("dwBytesRecorded", wintypes.DWORD),
                        ("dwUser", ctypes.c_size_t), ("dwFlags", wintypes.DWORD),
                        ("dwLoops", wintypes.DWORD), ("lpNext", ctypes.c_void_p),
                        ("reserved", ctypes.c_size_t)]
        h = WAVEHDR(ctypes.cast(buf, ctypes.c_char_p), len(buf), 0, 0, 0, 0, None, 0)
        self.winmm.waveOutPrepareHeader(self._waveout, ctypes.byref(h), ctypes.sizeof(h))
        return h

    def stop(self):
        self.capture_on = False
        try:
            if self._wavein is not None:
                self.winmm.waveInStop(self._wavein)
                self.winmm.waveInClose(self._wavein)
        except Exception:
            pass
        self._wavein = None
        self._waveout = None


def adpcm_encode(pcm):
    """简单 4bit ADPCM 压缩：每字节存两个 4bit 差分量化值，压缩率 4:1。
    首字节保留原始 16bit 样点高/低字节作为解码基准。"""
    if len(pcm) < 2:
        return b""
    n = len(pcm) // 2
    samples = struct.unpack("<" + "h" * n, pcm[:n * 2])
    out = bytearray(struct.pack("<h", samples[0]))
    prev, step = samples[0], 16
    idx = 1
    while idx < n:
        b = 0
        for shift in (4, 0):
            if idx >= n:
                break
            diff = samples[idx] - prev
            # 量化到 -8..7
            q = max(-8, min(7, int(diff * 16 / step)))
            b |= (q & 0xF) << shift
            prev += q * step // 16
            prev = max(-32768, min(32767, prev))
            step = max(16, min(2048, step * 49 // 32))
            idx += 1
        out.append(b)
    return bytes(out)


def adpcm_decode(data):
    if len(data) < 2:
        return b""
    n4 = (len(data) - 2) * 2
    prev = struct.unpack("<h", data[:2])[0]
    step = 16
    out = array.array("h", [prev])
    for byte in data[2:]:
        for q in (((byte >> 4) & 0xF), (byte & 0xF)):
            d = q if q < 8 else q - 16
            prev += d * step // 16
            prev = max(-32768, min(32767, prev))
            step = max(16, min(2048, step * 49 // 32))
            out.append(prev)
    return out.tobytes()


def dial(server, port, tries=8, gap=RECONNECT_GAP):
    last = None
    for _ in range(tries):
        try:
            c = socket.create_connection((server, port), timeout=6)
            c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            return c
        except OSError as e:
            last = e
            time.sleep(gap)
    raise last


# ========================= 帧编解码 =========================
def pack_frame(seq, tiles):
    """tiles: [(x,y,jpeg), ...] -> 4seq|2cnt|*(2x,2y,4len,jpg)"""
    p = [struct.pack(">IH", seq, len(tiles))]
    for x, y, j in tiles:
        p.append(struct.pack(">HHI", x, y, len(j)))
        p.append(j)
    return b"".join(p)


def unpack_frame(data):
    seq, cnt = struct.unpack(">IH", data[:6])
    pos, tiles = 6, []
    for _ in range(cnt):
        x, y, n = struct.unpack(">HHI", data[pos:pos + 8])
        pos += 8
        tiles.append((x, y, data[pos:pos + n]))
        pos += n
    return seq, tiles


# ========================= v3.45: 自研桌面差分编码引擎 DC1 =========================
"""
DC1 自研桌面差分帧格式（与 H264/HEVC/AV1/JPEG 并存，协议号 T_FRAME_DESK）：

  b"DC1" | flags:1 | seq:4 | w:4 | h:4 | tile:2 | cnt:2
  + cnt * (x:2 | y:2 | mode:1 | pad:1 | size:4 | payload)

  flags: bit0 = FULL（关键帧，重建画布）
         bit1 = PAL_TABLE（v3.51：紧跟帧头有一张帧内调色板表）
  [PAL_TABLE 时] pal_cnt:2 + pal_cnt * (n:1 + n*3 颜色字节)
  + cnt * (x:2 | y:2 | mode:1 | pad:1 | size:4 | payload)

  mode : 0=PAL（调色板+zlib，像素级无损文字/UI；兼容旧帧）
         1=JPG444（抗锯齿文字，4:4:4 无色度抽样）
         2=JPG420（照片/动画，4:2:0 高压缩）
         3=RAW（zlib 原始 BGR，极小块兜底）
         4=REF（v3.50 tile 字典引用：payload = >I id，4 字节整块复用）
         5=PAL_ID（PAL_TABLE 下：>I id + zlib(idx)，pad = 调色板槽位；
                   旧帧下：>I id + 内嵌 PAL payload）
         6=RAW_ID（>I id + RAW payload：发送并登记进字典）
         7=PAL_TBL（v3.51：payload = zlib(idx)，pad = 调色板槽位，不登记字典）

核心设计（针对桌面远控而非自然视频）：
  1. 颜色数 ≤255 的脏块走调色板无损：文字、图标、纯色 UI 零压缩损失；
  2. 其余块用 SVT-AV1 --scm 3 思路的 dilation 感知分类（v3.50）：抗锯齿
     文字/UI → RAW 无损优先、否则 4:4:4；照片/渐变/视频 → 4:2:0；
  3. v3.50 tile 字典缓存（ClearCodec 字形缓存思路）：无损块按内容哈希
     登记 FIFO 字典，重复块只发 4 字节 REF（打字/滚动/窗口切换/关键帧
     里的纯色背景块都吃这个红利）；
  4. v3.51 帧内调色板表去重 + zlib 级别 6：同一帧里大量文字块共用相同
     调色板（实测 135 块仅 29 种），调色板只发一次，索引 zlib 提档；
  5. 帧间差分 + 连通域脏矩形合并，只传变化块；静止帧返回 None（零带宽）；
  6. 自适应块尺寸：小面积变化 32px、常规 64px、大面积动画 128px；
  7. FULL 关键帧由 force_key / KEYFRAME_SEC / T_KF_REQ 触发，与既有
     首帧自愈和 20s 看门狗机制完全兼容。
"""
DC1_MAGIC = b"DC1"
DC1_FULL = 1
DC1_PAL_TABLE = 2
DC1_MODE_PAL, DC1_MODE_JPG444, DC1_MODE_JPG420, DC1_MODE_RAW = 0, 1, 2, 3
DC1_MODE_REF, DC1_MODE_PAL_ID, DC1_MODE_RAW_ID = 4, 5, 6
DC1_MODE_PAL_TBL = 7
DC1_HDR = struct.Struct(">3sBIIHHH")     # magic|flags|seq|w|h|tile|cnt
DC1_TILE_HDR = struct.Struct(">HHBBI")   # x|y|mode|pad|size
DC1_PAL_MAX = 255    # v3.49: 原 64 过低，抗锯齿文字块 150~250 色被迫走 JPEG 发虚
DC1_CACHE_MAX = 384  # v3.50 tile 字典容量（两端同 FIFO，解码端恒为编码端超集）
DC1_CACHE_DIGEST = 16
DC1_PAL_ZLIB = 6     # v3.51: 调色板索引数据量小，级别 6 换 19% 体积几乎不增 CPU
_DC1_ID = struct.Struct(">I")
_DC1_PAL_CNT = struct.Struct(">H")


def _dc1_hash_buckets(packed):
    """10bit 哈希桶数（鸽巢原理：桶数 > N ⇒ 颜色数必 > N）。"""
    sub = packed[::2]
    h = (sub ^ (sub >> 8) ^ (sub >> 16)) & 0x3FF
    return int(np.count_nonzero(np.bincount(h, minlength=1024)))


def _dc1_packed(tile):
    flat = tile.reshape(-1, 3)
    return ((flat[:, 0].astype(np.uint32) << 16) |
            (flat[:, 1].astype(np.uint32) << 8) | flat[:, 2])


def _dc1_pal_encode(tile, packed=None, buckets=None):
    """调色板无损编码：颜色数 ≤ DC1_PAL_MAX 返回 (mode, payload)，否则 None。"""
    if packed is None:
        packed = _dc1_packed(tile)
    if buckets is None:
        buckets = _dc1_hash_buckets(packed)
    if buckets > DC1_PAL_MAX:
        return None
    pal32, idx = np.unique(packed, return_inverse=True)
    n = len(pal32)
    if n > DC1_PAL_MAX:
        return None
    pal = np.empty((n, 3), np.uint8)
    pal[:, 0] = (pal32 >> 16) & 0xFF
    pal[:, 1] = (pal32 >> 8) & 0xFF
    pal[:, 2] = pal32 & 0xFF
    comp = zlib.compress(idx.astype(np.uint8).tobytes(), DC1_PAL_ZLIB)
    return DC1_MODE_PAL, bytes([n]) + pal.tobytes() + comp


def _dc1_pal_idx_decode(pal_bytes, comp, shape):
    """按调色板原始颜色表 + 索引 zlib 流还原像素块。"""
    n = pal_bytes[0]
    pal = np.frombuffer(pal_bytes, np.uint8, count=n * 3,
                        offset=1).reshape(n, 3)
    idx = np.frombuffer(zlib.decompress(comp), np.uint8)
    return pal[idx].reshape(shape).copy()


def _dc1_pal_decode(payload, shape):
    n = payload[0]
    return _dc1_pal_idx_decode(payload[:1 + n * 3], payload[1 + n * 3:], shape)


def _dc1_jpg_encode(tile, quality, sampling):
    ok, buf = cv2.imencode(
        ".jpg", tile,
        [cv2.IMWRITE_JPEG_QUALITY, int(quality),
         cv2.IMWRITE_JPEG_SAMPLING_FACTOR, int(sampling)])
    return buf.tobytes() if ok else None


_DC1_SCM3_BS = 16


def _dc1_distinct_rows(mat):
    """按行统计去重个数（排序后差分计数，向量化）。"""
    s = np.sort(mat, axis=1)
    return 1 + np.count_nonzero(s[:, 1:] != s[:, :-1], axis=1)


def _dc1_scm3_is_screen(tile):
    """v3.50: SVT-AV1 --scm 3 思路的抗锯齿感知「屏幕内容」判定（纯 numpy）。

    抗锯齿文字块颜色数常有上百，只按颜色数分桶会把带文字的照片/渐变块
    误判成文字、或把文字块误判成照片。这里按 16×16 子块三分类：
      * 简单块（≤4 种亮度）                 → 调色板候选
      * 复杂块（5~40 种）：主色 8 邻域膨胀
        一轮抹掉字形边缘过渡色后再数，剩 2~6
        种且逐像素方差 >5                  → 调色板候选
      * 照片块（>40 种）                     → 反向惩罚（/16 权重）
    判定：(候选块 - 照片块/16) > 总块数×10% ⇒ 文字/UI → 走无损或 4:4:4。
    """
    bs = _DC1_SCM3_BS
    luma = cv2.cvtColor(tile, cv2.COLOR_BGR2GRAY)
    h, w = luma.shape
    ph, pw = (-h) % bs, (-w) % bs
    if ph or pw:
        luma = np.pad(luma, ((0, ph), (0, pw)), mode="edge")
    bh, bw = luma.shape[0] // bs, luma.shape[1] // bs
    if bh == 0 or bw == 0:
        return True
    nb = bh * bw
    blk = luma.reshape(bh, bs, bw, bs).transpose(0, 2, 1, 3).reshape(nb, bs * bs)
    d0 = _dc1_distinct_rows(blk)
    simple = d0 <= 4
    photo = d0 > 40
    cx = (d0 >= 5) & (d0 <= 40)
    cand = int(np.count_nonzero(simple))
    if cx.any():
        # 每块主色（直方图峰值）
        ids = np.arange(nb, dtype=np.int32)[:, None] * 256 + blk
        hist = np.bincount(ids.ravel(), minlength=nb * 256).reshape(nb, 256)
        dom = hist.argmax(axis=1).astype(np.uint8)
        dom_img = np.repeat(np.repeat(dom.reshape(bh, bw), bs, 0), bs, 1)
        mask = (luma == dom_img).astype(np.uint8)
        near = cv2.dilate(mask, np.ones((3, 3), np.uint8), iterations=1,
                          borderType=cv2.BORDER_REPLICATE)
        l2 = np.where(near > 0, dom_img, luma)
        blk2 = l2.reshape(bh, bs, bw, bs).transpose(0, 2, 1, 3).reshape(nb, bs * bs)
        d1 = _dc1_distinct_rows(blk2)
        var = blk.astype(np.float32).var(axis=1)
        ok = cx & (d1 >= 2) & (d1 <= 6) & (var > 5.0)
        cand += int(np.count_nonzero(ok))
    return (cand - float(np.count_nonzero(photo)) / 16.0) > 0.10 * nb


def _dc1_tile_mode(tile, quality):
    """内容自适应选块编码：
      * 颜色数 ≤255 → 精确调色板无损（文字/图标/纯色 UI）
      * 其余块 → v3.50 用 dilation 感知的屏幕内容分类替代 v3.46 的
        "桶数 ≤1024 就算文字"粗判：纯平滑渐变/照片桶数虽不多但子块亮度
        种类很多，旧判会误送 RAW/4:4:4 白涨体积；反之文字/UI 稳定命中：
          - 屏幕内容：优先 RAW zlib 无损（文字块常比 JPEG 还小 2 倍），
            否则 4:4:4 JPEG Q≥98
          - 照片/渐变/视频：4:2:0 JPEG
    """
    packed = _dc1_packed(tile)
    buckets = _dc1_hash_buckets(packed)
    r = _dc1_pal_encode(tile, packed, buckets)
    if r is not None:
        return r
    if _dc1_scm3_is_screen(tile):
        raw = zlib.compress(tile.tobytes(), 1)
        s = cv2.IMWRITE_JPEG_SAMPLING_FACTOR_444
        jpg = _dc1_jpg_encode(tile, min(100, max(quality, 98)), s)
        if raw and (jpg is None or len(raw) <= int(len(jpg) * 1.5)):
            return DC1_MODE_RAW, raw
        return DC1_MODE_JPG444, jpg
    s = cv2.IMWRITE_JPEG_SAMPLING_FACTOR_420
    return DC1_MODE_JPG420, _dc1_jpg_encode(tile, quality, s)


class DeskEncoder:
    """自研 DC1 桌面差分编码器。接口与 H264Encoder 兼容：encode(bgr, force_key)。"""
    name = "desk_dc1"

    def __init__(self, w, h, quality=95, tile=64):
        _load_deps()
        self.w, self.h = int(w), int(h)
        self.quality = int(quality)
        self.tile = int(tile)
        self.prev = None
        self.prev_gray = None
        self.pool = None
        self.seq = 0
        self._dirty_ratio = 0.0
        self.last_encode_ms = 0.0
        self.last_stats = {"tiles": 0, "pal": 0, "ref": 0, "bytes": 0}
        # v3.50: tile 字典缓存（仅登记无损模式 PAL/RAW，像素级一致才可复用）
        self.cache = {}          # digest -> tile id
        self._id2hash = {}       # tile id -> digest
        self.cache_order = []    # FIFO 登记顺序（与解码端严格同步）
        self.next_id = 0

    def _reset_cache(self):
        self.cache.clear()
        self._id2hash.clear()
        self.cache_order.clear()
        self.next_id = 0

    def _cache_put(self, digest):
        """登记一个新无损块，返回分配到的 id；超出容量按 FIFO 淘汰最旧。"""
        cid = self.next_id
        self.next_id += 1
        self.cache[digest] = cid
        self._id2hash[cid] = digest
        self.cache_order.append(cid)
        while len(self.cache_order) > DC1_CACHE_MAX:
            old = self.cache_order.pop(0)
            oh = self._id2hash.pop(old, None)
            if oh is not None and self.cache.get(oh) == old:
                self.cache.pop(oh, None)
        return cid

    def set_quality(self, q):
        # v3.46: 接口保留完整档位；Host 侧已移除 DC1 的 RTT 降质调用，
        # 默认固定 Q95，避免弱网把文字压糊（见 _stream_session）。
        self.quality = max(60, min(98, int(q)))
        return True

    def _dirty_tiles(self, img, full, tile, gray=None, dirty_rects=None):
        """块级差分：
          * dirty_rects 非空列表（v3.47 自研 DXGI 硬件脏矩形）：只扫描脏区，
            静止时零全帧扫描；局部更新 prev_gray。
          * dirty_rects=None：缓存上一帧灰度，本帧全帧 cvtColor + 灰度
            absdiff + 2D reshape max（~5ms @1080p，可捕获 1px 细线）。"""
        if full or self.prev_gray is None or self.prev_gray.shape != img.shape[:2]:
            return [(x, y) for y in range(0, self.h, tile)
                    for x in range(0, self.w, tile)]
        if dirty_rects is not None:
            if not dirty_rects:
                return []
            H, W = img.shape[:2]
            th, tw = (H + tile - 1) // tile, (W + tile - 1) // tile
            g_full = None
            found = set()
            for x0, y0, x1, y1 in dirty_rects:
                x0, y0 = max(0, int(x0) - 2), max(0, int(y0) - 2)
                x1, y1 = min(W, int(x1) + 2), min(H, int(y1) + 2)
                if x1 <= x0 or y1 <= y0:
                    continue
                if g_full is None:
                    g_full = (gray if gray is not None
                              else cv2.cvtColor(img, cv2.COLOR_BGR2GRAY))
                gx0, gy0 = (x0 // tile) * tile, (y0 // tile) * tile
                gx1 = min(tw * tile, ((x1 + tile - 1) // tile) * tile)
                gy1 = min(th * tile, ((y1 + tile - 1) // tile) * tile)
                d = cv2.absdiff(g_full[y0:y1, x0:x1],
                                self.prev_gray[y0:y1, x0:x1])
                sub = np.zeros((gy1 - gy0, gx1 - gx0), np.uint8)
                sub[y0 - gy0:y1 - gy0, x0 - gx0:x1 - gx0] = d
                mh, mw = (gy1 - gy0) // tile, (gx1 - gx0) // tile
                m = sub.reshape(mh, tile, mw, tile).max(axis=(1, 3))
                ys, xs = np.where(m > 2)
                for yy, xx in zip(ys, xs):
                    tx, ty = gx0 + int(xx) * tile, gy0 + int(yy) * tile
                    found.add((tx, ty))
                    self.prev_gray[ty:ty + tile, tx:tx + tile] = \
                        g_full[ty:ty + tile, tx:tx + tile]
            return sorted(found)
        g = gray if gray is not None else cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        d = cv2.absdiff(g, self.prev_gray)
        th, tw = (self.h + tile - 1) // tile, (self.w + tile - 1) // tile
        ph, pw = th * tile, tw * tile
        if ph != self.h or pw != self.w:
            pad = np.zeros((ph, pw), np.uint8)
            pad[:self.h, :self.w] = d
            d = pad
        m = d.reshape(th, tile, tw, tile).max(axis=(1, 3))
        ys, xs = np.where(m > 2)
        return [(int(x * tile), int(y * tile)) for y, x in zip(ys, xs)]

    def encode(self, bgr, force_key=False, dirty_rects=None):
        """返回 DC1 帧字节；无变化返回 None（零带宽）。
        dirty_rects: 自研 DXGI 提供的硬件脏矩形 [(x0,y0,x1,y1), ...]，
        传空列表表示本帧系统确认无变化（跳过全帧扫描）。"""
        if bgr is None:
            return None
        _t0 = time.perf_counter()
        _load_deps()
        if bgr.shape[1] != self.w or bgr.shape[0] != self.h:
            self.w, self.h = bgr.shape[1], bgr.shape[0]
            self.prev = None
            self.prev_gray = None
            force_key = True
        # 自适应块尺寸（依据上一帧变化比例，零额外计算）
        # 关键帧用 128px 粗块降低整屏块数（1080p: 500→135 块），且关键帧
        # 覆盖全屏并不代表"高运动"，故不污染 _dirty_ratio
        tile = self.tile
        if force_key:
            tile = 128 if self.w * self.h >= 1280 * 720 else 64
            self._dirty_ratio = 0.0
            # v3.50: 关键帧重建两端字典，保证 id 空间从头一致
            self._reset_cache()
        elif self._dirty_ratio < 0.08:
            tile = 32
        elif self._dirty_ratio > 0.45:
            tile = 128
        # 每帧只做一次全帧灰度转换，直接复用为下一帧差分基准；
        # 硬件脏矩形模式按需局部计算灰度，静止帧零全帧操作
        gray = (None if (dirty_rects is not None and not force_key)
                else cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY))
        tiles = self._dirty_tiles(bgr, force_key, tile, gray, dirty_rects)
        total = max(1, (self.w + tile - 1) // tile * (self.h + tile - 1) // tile)
        if not force_key:
            self._dirty_ratio = len(tiles) / total
        if not tiles:
            self.prev = bgr
            if gray is not None:
                self.prev_gray = gray
            self.last_encode_ms = (time.perf_counter() - _t0) * 1000
            return None
        def enc_one(pos):
            x, y = pos
            t = bgr[y:y + tile, x:x + tile]
            # v3.50: 先算内容哈希，命中字典直接发 4 字节 REF——
            # 连整块编码都省掉（打字/滚动/窗口来回切换时最赚）
            digest = hashlib.blake2b(
                np.ascontiguousarray(t).tobytes(),
                digest_size=DC1_CACHE_DIGEST).digest()
            cid = cache_snap.get(digest)
            if cid is not None:
                return x, y, DC1_MODE_REF, _DC1_ID.pack(cid), digest
            mode, payload = _dc1_tile_mode(t, self.quality)
            if not payload:
                mode, payload = DC1_MODE_RAW, zlib.compress(t.tobytes(), 1)
            return x, y, mode, payload, digest

        cache_snap = self.cache      # 工作线程只读；登记在下面主线程串行做
        if len(tiles) >= 24:
            if self.pool is None:
                from concurrent.futures import ThreadPoolExecutor
                self.pool = ThreadPoolExecutor(max_workers=4)
            results = list(self.pool.map(enc_one, tiles))
        else:
            results = [enc_one(p) for p in tiles]
        flags = DC1_FULL if force_key else 0
        # v3.51: 帧内调色板表——同帧里相同调色板只发一次（实测 135 块仅
        # 29 种调色板），tile 的 pad 字节携带槽位，payload 只留索引 zlib 流
        pal_tbl = []
        pal_slot = {}
        out = [None]
        pal_cnt = ref_cnt = 0
        for x, y, mode, payload, digest in results:
            pad = 0
            cid = self.cache.get(digest)
            if cid is not None:
                mode = DC1_MODE_REF
                payload = _DC1_ID.pack(cid)
                ref_cnt += 1
            elif mode == DC1_MODE_PAL:
                pal_cnt += 1
                n = payload[0]
                pb = payload[:1 + n * 3]
                idx_z = payload[1 + n * 3:]
                slot = pal_slot.get(pb)
                if slot is None:
                    slot = len(pal_tbl)
                    if slot < 256:
                        pal_slot[pb] = slot
                        pal_tbl.append(pb)
                if slot is not None:
                    cid = self._cache_put(digest)
                    mode = DC1_MODE_PAL_ID
                    payload = _DC1_ID.pack(cid) + idx_z
                    pad = slot
                else:
                    # 极端情况：单帧 >256 种不同调色板 → 退回内嵌格式，不登记字典
                    mode = DC1_MODE_PAL
            elif mode == DC1_MODE_RAW:
                cid = self._cache_put(digest)
                mode = DC1_MODE_RAW_ID
                payload = _DC1_ID.pack(cid) + payload
            out.append(DC1_TILE_HDR.pack(x, y, mode, pad, len(payload)))
            out.append(payload)
        hdr = DC1_HDR.pack(DC1_MAGIC, flags, self.seq, self.w, self.h,
                           tile, len(tiles))
        if pal_tbl:
            flags |= DC1_PAL_TABLE
            hdr = DC1_HDR.pack(DC1_MAGIC, flags, self.seq, self.w, self.h,
                               tile, len(tiles))
            out[0] = hdr + _DC1_PAL_CNT.pack(len(pal_tbl)) + b"".join(pal_tbl)
        else:
            out[0] = hdr
        self.seq = (self.seq + 1) & 0xFFFFFFFF
        self.prev = bgr
        if gray is not None:
            self.prev_gray = gray
        self.last_encode_ms = (time.perf_counter() - _t0) * 1000
        self.last_stats = {"tiles": len(tiles), "pal": pal_cnt, "ref": ref_cnt,
                           "pals": len(pal_tbl),
                           "bytes": sum(len(p) for p in out)}
        return b"".join(out)

    def close(self):
        self.prev = None
        self.prev_gray = None
        self._reset_cache()
        if self.pool is not None:
            self.pool.shutdown(wait=False)
            self.pool = None


class DeskDecoder:
    """自研 DC1 差分解码器：从脏块重建完整 BGR 帧 + tile 字典缓存（v3.50）。"""
    name = "desk_dc1"

    def __init__(self):
        _load_deps()
        self.canvas = None
        self.pool = None
        self.seq = -1
        self.have_key = False
        self.cache = {}          # tile id -> 解码后的块（无损原样）
        self.cache_order = []    # FIFO，与编码端同容量同顺序
        self.need_key = False    # REF 未命中 → 请 Viewer 立刻补发关键帧

    def _reset_cache(self):
        self.cache.clear()
        self.cache_order.clear()

    def decode(self, data):
        if len(data) < DC1_HDR.size:
            return None
        _load_deps()
        magic, flags, seq, w, h, tile, cnt = DC1_HDR.unpack_from(data)
        if magic != DC1_MAGIC or w <= 0 or h <= 0:
            return None
        full = bool(flags & DC1_FULL)
        if full or self.canvas is None or self.canvas.shape[:2] != (h, w):
            self.canvas = np.zeros((h, w, 3), np.uint8)
        if full:
            self.have_key = True
            self._reset_cache()
        elif not self.have_key:
            return None                  # 关键帧前的增量帧，忽略
        pos = DC1_HDR.size
        # v3.51: 帧内调色板表（flags bit1）
        frame_pals = None
        if flags & DC1_PAL_TABLE:
            if pos + _DC1_PAL_CNT.size > len(data):
                return None
            pc = _DC1_PAL_CNT.unpack_from(data, pos)[0]
            pos += _DC1_PAL_CNT.size
            frame_pals = []
            for _ in range(pc):
                if pos + 1 > len(data):
                    return None
                n = data[pos]
                if pos + 1 + n * 3 > len(data):
                    return None
                frame_pals.append(data[pos:pos + 1 + n * 3])
                pos += 1 + n * 3
        items = []
        for _ in range(cnt):
            if pos + DC1_TILE_HDR.size > len(data):
                return None
            x, y, mode, pad, size = DC1_TILE_HDR.unpack_from(data, pos)
            pos += DC1_TILE_HDR.size
            if pos + size > len(data):
                return None
            payload = data[pos:pos + size]
            pos += size
            sh, sw = min(tile, h - y), min(tile, w - x)
            if sh > 0 and sw > 0:
                items.append((x, y, sh, sw, mode, pad, payload))

        def dec_one(it):
            # 返回 (x, y, block, store_id) | ("REF", x, y, cid, shape)
            #      | None(坏块跳过)
            # 注意：并发阶段不读写字典——REF 与同帧登记留到下面串行解析
            x, y, sh, sw, mode, pad, payload = it
            shape = (sh, sw, 3)
            try:
                sid = None
                if mode == DC1_MODE_REF:
                    if len(payload) < 4:
                        return None
                    cid = _DC1_ID.unpack_from(payload)[0]
                    return "REF", x, y, cid, shape
                if mode == DC1_MODE_PAL_ID or mode == DC1_MODE_RAW_ID:
                    if len(payload) < 4:
                        return None
                    sid = _DC1_ID.unpack_from(payload)[0]
                    real = payload[4:]
                    if mode == DC1_MODE_PAL_ID:
                        if frame_pals is not None:
                            if pad >= len(frame_pals):
                                return None
                            block = _dc1_pal_idx_decode(frame_pals[pad], real, shape)
                        else:
                            block = _dc1_pal_decode(real, shape)
                    else:
                        block = np.frombuffer(zlib.decompress(real),
                                              np.uint8).reshape(shape).copy()
                elif mode == DC1_MODE_PAL_TBL:
                    if frame_pals is None or pad >= len(frame_pals):
                        return None
                    block = _dc1_pal_idx_decode(frame_pals[pad], payload, shape)
                elif mode == DC1_MODE_PAL:
                    block = _dc1_pal_decode(payload, shape)
                elif mode == DC1_MODE_RAW:
                    block = np.frombuffer(zlib.decompress(payload),
                                          np.uint8).reshape(shape).copy()
                else:
                    block = cv2.imdecode(np.frombuffer(payload, np.uint8),
                                         cv2.IMREAD_COLOR)
                    if block is None or block.shape[:2] != (sh, sw):
                        return None
            except Exception:
                return None
            return x, y, block, sid

        if len(items) >= 24:
            if self.pool is None:
                from concurrent.futures import ThreadPoolExecutor
                self.pool = ThreadPoolExecutor(max_workers=4)
            blocks = list(self.pool.map(dec_one, items))
        else:
            blocks = [dec_one(it) for it in items]
        # 第二遍串行：按块顺序登记字典并解析 REF（同帧后面的 REF 可以引用
        # 本帧前面刚登记的 PAL_ID/RAW_ID 块）
        resolved = []
        for r in blocks:
            if r is None:
                continue
            if r[0] == "REF":
                _, x, y, cid, shape = r
                block = self.cache.get(cid)
                if block is None or block.shape != shape:
                    # 字典未命中（极端丢帧才会发生）：不应用半帧，
                    # 置位让 Viewer 立刻补 T_KF_REQ，下一次关键帧重建字典自愈
                    self.need_key = True
                    return None
                resolved.append((x, y, block))
                continue
            x, y, block, sid = r
            if sid is not None and sid not in self.cache:
                self.cache[sid] = block
                self.cache_order.append(sid)
                while len(self.cache_order) > DC1_CACHE_MAX:
                    self.cache.pop(self.cache_order.pop(0), None)
            resolved.append((x, y, block))
        for x, y, block in resolved:
            self.canvas[y:y + block.shape[0], x:x + block.shape[1]] = block
        self.seq = seq
        self.need_key = False
        return self.canvas.copy()

    def close(self):
        self._reset_cache()
        if self.pool is not None:
            self.pool.shutdown(wait=False)
            self.pool = None


# ========================= 自研 DXGI 桌面复制采集器（v3.47） =========================
# 不依赖 dxcam：直接用 comtypes 调 Windows DXGI / D3D11 COM 接口，
# 额外取出硬件脏矩形（GetFrameDirtyRects / GetFrameMoveRects）供 DC1
# 直驱——4K 静止/小范围变化时彻底跳过全帧灰度差分扫描。
_DXGI_COM = {}


def _dxgi_com():
    """按需构造最小 DXGI/D3D11 COM 接口定义（server 模式零开销）。"""
    if _DXGI_COM:
        return _DXGI_COM
    import comtypes
    import ctypes.wintypes as wt
    S = comtypes.STDMETHOD
    H = comtypes.HRESULT
    P = ctypes.POINTER
    G = comtypes.GUID

    class LUID(ctypes.Structure):
        _fields_ = [("LowPart", wt.DWORD), ("HighPart", wt.LONG)]

    class ADAPTER_DESC1(ctypes.Structure):
        _fields_ = [
            ("Description", wt.WCHAR * 128), ("VendorId", wt.UINT),
            ("DeviceId", wt.UINT), ("SubSysId", wt.UINT), ("Revision", wt.UINT),
            ("DedicatedVideoMemory", wt.ULARGE_INTEGER),
            ("DedicatedSystemMemory", wt.ULARGE_INTEGER),
            ("SharedSystemMemory", wt.ULARGE_INTEGER),
            ("AdapterLuid", LUID), ("Flags", wt.UINT),
        ]

    class OUTPUT_DESC(ctypes.Structure):
        _fields_ = [
            ("DeviceName", wt.WCHAR * 32), ("DesktopCoordinates", wt.RECT),
            ("AttachedToDesktop", wt.BOOL), ("Rotation", wt.UINT),
            ("Monitor", wt.HMONITOR),
        ]

    class OUTDUPL_DESC(ctypes.Structure):
        _fields_ = [
            ("Output", P(comtypes.IUnknown)), ("DesktopImageInSystemMemory", wt.BOOL),
        ]

    class POINTER_POSITION(ctypes.Structure):
        _fields_ = [("Position", wt.POINT), ("Visible", wt.BOOL)]

    class FRAME_INFO(ctypes.Structure):
        _fields_ = [
            ("LastPresentTime", wt.LARGE_INTEGER),
            ("LastMouseUpdateTime", wt.LARGE_INTEGER),
            ("AccumulatedFrames", wt.UINT),
            ("RectsCoalesced", wt.BOOL),
            ("ProtectedContentMaskedOut", wt.BOOL),
            ("PointerPosition", POINTER_POSITION),
            ("TotalMetadataBufferSize", wt.UINT),
            ("PointerShapeBufferSize", wt.UINT),
        ]

    class MOVE_RECT(ctypes.Structure):
        _fields_ = [("SourcePoint", wt.POINT), ("DestinationRect", wt.RECT)]

    class MAPPED_RECT(ctypes.Structure):
        _fields_ = [("Pitch", wt.INT), ("pBits", P(ctypes.c_ubyte))]

    class SAMPLE_DESC(ctypes.Structure):
        _fields_ = [("Count", wt.UINT), ("Quality", wt.UINT)]

    class TEXTURE2D_DESC(ctypes.Structure):
        _fields_ = [
            ("Width", wt.UINT), ("Height", wt.UINT), ("MipLevels", wt.UINT),
            ("ArraySize", wt.UINT), ("Format", wt.UINT),
            ("SampleDesc", SAMPLE_DESC), ("Usage", wt.UINT),
            ("BindFlags", wt.UINT), ("CPUAccessFlags", wt.UINT),
            ("MiscFlags", wt.UINT),
        ]

    class DXGIObject(comtypes.IUnknown):
        _iid_ = G("{aec22fb8-76f3-4639-9be0-28eb43a67a2e}")
        _methods_ = [
            S(H, "SetPrivateData"), S(H, "SetPrivateDataInterface"),
            S(H, "GetPrivateData"), S(H, "GetParent"),
        ]

    class DXGIDeviceSubObject(DXGIObject):
        _iid_ = G("{3d3e0379-f9de-4d58-bb6c-18d62992f1a6}")
        _methods_ = [S(H, "GetDevice")]

    class DXGIResource(DXGIDeviceSubObject):
        _iid_ = G("{035f3ab4-482e-4e50-b41f-8a7f8bd8960b}")
        _methods_ = [S(H, "GetSharedHandle"), S(H, "GetUsage"),
                     S(H, "SetEvictionPriority"), S(H, "GetEvictionPriority")]

    class DXGISurface(DXGIDeviceSubObject):
        _iid_ = G("{cafcb56c-6ac3-4889-bf47-9e23bbd260ec}")
        _methods_ = [
            S(H, "GetDesc"),
            S(H, "Map", [P(MAPPED_RECT), wt.UINT]),
            S(H, "Unmap"),
        ]

    class D3D11DeviceChild(comtypes.IUnknown):
        _iid_ = G("{1841e5c8-16b0-489b-bcc8-44cfb0d5deae}")
        _methods_ = [S(None, "GetDevice"), S(H, "GetPrivateData"),
                     S(H, "SetPrivateData"), S(H, "SetPrivateDataInterface")]

    class D3D11Resource(D3D11DeviceChild):
        _iid_ = G("{dc8e63f3-d12b-4952-b47b-5e45026a862d}")
        _methods_ = [S(None, "GetType"), S(None, "SetEvictionPriority"),
                     S(wt.UINT, "GetEvictionPriority")]

    class D3D11Texture2D(D3D11Resource):
        _iid_ = G("{6f15aaf2-d208-4e89-9ab4-489535d34f9c}")
        _methods_ = [S(None, "GetDesc", [P(TEXTURE2D_DESC)])]

    class D3D11DeviceContext(D3D11DeviceChild):
        _iid_ = G("{c0bfa96c-e089-44fb-8eaf-26f8796190da}")
        # CopyResource 在 ID3D11DeviceContext vtable 中位于第 40 槽（0 基）
        _methods_ = [S(None, f"_pad{i}") for i in range(40)] + [
            S(None, "CopyResource", [P(D3D11Resource), P(D3D11Resource)]),
        ]

    class D3D11Device(comtypes.IUnknown):
        _iid_ = G("{db6f6ddb-ac77-4e88-8253-819df9bbf140}")
        _methods_ = [
            S(H, "CreateBuffer"),
            S(H, "CreateTexture1D"),
            S(H, "CreateTexture2D",
              [P(TEXTURE2D_DESC), P(None), P(P(D3D11Texture2D))]),
        ]

    class DXGIOutputDuplication(DXGIObject):
        _iid_ = G("{191cfac3-a341-470d-b26e-a864f428319c}")
        _methods_ = [
            S(None, "GetDesc", [P(OUTDUPL_DESC)]),
            S(H, "AcquireNextFrame",
              [wt.UINT, P(FRAME_INFO), P(P(DXGIResource))]),
            S(H, "GetFrameDirtyRects",
              [wt.UINT, P(wt.RECT), P(wt.UINT)]),
            S(H, "GetFrameMoveRects",
              [wt.UINT, P(MOVE_RECT), P(wt.UINT)]),
            S(H, "GetFramePointerShape"),
            S(H, "MapDesktopSurface"),
            S(H, "UnMapDesktopSurface"),
            S(H, "ReleaseFrame"),
        ]

    class DXGIOutput(DXGIObject):
        _iid_ = G("{ae02eedb-c735-4690-8d52-5a8dc20213aa}")
        _methods_ = [
            S(H, "GetDesc", [P(OUTPUT_DESC)]),
            S(H, "GetDisplayModeList"), S(H, "FindClosestMatchingMode"),
            S(H, "WaitForVBlank"), S(H, "TakeOwnership"),
            S(None, "ReleaseOwnership"), S(H, "GetGammaControlCapabilities"),
            S(H, "SetGammaControl"), S(H, "GetGammaControl"),
            S(H, "SetDisplaySurface"), S(H, "GetDisplaySurfaceData"),
            S(H, "GetFrameStatistics"),
        ]

    class DXGIOutput1(DXGIOutput):
        _iid_ = G("{00cddea8-939b-4b83-a340-a685226666cc}")
        _methods_ = [
            S(H, "GetDisplayModeList1"), S(H, "FindClosestMatchingMode1"),
            S(H, "GetDisplaySurfaceData1"),
            S(H, "DuplicateOutput",
              [P(D3D11Device), P(P(DXGIOutputDuplication))]),
        ]

    class DXGIFactory(DXGIObject):
        _iid_ = G("{7b7166ec-21c7-44ae-b21a-c9ae321ae369}")
        _methods_ = [S(H, "EnumAdapters"), S(H, "MakeWindowAssociation"),
                     S(H, "GetWindowAssociation"), S(H, "CreateSwapChain"),
                     S(H, "CreateSoftwareAdapter")]

    class DXGIFactory1(DXGIFactory):
        _iid_ = G("{770aae78-f26f-4dba-a829-253c83d1b387}")
        _methods_ = [
            S(H, "EnumAdapters1", [wt.UINT, P(P(comtypes.IUnknown))]),
            S(wt.BOOL, "IsCurrent"),
        ]

    class DXGIAdapter(DXGIObject):
        _iid_ = G("{2411e7e1-12ac-4ccf-bd14-9798e8534dc0}")
        _methods_ = [
            S(H, "EnumOutputs", [wt.UINT, P(P(DXGIOutput))]),
            S(H, "GetDesc"), S(H, "CheckInterfaceSupport"),
        ]

    class DXGIAdapter1(DXGIAdapter):
        _iid_ = G("{29038f61-3839-4626-91fd-086879011a05}")
        _methods_ = [S(H, "GetDesc1", [P(ADAPTER_DESC1)])]

    _DXGI_COM.update(locals())
    return _DXGI_COM


class DxgiSelfCapture:
    """自研 DXGI 桌面复制采集器（Windows，纯 comtypes/ctypes）。

    接口：grab(timeout_ms=0) -> (bgr, dirty_rects, info)
      * bgr: C 连续 BGR 帧；无新帧时为 None
      * dirty_rects: 硬件脏矩形列表 [(x0,y0,x1,y1), ...]，相对本输出左上角
      * info: DXGI_OUTDUPL_FRAME_INFO（供上层判断光标/帧累计）
    """
    DXGI_ERROR_WAIT_TIMEOUT = 0x887A0027
    DXGI_ERROR_ACCESS_LOST = 0x887A0026

    def __init__(self, output_idx=0):
        if sys.platform != "win32":
            raise RuntimeError("DXGI 仅支持 Windows")
        _load_deps()
        import comtypes
        c = _dxgi_com()
        ctypes_ = ctypes
        self._c = c
        self.factory = ctypes_.POINTER(c["DXGIFactory1"])()
        CreateDXGIFactory1 = ctypes_.windll.dxgi.CreateDXGIFactory1
        CreateDXGIFactory1.argtypes = [comtypes.GUID,
                                       ctypes_.POINTER(ctypes_.c_void_p)]
        CreateDXGIFactory1.restype = ctypes.c_int32
        pfactory = ctypes_.c_void_p(0)
        hr = CreateDXGIFactory1(c["DXGIFactory1"]._iid_,
                                ctypes_.byref(pfactory))
        self.factory = ctypes_.cast(pfactory,
                                    ctypes_.POINTER(c["DXGIFactory1"]))
        if hr < 0 or not self.factory:
            raise RuntimeError(f"CreateDXGIFactory1 failed 0x{hr & 0xFFFFFFFF:08X}")

        # 枚举所有适配器上的输出，按 output_idx 选中目标显示器
        self.adapter = None
        self.output = None
        self.out_desc = c["OUTPUT_DESC"]()
        idx = 0
        ai = 0
        while ai < 16:
            ad = ctypes_.POINTER(c["DXGIAdapter1"])()
            try:
                self.factory.EnumAdapters1(ai, ctypes_.byref(ad))
            except comtypes.COMError:
                break
            oi = 0
            while oi < 16:
                out = ctypes_.POINTER(c["DXGIOutput"])()
                try:
                    ad.EnumOutputs(oi, ctypes_.byref(out))
                except comtypes.COMError:
                    break
                desc = c["OUTPUT_DESC"]()
                out.GetDesc(ctypes_.byref(desc))
                if idx == output_idx and desc.AttachedToDesktop:
                    self.adapter, self.output, self.out_desc = ad, out, desc
                    break
                oi += 1
                idx += 1
            if self.output is not None:
                break
            ai += 1
        if self.output is None:
            raise RuntimeError(f"DXGI output {output_idx} not found")

        out1 = self.output.QueryInterface(c["DXGIOutput1"])
        # 建 D3D11 设备（绑定选中的适配器）
        D3D11CreateDevice = ctypes_.windll.d3d11.D3D11CreateDevice
        D3D11CreateDevice.argtypes = [
            ctypes_.c_void_p, ctypes_.c_int, ctypes_.c_void_p, ctypes_.c_uint,
            ctypes_.POINTER(ctypes_.c_uint), ctypes_.c_uint, ctypes_.c_uint,
            ctypes_.POINTER(ctypes_.c_void_p), ctypes_.c_void_p,
            ctypes_.POINTER(ctypes_.c_void_p),
        ]
        D3D11CreateDevice.restype = comtypes.HRESULT
        p_dev, p_ctx = ctypes_.c_void_p(), ctypes_.c_void_p()
        levels = (ctypes_.c_uint * 3)(0xB000, 0xA100, 0xA000)
        hr = D3D11CreateDevice(
            ctypes_.cast(self.adapter, ctypes_.c_void_p), 0, None, 0,
            levels, 3, 7, ctypes_.byref(p_dev), None, ctypes_.byref(p_ctx))
        self.device = ctypes_.cast(p_dev, ctypes_.POINTER(c["D3D11Device"]))
        self.context = ctypes_.cast(p_ctx,
                                    ctypes_.POINTER(c["D3D11DeviceContext"]))
        if hr < 0 or not self.device or not self.context:
            raise RuntimeError(f"D3D11CreateDevice failed 0x{hr & 0xFFFFFFFF:08X}")

        self.dupl = ctypes_.POINTER(c["DXGIOutputDuplication"])()
        out1.DuplicateOutput(self.device, ctypes_.byref(self.dupl))
        self.left = int(self.out_desc.DesktopCoordinates.left)
        self.top = int(self.out_desc.DesktopCoordinates.top)
        self.w = int(self.out_desc.DesktopCoordinates.right) - self.left
        self.h = int(self.out_desc.DesktopCoordinates.bottom) - self.top
        self.stage_tex = None
        self.stage_surf = None
        self._make_stage(self.w, self.h)
        self._held = False

    def _make_stage(self, w, h):
        c = self._c
        desc = c["TEXTURE2D_DESC"]()
        desc.Width, desc.Height = w, h
        desc.Format = 87               # DXGI_FORMAT_B8G8R8A8_UNORM
        desc.MipLevels = desc.ArraySize = 1
        desc.SampleDesc.Count, desc.SampleDesc.Quality = 1, 0
        desc.Usage = 3                 # D3D11_USAGE_STAGING
        desc.CPUAccessFlags = 0x20000  # D3D11_CPU_ACCESS_READ
        tex = ctypes.POINTER(c["D3D11Texture2D"])()
        self.device.CreateTexture2D(ctypes.byref(desc), None, ctypes.byref(tex))
        self.stage_tex = tex
        self.stage_surf = tex.QueryInterface(c["DXGISurface"])

    def grab(self, timeout_ms=0):
        """返回 (bgr, dirty_rects, info)；无新帧 bgr=None。"""
        import comtypes
        c = self._c
        info = c["FRAME_INFO"]()
        res = ctypes.POINTER(c["DXGIResource"])()
        try:
            self.dupl.AcquireNextFrame(int(timeout_ms),
                                       ctypes.byref(info), ctypes.byref(res))
        except comtypes.COMError as e:
            hr = e.hresult & 0xFFFFFFFF
            if hr == self.DXGI_ERROR_WAIT_TIMEOUT:
                return None, [], info
            if hr == self.DXGI_ERROR_ACCESS_LOST:
                raise RuntimeError("DXGI access lost")
            raise
        # 首个 AcquireNextFrame 可能返回未呈现的空白帧（LastPresentTime=0
        # 且 AccumulatedFrames=0），直接当无帧，避免首帧黑屏发给控制端
        if int(info.LastPresentTime) == 0 and int(info.AccumulatedFrames) == 0:
            self.dupl.ReleaseFrame()
            self._held = False
            return None, [], info
        self._held = True
        rects = []
        try:
            meta = int(info.TotalMetadataBufferSize)
            if meta > 0:
                buf = (ctypes.c_ubyte * meta)()
                used = ctypes.wintypes.UINT(0)
                try:
                    self.dupl.GetFrameDirtyRects(
                        meta, ctypes.cast(buf, ctypes.POINTER(ctypes.wintypes.RECT)),
                        ctypes.byref(used))
                    n = used.value // ctypes.sizeof(ctypes.wintypes.RECT)
                    for i in range(n):
                        r = ctypes.cast(buf, ctypes.POINTER(ctypes.wintypes.RECT))[i]
                        rects.append((int(r.left) - self.left, int(r.top) - self.top,
                                      int(r.right) - self.left,
                                      int(r.bottom) - self.top))
                except comtypes.COMError:
                    pass
                # 移动矩形（拖拽窗口时 GPU 只搬像素，也要纳入脏区）
                try:
                    used2 = ctypes.wintypes.UINT(0)
                    self.dupl.GetFrameMoveRects(
                        meta, ctypes.cast(buf, ctypes.POINTER(c["MOVE_RECT"])),
                        ctypes.byref(used2))
                    n2 = used2.value // ctypes.sizeof(c["MOVE_RECT"])
                    for i in range(n2):
                        m = ctypes.cast(buf, ctypes.POINTER(c["MOVE_RECT"]))[i]
                        r = m.DestinationRect
                        rects.append((int(r.left) - self.left, int(r.top) - self.top,
                                      int(r.right) - self.left,
                                      int(r.bottom) - self.top))
                except comtypes.COMError:
                    pass

            # 复制桌面纹理到 CPU 可读 staging 纹理并 Map。
            # 零拷贝包装映射内存 + cv2.cvtColor(BGRA2BGR) 一次性 SIMD 转换，
            # 比 string_at + ascontiguousarray 快 4 倍（1080p 27ms→6.6ms）。
            tex = res.QueryInterface(c["D3D11Texture2D"])
            self.context.CopyResource(self.stage_tex, tex)
            mr = c["MAPPED_RECT"]()
            self.stage_surf.Map(ctypes.byref(mr), 1)  # DXGI_MAP_READ
            try:
                pitch = int(mr.Pitch)
                arr = np.ctypeslib.as_array(
                    ctypes.cast(mr.pBits, ctypes.POINTER(ctypes.c_ubyte)),
                    shape=(self.h, pitch // 4, 4))
                bgr = cv2.cvtColor(arr[:, :self.w, :], cv2.COLOR_BGRA2BGR)
            finally:
                self.stage_surf.Unmap()
        finally:
            self.dupl.ReleaseFrame()
            self._held = False
        return bgr, rects, info

    def close(self):
        # 交给 comtypes 的 COM 指针析构释放，避免显式 Release 与
        # __del__ 双重释放导致退出时 access violation
        for attr in ("stage_surf", "stage_tex", "dupl", "context", "device",
                     "output", "adapter", "factory"):
            setattr(self, attr, None)


# ========================= 双向文件传输（两端共用） =========================
class FileMix:
    """控制端↔被控端共用的文件收发能力。

    协议 T_FILE 的 JSON：id/name/idx/total/data。
    id 用 "发送端标识-序号"，避免多个同名文件接收时串包。
    收件目录两端都可改（默认桌面），通过 set_recv_dir 设置。
    """

    FILE_CHUNK = 48 * 1024          # 64KB→48KB base64 后约 64KB，P2P 分片更稳

    def _init_file_transfer(self):
        self._file_rx = {}             # fid -> {"name","parts","total",...}
        self._file_seq = 0
        self._recv_dir = os.path.join(os.path.expanduser("~"), "Desktop")
        self._file_tag = "peer"
        self.on_progress = None        # UI 绑定的进度回调：on_progress(text)；None 则不上报

    def set_recv_dir(self, path, tag=None):
        if path:
            self._recv_dir = path
        if tag:
            self._file_tag = tag
        try:
            os.makedirs(self._recv_dir, exist_ok=True)
        except Exception:
            pass

    def send_file(self, path, rel_name=None, drop_pt=None, dest=None):
        """发单个文件。rel_name 支持子目录（发送文件夹时保留层级）。
        带 size+sha256 让接收端能校验完整性，杜绝缺块文件静默落盘。
        drop_pt=(x,y) 为控制端拖放点换算出的目标屏幕坐标，接收端据此决定
        保存到哪个文件夹窗口（ToDesk 式拖到哪存哪）；None 则用默认接收目录。
        v3.18.4: dest=对方目标目录绝对路径（来自目录浏览对话框），
        接收端优先用它；None 时走 drop_pt/默认目录。"""
        ch = getattr(self, "ch", None)
        if not ch or not ch.alive:
            self.on_status("还没连上，无法发文件")
            return False
        try:
            if not os.path.isfile(path):
                self.on_status(f"不是文件：{path}")
                return False
            with open(path, "rb") as f:
                data = f.read()
        except Exception as e:
            self.on_status(f"读文件失败：{e}")
            return False
        import hashlib
        size = len(data)
        digest = hashlib.sha256(data).hexdigest()
        self._file_seq += 1
        fid = f"{self._file_tag}-{int(time.time() * 1000)}-{self._file_seq}"
        name = rel_name or os.path.basename(path)
        chunk = self.FILE_CHUNK
        total = max(1, (size + chunk - 1) // chunk)
        prog = getattr(self, "on_progress", None)
        last_pct = -1
        try:
            for i in range(total):
                if not ch.alive:
                    return False
                msg = {
                    "id": fid, "name": name, "idx": i, "total": total,
                    "size": size, "sha256": digest,
                    "data": base64.b64encode(
                        data[i * chunk:(i + 1) * chunk]).decode()}
                if drop_pt:
                    msg["dx"] = int(drop_pt[0])
                    msg["dy"] = int(drop_pt[1])
                if dest:                       # v3.18.4: 对方指定目录
                    msg["dest"] = str(dest)
                ch.send_json(T_FILE, msg)
                pct = int((i + 1) * 100 / total)
                if prog and pct != last_pct:
                    last_pct = pct
                    sent_kb = min((i + 1) * chunk, size) // 1024
                    prog(f"↑ 发送 {name}  {pct}%  ({sent_kb}/{size // 1024} KB)")
        except Exception as e:
            self.on_status(f"发送文件失败：{e}")
            return False
        # P2P(UDP)：循环 send 只是把数据交给 socket，不代表对方收到。
        # 必须等在途分片全部被 ACK 才算真正发完，否则会出现"已发送"但对方卡 90%。
        drained = True
        if hasattr(ch, "wait_drained"):
            if prog:
                prog(f"↑ 发送 {name}  100%（等待对方接收确认…）")
            drained = ch.wait_drained(timeout=60)
            if not drained:
                self.on_status(f"文件 {name} 部分分片未确认，可能丢包，请重发")
                if prog:
                    prog(f"↑ 发送 {name}  未完成（部分分片未确认）")
                return False
        if prog:
            prog(f"↑ {name}  100%（对方已确认）")
        self.on_status(f"已发送 {name} ({size // 1024}KB)")
        return True

    def send_files(self, paths, drop_pt=None, dest=None):
        """发多个文件/文件夹（文件夹递归展开，保留相对路径）。
        drop_pt 为拖放点目标坐标，dest 为对方目标目录（v3.18.4），
        都透传给 send_file 决定接收端保存位置。"""
        if not paths:
            return
        ok = 0
        for path in paths:
            if os.path.isdir(path):
                root_name = os.path.basename(path.rstrip("\\/")) or "folder"
                for root, _dirs, files in os.walk(path):
                    for fn in files:
                        full = os.path.join(root, fn)
                        rel = os.path.join(
                            root_name, os.path.relpath(full, path))
                        if self.send_file(full, rel, drop_pt=drop_pt, dest=dest):
                            ok += 1
            elif os.path.isfile(path):
                if self.send_file(path, drop_pt=drop_pt, dest=dest):
                    ok += 1
        self.on_status(f"文件发送完成，共 {ok} 个")

    def _file_chunk(self, data):
        """接收分片：按 idx 归位，必须全部到齐才拼装，写完做 size+sha256 校验。
        兼容旧端（无 id/size/sha256 字段时只做分片齐全校验）。"""
        try:
            o = json.loads(data.decode())
        except Exception:
            return
        fid = o.get("id") or ("legacy:" + str(o.get("name")))
        name = str(o.get("name", "file")).replace("\\", "/")
        # 防目录穿越：只取相对路径，去掉盘符和 ../
        name = os.path.basename(name.split("/")[-1]) if ".." in name else name
        name = name.lstrip("/").replace(":", "")
        idx, total = int(o.get("idx", 0)), int(o.get("total", 1))
        st = self._file_rx.setdefault(
            fid, {"name": name, "parts": {}, "total": total,
                  "size": o.get("size"), "sha256": o.get("sha256"),
                  "dx": o.get("dx"), "dy": o.get("dy"),
                  "t0": time.time(), "tlast": time.time()})
        st["tlast"] = time.time()
        # 分片按 idx 归位（不依赖到达顺序），重复片直接覆盖
        try:
            st["parts"][idx] = base64.b64decode(o.get("data", ""))
        except Exception:
            return
        prog = getattr(self, "on_progress", None)
        got = len(st["parts"])
        pct = int(got * 100 / total)
        if prog and pct != st.get("_pct", -1):
            st["_pct"] = pct
            prog(f"↓ 接收 {name}  {pct}%  ({got}/{total} 片)")
        # 关键：必须 idx 0..total-1 全部到齐，不能只看最后一片
        if got < total or any(i not in st["parts"] for i in range(total)):
            return
        st = self._file_rx.pop(fid, None)
        buf = b"".join(st["parts"][i] for i in range(total))
        # 完整性校验：大小 + sha256，任一不符就丢弃，绝不落盘坏文件
        if st.get("size") is not None and len(buf) != int(st["size"]):
            self.on_status(
                f"文件校验失败：{name} 大小不符 "
                f"({len(buf)} != {st['size']})，已丢弃，请重发")
            return
        if st.get("sha256"):
            import hashlib
            if hashlib.sha256(buf).hexdigest() != st["sha256"]:
                self.on_status(f"文件校验失败：{name} 内容损坏，已丢弃，请重发")
                return
        # 目标目录优先级（v3.18.4）：
        #   1) dest：主控端在"选择对方保存位置"对话框里指定的目录
        #   2) drop_pt 定位的鼠标下方文件夹窗口（旧拖放，已禁用但兼容）
        #   3) 默认接收目录
        dest_dir = self._recv_dir
        want = st.get("dest")
        if want:
            try:
                p = os.path.abspath(os.path.expanduser(str(want)))
                if os.path.isdir(p):
                    dest_dir = p
                    self.on_status(f"保存到指定目录 → {p}")
                else:
                    self.on_status(f"对方指定目录不存在（{want}），存默认目录")
            except Exception:
                pass
        elif st.get("dx") is not None and st.get("dy") is not None:
            target = explorer_path_at(int(st["dx"]), int(st["dy"]))
            if target:
                dest_dir = target
                self.on_status(f"拖放定位 → {target}")
        # 同名文件自动加序号，绝不覆盖已有文件
        dest = os.path.join(dest_dir, name)
        base, ext = os.path.splitext(dest)
        n = 1
        while os.path.exists(dest):
            dest = f"{base}({n}){ext}"
            n += 1
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "wb") as f:
                f.write(buf)
            if prog:
                prog(f"↓ {name}  100%（校验通过）")
            self.on_status(f"收到文件 → {dest} ({len(buf) // 1024}KB，校验通过)")
        except Exception as e:
            # 拖放目标目录写失败（如权限/被删除）→ 回退默认目录再试一次
            if dest_dir != self._recv_dir:
                try:
                    fallback = os.path.join(self._recv_dir, name)
                    fb, fe = os.path.splitext(fallback)
                    m = 1
                    while os.path.exists(fallback):
                        fallback = f"{fb}({m}){fe}"
                        m += 1
                    with open(fallback, "wb") as f:
                        f.write(buf)
                    self.on_status(f"目标目录不可写，已存默认目录 → {fallback}")
                    return
                except Exception:
                    pass
            self.on_status(f"写文件失败：{e}")

    def _check_file_timeout(self, limit=90):
        """定时检查：长时间没收齐的文件提示失败并清理，避免进度永久卡住。
        由 UI 每秒轮询调用；tlast 超过 limit 秒没变化即判定传输中断。"""
        now = time.time()
        for fid, st in list(self._file_rx.items()):
            if now - st.get("tlast", now) < limit:
                continue
            name = st.get("name", "?")
            got = len(st.get("parts", {}))
            total = st.get("total", 1)
            self._file_rx.pop(fid, None)
            self.on_status(f"文件接收超时：{name} 只收到 {got}/{total} 片，已取消，请重发")
            prog = getattr(self, "on_progress", None)
            if prog:
                prog(f"↓ {name}  失败（{got}/{total} 片超时未收齐）")


def _is_public_ip(ip):
    """判断是否为可路由公网 IPv4（排除 RFC1918/回环/链路本地/CGNAT）。"""
    try:
        import ipaddress
        a = ipaddress.ip_address(ip)
        if a.version != 4:
            return False
        return not (a.is_private or a.is_loopback or a.is_link_local or
                    a.is_reserved or a.is_multicast or
                    ipaddress.ip_address("100.64.0.0") <= a <=
                    ipaddress.ip_address("100.127.255.255"))
    except Exception:
        return False


def _is_global_v6(ip):
    """v3.41: 判断是否为可路由公网 IPv6 单播地址。
    排除 ::1 / fe80:: / fc00::(ULA) / 组播 / Teredo(2001::/32) / 6to4(2002::/16)，
    避免把隧道过渡地址当成可用直连地址，导致假 IPv6 反而拖慢打洞。"""
    try:
        import ipaddress
        a = ipaddress.ip_address(ip)
        if a.version != 6:
            return False
        if (not a.is_global or a.is_loopback or a.is_link_local or
                a.is_multicast or a.is_unspecified):
            return False
        if a in ipaddress.ip_network("2001::/32") or a in ipaddress.ip_network("2002::/16"):
            return False
        return True
    except Exception:
        return False


def _local_v6_addrs():
    """v3.41: 枚举本机公网 IPv6 地址（去重保序）。
    优先用 UDP 源地址选择探测拿到实际出接口地址（多网卡场景最准），
    再从 getaddrinfo 补充其余可用地址。UDP connect 不发任何包，仅查路由。"""
    out, seen = [], set()

    def add(ip):
        try:
            ip = str(ip).strip()
            if _is_global_v6(ip) and ip not in seen:
                seen.add(ip)
                out.append(ip)
        except Exception:
            pass

    try:
        s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        try:
            s.connect(("2001:4860:4860::8888", 53))
            add(s.getsockname()[0])
        finally:
            s.close()
    except Exception:
        pass
    try:
        for fam, _, _, _, sa in socket.getaddrinfo(
                socket.gethostname(), None, socket.AF_INET6):
            add(sa[0])
    except Exception:
        pass
    return out


def _punch_best(code, ep, udp4_sock, udp6_sock, on_status=log, quick=False):
    """v3.41: IPv6 优先、IPv4 兜底的打洞选择器。
    返回 (sock, peer, tag)；tag 为 'v6'/'v4'，供 T_ICE_OK 校验双端同路径。
    IPv6 无 NAT 转换，两端均有公网 IPv6 时可直接双向 UDP 到达；
    任一端无 IPv6 或 IPv6 被防火墙拦时，无缝回退现有 STUN/UPnP IPv4 链路。

    v3.42: quick=True 表示本端未拿到任何 STUN/UPnP/IPv6 映射（UDP 出站很可能
    被防火墙封禁），此时 IPv4 只快速试 1 轮（≤2s），避免 TCP 中继推流被
    3 轮 ×5s = 15s 的打洞超时阻塞。中继本身是 TCP，封 UDP 仍可正常远程。"""
    try:
        ep = ep or {}
        v6 = ep.get("v6") or []
    except Exception:
        ep, v6 = {}, []
    if udp6_sock is not None and v6:
        try:
            on_status(f"IPv6 直连尝试中（{len(v6)} 个候选）…")
        except Exception:
            pass
        try:
            s, peer = _hole_punch(code, "", 0, sock=udp6_sock,
                                  extra_peers=v6, timeout=2.0, rounds=2,
                                  on_status=on_status)
            if s is not None:
                return s, peer, "v6"
        except Exception:
            pass
    ip, port = ep.get("ip", ""), int(ep.get("port", 0) or 0)
    if udp4_sock is None or not ip or not port:
        return None, None, ""
    extra = ep.get("eps") or []
    rounds, timeout = (1, 2.0) if quick else (3, 5.0)
    try:
        if quick:
            on_status("UDP 映射未确认，快速尝试 1 轮后使用 TCP 中继")
        else:
            on_status(f"P2P 打洞中 → {ip}:{port} …（{len(extra) + 1} 个候选）")
    except Exception:
        pass
    s, peer = _hole_punch(code, ip, port, sock=udp4_sock, timeout=timeout,
                          extra_peers=extra, rounds=rounds, on_status=on_status)
    return (s, peer, "v4") if s is not None else (None, None, "")


def _punch_fail_hint(owner):
    """打洞失败时给出准确提示：区分本端映射失败与对端不可达，别再冤枉 UPnP。"""
    # STUN/UPnP 成功说明本端映射端点准确，问题多在对方 UDP 入站被拦
    if getattr(owner, "stun_ip", "") or getattr(owner, "upnp_ip", ""):
        return ("P2P 打洞未成功，走中继（本端映射正常，"
                "多为对端 UDP 入站被拦/对称 NAT；两端都开 UPnP 效果最好）")
    if getattr(owner, "public_ip", ""):
        return "P2P 直连失败，走中继（有公网 IP，检查系统防火墙 UDP 入站）"
    return ("P2P 打洞未成功，走中继（本端 STUN/UPnP 均未拿到公网端点，"
            "多为对称 NAT 或 UDP 出站被拦；可设 DMZ 或换网络）")


def _setup_upnp(owner, on_status=log):
    """给连接对象建立 UPnP 端口映射。成功则把公网 IP/端口挂到对象上，
    并注册 atexit 退出时清理映射。失败完全静默。"""
    owner.upnp = None
    owner.upnp_ip = ""
    owner.upnp_port = 0
    if sys.platform != "win32" and sys.platform != "linux":
        return
    try:
        u = UPnP(on_status=on_status)
        ext = u.add_udp(owner.udp_port)
        if ext:
            owner.upnp = u
            owner.upnp_port = owner.udp_port
            atexit.register(u.delete)
            # 只有真公网 IP 才上报给对端；私网（多层NAT/CGNAT）不能用，
            # 否则对端拿这个不可路由地址打洞必失败——仍回退 relay 源 IP。
            if _is_public_ip(ext):
                owner.upnp_ip = ext
                on_status(f"UPnP 映射成功：公网 {ext}:{owner.udp_port}（P2P 可用）")
            else:
                on_status(f"UPnP 已映射但出口为私网 {ext}（多层NAT），"
                          "打洞仍尝试直连")
        else:
            # v3.3：把 UPnP 卡在哪一步说清楚，用户开着 UPnP 却失败时能自查
            detail = ""
            if getattr(u, "diag", None):
                detail = "；".join(u.diag[-2:])
            on_status("UPnP 未取得映射"
                      + (f"（{detail}）" if detail else "")
                      + "，打洞改用 STUN/直连尝试")
    except Exception:
        pass


def _collect_local_eps(owner):
    """汇总本端可用于打洞的公网候选端点（去重保序）。
    顺序即优先级：STUN 反射 > UPnP 映射 > 公共 IP 直连。
    这些候选会经中继 HELLO 上报，对端打洞时一并尝试。"""
    eps = []
    seen = set()

    def add(ip, port, src):
        try:
            ip = str(ip).strip()
            port = int(port)
            if ip and port and _is_public_ip(ip) and (ip, port) not in seen:
                seen.add((ip, port))
                eps.append({"ip": ip, "port": port, "src": src})
        except Exception:
            pass

    add(getattr(owner, "stun_ip", ""), getattr(owner, "stun_port", 0), "stun")
    if getattr(owner, "upnp_ip", ""):
        # AddAnyPortMapping 可能分配了不同外部端口，以 u.mapped_port 为准
        up = getattr(owner, "upnp", None)
        ext_port = getattr(up, "mapped_port", None) or getattr(owner, "upnp_port", 0)
        add(owner.upnp_ip, ext_port, "upnp")
    return eps


def _hello_p2p_fields(owner, hello):
    """把本端公网端点写进 HELLO：主端点(stun) + 全部候选 eps。"""
    eps = _collect_local_eps(owner)
    if getattr(owner, "upnp_ip", ""):
        hello["public_ip"] = owner.upnp_ip
    if getattr(owner, "stun_ip", "") and getattr(owner, "stun_port", 0):
        hello["stun_ip"] = owner.stun_ip
        hello["stun_port"] = owner.stun_port
    if eps:
        hello["eps"] = eps
    if getattr(owner, "v6_eps", None):
        hello["v6"] = owner.v6_eps
    return hello


def make_relay_ep(hello, src_ip):
    """服务端：由 HELLO 构造下发给对端的端点对象（主端点 + 全部候选）。

    v3.3 关键改进：即使 STUN 成功，也把"TCP 源 IP + udp_port"放进候选——
    云中继 UDP 常被安全组封，STUN 拿不到，但全锥 NAT 下 TCP 源 IP 配
    打洞 socket 端口往往正是可达端点。多候选一起打，成功率大幅提升。
    """
    udp_port = int(hello.get("udp_port", 0) or 0)
    stun_ip = str(hello.get("stun_ip", "") or "").strip()
    stun_port = int(hello.get("stun_port", 0) or 0)
    pub_ip = str(hello.get("public_ip", "") or "").strip()

    if stun_ip and stun_port:
        main = {"ip": stun_ip, "port": stun_port}
    elif pub_ip and udp_port:
        main = {"ip": pub_ip, "port": udp_port}
    else:
        main = {"ip": src_ip, "port": udp_port}

    eps = []
    seen = set()

    def add(ip, port):
        try:
            ip, port = str(ip).strip(), int(port)
            if ip and port and (ip, port) not in seen:
                seen.add((ip, port))
                eps.append({"ip": ip, "port": port})
        except Exception:
            pass

    # 顺序：客户端上报的（stun/upnp/public-stun）优先，再兜底 TCP 源 IP
    for e in (hello.get("eps") or []):
        try:
            add(e.get("ip"), e.get("port"))
        except Exception:
            pass
    add(main["ip"], main["port"])
    add(src_ip, udp_port)             # 全锥 NAT 兜底，几乎总是可用
    if not eps:
        eps.append(main)

    out = dict(main)
    out["eps"] = eps
    # v3.41: 透传本端 IPv6 候选（服务端只是转发，不做地址转换）
    v6 = []
    for e in (hello.get("v6") or []):
        try:
            ip, port = str(e.get("ip", "")).strip(), int(e.get("port", 0))
            if _is_global_v6(ip) and port and {"ip": ip, "port": port} not in v6:
                v6.append({"ip": ip, "port": port})
        except Exception:
            continue
    if v6:
        out["v6"] = v6
    return out


# ========================= v3.52: 多中继 / 诊断 / 隐私屏 / 会话管理 =========================
def _parse_relays(server, port, extra=""):
    """把主中继 + cfg 里的备用中继解析成有序去重 [(host, port)]。
    extra 支持 'host:port;host2:port2' 或逗号分隔，端口缺省沿用 port。"""
    out, seen = [], set()

    def add(h, p):
        try:
            h = str(h or "").strip()
            p = int(p)
            if h and 1 <= p <= 65535 and (h, p) not in seen:
                seen.add((h, p))
                out.append((h, p))
        except Exception:
            pass

    add(server, port)
    for item in re.split(r"[;,，\s]+", str(extra or "")):
        if not item.strip():
            continue
        if ":" in item:
            h, _, p = item.rpartition(":")
            add(h, p if p.isdigit() else port)
        else:
            add(item, port)
    return out


def _probe_relay(ep, timeout=RELAY_PROBE_TIMEOUT):
    """TCP 连通性与延迟探测（不发 HELLO，避免污染中继会话表）。
    返回 (ok, latency_ms)。"""
    t0 = time.time()
    s = None
    try:
        s = socket.create_connection(ep, timeout=timeout)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return True, round((time.time() - t0) * 1000, 1)
    except OSError:
        return False, -1.0
    finally:
        if s is not None:
            try:
                s.close()
            except Exception:
                pass


class RelayPool:
    """多中继择优 + 快速故障切换（移植原项目 rc-relay 多中继设计思路）。
    启动时并发探测按延迟排序；会话中断时把当前节点降权并切到次优节点。"""

    def __init__(self, endpoints, on_status=log):
        self.endpoints = list(endpoints) or [(HOST_SERVER, HOST_PORT)]
        self.on_status = on_status
        self.dead = set()
        self.scores = {}
        self.active = self.endpoints[0]

    def rank(self):
        """并发探测，返回按延迟排序的端点列表（不可用节点排在末尾）。"""
        res = {}

        def work(ep):
            res[ep] = _probe_relay(ep)

        ts = [threading.Thread(target=work, args=(ep,), daemon=True)
              for ep in self.endpoints]
        for t in ts:
            t.start()
        for t in ts:
            t.join(RELAY_PROBE_TIMEOUT + 0.3)
        ok = [ep for ep in self.endpoints if res.get(ep, (False,))[0]]
        bad = [ep for ep in self.endpoints if not res.get(ep, (False,))[0]]
        self.scores = {ep: res.get(ep, (False, -1.0))[1] for ep in self.endpoints}
        self.dead = set(bad)
        self.endpoints = ok + bad
        if self.endpoints:
            self.active = self.endpoints[0]
        for ep in ok:
            self.on_status(f"中继探测 {ep[0]}:{ep[1]} → "
                           f"{self.scores[ep]:.0f}ms")
        return self.endpoints

    def mark_dead(self, ep):
        self.dead.add(ep)
        if ep in self.endpoints:
            self.endpoints.remove(ep)
            self.endpoints.append(ep)

    def best(self):
        for ep in self.endpoints:
            if ep not in self.dead:
                return ep
        return self.endpoints[0] if self.endpoints else (HOST_SERVER, HOST_PORT)

    def next_after(self, ep):
        """当前中继失败后切到下一个可用节点（轮换，避免反复撞同一死节点）。"""
        self.mark_dead(ep)
        nxt = self.best()
        if nxt != ep:
            self.on_status(f"中继 {ep[0]}:{ep[1]} 不可用，切换 → "
                           f"{nxt[0]}:{nxt[1]}")
        return nxt


def run_doctor(server=HOST_SERVER, port=HOST_PORT, code=None,
               on_status=log, check_clock=False):
    """一键网络诊断（对应原项目 remote-control doctor 的本地等价实现）。
    返回 dict：各项检查结果 + 面向用户的连接建议。"""
    r = {"server": server, "port": port, "checks": {}, "advice": "", "ok": False}
    # 1) DNS / Fake-IP（Clash 等代理返回 198.18.0.0/15 假地址）
    dns_ip = ""
    try:
        dns_ip = socket.gethostbyname(server)
    except Exception as e:
        r["checks"]["dns"] = f"解析失败：{str(e)[:60]}"
    else:
        fake = dns_ip.startswith(("198.18.", "198.19."))
        r["checks"]["dns"] = ("Fake-IP 异常（代理拦截 DNS）" if fake
                              else f"正常 {dns_ip}")
        r["fake_ip"] = fake
    # 2) 公网 IPv6
    v6 = [ip for ip in _local_v6_addrs() if _is_global_v6(ip)]
    r["checks"]["ipv6"] = (f"可用 {v6[0]}" if v6 else "无公网 IPv6")
    r["ipv6"] = bool(v6)
    # 3) 中继 TCP 连通性与延迟
    ep = (server, port)
    ok, ms = _probe_relay(ep)
    r["checks"]["relay_tcp"] = f"{ms:.0f}ms" if ok else "不可达"
    r["relay_tcp_ms"] = ms if ok else -1.0
    # 4) 中继 UDP STUN（判断是否被防火墙/安全组封 UDP）
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("0.0.0.0", 0))
        s.settimeout(1.2)
        sip, sport = _stun_probe(s, server, port, code or "666666", timeout=1.2)
        r["checks"]["relay_udp"] = f"通，公网映射 {sip}:{sport}" if sip else "被拦/超时"
        r["stun_ip"] = sip or ""
    except Exception:
        r["checks"]["relay_udp"] = "被拦/超时"
        r["stun_ip"] = ""
    finally:
        try:
            s.close()
        except Exception:
            pass
    # 5) 公共 STUN（判断自身 UDP 出站）
    try:
        s2 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s2.bind(("0.0.0.0", 0))
        pip, _ = _std_stun_probe(s2, *PUBLIC_STUN[0][:2], timeout=1.2)
        r["checks"]["udp_out"] = f"通，公网 {pip}" if pip else "UDP 出站受限"
        r["udp_out"] = bool(pip)
    except Exception:
        r["checks"]["udp_out"] = "UDP 出站受限"
        r["udp_out"] = False
    finally:
        try:
            s2.close()
        except Exception:
            pass
    # 6) 可选 HTTP Date 时钟偏移（证书/AES 握手依赖系统时间）
    if check_clock:
        try:
            req = urllib.request.Request("http://www.baidu.com", method="HEAD")
            with urllib.request.urlopen(req, timeout=2) as resp:
                dt = parsedate_to_datetime(resp.headers.get("Date"))
                skew = abs(time.time() - dt.timestamp())
                r["clock_skew_sec"] = round(skew, 1)
                r["checks"]["clock"] = ("正常" if skew < 600
                                        else f"偏移 {skew/60:.0f} 分钟（≥10 分钟会失败）")
        except Exception:
            r["checks"]["clock"] = "未检测（外网不可达）"
    # 7) 结论与建议
    if r.get("fake_ip"):
        r["advice"] = "DNS 返回 Fake-IP：关闭代理的 Fake-IP 或给中继域名加直连规则"
    elif not ok:
        r["advice"] = "中继 TCP 不可达：检查服务器端口与安全组（默认 59666/TCP）"
    elif not r.get("udp_out") and not r.get("ipv6"):
        r["advice"] = "UDP 出站受限：可用 TCP 中继，P2P 直连不可用；多中继可提升稳定性"
    elif not r.get("ipv6"):
        r["advice"] = "链路正常；无公网 IPv6，P2P 走 IPv4 打洞"
    else:
        r["advice"] = "链路正常，IPv4/IPv6 与中继均可用"
    r["ok"] = ok and not r.get("fake_ip")
    for k, v in r["checks"].items():
        on_status(f"  [诊断] {k}: {v}")
    on_status(f"  [诊断] 建议：{r['advice']}")
    return r


class PrivacyShield:
    """被控端隐私屏（移植原项目隐私屏思路）：
    Win32 全屏置顶黑窗 + WDA_EXCLUDEFROMCAPTURE（本地可见、抓屏不可见），
    并锁定本地键鼠；带 15 分钟自动解锁看门狗，防止异常时锁死本机。
    Win10 2004+ 支持 WDA_EXCLUDEFROMCAPTURE(0x11)；不支持时拒绝开启，
    避免把远程画面一起遮黑。"""
    WDA_EXCLUDEFROMCAPTURE = 0x11
    PRIVACY_MAX_SEC = 900

    def __init__(self, on_status=log):
        self.on_status = on_status
        self.on = False
        self.hwnd = None
        self._thread = None
        self._stop = threading.Event()

    @staticmethod
    def _supported():
        return sys.platform == "win32" and hasattr(ctypes.windll.user32,
                                                    "SetWindowDisplayAffinity")

    def enable(self):
        if self.on or not self._supported():
            return False
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        for _ in range(40):
            if self.on or not self._thread.is_alive():
                break
            time.sleep(0.02)
        if self.on:
            self.on_status("隐私屏已开启：本地遮屏并锁定键鼠（远程画面不受影响）")
            threading.Thread(target=self._watchdog, daemon=True).start()
        return self.on

    def _run(self):
        u32 = ctypes.windll.user32
        g32 = ctypes.windll.gdi32
        from ctypes import wintypes
        WNDCLASSW = type("WNDCLASSW", (ctypes.Structure,), {
            "_fields_": [("style", wintypes.UINT),
                         ("lpfnWndProc", ctypes.c_void_p),
                         ("cbClsExtra", ctypes.c_int),
                         ("cbWndExtra", ctypes.c_int),
                         ("hInstance", wintypes.HINSTANCE),
                         ("hIcon", wintypes.HICON),
                         ("hCursor", wintypes.HANDLE),
                         ("hbrBackground", wintypes.HBRUSH),
                         ("lpszMenuName", wintypes.LPCWSTR),
                         ("lpszClassName", wintypes.LPCWSTR)]})
        CB = ctypes.WINFUNCTYPE(wintypes.LRESULT, wintypes.HWND,
                                wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        cls = WNDCLASSW()
        cls.style = 0
        cls.lpfnWndProc = ctypes.cast(CB(lambda h, m, w, l: u32.DefWindowProcW(
            h, m, w, l)), ctypes.c_void_p)
        cls.hInstance = u32.GetModuleHandleW(None)
        cls.hbrBackground = g32.GetStockObject(1)   # BLACK_BRUSH
        cls.lpszClassName = "RemotePrivacyShield"
        u32.RegisterClassW(ctypes.byref(cls))
        w = u32.GetSystemMetrics(0)
        h = u32.GetSystemMetrics(1)
        hwnd = u32.CreateWindowExW(
            0x00000008 | 0x00000080 | 0x00080000,  # TOPMOST | TOOLWINDOW | NOACTIVATE
            "RemotePrivacyShield", "", 0x80000000,  # WS_POPUP
            0, 0, w, h, None, None, cls.hInstance, None)
        if not hwnd:
            return
        if not u32.SetWindowDisplayAffinity(
                wintypes.HWND(hwnd), wintypes.DWORD(self.WDA_EXCLUDEFROMCAPTURE)):
            u32.DestroyWindow(hwnd)
            self.on_status("隐私屏不可用：系统不支持 WDA_EXCLUDEFROMCAPTURE")
            return
        self.hwnd = hwnd
        u32.ShowWindow(hwnd, 5)
        u32.UpdateWindow(hwnd)
        u32.BlockInput(True)
        self.on = True
        while not self._stop.is_set():
            time.sleep(0.2)
        # 解锁必须在同一线程完成，确保 BlockInput 由加锁线程释放
        try:
            u32.BlockInput(False)
        except Exception:
            pass
        try:
            u32.DestroyWindow(hwnd)
        except Exception:
            pass
        self.hwnd = None
        self.on = False

    def _watchdog(self):
        end = time.time() + self.PRIVACY_MAX_SEC
        while self.on and time.time() < end and not self._stop.is_set():
            time.sleep(0.5)
        if self.on:
            self.on_status("隐私屏超时自动解除（15 分钟保护）")
            self.disable()

    def disable(self):
        if not self.on and not self._thread:
            return False
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(1.0)
        self.on = False
        self.on_status("隐私屏已关闭")
        return True


class SessionManager:
    """多标签/多屏副窗会话管理（移植原项目多标签会话与单屏副窗思路）。
    每个会话拥有独立 cv2 窗口标题，可单独拖出为副窗、独立断开，互不影响。"""

    def __init__(self, status_path=None, on_status=log):
        self.sessions = {}
        self._next_id = 1
        self.lock = threading.Lock()
        self.on_status = on_status
        self.status_path = status_path or os.path.join(
            os.path.dirname(os.path.abspath(sys.argv[0])), "sessions.json")

    def _save_status(self):
        try:
            with open(self.status_path, "w", encoding="utf-8") as f:
                json.dump(
                    [{"id": k, "server": v.server, "port": v.port,
                      "code": v.code, "state": getattr(v, "_state", "idle"),
                      "link": getattr(v, "link_mode", "relay")}
                     for k, v in self.sessions.items()], f)
        except Exception:
            pass

    def open(self, server, port, code, **kw):
        with self.lock:
            sid = self._next_id
            self._next_id += 1
            win = f"Remote Desk [{code}] #{sid}"
            def st(msg, sid=sid):
                self.on_status(f"[会话#{sid}] {msg}")
            v = Viewer(server, port, code, on_status=st, **kw)
            v.WIN = win
            self.sessions[sid] = v
        self._save_status()
        threading.Thread(target=v.run, daemon=True).start()
        return sid, v

    def close(self, sid):
        with self.lock:
            v = self.sessions.pop(sid, None)
        if v:
            v.alive = False
            try:
                if v.ch:
                    v.ch.close()
            except Exception:
                pass
            self._save_status()
            return True
        return False

    def close_all(self):
        for sid in list(self.sessions):
            self.close(sid)

    def list_sessions(self):
        with self.lock:
            return [{"id": k, "server": v.server, "port": v.port,
                     "code": v.code, "state": getattr(v, "_state", "idle"),
                     "link": getattr(v, "link_mode", "relay"),
                     "alive": v.alive}
                    for k, v in self.sessions.items()]


# ========================= v3.53: 自研 WireGuard Mesh 服务 =========================
class MeshService:
    """把 wgmesh.WgMeshNode 接入现有中继：
      * 独立以 role='mesh' 连接中继，不影响 host/view 配对
      * 中继负责同组节点发现(T_MESH_HELLO)与加密包兜底转发(T_MESH_PKT)
      * 优先直连对端公网端点，不通时经中继转发 WireGuard 密文（DERP-lite）
      * 无管理员权限 / 无 Wintun 驱动时安全降级，不启用虚拟网卡
    """

    def __init__(self, group=MESH_GROUP_DEF, vip=MESH_VIP_DEF,
                 server=HOST_SERVER, port=HOST_PORT, wg_port=51820,
                 wintun_dll=None, on_status=log):
        self.group, self.vip = str(group), str(vip)
        self.server, self.port, self.wg_port = server, int(port), int(wg_port)
        self.wintun_dll, self.on_status = wintun_dll, on_status
        self.alive = False
        self.node = None
        self.ch = None
        self.identity_path = os.path.join(
            os.path.dirname(os.path.abspath(cfg_path())), "mesh_identity.json")
        self.priv, self.pub = self._load_identity()

    def _load_identity(self):
        """首次运行生成 Curve25519 静态密钥并持久化（私钥绝不写日志）。"""
        try:
            import wgmesh as W
            if os.path.isfile(self.identity_path):
                d = json.load(open(self.identity_path, encoding="utf-8"))
                priv = bytes.fromhex(d["priv"])
                return priv, W.wg_pubkey(priv)
            priv, pub = W.wg_genkey()
            with open(self.identity_path, "w", encoding="utf-8") as f:
                json.dump({"priv": priv.hex(), "pub": pub.hex(),
                           "vip": self.vip}, f)
            return priv, pub
        except Exception as e:
            self.on_status(f"Mesh 身份初始化失败：{e}")
            return b"", b""

    @staticmethod
    def available():
        """v3.55: 只需随程序内置的官方 wintun.dll 存在；驱动由
        WintunCreateAdapter 在管理员/SYSTEM 下自动安装（不再要求预先加载）。"""
        try:
            import wgmesh as W
            return W.WintunAdapter.available()
        except Exception:
            return False

    @staticmethod
    def diagnose():
        """v3.55: 返回 DLL / 驱动 / 权限 / SYSTEM 服务诊断。"""
        d = {"dll_ok": False, "driver": 0, "admin": False,
             "system": False, "svc_installed": False, "svc_running": False}
        try:
            import wgmesh as W
            d.update(W.WintunAdapter.diagnose())
        except Exception:
            pass
        try:
            st = mesh_svc_status()
            d["svc_installed"] = bool(st.get("installed"))
            d["svc_running"] = bool(st.get("running"))
        except Exception:
            pass
        return d

    def _stun_endpoint(self):
        try:
            if self.node and self.node.device.sock:
                ip, p = _stun_probe(self.node.device.sock,
                                    self.server, self.port, self.group, timeout=1.2)
                if ip and p:
                    return f"{ip}:{p}"
        except Exception:
            pass
        return ""

    def start(self):
        if self.alive:
            return True
        try:
            import wgmesh as W
        except Exception as e:
            self.on_status(f"Mesh 启动失败：缺少 wgmesh/cryptography（{e}）")
            return False
        if not self.priv:
            return False
        self.alive = True
        self.node = W.WgMeshNode(
            self.vip, port=self.wg_port, group=self.group,
            wintun_dll=self.wintun_dll, on_status=self.on_status,
            discovery_send=self._send_discovery,
            relay_send=self._send_wg,
            advertised_endpoint="")
        # 先测 STUN 得到公网端点，用于对等端直连
        self.node.advertised_endpoint = self._stun_endpoint()
        ok = self.node.start()
        if not ok:
            self.alive = False
            return False
        _cfg_update(mesh=1, mesh_group=self.group, mesh_vip=self.vip,
                    mesh_wg_port=self.wg_port)
        threading.Thread(target=self._relay_loop, daemon=True).start()
        self.on_status(f"Mesh 已启动：虚拟 IP {self.vip} · 组 {self.group} · "
                       f"公钥 {self.pub.hex()[:12]}…")
        return True

    def _cfg_sync(self):
        """v3.53: 监听 cfg.mesh，支持 CLI `mesh --off` 即时停止。"""
        try:
            want = int(_cfg_read().get("mesh", 1))
        except Exception:
            return True
        if not want:
            if self.alive:
                self.on_status("Mesh 已通过配置关闭")
                self.stop()
            return False
        return True

    def _send_discovery(self, payload):
        ch = self.ch
        if ch and ch.alive:
            ch.send(T_MESH_HELLO, payload)

    def _send_wg(self, target_pub, wg_packet):
        ch = self.ch
        if ch and ch.alive:
            if isinstance(target_pub, (bytes, bytearray)):
                pub_b = bytes(target_pub)
            else:
                pub_b = bytes.fromhex(str(target_pub))
            if len(pub_b) == 32:
                ch.send(T_MESH_PKT, pub_b + wg_packet)

    def _relay_loop(self):
        while self.alive and self._cfg_sync():
            conn = None
            try:
                conn = dial(self.server, self.port, tries=2)
                # Mesh 载荷本身是 WireGuard 密文，端到端已加密；控制面明文直连中继
                self.ch = Chan(conn)
                hello = {"role": "mesh", "code": self.group,
                         "pub": self.pub.hex(),
                         "udp_port": self.node.device.port}
                self.ch.send(T_HELLO, json.dumps(hello).encode())
                conn.settimeout(None)
                self.ch.on_send = lambda n: None
                # 中继连通后广播一次身份，让同组 peer 立刻相互握手
                self.node.announce()
                while self.alive and self.ch and self.ch.alive:
                    try:
                        mt, data = self.ch.recv(timeout=1.0)
                    except socket.timeout:
                        continue
                    if mt == T_MESH_HELLO:
                        self.node.on_peer_hello(data)
                    elif mt == T_MESH_PKT and len(data) > 32:
                        self.node.device.process_packet(data[32:])
                    elif mt == T_PING:
                        self.ch.send(T_PONG, data)
            except Exception as e:
                if self.alive:
                    self.on_status(f"Mesh 中继重连中：{str(e)[:60]}")
            finally:
                self.ch = None
                try:
                    conn.close()
                except Exception:
                    pass
                if self.alive:
                    time.sleep(2.0)

    def status(self):
        d = {"running": False, "vip": self.vip, "group": self.group,
             "pub": self.pub.hex(), "available": self.available()}
        if self.node:
            d.update(self.node.status())
            d["running"] = bool(self.alive and self.node.tun.session)
        return d

    def stop(self, delete_adapter=False):
        self.alive = False
        if self.ch:
            self.ch.close()
            self.ch = None
        if self.node:
            self.node.stop(delete_adapter=delete_adapter)


# ========================= 被控端 =========================
class Host(FileMix):
    def __init__(self, server, port, code, on_status=log,
                 codec_mode=CODEC_AUTO, audio_on=False,
                 fps_mode=FPS_30, res_mode=RES_NATIVE, video_codec="h264",
                 encoder_prefer="auto", relays=None, allow_exec=False):
        _load_deps()
        self.server, self.port, self.code = server, port, code
        self.on_status = on_status
        # v3.52: 多中继池 + 隐私屏 + CLI 执行开关（默认关闭，防止任意命令执行）
        self.relay_pool = RelayPool(_parse_relays(server, port, relays), on_status)
        self.privacy_shield = PrivacyShield(on_status)
        self.allow_exec = bool(allow_exec)
        self.codec_mode = codec_mode
        self.video_codec = video_codec if video_codec in ("h264", "h265", "av1", "desk") else "h264"
        # v3.17.6: 具体编码器偏好，主控端可选并实时同步（auto=自动降级链）
        self.encoder_prefer = encoder_prefer or "auto"
        self.audio_on = audio_on
        # v3.7: 帧率/分辨率档位（v3.18: 支持 120fps / 4K）
        self.fps_mode = FPS_MAP.get(str(fps_mode), FPS_30)
        self.res_mode = res_mode if res_mode in RES_MODES else RES_NATIVE
        self._use264 = False           # 实际是否用 H264（_stream_session 设置）
        self._enc_resize_needed = False  # 换屏后编码器需重建
        self.ch = None
        self.sct = mss.mss() if mss is not None else None
        self.mon_idx = min(1, len(self.sct.monitors) - 1) if self.sct else 0
        self.monitor = (self.sct.monitors[self.mon_idx] if self.sct
                        else {"width": 1920, "height": 1080, "left": 0, "top": 0})
        # v3.8: DXGI 采集探测（核显可用），失败回退 mss
        # v3.47: 优先自研 DxgiSelfCapture（拿到硬件脏矩形直驱 DC1）
        self.dxcam_cam = None
        self.dxgi_self = None
        self._dirty_rects = []
        self._dxgi_info = None
        self._last_bgr = None
        self._has_new_frame = True
        self.capture_mode = "mss"
        self._init_capture()
        # 物理分辨率 & 传输分辨率。1080p 档只在物理屏大于 1080p 时缩小。
        self.phys_w, self.phys_h = self.monitor["width"], self.monitor["height"]
        self.cap_w, self.cap_h = self._calc_capture_size()
        # 物理/传输比例，用于把控制端按传输画面点的坐标还原成物理坐标
        self.mouse_sx = self.phys_w / float(self.cap_w)
        self.mouse_sy = self.phys_h / float(self.cap_h)
        self.prev = np.zeros((self.cap_h, self.cap_w, 3), np.uint8)
        self.seq = 0
        self.force_full = True
        self.alive = True
        self._last_kf = 0
        self.quality = QUALITY_DEF
        self.fps = FPS_BUSY
        self._rtts = deque(maxlen=20)
        self._last_clip = ""
        self._init_file_transfer()
        self._bytes_up = self._bytes_dn = 0
        self._last_stat_t = time.time()
        # v3.16.3: 操作即时抓帧——收到鼠标/键盘事件时唤醒推流循环，
        # 跳过固定帧率的 sleep 立即采集，让"点击→画面反馈"更快。
        # 空闲时仍按 1/fps 正常节奏，不增加常态带宽。
        self._activity_evt = threading.Event()
        self._activity_until = 0.0    # 活动后高频抓帧窗口的截止时间
        # 状态机：idle → relay（TCP+HELLO 已通）→ paired（拿到 WELCOME）
        self._state = "idle"
        # v3: UDP 打洞 / H264 / 音频
        self.udp_sock = None
        self.udp_port = 0
        self.stun_ip, self.stun_port = None, 0
        self.use_p2p = False
        self.link_mode = "relay"
        self.enc = None
        self.audio = None
        if self.audio_on:
            self.audio = AudioIO(on_status=self.on_status)
        self._punch()

    def _punch(self):
        """预先开 UDP socket 准备打洞，发现公网端点并尝试 UPnP 映射"""
        self.stun_ip, self.stun_port = None, 0
        self.stun_eps = []
        # v3.41: 同时准备 IPv6 打洞 socket 与公网 IPv6 候选
        self.udp6_sock, self.udp6_port, self.v6_eps = None, 0, []
        try:
            s6 = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
            s6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            s6.bind(("::", 0))
            self.udp6_sock = s6
            self.udp6_port = s6.getsockname()[1]
            for ip in _local_v6_addrs():
                self.v6_eps.append({"ip": ip, "port": self.udp6_port, "src": "v6"})
        except Exception:
            self.udp6_sock, self.udp6_port, self.v6_eps = None, 0, []
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.bind(("0.0.0.0", 0))
            self.udp_sock = s
            self.udp_port = s.getsockname()[1]
            # v3.3：中继 STUN + 公共 STUN 兜底，收集多个公网候选
            self.stun_ip, self.stun_port, self.stun_eps = _discover_endpoints(
                s, self.server, self.port, self.code, self.on_status)
            _setup_upnp(self, self.on_status)
        except Exception:
            self.udp_sock, self.udp_port = None, 0
            self.stun_ip, self.stun_port = None, 0
            self.stun_eps = []

    def enable_audio(self, on):
        self.audio_on = bool(on)
        if on and self.audio is None:
            self.audio = AudioIO(on_status=self.on_status)

    def net_stats(self):
        """返回 (rtt_ms, up_kbps, dn_kbps)；被 GUI 定时轮询"""
        rtt = sum(self._rtts) / len(self._rtts) if self._rtts else 0
        now = time.time()
        dt = max(now - self._last_stat_t, 1)
        up, dn = self._bytes_up / dt / 1024, self._bytes_dn / dt / 1024
        self._bytes_up = self._bytes_dn = 0
        self._last_stat_t = now
        return rtt, up, dn

    def _try_p2p(self, wdata, role):
        """v3.14 智能 P2P：打洞成功后不立即切换，先经中继交换 T_ICE_OK
        双向确认。只有双方都确认成功，才同时切到 UDP —— 彻底杜绝
        "一端 P2P / 一端中继"的通道不对称。任一端失败都保持中继。"""
        self.use_p2p = False
        self.link_mode = "relay"
        self._p2p_candidate = None
        self._p2p_peer_ok = False
        if not P2P_ENABLED:
            debug("P2P disabled by config -> relay")
            return
        try:
            ep = json.loads(wdata.decode()) if wdata else {}
        except Exception:
            return
        try:
            tag = hashlib.md5(self.code.encode()).digest()
            # v3.42: 本端未拿到任何公网映射 → UDP 出站很可能被封，
            # 缩短打洞等待，尽快让 TCP 中继开始推流
            mapped = bool(getattr(self, "stun_ip", "") or
                          getattr(self, "upnp_ip", "") or
                          getattr(self, "v6_eps", None))
            sock, peer, path = _punch_best(
                self.code, ep, self.udp_sock,
                getattr(self, "udp6_sock", None), self.on_status,
                quick=not mapped)
            if sock is None:
                self.on_status(
                    "UDP 出站受限，已启用 TCP 中继（画面正常，仅无 P2P 直连）"
                    if not mapped else _punch_fail_hint(self))
                return
            # 打洞成功：暂存候选通道，暂不切换
            uch = UdpChan(sock, peer, Crypto(self.code), punch_tag=tag)
            uch.on_send = lambda n: setattr(self, "_bytes_up", self._bytes_up + n)
            self._p2p_candidate = uch
            self._p2p_peer_addr = peer
            debug(f"P2P candidate ready {peer} ({path}); confirm via relay")
            # 经中继主动双向确认（辅助线程此时尚未启动，必须在这里收）
            # 必须校验路径标签，防止一端 IPv6、一端 IPv4 造成通道不对称
            if p2p_confirm(self.ch, tag=path):
                self._p2p_peer_ok = True
                self._commit_p2p()
            else:
                debug("P2P confirm failed/timeout -> keep relay")
                self._p2p_candidate = None
                # 候选 UDP socket 关闭，避免泄漏
                try:
                    uch.close()
                except Exception:
                    pass
        except Exception as e:
            self.on_status(f"P2P 不可用，走中继（{str(e)[:40]}）")
            self._p2p_candidate = None

    def _commit_p2p(self):
        """双方都确认成功后，原子切换到 UDP 直连通道。"""
        uch = getattr(self, "_p2p_candidate", None)
        if uch is None or self.link_mode == "p2p":
            return
        old_ch = self.ch
        # 【关键】不关闭老中继通道——关闭会让 relay 立刻踢掉对端，
        # 导致对端还没收到确认就被迫断线，又变通道不对称。保留它，
        # 会话结束统一清理。老 _loop_control 读老 ch 超时空转，无害。
        self._relay_ch = old_ch
        self.ch = uch
        self.use_p2p = True
        self.link_mode = "p2p"
        self._p2p_candidate = None
        _pip = str(self._p2p_peer_addr[0])
        _pip = f"[{_pip}]" if ":" in _pip else _pip
        self.on_status(f"P2P 直连建立 → {_pip}:{self._p2p_peer_addr[1]}")
        debug("P2P committed (both sides confirmed)")
        # Host 的控制循环绑定了老 ch，需为新 UDP 通道起一个读循环
        threading.Thread(target=self._loop_control, daemon=True).start()

    def _init_capture(self):
        """v3.47: 优先自研 DXGI 采集（拿硬件脏矩形）；失败回退 dxcam→mss。
        必须实际抓一帧验证，create 成功不代表能 grab。"""
        if sys.platform != "win32":
            return
        try:
            cap = DxgiSelfCapture(max(0, self.mon_idx - 1))
            bgr = rects = info = None
            for _ in range(6):
                bgr, rects, info = cap.grab(1000)
                if bgr is not None and bgr.size:
                    break
            if bgr is not None and bgr.size:
                self.dxgi_self = cap
                self._dirty_rects = rects
                self._dxgi_info = info
                self.capture_mode = "dxgi"
                return
            cap.close()
        except Exception:
            pass
        if dxcam is None:
            return
        try:
            out_idx = max(0, self.mon_idx - 1)
            cam = dxcam.create(output_idx=out_idx)
            if cam is None:
                return
            test = cam.grab()
            if test is None or test.size == 0:
                cam.stop()
                return
            # 验证可用 → 采用 DXGI
            self.dxcam_cam = cam
            self.capture_mode = "dxgi"
        except Exception:
            if hasattr(self, "dxcam_cam") and self.dxcam_cam:
                try:
                    self.dxcam_cam.stop()
                except Exception:
                    pass
            self.dxcam_cam = None
            self.capture_mode = "mss"

    def _calc_capture_size(self):
        """按分辨率档位算出实际抓屏/传输尺寸。"""
        w, h = self.phys_w, self.phys_h
        # v3.46: 4K/2K/1080P/720P 均为上限约束（屏幕本身更小则不放大）
        cap = CAP_BY_RES.get(self.res_mode)
        if cap and (w > cap[0] or h > cap[1]):
            # 等比缩到上限内（保持宽高比，避免画面变形）
            scale = min(cap[0] / float(w), cap[1] / float(h))
            w, h = int(w * scale), int(h * scale)
            # 对齐到偶数（H264 yuv420p 要求宽高为偶数；444 不强制但保险）
            w, h = w - (w % 2), h - (h % 2)
        return w, h

    def _capture(self):
        """抓一帧并缩放到传输尺寸。优先自研 DXGI（含硬件脏矩形），
        再退 dxcam，最后 mss；统一输出 BGR 供后续编码/差异检测使用。"""
        self._has_new_frame = True
        img = None
        if self.dxgi_self is not None:
            try:
                bgr, rects, info = self.dxgi_self.grab(0)
                if bgr is not None and bgr.size:
                    img = bgr
                    self._dirty_rects = rects
                    self._dxgi_info = info
                    self._last_bgr = bgr
                else:
                    # 无新帧：DC1 靠 _has_new_frame 完全跳过编码（零 CPU）
                    self._dirty_rects = []
                    self._has_new_frame = False
                    img = getattr(self, "_last_bgr", None)
            except Exception:
                self.dxgi_self = None
                self._dirty_rects = []
                self.capture_mode = "mss"
        if img is None and self.dxcam_cam is not None:
            try:
                rgb = self.dxcam_cam.grab()
                if rgb is not None and rgb.size:
                    # dxcam 输出 RGB → 用 cvtColor 转 BGR。
                    # 【关键】不能用 rgb[:, :, ::-1]：那是负 stride 视图，
                    # 尺寸不变时(如 1920x1080→1920x1080)不经过 resize，
                    # 负 stride 传进 cv2.absdiff/imencode 会黑屏/乱码/时好时坏。
                    img = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
            except Exception:
                img = None
        if img is None:
            # 回退 mss：BGRA 丢 alpha 保留 BGR，同样要保证连续内存
            if self.sct is None:
                return np.zeros((self.cap_h, self.cap_w, 3), np.uint8)
            img = np.ascontiguousarray(
                np.asarray(self.sct.grab(self.monitor))[:, :, :3])
        if (img.shape[1], img.shape[0]) != (self.cap_w, self.cap_h):
            img = cv2.resize(img, (self.cap_w, self.cap_h),
                             interpolation=cv2.INTER_AREA)
        # 兜底：任何来源都保证 C 连续，杜绝负 stride 进入编码链路
        if not img.flags["C_CONTIGUOUS"]:
            img = np.ascontiguousarray(img)
        return img

    def _grab(self, full=False):
        # mss 抓屏输出 BGRA(B=ch0,G=ch1,R=ch2,A=ch3)。
        # 直接丢 alpha 保留 BGR 顺序 —— cv2.imencode/imdecode 都用 BGR，
        # 不要再 [[2,1,0]] 切片成 RGB，否则 R/B 通道会反转、红蓝对调。
        img = self._capture()
        if full:
            mask = np.full(img.shape[:2], 255, np.uint8)
        else:
            diff = cv2.absdiff(img, self.prev)
            gray = cv2.cvtColor(diff, cv2.COLOR_BGR2GRAY)
            mask = cv2.threshold(gray, 8, 255, cv2.THRESH_BINARY)[1]
            mask = cv2.dilate(mask, np.ones((5, 5), np.uint8))
        self.prev = img
        n, lab, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
        dirty = []
        for i in range(1, n):
            x, y, w, h, _ = stats[i]
            dirty.append((x // TILE * TILE, y // TILE * TILE,
                          (x + w + TILE - 1) // TILE * TILE,
                          (y + h + TILE - 1) // TILE * TILE))
        tiles = {}
        for x0, y0, x1, y1 in dirty:
            for ty in range(y0, min(y1, img.shape[0]), TILE):
                for tx in range(x0, min(x1, img.shape[1]), TILE):
                    tiles[(tx, ty)] = img[ty:ty + TILE, tx:tx + TILE]
        return tiles

    def _adapt_encoder(self, enc):
        """v3.14: 整帧编码(H264/H265/AV1)的动态码率。按 RTT 调整编码器
        画质/码率：网络好用高画质，差则降码率保流畅。每 2 秒评估一次，
        避免频繁重建编码器。
        v3.39: 参考 TailRemote 的 RTT 分层策略——用中位数抗瞬时尖峰
        （均值会被单个尖峰拉高导致误降画质），分层阈值收紧（≥80ms 即
        按高延迟处理），并加迟滞：每次评估最多降一档，避免网络抖动时
        画质来回震荡。"""
        if enc is None or not self._rtts:
            return
        now = time.time()
        if now - getattr(self, "_last_enc_adapt", 0) < 2.0:
            return
        self._last_enc_adapt = now
        srt = sorted(self._rtts)
        avg = srt[len(srt) // 2]        # 中位数：抗尖峰
        # 画质档位：RTT 越高码率越低（QUALITY_CRF: 95→16, 90→18, 78→21）
        if avg < 40:
            target = 95
        elif avg < 80:
            target = 90
        elif avg < 150:
            target = 85
        elif avg < 220:
            target = 78
        else:
            # v3.46: 弱网下限由 72 抬到 78（CRF21）——文字清晰度比
            # 省那点带宽重要，72 档桌面文字明显发糊。
            target = 78
        cur = getattr(enc, "quality", None)
        if cur is not None and target < cur:
            # 迟滞：降级每次最多一档（档位序 95>90>85>78），升级即时
            order = [95, 90, 85, 78]
            for i in range(len(order) - 1):
                if order[i] == cur:
                    floor = order[i + 1]      # 下一档（更低画质）
                    if target < floor:
                        target = floor
                    break
        if target != getattr(enc, "quality", None):
            if enc.set_quality(target):
                debug(f"enc quality adapt rtt={avg:.0f}ms -> {target}")

    def _weak_net_level(self):
        """v3.52: 弱网分级（控制/音频优先策略的输入）。
        0=正常，1=弱（降画面帧率+关键帧冗余），2=很差（画面再降一档+双冗余）。
        判据：P2P 重传丢包率 + RTT 中位数，均取平滑/中位数抗尖峰。"""
        ch = getattr(self, "ch", None)
        loss = ch.loss_ratio() if hasattr(ch, "loss_ratio") else 0.0
        rtt = 0.0
        if self._rtts:
            s = sorted(self._rtts)
            rtt = s[len(s) // 2]
        if loss >= 0.12 or rtt >= 260:
            return 2
        if loss >= 0.04 or rtt >= 140:
            return 1
        return 0

    def _fec_resend_keyframe(self, mtype, data, delay=0.12):
        """v3.52: 关键帧时间分集冗余（FEC-lite）——约 120ms 后重发一次，
        躲过单次短时丢包突发，避免 ARQ 重传等满 0.35s×N 才恢复画面。"""
        ch = getattr(self, "ch", None)
        if ch is None or not ch.alive:
            return

        def go():
            time.sleep(delay)
            cur = getattr(self, "ch", None)
            if cur is ch and ch.alive:
                try:
                    ch.send(mtype, data)
                except Exception:
                    pass
        threading.Thread(target=go, daemon=True).start()

    def _adapt(self):
        """JPEG 回退路径的画质自适应。v3.4 抬高下限：网络差时优先保清晰，
        只降帧率不狠降质量（文字糊比掉帧更影响观感）。"""
        if not self._rtts:
            return
        avg = sum(self._rtts) / len(self._rtts)
        top = self.fps_mode            # 档位决定帧率上限（30/60/120）
        if avg < 30:
            self.quality, self.fps = 95, top
        elif avg < 80:
            self.quality, self.fps = 92, max(30, int(top * 0.8))
        elif avg < 150:
            self.quality, self.fps = 88, max(20, int(top * 0.6))
        else:
            self.quality, self.fps = 82, max(15, int(top * 0.4))

    @staticmethod
    def _send_input_events(events):
        """底层：用 SendInput 原子发送一组鼠标事件。
        events: [(flags, dx, dy), ...]，绝对移动时 dx/dy 是 0..65535 归一化坐标。"""
        if sys.platform != "win32":
            raise RuntimeError("win32 only")
        from ctypes import wintypes
        u32 = ctypes.windll.user32
        INPUT_MOUSE = 0

        class MOUSEINPUT(ctypes.Structure):
            _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                        ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

        class INPUT(ctypes.Structure):
            class _U(ctypes.Union):
                _fields_ = [("mi", MOUSEINPUT)]
            _anonymous_ = ("u",)
            _fields_ = [("type", wintypes.DWORD), ("u", _U)]

        arr = (INPUT * len(events))()
        for i, (f, dx, dy) in enumerate(events):
            arr[i].type = INPUT_MOUSE
            arr[i].mi = MOUSEINPUT(dx, dy, 0, f, 0, 0)
        u32.SendInput(len(events), arr, ctypes.sizeof(INPUT))

    @staticmethod
    def _mouse_flags(btn, down):
        """btn: 0=左 1=中 2=右；返回单次 down/up 的 SendInput 标志。"""
        if btn == 0:
            return 0x0002 if down else 0x0004   # LEFTDOWN / LEFTUP
        if btn == 2:
            return 0x0008 if down else 0x0010   # RIGHTDOWN / RIGHTUP
        return 0x0020 if down else 0x0040       # MIDDLEDOWN / MIDDLEUP

    @staticmethod
    def _abs_xy(x, y):
        u32 = ctypes.windll.user32
        sw = u32.GetSystemMetrics(0)
        sh = u32.GetSystemMetrics(1)
        # 多显示器用虚拟桌面范围，避免副屏坐标被夹到主屏
        x_off = u32.GetSystemMetrics(76)   # SM_XVIRTUALSCREEN
        y_off = u32.GetSystemMetrics(77)   # SM_YVIRTUALSCREEN
        vw = u32.GetSystemMetrics(78)      # SM_CXVIRTUALSCREEN
        vh = u32.GetSystemMetrics(79)      # SM_CYVIRTUALSCREEN
        if vw <= 0 or vh <= 0:
            vw, vh, x_off, y_off = sw, sh, 0, 0
        ax = int((x - x_off) * 65535 / max(1, vw - 1))
        ay = int((y - y_off) * 65535 / max(1, vh - 1))
        return max(0, min(65535, ax)), max(0, min(65535, ay))

    # MOUSEEVENTF_MOVE | ABSOLUTE | VIRTUALDESK：绝对坐标覆盖整个虚拟桌面，
    # 多显示器时副屏坐标才不会被夹到主屏。统一给所有绝对移动使用。
    _FLAGS_MOVE_ABS = 0x0001 | 0x8000 | 0x4000

    def _win32_move(self, x, y):
        """v3.17.8: 光标移动走 SendInput，与点击/双击用同一套 _abs_xy 换算。
        旧版走 pyautogui.moveTo，是另一套坐标逻辑，多屏/缩放时可能与点击错位。"""
        ax, ay = self._abs_xy(x, y)
        self._send_input_events([(self._FLAGS_MOVE_ABS, ax, ay)])

    def _win32_button(self, x, y, btn, down):
        """单次按下/抬起。
        v3.28: 【按下】用 SetCursorPos 同步移动光标，再单独发 down。
        原因：拖拽时高频轮询(250Hz)持续发带标记的 MOUSE_MOVE 走 fast 通道，
        会插在"SendInput move + down"之间，把光标移到拖动中的位置，导致
        Windows 框选锚点取到错误位置（用户实测：光标准、框选起点偏）。
        SetCursorPos 是同步调用、立即生效且不会被其它输入插队，锚点必为
        按下点。x,y 已是本端物理像素坐标，可直接用。抬起仍用打包方式。
        """
        flag = self._mouse_flags(btn, down)
        if down:
            try:
                ctypes.windll.user32.SetCursorPos(int(x), int(y))
            except Exception:
                # 兜底：SetCursorPos 失败时退回 SendInput move
                ax, ay = self._abs_xy(x, y)
                self._send_input_events([(self._FLAGS_MOVE_ABS, ax, ay)])
            self._send_input_events([(flag, 0, 0)])
        else:
            ax, ay = self._abs_xy(x, y)
            self._send_input_events([
                (self._FLAGS_MOVE_ABS, ax, ay),
                (flag, 0, 0),
            ])

    def _win32_click(self, x, y, btn):
        """原子单击：move + down + up 一次 SendInput 发完。
        用于主控端已经确认过的单击，保证 down/up 紧邻、不被 MOUSE_MOVE 拆开。"""
        ax, ay = self._abs_xy(x, y)
        d = self._mouse_flags(btn, True)
        u = self._mouse_flags(btn, False)
        self._send_input_events([
            (self._FLAGS_MOVE_ABS, ax, ay),
            (d, 0, 0), (u, 0, 0),
        ])

    def _win32_dblclick(self, x, y, btn):
        """发送真实双击：先 move+down+up，间隔一小段后再 down+up。
        两次按下之间要有真实时间间隔（Windows 靠时间戳判双击），
        且中间不插入 MOUSE_MOVE，否则双击会被拆散。"""
        if sys.platform != "win32":
            raise RuntimeError("win32 only")
        ax, ay = self._abs_xy(x, y)
        d = self._mouse_flags(btn, True)
        u = self._mouse_flags(btn, False)
        # 第一击：move + down + up
        self._send_input_events([(self._FLAGS_MOVE_ABS, ax, ay), (d, 0, 0), (u, 0, 0)])
        # 真实间隔（< 系统双击时间，通常 500ms），让系统识别为双击
        time.sleep(0.08)
        # 第二击：只 down + up，不再 move，坐标与第一次完全相同
        self._send_input_events([(d, 0, 0), (u, 0, 0)])

    def _handle(self, mtype, data):
        # v3.16.3: 输入事件唤醒推流——鼠标/键盘一进来就让采集循环
        # 跳过 sleep 立即抓帧，缩短"点击→看到画面变化"的反馈延迟。
        # 鼠标移动很频繁，只让 DOWN/UP/CLICK/DBLCLK/WHEEL 触发（MOUSE_MOVE
        # 持续唤醒会让帧率失控），键盘 down/up 都触发。
        if mtype in (T_KEY, T_HOTKEY):
            self._activity_evt.set()
            self._activity_until = time.time() + 0.6
        elif mtype == T_MOUSE:
            # T_MOUSE 数据 >HHB...：x(0-1) y(2-3) kind(4) btn(5)
            kind = data[4] if len(data) >= 5 else 0xFF
            if kind == MOUSE_MOVE:
                # v3.17.8: 鼠标移动也唤醒推流——但只做【短唤醒】：set event
                # 让帧间等待立即结束、抓一帧，【不】延长 0.6s 高频窗口。
                # 旧版完全不唤醒，导致"光标动了画面却不跟"的黏滞感。
                # 不能延长长窗口：持续移动会让 60fps 永不停止（帧率失控）。
                # 短唤醒下帧率跟随鼠标事件频率（主控节流≈60Hz），停手即
                # 恢复常态 fps，既跟手又不空转。
                # v3.23: 拖拽中（第4字节标记=1）例外——图标/窗口拖影面积小，
                # 画面运动检测触发不了，必须靠标记持续高频，否则拖影"慢慢爬"。
                dragging = (len(data) > 5 and data[5] == 1)
                if dragging:
                    self._activity_until = time.time() + 0.25
                self._activity_evt.set()
            else:
                self._activity_evt.set()
                # 之后 0.6s 用高频抓帧，覆盖"点任务栏→程序窗口弹出"的过程
                self._activity_until = time.time() + 0.6
        if mtype == T_KF_REQ or mtype == T_WELCOME:
            self.force_full = True
            # v3.48: 新会话先松开可能残留的 Shift/Ctrl/Alt，防止上一次
            # 断连时卡住的修饰键导致首个字母大小写/快捷键异常
            if mtype == T_WELCOME:
                for _k in ("shift", "ctrl", "alt"):
                    try:
                        pyautogui.keyUp(_k)
                    except Exception:
                        pass
        elif mtype == T_MONITOR:
            idx = data[0]
            if 0 < idx < len(self.sct.monitors):
                self.mon_idx = idx
                self.monitor = self.sct.monitors[idx]
                # v3.47: 换屏后重建自研 DXGI 采集器到新 output
                if self.dxgi_self is not None:
                    try:
                        old_cap = self.dxgi_self
                        self.dxgi_self = DxgiSelfCapture(idx - 1)
                        old_cap.close()
                    except Exception:
                        self.dxgi_self = None
                        self.capture_mode = "mss"
                # v3.8: 换屏后重建 dxcam 采集器到新 output
                if self.dxcam_cam is not None and dxcam is not None:
                    try:
                        self.dxcam_cam.stop()
                        new_cam = dxcam.create(output_idx=max(0, idx - 1))
                        if new_cam and new_cam.grab() is not None:
                            self.dxcam_cam = new_cam
                        else:
                            if new_cam:
                                new_cam.stop()
                            self.dxcam_cam = None
                            self.capture_mode = "mss"
                    except Exception:
                        self.dxcam_cam = None
                        self.capture_mode = "mss"
                # v3.7: 换屏后重算物理/传输尺寸与缩放比
                self.phys_w, self.phys_h = (self.monitor["width"],
                                            self.monitor["height"])
                self.cap_w, self.cap_h = self._calc_capture_size()
                self.mouse_sx = self.phys_w / float(self.cap_w)
                self.mouse_sy = self.phys_h / float(self.cap_h)
                self.prev = np.zeros((self.cap_h, self.cap_w, 3), np.uint8)
                self.force_full = True
                self._enc_resize_needed = True    # 推流循环重建 H264 编码器
                self.on_status(f"切到显示器 {idx} · {self.cap_w}x{self.cap_h}")
                # 通知控制端新的尺寸/缩放比
                try:
                    self.ch.send(T_CODEC, json.dumps({
                        "codec": (getattr(self, "video_codec", "h264") if self._use264 else "jpeg"),
                        "w": self.cap_w, "h": self.cap_h,
                        "sx": round(self.mouse_sx, 6),
                        "sy": round(self.mouse_sy, 6),
                        "fps": self.fps_mode}).encode())
                except Exception:
                    pass
        elif mtype == T_MOUSE:
            x, y, kind = struct.unpack(">HHB", data[:5])
            btn = data[5] if len(data) > 5 else 0
            try:
                if kind == MOUSE_MOVE:
                    self._win32_move(x, y)   # v3.17.8: 与点击统一坐标换算
                elif kind == MOUSE_DOWN:
                    self._win32_button(x, y, btn, down=True)
                elif kind == MOUSE_UP:
                    self._win32_button(x, y, btn, down=False)
                elif kind == MOUSE_CLICK:
                    # 原子单击：move + down + up 一次 SendInput 发完，
                    # 不会被随后的 MOUSE_MOVE 拆开
                    self._win32_click(x, y, btn)
                elif kind == MOUSE_DBLCLICK:
                    # 用 SendInput 原子性地发两次按下+抬起 —— 系统 100% 判定为双击
                    # 关键是 down+up+down+up 中间没有 MOVE 事件插入，
                    # 坐标完全相同、间隔为 0，Windows 必定识别为双击
                    self.on_status(f"双击 @{x},{y} btn{btn}")
                    try:
                        self._win32_dblclick(x, y, btn)
                    except Exception as e:
                        self.on_status(f"双击 SendInput 失败 {e}，用 pyautogui")
                        pyautogui.moveTo(x, y)
                        pyautogui.doubleClick(
                            button=("left", "middle", "right")[btn])
                # DEBUG: 取消注释看所有鼠标事件
                # self.on_status(f"鼠标 k{kind} @{x},{y}")
                elif kind == MOUSE_WHEEL:
                    delta = struct.unpack(">b", data[6:7])[0] if len(data) > 6 else 0
                    # v3.17.8: 先用统一坐标定位，再在当前光标处滚动，
                    # 避免 pyautogui.scroll(x=,y=) 用另一套坐标换算
                    self._win32_move(x, y)
                    pyautogui.scroll(delta)
                else:
                    # 未知 kind —— 例如旧版 host 收到新版 viewer 的 DBLCLICK
                    # 必须打日志，否则用户根本不知道事件被丢弃了
                    self.on_status(f"未知鼠标 kind={kind} @{x},{y} (host 版本可能过旧)")
            except Exception:
                pass
        elif mtype == T_KEY:
            down, ln = struct.unpack(">BB", data[:2])
            key = data[2:2 + ln].decode()
            try:
                (pyautogui.keyDown if down else pyautogui.keyUp)(key)
            except Exception:
                pass
        elif mtype == T_CAPS:
            self._sync_lock_state(data)
        elif mtype == T_HOTKEY:
            o = json.loads(data.decode())
            try:
                for k in o.get("mod", []):
                    pyautogui.keyDown(k)
                pyautogui.press(o["key"])
                for k in reversed(o.get("mod", [])):
                    pyautogui.keyUp(k)
            except Exception:
                pass
        elif mtype == T_CLIP:
            try:
                pyperclip_copy(data.decode())
            except Exception:
                pass
        elif mtype == T_AUDIO:
            if self.audio and self.audio_on:
                self.audio.play(data)
        elif mtype == T_FILE:
            self._file_chunk(data)
        elif mtype == T_PULL_QUERY:
            # v3.18.3: 远程拖出已禁用——不查文件、不回带文件的 reply
            if not PULL_ENABLED:
                try:
                    self.ch.send_json(T_PULL_REPLY, {"files": []})
                except Exception:
                    pass
                return
            # v3.6: 控制端在远程画面的文件上按下鼠标，问这里有什么文件
            try:
                x, y = struct.unpack(">HH", data[:4])
                files = selected_files_at(x, y)
                self.ch.send_json(T_PULL_REPLY,
                                  {"x": x, "y": y, "files": files})
                if files:
                    self.on_status(f"远程拖出：命中 {len(files)} 个文件")
            except Exception:
                try:
                    self.ch.send_json(T_PULL_REPLY, {"files": []})
                except Exception:
                    pass
        elif mtype == T_PULL_FILE:
            # v3.18.3: 远程拖出已禁用——不再因拖出手势发文件。
            # 点击 📎 发文件走的是 T_FILE 路径，与此无关，不受影响。
            if not PULL_ENABLED:
                return
            # v3.6: 控制端把文件拖到本地文件夹后松手，请求把文件发过来。
            # 带 dx/dy 落点，控制端收到后按 explorer_path_at 定位目标目录。
            try:
                o = json.loads(data.decode())
                paths = [p for p in o.get("paths", []) if os.path.isfile(p)]
                dx, dy = int(o.get("dx", 0)), int(o.get("dy", 0))
                if paths:
                    self.on_status(f"远程拖出：发送 {len(paths)} 个文件…")
                    threading.Thread(
                        target=self.send_files,
                        args=(paths,), kwargs={"drop_pt": (dx, dy)},
                        daemon=True).start()
            except Exception as e:
                self.on_status(f"远程拖出失败：{e}")
        elif mtype == T_PRIVACY:
            # v3.52: 隐私屏开关（本地遮屏+锁键鼠，抓屏不受影响）
            on = bool(data) and data[0] != 0
            if on:
                self.privacy_shield.enable()
            else:
                self.privacy_shield.disable()
        elif mtype == T_EXEC_REQ:
            # v3.52: CLI/AI Agent 远程执行命令（需 cfg allow_exec=1 显式开启）
            if not self.allow_exec:
                self.ch.send_json(T_EXEC_REPLY,
                                  {"rc": 126, "out": "", "err": "allow_exec disabled"})
                return
            try:
                cmd = data.decode("utf-8", "replace")
                p = subprocess.run(cmd, shell=True, capture_output=True,
                                   timeout=20, **_sub_nw())
                self.ch.send_json(T_EXEC_REPLY, {
                    "rc": p.returncode,
                    "out": p.stdout.decode("utf-8", "replace")[-32768:],
                    "err": p.stderr.decode("utf-8", "replace")[-8192:]})
            except subprocess.TimeoutExpired:
                self.ch.send_json(T_EXEC_REPLY,
                                  {"rc": 124, "out": "", "err": "timeout 20s"})
            except Exception as e:
                self.ch.send_json(T_EXEC_REPLY,
                                  {"rc": 1, "out": "", "err": str(e)[:200]})
        elif mtype == T_SHOT_REQ:
            # v3.52: CLI 单次截屏（不影响主推流循环）
            try:
                bgr = self._capture()
                if bgr is None:
                    raise RuntimeError("capture failed")
                ok, buf = cv2.imencode(".png", bgr)
                if not ok:
                    raise RuntimeError("png encode failed")
                self.ch.send(T_SHOT_REPLY, buf.tobytes())
            except Exception as e:
                self.ch.send_json(T_EXEC_REPLY,
                                  {"rc": 1, "out": "", "err": f"shot: {e}"})

    def _fallback_to_relay(self, reason):
        """v3.52: P2P 死路径快速切回已保活的中继 TCP 通道（~2s 内完成）。"""
        old = self.ch
        relay = getattr(self, "_relay_ch", None)
        if not self.use_p2p or relay is None or not relay.alive:
            return False
        self.ch = relay
        self.use_p2p = False
        self.link_mode = "relay"
        try:
            if old is not None and old is not relay:
                old.close()
        except Exception:
            pass
        self._last_rx = time.time()
        threading.Thread(target=self._loop_control, daemon=True).start()
        self.on_status(f"路径故障（{reason}）：已快速切回中继（P2P 直连保留候选）")
        debug(f"HOST path fallback -> relay ({reason})")
        return True

    def _reply_dir_list(self, path_text):
        """v3.18.4: 应答对端的目录浏览请求（两端共用逻辑）。"""
        ch = getattr(self, "ch", None)
        if not ch or not ch.alive:
            return
        out = list_dirs_for_peer(path_text)
        try:
            self.on_status(f"目录浏览：{out['path']}（{len(out['dirs'])} 个子目录）")
        except Exception:
            pass
        try:
            ch.send_json(T_DIR_REPLY, out)
        except Exception:
            pass

    def _loop_control(self):
        ch = self.ch                       # 绑定本次会话通道，避免重连后误操作新通道
        while self.alive and ch and ch.alive:
            try:
                mtype, data = ch.recv(timeout=1.0)
                self._bytes_dn += len(data)           # 下行带宽统计
                self._last_rx = time.time()           # 收到对端数据 = 链路存活
            except socket.timeout:
                continue                               # 1s 空转检查 alive
            except Exception:
                break
            if mtype == T_ICE_OK:
                # v3.14: 对端确认它打洞成功；若本端也有候选则双方同时切换
                debug("HOST got T_ICE_OK from peer")
                self._p2p_peer_ok = True
                if getattr(self, "_p2p_candidate", None) is not None:
                    self._commit_p2p()
            elif mtype == T_PING:
                ch.send(T_PONG, data)
            elif mtype == T_PONG:
                sent = struct.unpack(">d", data)[0]
                self._rtts.append((time.time() - sent) * 1000)
            elif mtype == T_QUALITY_REQ:
                # v3.15: 主控端请求调整画质——本地即时应用
                try:
                    import json as _json
                    q = _json.loads(data.decode())
                    self.apply_quality(q.get("fps"), q.get("res"))
                    vc = q.get("vcodec")
                    if vc == "auto":
                        # v3.18.8: 主控端选 auto → 被控端现场探测最优编码
                        threading.Thread(target=self.set_video_codec_auto,
                                         daemon=True).start()
                    elif vc and vc != getattr(self, "video_codec", "h264"):
                        self.set_video_codec(vc)
                    # v3.17.6: 具体编码器偏好实时同步（DC1 自研引擎不走 H264 编码链）
                    enc = q.get("enc")
                    if enc is not None and vc != "desk":
                        self.set_encoder_prefer(enc)
                    self.on_status("画质已按主控端请求更新")
                except Exception as e:
                    debug(f"quality req error: {e}")
            elif mtype == T_UNLOCK_REQ:
                # v3.39: 主控端请求远程解锁（锁屏/UAC 安全桌面点击）
                try:
                    import json as _json
                    cmd = _json.loads(data.decode())
                    ok, msg = self._unlock_helper_send(cmd)
                    self.on_status(
                        ("远程解锁成功（UAC/锁屏上已点击）" if ok
                         else f"远程解锁失败：{msg}"))
                    debug(f"unlock req -> {msg}")
                except Exception as e:
                    debug(f"unlock req error: {e}")
            elif mtype == T_DIR_REQ:
                # v3.18.4: 对端要选"保存位置"→ 回本端目录列表（双向）
                try:
                    path_text = data.decode("utf-8", "ignore").strip()
                except Exception:
                    path_text = ""
                self._reply_dir_list(path_text)
            elif mtype == T_DIR_REPLY:
                # v3.18.5: 被控端发文件时也要看主控端目录 → 存队列给对话框
                try:
                    o = json.loads(data.decode())
                    q = getattr(self, "_dir_reply_q", None)
                    if q is not None:
                        q.put(o)
                except Exception:
                    pass
            elif mtype == T_PATH_FALLBACK:
                # v3.52: P2P 路径健康探测判定死路径 → 对端一起退回中继，
                # 避免一端 UDP 一端 TCP 的通道不对称
                self._fallback_to_relay("对端通知路径故障")
            else:
                self._handle(mtype, data)
        # 控制循环挂了说明链路断了，把【自己的】chan 置死让主循环退出；
        # 不能碰 self.ch——它可能已被重连后的新会话替换。
        if ch:
            ch.alive = False

    def _sync_privacy_cfg(self):
        """v3.52: 监听 cfg 中 privacy 字段，支持 CLI `privacy --on/--off`
        与 GUI 实时控制正在运行的被控端隐私屏。"""
        try:
            p = cfg_path()
            mt = os.path.getmtime(p)
            if mt == getattr(self, "_privacy_cfg_mt", None):
                return
            self._privacy_cfg_mt = mt
            want = bool(int(_cfg_read().get("privacy", 0)))
            if want and not self.privacy_shield.on:
                self.privacy_shield.enable()
            elif not want and self.privacy_shield.on:
                self.privacy_shield.disable()
        except Exception:
            pass

    def _loop_heartbeat(self):
        ch = self.ch                       # 绑定本次会话通道
        while self.alive and ch and ch.alive:
            time.sleep(PING_SEC)
            self._sync_privacy_cfg()
            # P2P(UDP) 无连接概念：控制端直接关窗/断网时，UdpChan 收不到 EOF，
            # 也不会因 sendto 失败而察觉（UDP 无 peers）。若长时间收不到对端
            # 任何数据（含 PONG），判定链路已断，主动关通道让 run() 重新拨号，
            # 否则被控端永远卡在旧会话，控制端重连时配对不上——必须重启才能连。
            if time.time() - self._last_rx > STALE_TIMEOUT:
                self.on_status("心跳超时：控制端已断开，等待重新配对…")
                if ch:
                    ch.close()
                break
            try:
                ch.send(T_PING, struct.pack(">d", time.time()))
            except Exception:
                break

    def _loop_clip(self):
        ch = self.ch                       # 绑定本次会话通道
        while self.alive and ch and ch.alive:
            time.sleep(0.6)
            try:
                s = pyperclip_paste()
                if s and s != self._last_clip:
                    self._last_clip = s
                    ch.send(T_CLIP, s.encode())
            except Exception:
                pass

    def _ensure_udp(self):
        """重连前确保 UDP 打洞 socket 可用：P2P 会话关闭时 UdpChan.close
        会一并关闭 socket，直接复用已关闭的 socket 打洞必然失败。"""
        s = getattr(self, "udp_sock", None)
        if s is None or s.fileno() < 0:
            self._punch()

    def _watch_relay(self, plain, sess_ch):
        """P2P 建立后没有线程读 relay TCP 连接，感知不到对端掉线。
        这里盯着它：一旦 relay 因对端离开而关闭该连接，立即结束当前会话，
        让 run() 重新拨号等待配对——否则被控端永远卡在旧 P2P 会话，
        控制端重连时配对不上，必须重启才能连。绑定到 sess_ch 防止误关新会话。"""
        try:
            while self.alive and self.ch is sess_ch and sess_ch.alive:
                try:
                    plain.recv(timeout=1.0)
                except socket.timeout:
                    continue
                except Exception:
                    break
        finally:
            if self.alive and self.ch is sess_ch and sess_ch.alive:
                self.on_status("控制端已断开，等待重新配对…")
                try:
                    sess_ch.close()
                except Exception:
                    pass

    def run(self):
        backoff = RECONNECT_GAP
        while self.alive:
            plain = None
            try:
                # 重连前重建 UDP 打洞 socket（上次 P2P 断开时已被关闭）
                self._ensure_udp()
                self._state = "dialing"
                # v3.52: 按中继池顺序逐个拨号；首个失败即快速切下一个，
                # 不再在单个死中继上 try=3 反复空等
                conn = None
                eps = list(self.relay_pool.endpoints)
                for ep in eps:
                    try:
                        self.on_status(f"连接 {ep[0]}:{ep[1]} …")
                        conn = dial(ep[0], ep[1], tries=1)
                        self.server, self.port = ep
                        self.relay_pool.active = ep
                        break
                    except OSError:
                        self.relay_pool.mark_dead(ep)
                if conn is None:
                    raise ConnectionError("全部中继不可达")
                plain = Chan(conn)
                hello = {"role": "host", "code": self.code,
                         "udp_port": self.udp_port}
                hello = _hello_p2p_fields(self, hello)   # v3.3: 携带全部候选端点
                plain.send(T_HELLO, json.dumps(hello).encode())
                # TCP+HELLO 已通——先告诉用户"中继连上了，等配对"
                self._state = "relay"
                self.on_status(f"已连接中继 {self.server}:{self.port}，等待主控配对…")
                # 等中继发 WELCOME，超时就当配对码没对上/对端不在
                conn.settimeout(HELLO_TIMEOUT)
                mtype, wdata = plain.recv()
                if mtype != T_WELCOME:
                    if len(eps) > 1:
                        self.relay_pool.next_after((self.server, self.port))
                    raise ConnectionError("配对失败：等不到对端 WELCOME")
                conn.settimeout(None)
                # v3.52: 优先级发送队列——控制/音频优先于画面
                self.ch = Chan(conn, Crypto(self.code), priority=True)
                self.ch.on_send = lambda n: setattr(self, "_bytes_up",
                                                     self._bytes_up + n)
                self._state = "paired"
                self._last_rx = time.time()   # 心跳基线：新会话开始计时
                self.use_p2p = False           # 清除上一轮残留状态
                # P2P 打洞：成功后用 UDP 直连替换中继 TCP 通道
                self._try_p2p(wdata, "host")
                if self.use_p2p:
                    # P2P 下 relay TCP 无读者，起监视线程快速感知掉线
                    threading.Thread(target=self._watch_relay,
                                     args=(plain, self.ch), daemon=True).start()
                self.on_status(f"已连接，配对码 {self.code}，推流中…")
                backoff = RECONNECT_GAP
                self._stream_session()
                # _stream_session 正常退出说明链路断了
                self.ch = None
                self._state = "idle"
                self.on_status("已断开，等待对方重连…")
            except Exception as e:
                self._state = "idle"
                self.on_status(f"断开：{e}，{backoff:.0f}s 后重连")
                if self.ch:
                    self.ch.close()
                    self.ch = None
                time.sleep(backoff)
                backoff = min(backoff * 1.6, 15)
            finally:
                # 关闭上一轮的 relay TCP 连接（中继模式下与 self.ch 是同一 conn，close 幂等）
                if plain:
                    try:
                        plain.close()
                    except Exception:
                        pass

    def _frame_bgr(self):
        """抓完整一帧 BGR（H264 模式用），按分辨率档位缩放"""
        return self._capture()

    def _motion_score(self, bgr):
        """v3.18.6: 轻量画面变化检测——缩到 160x90 灰度算帧差均值。
        用于自动识别"开窗/网页渲染/窗口动画/滚动"这类持续画面变化，
        即使没有输入事件也能临时提高帧率，消除'画面慢慢刷'的黏滞感。
        开销 <1ms（160x90 灰度 absdiff），远小于一次 H264 编码。"""
        try:
            small = cv2.resize(bgr, (160, 90), interpolation=cv2.INTER_AREA)
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            prev = getattr(self, "_motion_prev", None)
            self._motion_prev = gray
            if prev is None or prev.shape != gray.shape:
                return 0.0
            return float(cv2.mean(cv2.absdiff(gray, prev))[0])
        except Exception:
            return 0.0

    def _prevent_sleep(self):
        """v3.39: 会话期间阻止 Windows 休眠/熄屏（ES_CONTINUOUS|SYSTEM_REQUIRED|
        |DISPLAY_REQUIRED）。仅 win32；失败静默（不影响推流）。"""
        if sys.platform != "win32":
            return
        try:
            import ctypes
            # ES_CONTINUOUS=0x80000000, ES_SYSTEM_REQUIRED=1, ES_DISPLAY_REQUIRED=2
            ctypes.windll.kernel32.SetThreadExecutionState(
                0x80000000 | 0x00000001 | 0x00000002)
            self._sleep_state_on = True
        except Exception:
            pass

    def _allow_sleep(self):
        """v3.39: 恢复系统默认电源策略。"""
        if not getattr(self, "_sleep_state_on", False):
            return
        self._sleep_state_on = False
        if sys.platform != "win32":
            return
        try:
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
        except Exception:
            pass

    def _unlock_helper_send(self, cmd, timeout=3.0):
        """v3.39: 向本机解锁助手（管理员进程）发指令，返回 (ok, msg)。
        助手未运行/无权限时快速失败，由 UI 给出引导。"""
        return _pipe_unlock_send(self.code, cmd, timeout)

    def _stream_session(self):
        """一次连接的完整生命周期：起线程 -> 推流 -> 断线清理"""
        debug(f"HOST stream start link={'p2p' if self.use_p2p else 'relay'}")
        # v3.39: 会话期间阻止系统休眠/熄屏——远程控制时被控机睡着或锁屏
        # 黑屏就失去控制了（参考 TailRemote 的会话防休眠）。断开时恢复。
        self._prevent_sleep()
        self._session_start_t = time.time()   # v3.40: 会话起始时间（关键帧加速用）
        # v3.35: 连接成功后自动开2秒高频抓帧窗口——旧版连上后处于常态fps，
        # 首帧关键帧大、解码慢，用户要"点几下"触发activity才快速出画面。
        # 这里等效于自动点几下：连上即高频，画面立即稳定，2秒后自然回落。
        self._activity_until = time.time() + 2.0
        self._activity_evt.set()
        # v3.8: 报告采集方式
        cap_txt = ("自研 DXGI 桌面复制（硬件脏矩形）" if self.dxgi_self is not None
                   else "DXGI 桌面复制（GPU）" if self.capture_mode == "dxgi"
                   else "GDI 抓屏（兼容）")
        self.on_status(f"采集：{cap_txt} · {self.cap_w}x{self.cap_h}")
        # 决定编码模式：auto=优先硬编(帧率优先)；quality=强制软编4:4:4(画质优先)
        # v3.45: video_codec='desk' 时启用自研 DC1 桌面差分引擎
        mode = self.codec_mode
        use_desk = (getattr(self, "video_codec", "h264") == CODEC_DESK)
        use264 = (not use_desk and mode in (CODEC_AUTO, CODEC_QUALITY)
                  and av is not None)
        force_sw = (mode == CODEC_QUALITY)
        self._use264 = use264
        self._use_desk = use_desk
        enc = None
        mw, mh = self.cap_w, self.cap_h
        if use_desk:
            enc = DeskEncoder(mw, mh, quality=95)
            self.on_status(f"自研 DC1 桌面差分引擎（Q95 文字无损 · "
                           f"{mw}x{mh}@{self.fps_mode}fps · 高分辨率自动限流）")
        elif use264:
            try:
                # v3.4：H264 固定最高画质档（4:4:4 + CRF16），不随 RTT 降级。
                # v3.7：帧率按档位（30/60），分辨率按 cap_w/cap_h。
                # v3.8：quality 模式强制 libx264 4:4:4，避开硬编 4:2:0 画质倒退。
                # v3.17.9: 统一走 _build_encoder（含 AV1 等整链失败的回退）。
                enc, vcodec = self._build_encoder(mw, mh, force_sw, self.fps_mode)
                enc_name = ("硬件加速" if any(
                    t in enc.name for t in ("nvenc", "qsv", "amf", "_mf"))
                    else "软件编码")
                priority = "画质优先" if force_sw else "帧率优先"
                self.on_status(f"{vcodec.upper()} 编码：{enc.name}（{enc_name}，"
                               f"{mw}x{mh}@{self.fps_mode}fps，{priority}）")
            except Exception as e:
                self.on_status(f"H264 不可用（{e}），回退 JPEG")
                use264 = False
        # 通知主控端编码模式
        self._last_codec_notified = (CODEC_DESK if use_desk else
                                     getattr(self, "video_codec", "h264")
                                     if use264 else "jpeg")
        try:
            self.ch.send(T_CODEC, json.dumps(
                {"codec": self._last_codec_notified,
                 "w": mw, "h": mh,
                 "link": self.link_mode, "audio": bool(self.audio_on),
                 # v3.7: 物理/传输比例，控制端据此把鼠标坐标还原到物理屏幕
                 "sx": round(self.mouse_sx, 6), "sy": round(self.mouse_sy, 6),
                 "fps": self.fps_mode,
                 "cap": self.capture_mode,
                         "mac": uuid.getnode()}).encode())
        except Exception:
            pass
        # 音频采集（被控端麦克风 → 主控端）
        if self.audio_on:
            if self.audio is None:
                self.audio = AudioIO(on_status=self.on_status)
            self.audio.start_capture(
                lambda pcm: self.ch.send(T_AUDIO, pcm) if self.ch and self.ch.alive else None)

        threads = [threading.Thread(target=t, daemon=True)
                   for t in (self._loop_control, self._loop_heartbeat,
                             self._loop_clip)]
        for t in threads:
            t.start()
        try:
            err_cnt = 0
            frame_errs = {}                              # 同一错误只打前3次
            # v3.12.2: 不再因 ch.alive 瞬时变 False 就退出画面循环——
            # 中继/UDP 偶发抖动会让 send 失败置 alive=False，若立即退出会
            # 造成"连上1秒就断→反复重连"。改为持续显示最后一帧，交给
            # 无帧看门狗(20s)判断是真断还是抖动。
            _last_push_dbg = 0.0
            # v3.12.3: 必须检查 ch.alive——主控端重连会踢掉本端旧 TCP 连接，
            # 若不检查就会一直往死连接推流、永不重连（v3.12.2 曾误改此处导致
            # "配对成功但永远收不到帧"）。真断流立刻退出，让 run() 重新配对。
            while self.alive and self.ch and self.ch.alive:
                t0 = time.time()
                weak = self._weak_net_level()  # v3.52: 弱网分级 → 画面让位于控制/音频
                _skip_fps_adapt = True        # v3.16.4: 每帧重置（H264 跳过降帧）
                # 每5秒记录推流心跳，用于定位"被控端是否真的在推帧"
                if t0 - _last_push_dbg > 5.0:
                    _last_push_dbg = t0
                    debug(f"HOST pushing seq={self.seq} ch_alive="
                          f"{self.ch.alive if self.ch else None} use264={use264}")
                try:
                    # v3.7: 换屏后尺寸变了 → 重建 H264 编码器（它绑定宽高）
                    # v3.17.9: 用统一 _build_encoder——旧版直接 new 编码器，
                    # 缺回退且漏传 prefer：AV1 切换/换屏时整链失败，异常冒到
                    # 这里每帧抛一次→刷"采集/编码异常"→画面停。现在失败会
                    # 自动回退 H264，并把实际 codec 通知主控端换解码器。
                    if (self._enc_resize_needed and use264 and enc is not None):
                        try:
                            enc.close()
                        except Exception:
                            pass
                        enc, actual_codec = self._build_encoder(
                            self.cap_w, self.cap_h, force_sw, self.fps_mode)
                        self._enc_resize_needed = False
                        self.force_full = True
                        self.on_status(f"编码器已适配 {self.cap_w}x{self.cap_h} "
                                       f"· {actual_codec.upper()}")
                        # 若回退了编码，通知主控端切解码器（否则解不出画面）
                        if actual_codec != getattr(self, "_last_codec_notified", actual_codec):
                            self._last_codec_notified = actual_codec
                            try:
                                self.ch.send(T_CODEC, json.dumps({
                                    "codec": actual_codec, "w": self.cap_w,
                                    "h": self.cap_h,
                                    "sx": round(self.mouse_sx, 6),
                                    "sy": round(self.mouse_sy, 6),
                                    "fps": self.fps_mode}).encode())
                            except Exception:
                                pass
                    mw, mh = self.cap_w, self.cap_h   # 换屏后跟随实际尺寸
                    if use_desk and enc is not None:
                        # v3.46: DC1 增量帧仅 ~2~3KB，无需随 RTT 降画质；
                        # 固定 Q95 保证文字锐利（_adapt_encoder 会把 Q 拉到 72）
                        _session_age = t0 - getattr(self, "_session_start_t", t0)
                        _kf_int = 1.0 if _session_age < 5.0 else KEYFRAME_SEC
                        full = self.force_full or (t0 - self._last_kf > _kf_int)
                        bgr = self._frame_bgr()
                        # v3.47: 自研 DXGI 确认无新帧时直接跳过整轮编码
                        # （关键帧到期例外，仍要补发以保持看门狗/自愈）
                        if not getattr(self, "_has_new_frame", True) and not full:
                            continue
                        rects = None
                        if self.dxgi_self is not None and bgr is not None and not full:
                            sx = self.cap_w / float(self.dxgi_self.w)
                            sy = self.cap_h / float(self.dxgi_self.h)
                            rects = [(int(x0 * sx), int(y0 * sy),
                                      int(x1 * sx) + 1, int(y1 * sy) + 1)
                                     for x0, y0, x1, y1
                                     in getattr(self, "_dirty_rects", [])]
                        if getattr(self, "_has_new_frame", True):
                            try:
                                score = self._motion_score(bgr)
                                hot2 = getattr(self, "_motion_hot_streak", 0)
                                hot2 = hot2 + 1 if score > 0.15 else 0
                                self._motion_hot_streak = hot2
                                if hot2 >= 2:
                                    self._activity_until = time.time() + 0.4
                                    self._activity_evt.set()
                            except Exception:
                                pass
                        data = enc.encode(bgr, force_key=full, dirty_rects=rects)
                        if full:
                            self.force_full = False
                            self._last_kf = t0
                        if data:
                            self.ch.send(T_FRAME_DESK, data)
                            # v3.52: 弱网关键帧时间分集冗余，抗短时丢包突发
                            if full and weak >= 1:
                                self._fec_resend_keyframe(T_FRAME_DESK, data)
                            if not getattr(self, "_desk_first_logged", False):
                                self._desk_first_logged = True
                                debug(f"HOST first DC1 frame sent len={len(data)} "
                                      f"stats={enc.last_stats}")
                        # v3.46: 高分辨率 CPU 自适应限流——4K 全帧灰度差分
                        # 单次约 18ms，30fps 会吃掉半核以上；按实测编码耗时
                        # 把被控端占用压到 ~60% 单核，1080p 仍跑满档位帧率。
                        cost = getattr(enc, "last_encode_ms", 0.0) / 1000.0
                        if cost > 0.014:
                            min_gap = min(1.0 / max(1, self.fps_mode),
                                          cost / 0.60)
                            remain = min_gap - (time.time() - t0)
                            if remain > 0.001:
                                time.sleep(min(remain, 0.05))
                        self.fps = self.fps_mode
                        _skip_fps_adapt = True
                    elif use264 and enc is not None:
                        # v3.14: 整帧路径动态码率（弱网降码率保流畅）
                        self._adapt_encoder(enc)
                        # v3.14: 丢包补偿——P2P 重传突增说明丢包严重，
                        # 强制关键帧让主控端快速恢复画面（避免花屏持续）
                        if self.link_mode == "p2p" and self.ch:
                            rc = getattr(self.ch, "retry_count", 0)
                            prev_rc = getattr(self, "_prev_retry_count", 0)
                            if rc - prev_rc >= 5:
                                self.force_full = True
                                debug(f"loss compensation: retries +{rc - prev_rc}")
                            self._prev_retry_count = rc
                        # 整帧 + 帧间压缩，静态画面几乎不占带宽
                        # v3.40: 会话前 5 秒关键帧间隔缩到 1 秒——首帧 I 帧
                        # 若在 UDP 传输中丢包，1 秒后就有新关键帧可自愈，
                        # 不必等 4 秒（旧版 KEYFRAME_SEC）。5 秒后恢复常态。
                        _session_age = t0 - getattr(self, "_session_start_t", t0)
                        _kf_int = 1.0 if _session_age < 5.0 else KEYFRAME_SEC
                        full = self.force_full or (t0 - self._last_kf > _kf_int)
                        bgr = self._frame_bgr()
                        # v3.18.6: 画面剧烈变化（开窗/网页渲染/窗口动画/滚动）时
                        # 自动续命高频窗口——这类变化常持续1-3秒，固定0.6s的
                        # 输入高频窗口覆盖不到，之后回落到30fps就"卡住一样慢"。
                        # 变化停止则不再续命，自然回落，不空转。
                        try:
                            score = self._motion_score(bgr)
                            # 阈值0.15 + 连续2帧确认：实测 静止0 / 光标0.007 /
                            # 窗口平移0.16~0.32 / 弹窗13 / 滚动13。连续2帧能
                            # 滤掉时钟跳秒等单点尖峰，又覆盖持续窗口动画。
                            hot2 = getattr(self, "_motion_hot_streak", 0)
                            hot2 = hot2 + 1 if score > 0.15 else 0
                            self._motion_hot_streak = hot2
                            if hot2 >= 2:              # 连续变化才续命
                                self._activity_until = time.time() + 0.4
                                self._activity_evt.set()
                        except Exception:
                            pass
                        data = enc.encode(bgr, force_key=full)
                        if full:
                            self.force_full = False
                            self._last_kf = t0
                        if data:
                            hdr = struct.pack(">IIHI", self.seq, mw, mh, len(data))
                            self.ch.send(T_FRAME264, hdr + data)
                            if full and weak >= 1:
                                self._fec_resend_keyframe(T_FRAME264, hdr + data)
                            if self.seq == 0:
                                debug(f"HOST first H264 frame sent len={len(data)}")
                            self.seq += 1
                        self.fps = self.fps_mode
                        # v3.16.4: H264 帧率固定档位，不走 _adapt 的按 RTT
                        # 降帧（那是 JPEG 回退路径的逻辑）。网速够时不该
                        # 把 60fps 降到 36fps；画质由 _adapt_encoder 管。
                        _skip_fps_adapt = True
                    else:
                        _skip_fps_adapt = False
                        # JPEG 脏矩形模式（原逻辑）
                        full = self.force_full or (t0 - self._last_kf > KEYFRAME_SEC)
                        tiles = self._grab(full)
                        if full:
                            self.force_full = False
                            self._last_kf = t0
                        if tiles:
                            items = list(tiles.items())
                            jpegs = []

                            def encode_one(item):
                                (x, y), tile = item
                                ok, encjpg = cv2.imencode(
                                    ".jpg", tile,
                                    [cv2.IMWRITE_JPEG_QUALITY, self.quality,
                                     cv2.IMWRITE_JPEG_SAMPLING_FACTOR,
                                     cv2.IMWRITE_JPEG_SAMPLING_FACTOR_444])
                                return (x, y, encjpg.tobytes()) if ok else None

                            if len(items) > 4:
                                if not hasattr(self, "_enc_pool"):
                                    from concurrent.futures import ThreadPoolExecutor
                                    self._enc_pool = ThreadPoolExecutor(max_workers=4)
                                for r in self._enc_pool.map(encode_one, items):
                                    if r:
                                        jpegs.append(r)
                            else:
                                for r in map(encode_one, items):
                                    if r:
                                        jpegs.append(r)
                            if jpegs:
                                self.ch.send(T_FRAME, pack_frame(self.seq, jpegs))
                                self.seq += 1
                            self.fps = self.fps_mode
                        else:
                            self.fps = FPS_IDLE
                    if not _skip_fps_adapt:
                        self._adapt()
                    err_cnt = 0                          # 成功一帧清零
                except Exception as e:
                    err_cnt += 1
                    key = f"{type(e).__name__}:{e}"
                    frame_errs[key] = frame_errs.get(key, 0) + 1
                    if frame_errs[key] <= 3:             # 每种错误最多打3条
                        self.on_status(f"采集/编码异常({err_cnt})：{type(e).__name__}: {e}")
                    if err_cnt > 30:                      # 连续30帧都挂才当链路断
                        raise
                # v3.16.3: 可被输入事件打断的帧间等待——
                # 有输入时立即抓下一帧；输入后 0.6s 内按高频抓帧，
                # 覆盖"点任务栏→程序窗口弹出"的异步过程；之后恢复常态。
                # v3.18: 高频上限跟随档位（60fps档=60，120fps档=120），
                # 旧版写死 60 会把 120 档也卡在 60。
                # 下限 4ms 防止极端情况下的忙循环。
                hot_fps = max(60, self.fps_mode)   # 120 档→120，其余→60
                active_fps = hot_fps if time.time() < self._activity_until else self.fps
                # v3.52: 弱网只压低画面帧率，控制/音频仍由优先队列即时发送
                weak_gap = 1.0 if weak == 0 else (1.5 if weak == 1 else 2.5)
                gap = max(0.0, weak_gap / max(1, active_fps) - (time.time() - t0))
                if gap > 0.004:
                    self._activity_evt.wait(gap)
                self._activity_evt.clear()
        finally:
            # v3.39: 恢复系统电源策略（会话结束不再阻止休眠）
            self._allow_sleep()
            if enc:
                enc.close()
            if self.audio:
                self.audio.stop()
            # 断开时关掉通道让所有辅助线程退出
            if self.ch:
                self.ch.close()
            # v3.14: P2P 切换时保留的老中继通道也要关，避免连接泄漏
            rc = getattr(self, "_relay_ch", None)
            if rc and rc is not self.ch:
                try:
                    rc.close()
                except Exception:
                    pass
            self._relay_ch = None

    def stop(self):
        self.alive = False
        if self.ch:
            self.ch.close()
        rc = getattr(self, "_relay_ch", None)
        if rc and rc is not self.ch:
            try:
                rc.close()
            except Exception:
                pass
        self._relay_ch = None
        # v3.52: 退出务必解除隐私屏与本地键鼠锁定
        try:
            self.privacy_shield.disable()
        except Exception:
            pass

    def set_code(self, new_code):
        """v3.10: 运行时刷新设备码，无需重开软件。
        更新 code（加密密钥 + 配对 + P2P 打洞标签都依赖它），
        然后关闭当前通道，run() 的重连循环会用新码重新拨号配对。"""
        new_code = (new_code or "").strip()
        if not new_code or new_code == self.code:
            return False
        self.code = new_code
        self.on_status(f"设备码已刷新为 {new_code}，正在重新配对…")
        ch = self.ch
        if ch:
            try:
                ch.close()          # 触发 run() 循环用新 code 重连
            except Exception:
                pass
        return True

    def set_video_codec(self, codec):
        """v3.14: 运行时切换视频编码（h264/h265/av1），无需重启。
        标记编码器重建，下帧用新编码；主控端经 T_CODEC 自动换解码器。"""
        if codec not in ("h264", "h265", "av1", "desk"):
            return False
        if codec == getattr(self, "video_codec", "h264"):
            return False
        # v3.45: 自研 DC1 引擎在会话建立时装配，切换时主动断一次让对端重连
        if codec == "desk" or getattr(self, "video_codec", "h264") == "desk":
            self.video_codec = codec
            self.force_full = True
            self.on_status(f"视频编码切换为 {codec.upper()}，正在重连以启用…")
            try:
                if self.ch:
                    self.ch.close()
            except Exception:
                pass
            debug(f"video codec -> {codec}")
            return True
        self.video_codec = codec
        self._enc_resize_needed = True   # 复用重建机制，编码器按新 codec 建
        self.force_full = True
        self.on_status(f"视频编码切换为 {codec.upper()}，正在重建编码器…")
        debug(f"video codec -> {codec}")
        return True

    def set_video_codec_auto(self, on_status=None):
        """v3.18.8: 运行时自动探测并切换最优编码格式。
        复用 probe_best_codec（实编+回解自检），结果与当前不同才切换。
        供主控端把编码设为 auto 时实时同步过来调用。"""
        best, name = probe_best_codec(
            1280, 720, fps=getattr(self, "fps_mode", 30),
            on_status=on_status or self.on_status)
        if best == getattr(self, "video_codec", "h264"):
            self.on_status(f"自动编码探测：保持 {best.upper()}（{name}）")
            return False
        self.video_codec = best
        self._enc_resize_needed = True
        self.force_full = True
        self.on_status(f"自动选用编码：{best.upper()}（{name}），重建编码器…")
        return True

    def set_encoder_prefer(self, prefer):
        """v3.17.6: 运行时切换具体编码器（auto/NVENC/WMF/软编），无需重启。
        标记编码器重建，下帧用新偏好；不可用则由 H264Encoder 自动降级兜底。"""
        prefer = prefer or "auto"
        if prefer == getattr(self, "encoder_prefer", "auto"):
            return False
        self.encoder_prefer = prefer
        self._enc_resize_needed = True   # 复用重建机制
        self.force_full = True
        self.on_status(f"编码器偏好切换为 {prefer}，正在重建编码器…")
        debug(f"encoder prefer -> {prefer}")
        return True

    def _sync_lock_state(self, data):
        """v3.48: 幂等同步控制端 CapsLock / NumLock 状态（仅不同才翻转）。
        否则控制端按 CapsLock 打大写时，被控端仍按自己的锁定态把
        pyautogui.keyDown('a') 翻成小写，表现为"大小写按键异常"。"""
        try:
            import ctypes as _ct
            u32 = _ct.windll.user32
            want = data[:2] if len(data) >= 2 else b"\x00\x00"
            for vk, target in ((0x14, want[0]), (0x90, want[1])):
                cur = 1 if (u32.GetKeyState(vk) & 1) else 0
                if cur != (1 if target else 0):
                    u32.keybd_event(vk, 0, 0, 0)
                    u32.keybd_event(vk, 0, 2, 0)   # KEYEVENTF_KEYUP
        except Exception:
            pass

    def _build_encoder(self, w, h, force_sw, fps=None):
        """v3.17.9: 统一的编码器创建入口——初始化和运行时重建共用。
        关键：指定编码(如 av1)整条链都不可用时，回退 H264 自动链，
        绝不把异常抛到推流循环（旧版重建路径缺这段，导致 AV1 切换后
        每帧抛"无可用 av1 编码器"→ 刷"采集/编码异常"→ 画面停）。
        返回 (enc, 实际生效的 codec)。"""
        fps = fps or getattr(self, "fps_mode", 30)
        vcodec = getattr(self, "video_codec", "h264")
        prefer = getattr(self, "encoder_prefer", "auto")
        try:
            enc = H264Encoder(w, h, fps, quality=95, force_sw=force_sw,
                              codec=vcodec, prefer=prefer)
            return enc, vcodec
        except Exception as e:
            # 指定编码/编码器不可用 → 回退 H264 自动链，保证连通性
            self.on_status(f"{vcodec.upper()} 不可用（{str(e)[:60]}），回退 H264")
            enc = H264Encoder(w, h, fps, quality=95, force_sw=force_sw,
                              codec="h264", prefer="auto")
            # 同步状态：后续重建/通知主控端都按实际生效的 h264 走
            self.video_codec = "h264"
            return enc, "h264"

    def apply_quality(self, fps_mode=None, res_mode=None):
        """v3.10: 运行时改帧率/分辨率，无需重开软件。
        fps_mode: '30'/'60'/'120'；res_mode: RES_NATIVE/RES_4K/RES_1080P。
        重算采集尺寸和缩放比，标记编码器重建，下帧立即生效。"""
        changed = False
        if fps_mode is not None:
            f = FPS_MAP.get(str(fps_mode), FPS_30)   # v3.18: 含 120
            if f != self.fps_mode:
                self.fps_mode = f
                changed = True
        if res_mode is not None and res_mode in RES_MODES:
            if res_mode != self.res_mode:
                self.res_mode = res_mode
                changed = True
        if not changed:
            return False
        # 重算传输尺寸（分辨率档位变化才需要）
        self.cap_w, self.cap_h = self._calc_capture_size()
        self.mouse_sx = self.phys_w / float(self.cap_w)
        self.mouse_sy = self.phys_h / float(self.cap_h)
        self.prev = np.zeros((self.cap_h, self.cap_w, 3), np.uint8)
        self._enc_resize_needed = True   # 推流循环重建编码器（含新 fps/尺寸）
        self.force_full = True
        # v3.46: 当所选档位高于物理分辨率（不放大）时明确告知，避免
        # 用户以为"选了没反应"
        cap = CAP_BY_RES.get(self.res_mode)
        if cap and self.phys_w <= cap[0] and self.phys_h <= cap[1]:
            hint = (f"；被控端物理屏仅 {self.phys_w}x{self.phys_h}，"
                    f"不放大，选更低档位才会降分辨率")
        else:
            hint = "（无需重启）"
        self.on_status(f"画质已更新：{self.cap_w}x{self.cap_h} "
                       f"@{self.fps_mode}fps{hint}")
        # 通知主控端新尺寸/缩放比/帧率，让它正确还原鼠标坐标
        if self.ch and self.ch.alive:
            try:
                codec_now = (CODEC_DESK if getattr(self, "_use_desk", False)
                             else getattr(self, "video_codec", "h264")
                             if self._use264 else "jpeg")
                self.ch.send(T_CODEC, json.dumps({
                    "codec": codec_now,
                    "w": self.cap_w, "h": self.cap_h,
                    "sx": round(self.mouse_sx, 6),
                    "sy": round(self.mouse_sy, 6),
                    "fps": self.fps_mode,
                    "cap": self.capture_mode,
                         "mac": uuid.getnode()}).encode())
            except Exception:
                pass
        return True


# ========================= 主控端 =========================
class DragGhost:
    """v3.6 远程文件拖出的自绘拖影：一个置顶、鼠标穿透、半透明的
    Win32 窗口，显示"N 个文件"文字并跟随鼠标。不依赖 Tk，可在 cv2
    鼠标回调线程里安全移动（SetWindowPos）。
    """
    def __init__(self, text):
        self.hwnd = None
        if sys.platform != "win32":
            return
        try:
            u32 = ctypes.windll.user32
            g32 = ctypes.windll.gdi32
            WC = "DragGhostClass"
            try:
                wc = u32.WNDCLASSW()
                wc.lpfnWndProc = u32.DefWindowProcW
                wc.hInstance = u32.GetModuleHandleW(None)
                wc.lpszClassName = WC
                wc.hCursor = u32.LoadCursorW(None, 32646)  # IDC_NO? 用默认箭头
                u32.RegisterClassW(ctypes.byref(wc))
            except Exception:
                pass
            # WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE；
            # style = WS_POPUP | WS_CAPTION | WS_BORDER，标题栏显示文件名文字
            self.hwnd = u32.CreateWindowExW(
                0x00000008 | 0x00000080 | 0x08000000,
                WC, text,
                0x80000000 | 0x00C00000 | 0x00800000,  # POPUP|CAPTION|BORDER
                0, 0, 240, 40, 0, 0, u32.GetModuleHandleW(None), None)
            if self.hwnd:
                u32.ShowWindow(self.hwnd, 5)  # SW_SHOW
                self.set_text(text)
        except Exception:
            self.hwnd = None

    def set_text(self, text):
        if not self.hwnd:
            return
        try:
            u32 = ctypes.windll.user32
            u32.SetWindowTextW(self.hwnd, text)
        except Exception:
            pass

    def move(self, x, y):
        if not self.hwnd:
            return
        try:
            u32 = ctypes.windll.user32
            u32.SetWindowPos(self.hwnd, -1, int(x) + 14, int(y) + 14,
                             0, 0, 0x0001 | 0x0004)  # SWP_NOSIZE|SWP_NOACTIVATE
        except Exception:
            pass

    def close(self):
        if self.hwnd:
            try:
                ctypes.windll.user32.DestroyWindow(self.hwnd)
            except Exception:
                pass
            self.hwnd = None


class FloatingPanel:
    """v3.17: 主控端连接后的半透明悬浮状态面板。

    置顶、不占任务栏、半透明，显示连接状态；点击面板 = 断开并返回控制界面。
    纯 Win32 自绘，不依赖 Tk——因为连接期间主线程阻塞在 Viewer.run()，
    Tk mainloop 停摆，只有 Win32 消息能被 cv2.waitKeyEx 顺带泵送。
    """
    _WC = "RemoteFloatPanelClass"
    _REGISTERED = False
    _WNDPROC = None
    _INSTANCES = {}          # hwnd -> self，供 WndProc 找实例

    def __init__(self, text="连接中…", on_click=None):
        self.hwnd = None
        self.on_click = on_click
        self.clicked = threading.Event()
        self._text = text
        if sys.platform != "win32":
            return
        try:
            from ctypes import wintypes
            u32 = ctypes.windll.user32
            k32 = ctypes.windll.kernel32
            # --- 正确的 argtypes/restype（64 位句柄必须 c_void_p）---
            k32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
            k32.GetModuleHandleW.restype = ctypes.c_void_p
            u32.RegisterClassW.argtypes = [ctypes.c_void_p]
            u32.CreateWindowExW.restype = ctypes.c_void_p
            u32.CreateWindowExW.argtypes = [
                ctypes.c_uint, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
            u32.DefWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                           ctypes.c_void_p, ctypes.c_void_p]
            u32.DefWindowProcW.restype = ctypes.c_ssize_t
            u32.SetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
            u32.SetLayeredWindowAttributes.argtypes = [
                ctypes.c_void_p, wintypes.DWORD, ctypes.c_ubyte, wintypes.DWORD]
            u32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                         ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                         ctypes.c_int, ctypes.c_uint]
            u32.InvalidateRect.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                           ctypes.c_bool]
            u32.GetSystemMetrics.argtypes = [ctypes.c_int]

            WNDPROC = ctypes.WINFUNCTYPE(
                ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_uint,
                ctypes.c_void_p, ctypes.c_void_p)

            class WNDCLASSW(ctypes.Structure):
                _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
                            ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                            ("hInstance", ctypes.c_void_p), ("hIcon", ctypes.c_void_p),
                            ("hCursor", ctypes.c_void_p), ("hbrBackground", ctypes.c_void_p),
                            ("lpszMenuName", wintypes.LPCWSTR),
                            ("lpszClassName", wintypes.LPCWSTR)]

            if FloatingPanel._WNDPROC is None:
                def wndproc(h, msg, wp, lp):
                    inst = FloatingPanel._INSTANCES.get(h)
                    if msg == 0x0201 and inst is not None:   # WM_LBUTTONDOWN
                        inst.clicked.set()
                        if inst.on_click:
                            try:
                                inst.on_click()
                            except Exception:
                                pass
                        return 0
                    if msg == 0x0203 and inst is not None:   # WM_RBUTTONDOWN
                        inst.clicked.set()
                        if inst.on_click:
                            try:
                                inst.on_click()
                            except Exception:
                                pass
                        return 0
                    return u32.DefWindowProcW(h, msg, wp, lp)
                FloatingPanel._WNDPROC = WNDPROC(wndproc)   # 保住引用防 GC

            if not FloatingPanel._REGISTERED:
                wc = WNDCLASSW()
                wc.lpfnWndProc = FloatingPanel._WNDPROC
                wc.hInstance = k32.GetModuleHandleW(None)
                wc.hCursor = u32.LoadCursorW(None, 32646)   # IDC_NO? 用默认箭头
                wc.hbrBackground = ctypes.c_void_p(6)       # COLOR_BTNFACE+1
                wc.lpszClassName = self._WC
                u32.RegisterClassW(ctypes.byref(wc))
                FloatingPanel._REGISTERED = True

            # WS_EX_LAYERED|TOPMOST|TOOLWINDOW；POPUP|CAPTION|BORDER
            sw = u32.GetSystemMetrics(0)
            w, h = 268, 62
            self.hwnd = u32.CreateWindowExW(
                0x00080000 | 0x00000008 | 0x00000080,
                self._WC, text,
                0x80000000 | 0x00C00000 | 0x00800000,
                max(0, sw - w - 12), 8, w, h,
                0, 0, k32.GetModuleHandleW(None), None)
            if self.hwnd:
                FloatingPanel._INSTANCES[self.hwnd] = self
                u32.SetLayeredWindowAttributes(self.hwnd, 0, 225, 0x00000002)  # LWA_ALPHA
                u32.ShowWindow(self.hwnd, 5)
                u32.SetWindowPos(self.hwnd, -1, 0, 0, 0, 0,
                                 0x0001 | 0x0004 | 0x0002)  # NOSIZE|NOACTIVATE|SHOWWINDOW
        except Exception:
            self.hwnd = None

    def set_text(self, text):
        if not self.hwnd or text == self._text:
            return
        self._text = text
        try:
            ctypes.windll.user32.SetWindowTextW(self.hwnd, text)
        except Exception:
            pass

    def close(self):
        if self.hwnd:
            FloatingPanel._INSTANCES.pop(self.hwnd, None)
            try:
                ctypes.windll.user32.DestroyWindow(self.hwnd)
            except Exception:
                pass
            self.hwnd = None


class Viewer(FileMix):
    # cv2.namedWindow 在 Windows 用 ANSI API，窗口名含中文会变乱码。
    # 内部名保持纯 ASCII，真正的中文标题用 Win32 SetWindowTextW 单独设置
    # （见 _apply_win_title），这样 imshow/destroyWindow 用 ASCII 名不出错，
    # 用户看到的标题栏又是正确的中文。
    WIN = "RemoteView"
    WIN_TITLE = "路由之瘾远控软件"   # v3.16.2: 用户指定的中文标题

    def __init__(self, server, port, code, on_status=log, on_exit=None,
                 codec_mode=CODEC_AUTO, audio_on=True, quality_prefs=None,
                 relays=None, headless=False):
        _load_deps()
        self.server, self.port, self.code = server, port, code
        self.on_status, self.on_exit = on_status, on_exit
        # v3.52: 多中继择优池 + 无窗口 CLI 模式
        self.relay_pool = RelayPool(_parse_relays(server, port, relays), on_status)
        self.headless = bool(headless)
        self._cli_q = queue.Queue()
        self.codec_mode, self.audio_on = codec_mode, audio_on
        # v3.15: 控制端画质偏好，配对后自动同步给被控端
        self.quality_prefs = quality_prefs or {}
        # v3.39: 对端 MAC（被控端经 T_CODEC 上报），用于"唤醒被控机"
        self.peer_mac = 0
        self.ch = None
        self.screen = None
        # v3.46: 画面帧序号——显示循环只在真有新帧/缩放变化时重绘，
        # 避免 4K 静止画面每 8ms 白做一次整帧 copy+INTER_AREA 缩放+imshow
        self._screen_seq = 0
        self.lock = threading.Lock()
        # v3.12: 无帧看门狗——记录最近一次收到画面帧的时间，
        # 长时间没帧说明这次会话虽"配对成功"但流不通，需自动重连。
        self._last_frame_t = 0.0
        self._user_quit = False
        # scale<0 表示"还没初始化"，见到第一帧才算出初始值（1:1 或略缩）
        self.scale = -1.0
        self._zoom_req = 0.0       # 键控缩放增量，+/- 0.1 触发一次
        # v3.7: 被控端抓屏缩放比例（物理/传输），鼠标坐标据此还原
        self.input_sx = 1.0
        self.input_sy = 1.0
        # v3.8: GPU 渲染（OpenCL 加速缩放/叠加）
        self.gpu_render = _GPU_RENDER
        self.alive = True
        self._last_move = 0
        # v3.16: 左键改为 down/up 即时透传——按下立刻发 MOUSE_DOWN，
        # 抬起立刻发 MOUSE_UP，单击零延迟；双击交给被控端 Windows 原生
        # 判定（两次 down 时间戳+坐标，阈值 500ms/4px，真实双击必中）。
        # 旧版为本地判双击把每次单击都推迟 220ms，点击明显"不跟手"。
        self._lbtn_holding = None      # (x0, y0, 按下时刻) 左键按住中(拖拽判定)
        self._last_lclick_t = 0.0      # 兼容保留
        self._last_lclick_xy = (0, 0)  # 兼容保留
        self._dbl_click_gap = 0.20     # 兼容保留（属性存在即可）
        self._click_delay = 0.22       # 兼容保留
        # 拖拽状态：左键按住并移动时，补发 MOUSE_DOWN 让被控端保持按下，
        # 后续 MOUSE_MOVE 才能真的拖动窗口/文件；松开时补 MOUSE_UP。
        self._dragging = False
        self._drag_start = None        # (x0, y0) 拖拽起点
        # v3.25: 拖拽高频轮询——cv2鼠标回调受显示循环(≈60Hz)限制，
        # 拖影跟手到不了更高。拖拽时用独立线程 GetCursorPos 每4ms采样，
        # 绕开消息泵，采样率提到~250Hz。
        self._drag_poll_thread = None
        self._drag_poll_stop = threading.Event()
        # v3.6 远程文件拖出：画面里按住文件图标 → 拖到本地文件夹。
        self._drag_files = []          # 被控端命中的选中文件路径列表
        self._pull_dragging = False    # 是否处于"远程拖出"手势中
        self._pull_armed = False       # 已确认按在文件上、等待拖动阈值
        self._pull_ghost = None        # DragGhost 拖影窗口
        self._pull_query_sent = 0.0    # 上次发查询的时刻（节流）
        # 组合键/输入法：轮询 GetAsyncKeyState 读修饰键实时状态
        self._mod_state = {"ctrl": False, "shift": False, "alt": False}
        self._vk_down_state = {}       # vk -> bool，键盘轮询去抖
        # v3.24: 按键重复（按住BACKSPACE/DELETE/方向键连续生效）——
        # vk -> (按下时刻, 上次重复时刻)。修饰键不重复，避免状态混乱。
        self._vk_repeat_state = {}
        if sys.platform == "win32":
            ctypes.windll.user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
            ctypes.windll.user32.GetAsyncKeyState.restype = ctypes.c_short
        self._rtts = deque(maxlen=20)
        self._last_clip = ""
        self._init_file_transfer()
        self._bytes_up = self._bytes_dn = 0
        self._last_stat_t = time.time()
        self._state = "idle"
        # v3: P2P / H264 / 音频
        self.udp_sock = None
        self.udp_port = 0
        self.use_p2p = False
        self.link_mode = "relay"
        self.codec = "jpeg"           # 被控端通知的实际编码
        self.dec = None               # H264Decoder
        self.audio = None
        if self.audio_on:
            self.audio = AudioIO(on_status=self.on_status)
        self._punch()

    def _punch(self):
        self.stun_ip, self.stun_port = None, 0
        self.stun_eps = []
        # v3.41: 同时准备 IPv6 打洞 socket 与公网 IPv6 候选
        self.udp6_sock, self.udp6_port, self.v6_eps = None, 0, []
        try:
            s6 = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
            s6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            s6.bind(("::", 0))
            self.udp6_sock = s6
            self.udp6_port = s6.getsockname()[1]
            for ip in _local_v6_addrs():
                self.v6_eps.append({"ip": ip, "port": self.udp6_port, "src": "v6"})
        except Exception:
            self.udp6_sock, self.udp6_port, self.v6_eps = None, 0, []
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.bind(("0.0.0.0", 0))
            self.udp_sock = s
            self.udp_port = s.getsockname()[1]
            # v3.3：中继 STUN + 公共 STUN 兜底，收集多个公网候选
            self.stun_ip, self.stun_port, self.stun_eps = _discover_endpoints(
                s, self.server, self.port, self.code, self.on_status)
            _setup_upnp(self, self.on_status)
        except Exception:
            self.udp_sock, self.udp_port = None, 0
            self.stun_ip, self.stun_port = None, 0
            self.stun_eps = []

    def enable_audio(self, on):
        self.audio_on = bool(on)
        if on and self.audio is None:
            self.audio = AudioIO(on_status=self.on_status)

    def _try_p2p(self, wdata):
        """v3.14 智能 P2P：与 Host 对称——打洞成功经中继发 T_ICE_OK，
        双方都确认才切换，杜绝通道不对称。"""
        self.use_p2p = False
        self.link_mode = "relay"
        self._p2p_candidate = None
        self._p2p_peer_ok = False
        if not P2P_ENABLED:
            debug("P2P disabled by config -> relay")
            return
        try:
            ep = json.loads(wdata.decode()) if wdata else {}
        except Exception:
            return
        try:
            tag = hashlib.md5(self.code.encode()).digest()
            # v3.42: 本端未拿到任何公网映射 → UDP 出站很可能被封，
            # 缩短打洞等待，尽快让 TCP 中继开始推流
            mapped = bool(getattr(self, "stun_ip", "") or
                          getattr(self, "upnp_ip", "") or
                          getattr(self, "v6_eps", None))
            sock, peer, path = _punch_best(
                self.code, ep, self.udp_sock,
                getattr(self, "udp6_sock", None), self.on_status,
                quick=not mapped)
            if sock is None:
                self.on_status(
                    "UDP 出站受限，已启用 TCP 中继（画面正常，仅无 P2P 直连）"
                    if not mapped else _punch_fail_hint(self))
                return
            uch = UdpChan(sock, peer, Crypto(self.code), punch_tag=tag)
            uch.on_send = lambda n: setattr(self, "_bytes_up", self._bytes_up + n)
            self._p2p_candidate = uch
            self._p2p_peer_addr = peer
            debug(f"P2P candidate ready {peer} ({path}); confirm via relay")
            # 校验路径标签，杜绝一端 IPv6、一端 IPv4 的通道不对称
            if p2p_confirm(self.ch, tag=path):
                self._p2p_peer_ok = True
                self._commit_p2p()
            else:
                debug("P2P confirm failed/timeout -> keep relay")
                self._p2p_candidate = None
                try:
                    uch.close()
                except Exception:
                    pass
        except Exception as e:
            self.on_status(f"P2P 不可用，走中继（{str(e)[:40]}）")
            self._p2p_candidate = None

    def _commit_p2p(self):
        """双方都确认成功后原子切换到 UDP。"""
        uch = getattr(self, "_p2p_candidate", None)
        if uch is None or self.link_mode == "p2p":
            return
        old_ch = self.ch
        # 不关闭老中继通道：避免 relay 踢掉对端造成不对称。
        # Viewer._net 用 self.ch 动态读取，切换后自动读 UDP，无需重启线程。
        self._relay_ch = old_ch
        self.ch = uch
        self.use_p2p = True
        self.link_mode = "p2p"
        self._p2p_candidate = None
        _pip = str(self._p2p_peer_addr[0])
        _pip = f"[{_pip}]" if ":" in _pip else _pip
        self.on_status(f"P2P 直连建立 → {_pip}:{self._p2p_peer_addr[1]}")
        debug("P2P committed (both sides confirmed)")

    def net_stats(self):
        rtt = sum(self._rtts) / len(self._rtts) if self._rtts else 0
        now = time.time()
        dt = max(now - self._last_stat_t, 1)
        up, dn = self._bytes_up / dt / 1024, self._bytes_dn / dt / 1024
        self._bytes_up = self._bytes_dn = 0
        self._last_stat_t = now
        return rtt, up, dn

    def _reply_dir_list(self, path_text):
        """v3.18.5: 主控端也要能被浏览——被控端发文件时看得到主控端目录。"""
        ch = getattr(self, "ch", None)
        if not ch or not ch.alive:
            return
        out = list_dirs_for_peer(path_text)
        try:
            self.on_status(f"目录浏览：{out['path']}（{len(out['dirs'])} 个子目录）")
        except Exception:
            pass
        try:
            ch.send_json(T_DIR_REPLY, out)
        except Exception:
            pass

    def _net(self):
        while self.alive and self.ch and self.ch.alive:
            try:
                mtype, data = self.ch.recv()
                self._bytes_dn += len(data)
                self._last_rx = time.time()   # v3.44: 任意消息(含 PING)=链路存活
            except Exception as e:
                # v3.12.4: 单条消息异常(解密失败/半包)不再杀死整个接收线程，
                # 否则之后所有帧都收不到 → 黑屏。仅在通道真关闭时退出。
                # v3.43: ConnectionError 系(含 ConnectionAborted/Reset)是 TCP
                # 硬断连，直接标记并退出，让主循环立即重连，不再刷几十条
                # 错误日志并空等 20s 无帧看门狗。
                if isinstance(e, ConnectionError):
                    if self.ch:
                        self.ch.alive = False
                    self._net_dead = True
                    debug(f"_net hard disconnect: {type(e).__name__} -> reconnect now")
                    break
                debug(f"_net recv err: {type(e).__name__} "
                      f"ch_alive={self.ch.alive if self.ch else None}")
                if not self.ch or not self.ch.alive:
                    break
                time.sleep(0.05)
                continue
            if mtype == T_PING:
                self.ch.send(T_PONG, data)
            elif mtype == T_PONG:
                sent = struct.unpack(">d", data)[0]
                self._rtts.append((time.time() - sent) * 1000)
                # v3.52: P2P 路径 500ms 探测应答
                self._last_pong_t = time.time()
            elif mtype == T_EXEC_REPLY or mtype == T_SHOT_REPLY:
                # v3.52: CLI/AI Agent 同步应答
                self._cli_q.put((mtype, data))
            elif mtype == T_FRAME:
                self._on_frame(data)
            elif mtype == T_FRAME264:
                self._on_frame264(data)
            elif mtype == T_FRAME_DESK:
                self._on_frame_desk(data)
            elif mtype == T_CODEC:
                try:
                    o = json.loads(data.decode())
                    new_codec = o.get("codec", "jpeg")
                    mw, mh = int(o.get("w", 0)), int(o.get("h", 0))
                    # v3.7: 物理/传输比例，用于把鼠标坐标还原到被控端物理屏幕
                    self.input_sx = float(o.get("sx", 1.0)) or 1.0
                    self.input_sy = float(o.get("sy", 1.0)) or 1.0
                    self.link_mode = o.get("link", self.link_mode)
                    cap = o.get("cap", "")
                    # v3.39: 记录对端 MAC——"唤醒被控机"按钮靠它发魔包
                    try:
                        self.peer_mac = int(o.get("mac", 0) or 0)
                    except (TypeError, ValueError):
                        self.peer_mac = 0
                    # v3.45: 自研 DC1 桌面差分解码器
                    if new_codec == CODEC_DESK:
                        self.dec = DeskDecoder()
                        self.dec_codec = CODEC_DESK
                    # v3.14: 按编码选解码器（h264/h265/av1 统一软解，零探测）
                    elif new_codec in VideoDecoder.SOFT:
                        try:
                            self.dec = VideoDecoder(new_codec)
                            self.dec_codec = new_codec
                        except Exception:
                            self.dec = None
                    else:
                        self.dec = None    # jpeg 模式走 _on_frame 不用 dec
                    self.codec = new_codec
                    # v3.40: 解码器就绪后立即再发一次 T_KF_REQ——确保 host 在
                    # viewer 解码器确认可用后才发关键帧，而非仅依赖配对时的
                    # 首次请求（可能因时序在 host 开始推流前就已处理完）。
                    if self.dec is not None and self.ch and self.ch.alive:
                        try:
                            self.ch.send(T_KF_REQ, b"")
                            debug(f"VIEW T_CODEC done, KF_REQ re-sent "
                                  f"(codec={new_codec}, dec={self.dec.name})")
                        except Exception:
                            pass
                    # v3.48: 编码协商/重连后再次同步大小写锁状态
                    try:
                        self._send_lock_state()
                    except Exception:
                        pass
                    dec_name = (self.dec.name if self.dec else "-")
                    hw_tag = ("硬解" if dec_name and any(
                        t in dec_name for t in ("cuvid", "_mf", "dav1d"))
                        else "软解")
                    cap_tag = ("DXGI" if cap == "dxgi" else
                               "GDI" if cap == "mss" else "")
                    self.on_status(f"编码 {new_codec.upper()} · 链路 "
                                   f"{'P2P直连' if self.link_mode == 'p2p' else '中继'}"
                                   f" · {mw}x{mh} · 解码 {dec_name}({hw_tag})"
                                   + (f" · 采集 {cap_tag}" if cap_tag else ""))
                except Exception as e:
                    self.on_status(f"编码协商失败：{e}")
            elif mtype == T_AUDIO:
                if self.audio_on:
                    if self.audio is None:
                        self.audio = AudioIO(on_status=self.on_status)
                    self.audio.play(data)
            elif mtype == T_CLIP:
                try:
                    pyperclip_copy(data.decode())
                except Exception:
                    pass
            elif mtype == T_FILE:
                self._file_chunk(data)
            elif mtype == T_DIR_REQ:
                # v3.18.5: 被控端发文件时请求浏览【主控端】目录 → 应答
                try:
                    path_text = data.decode("utf-8", "ignore").strip()
                except Exception:
                    path_text = ""
                self._reply_dir_list(path_text)
            elif mtype == T_DIR_REPLY:
                # v3.18.4: 对方目录列表应答 → 存入队列给"选择保存位置"对话框
                try:
                    o = json.loads(data.decode())
                    q = getattr(self, "_dir_reply_q", None)
                    if q is not None:
                        q.put(o)
                except Exception:
                    pass
            elif mtype == T_PULL_REPLY:
                # v3.18.3: 远程拖出已禁用——彻底忽略 reply，不做任何处理。
                # （对端现在也回空列表；即便收到旧端的非空 reply 也不触发拖出）
                if PULL_ENABLED:
                    # v3.6: 被控端返回光标下选中的文件 → 启动远程拖出。
                    # v3.17.2 修复：reply 是异步的，用户常常在 reply 到达前就已
                    # 开始拖动（网络延迟时必然如此）。旧版只在 MOUSEMOVE 超阈值
                    # 那一刻检查 _pull_armed，此时 reply 还没到 → 被误判成普通
                    # 拖拽，文件永远拖不出来。这里在 reply 到达时若发现左键仍
                    # 按住/已拖动，立即"补救"切换成远程拖出。
                    try:
                        o = json.loads(data.decode())
                        files = o.get("files") or []
                        if files:
                            self._drag_files = files
                            self._pull_armed = True
                            # v3.18.1: 仅当【确实拖动过】才启动远程拖出。
                            if self._dragging:
                                self._start_pull_drag()
                            else:
                                self.on_status(
                                    f"检测到 {len(files)} 个文件（按住拖动可发送到本地）")
                        else:
                            self._drag_files = []
                            self._pull_armed = False
                    except Exception:
                        pass
        # v3.12.4: 【关键】收消息线程退出绝不能置全局 alive=False！
        # _net 只是收包线程，recv 抖动/通道瞬断就会退出；旧版此处无条件
        # self.alive=False → 主画面循环立刻结束 → "配对成功0.1秒就断→
        # 反复重连"死循环。是否重连交给主循环判断。
        # v3.44: 记录退出状态，主循环据此在通道已死时立即重连，不再空等 20s。
        self._net_exited = True
        debug(f"_net thread exited (ch_alive="
              f"{self.ch.alive if self.ch else None}, dead="
              f"{getattr(self, '_net_dead', False)})")

    def _on_frame(self, data):
        seq, tiles = unpack_frame(data)
        # 并行解码所有 tile，再一次性合成 —— 1080P 全帧 510 个 tile
        # 单线程解码 20ms+，并行 5-8ms
        def decode_one(t):
            x, y, jpg = t
            tile = cv2.imdecode(np.frombuffer(jpg, np.uint8),
                                cv2.IMREAD_COLOR)
            return (x, y, tile) if tile is not None else None
        decoded = []
        if len(tiles) > 4:
            if not hasattr(self, "_dec_pool"):
                from concurrent.futures import ThreadPoolExecutor
                self._dec_pool = ThreadPoolExecutor(max_workers=4)
            for r in self._dec_pool.map(decode_one, tiles):
                if r:
                    decoded.append(r)
        else:
            for r in map(decode_one, tiles):
                if r:
                    decoded.append(r)
        if decoded:
            self._last_frame_t = time.time()   # v3.12: 看门狗
        with self.lock:
            for x, y, tile in decoded:
                h, w = tile.shape[:2]
                if self.screen is None or y + h > self.screen.shape[0] \
                        or x + w > self.screen.shape[1]:
                    nh = max(y + h,
                             self.screen.shape[0] if self.screen is not None else 0)
                    nw = max(x + w,
                             self.screen.shape[1] if self.screen is not None else 0)
                    new = np.zeros((nh, nw, 3), np.uint8)
                    if self.screen is not None:
                        new[:self.screen.shape[0], :self.screen.shape[1]] = self.screen
                    self.screen = new
                self.screen[y:y + h, x:x + w] = tile
                self._screen_seq = getattr(self, "_screen_seq", 0) + 1

    def _on_frame264(self, data):
        """H264 整帧：4seq | 4w | 4h | 4len | annexb，解码后替换 screen"""
        if len(data) < 14:
            return
        seq, w, h, n = struct.unpack(">IIHI", data[:14])
        h264 = data[14:14 + n]
        if self.dec is None:
            try:
                # v3.14: 兜底解码器按当前协商的 codec 建（默认 h264）
                self.dec = VideoDecoder(getattr(self, "dec_codec", "h264"))
            except Exception:
                return
        frame = self.dec.decode(h264)
        if frame is None:
            return                      # 关键帧前的 P 帧，忽略
        # v3.35: 诊断首帧显示延迟——配对到首次解码成功的耗时
        if not getattr(self, "_first_frame_logged", False):
            self._first_frame_logged = True
            debug(f"VIEW first frame decoded seq={seq} {w}x{h} "
                  f"last_frame_t={self._last_frame_t:.2f}")
        self._last_frame_t = time.time()   # v3.12: 看门狗
        with self.lock:
            if self.screen is None or self.screen.shape[:2] != frame.shape[:2]:
                self.screen = frame.copy()
            else:
                self.screen[:] = frame
            self._screen_seq = getattr(self, "_screen_seq", 0) + 1

    def _on_frame_desk(self, data):
        """v3.45: 自研 DC1 桌面差分帧——解码脏块并更新画布。"""
        dec = getattr(self, "dec", None)
        if dec is None or not isinstance(dec, DeskDecoder):
            dec = DeskDecoder()
            self.dec = dec
            self.dec_codec = CODEC_DESK
        frame = dec.decode(data)
        if frame is None:
            # v3.50: DC1 tile 字典未命中 → 立刻请求关键帧（重建两端字典）
            if getattr(dec, "need_key", False):
                dec.need_key = False
                try:
                    if self.ch and self.ch.alive:
                        self.ch.send(T_KF_REQ, b"")
                        debug("VIEW DC1 tile-cache miss -> KF_REQ")
                except Exception:
                    pass
            return
        if not getattr(self, "_first_frame_logged", False):
            self._first_frame_logged = True
            debug(f"VIEW first DC1 frame decoded seq={dec.seq} "
                  f"{frame.shape[1]}x{frame.shape[0]} "
                  f"last_frame_t={self._last_frame_t:.2f}")
        self._last_frame_t = time.time()
        with self.lock:
            self.screen = frame
            self._screen_seq = getattr(self, "_screen_seq", 0) + 1

    def _clip_loop(self):
        while self.alive and self.ch and self.ch.alive:
            time.sleep(0.6)
            try:
                s = pyperclip_paste()
                if s and s != self._last_clip:
                    self._last_clip = s
                    self.ch.send(T_CLIP, s.encode())
            except Exception:
                pass

    def _path_guard(self):
        """v3.52: P2P 路径健康探测（500ms 探测 / 2s 判死 / 快速回退中继）。
        移植原项目交互桌面会话期间的多路径探测与快速故障切换思路：
        中继 TCP 通道始终保活，因此死路径切换无需重新拨号配对。"""
        self._last_pong_t = time.time()
        while self.alive and self.link_mode == "p2p" and self.ch and self.ch.alive:
            try:
                self.ch.send(T_PING, struct.pack(">d", time.time()))
            except Exception:
                break
            time.sleep(PATH_PROBE_MS / 1000.0)
            if time.time() - getattr(self, "_last_pong_t", time.time()) > PATH_DEAD_SEC:
                self._fallback_to_relay("P2P 路径 2s 无响应")
                return

    def _fallback_to_relay(self, reason):
        """v3.52: P2P 死路径切回已保活的中继 TCP，并通知对端同步切换。"""
        old = self.ch
        relay = getattr(self, "_relay_ch", None)
        if not self.use_p2p or relay is None or not relay.alive:
            return False
        self.ch = relay
        self.use_p2p = False
        self.link_mode = "relay"
        try:
            relay.send(T_PATH_FALLBACK, b"\x01")
        except Exception:
            pass
        try:
            if old is not None and old is not relay:
                old.close()
        except Exception:
            pass
        self._last_rx = time.time()
        self.on_status(f"路径故障（{reason}）：已快速切回中继")
        debug(f"VIEW path fallback -> relay ({reason})")
        return True

    def cli_run(self, fn, timeout=25):
        """v3.52: 无窗口 CLI 单次会话：拨号→配对→fn(self)→清理。"""
        conn = plain = None
        try:
            self._state = "dialing"
            conn = dial(self.server, self.port, tries=2)
            plain = Chan(conn)
            hello = {"role": "view", "code": self.code,
                     "udp_port": self.udp_port}
            plain.send(T_HELLO, json.dumps(
                _hello_p2p_fields(self, hello)).encode())
            conn.settimeout(timeout)
            mt, _ = plain.recv()
            if mt != T_WELCOME:
                raise ConnectionError("配对失败：等不到对端 WELCOME")
            conn.settimeout(None)
            self.ch = Chan(conn, Crypto(self.code), priority=True)
            self._state = "paired"
            self._net_dead = False
            self._last_rx = time.time()
            threading.Thread(target=self._net, daemon=True).start()
            return fn(self)
        finally:
            self.alive = False
            if self.ch:
                self.ch.close()
            if plain is not None and plain is not self.ch:
                plain.close()

    def cli_exec(self, cmd, timeout=25):
        """v3.52: CLI/AI Agent 单次远程命令（需被控端 allow_exec=1）。"""
        self.ch.send(T_EXEC_REQ, cmd.encode("utf-8", "replace"))
        deadline = time.time() + timeout
        while time.time() < deadline and self.alive:
            try:
                mt, data = self._cli_q.get(timeout=0.1)
            except queue.Empty:
                continue
            if mt == T_EXEC_REPLY:
                return json.loads(data.decode())
        return {"rc": 124, "out": "", "err": "exec timeout"}

    def cli_shot(self, path, timeout=25):
        """v3.52: CLI/AI Agent 单次远程截屏并保存 PNG。"""
        self.ch.send(T_SHOT_REQ, b"")
        deadline = time.time() + timeout
        while time.time() < deadline and self.alive:
            try:
                mt, data = self._cli_q.get(timeout=0.1)
            except queue.Empty:
                continue
            if mt == T_SHOT_REPLY:
                with open(path, "wb") as f:
                    f.write(data)
                return True
            if mt == T_EXEC_REPLY:
                o = json.loads(data.decode())
                raise RuntimeError(o.get("err", "shot failed"))
        raise TimeoutError("shot timeout")

    def _heartbeat(self):
        while self.alive and self.ch and self.ch.alive:
            time.sleep(PING_SEC)
            # v3.44: P2P(UDP) 静默断流时 UdpChan 收不到 EOF、sendto 也不报错，
            # ch.alive 会一直保持 True；与 Host._loop_heartbeat 对称，超过
            # STALE_TIMEOUT 收不到任何对端数据即判定链路已断，主动关通道
            # 并触发主循环立即重连，避免画面冻结 20 秒才被看门狗发现。
            if time.time() - getattr(self, "_last_rx", time.time()) > STALE_TIMEOUT:
                debug("VIEW heartbeat stale -> close channel")
                self._net_dead = True
                if self.ch:
                    self.ch.close()
                break
            try:
                self.ch.send(T_PING, struct.pack(">d", time.time()))
            except Exception:
                break

    def _setup_drag_drop(self):
        """给 cv2 窗口开 WM_DROPFILES（拖文件传输）+ 把默认十字光标换成标准箭头。

        关键：所有 Win32 API 必须显式声明 argtypes/restype。64 位下 ctypes
        默认把参数和返回值当 32 位 int，HWND / 函数指针会被截断，子类化会
        静默失败——这正是老版本"改了光标却还是十字"的根因。
        """
        if sys.platform != "win32":
            return False
        try:
            u32 = ctypes.windll.user32
            sh32 = ctypes.windll.shell32
            # ---- 64 位安全的函数签名（缺一不可）----
            u32.LoadCursorW.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            u32.LoadCursorW.restype = ctypes.c_void_p
            u32.SetCursor.argtypes = [ctypes.c_void_p]
            u32.SetCursor.restype = ctypes.c_void_p
            u32.GetCursor.restype = ctypes.c_void_p
            u32.SetClassLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                             ctypes.c_void_p]
            u32.SetClassLongPtrW.restype = ctypes.c_void_p
            u32.GetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int]
            u32.GetWindowLongPtrW.restype = ctypes.c_void_p
            u32.CallWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                            ctypes.c_uint, ctypes.c_void_p,
                                            ctypes.c_void_p]
            u32.CallWindowProcW.restype = ctypes.c_ssize_t   # LRESULT 是 64 位
            u32.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                              ctypes.c_void_p]
            u32.SetWindowLongPtrW.restype = ctypes.c_void_p  # 返回旧 WndProc
            sh32.DragAcceptFiles.argtypes = [ctypes.c_void_p, ctypes.c_bool]
            sh32.DragQueryFileW.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                            ctypes.c_wchar_p, ctypes.c_uint]
            sh32.DragQueryFileW.restype = ctypes.c_uint
            sh32.DragFinish.argtypes = [ctypes.c_void_p]

            # cv2 中文标题会变 ANSI 乱码，按类名找 HighGUI 窗口
            hwnd = 0
            ENUMPROC = ctypes.WINFUNCTYPE(
                ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
            def enum_cb(h, lp):
                nonlocal hwnd
                cls = ctypes.create_unicode_buffer(64)
                u32.GetClassNameW(h, cls, 64)
                if cls.value == "Main HighGUI class" and u32.IsWindowVisible(h):
                    hwnd = h
                    return False  # 找到就停
                return True
            u32.EnumWindows(ENUMPROC(enum_cb), 0)
            if not hwnd:
                return False

            IDC_ARROW = 32512
            GCLP_HCURSOR = -12
            GWL_WNDPROC = -4
            WM_DROPFILES = 0x0233
            WM_SETCURSOR = 0x0020
            WM_MOUSEMOVE = 0x0200
            HTCLIENT = 1
            self._h_arrow = u32.LoadCursorW(None, IDC_ARROW)
            self._cursor_hwnd = hwnd
            self._drop_files = getattr(self, "_drop_files", [])

            # cv2 窗口是双层：顶层 "Main HighGUI class" + 子窗口 "HighGUI class"。
            # 鼠标和文件拖放都落在【子窗口】上——旧代码只对顶层 DragAcceptFiles，
            # 所以拖文件进画面根本收不到 WM_DROPFILES。必须两层都注册。
            kids = []
            ENUMCHILD = ctypes.WINFUNCTYPE(
                ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
            def child_cb(h, lp):
                cls = ctypes.create_unicode_buffer(64)
                u32.GetClassNameW(h, cls, 64)
                if cls.value == "HighGUI class":
                    kids.append(h)
                return True
            u32.EnumChildWindows(hwnd, ENUMCHILD(child_cb), 0)
            r = self._register_drop_targets(hwnd, kids)
            log(f"画面光标：箭头 {'OK' if r else 'FAIL'} "
                f"(top={hwnd}, children={len(kids)})；拖放入口已禁用")
            return r
        except Exception as e:
            log(f"drag-drop init fail: {e}")
            return False

    def _register_drop_targets(self, top, kids):
        """v3.18.2: 已禁用文件拖放入口——用户要求移除两端"拖文件到窗口即发送"。
        原因：WndProc 子类化 + DragAcceptFiles 在控件重建/HWND 复用时可能
        误截获其它程序的拖放消息，甚至触发堆损坏崩溃(0xc0000374)。
        现在只保留【改类光标为箭头】这一项（_patch_child_cursor 也会做），
        绝不 DragAcceptFiles、绝不 SetWindowLongPtrW 子类化。
        —— 以下原实现保留备查，但上面的提前返回使其不再执行。"""
        if sys.platform != "win32":
            return False
        # v3.18.2: 仅设光标，不做拖放/子类化
        try:
            u32 = ctypes.windll.user32
            u32.SetClassLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                             ctypes.c_void_p]
            u32.SetClassLongPtrW.restype = ctypes.c_void_p
            arrow = getattr(self, "_h_arrow", 0)
            if not arrow:
                u32.LoadCursorW.argtypes = [ctypes.c_void_p, ctypes.c_uint]
                u32.LoadCursorW.restype = ctypes.c_void_p
                arrow = u32.LoadCursorW(None, 32512)
                self._h_arrow = arrow
            for h in ([top] + list(kids)):
                u32.SetClassLongPtrW(h, -12, arrow)   # GCLP_HCURSOR
            self._cursor_hwnd = top
            self._cursor_ready = True
            return True
        except Exception:
            return False
        # ================= 以下为已禁用的原拖放实现（保留备查）=================
        try:
            u32 = ctypes.windll.user32
            sh32 = ctypes.windll.shell32
            u32.SetClassLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                             ctypes.c_void_p]
            u32.SetClassLongPtrW.restype = ctypes.c_void_p
            u32.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                              ctypes.c_void_p]
            u32.SetWindowLongPtrW.restype = ctypes.c_void_p
            u32.CallWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                            ctypes.c_uint, ctypes.c_void_p,
                                            ctypes.c_void_p]
            u32.CallWindowProcW.restype = ctypes.c_ssize_t
            u32.DefWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                           ctypes.c_void_p, ctypes.c_void_p]
            u32.DefWindowProcW.restype = ctypes.c_ssize_t
            u32.SetCursor.argtypes = [ctypes.c_void_p]
            u32.SetCursor.restype = ctypes.c_void_p
            sh32.DragAcceptFiles.argtypes = [ctypes.c_void_p, ctypes.c_bool]
            GCLP_HCURSOR = -12
            GWL_WNDPROC = -4
            WM_DROPFILES = 0x0233
            WM_SETCURSOR = 0x0020
            HTCLIENT = 1

            self._drop_files = getattr(self, "_drop_files", [])
            self._drop_hwnds = getattr(self, "_drop_hwnds", set())
            self._hook_hwnds = getattr(self, "_hook_hwnds", {})
            arrow = getattr(self, "_h_arrow", 0)
            if not arrow:
                u32.LoadCursorW.argtypes = [ctypes.c_void_p, ctypes.c_uint]
                u32.LoadCursorW.restype = ctypes.c_void_p
                arrow = u32.LoadCursorW(None, 32512)
                self._h_arrow = arrow

            windows = [top] + list(kids)
            # 图像子窗口（客户区=画面本身），用于把拖放屏幕坐标换算成图像坐标
            self._img_hwnd = kids[0] if kids else top
            for h in windows:
                u32.SetClassLongPtrW(h, GCLP_HCURSOR, arrow)

            # 回调对象只建一次，按 hwnd 从 _hook_hwnds 取各自原过程
            if not getattr(self, "_wndproc_cb", None):
                WNDPROCTYPE = ctypes.WINFUNCTYPE(
                    ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_uint,
                    ctypes.c_void_p, ctypes.c_void_p)

                def new_wndproc(h, msg, wp, lp):
                    try:
                        if msg == WM_DROPFILES:
                            self._collect_dropped_files(wp)
                            return 0
                        if msg == WM_SETCURSOR and (lp & 0xFFFF) == HTCLIENT:
                            u32.SetCursor(self._h_arrow)
                            return 1
                    except Exception:
                        pass
                    orig = self._hook_hwnds.get(h, 0)
                    if not orig:
                        return u32.DefWindowProcW(h, msg, wp, lp)
                    return u32.CallWindowProcW(orig, h, msg, wp, lp)

                self._wndproc_cb = WNDPROCTYPE(new_wndproc)   # 保住引用防 GC

            cb_val = ctypes.cast(self._wndproc_cb, ctypes.c_void_p).value
            for h in windows:
                if h not in self._drop_hwnds:
                    sh32.DragAcceptFiles(h, True)
                    self._drop_hwnds.add(h)
                if h in self._hook_hwnds:
                    continue
                orig = u32.SetWindowLongPtrW(h, GWL_WNDPROC, self._wndproc_cb)
                if not orig or orig == cb_val:
                    continue          # 拿不到原过程/拿到自己 → 跳过，防递归
                self._hook_hwnds[h] = orig

            self._wndproc_installed = bool(self._hook_hwnds)
            self._cursor_ready = True
            return self._wndproc_installed
        except Exception as e:
            log(f"register drop targets fail: {e}")
            return False

    def _collect_dropped_files(self, hdrop):
        """从 HDROP 提取所有文件路径，追加进 _drop_files 待发送队列。
        同时取拖放点屏幕坐标，换算成远程画面逻辑坐标，随文件一起发给对端，
        让对端把文件存到"鼠标下方那个文件夹窗口"。"""
        # 必须在 win32_dropped_files(内部 DragFinish) 之前取点
        pt = win32_drop_point(hdrop)
        if pt:
            try:
                import ctypes.wintypes as wt
                u32 = ctypes.windll.user32
                u32.ScreenToClient.argtypes = [
                    wt.HWND, ctypes.POINTER(wt.POINT)]
                u32.ScreenToClient.restype = ctypes.c_int
                pp = wt.POINT(pt[0], pt[1])
                u32.ScreenToClient(getattr(self, "_img_hwnd", 0) or 0,
                                   ctypes.byref(pp))
                scale = getattr(self, "scale", -1)
                if scale and scale > 0:
                    # 图像客户区坐标 → 被控端物理屏幕坐标
                    # v3.7: 乘 input_sx/sy 还原抓屏缩放
                    x0 = max(0, min(65535, round(pp.x / scale * self.input_sx)))
                    y0 = max(0, min(65535, round(pp.y / scale * self.input_sy)))
                    self._drop_pt = (x0, y0)
                    log(f"拖放点屏幕{pt}/客户区({pp.x},{pp.y}) → 远程{self._drop_pt}")
            except Exception as e:
                log(f"drop point calc fail: {e}")
        for path in win32_dropped_files(hdrop):
            self._drop_files.append(path)
            log(f"拖入文件：{path}")

    def _ensure_arrow_cursor(self):
        """主循环每帧调用：把鼠标指针修正为箭头。

        真正的修复在 _setup_drag_drop —— 改【子窗口】的类光标。这里做两件事：
        1) 限频重找窗口：cv2.resizeWindow 会重建子窗口，新子窗口的类光标
           仍是十字，必须重新改；首次 imshow 前调用也会在这里补上。
        2) 鼠标在窗口客户区内时 SetCursor 兜底，压住个别 cv2 版本在鼠标
           移动瞬间自己 SetCursor(十字) 的行为；移出窗口则不干预。
        """
        if sys.platform != "win32":
            return
        try:
            u32 = ctypes.windll.user32
            if not getattr(self, "_h_arrow", 0):
                u32.LoadCursorW.argtypes = [ctypes.c_void_p, ctypes.c_uint]
                u32.LoadCursorW.restype = ctypes.c_void_p
                self._h_arrow = u32.LoadCursorW(None, 32512)  # IDC_ARROW
            # 限频重建：窗口/子窗口被重建时重新打补丁
            # 只改子窗口类光标（安全幂等），绝不重装 WNDPROC 子类化——
            # 重复子类化会导致 CallWindowProcW 自递归 → 堆损坏崩溃
            now = time.time()
            if now - getattr(self, "_last_cursor_retry", 0) > 1.0:
                self._last_cursor_retry = now
                self._patch_child_cursor()
            # 鼠标在窗口内才兜底，避免干扰桌面其它程序
            hwnd = getattr(self, "_cursor_hwnd", 0)
            if not hwnd:
                return
            from ctypes import wintypes
            u32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
            pt = wintypes.POINT()
            u32.GetCursorPos(ctypes.byref(pt))
            # 用 GetWindowRect 判断（含边框，宽松一点无妨）
            rect = wintypes.RECT()
            u32.GetWindowRect.argtypes = [ctypes.c_void_p,
                                          ctypes.POINTER(wintypes.RECT)]
            u32.GetWindowRect(hwnd, ctypes.byref(rect))
            if rect.left <= pt.x <= rect.right and rect.top <= pt.y <= rect.bottom:
                u32.SetCursor.argtypes = [ctypes.c_void_p]
                u32.SetCursor.restype = ctypes.c_void_p
                u32.SetCursor(self._h_arrow)
        except Exception:
            pass

    def _patch_child_cursor(self):
        """给当前 HighGUI 顶层窗口的所有子窗口打箭头光标补丁。
        返回 True 表示找到并打上了窗口。"""
        if sys.platform != "win32":
            return False
        try:
            u32 = ctypes.windll.user32
            u32.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p,
                                          ctypes.c_int]
            u32.SetClassLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                             ctypes.c_void_p]
            u32.SetClassLongPtrW.restype = ctypes.c_void_p
            u32.IsWindowVisible.argtypes = [ctypes.c_void_p]
            top = 0
            ENUMPROC = ctypes.WINFUNCTYPE(
                ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
            def enum_cb(h, lp):
                nonlocal top
                cls = ctypes.create_unicode_buffer(64)
                u32.GetClassNameW(h, cls, 64)
                if cls.value == "Main HighGUI class" and u32.IsWindowVisible(h):
                    top = h
                    return False
                return True
            u32.EnumWindows(ENUMPROC(enum_cb), 0)
            if not top:
                return False
            kids = []
            ENUMCHILD = ctypes.WINFUNCTYPE(
                ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
            def child_cb(h, lp):
                cls = ctypes.create_unicode_buffer(64)
                u32.GetClassNameW(h, cls, 64)
                if cls.value == "HighGUI class":
                    kids.append(h)
                return True
            u32.EnumChildWindows(top, ENUMCHILD(child_cb), 0)
            arrow = getattr(self, "_h_arrow", 0)
            if not arrow:
                u32.LoadCursorW.argtypes = [ctypes.c_void_p, ctypes.c_uint]
                u32.LoadCursorW.restype = ctypes.c_void_p
                arrow = u32.LoadCursorW(None, 32512)
                self._h_arrow = arrow
            for h in kids:
                u32.SetClassLongPtrW(h, -12, arrow)   # GCLP_HCURSOR
            u32.SetClassLongPtrW(top, -12, arrow)
            self._cursor_hwnd = top
            # cv2.resizeWindow 会销毁旧子窗口、新建子窗口；新子窗口既不认
            # 箭头光标也不接收拖放。这里每秒幂等补注册（内部有 hwnd 去重，
            # 不会重复子类化导致崩溃）。
            self._register_drop_targets(top, kids)
            return bool(kids)
        except Exception:
            return False

    def _pump_dropped_files(self):
        """主循环每帧调用：把拖进来的文件发出去（支持文件夹）。
        v3.18.2: 拖放入口已移除，此队列恒空——直接返回，避免残留逻辑。"""
        return   # v3.18.2: 拖文件发送已禁用
        if not getattr(self, "_drop_files", None):
            return
        paths = self._drop_files[:]
        self._drop_files.clear()
        # 取拖放点快照并清空：一次拖放对应一次发送，避免影响下次普通发文件
        drop_pt = getattr(self, "_drop_pt", None)
        self._drop_pt = None
        if paths:
            threading.Thread(target=self.send_files, args=(paths,),
                             kwargs={"drop_pt": drop_pt},
                             daemon=True).start()

    def _gpu_resize(self, frame, size, interpolation):
        """v3.8: OpenCL 加速的缩放；失败/禁用时回退 CPU。"""
        if self.gpu_render and cv2 is not None:
            try:
                um = cv2.UMat(frame)
                out = cv2.resize(um, size, interpolation=interpolation).get()
                if out is not None and out.shape[:2] == (size[1], size[0]):
                    return out
            except Exception:
                pass
        return cv2.resize(frame, size, interpolation=interpolation)

    def _client_to_screen(self, x, y):
        """画面窗口客户区坐标 → 屏幕坐标（拖影/落点定位用）。"""
        if sys.platform != "win32":
            return int(x), int(y)
        try:
            import ctypes.wintypes as wt
            u32 = ctypes.windll.user32
            u32.ClientToScreen.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
            u32.ClientToScreen.restype = ctypes.c_int
            pt = wt.POINT(int(x), int(y))
            u32.ClientToScreen(getattr(self, "_img_hwnd", 0) or 0,
                               ctypes.byref(pt))
            return int(pt.x), int(pt.y)
        except Exception:
            return int(x), int(y)

    def _screen_to_client(self, sx, sy):
        """屏幕坐标 → 画面窗口客户区坐标（v3.25 拖拽轮询用）。"""
        if sys.platform != "win32":
            return int(sx), int(sy)
        try:
            import ctypes.wintypes as wt
            u32 = ctypes.windll.user32
            pt = wt.POINT(0, 0)
            u32.ClientToScreen.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
            u32.ClientToScreen(getattr(self, "_img_hwnd", 0) or 0,
                               ctypes.byref(pt))
            return int(sx - pt.x), int(sy - pt.y)
        except Exception:
            return int(sx), int(sy)

    def _start_drag_poll(self, start_phys_x, start_phys_y, base_sx=None, base_sy=None):
        """v3.25: 拖拽开始——起独立线程高频轮询物理鼠标位置。
        cv2 鼠标回调被显示循环(imshow阻塞)限制在~60Hz，拖影跟不上手；
        这里直接 GetCursorPos 每4ms采样，绕开消息泵，~250Hz。

        v3.33: start 改为传【物理坐标】(调用点的 x0,y0=已换算)，位移全程
        用屏幕物理像素——物理坐标 = startPhys + (当前屏幕-base)*input_sx。
        旧版把屏幕位移加进 client 再整体/scale，导致位移被放大 1/scale 倍
        （日志：屏幕移416、发出移458，比例1.10=1/0.907）→ 拉大就偏。
        base 仍由调用线程同刻采样。
        """
        if sys.platform != "win32" or getattr(self, "_drag_poll_thread", None):
            return
        self._drag_poll_stop.clear()
        def loop():
            import ctypes.wintypes as wt
            u32 = ctypes.windll.user32
            u32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
            base = [base_sx, base_sy]
            last_xy = None
            dbg_n = [0]
            while not self._drag_poll_stop.is_set() and self._dragging:
                try:
                    pt = wt.POINT()
                    u32.GetCursorPos(ctypes.byref(pt))
                    if base[0] is None:
                        base[0], base[1] = pt.x, pt.y
                    # v3.34: 屏幕位移 → 物理位移的正确换算（日志实测确认）：
                    #   物理位移 = 屏幕位移 / scale * input_sx
                    # 屏幕移动1px = client移动1px，client/scale=画面原始坐标，
                    # 再*input_sx=被控端物理坐标。
                    # v3.32错在除两次scale(起点也除)，v3.33错在零次；正确一次。
                    # 日志:屏幕移587→物理移647, 647/587=1.102=1/0.907。
                    sc = self.scale if self.scale > 0 else 1.0
                    x0 = max(0, min(65535, round(
                        start_phys_x + (pt.x - base[0]) / sc * self.input_sx)))
                    y0 = max(0, min(65535, round(
                        start_phys_y + (pt.y - base[1]) / sc * self.input_sy)))
                    if last_xy != (x0, y0):
                        last_xy = (x0, y0)
                        if dbg_n[0] == 0 or dbg_n[0] % 20 == 0:
                            debug(f"DRAG-MOVE screen=({pt.x},{pt.y}) "
                                  f"phys=({x0},{y0}) base=({base[0]},{base[1]})")
                        dbg_n[0] += 1
                        self.ch.send(T_MOUSE, struct.pack(
                            ">HHBB", x0, y0, MOUSE_MOVE, 1))
                except Exception:
                    pass
                self._drag_poll_stop.wait(0.004)   # ~250Hz，可中断
        self._drag_poll_thread = threading.Thread(target=loop, daemon=True)
        self._drag_poll_thread.start()

    def _stop_drag_poll(self):
        """v3.25: 拖拽结束——停高频轮询线程。"""
        self._drag_poll_stop.set()
        t = getattr(self, "_drag_poll_thread", None)
        if t is not None and t is not threading.current_thread():
            try:
                t.join(timeout=0.2)
            except Exception:
                pass
        self._drag_poll_thread = None

    def _start_pull_drag(self):
        """v3.17.2: 启动远程拖出（本地拖影），供 MOUSEMOVE 和
        PULL_REPLY 迟到补救两处复用。幂等——已在拖出中则直接返回。
        v3.18.3: 整套拖出机制已禁用，直接返回 False。"""
        if not PULL_ENABLED:
            return False
        if self._pull_dragging or not self._drag_files:
            return False
        try:
            # 优先用按住点；reply 迟到时 _lbtn_holding 已被 MOUSEMOVE 清掉，
            # 退回 _drag_start（普通拖拽分支记录过按下点），避免用 (0,0)
            # 在屏幕左上角抬起误触。
            if self._lbtn_holding:
                px, py = self._lbtn_holding[0], self._lbtn_holding[1]
            elif getattr(self, "_drag_start", None):
                px, py = self._drag_start
            else:
                px, py = 0, 0
            self.ch.send(T_MOUSE, struct.pack(">HHBB", px, py, MOUSE_UP, 0))
        except Exception:
            pass
        self._lbtn_holding = None
        self._last_lclick_t = 0.0
        self._dragging = False
        self._pull_dragging = True
        n = len(self._drag_files)
        label = (os.path.basename(self._drag_files[0])
                 if n == 1 else f"{n} 个文件")
        try:
            self._pull_ghost = DragGhost(f"📄 {label}")
        except Exception:
            self._pull_ghost = None
        self.on_status(f"远程拖出：{label} → 拖到本地文件夹松手")
        return True

    def _on_mouse(self, event, x, y, flags, param):
        if not self.ch:
            return
        # 初始 scale=-1，第一帧渲染前用户动鼠标 scale 还是负的，
        # 直接除以 -1 会让 pack 越界崩溃——全部鼠标消息因此丢失
        if self.scale <= 0:
            return
        # 钳位到协议允许的 0..65535 范围，防止 int 溢出崩溃
        # v3.7: 乘 input_sx/sy 把"传输画面坐标"还原成"被控端物理屏幕坐标"
        x0 = max(0, min(65535, round(x / self.scale * self.input_sx)))
        y0 = max(0, min(65535, round(y / self.scale * self.input_sy)))
        if event == cv2.EVENT_MOUSEMOVE:
            # 拖拽判定：左键按住移动时 flags 带 EVENT_FLAG_LBUTTON(=1)。
            # 一旦检测出移动超过阈值，立即补发 MOUSE_DOWN（在按下点），
            # 让被控端进入"按住左键"状态——否则后续 MOVE 只是移动光标，
            # 拖不动窗口/文件。
            if self._lbtn_holding is not None and (flags & cv2.EVENT_FLAG_LBUTTON):
                px, py, _ = self._lbtn_holding
                dx, dy = abs(x0 - px), abs(y0 - py)
                if dx + dy > 6:
                    self._lbtn_holding = None
                    self._last_lclick_t = 0.0
                    # v3.18.3: 远程拖出已禁用——超阈值一律走普通鼠标拖拽，
                    # 不再查文件/显示拖影（文件传输请用 📎 发文件按钮）。
                    if PULL_ENABLED and self._drag_files and self._pull_armed:
                        self._lbtn_holding = (px, py, 0.0)
                        self._start_pull_drag()
                    else:
                        # v3.16: MOUSE_DOWN 已在按下瞬间发出，这里只标记
                        # 拖拽状态即可，不再补发（补发会导致重复按下）。
                        self._dragging = True
                        self._drag_start = (px, py)
                        # v3.30: 起高频轮询。start_cx/cy(cv2当前客户区坐标)
                        # 与 base 屏幕坐标必须【同一刻】采样——否则线程启动
                        # 延迟期间鼠标已移动，光标跳回起点→选区涵盖一大片。
                        bsx = bsy = None
                        if sys.platform == "win32":
                            try:
                                import ctypes.wintypes as _wt
                                _pt = _wt.POINT()
                                ctypes.windll.user32.GetCursorPos.argtypes = [
                                    ctypes.POINTER(_wt.POINT)]
                                ctypes.windll.user32.GetCursorPos(
                                    ctypes.byref(_pt))
                                bsx, bsy = _pt.x, _pt.y
                            except Exception:
                                pass
                        # v3.33: 传物理坐标 x0/y0（=cv2/scale*input_sx），
                        # 与 MOUSE_DOWN 的 px/py 同一坐标系、同一起点。
                        self._start_drag_poll(x0, y0, bsx, bsy)
                        debug(f"DRAG-START cv2=({x},{y}) startPhys=({x0},{y0}) "
                              f"baseScreen=({bsx},{bsy}) scale={self.scale:.3f} "
                              f"inSx={self.input_sx:.3f}")
                        self.on_status(f"拖拽开始 @{px},{py}")
            now = time.time()
            gap = 0.008 if self._dragging else 0.016  # v3.13: 60Hz 更跟手
            if now - self._last_move < gap:
                return
            self._last_move = now
            if self._pull_dragging:
                # 远程拖出中：只移动本地拖影，鼠标事件不发去被控端
                if self._pull_ghost:
                    sx, sy = self._client_to_screen(x, y)
                    self._pull_ghost.move(sx, sy)
            elif not self._dragging:
                # v3.23: 拖拽中给 MOUSE_MOVE 带标记（第4字节=1），让被控端
                # 知道这是拖拽移动→持续高频抓帧。桌面图标/窗口拖影面积小，
                # 画面运动检测(阈值0.15)触发不了，不带标记会因帧率不足而
                # "慢慢爬"。普通移动仍发5字节，兼容旧被控端。
                # v3.25: 拖拽时的 MOUSE_MOVE 已由 _drag_poll 高频线程接管
                # （GetCursorPos 250Hz，绕开这里 cv2 消息泵的~60Hz限制），
                # 所以拖拽中不再从这里发，避免重复包；只在非拖拽时走 cv2。
                self.ch.send(T_MOUSE, struct.pack(">HHB", x0, y0, MOUSE_MOVE))
        elif event == cv2.EVENT_LBUTTONDOWN:
            # v3.6：按下时顺便问被控端"这个位置是不是选中的文件"，为拖出做准备。
            # 异步回复，不影响下面的单击/双击判定；节流避免每次点击都查。
            self._pull_armed = False
            self._drag_files = []
            # v3.18.3: 远程拖出已禁用——不再发 PULL_QUERY（既省一次往返，
            # 也杜绝"点文件就误触发送"的可能）。下面的 MOUSE_DOWN 透传照常。
            if PULL_ENABLED and self.ch:
                self._pull_query_sent = time.time()
                try:
                    self.ch.send(T_PULL_QUERY, struct.pack(">HH", x0, y0))
                except Exception:
                    pass
            # v3.16: 按下即时透传——不再挂起等双击确认（那让每次单击都
            # 慢 220ms）。DOWN 立刻发 MOUSE_DOWN，UP 立刻发 MOUSE_UP，
            # 双击交给被控端 Windows 原生判定：两次 down 的时间戳+坐标
            # 落在系统阈值(500ms/4px)内即判双击，用户真实节奏必然命中。
            now = time.time()
            self._lbtn_holding = (x0, y0, now)
            self._last_lclick_t = now
            self._last_lclick_xy = (x0, y0)
            debug(f"DRAG-DOWN cv2=({x},{y}) phys=({x0},{y0}) "
                  f"scale={self.scale:.3f} inSx={self.input_sx:.3f}")
            self.ch.send(T_MOUSE, struct.pack(
                ">HHBB", x0, y0, MOUSE_DOWN, 0))
        elif event == cv2.EVENT_LBUTTONDBLCLK:
            # OpenCV 双击时第二击发 DBLCLK(7) 而非 LBUTTONDOWN。透传模式下
            # 这里就是第二击的按下：发 MOUSE_DOWN，随后的 UP 发 MOUSE_UP，
            # 于是被控端收到 down-up-down-up，Windows 判为双击。
            self._lbtn_holding = (x0, y0, time.time())
            self.ch.send(T_MOUSE, struct.pack(
                ">HHBB", x0, y0, MOUSE_DOWN, 0))
        elif event == cv2.EVENT_LBUTTONUP:
            # v3.18.3: 远程拖出已禁用——_pull_dragging 恒为 False，
            # 这个分支不会进入；即便旧状态残留也强制清零，绝不发 T_PULL_FILE。
            if not PULL_ENABLED:
                self._pull_dragging = False
            # v3.6 远程拖出：松手 → 按屏幕落点定位本地目标文件夹 → 请求传文件
            if self._pull_dragging:
                self._pull_dragging = False
                files = self._drag_files[:]
                if self._pull_ghost:
                    self._pull_ghost.close()
                    self._pull_ghost = None
                self._drag_files = []
                self._pull_armed = False
                sx, sy = self._client_to_screen(x, y)
                target = explorer_path_at(sx, sy)   # 本地目标文件夹(能定位则精确存)
                # v3.17.3: 松手在【任意位置】都复制——不再要求必须落在
                # 文件夹窗口。能定位到文件夹就存那里；定位不到(桌面空白处、
                # 其它程序窗口、画面边缘等)就把 dx/dy 置 0，接收端回退到
                # 默认接收目录(桌面)。这样"拖出画面即复制"，符合直觉。
                if files:
                    if target:
                        self.on_status(
                            f"远程拖出 → {target}，开始传输 {len(files)} 个文件…")
                        dx, dy = sx, sy
                    else:
                        self.on_status(
                            f"远程拖出 → 默认目录(桌面)，传输 {len(files)} 个文件…")
                        dx, dy = 0, 0
                    try:
                        self.ch.send_json(T_PULL_FILE, {
                            "paths": files, "dx": dx, "dy": dy})
                    except Exception as e:
                        self.on_status(f"远程拖出请求失败：{e}")
                # 拖出手势不透传鼠标事件
            # 拖拽结束：发 MOUSE_UP，让被控端松开左键（完成拖放）
            elif self._dragging:
                self._dragging = False
                self._drag_start = None
                self._stop_drag_poll()   # v3.25: 停高频轮询
                debug(f"DRAG-UP cv2=({x},{y}) phys=({x0},{y0})")
                self.ch.send(T_MOUSE, struct.pack(">HHBB", x0, y0, MOUSE_UP, 0))
                self.on_status(f"拖拽结束 @{x0},{y0}")
            else:
                # v3.16: 普通单击/双击的 UP 即时透传——DOWN 已在按下时
                # 发出，这里补 UP 完成一次击。双击的第二击 UP 同理，
                # 两次 down-up 落在系统阈值内由被控端判为双击。
                self.ch.send(T_MOUSE, struct.pack(">HHBB", x0, y0, MOUSE_UP, 0))
            self._lbtn_holding = None
        elif event == cv2.EVENT_RBUTTONDOWN:
            self.ch.send(T_MOUSE, struct.pack(">HHBB", x0, y0, MOUSE_DOWN, 2))
        elif event == cv2.EVENT_RBUTTONUP:
            self.ch.send(T_MOUSE, struct.pack(">HHBB", x0, y0, MOUSE_UP, 2))
        elif event == cv2.EVENT_MBUTTONDOWN:
            self.ch.send(T_MOUSE, struct.pack(">HHBB", x0, y0, MOUSE_DOWN, 1))
        elif event == cv2.EVENT_MBUTTONUP:
            self.ch.send(T_MOUSE, struct.pack(">HHBB", x0, y0, MOUSE_UP, 1))
        elif event == cv2.EVENT_MOUSEWHEEL:
            # v3.17.4: cv2 把滚动【格数】放在 flags 高 16 位（实测：
            # pyautogui.scroll(3) → flags=3<<16=196608，向下滚=-3<<16）。
            # 旧代码写死 `1 if flags>0 else -1`，把任意格数压成 1 格 →
            # 远端永远只滚 1 格，滚 3 格只动 1 格 = 用户说的"滑得慢"。
            # 现在透传真实格数；被控端 pyautogui.scroll(delta) 会按格注入，
            # 手感与本地一致。单帧限幅 ±32 防止异常值。
            steps = flags >> 16
            if steps == 0:
                steps = 1 if flags > 0 else -1
            steps = max(-32, min(32, steps))
            self.ch.send(T_MOUSE,
                         struct.pack(">HHBBb", x0, y0, MOUSE_WHEEL, 0, steps))

    # Windows 上 cv2.waitKeyEx 对扩展键返回 (VK << 16)，低 16 位为 0。
    # 例：方向键上 = 0x26<<16 = 2490368，F1 = 0x70<<16 = 7340032。
    _VK_MAP = {
        0x08: "backspace", 0x09: "tab", 0x0D: "enter", 0x1B: "esc",
        0x20: "space", 0x21: "pageup", 0x22: "pagedown", 0x23: "end",
        0x24: "home", 0x25: "left", 0x26: "up", 0x27: "right", 0x28: "down",
        0x2D: "insert", 0x2E: "delete",
        0x30: "0", 0x31: "1", 0x32: "2", 0x33: "3", 0x34: "4",
        0x35: "5", 0x36: "6", 0x37: "7", 0x38: "8", 0x39: "9",
        0x41: "a", 0x42: "b", 0x43: "c", 0x44: "d", 0x45: "e",
        0x46: "f", 0x47: "g", 0x48: "h", 0x49: "i", 0x4A: "j",
        0x4B: "k", 0x4C: "l", 0x4D: "m", 0x4E: "n", 0x4F: "o",
        0x50: "p", 0x51: "q", 0x52: "r", 0x53: "s", 0x54: "t",
        0x55: "u", 0x56: "v", 0x57: "w", 0x58: "x", 0x59: "y", 0x5A: "z",
        0x60: "0", 0x61: "1", 0x62: "2", 0x63: "3", 0x64: "4",
        0x65: "5", 0x66: "6", 0x67: "7", 0x68: "8", 0x69: "9",
        0x6A: "add", 0x6B: "+", 0x6C: ",", 0x6D: "-", 0x6E: ".", 0x6F: "/",
        0x70: "f1", 0x71: "f2", 0x72: "f3", 0x73: "f4",
        0x74: "f5", 0x75: "f6", 0x76: "f7", 0x77: "f8",
        0x78: "f9", 0x79: "f10", 0x7A: "f11", 0x7B: "f12",
        # v3.16: 主键盘区标点键（OEM 虚拟键码 0xBA~0xDE）。
        # 之前这里完全没有——waitKeyEx 的 _handle_key 路径已废弃，
        # 所有按键改走 _poll_keys 物理轮询，标点因此永远发不出去。
        # 上档符号（: " < > ? ! @ # $ % ^ & * ( ) _ + ~ | {}）靠 Shift+这些
        # 物理键产生：轮询顺序保证 shift 先 down，被控端 keybd_event 按布局
        # 自动翻译成对应符号，无需逐一列举。
        0xBA: ";", 0xBB: "=", 0xBC: ",", 0xBD: "-", 0xBE: ".", 0xBF: "/",
        0xC0: "`", 0xDB: "[", 0xDC: "\\", 0xDD: "]", 0xDE: "'",
        # 组合键轮询用通用 VK（0x10/11/12），左右修饰键共用一个逻辑键，
        # 避免左右 Shift 各自发一遍 down/up 导致被控端修饰键状态错乱
        0x10: "shift", 0x11: "ctrl", 0x12: "alt",
    }
    # 控制字符 ASCII —— 与 Ctrl+字母(1..26) 区间重叠，必须优先处理
    _CTRL_ASCII = {8: "backspace", 9: "tab", 13: "enter", 27: "esc"}
    # 这些 VK 由 waitKeyEx 当作主控端本地快捷键消费，不转发到被控端。
    # 尤其 ESC：waitKeyEx 收到就 break，若轮询也发 esc down 却来不及发 up，
    # 被控端 ESC 会一直按住——必须跳过。
    _LOCAL_VKS = {0x1B}          # ESC = 退出主控端
    # v3.24: 按键重复参数——按住 KEY_REPEAT_DELAY 后开始，每 KEY_REPEAT_INTERVAL
    # 重发一次 keydown。贴合 Windows 默认手感（约500ms起、30ms间隔≈33字/秒）。
    KEY_REPEAT_DELAY = 0.45
    KEY_REPEAT_INTERVAL = 0.035
    # 轮询顺序：修饰键必须排在普通键前面。同一帧内若 Ctrl 和 Space 同时
    # 变为按下，必须先发 ctrl↓ 再发 space↓，否则被控端系统不认作 Ctrl+Space
    # （输入法切换失效）。松开时顺序无所谓，统一按这个顺序即可。
    _POLL_ORDER = ([(0x10, "shift"), (0x11, "ctrl"), (0x12, "alt"),
                    (0x14, "capslock"), (0x90, "numlock")]
                   + [(vk, k) for vk, k in _VK_MAP.items()
                      if vk not in (0x10, 0x11, 0x12)])

    def _send_lock_state(self):
        """v3.48: 把控制端 CapsLock/NumLock 开关态同步给被控端。
        锁定键是"按下即切换"而非按住状态，不能靠 T_KEY 的 down/up 表达。"""
        try:
            u32 = ctypes.windll.user32
            caps = 1 if (u32.GetKeyState(0x14) & 1) else 0
            num = 1 if (u32.GetKeyState(0x90) & 1) else 0
            self.ch.send(T_CAPS, bytes([caps, num]))
        except Exception:
            pass

    def _send_key(self, k):
        kb = k.encode()
        self.ch.send(T_KEY, struct.pack(">BB", 1, len(kb)) + kb)
        self.ch.send(T_KEY, struct.pack(">BB", 0, len(kb)) + kb)

    def _handle_key(self, k):
        # 1) 扩展键：waitKeyEx 返回 (VK << 16)
        if k > 0xFFFF:
            key = self._VK_MAP.get((k >> 16) & 0xFF)
            if key:
                self._send_key(key)
            return
        # 2) 控制字符 Enter/Tab/Backspace/Esc —— 必须在 Ctrl 区间之前
        if k in self._CTRL_ASCII:
            self._send_key(self._CTRL_ASCII[k])
            return
        # 3) Ctrl+字母（waitKeyEx 返回 1..26；8/9/13 已被上面拦截）
        if 1 <= k <= 26:
            self.ch.send_json(T_HOTKEY, {"mod": ["ctrl"], "key": chr(96 + k)})
            return
        # 4) 大写字母：pyautogui 不认 'A'，改用 shift + 小写
        if 65 <= k <= 90:
            self.ch.send_json(T_HOTKEY, {"mod": ["shift"], "key": chr(k + 32)})
            return
        # 5) 可打印 ASCII（小写字母/数字/标点）
        if 32 <= k < 127:
            self._send_key(chr(k))

    def _apply_win_title(self):
        """v3.16.2: 用 Win32 Unicode API 设置中文标题，绕开 cv2 的 ANSI 乱码。

        cv2.namedWindow 内部用 CreateWindowA + 当前代码页解释 UTF-8 字节，
        中文窗口名必然乱码（"路由之瘾远控软件" 显示成乱码）。所以内部窗口名
        用纯 ASCII（self.WIN），创建后按类名找到实际 HWND，用 SetWindowTextW
        直接写 Unicode 标题。每次 resizeWindow 可能重建 HWND，故主循环里
        低频重设；标题已正确则跳过，零开销无闪烁。
        """
        if sys.platform != "win32":
            return
        try:
            u32 = ctypes.windll.user32
            u32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
            u32.FindWindowW.restype = ctypes.c_void_p
            u32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p,
                                           ctypes.c_int]
            u32.SetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
            u32.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p,
                                          ctypes.c_int]
            u32.IsWindowVisible.argtypes = [ctypes.c_void_p]
            u32.IsWindowVisible.restype = ctypes.c_bool
            buf = ctypes.create_unicode_buffer(256)
            # 按类名找当前可见的 HighGUI 顶层窗口（cv2 只有一个画面窗口）
            hwnd = 0
            ENUMPROC = ctypes.WINFUNCTYPE(
                ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

            def cb(h, lp):
                nonlocal hwnd
                cls = ctypes.create_unicode_buffer(64)
                u32.GetClassNameW(h, cls, 64)
                if cls.value == "Main HighGUI class" and u32.IsWindowVisible(h):
                    hwnd = h
                    return False
                return True
            u32.EnumWindows(ENUMPROC(cb), 0)
            if not hwnd:
                return
            u32.GetWindowTextW(hwnd, buf, 256)
            if buf.value != self.WIN_TITLE:
                u32.SetWindowTextW(hwnd, self.WIN_TITLE)
        except Exception:
            pass                              # 改标题失败不影响远程功能

    @staticmethod
    def _cv2_is_foreground():
        """前台窗口是否是 OpenCV 显示窗口（按键只在该窗口聚焦时转发）。"""
        if sys.platform != "win32":
            return True
        u32 = ctypes.windll.user32
        try:
            u32.GetForegroundWindow.argtypes = []
            u32.GetForegroundWindow.restype = ctypes.c_void_p
            u32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            u32.GetAncestor.restype = ctypes.c_void_p
            u32.GetClassNameW.argtypes = [ctypes.c_void_p,
                                          ctypes.c_wchar_p, ctypes.c_int]
            fg = u32.GetForegroundWindow()
            if not fg:
                return False
            root = u32.GetAncestor(fg, 2) or fg   # GA_ROOT
            buf = ctypes.create_unicode_buffer(64)
            u32.GetClassNameW(root, buf, 64)
            return buf.value == "Main HighGUI class"
        except Exception:
            return True                      # 判断失败就放行，避免键全发不出

    def _poll_keys(self):
        """轮询物理键盘状态，按真实 down/up 转发到被控端。

        waitKeyEx 只能拿到"字符"，读不到修饰键的按住状态，所以 Ctrl+Space
        切输入法、Alt+Tab、Shift 中英切换这类组合键永远发不出去。
        GetAsyncKeyState 读的是物理键位状态，组合键自然成立：
          Ctrl 按下→发 ctrl down，Space 按下→发 space down，被控端保持
          ctrl 按住再收到 space，系统即切输入法。

        只在前台是显示窗口时转发（防止在别的窗口打字泄漏到远端）。
        但如果本窗口里有键还按着（sticky），即使 Alt+Tab 抢走了焦点，
        仍继续轮询——否则 key-up 发不出去，被控端修饰键会一直卡住。
        """
        if sys.platform != "win32" or not self.ch:
            return
        u32 = ctypes.windll.user32
        st = self._vk_down_state
        sticky = any(st.values())
        if not sticky and not self._cv2_is_foreground():
            if st:
                st.clear()
            return
        now = time.time()
        rs = self._vk_repeat_state
        for vk, key in self._POLL_ORDER:
            if vk in self._LOCAL_VKS:
                continue
            # v3.48: CapsLock/NumLock 是切换态，按下时同步锁定状态即可；
            # 不能发 T_KEY down/up（pyautogui 对 capslock 的 keyUp 行为
            # 不稳定，且按住重复会反复开关）
            if vk in (0x14, 0x90):
                held = bool(u32.GetAsyncKeyState(vk) & 0x8000)
                if held and not st.get(vk, False):
                    st[vk] = True
                    self._send_lock_state()
                elif not held:
                    st.pop(vk, None)
                continue
            held = bool(u32.GetAsyncKeyState(vk) & 0x8000)
            was = st.get(vk, False)
            if held != was:
                # 状态变化：正常发 down/up
                st[vk] = held
                if held:
                    # 修饰键不参与重复；其它键记下按下时刻，延迟后开始连发
                    if vk not in (0x10, 0x11, 0x12):
                        rs[vk] = [now, now]
                    else:
                        rs.pop(vk, None)
                else:
                    rs.pop(vk, None)
                try:
                    kb = key.encode()
                    self.ch.send(T_KEY,
                                 struct.pack(">BB", 1 if held else 0, len(kb)) + kb)
                except Exception:
                    pass
                continue
            # v3.24: 按住不放 → 模拟 Windows 按键重复。GetAsyncKeyState
            # 只给"按住"状态、拿不到系统的 WM_KEYDOWN repeat，必须自己重发
            # keydown，否则 BACKSPACE/DELETE 只能删一个字。
            if held and vk in rs:
                pressed, last_rep = rs[vk]
                if now - pressed >= self.KEY_REPEAT_DELAY and \
                        now - last_rep >= self.KEY_REPEAT_INTERVAL:
                    rs[vk][1] = now
                    try:
                        kb = key.encode()
                        self.ch.send(T_KEY,
                                     struct.pack(">BB", 1, len(kb)) + kb)
                    except Exception:
                        pass

    def run(self):
        # v3.12.2: 防止重连递归累积栈帧（长时间反复重连会栈溢出）
        self._run_depth = getattr(self, "_run_depth", 0) + 1
        if self._run_depth > 30:
            debug("reconnect depth limit reached, reset")
            self._run_depth = 1
        # v3.11: 配对重试循环。旧版配对超时直接抛异常→主控端崩溃退出，
        # 用户要手动重开试很多次。被控端本就在循环重连，主控端应对等重试：
        # 连上中继但等不到被控端时，关闭重连，而不是崩溃。
        wdata = None
        backoff = 1.0
        # v3.52: 多中继时先并发探测并按延迟择优
        if len(self.relay_pool.endpoints) > 1 and not getattr(
                self, "_relay_ranked", False):
            self._relay_ranked = True
            self.relay_pool.rank()
        while self.alive:
            conn = None
            try:
                self._state = "dialing"
                # v3.52: 逐个拨号，任一中继失败快速换下一个
                eps = list(self.relay_pool.endpoints)
                for ep in eps:
                    try:
                        self.on_status(f"连接 {ep[0]}:{ep[1]} …")
                        conn = dial(ep[0], ep[1], tries=1)
                        self.server, self.port = ep
                        self.relay_pool.active = ep
                        break
                    except OSError:
                        self.relay_pool.mark_dead(ep)
                if conn is None:
                    raise ConnectionError("全部中继不可达")
                plain = Chan(conn)
                hello = {"role": "view", "code": self.code,
                         "udp_port": self.udp_port}
                hello = _hello_p2p_fields(self, hello)   # v3.3: 携带全部候选端点
                plain.send(T_HELLO, json.dumps(hello).encode())
                self._state = "relay"
                self.on_status(f"已连接中继 {self.server}:{self.port}，等待被控端…")
                # v3.52: 优先级发送队列——控制/音频优先于画面
                self.ch = Chan(conn, Crypto(self.code), priority=True)
                self.ch.on_send = lambda n: setattr(self, "_bytes_up",
                                                     self._bytes_up + n)
                # 等 WELCOME 确认配对成功
                conn.settimeout(HELLO_TIMEOUT)
                mtype, wdata = plain.recv()    # 用 plain chan，不是加密 chan！
                if mtype != T_WELCOME:
                    if len(eps) > 1:
                        self.relay_pool.next_after((self.server, self.port))
                    raise ConnectionError("配对失败：等不到对端 WELCOME")
                conn.settimeout(None)
                break                          # 配对成功，进入画面循环
            except (socket.timeout, TimeoutError, ConnectionError, OSError) as e:
                self.on_status(f"等待被控端…（{backoff:.0f}s 后重试）")
                try:
                    if conn:
                        conn.close()
                except Exception:
                    pass
                self.ch = None
                # v3.17: 配对等待期间也要能响应悬浮面板点击——分段 sleep
                # 并泵送窗口消息，检测 clicked 则退出（不自动重连）。
                fp_wait = getattr(self, "float_panel", None)
                waited = 0.0
                while waited < backoff and self.alive:
                    step = min(0.05, backoff - waited)
                    time.sleep(step)
                    waited += step
                    if fp_wait is not None and fp_wait.clicked.is_set():
                        self._user_quit = True
                        self.alive = False
                        return
                backoff = min(backoff * 1.5, 5.0)
                continue
        if not self.alive:
            return
        self._state = "paired"
        self._first_frame_logged = False   # v3.35: 重连后重新记录首帧延迟
        self._last_kf_req_t = 0             # v3.40: 首帧重要关键帧限频
        debug(f"paired link={self.link_mode}")
        # P2P 打洞：成功后经中继双向确认再切通道（确认在 _try_p2p 内完成）
        self._try_p2p(wdata)
        # v3.52: P2P 路径 500ms 探测 / 2s 判死 → 快速切回保活的中继
        if self.use_p2p:
            threading.Thread(target=self._path_guard, daemon=True).start()
        # v3.12.1: 看门狗基线必须在【打洞完成后】设——打洞本身耗时数秒，
        # 且被控端也要打洞才推流。若在配对瞬间设基线，12s 会在对端还没
        # 开始推流时误触发重连，形成"每次重连都重新打洞→永远等不到帧"死循环。
        self._last_frame_t = time.time()
        self.ch.send(T_KF_REQ, b"")
        # v3.15: 连接建立即同步控制端画质偏好给被控端（未连接时改的设置生效）
        if self.quality_prefs:
            try:
                import json as _json
                self.ch.send(T_QUALITY_REQ,
                             _json.dumps(self.quality_prefs).encode())
                debug("quality prefs synced to host")
            except Exception:
                pass
        # v3.25: 重连时兜底清理可能残留的拖拽轮询线程（上次断开发生拖拽中）
        self._dragging = False
        self._stop_drag_poll()
        self.on_status(f"已连接，配对码 {self.code}")
        debug("KF_REQ sent, start threads")
        # v3.48: 会话建立即同步 CapsLock/NumLock，避免首次输入大小写错位
        try:
            self._send_lock_state()
        except Exception:
            pass
        # v3.43/v3.44: 接收线程状态与心跳基线（每轮会话重置）
        self._net_dead = False
        self._net_exited = False
        self._last_rx = time.time()
        for t in (self._net, self._heartbeat, self._clip_loop):
            threading.Thread(target=t, daemon=True).start()

        cv2.namedWindow(self.WIN, cv2.WINDOW_NORMAL)
        # v3.16.2: namedWindow 后立刻用 Unicode API 改成中文标题（绕开 cv2 乱码）
        self._apply_win_title()
        # 不再强制初始尺寸——第一帧到的时候会根据 scale 自动 resizeWindow
        cv2.setMouseCallback(self.WIN, self._on_mouse)
        # 启用文件拖放：WM_DROPFILES → 读文件路径 → send_file
        self._setup_drag_drop()
        waiting = np.zeros((480, 860, 3), np.uint8)
        cv2.putText(waiting, "waiting for screen...", (250, 250),
                    cv2.FONT_HERSHEY_SIMPLEX, 1, (120, 120, 120), 2)
        got = False
        last_title_fix = 0.0       # v3.16.2: 中文标题低频重设节流
        last_render_seq, last_render_scale = -1, -1.0
        waiting_shown = False
        while self.alive:
            with self.lock:
                seq = self._screen_seq
                screen = self.screen
            if screen is not None:
                if not got:
                    got = True
                    self.on_status("画面已建立（ESC 退出 / F7 刷新 / F8 换显示器）")
                # v3.46: 仅在真有新帧或缩放变化时才 copy+缩放+imshow。
                # 旧版每 8ms 无条件重绘，4K 静止画面单次 INTER_AREA 约
                # 14ms，等于白烧一整核；DC1 静止帧零带宽，这里同步归零。
                if (seq == last_render_seq and self._zoom_req == 0
                        and abs(self.scale - last_render_scale) < 0.01):
                    pass
                else:
                    with self.lock:
                        frame = self.screen.copy()
                    h, w = frame.shape[:2]
                    # 窗口默认 1:1 显示（最大清晰度），按 +/- 缩放，按 0 复位
                    if self.scale <= 0:
                        # 首次见到帧：尽量 1:1，太大就缩到屏幕能装下
                        sw = ctypes.windll.user32.GetSystemMetrics(0) \
                            if sys.platform == "win32" else 1920
                        sh = ctypes.windll.user32.GetSystemMetrics(1) \
                            if sys.platform == "win32" else 1080
                        # 留 100px 给标题栏/边框
                        self.scale = min(1.0, (sw - 60) / w, (sh - 100) / h)
                    # 用户滚轮手动缩放：+ 放大，- 缩小（每次 10%）
                    if self._zoom_req != 0:
                        self.scale = max(0.25, min(2.0,
                                                self.scale * (1 + self._zoom_req)))
                        self._zoom_req = 0
                    # v3.49: 降采样用 INTER_CUBIC 保住小字锐度（INTER_AREA
                    # 会把 4K→1080p 的文字边缘抹平；按需重绘后只在有变化帧
                    # 才付这 ~20ms 开销，静止帧零重绘）
                    show = frame if abs(self.scale - 1.0) < 0.01 else self._gpu_resize(
                        frame, (int(w * self.scale), int(h * self.scale)),
                        cv2.INTER_CUBIC if self.scale < 1.0 else cv2.INTER_LINEAR)
                    # 让 cv2 窗口自动匹配帧尺寸，否则 resizeWindow 的初始尺寸
                    # 会限制窗口太小看不到全部画面
                    if abs(self.scale - getattr(self, "_last_scale", -1)) > 0.01:
                        cv2.resizeWindow(self.WIN,
                                         int(w * self.scale), int(h * self.scale))
                        self._last_scale = self.scale
                    # v3.16: 按用户要求，远程画面窗口不再叠加显示网速/RTT。
                    # net_stats() 仍保留给主界面状态栏使用。
                    cv2.imshow(self.WIN, show)
                    last_render_seq, last_render_scale = seq, self.scale
            elif not waiting_shown:
                cv2.imshow(self.WIN, waiting)
                waiting_shown = True
            # v3.16.2: resizeWindow 可能重建 HWND 导致标题回退成 ASCII 内部名；
            # 每 2 秒检查一次，标题不符才用 SetWindowTextW 改回中文。
            if time.time() - last_title_fix > 2.0:
                self._apply_win_title()
                last_title_fix = time.time()
            # v3.12: 无帧看门狗——配对成功却长时间收不到画面（P2P假通、
            # 被控端卡住等），主动断开重连，不再永远停在 waiting for screen。
            NO_FRAME_TIMEOUT = 20.0   # 覆盖对端打洞(≤6s)+编码首帧的最坏情况
            # v3.43: TCP 硬断连已由 _net 确认，无需再等 20s 看门狗，
            # 立即结束本轮会话触发自动重连（通常 2s 内恢复）
            if (getattr(self, "_net_dead", False) or
                    (getattr(self, "_net_exited", False) and
                     (not self.ch or not self.ch.alive))):
                debug("VIEW net dead -> immediate reconnect")
                self.on_status("连接已中断，正在自动重连…")
                break
            if (self._last_frame_t and
                    time.time() - self._last_frame_t > NO_FRAME_TIMEOUT):
                debug(f"NO-FRAME watchdog fired ({NO_FRAME_TIMEOUT}s)")
                self.on_status("长时间无画面，正在自动重连…")
                break                      # 退出会话 → 结尾自动 run() 重连
            # v3.40 / v3.44: 关键帧丢失自愈——原版仅在 self.screen is None
            # 时触发，首帧之后会话中途断流（P2P 路径瞬断 / I 帧丢失）完全
            # 不会补发关键帧，只能干等 20s 看门狗。改为只要【超过 3 秒没有
            # 新帧】就重发 T_KF_REQ，覆盖首帧前与中途断流两种场景。
            if (self._last_frame_t and
                    time.time() - self._last_frame_t > 3.0):
                last_kf = getattr(self, "_last_kf_req_t", 0)
                if last_kf == 0 or time.time() - last_kf > 3.0:
                    self._last_kf_req_t = time.time()
                    try:
                        self.ch.send(T_KF_REQ, b"")
                        debug("VIEW re-requesting keyframe (no frame in 3s)")
                    except Exception:
                        pass
            # v3.22: 15ms→8ms——P2P下网络不是瓶颈，显示循环更快轮转，
            # 新帧和鼠标事件都能更早被处理；waitKeyEx无键返回-1，改小不漏键。
            k = cv2.waitKeyEx(8)
            # v3.17: 悬浮状态面板——点击面板=断开并返回控制界面。
            # WndProc 在主线程收到点击后置位（cv2.waitKeyEx 会泵送消息），
            # 这里检查并当作用户主动退出处理（不触发自动重连）。
            fp = getattr(self, "float_panel", None)
            if fp is not None:
                if fp.clicked.is_set():
                    self._user_quit = True
                    break
                # 每 0.5s 刷新面板状态：配对码 / RTT / 链路
                try:
                    now_t = time.time()
                    if now_t - getattr(self, "_fp_tick", 0) > 0.5:
                        self._fp_tick = now_t
                        if self._rtts:
                            rtt = sum(self._rtts) / len(self._rtts)
                            link = "P2P直连" if self.link_mode == "p2p" else "中继"
                            fp.set_text(f"路由之瘾 · {rtt:.0f}ms · {link}")
                        else:
                            fp.set_text("路由之瘾 · 连接中…")
                except Exception:
                    pass
            # v3.16: 旧的"挂起单击超时补发"已移除——DOWN/UP 现在即时透传，
            # 单击不再有 220ms 等待。
            # 组合键/输入法：轮询修饰键实时状态，变化时发独立 down/up，
            # 让被控端保持修饰键按下——Ctrl+Space 切输入法、Shift 中英切换
            # 都依赖修饰键的"按住"状态，waitKeyEx 完全感知不到，必须走这里。
            self._poll_keys()
            # 兜底修正鼠标指针为箭头（cv2 默认十字）+ 处理拖进来的文件
            self._ensure_arrow_cursor()
            self._pump_dropped_files()
            if k == 27:
                self._user_quit = True
                break
            try:
                if cv2.getWindowProperty(self.WIN, cv2.WND_PROP_VISIBLE) < 1:
                    self._user_quit = True
                    break
            except cv2.error:
                self._user_quit = True
                break
            if k == 118:
                self.ch.send(T_KF_REQ, b"")
            elif k == 119:
                self.ch.send(T_MONITOR, struct.pack("B", random.randint(1, 2)))
            elif k == ord("+") or k == ord("="):       # 放大
                self._zoom_req = 0.15
            elif k == ord("-") or k == ord("_"):       # 缩小
                self._zoom_req = -0.15
            elif k == ord("0"):                        # 重置 1:1
                self.scale = 1.0
            # 普通按键不在 waitKeyEx 里转发——已改为 _poll_keys 轮询物理键位，
            # 只有轮询才能拿到修饰键按住状态（组合键/输入法必需）。
            # 上面 ESC/F5/F6/+/-/0 是主控端本地快捷键，仍由 waitKeyEx 消费。
        self._state = "idle"
        # v3.12.2: 记录会话结束的确切原因，便于定位
        debug(f"loop exit: alive={self.alive} ch_alive="
              f"{self.ch.alive if self.ch else None} user_quit={self._user_quit} "
              f"last_frame_ago={time.time() - self._last_frame_t:.1f}s "
              f"screen={self.screen is not None}")
        try:
            if self.ch:
                self.ch.close()
        except Exception:
            pass
        # v3.14: P2P 切换保留的老中继通道，会话结束统一关闭
        rc = getattr(self, "_relay_ch", None)
        if rc and rc is not self.ch:
            try:
                rc.close()
            except Exception:
                pass
        self._relay_ch = None
        if self.dec:
            self.dec.close()
        if self.audio:
            self.audio.stop()
        try:
            cv2.destroyWindow(self.WIN)
        except Exception:
            pass
        if self._user_quit:
            # 用户主动 ESC/关窗退出 → 真正结束
            self.alive = False
            self.on_status("已断开")
            if self.on_exit:
                self.on_exit()
        else:
            # v3.12: 无帧看门狗/链路断触发 → 自动重连（无需手动重开）
            self.on_status("画面中断，正在自动重连…")
            debug("session ended without user quit -> reconnect")
            if self.alive:
                time.sleep(RECONNECT_GAP)
                return self.run()


# ========================= 剪贴板（无窗口调用） =========================
if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _u32 = ctypes.windll.user32
    _k32 = ctypes.windll.kernel32
    _u32.OpenClipboard.argtypes = [wintypes.HWND]
    _u32.CloseClipboard.argtypes = []
    _u32.EmptyClipboard.argtypes = []
    _u32.GetClipboardData.argtypes = [wintypes.UINT]
    _u32.GetClipboardData.restype = wintypes.HANDLE
    _u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    _u32.SetClipboardData.restype = wintypes.HANDLE
    _u32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    _k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    _k32.GlobalLock.restype = wintypes.LPVOID
    _k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    _k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    _k32.GlobalAlloc.restype = wintypes.HGLOBAL
    _CF_UNICODETEXT = 13
    _GMEM_MOVEABLE = 0x0002
    _cb_owner = None          # 避免 OpenClipboard 竞态

    def pyperclip_copy(text):
        """写剪贴板，零外部进程、零窗口"""
        global _cb_owner
        if not _u32.OpenClipboard(None):
            return
        try:
            _u32.EmptyClipboard()
            data = text.encode("utf-16le") + b"\x00\x00"
            h = _k32.GlobalAlloc(_GMEM_MOVEABLE, len(data))
            if not h:
                return
            p = _k32.GlobalLock(h)
            ctypes.memmove(p, data, len(data))
            _k32.GlobalUnlock(h)
            _u32.SetClipboardData(_CF_UNICODETEXT, h)
        finally:
            _u32.CloseClipboard()

    def pyperclip_paste():
        """读剪贴板，零外部进程、零窗口"""
        if not _u32.IsClipboardFormatAvailable(_CF_UNICODETEXT):
            return ""
        if not _u32.OpenClipboard(None):
            return ""
        try:
            h = _u32.GetClipboardData(_CF_UNICODETEXT)
            if not h:
                return ""
            p = _k32.GlobalLock(h)
            if not p:
                return ""
            try:
                return ctypes.wstring_at(p).rstrip("\x00")
            finally:
                _k32.GlobalUnlock(h)
        finally:
            _u32.CloseClipboard()

else:                                    # 非 Windows 回退到 shell
    def pyperclip_copy(text):
        pass

    def pyperclip_paste():
        return ""


# ========================= 中继 =========================
class Relay:
    def __init__(self, port, on_log=log):
        self.port, self.on_log = port, on_log
        self.sessions = {}
        # v3.53: Mesh 组播成员（role='mesh' 的连接按 code 分组，与 host/view 隔离）
        self.mesh_groups = {}
        self.lock = threading.Lock()
        self.alive = True
        self.srv = None
        self.stun_sock = None

    def _stun_serve_one(self, port):
        """在单个 UDP 端口回射 STUN（v3.20 拆出，供多端口复用）。"""
        u = None
        try:
            u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            u.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            u.bind(("0.0.0.0", port))
            if port == self.port:
                self.stun_sock = u   # 主端口保留引用（兼容旧关闭逻辑）
            self.on_log(f"[server] STUN 监听 UDP {port}")
        except Exception as e:
            self.on_log(f"[server] STUN {port} 绑定失败：{e}")
            return
        while self.alive:
            try:
                data, addr = u.recvfrom(512)
                stun_reply(u, data, addr)
            except Exception:
                break
        try:
            u.close()
        except Exception:
            pass

    def _stun_server(self):
        """UDP STUN：v3.20 在 [port, port+STUN_PORT_SPAN] 每个端口都回射，
        供客户端做 nps 式多端口探测推断 NAT 端口增量。
        主端口沿用 self.port；额外端口绑定失败（未放行）不影响主端口。"""
        for off in range(STUN_PORT_SPAN + 1):
            threading.Thread(target=self._stun_serve_one,
                             args=(self.port + off,), daemon=True).start()

    def run(self):
        threading.Thread(target=self._stun_server, daemon=True).start()
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("0.0.0.0", self.port))
        self.srv.listen(16)
        self.on_log(f"[server] 中继已启动 0.0.0.0:{self.port}（TCP+UDP STUN）")
        # v3.52: 周期性会话状态日志，便于判断"配对后是否真的在转发"
        def stat_loop():
            while self.alive:
                time.sleep(60)
                with self.lock:
                    n = len(self.sessions)
                    roles = sum(len(s) for s in self.sessions.values())
                    mg = sum(len(g) for g in self.mesh_groups.values())
                self.on_log(f"[STAT] 活跃会话 {n} 组 / {roles} 条连接"
                            + (f" / Mesh {mg} 节点" if mg else ""))
        threading.Thread(target=stat_loop, daemon=True).start()
        while self.alive:
            try:
                c, a = self.srv.accept()
                c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                break
            threading.Thread(target=self._handle, args=(c, a), daemon=True).start()

    def stop(self):
        self.alive = False
        try:
            self.srv.close()
        except Exception:
            pass
        try:
            self.stun_sock.close()
        except Exception:
            pass

    def _mesh_handle(self, ch, conn, addr, group, hello):
        """v3.53: Mesh 组 discovers + WireGuard 密文兜底转发（DERP-lite）。
        * T_MESH_HELLO：登记 pub/hello，新节点收同组已有身份，老节点收新身份
        * T_MESH_PKT：前 32B 为目标 pub，定向转发；未知目标则同组广播
        """
        pub = str(hello.get("pub", "") or "").lower()
        with self.lock:
            members = self.mesh_groups.setdefault(group, {})
            if len(members) >= 64 and conn not in members:
                self.on_log(f"[mesh!] 组 {group} 已达 64 节点上限，拒绝 {addr[0]}")
                return
            members[conn] = {"pub": pub, "hello": None, "ch": ch}
            old_hellos = [m["hello"] for c, m in members.items()
                          if c is not conn and m["hello"]]
        self.on_log(f"[mesh+] {addr[0]} 组={group} pub={pub[:12] or '?'} "
                    f"节点={len(members)}")
        try:
            for raw in old_hellos:
                try:
                    ch.send(T_MESH_HELLO, raw)
                except Exception:
                    pass
            conn.settimeout(1.0)
            while self.alive:
                try:
                    mtype, data = ch.recv(timeout=1.0)
                except socket.timeout:
                    continue
                if mtype == T_MESH_HELLO:
                    try:
                        p = str(json.loads(data.decode()).get("pub", "")).lower()
                    except Exception:
                        p = ""
                    if p:
                        with self.lock:
                            cur = self.mesh_groups.get(group, {}).get(conn)
                            if cur is not None:
                                cur["pub"] = p
                                cur["hello"] = data
                    with self.lock:
                        targets = [m["ch"] for c, m in
                                   self.mesh_groups.get(group, {}).items()
                                   if c is not conn]
                    for c in targets:
                        try:
                            c.send(T_MESH_HELLO, data)
                        except Exception:
                            pass
                elif mtype == T_MESH_PKT and len(data) > 32:
                    target_pub = data[:32].hex()
                    with self.lock:
                        g = self.mesh_groups.get(group, {})
                        exact = [m["ch"] for c, m in g.items()
                                 if c is not conn and m["pub"] == target_pub]
                        targets = exact if exact else [
                            m["ch"] for c, m in g.items() if c is not conn]
                    for c in targets:
                        try:
                            c.send(T_MESH_PKT, data)
                        except Exception:
                            pass
                elif mtype == T_PING:
                    ch.send(T_PONG, data)
        except Exception as e:
            self.on_log(f"[mesh!] {addr[0]} 组={group} 异常："
                        f"{type(e).__name__}: {str(e)[:60]}")
        finally:
            with self.lock:
                g = self.mesh_groups.get(group)
                if g is not None:
                    g.pop(conn, None)
                    if not g:
                        self.mesh_groups.pop(group, None)
                    left = len(g)
                else:
                    left = 0
            self.on_log(f"[mesh-] {addr[0]} 组={group} 离开，剩余 {left} 节点")

    def _handle(self, conn, addr):
        role = code = None
        try:
            ch = Chan(conn)
            mtype, data = ch.recv()
            if mtype != T_HELLO:
                return
            hello = json.loads(data.decode())
            role, code = hello["role"], hello["code"]
            # v3.53: Mesh 节点走独立控制/转发平面，与 host/view 会话完全隔离
            if role == "mesh":
                self._mesh_handle(ch, conn, addr, str(code), hello)
                return
            udp_port = int(hello.get("udp_port", 0))
            # v3.3：主端点 + 全部候选（含 TCP 源 IP 兜底），一起交给对端打洞
            my_ep = make_relay_ep(hello, addr[0])
            with self.lock:
                s = self.sessions.setdefault(code, {})
                old = s.get(role)              # 同角色重连：先踢掉旧连接
                if old and old is not ch:
                    try:
                        old.conn.shutdown(socket.SHUT_RDWR)
                    except Exception:
                        pass
                    try:
                        old.close()
                    except Exception:
                        pass
                s[role] = ch
                s[role + "_ep"] = my_ep
            self.on_log(f"[+] {addr[0]} {role} code={code} udp={udp_port}")
            # 配对齐了就互相通知对方（加密通道已建立），并交换 P2P 端点
            with self.lock:
                other = "view" if role == "host" else "host"
                peer = s.get(other)
                peer_ep = s.get(other + "_ep", {"ip": "", "port": 0})
            if peer:
                # 各自收到「对方」的端点：当前 role 拿 peer_ep，peer 拿 my_ep
                ch.send(T_WELCOME, json.dumps(peer_ep).encode())
                peer.send(T_WELCOME, json.dumps(my_ep).encode())
                self.on_log(f"[ICE] 交换端点 code={code}")
            # v3.12.5: 保持 1 秒轮询以便及时感知断线；大帧的健壮性由
            # Chan._recvn 内部的超时续读保证（见 _recvn），不靠这里加长。
            conn.settimeout(1.0)
            while True:
                try:
                    mtype, data = ch.recv(timeout=1.0)
                except socket.timeout:
                    continue
                with self.lock:
                    target = s.get("view" if role == "host" else "host")
                if target:
                    target.send(mtype, data)
        except Exception as e:
            # v3.43: 记录中继侧异常类型，用于区分"客户端主动断开"与
            # "中继转发异常踢人"，避免再见黑屏时无从定位
            self.on_log(f"[!] {addr[0]} {role or '?'} 中继异常："
                        f"{type(e).__name__}: {str(e)[:80]}")
        finally:
            # 一方断开，把另一方也踢掉，让对端能感知并走重连逻辑。
            # 【关键修复】只有"自己仍是该角色当前连接"时才算真正断线。
            # 被控端重连会新建连接覆盖 sessions[code][role]，此时旧连接的
            # _handle 线程才走到 finally；若仍去 s.get(对端) 踢人，就会把
            # 刚重连上来的控制端踢下线——表现为"断开后重连不上，必须重启
            # 被控端"。旧连接退出只关自己，绝不碰会话和对端。
            peer_ch = None
            if role and code and role != "mesh":
                with self.lock:
                    s = self.sessions.get(code)
                    is_current = bool(s and s.get(role) is ch)
                    if is_current:
                        s.pop(role)
                        peer_ch = s.get("view" if role == "host" else "host")
                self.on_log(f"[-] {addr[0]} {role} 离开 code={code}"
                            + ("" if is_current else "（旧连接，已忽略）"))
            if peer_ch:
                try:
                    peer_ch.conn.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                try:
                    peer_ch.close()
                except Exception:
                    pass
            try:
                conn.close()
            except Exception:
                pass


# ========================= 图形界面 =========================
def cfg_path():
    base = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) \
        else os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, "remote.cfg")


def _cfg_read():
    """v3.52: 读取完整 cfg（含 UI 未展示的扩展项，如 relays/allow_exec/privacy）。"""
    try:
        with open(cfg_path(), encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _cfg_update(**kw):
    """v3.52: 合并写回 cfg，不覆盖既有键（供 CLI 与 UI 共用）。"""
    try:
        d = _cfg_read()
        d.update(kw)
        with open(cfg_path(), "w", encoding="utf-8") as f:
            json.dump(d, f)
        return True
    except Exception:
        return False


# ---- 开机自启（写注册表 Run 键，不需要管理员）----
AUTORUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTORUN_NAME = "RemoteDesktop"


def _autorun_cmd():
    """生成自启命令行 —— 自启时默认以'被控端'角色启动（最常见场景）"""
    if getattr(sys, "frozen", False):
        # 打包后：sys.executable 就是 remote.exe 本体
        return f'"{sys.executable}" --autostart-host'
    # 源码运行：pythonw.exe 才不会弹黑窗
    exe = sys.executable.replace("python.exe", "pythonw.exe")
    return f'"{exe}" "{os.path.abspath(__file__)}" --autostart-host'


def autorun_is_enabled():
    try:
        import winreg
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTORUN_KEY,
                           0, winreg.KEY_READ)
        try:
            winreg.QueryValueEx(k, AUTORUN_NAME)
            return True
        except FileNotFoundError:
            return False
        finally:
            winreg.CloseKey(k)
    except Exception:
        return False


def autorun_set(enabled):
    """写/删注册表 Run 键。返回 (ok, msg)"""
    try:
        import winreg
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTORUN_KEY,
                           0, winreg.KEY_SET_VALUE)
        try:
            if enabled:
                winreg.SetValueEx(k, AUTORUN_NAME, 0,
                                  winreg.REG_SZ, _autorun_cmd())
            else:
                try:
                    winreg.DeleteValue(k, AUTORUN_NAME)
                except FileNotFoundError:
                    pass
            return True, ""
        finally:
            winreg.CloseKey(k)
    except Exception as e:
        return False, str(e)


class App:
    """单端 GUI。role: 'host'（被控端）/ 'view'（主控端）/ 'relay'（中继）/ None（三合一完整版）
    UI 风格：CrossDesk 浅色现代风（白底 + 品牌蓝 #3564e3 + 圆角卡片）。
    参考 F:/CrossDesk/crossdesk/apps/desktop/src/gui/ui 的 common.slint /
    ui_surface.slint 配色体系。仅改视觉，功能逻辑与控件引用不变。"""
    # CrossDesk 浅色配色（对齐 common.slint: ControlStyle/ButtonStyle/UiSurface）
    BG     = "#f4f6fa"   # 窗口底色（浅灰蓝）
    CARD   = "#ffffff"   # 卡片表面（纯白）
    CARD2  = "#eef2f8"   # 卡片内嵌表面（浅蓝灰 ControlStyle.surface）
    LINE   = "#d7dfe9"   # 描边（UiSurface.edge）
    FG     = "#1f2733"   # 主文字（近黑 SecondaryButton 文字 #303f55）
    DIM    = "#697586"   # 次文字
    ACC    = "#3564e3"   # CrossDesk 品牌蓝（PrimaryButton 底色）
    ACC_H  = "#4574f0"   # hover
    ACC_P  = "#254cc0"   # pressed
    GRN    = "#1a9e5c"
    ORG    = "#d98324"
    RED    = "#d64545"
    FONT   = "Microsoft YaHei UI"

    def __init__(self, role=None):
        """role: 'host'=被控端专用 / 'view'=主控端专用 / 'relay' / None=三合一"""
        import tkinter as tk
        from tkinter import messagebox, ttk, font as tkfont
        self.tk, self.messagebox, self.ttk, self.tkfont = \
            tk, messagebox, ttk, tkfont
        self.role = role
        titles = {"host": "CrossDesk · 被控端",
                  "view": "CrossDesk · 主控端",
                  "relay": "CrossDesk · 中继服务器",
                  None: "CrossDesk · 远程控制"}
        self.root = tk.Tk()
        self.root.title(titles.get(role, titles[None]))
        self.root.configure(bg=self.BG)
        # v3.53.4: 主控/被控窗口支持自由拉大拉小，并给出最小可读尺寸
        self.root.resizable(True, True)
        self.root.minsize(420, 360)
        try:
            self.root.iconbitmap(default="")  # 避免某些系统默认图标
        except Exception:
            pass
        st = ttk.Style(self.root)
        st.theme_use("clam")
        # CrossDesk 浅色控件：输入框 / 下拉框都用浅底深字
        st.configure("TEntry", fieldbackground=self.CARD, foreground=self.FG,
                     insertcolor=self.ACC, bordercolor=self.LINE,
                     lightcolor=self.LINE, darkcolor=self.LINE, padding=6)
        st.configure("TCombobox", fieldbackground=self.CARD2, foreground=self.FG,
                     background=self.CARD2, arrowcolor=self.FG,
                     bordercolor=self.LINE, lightcolor=self.CARD2,
                     darkcolor=self.CARD2, padding=4)
        st.map("TCombobox", fieldbackground=[("readonly", self.CARD2)],
               foreground=[("readonly", self.FG)])
        self.relay = self.host = self.viewer = None
        self._build()
        self._load_cfg()
        # v3.40: 启动即保存角色到 cfg——用户改名 exe 后首次运行就记住角色，
        # 之后 _gui_role() 优先从 cfg 读取，不再依赖文件名
        self._save_cfg()
        self.root.protocol("WM_DELETE_WINDOW", self._quit)
        # 按内容自适应窗口高度（避免日志框被挤出可视区），再居中
        if role == "host":
            self._center(460)
        elif role == "view":
            self._center(520)
        elif role:
            self._center(520)
        else:
            self._center(560)
        # 被控端：UI 建好后延迟 400ms 自动启动 host（用户看到的是
        # "已连接/等待配对"的状态，不用点按钮）
        if role == "host":
            self.root.after(400, self._autostart_host_ui)

    def _center(self, w, h=None):
        # v3.37: 宽高按内容自适应；v3.53.4: 恢复上次用户拉大的尺寸，
        # 允许自由缩放且不超出屏幕范围。
        self.root.update_idletasks()
        rw = self.root.winfo_reqwidth() + 32
        rh = self.root.winfo_reqheight() + 28
        saved = _cfg_read()
        try:
            sw, sh = int(saved.get("ui_w", 0)), int(saved.get("ui_h", 0))
        except Exception:
            sw = sh = 0
        max_w = max(420, self.root.winfo_screenwidth() - 40)
        max_h = max(360, self.root.winfo_screenheight() - 80)
        w = min(max(w, rw, sw), max_w)
        h = min(max(rh, h or 0, sh), max_h)
        self._win_w, self._win_h = w, h   # 基准尺寸，供展开卡片时兜底
        x = max(0, (self.root.winfo_screenwidth() - w) // 2)
        y = max(0, (self.root.winfo_screenheight() - h) // 3)
        self.root.geometry(f"{w}x{h}+{x}+{y}")

    def _autosize(self):
        """v3.53.4: 只在内容超出当前窗口时扩大，不再强行回缩
        ——用户手动拉大/拉小窗口后，展开折叠卡片不会覆盖其尺寸。"""
        try:
            self.root.update_idletasks()
            cw, ch = self.root.winfo_width(), self.root.winfo_height()
            need_w = max(getattr(self, "_win_w", 0),
                         self.root.winfo_reqwidth() + 32)
            need_h = max(getattr(self, "_win_h", 0),
                         self.root.winfo_reqheight() + 28)
            if need_w > cw or need_h > ch:
                x, y = self.root.winfo_x(), self.root.winfo_y()
                self.root.geometry(f"{max(cw, need_w)}x{max(ch, need_h)}+{x}+{y}")
        except Exception:
            pass

    def _pill(self, parent, text, cmd, color):
        b = self.tk.Label(parent, text=text, bg=color, fg="#fff",
                          font=(self.FONT, 11, "bold"), cursor="hand2",
                          padx=18, pady=14, justify="center")
        b.bind("<Button-1>", lambda e: cmd())
        b.bind("<Enter>", lambda e: b.config(bg=self._shade(color, 1.15)))
        b.bind("<Leave>", lambda e: b.config(bg=color))
        return b

    @staticmethod
    def _shade(c, f):
        r, g, b = (int(c[i:i + 2], 16) for i in (1, 3, 5))
        return "#%02x%02x%02x" % tuple(min(255, int(x * f)) for x in (r, g, b))

    # ---------------------------------------------------------------- UI 组件
    def _card(self, parent, padx=12, pady=8):
        """CrossDesk 风卡片：白色表面 + 细描边（对齐 FlatSurface）"""
        tk = self.tk
        outer = tk.Frame(parent, bg=self.CARD,
                         highlightbackground=self.LINE, highlightthickness=1)
        outer.pack(fill="x", pady=(0, 8))
        inner = tk.Frame(outer, bg=self.CARD, padx=padx, pady=pady)
        inner.pack(fill="x")
        return inner

    def _collapsible_card(self, parent, title, default_open=False,
                          padx=12, pady=8):
        """v3.36: 可折叠设置卡片——默认收起，点标题展开（同「高级设置」交互）。
        返回 (body, header)：内容 pack 到 body，header 可按需改文字。
        """
        tk = self.tk
        outer = tk.Frame(parent, bg=self.CARD,
                         highlightbackground=self.LINE, highlightthickness=1)
        outer.pack(fill="x", pady=(0, 8))
        state = {"open": bool(default_open)}
        header = tk.Label(outer,
                          text=("▾ " if state["open"] else "▸ ") + title,
                          bg=self.CARD, fg=self.FG, cursor="hand2",
                          font=(self.FONT, 10, "bold"), anchor="w")
        header.pack(fill="x", padx=padx, pady=(pady, 0))
        body = tk.Frame(outer, bg=self.CARD)
        body_pad = dict(fill="x", padx=padx, pady=(2, pady))

        def toggle(_evt=None):
            state["open"] = not state["open"]
            if state["open"]:
                body.pack(**body_pad)
                header.config(text="▾ " + title)
            else:
                body.pack_forget()
                header.config(text="▸ " + title)
            # v3.37: 展开/收起后窗口跟着调整，内容始终完整可见
            self._autosize()

        header.bind("<Button-1>", toggle)
        if state["open"]:
            body.pack(**body_pad)
        return body, header

    def _entry(self, parent, font=None, width=None):
        """CrossDesk 浅色输入框：浅底深字 + 聚焦蓝色描边"""
        tk = self.tk
        kw = dict(bg=self.CARD2, fg=self.FG, insertbackground=self.ACC,
                  relief="flat", bd=4, highlightthickness=1,
                  highlightbackground=self.LINE, highlightcolor=self.ACC)
        if font:
            kw["font"] = font
        if width:
            kw["width"] = width
        e = tk.Entry(parent, **kw)
        e.bind("<FocusIn>", lambda ev: e.config(highlightbackground=self.ACC))
        e.bind("<FocusOut>", lambda ev: e.config(highlightbackground=self.LINE))
        return e

    def _btn(self, parent, text, cmd, primary=True, small=False):
        """CrossDesk 风按钮：主按钮蓝底白字，次按钮白底描边（对齐 PrimaryButton/SecondaryButton）"""
        tk = self.tk
        if primary:
            bg, fg = self.ACC, "#ffffff"
            hbg, pbg = self.ACC_H, self.ACC_P
            hl = None
        else:
            bg, fg = self.CARD, self.FG
            hbg, pbg = self.CARD2, self.CARD2
            hl = self.LINE
        b = tk.Label(parent, text=text, bg=bg, fg=fg, cursor="hand2",
                     font=(self.FONT, 9 if small else 10,
                           "bold" if primary else "normal"),
                     padx=9 if small else 14, pady=5 if small else 7,
                     highlightbackground=hl if hl else bg,
                     highlightthickness=1 if hl else 0)
        b.bind("<Button-1>", lambda e: (b.config(bg=pbg), cmd()))
        b.bind("<ButtonRelease-1>", lambda e: b.config(bg=hbg))
        b.bind("<Enter>", lambda e: b.config(bg=hbg))
        b.bind("<Leave>", lambda e: b.config(bg=bg))
        return b

    def _section_title(self, parent, text, sub=None):
        tk = self.tk
        tk.Label(parent, text=text, bg=self.CARD, fg=self.FG,
                 font=(self.FONT, 13, "bold")).pack(anchor="w")
        if sub:
            tk.Label(parent, text=sub, bg=self.CARD, fg=self.DIM,
                     font=(self.FONT, 9)).pack(anchor="w", pady=(3, 0))

    def _quality_row(self, parent):
        """v3.7: 帧率(30/60) + 分辨率(2K原生/1080p) 开关行。两端共用。"""
        tk = self.tk
        row = tk.Frame(parent, bg=self.CARD)
        row.pack(fill="x", pady=(5, 0))
        tk.Label(row, text="帧率", bg=self.CARD, fg=self.DIM,
                 font=(self.FONT, 9)).pack(side="left")
        self._fps_var = tk.StringVar(value="30")
        fcombo = self.ttk.Combobox(row, textvariable=self._fps_var,
                                   values=["30", "60", "120"], state="readonly", width=5)
        fcombo.pack(side="left", padx=(4, 10))
        fcombo.bind("<<ComboboxSelected>>", lambda e: self._on_quality_changed())
        tk.Label(row, text="分辨率", bg=self.CARD, fg=self.DIM,
                 font=(self.FONT, 9)).pack(side="left")
        self._res_var = tk.StringVar(value=RES_NATIVE)
        rcombo = self.ttk.Combobox(row, textvariable=self._res_var,
                                   values=list(RES_MODES),
                                   state="readonly", width=7)
        rcombo.pack(side="left", padx=(4, 0))
        rcombo.bind("<<ComboboxSelected>>", lambda e: self._on_quality_changed())
        # v3.14: 视频编码（H264 兼容 / H265、AV1 更低码率，需两端支持）
        tk.Label(row, text="编码", bg=self.CARD, fg=self.DIM,
                 font=(self.FONT, 9)).pack(side="left", padx=(8, 0))
        # v3.18.8: 默认 auto——启动被控端时自动探测本机硬件选最优编码
        self._vcodec_var = tk.StringVar(value="auto")
        vcombo = self.ttk.Combobox(row, textvariable=self._vcodec_var,
                                   values=["auto", "h264", "h265", "av1", "desk"],
                                   state="readonly", width=7)
        vcombo.pack(side="left", padx=(4, 0))
        vcombo.bind("<<ComboboxSelected>>", lambda e: self._on_enc_changed())
        # v3.17.6: 具体编码器选择（改后实时同步给被控端）
        row2 = tk.Frame(parent, bg=self.CARD)
        row2.pack(fill="x", pady=(5, 0))
        tk.Label(row2, text="编码器", bg=self.CARD, fg=self.DIM,
                 font=(self.FONT, 9)).pack(side="left")
        self._enc_var = tk.StringVar(value="auto")
        # 值用显示名，映射成实际编码器名；auto=自动降级链
        enc_combo = self.ttk.Combobox(
            row2, textvariable=self._enc_var, state="readonly", width=22,
            values=["自动 (NVENC→软编)", "NVENC (显卡硬编)",
                    "WMF (实验·可能黑屏)", "软件编码 (保画质)"])
        enc_combo.pack(side="left", padx=(4, 0))
        enc_combo.bind("<<ComboboxSelected>>", lambda e: self._on_enc_changed())
        tk.Label(row2, text="改动实时同步到被控端",
                 bg=self.CARD, fg=self.DIM,
                 font=(self.FONT, 8)).pack(side="left", padx=(8, 0))
        # v3.39: 一键流模式预设（参考 TailRemote Maxxing/Data Saver）
        preset_row = tk.Frame(parent, bg=self.CARD)
        preset_row.pack(fill="x", pady=(6, 0))
        tk.Label(preset_row, text="一键模式", bg=self.CARD, fg=self.DIM,
                 font=(self.FONT, 9)).pack(side="left")
        self._btn(preset_row, "💾 省流量模式", lambda: self._apply_stream_preset("saver"),
                  primary=False, small=True).pack(side="left", padx=(6, 0))
        self._btn(preset_row, "🚀 性能模式", lambda: self._apply_stream_preset("maxx"),
                  primary=False, small=True).pack(side="left", padx=(6, 0))
        return row

    def _apply_stream_preset(self, preset):
        """v3.39: 一键流模式——把散落的帧率/分辨率/编码组合成一个动作。
        saver=省流量(1080p+30fps+H264，带宽紧张时首选)；
        maxx=性能(原生分辨率+120fps+编码自动探测，局域网/高带宽首选)。
        改动走既有 _on_quality_changed 链路（被控端本地应用 / 主控端
        发 T_QUALITY_REQ），无需重启。"""
        p = {"saver": ("30", RES_1080P, "h264"),
             "maxx":  ("120", RES_NATIVE, "auto")}[preset]
        if getattr(self, "_fps_var", None) is not None:
            self._fps_var.set(p[0])
        if getattr(self, "_res_var", None) is not None:
            self._res_var.set(p[1])
        if getattr(self, "_vcodec_var", None) is not None:
            self._vcodec_var.set(p[2])
        self._on_quality_changed()
        name = "省流量模式" if preset == "saver" else "性能模式"
        self.set_status(f"已切换到{name}：{p[1]} · {p[0]}fps · "
                        f"{'H264' if preset == 'saver' else '编码自动探测'}")

    # 编码器显示名 → 各编码大类的实际 PyAV 编码器名
    # 注意：自动链由 H264Encoder.CODEC_FAMILY 决定；这里只处理"锁定某一档"。
    ENC_MAP = {
        "auto": {
            "h264": "auto", "h265": "auto", "av1": "auto"},
        "nvenc": {
            "h264": "h264_nvenc", "h265": "hevc_nvenc", "av1": "av1_nvenc"},
        "wmf": {
            "h264": "h264_mf", "h265": "hevc_mf", "av1": "av1_mf"},
        "soft": {
            "h264": "libx264", "h265": "libx265", "av1": "libsvtav1"},
    }
    ENC_LABEL_TO_KEY = {
        "自动 (NVENC→软编)": "auto",
        "NVENC (显卡硬编)": "nvenc",
        "WMF (实验·可能黑屏)": "wmf",
        "软件编码 (保画质)": "soft",
    }

    def _enc_value(self):
        """把 UI 的编码器显示名 + 编码大类，映射成实际传给被控端的值。
        返回形如 'auto' / 'h264_nvenc' / 'h264_mf' / 'libx264'。"""
        label = (self._enc_var.get() if getattr(self, "_enc_var", None)
                 else "自动 (NVENC→软编)")
        key = self.ENC_LABEL_TO_KEY.get(label, "auto")
        vcodec = (self._vcodec_var.get()
                  if getattr(self, "_vcodec_var", None) else "auto")
        # v3.18.8: vcodec='auto' 时不锁具体编码器（编码格式由启动时探测决定）
        if vcodec == "auto":
            return "auto"
        return self.ENC_MAP.get(key, self.ENC_MAP["auto"]).get(vcodec, "auto")

    def _on_enc_changed(self):
        """v3.17.6: 编码器改动——复用画质同步链路实时推给被控端。"""
        self._on_quality_changed()

    def _on_quality_changed(self):
        """v3.15: 帧率/分辨率/编码改动即时生效。
        被控端：本地直接应用；主控端：发 T_QUALITY_REQ 给被控端执行。"""
        self._save_cfg()
        fps = self._fps_var.get() if getattr(self, "_fps_var", None) else None
        res = self._res_var.get() if getattr(self, "_res_var", None) else None
        vcodec = self._vcodec_var.get() if getattr(self, "_vcodec_var", None) else None
        enc = self._enc_value()   # v3.17.6: 具体编码器偏好
        h = getattr(self, "host", None)
        if h is not None:
            # 被控端角色：本地即时应用
            h.apply_quality(fps, res)
            if vcodec == "auto":
                # v3.18.8: 现场探测最优编码（后台线程，避免卡 UI）
                threading.Thread(target=h.set_video_codec_auto,
                                 daemon=True).start()
            elif vcodec and vcodec != getattr(h, "video_codec", "h264"):
                h.set_video_codec(vcodec)
            if enc is not None and vcodec != "desk":
                h.set_encoder_prefer(enc)
            return
        # 主控端角色：通过当前连接把设置发给被控端
        v = getattr(self, "viewer", None)
        if v and v.ch and v.ch.alive:
            try:
                import json as _json
                v.ch.send(T_QUALITY_REQ, _json.dumps({
                    "fps": fps, "res": res, "vcodec": vcodec,
                    "enc": enc}).encode())
                self.set_status(f"已同步到被控端：{vcodec} · {enc} · {res} · {fps}fps")
            except Exception as e:
                self.set_status(f"画质请求失败：{e}")
        else:
            self.set_status("画质设置已保存，连接后自动应用到被控端")

    def _ui_status(self, parent):
        """状态 + 网络统计（主控/被控/中继共用）"""
        tk = self.tk
        s = self._card(parent, 12, 6)
        # v3.38: 压缩高度——标题与状态同一行，去掉多余留白。
        head = tk.Frame(s, bg=self.CARD)
        head.pack(fill="x")
        tk.Label(head, text="连接状态", bg=self.CARD, fg=self.FG,
                 font=(self.FONT, 10, "bold")).pack(side="left")
        self.status = tk.Label(head, text="● 就绪", bg=self.CARD, fg=self.GRN,
                               font=(self.FONT, 9, "bold"), anchor="e")
        self.status.pack(side="right", fill="x", expand=True)
        # v3.21: 链路指示灯——P2P 蓝灯闪烁 / 中继黄灯闪烁 + 字幕
        led_row = tk.Frame(s, bg=self.CARD)
        led_row.pack(fill="x", pady=(2, 0))
        self.link_led = tk.Label(led_row, text="●", bg=self.CARD,
                                 fg=self.DIM, font=(self.FONT, 11, "bold"))
        self.link_led.pack(side="left")
        self.link_text = tk.Label(led_row, text="链路：未连接", bg=self.CARD,
                                  fg=self.DIM, font=(self.FONT, 9))
        self.link_text.pack(side="left", padx=(4, 0))
        # 网速统计 / 文件进度：空内容时不占位（按需 pack），避免空白撑高卡片
        self.netstat = tk.Label(s, text="", bg=self.CARD, fg=self.DIM,
                                font=("Consolas", 8), anchor="w")
        self.fileprog = tk.Label(s, text="", bg=self.CARD, fg=self.ACC,
                                 font=("Consolas", 8, "bold"), anchor="w")
        # 初始不 pack；更新方法会按内容显隐

    def _ui_footer(self, parent):
        """运行日志 + 底部提示"""
        tk = self.tk
        log_card = tk.Frame(parent, bg=self.CARD,
                            highlightbackground=self.LINE, highlightthickness=1)
        log_card.pack(fill="both", expand=True, pady=(0, 6))
        tk.Label(log_card, text="运行日志", bg=self.CARD, fg=self.DIM,
                 font=(self.FONT, 8)).pack(anchor="w", padx=10, pady=(5, 1))
        self.logbox = tk.Text(log_card, height=2, bg=self.CARD2, fg=self.DIM,
                              font=("Consolas", 8), relief="flat", bd=0,
                              state="disabled", insertbackground=self.FG)
        self.logbox.pack(fill="both", expand=True, padx=10, pady=(0, 6))
        hint = {"host": "共享设备代码即可被连接 · 📎发文件按钮可发送",
                "view": "ESC·F7刷新·F8换屏·+/-缩放 · 📎发文件互传",
                "relay": "中继运行在公网服务器上即可",
                None: "ESC·F7刷新·F8换屏·+/-缩放 · 📎发文件互传"}
        tk.Label(parent, text=hint.get(self.role, hint[None]),
                 bg=self.BG, fg=self.DIM, font=(self.FONT, 8)).pack(anchor="w")

    def _build(self):
        tk = self.tk
        role = self.role

        # ===== 顶部品牌栏（CrossDesk 风：白底 + 蓝色圆角 logo + 品牌名）=====
        header = tk.Frame(self.root, bg=self.CARD, height=52, pady=6)
        header.pack(fill="x")
        logo = tk.Label(header, text="C", bg=self.ACC, fg="#ffffff",
                        font=(self.FONT, 17, "bold"), width=3, padx=6)
        logo.pack(side="left", padx=(16, 10), pady=4, ipady=2)
        brand = tk.Frame(header, bg=self.CARD)
        brand.pack(side="left", pady=3)
        tk.Label(brand, text="CrossDesk", bg=self.CARD, fg=self.FG,
                 font=(self.FONT, 14, "bold")).pack(anchor="w")
        tk.Label(brand, text="安全 · 快速 · 免费的远程控制",
                 bg=self.CARD, fg=self.DIM,
                 font=(self.FONT, 8)).pack(anchor="w", pady=(2, 0))
        role_txt = {"host": "被控端", "view": "主控端",
                    "relay": "中继", None: "完整版"}.get(role, "")
        role_badge = tk.Label(header, text=role_txt, bg=self.CARD2,
                              fg=self.ACC, font=(self.FONT, 9, "bold"),
                              padx=12, pady=5)
        role_badge.pack(side="right", padx=16)
        # CrossDesk 主色细分割线
        tk.Frame(self.root, bg=self.ACC, height=2).pack(fill="x")

        body = tk.Frame(self.root, bg=self.BG)
        body.pack(fill="both", expand=True, padx=16, pady=8)

        if role == "host":
            self._ui_host(body)
        elif role == "relay":
            self._ui_relay(body)
        else:
            self._ui_view(body, all_roles=(role is None))

        self._ui_footer(body)
        self._poll_stats()
        # 让本窗口支持"拖文件进来 → 发给对端"（主控/被控两端都开）
        self.root.after(120, lambda: self._setup_tk_drop(self.root))

    def _ui_view(self, parent, all_roles=False):
        """主控端：ToDesk「输入设备码 → 连接」布局"""
        tk = self.tk
        c = self._card(parent, 14, 10)
        self._section_title(c, "远程连接", "输入对方设备代码，快速建立安全连接")

        tk.Label(c, text="设备代码", bg=self.CARD, fg=self.DIM,
                 font=(self.FONT, 9)).pack(anchor="w", pady=(8, 3))
        code_row = tk.Frame(c, bg=self.CARD2, highlightbackground=self.LINE,
                            highlightthickness=1)
        code_row.pack(fill="x")
        self.e_code = self._entry(code_row, ("Consolas", 18, "bold"))
        self.e_code.pack(side="left", fill="x", expand=True, padx=10, pady=5)
        dice = tk.Label(code_row, text="🎲", bg=self.CARD2, fg=self.ACC,
                        cursor="hand2", font=(self.FONT, 13))
        dice.pack(side="right", padx=10)
        dice.bind("<Button-1>", lambda e: self._set(
            self.e_code, f"{random.randint(0, 999999):06d}"))

        btnrow = tk.Frame(c, bg=self.CARD)
        btnrow.pack(fill="x", pady=(8, 0))
        # v3.17.1: 保存按钮引用，连接中改成"断开连接"可再点断开
        self.btn_connect = self._btn(btnrow, "⚡  立即连接", self.start_view)
        self.btn_connect.pack(side="left", fill="x", expand=True)

        self._ui_status(parent)

        # v3.36: 画面与声音改为默认折叠、点击展开（同高级设置）
        f, _av_header = self._collapsible_card(parent, "画面与声音",
                                               default_open=False)
        # v3.18.2: 移除"拖文件到窗口"入口（易误触发/卡死），
        # 改用 📎 发文件按钮——文件传输功能完整保留。
        # 剪贴板自动同步保留为小字提示；音频/编码/P2P 单独一行。
        file_row = tk.Frame(f, bg=self.CARD)
        file_row.pack(fill="x", pady=(0, 3))
        tk.Label(file_row, text="📋 剪贴板自动同步", bg=self.CARD, fg=self.DIM,
                 font=(self.FONT, 8)).pack(side="left")
        self._btn(file_row, "📎 发文件", self._send_file_dialog,
                  primary=False, small=True).pack(side="right")

        # v3 增强：音频 / 编码 / P2P
        row2 = tk.Frame(f, bg=self.CARD)
        row2.pack(fill="x", pady=(5, 0))
        self._audio_var = tk.IntVar(value=1)
        cb = tk.Checkbutton(row2, text="🔊 接收对方声音",
                            variable=self._audio_var, command=self._save_cfg,
                            bg=self.CARD, fg=self.DIM, activebackground=self.CARD,
                            activeforeground=self.FG, selectcolor=self.CARD2,
                            font=(self.FONT, 9), cursor="hand2")
        cb.pack(side="left")
        tk.Label(row2, text="画面", bg=self.CARD, fg=self.DIM,
                 font=(self.FONT, 9)).pack(side="left", padx=(12, 4))
        self._codec_var = tk.StringVar(value="auto")
        combo = self.ttk.Combobox(row2, textvariable=self._codec_var,
                             values=["auto", "quality", "jpeg"], state="readonly", width=9)
        combo.pack(side="left")
        combo.bind("<<ComboboxSelected>>", lambda e: self._save_cfg())
        tk.Label(row2, text="P2P 自动打洞", bg=self.CARD2, fg=self.GRN,
                 font=(self.FONT, 9), padx=10, pady=6).pack(side="left", padx=(8, 0))
        # v3.15: 画质设置移到控制端——连接中改动实时发给被控端执行，
        # 未连接时保存，连接建立后自动同步过去。
        self._quality_row(f)
        # v3.39: 唤醒被控机（会话断开后被控机可能已休眠）——发 Wake-on-LAN
        # 魔包。被控端 MAC 在连接建立时经 T_CODEC 上报，未连接过则不可用。
        wol_row = tk.Frame(f, bg=self.CARD)
        wol_row.pack(fill="x", pady=(6, 0))
        self._btn(wol_row, "🚨 唤醒被控机", self._wake_peer,
                  primary=False, small=True).pack(side="left")
        # v3.39: 远程解锁——被控机弹 UAC 确认框时点"是"（Enter=默认按钮）
        self._btn(wol_row, "🔓 解锁被控机(UAC)", self._unlock_peer,
                  primary=False, small=True).pack(side="left", padx=(6, 0))
        # v3.52: 一键网络诊断 + 多会话/副窗管理
        self._btn(wol_row, "🔍 网络诊断", self._run_doctor,
                  primary=False, small=True).pack(side="left", padx=(6, 0))
        self._btn(wol_row, "🗂 会话管理", self._open_session_dock,
                  primary=False, small=True).pack(side="left", padx=(6, 0))
        # v3.53.1: 主控端同样提供 Mesh 组网入口（三合一模式由 _ui_host 统一构建）
        if not getattr(self, "_mesh_ui_built", False):
            self._ui_mesh_card(parent)

        # 高级设置（默认折叠）
        adv = tk.Frame(parent, bg=self.BG)
        adv.pack(fill="x", pady=(0, 6))
        state = {"open": False}
        def toggle_adv():
            state["open"] = not state["open"]
            if state["open"]:
                adv_body.pack(fill="x", pady=(4, 12))
                arrow.config(text="▾ 高级设置（服务器 / 端口 / 本机配对码）")
            else:
                adv_body.pack_forget()
                arrow.config(text="▸ 高级设置（服务器 / 端口 / 本机配对码）")
            self._autosize()   # v3.37: 展开后窗口跟着变大，内容完整可见
        arrow = tk.Label(adv, text="▸ 高级设置（服务器 / 端口 / 本机配对码）",
                         bg=self.BG, fg=self.DIM, cursor="hand2",
                         font=(self.FONT, 9))
        arrow.pack(anchor="w")
        arrow.bind("<Button-1>", lambda e: toggle_adv())
        adv_body = tk.Frame(adv, bg=self.CARD,
                            highlightbackground=self.LINE, highlightthickness=1)
        inner = tk.Frame(adv_body, bg=self.CARD, padx=14, pady=12)
        inner.pack(fill="x")
        tk.Label(inner, text="服务器", bg=self.CARD, fg=self.DIM,
                 font=(self.FONT, 9)).grid(row=0, column=0, sticky="w", pady=4)
        self.e_ip = self._entry(inner, (self.FONT, 10))
        self.e_ip.grid(row=0, column=1, sticky="we", padx=(8, 0), pady=4)
        tk.Label(inner, text="端口", bg=self.CARD, fg=self.DIM,
                 font=(self.FONT, 9)).grid(row=1, column=0, sticky="w", pady=4)
        self.e_port = self._entry(inner, (self.FONT, 10), width=10)
        self.e_port.grid(row=1, column=1, sticky="w", padx=(8, 0), pady=4)
        inner.columnconfigure(1, weight=1)
        self.e_ip.bind("<FocusOut>", lambda e: self._save_cfg())
        self.e_port.bind("<FocusOut>", lambda e: self._save_cfg())
        self.e_code.bind("<FocusOut>", lambda e: self._save_cfg())
        if all_roles:
            self._autorun_var = tk.IntVar(
                value=1 if autorun_is_enabled() else 0)
            cb = tk.Checkbutton(inner, text="开机自动运行（被控端）",
                                variable=self._autorun_var,
                                command=self._toggle_autorun, bg=self.CARD,
                                fg=self.DIM, activebackground=self.CARD,
                                activeforeground=self.FG,
                                selectcolor=self.CARD2,
                                font=(self.FONT, 9), cursor="hand2")
            cb.grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
            more = tk.Frame(parent, bg=self.BG)
            more.pack(fill="x", pady=(0, 12))
            self._btn(more, "启动中继", self.start_server,
                      primary=False, small=True).pack(side="left", padx=(0, 8))
            self._btn(more, "被控端", self.start_host,
                      primary=False, small=True).pack(side="left")

    def _ui_mesh_card(self, parent):
        """v3.53.1: 主控端/被控端共用的 Mesh 组网折叠卡片（三合一模式只建一次）。"""
        if getattr(self, "_mesh_ui_built", False):
            return
        self._mesh_ui_built = True
        tk = self.tk
        md, _md_header = self._collapsible_card(parent, "🌐 Mesh 组网",
                                                 default_open=False)
        mrow = tk.Frame(md, bg=self.CARD)
        mrow.pack(fill="x")
        self.btn_mesh = self._btn(mrow, "⚙ 一键安装 Mesh", self._toggle_mesh,
                                  primary=True, small=True)
        self.btn_mesh.pack(side="left")
        self._btn(mrow, "🗑 卸载服务", self._uninstall_mesh_svc,
                  primary=False, small=True).pack(side="left", padx=(6, 0))
        self._btn(mrow, "🔄 刷新", self._mesh_status_refresh,
                  primary=False, small=True).pack(side="left", padx=(6, 0))
        self.mesh_state = tk.Label(md, text="检测中…", bg=self.CARD, fg=self.DIM,
                                   font=(self.FONT, 8), justify="left", anchor="w")
        self.mesh_state.pack(fill="x", pady=(6, 0))
        mcfg = tk.Frame(md, bg=self.CARD)
        mcfg.pack(fill="x")
        tk.Label(mcfg, text="组 ID", bg=self.CARD, fg=self.DIM,
                 font=(self.FONT, 8)).pack(side="left")
        self.e_mesh_group = self._entry(mcfg, (self.FONT, 9), width=10)
        self.e_mesh_group.insert(0, str(_cfg_read().get("mesh_group", MESH_GROUP_DEF)))
        self.e_mesh_group.pack(side="left", padx=(4, 10))
        tk.Label(mcfg, text="虚拟 IP", bg=self.CARD, fg=self.DIM,
                 font=(self.FONT, 8)).pack(side="left")
        self.e_mesh_vip = self._entry(mcfg, (self.FONT, 9), width=14)
        self.e_mesh_vip.insert(0, str(_cfg_read().get("mesh_vip", MESH_VIP_DEF)))
        self.e_mesh_vip.pack(side="left", padx=(4, 0))
        self._btn(md, "💾 保存 Mesh 参数", self._save_mesh_cfg,
                  primary=False, small=True).pack(anchor="w", pady=(6, 0))
        tk.Label(md, text="※ 首次安装自动提权一次并内置签名 Wintun 驱动；"
                          "之后普通权限即可启停，开机自启。两端必须同时运行、"
                          "同组且虚拟 IP 不同（如 .1 与 .2），否则 peer 0/0",
                 bg=self.CARD, fg=self.DIM, font=(self.FONT, 8),
                 anchor="w").pack(anchor="w", pady=(4, 0))
        self.root.after(1200, self._mesh_status_loop)

    def _ui_host(self, parent):
        """被控端：ToDesk「我的设备码」卡片布局"""
        tk = self.tk
        c = self._card(parent, 14, 10)
        self._section_title(c, "我的设备", "把设备代码告诉对方，即可连接本机")

        tk.Label(c, text="设备代码", bg=self.CARD, fg=self.DIM,
                 font=(self.FONT, 9)).pack(anchor="w", pady=(8, 0))
        code_box = tk.Frame(c, bg=self.CARD2, highlightbackground=self.ACC,
                            highlightthickness=1)
        code_box.pack(fill="x", pady=(4, 6))
        self.code_big = tk.Label(code_box, text="······", bg=self.CARD2,
                                 fg=self.ACC, font=("Consolas", 26, "bold"),
                                 pady=4)
        self.code_big.pack(fill="x")
        # 隐藏输入框：供 _params / _save_cfg / _load_cfg 使用
        self.e_code = self._entry(c, (self.FONT, 9))
        self.e_code.place(x=-1000, y=-1000)
        self.e_code.bind("<KeyRelease>", lambda e: self._sync_code_big())

        act = tk.Frame(c, bg=self.CARD)
        act.pack(fill="x")
        self._btn(act, "🔄 刷新", self._refresh_code,
                  primary=False, small=True).pack(side="left", padx=(0, 8))
        self._btn(act, "📋 复制代码", self._copy_code,
                  primary=False, small=True).pack(side="left")
        self._btn(act, "📎 发文件", self._send_file_dialog,
                  primary=False, small=True).pack(side="left")

        # v3.18.2: 移除"拖文件到窗口"入口（易误触发/卡死），
        # 文件发送改用上面的 📎 发文件按钮；接收仍自动保存到默认目录。
        tk.Label(c, text="📎 点「发文件」选择文件发送给主控端",
                 bg=self.CARD2, fg=self.DIM,
                 font=(self.FONT, 8), padx=10, pady=5).pack(
                     fill="x", pady=(8, 0))

        self._ui_status(parent)

        # v3.36: 运行设置改为默认折叠、点击展开（同高级设置）
        cfg, _run_header = self._collapsible_card(parent, "运行设置",
                                                  default_open=False)
        r = tk.Frame(cfg, bg=self.CARD)
        r.pack(fill="x")
        tk.Label(r, text="服务器", bg=self.CARD, fg=self.DIM,
                 font=(self.FONT, 9)).pack(side="left")
        self.e_ip = self._entry(r, (self.FONT, 9), width=16)
        self.e_ip.pack(side="left", padx=(6, 10))
        tk.Label(r, text="端口", bg=self.CARD, fg=self.DIM,
                 font=(self.FONT, 9)).pack(side="left")
        self.e_port = self._entry(r, (self.FONT, 9), width=7)
        self.e_port.pack(side="left", padx=6)
        # v3.9: 被控端服务器地址/端口写死，只读显示固定值
        self._set(self.e_ip, HOST_SERVER)
        self._set(self.e_port, str(HOST_PORT))
        self.e_ip.config(state="disabled")
        self.e_port.config(state="disabled")
        self.e_code.bind("<FocusOut>", lambda e: self._save_cfg())
        self._autorun_var = tk.IntVar(
            value=1 if autorun_is_enabled() else 0)
        cb = tk.Checkbutton(cfg, text="开机自动运行", variable=self._autorun_var,
                            command=self._toggle_autorun, bg=self.CARD,
                            fg=self.DIM, activebackground=self.CARD,
                            activeforeground=self.FG, selectcolor=self.CARD2,
                            font=(self.FONT, 9), cursor="hand2")
        cb.pack(anchor="w", pady=(6, 0))
        # v3 增强
        r2 = tk.Frame(cfg, bg=self.CARD)
        r2.pack(fill="x", pady=(5, 0))
        self._audio_var = tk.IntVar(value=1)
        cb2 = tk.Checkbutton(r2, text="🎤 共享麦克风", variable=self._audio_var,
                             command=self._save_cfg, bg=self.CARD, fg=self.DIM,
                             activebackground=self.CARD, activeforeground=self.FG,
                             selectcolor=self.CARD2, font=(self.FONT, 9),
                             cursor="hand2")
        cb2.pack(side="left")
        tk.Label(r2, text="画面", bg=self.CARD, fg=self.DIM,
                 font=(self.FONT, 9)).pack(side="left", padx=(12, 4))
        self._codec_var = tk.StringVar(value="auto")
        combo = self.ttk.Combobox(r2, textvariable=self._codec_var,
                             values=["auto", "quality", "jpeg"], state="readonly", width=9)
        combo.pack(side="left")
        combo.bind("<<ComboboxSelected>>", lambda e: self._save_cfg())
        # v3.7: 帧率/分辨率开关（改后需重启被控端生效）
        self._quality_row(cfg)
        tk.Label(cfg, text="※ 改动需重启被控端生效",
                 bg=self.CARD, fg=self.DIM,
                 font=(self.FONT, 8)).pack(anchor="w", pady=(3, 0))
        # v3.39: 远程解锁（锁屏/UAC 安全桌面点击——需管理员助手进程）
        uk = tk.Frame(cfg, bg=self.CARD)
        uk.pack(fill="x", pady=(8, 0))
        self._btn(uk, "🛡 启动解锁助手(管理员)", self._start_unlock_helper,
                  primary=False, small=True).pack(side="left")
        self._btn(uk, "👆 测试解锁(点屏幕中央)", self._test_unlock,
                  primary=False, small=True).pack(side="left", padx=(6, 0))
        self.unlock_state = tk.Label(uk, text="助手未运行", bg=self.CARD,
                                     fg=self.DIM, font=(self.FONT, 8))
        self.unlock_state.pack(side="left", padx=(8, 0))
        # v3.54: SYSTEM 解锁服务（真正获得 Winlogon 安全桌面权限）
        sv = tk.Frame(cfg, bg=self.CARD)
        sv.pack(fill="x", pady=(6, 0))
        self._btn(sv, "⚙ 安装 SYSTEM 解锁服务", self._install_unlock_svc,
                  primary=False, small=True).pack(side="left")
        self._btn(sv, "🗑 卸载", self._uninstall_unlock_svc,
                  primary=False, small=True).pack(side="left", padx=(6, 0))
        self.unlock_svc_state = tk.Label(sv, text="○ 未安装", bg=self.CARD,
                                         fg=self.DIM, font=(self.FONT, 8))
        self.unlock_svc_state.pack(side="left", padx=(8, 0))
        # v3.52: 隐私屏 + 网络诊断
        pv = tk.Frame(cfg, bg=self.CARD)
        pv.pack(fill="x", pady=(6, 0))
        self._btn(pv, "🛡 隐私屏开关", self._toggle_privacy,
                  primary=False, small=True).pack(side="left")
        self._btn(pv, "🔍 网络诊断", self._run_doctor,
                  primary=False, small=True).pack(side="left", padx=(6, 0))
        # v3.53: 自研 WireGuard Mesh 组网（默认折叠，不改变默认窗口高度）
        self._ui_mesh_card(parent)
        # v3.39: 虚拟显示器（无头被控端/多屏场景，参考 TailRemote VDD 集成）
        vd, _vd_header = self._collapsible_card(parent, "虚拟显示器",
                                                 default_open=False)
        self._btn(vd, "🔄 刷新显示器列表", self._refresh_displays,
                  primary=False, small=True).pack(anchor="w")
        self.vd_list = tk.Label(vd, text="（点击刷新枚举本机显示器）",
                               bg=self.CARD, fg=self.DIM,
                               font=(self.FONT, 8), justify="left",
                               anchor="w")
        self.vd_list.pack(fill="x", pady=(4, 6))
        vrow = tk.Frame(vd, bg=self.CARD)
        vrow.pack(fill="x")
        self._btn(vrow, "📦 安装虚拟显示器驱动(引导)", self._install_vdd,
                  primary=False, small=True).pack(side="left")
        self._btn(vrow, "🖥 启用全部显示器", self._enable_all_displays,
                  primary=False, small=True).pack(side="left", padx=(6, 0))
        # v3.5：接收目录不再显示——文件按拖放落点自动存到对应文件夹窗口，
        # 落点无法定位时回退默认桌面目录（self._recv_dir）。

    def _ui_relay(self, parent):
        """中继端界面"""
        tk = self.tk
        c = self._card(parent, 20, 18)
        self._section_title(c, "中继服务器", "部署在公网机器上，为两端转发加密流量")
        tk.Label(c, text="监听端口", bg=self.CARD, fg=self.DIM,
                 font=(self.FONT, 9)).pack(anchor="w", pady=(14, 4))
        self.e_port = self._entry(c, ("Consolas", 16, "bold"), width=12)
        self.e_port.pack(anchor="w")
        self.e_port.bind("<FocusOut>", lambda e: self._save_cfg())
        tk.Label(c, text="本机地址", bg=self.CARD, fg=self.DIM,
                 font=(self.FONT, 9)).pack(anchor="w", pady=(12, 4))
        try:
            lip = socket.gethostbyname(socket.gethostname())
        except Exception:
            lip = "127.0.0.1"
        tk.Label(c, text=lip, bg=self.CARD2, fg=self.ACC,
                 font=("Consolas", 12, "bold"), padx=10, pady=6).pack(anchor="w")
        self._btn(c, "▶  启动中继", self.start_server).pack(
            fill="x", pady=(16, 0))
        # 中继端也需要 e_ip / e_code 供公共方法使用（隐藏）
        self.e_ip = self._entry(c, (self.FONT, 9))
        self.e_code = self._entry(c, (self.FONT, 9))
        self.e_ip.place(x=-1000, y=-1000)
        self.e_code.place(x=-1000, y=-1000)
        self._ui_status(parent)

    def _refresh_code(self):
        new = f"{random.randint(0, 999999):06d}"
        self._set(self.e_code, new)
        self._sync_code_big()
        self._save_cfg()
        # v3.10: 正在运行的被控端立即用新码重新配对，无需关了重开
        h = getattr(self, "host", None)
        if h is not None:
            h.set_code(new)
            self.log(f"设备代码已刷新为 {new}，正在重新配对（无需重启）")
        else:
            self.log(f"设备代码已刷新为 {new}")

    def _wake_peer(self):
        """v3.39: 唤醒被控机（Wake-on-LAN）。向广播地址发 6×FF+16×MAC
        魔包；被控机网卡需支持并开启 WoL。MAC 来自连接时上报的 peer_mac。"""
        v = getattr(self, "viewer", None)
        mac = getattr(v, "peer_mac", 0) if v else 0
        if not mac:
            self.set_status("唤醒失败：尚未获取到被控机 MAC（先连接一次再试）")
            return
        ok = send_magic_packet(mac)
        self.set_status(("唤醒魔包已发送（" if ok else "唤醒失败（") +
                         f"MAC {mac:012X}" +
                         ("），请到被控机 BIOS 确认网卡支持 WoL" if ok else "），"
                          "请确认网卡支持 WoL 且被控机未彻底断电"))
        debug(f"WoL sent mac={mac:012X} ok={ok}")

    def _start_unlock_helper(self):
        """v3.39: 以管理员权限拉起本机解锁助手（UAC 弹窗由用户确认）。
        助手监听命名管道，供本机测试或主控端远程解锁使用。"""
        if sys.platform != "win32":
            self.set_status("解锁助手仅支持 Windows")
            return
        code = self.e_code.get().strip() or "666666"
        if _unlock_helper_running(code):
            self.set_status("解锁助手已在运行，无需重复启动")
            self.root.after(1500, self._check_unlock_helper)
            return
        exe = sys.executable          # frozen 时即 exe 自身
        params = f'--unlock-helper --code {code}'
        try:
            import ctypes
            # ShellExecuteW "runas" → 拉起管理员进程（触发 UAC 确认）
            ret = ctypes.windll.shell32.ShellExecuteW(
                None, "runas", exe, params, None, 1)
            if ret > 32:
                self.set_status("解锁助手已请求以管理员启动；注意 Winlogon 安全桌面需 SYSTEM 权限（管理员不足）")
                self.root.after(1500, self._check_unlock_helper)
            else:
                self.set_status("启动解锁助手被取消或失败")
        except Exception as e:
            self.set_status(f"启动解锁助手失败：{e}")

    def _check_unlock_helper(self):
        """v3.39: 探测解锁助手是否在运行并更新标签。"""
        if not getattr(self, "unlock_state", None):
            return
        code = self.e_code.get().strip() or "666666"
        ok, _msg = _pipe_unlock_send(code, {"action": "ping"}, timeout=1.0)
        # ping 不是助手支持的指令，但管道能连上=助手在运行
        running = not ok and "未运行" not in _msg
        self.unlock_state.config(
            text="● 助手运行中" if running else "○ 助手未运行",
            fg=self.GRN if running else self.DIM)
        self._refresh_unlock_svc_state()

    def _refresh_unlock_svc_state(self):
        """v3.54: 刷新 SYSTEM 解锁服务安装与助手在线状态。"""
        lbl = getattr(self, "unlock_svc_state", None)
        if not lbl:
            return
        try:
            st = unlock_svc_status(self.e_code.get().strip() or "666666")
            txt = ("● 已安装 · 助手在线" if st["installed"] and st["helper"]
                   else ("● 已安装 · 助手未就绪" if st["installed"]
                         else "○ 未安装"))
        except Exception:
            txt = "状态未知"
        lbl.config(text=txt)

    def _install_unlock_svc(self):
        """v3.54: 安装 SYSTEM 计划任务并把解锁助手注入交互会话。"""
        code = self.e_code.get().strip() or "666666"
        self.set_status("正在安装 SYSTEM 解锁服务（需 UAC 确认）…")
        def go():
            ok, msg = install_unlock_svc(code, on_status=self.log)
            self.root.after(0, lambda: (
                self.set_status("SYSTEM 解锁服务：" + msg),
                self._refresh_unlock_svc_state()))
        threading.Thread(target=go, daemon=True).start()

    def _uninstall_unlock_svc(self):
        """v3.54: 卸载 SYSTEM 解锁服务。"""
        code = self.e_code.get().strip() or "666666"
        ok, msg = uninstall_unlock_svc(code)
        self.set_status("SYSTEM 解锁服务：" + msg)
        self._refresh_unlock_svc_state()

    def _test_unlock(self):
        """v3.39: 本机测试解锁——在安全桌面点屏幕中央（验证助手链路）。"""
        code = self.e_code.get().strip() or "666666"
        try:
            import ctypes
            w = ctypes.windll.user32.GetSystemMetrics(0)
            h = ctypes.windll.user32.GetSystemMetrics(1)
        except Exception:
            w = h = 1080
        ok, msg = _pipe_unlock_send(
            code, {"action": "click", "x": w // 2, "y": h // 2})
        self.set_status(("解锁测试成功（安全桌面已点击中央）" if ok
                         else f"解锁测试失败：{msg}"))

    def _unlock_peer(self):
        """v3.39: 远程解锁被控机——发 T_UNLOCK_REQ，让被控端的解锁助手在
        UAC 安全桌面上按 Enter（=默认按钮"是"）。被控端需先启动解锁助手
        （管理员）。锁屏仍需密码，此功能主要解决 UAC 弹窗无人确认问题。"""
        v = getattr(self, "viewer", None)
        if not (v and v.ch and v.ch.alive):
            self.set_status("解锁失败：未连接（先连接再试）")
            return
        try:
            import json as _json
            v.ch.send(T_UNLOCK_REQ, _json.dumps(
                {"action": "enter"}).encode())
            self.set_status("已发送解锁指令（UAC 上按 Enter=是）")
        except Exception as e:
            self.set_status(f"解锁指令发送失败：{e}")

    def _run_doctor(self):
        """v3.52: 后台执行一键网络诊断，结果写入状态栏与 debug.log。"""
        s, p, _ = self._params()
        self.set_status("正在网络诊断（DNS/IPv6/中继 TCP+UDP/出站/时钟）…")
        def go():
            try:
                r = run_doctor(s, p, code=None, on_status=self.log,
                               check_clock=True)
                self.log(f"[诊断] {'通过' if r['ok'] else '异常'}：{r['advice']}")
                self.set_status(f"诊断完成：{r['advice']}")
            except Exception as e:
                self.set_status(f"诊断失败：{e}")
        threading.Thread(target=go, daemon=True).start()

    def _toggle_privacy(self):
        """v3.52: 被控端隐私屏开关（写 cfg 并即时应用到运行中的 Host）。"""
        want = not bool(int(_cfg_read().get("privacy", 0)))
        _cfg_update(privacy=int(want))
        h = getattr(self, "host", None)
        if h is not None:
            if want:
                h.privacy_shield.enable()
            else:
                h.privacy_shield.disable()
        else:
            self.set_status("隐私屏状态已保存（启动被控端后生效）")

    def _save_mesh_cfg(self):
        """v3.53: 保存 Mesh 组 ID / 虚拟 IP。"""
        g = (self.e_mesh_group.get().strip() or MESH_GROUP_DEF)
        v = (self.e_mesh_vip.get().strip() or MESH_VIP_DEF)
        _cfg_update(mesh_group=g, mesh_vip=v)
        self.set_status(f"Mesh 参数已保存：组 {g} · 虚拟 IP {v}")

    def _mesh_params(self):
        c = _cfg_read()
        g = (self.e_mesh_group.get().strip() or MESH_GROUP_DEF) \
            if getattr(self, "e_mesh_group", None) else c.get("mesh_group", MESH_GROUP_DEF)
        v = (self.e_mesh_vip.get().strip() or MESH_VIP_DEF) \
            if getattr(self, "e_mesh_vip", None) else c.get("mesh_vip", MESH_VIP_DEF)
        wp = int(c.get("mesh_wg_port", 51820) or 51820)
        return str(g), str(v), wp

    def _toggle_mesh(self):
        """v3.55: 一键安装 SYSTEM Mesh 服务；已安装时普通权限直接启停。"""
        c = _cfg_read()
        if mesh_svc_status().get("installed"):
            want = 0 if int(c.get("mesh", 1)) else 1
            g, v, wp = self._mesh_params()
            _cfg_update(mesh=want, mesh_group=g, mesh_vip=v, mesh_wg_port=wp)
            if want:
                try:
                    subprocess.run(["schtasks", "/Run", "/TN", MESH_SVC_TASK],
                                   capture_output=True, text=True,
                                   encoding="gbk", errors="replace", timeout=10,
                                   **_sub_nw())
                except Exception:
                    pass
            self.set_status("Mesh 已" + ("启动" if want else "停止")
                            + "（SYSTEM 服务，无需管理员）")
            self._mesh_status_refresh()
            return
        g, v, wp = self._mesh_params()
        _cfg_update(mesh_group=g, mesh_vip=v, mesh_wg_port=wp)
        self.set_status("正在安装 Mesh SYSTEM 服务（首次需确认一次 UAC）…")
        def go():
            ok, msg = _elevate_mesh_svc(g, v, wp)
            self.root.after(0, lambda: (
                self.set_status("Mesh 安装：" + msg),
                self._mesh_status_refresh()))
        threading.Thread(target=go, daemon=True).start()

    def _uninstall_mesh_svc(self):
        """v3.55: 卸载 SYSTEM Mesh 服务。"""
        def go():
            ok, msg = uninstall_mesh_svc()
            self.root.after(0, lambda: (
                self.set_status("Mesh 卸载：" + msg),
                self._mesh_status_refresh()))
        threading.Thread(target=go, daemon=True).start()

    def _mesh_status_loop(self, tick=0):
        # v3.55.1: 常规轮询只读状态文件 + 缓存；每 30s 才做一次完整诊断
        self._mesh_status_refresh(quick=(tick % 10 != 0))
        try:
            self.root.after(3000, lambda: self._mesh_status_loop(tick + 1))
        except Exception:
            pass

    def _mesh_status_refresh(self, quick=False):
        lbl = getattr(self, "mesh_state", None)
        if not lbl:
            return
        st = mesh_svc_status(quick=quick)
        c = _cfg_read()
        btn = getattr(self, "btn_mesh", None)
        if st.get("installed"):
            state = st.get("state") or {}
            running = bool(st.get("running"))
            peers = state.get("peers") or []
            conn = sum(1 for p in peers if p.get("connected"))
            lbl.config(text=(
                f"{'● 运行' if running else '○ 已停止'} · SYSTEM 服务 · "
                f"驱动 {st.get('driver', 0)} · "
                f"虚拟 IP {state.get('vip', c.get('mesh_vip', MESH_VIP_DEF))} · "
                f"组 {state.get('group', c.get('mesh_group', MESH_GROUP_DEF))} · "
                f"peer {conn}/{len(peers)}"),
                fg=self.GRN if running else self.DIM)
            if btn:
                btn.config(text="■ 停止 Mesh" if int(c.get("mesh", 1))
                           else "▶ 启动 Mesh")
        else:
            svc = getattr(self, "mesh_svc", None)
            if svc and svc.alive:
                d = svc.status()
                peers = d.get("peers") or []
                conn = sum(1 for p in peers if p.get("connected"))
                lbl.config(text=f"运行 · 虚拟 IP {d.get('vip')} · 组 {d.get('group')} · "
                                f"peer {conn}/{len(peers)} · 公钥 {d.get('pub', '')[:12]}…",
                           fg=self.GRN)
                if btn:
                    btn.config(text="■ 停止 Mesh")
                return
            diag = ({"dll_ok": True, "driver": st.get("driver", 0),
                     "admin": st.get("admin", False)} if quick
                    else MeshService.diagnose())
            lbl.config(text=("○ 未安装 · 内置 Wintun DLL "
                             + ("就绪" if diag.get("dll_ok") else "缺失")
                             + f" · 驱动 {diag.get('driver', 0)} · "
                             + ("管理员" if diag.get("admin") else "普通权限")),
                       fg=self.DIM)
            if btn:
                btn.config(text="⚙ 一键安装 Mesh")

    def _open_session_dock(self):
        """v3.52: 多会话/多屏副窗管理面板。"""
        tk = self.tk
        dlg = tk.Toplevel(self.root)
        dlg.title("会话管理 · 多屏副窗")
        dlg.configure(bg=self.BG)
        dlg.geometry("360x240")
        if not hasattr(self, "session_mgr") or self.session_mgr is None:
            self.session_mgr = SessionManager(on_status=self.log)
        box = tk.Frame(dlg, bg=self.CARD2, padx=10, pady=10)
        box.pack(fill="both", expand=True, padx=12, pady=12)
        label = tk.Label(box, text="当前会话：0", bg=self.CARD2, fg=self.FG,
                         font=(self.FONT, 10), justify="left", anchor="w")
        label.pack(fill="x")
        row = tk.Frame(box, bg=self.CARD2)
        row.pack(fill="x", pady=(8, 0))
        self._btn(row, "＋ 新建会话", lambda: (
            self.session_mgr.open(*self._params()[:3],
                                  codec_mode=(getattr(self, "_codec_var", None).get()
                                              if getattr(self, "_codec_var", None) else CODEC_AUTO),
                                  audio_on=bool(getattr(self, "_audio_var", None).get()
                                                if getattr(self, "_audio_var", None) else True),
                                  quality_prefs={}),
            refresh()), primary=True, small=True).pack(side="left")
        self._btn(row, "全部断开", lambda: (
            self.session_mgr.close_all(), refresh()),
            primary=False, small=True).pack(side="left", padx=(8, 0))
        def refresh():
            ss = self.session_mgr.list_sessions()
            label.config(text="当前会话：" + str(len(ss)) + "\n" +
                         "\n".join(f"  #{x['id']} {x['code']} · {x['link']} · {x['state']}"
                                   for x in ss) or "当前会话：0")
            dlg.after(1000, refresh)
        refresh()

    def _refresh_displays(self):
        """v3.39: 枚举本机显示器并显示列表（虚拟显示器装好后可见）。"""
        if not getattr(self, "vd_list", None):
            return
        try:
            names = _enum_display_names()
            if not names:
                self.vd_list.config(text="枚举失败（权限或系统限制）")
                return
            lines = []
            for i, (dev, primary, active) in enumerate(names, 1):
                tag = "主屏" if primary else "扩展"
                state = "已启用" if active else "未启用"
                lines.append(f"  {i}. {dev}  [{tag} · {state}]")
            self.vd_list.config(text="\n".join(lines))
        except Exception as e:
            self.vd_list.config(text=f"枚举异常：{e}")

    def _install_vdd(self):
        """v3.39: 引导安装开源 Windows 虚拟显示器驱动（MikeField VDD，
        TailRemote 同款方案）——打开发布页 + 复制安装步骤。驱动装好后在
        设备管理器/显示设置里出现虚拟显示器，点"启用全部显示器"即可。"""
        url = "https://github.com/MikeField/VirtualDisplayDriver/releases"
        steps = ("虚拟显示器安装步骤：\n"
                 "1. 打开下方链接下载最新版安装包\n"
                 "2. 右键安装包 → 以管理员身份运行\n"
                 "3. 安装完成后回到本页点「刷新显示器列表」\n"
                 "4. 点「启用全部显示器」激活虚拟屏")
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:
            pass
        try:
            pyperclip_copy(steps)
            self.set_status("已打开驱动下载页，安装步骤已复制到剪贴板")
        except Exception:
            self.set_status(f"请手动打开：{url}")

    def _enable_all_displays(self):
        """v3.39: 把全部显示器（含虚拟）切换为扩展模式。"""
        ok, msg = _set_extend_topology()
        self.set_status(("已启用全部显示器（扩展模式）" if ok
                         else f"启用失败：{msg}"))
        if ok:
            self.root.after(600, self._refresh_displays)

    def _copy_code(self):
        code = self.e_code.get().strip()
        if not code:
            return
        try:
            pyperclip_copy(code)
            self.log(f"设备代码已复制：{code}")
        except Exception as e:
            self.log(f"复制失败：{e}")

    def _active_link(self):
        """返回当前可用于发文件的连接对象（主控端 viewer / 被控端 host）。"""
        for obj in (self.viewer, self.host):
            if obj and obj.ch and obj.ch.alive:
                return obj
        return None

    def _send_files_to_peer(self, paths, drop_pt=None, dest=None):
        """把文件路径列表发给对端（两端共用，带连接检查）。
        v3.18.4: dest=对方目标目录绝对路径（来自"选择保存位置"对话框），
        None 时用对端默认接收目录。
        """
        paths = [p for p in paths if p and os.path.exists(p)]
        if not paths:
            return
        link = self._active_link()
        if not link:
            self.log("还没连上，文件未发送")
            return
        # dest 非空才传，兼容旧版 send_files 签名（无 dest 参数）
        kwargs = {"drop_pt": drop_pt}
        if dest:
            kwargs["dest"] = dest
        threading.Thread(target=link.send_files,
                         args=(paths,), kwargs=kwargs,
                         daemon=True).start()
        self.log(f"正在发送 {len(paths)} 个文件"
                 + (f" → 对方 {dest}" if dest else " → 对方默认目录") + "…")

    def _send_file_dialog(self):
        """📎 发文件：选文件 → 选对方保存位置（v3.18.4）→ 发送。"""
        from tkinter import filedialog
        paths = filedialog.askopenfilenames(title="选择要发送到对端的文件")
        if not paths:
            return
        self._choose_remote_dest(list(paths))

    def _choose_remote_dest(self, paths):
        """v3.18.4: 弹"选择对方保存位置"对话框——列出对方常用目录与子目录，
        也可手动输入路径；确定后带 dest 发送。对方无响应/取消则退回默认目录。
        目录列表异步到达（T_DIR_REPLY），用 after 轮询队列，绝不阻塞 mainloop。"""
        tk = self.tk
        import queue as _queue
        link = self._active_link()
        if not link:
            self.log("还没连上，文件未发送")
            return
        dlg = tk.Toplevel(self.root)
        dlg.title("选择对方保存位置")
        dlg.resizable(False, False)
        dlg.transient(self.root)
        dlg.configure(bg=self.CARD)
        try:
            dlg.iconbitmap(default="")
        except Exception:
            pass
        tk.Label(dlg, text=f"发送 {len(paths)} 个文件到对方的：",
                 bg=self.CARD, fg=self.FG,
                 font=(self.FONT, 10, "bold")).pack(anchor="w", padx=14, pady=(12, 6))

        path_var = tk.StringVar(value="")
        path_entry = tk.Entry(dlg, textvariable=path_var, bg=self.CARD2,
                              fg=self.FG, insertbackground=self.ACC,
                              relief="flat", bd=6, font=(self.FONT, 9), width=42)
        path_entry.pack(fill="x", padx=14)
        tk.Label(dlg, text="对方目录（双击进入）：", bg=self.CARD, fg=self.DIM,
                 font=(self.FONT, 8)).pack(anchor="w", padx=14, pady=(8, 2))
        lst_frame = tk.Frame(dlg, bg=self.CARD2, highlightbackground=self.LINE,
                             highlightthickness=1)
        lst_frame.pack(fill="both", padx=14)
        lst = tk.Listbox(lst_frame, bg=self.CARD2, fg=self.FG,
                         selectbackground=self.ACC, font=(self.FONT, 9),
                         height=8, relief="flat")
        lst.pack(side="left", fill="both", expand=True, padx=2, pady=2)
        sb = tk.Scrollbar(lst_frame, command=lst.yview)
        sb.pack(side="right", fill="y")
        lst.config(yscrollcommand=sb.set)

        state = {"dirs": [], "cur": "", "done": False}
        q = _queue.Queue()
        link._dir_reply_q = q

        def fill(rep):
            state["dirs"] = rep.get("dirs") or []
            state["cur"] = rep.get("path", "")
            path_var.set(state["cur"])
            lst.delete(0, "end")
            if rep.get("error"):
                lst.insert("end", f"⚠ {rep['error']}")
            else:
                if state["cur"]:
                    lst.insert("end", "📁 ..（上级）")
                for d in state["dirs"]:
                    lst.insert("end", "📁 " + d.get("name", ""))

        def poll():
            if dlg.winfo_exists() == 0:
                return
            got = None
            while True:
                try:
                    got = q.get_nowait()
                except _queue.Empty:
                    break
            if got is not None:
                fill(got)
            dlg.after(150, poll)

        def request(path_text=""):
            try:
                link.ch.send(T_DIR_REQ, path_text.encode("utf-8"))
            except Exception:
                self.log("目录请求失败，将用对方默认目录")

        def on_dbl(e):
            sel = lst.curselection()
            if not sel:
                return
            i = sel[0]
            if state["dirs"] and i == 0 and state["cur"]:
                parent = os.path.dirname(state["cur"])
                request(parent if parent != state["cur"] else "")
            elif 0 <= i < len(state["dirs"]) + (1 if state["cur"] else 0):
                off = 1 if state["cur"] else 0
                d = state["dirs"][i - off]
                request(d.get("path", ""))

        def confirm():
            if state["done"]:
                return
            state["done"] = True
            dest = path_var.get().strip()
            dlg.destroy()
            self._send_files_to_peer(paths, dest=(dest or None))

        def cancel():
            state["done"] = True
            dlg.destroy()
            self.log("已取消发送")

        lst.bind("<Double-Button-1>", on_dbl)
        brow = tk.Frame(dlg, bg=self.CARD)
        brow.pack(fill="x", padx=14, pady=10)
        self._btn(brow, "取消", cancel, primary=False, small=True).pack(
            side="right")
        self._btn(brow, "确定发送", confirm, primary=True, small=True).pack(
            side="right", padx=(0, 8))
        dlg.protocol("WM_DELETE_WINDOW", cancel)
        dlg.after(100, poll)
        request("")   # 请求常用根目录

    def _setup_tk_drop(self, widget):
        """让 Tk 窗口【及所有子控件】接收 WM_DROPFILES，拖入即发给对端。

        关键修复：Tk 窗口内容是各种子控件（Frame/Label/Button），每个都是
        独立 HWND。旧代码只对 self.root 顶层注册 DragAcceptFiles，鼠标拖
        放实际落在子控件上——和十字光标/控制端拖放同一根因，根本收不到。
        必须枚举 root 的全部后代窗口逐个注册 + 子类化。

        子类化严格幂等：按 hwnd 存各自原过程（_tk_drop_orig_map），一个
        回调处理所有窗口。重复子类化 → CallWindowProc 调回自己 → 堆崩溃。

        v3.18.2: 已禁用——用户要求移除"拖文件到窗口即发送"入口。
        文件发送改用 UI 上的 📎 发文件按钮（_send_file_dialog），
        彻底不再 DragAcceptFiles / 子类化 Tk 子窗口，杜绝误触发与崩溃。
        """
        if sys.platform != "win32":
            return
        if getattr(self, "_drop_disabled", True):   # v3.18.2: 默认禁用
            return
        try:
            widget.update_idletasks()
            u32 = ctypes.windll.user32
            sh32 = ctypes.windll.shell32
            u32.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                              ctypes.c_void_p]
            u32.SetWindowLongPtrW.restype = ctypes.c_void_p
            u32.CallWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                            ctypes.c_uint, ctypes.c_void_p,
                                            ctypes.c_void_p]
            u32.CallWindowProcW.restype = ctypes.c_ssize_t
            u32.DefWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                           ctypes.c_void_p, ctypes.c_void_p]
            u32.DefWindowProcW.restype = ctypes.c_ssize_t
            sh32.DragAcceptFiles.argtypes = [ctypes.c_void_p, ctypes.c_bool]
            GWL_WNDPROC, WM_DROPFILES = -4, 0x0233

            root_hwnd = int(widget.winfo_id())
            if not root_hwnd:
                return

            # 枚举 root 及其所有后代 HWND（Tk 每个子控件都是独立窗口）
            hwnds = [root_hwnd]
            ENUMCHILD = ctypes.WINFUNCTYPE(
                ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

            def child_cb(h, lp):
                hwnds.append(int(h))
                return True

            u32.EnumChildWindows(root_hwnd, ENUMCHILD(child_cb), 0)

            # 回调只建一次；每个 hwnd 的原过程分开存，绝不能共用一个
            if not getattr(self, "_tk_drop_cb", None):
                WNDPROCTYPE = ctypes.WINFUNCTYPE(
                    ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_uint,
                    ctypes.c_void_p, ctypes.c_void_p)

                def wndproc(h, msg, wp, lp):
                    if msg == WM_DROPFILES:
                        try:
                            # v3.5：跟控制端一样"拖到哪存哪"。必须在 DragFinish
                            # 之前取拖放点（win32_dropped_files 内部会 DragFinish）。
                            pt = win32_drop_point(wp)
                            files = win32_dropped_files(wp)
                            self._send_files_to_peer(files, drop_pt=pt)
                        except Exception:
                            pass
                        return 0
                    orig = self._tk_drop_orig_map.get(h, 0)
                    if not orig:
                        return u32.DefWindowProcW(h, msg, wp, lp)
                    return u32.CallWindowProcW(orig, h, msg, wp, lp)

                self._tk_drop_cb = WNDPROCTYPE(wndproc)   # 保住引用防 GC
            cb_val = ctypes.cast(self._tk_drop_cb, ctypes.c_void_p).value
            orig_map = getattr(self, "_tk_drop_orig_map", None)
            if orig_map is None:
                orig_map = self._tk_drop_orig_map = {}

            added = 0
            for h in hwnds:
                sh32.DragAcceptFiles(h, True)   # 幂等：重复开启无害
                if h in orig_map:
                    continue                    # 已子类化，跳过防递归
                orig = u32.SetWindowLongPtrW(h, GWL_WNDPROC, self._tk_drop_cb)
                if not orig or orig == cb_val:
                    continue                    # 拿不到原过程/拿到自己 → 跳过
                orig_map[h] = orig
                added += 1
            if added:
                self.log(f"窗口已支持拖入文件发送（{len(hwnds)} 个窗口）")
        except Exception as e:
            self.log(f"拖放入口初始化失败：{e}")

    def _choose_recv_dir(self):
        """选择收到文件保存到哪个目录（两端通用）。"""
        from tkinter import filedialog
        d = filedialog.askdirectory(title="选择接收文件保存目录")
        if not d:
            return
        self._recv_dir = d
        for obj in (self.viewer, self.host):
            if obj:
                obj.set_recv_dir(d)
        self.log(f"接收目录：{d}")
        try:
            self._recv_dir_var.set(d)
        except Exception:
            pass

    def _sync_code_big(self):
        """被控端 UI：把输入框里的配对码同步到大字 Label"""
        try:
            self.code_big.config(text=self.e_code.get() or "······")
        except Exception:
            pass

    def _autostart_host_ui(self):
        """被控端启动后自动调用 start_host，无需用户点按钮"""
        if self.host:
            return
        self._sync_code_big()
        self.start_host()

    @staticmethod
    def _set(e, s):
        e.delete(0, "end")
        e.insert(0, s)

    def _params(self):
        return (self.e_ip.get().strip() or HOST_SERVER,
                int(self.e_port.get().strip() or DEF_PORT),
                self.e_code.get().strip() or "666666")

    def log(self, s):
        # 【关键】root.after 在 mainloop 未运行时会抛
        # "main thread is not in main loop"。GUI 点连接后主线程阻塞在
        # Viewer.run()，_net 工作线程调 on_status→log→after 会抛异常并被
        # 杀死 → 收不到画面帧 → 黑屏。必须吞掉，绝不让 GUI 回调搞死工作线程。
        try:
            self.root.after(0, self._log, s)
        except Exception:
            pass

    def _log(self, s):
        self.logbox.config(state="normal")
        self.logbox.insert("end", time.strftime("%H:%M:%S ") + s + "\n")
        self.logbox.see("end")
        self.logbox.config(state="disabled")

    def set_status(self, s):
        color = self.GRN if ("已" in s or "运行" in s or "建立" in s) else \
                self.RED if ("失败" in s or "断开" in s) else self.ORG
        try:
            self.root.after(0, self.status.config,
                            {"text": "● " + s.split("\n")[0][:60], "fg": color})
        except Exception:
            pass
        self.log(s)

    def set_file_progress(self, s):
        """文件传输百分比：只更新进度行，不写日志（避免刷屏）。"""
        try:
            self.root.after(0, self._set_file_progress, s)
        except Exception:
            pass

    def _set_file_progress(self, s):
        try:
            if not hasattr(self, "fileprog"):
                return
            self.fileprog.config(text=s, fg=self.GRN if "100%" in s else self.ACC)
            # v3.38: 空内容不占位，避免撑高连接状态卡片
            if s:
                if not self.fileprog.winfo_ismapped():
                    self.fileprog.pack(fill="x", pady=(2, 0))
                    self._autosize()
            elif self.fileprog.winfo_ismapped():
                self.fileprog.pack_forget()
                self._autosize()
        except Exception:
            pass

    def _update_link_led(self, o):
        """v3.21: 链路指示灯——P2P 蓝灯快闪、中继黄灯慢闪、未连接灰常亮。
        由 _poll_stats 每秒调用；只写 UI，不影响链路。"""
        if not hasattr(self, "link_led"):
            return
        try:
            connected = bool(o) and getattr(o, "_state", "") == "paired"
            if not connected:
                self.link_led.config(text="●", fg=self.DIM)
                self.link_text.config(text="链路：未连接", fg=self.DIM)
                return
            mode = getattr(o, "link_mode", "relay")
            tick = getattr(self, "_led_tick", 0)
            if mode == "p2p":
                # 蓝灯快闪：每秒切换实心/空心
                sym = "●" if tick % 2 == 0 else "○"
                self.link_led.config(text=sym, fg=self.ACC)
                self.link_text.config(text="链路：P2P 直连", fg=self.ACC)
            else:
                # 黄灯慢闪：每 2 秒切换
                sym = "●" if tick % 4 < 2 else "○"
                self.link_led.config(text=sym, fg=self.ORG)
                self.link_text.config(text="链路：中继转发", fg=self.ORG)
        except Exception:
            pass

    def _poll_stats(self):
        """每秒刷新 RTT/带宽显示 + 根据状态机纠正状态灯"""
        # v3.21: 链路指示灯闪烁节拍
        self._led_tick = getattr(self, "_led_tick", 0) + 1
        try:
            o = self.host or self.viewer
            # 文件接收超时检测（两端都可能收文件），避免进度永久卡在百分比
            for obj in (self.host, self.viewer):
                if obj and hasattr(obj, "_check_file_timeout"):
                    obj._check_file_timeout()
            cur = self.status.cget("text")
            if o:
                st = getattr(o, "_state", "idle")
                # 卡在黄字"连接…"但状态机已经走远了——纠正
                if "连接" in cur and "已连接中继" not in cur \
                        and "配对码" not in cur and "已断开" not in cur:
                    if st == "paired":
                        txt = (f"已连接，配对码 {getattr(o, 'code', '?')}"
                               + ("，推流中…" if isinstance(o, Host) else ""))
                        self.status.config(text="● " + txt, fg=self.GRN)
                    elif st == "relay":
                        txt = (f"已连接中继 {getattr(o, 'server', '?')}:"
                               f"{getattr(o, 'port', '?')}，等待配对…")
                        self.status.config(text="● " + txt, fg=self.GRN)
            if o and hasattr(o, "net_stats"):
                rtt, up, dn = o.net_stats()
                if rtt > 0:
                    color = self.GRN if rtt < 80 else \
                            self.ORG if rtt < 150 else self.RED
                    self.netstat.config(
                        text=f"RTT {rtt:4.0f}ms   上行 {up:5.0f}KB/s   下行 {dn:5.0f}KB/s",
                        fg=color)
                    # v3.38: 有网速才占位
                    if not self.netstat.winfo_ismapped():
                        self.netstat.pack(fill="x", pady=(2, 0))
                        self._autosize()
                else:
                    self.netstat.config(text="", fg=self.DIM)
                    if self.netstat.winfo_ismapped():
                        self.netstat.pack_forget()
                        self._autosize()
            else:
                self.netstat.config(text="")
                if self.netstat.winfo_ismapped():
                    self.netstat.pack_forget()
                    self._autosize()
            # v3.21: 链路指示灯——连上才亮，P2P蓝快闪/中继黄慢闪
            self._update_link_led(o)
        except Exception:
            pass
        # 每 3 秒幂等刷新一次拖放注册：覆盖 UI 动态新增/重建的控件。
        # _setup_tk_drop 内部按 hwnd 去重，重复调用不会重复子类化。
        self._tk_drop_tick = getattr(self, "_tk_drop_tick", 0) + 1
        if sys.platform == "win32" and self._tk_drop_tick % 3 == 0:
            try:
                self._setup_tk_drop(self.root)
            except Exception:
                pass
        self.root.after(1000, self._poll_stats)

    def start_server(self):
        if self.relay:
            self.messagebox.showinfo("提示", "中继已在运行")
            return
        try:
            port = int(self.e_port.get().strip() or DEF_PORT)
        except ValueError:
            self.messagebox.showerror("错误", "端口必须是数字")
            return
        self.relay = Relay(port, on_log=self.log)
        threading.Thread(target=self.relay.run, daemon=True).start()
        time.sleep(0.3)
        ip = socket.gethostbyname(socket.gethostname())
        self.set_status(f"中继运行中 端口 {port} 本机IP {ip}")
        self._save_cfg()

    def start_host(self):
        if self.host:
            self.messagebox.showinfo("提示", "被控端已在运行")
            return
        # v3.9: 服务器地址/端口写死，忽略输入框（输入框已禁用显示固定值）
        _, _, c = self._params()
        s, p = HOST_SERVER, HOST_PORT
        codec = getattr(self, "_codec_var", None)
        audio = getattr(self, "_audio_var", None)
        fps = getattr(self, "_fps_var", None)
        res = getattr(self, "_res_var", None)
        vc = getattr(self, "_vcodec_var", None)
        want_auto = (vc.get() == "auto") if vc else True
        extra_cfg = _cfg_read()
        self.host = Host(s, p, c, on_status=self.set_status,
                         codec_mode=(codec.get() if codec else CODEC_AUTO),
                         audio_on=bool(audio.get()) if audio else False,
                         fps_mode=(fps.get() if fps else FPS_30),
                         res_mode=(res.get() if res else RES_NATIVE),
                         video_codec=("h264" if want_auto else vc.get()),
                         encoder_prefer=self._enc_value(),
                         relays=extra_cfg.get("relays", ""),
                         allow_exec=bool(int(extra_cfg.get("allow_exec", 0))))
        self.host.on_progress = self.set_file_progress
        def go():
            try:
                # v3.18.8: 后台探测本机最优编码——在 run() 之前设好，
                # 建会话时会自动通知主控端换对应解码器。
                if want_auto:
                    self.set_status("正在探测本机最优编码（AV1→H265→H264）…")
                    best, enc_name = probe_best_codec(
                        1280, 720, fps=(int(fps.get()) if fps else 30),
                        on_status=self.set_status)
                    if getattr(self, "host", None) is not None:
                        self.host.video_codec = best
                    # 回写 UI 显示实际选中的编码（主线程安全）
                    def show():
                        if getattr(self, "_vcodec_var", None) is not None:
                            self._vcodec_var.set(best)
                    try:
                        self.root.after(0, show)
                    except Exception:
                        pass
                    self.set_status(f"自动选用编码：{best.upper()}（{enc_name}）")
                self.host.run()
            except Exception as e:
                self.set_status(f"被控端失败：{e}")
            finally:
                self.host = None
        threading.Thread(target=go, daemon=True).start()
        self._save_cfg()

    def start_view(self):
        # v3.17.1: 连接中保持主界面显示——Viewer.run() 放子线程，
        # 主线程继续跑 Tk mainloop，界面完全可用（状态/按钮实时响应）。
        # 实测 cv2 5.0 子线程 imshow 渲染正常（PrintWindow 抓到有效画面），
        # 旧版"子线程必黑屏"是老 OpenCV 的限制，当前版本已不成立。
        # 已连接时再点按钮 = 断开。
        if getattr(self, "viewer", None) is not None:
            v = self.viewer
            v.alive = False                   # 会话退出 → 线程收尾
            try:
                if v.ch:
                    v.ch.close()
            except Exception:
                pass
            self.set_status("正在断开…")
            return
        s, p, c = self._params()
        codec = getattr(self, "_codec_var", None)
        audio = getattr(self, "_audio_var", None)
        self._save_cfg()
        # 状态走 log()（root.after 切回主线程），mainloop 在跑所以安全。
        def safe_status(msg):
            self.log(msg)
        prefs = {}
        for k, attr in (("fps", "_fps_var"), ("res", "_res_var"),
                        ("vcodec", "_vcodec_var")):
            var = getattr(self, attr, None)
            if var is not None:
                prefs[k] = var.get()
        # v3.17.6: 连接建立时即把当前编码器偏好同步给被控端
        prefs["enc"] = self._enc_value()
        try:
            self.viewer = Viewer(s, p, c, on_status=safe_status,
                                 codec_mode=(codec.get() if codec else CODEC_AUTO),
                                 audio_on=bool(audio.get()) if audio else True,
                                 quality_prefs=prefs,
                                 relays=_cfg_read().get("relays", ""))
            self.viewer.on_progress = self.set_file_progress
        except Exception as e:
            self.viewer = None
            self.set_status(f"主控端失败：{e}")
            return
        v = self.viewer
        if getattr(self, "btn_connect", None):
            self.btn_connect.config(text="⛔  断开连接")
        self.set_status("正在连接…")

        def go():
            try:
                v.run()
            except Exception as e:
                self.log(f"主控端失败：{e}")
            finally:
                # 回到主线程收尾（ tkinter 只能在主线程操作）
                def done():
                    if self.viewer is v:
                        self.viewer = None
                    if getattr(self, "btn_connect", None):
                        self.btn_connect.config(text="⚡  立即连接")
                    self.set_status("已断开")
                try:
                    self.root.after(0, done)
                except Exception:
                    pass
        threading.Thread(target=go, daemon=True).start()

    def _toggle_autorun(self):
        want = bool(self._autorun_var.get())
        ok, err = autorun_set(want)
        if ok:
            self.log("开机自启已" + ("开启（下次开机自动以被控端启动）"
                                   if want else "关闭"))
        else:
            self.messagebox.showerror("开机自启失败", err)
            self._autorun_var.set(0 if want else 1)  # 回滚

    def _save_cfg(self):
        try:
            d = {"ip": self.e_ip.get(), "port": self.e_port.get(),
                 "code": self.e_code.get(),
                 "role": getattr(self, "role", None)}
            audio = getattr(self, "_audio_var", None)
            codec = getattr(self, "_codec_var", None)
            fps = getattr(self, "_fps_var", None)
            res = getattr(self, "_res_var", None)
            if audio is not None:
                d["audio"] = audio.get()
            if codec is not None:
                d["codec"] = codec.get()
            if fps is not None:
                d["fps"] = fps.get()
            if res is not None:
                d["res"] = res.get()
            vc = getattr(self, "_vcodec_var", None)
            if vc is not None:
                d["vcodec"] = vc.get()
            enc = getattr(self, "_enc_var", None)
            if enc is not None:
                # 存 key（auto/nvenc/wmf/soft），避免显示名文案变化导致失效
                d["enc"] = self.ENC_LABEL_TO_KEY.get(enc.get(), "auto")
            # v3.52/3.53: 保留 CLI 写入的扩展键（relays / allow_exec / privacy / mesh*）
            old = _cfg_read()
            for k in ("relays", "allow_exec", "privacy",
                      "mesh", "mesh_group", "mesh_vip", "mesh_wg_port",
                      "mesh_service", "ui_w", "ui_h", "unlock_svc_code"):
                if k in old:
                    d[k] = old[k]
            json.dump(d, open(cfg_path(), "w"))
        except Exception:
            pass

    def _load_cfg(self):
        try:
            c = json.load(open(cfg_path()))
            # v3.9: 被控端地址/端口写死，不从 cfg 加载（且 Entry 是 disabled）
            if self.role != "host":
                self._set(self.e_ip, c.get("ip", HOST_SERVER))
                self._set(self.e_port, c.get("port", str(DEF_PORT)))
            self._set(self.e_code, c.get("code", "666666"))
            audio = getattr(self, "_audio_var", None)
            codec = getattr(self, "_codec_var", None)
            fps = getattr(self, "_fps_var", None)
            res = getattr(self, "_res_var", None)
            if audio is not None:
                audio.set(int(c.get("audio", 1)))
            if codec is not None:
                codec.set(c.get("codec", "auto"))
            # v3.7: 帧率/分辨率档位（兼容旧 cfg 缺省）
            if fps is not None:
                v = str(c.get("fps", "30"))
                fps.set(v if v in FPS_MAP else "30")   # v3.18: 含 120
            if res is not None:
                v = str(c.get("res", RES_NATIVE))
                res.set(v if v in RES_MODES else RES_NATIVE)
            vc = getattr(self, "_vcodec_var", None)
            if vc is not None:
                v = str(c.get("vcodec", "h264"))
                # v3.18.8: 支持 auto（启动探测）；v3.45: 支持 desk（DC1 自研引擎）
                vc.set(v if v in ("auto", "h264", "h265", "av1", "desk") else "auto")
            # v3.17.6: 编码器偏好（key → 显示名），兼容旧 cfg 缺省 auto
            enc = getattr(self, "_enc_var", None)
            if enc is not None:
                key = str(c.get("enc", "auto"))
                if key not in self.ENC_MAP:
                    key = "auto"
                rev = {v: k for k, v in self.ENC_LABEL_TO_KEY.items()}
                enc.set(rev.get(key, "自动 (NVENC→软编)"))
            if self.role == "host":
                self._sync_code_big()
        except Exception:
            pass

    def _quit(self):
        for o in (self.relay, self.host, self.viewer,
                  getattr(self, "mesh_svc", None)):
            if o:
                try:
                    o.stop()
                except Exception:
                    pass
        # v3.53.4: 记住用户手动调整后的窗口尺寸，下次启动自动恢复
        try:
            w, h = int(self.root.winfo_width()), int(self.root.winfo_height())
            if w >= 200 and h >= 200:
                _cfg_update(ui_w=w, ui_h=h)
        except Exception:
            pass
        self.root.destroy()

    def run(self):
        self.root.mainloop()


# ========================= 入口 =========================
def _gui_role():
    """判断 GUI 角色：优先读 remote.cfg 的 'role' 字段（用户改名后仍正确），
    文件名检测做兜底。返回 'host'/'view'/'relay'/None（三合一）。"""
    if not getattr(sys, "frozen", False):
        return None
    # v3.40: 优先读配置文件——用户改了 exe 名后文件名检测会失效
    try:
        cfg = cfg_path()
        if os.path.isfile(cfg):
            import json as _json
            with open(cfg, "r", encoding="utf-8") as f:
                c = _json.load(f)
            r = c.get("role")
            if r in ("host", "view", "relay"):
                return r
    except Exception:
        pass
    # 兜底：按文件名检测
    name = os.path.basename(sys.executable).lower()
    if "host" in name:
        return "host"
    if "view" in name or "control" in name:
        return "view"
    if "relay" in name or "server" in name:
        return "relay"
    return None


def _autostart_host():
    """开机自启入口：服务器/端口写死，只从 cfg 读配对码等参数。
    无界面、无终端，后台静默运行。"""
    server, port = HOST_SERVER, HOST_PORT   # v3.9: 写死
    try:
        c = json.load(open(cfg_path()))
        code = c.get("code", "666666")
        codec = c.get("codec", CODEC_AUTO)
        audio = bool(c.get("audio", 1))
        fps = c.get("fps", "30")
        res = c.get("res", RES_NATIVE)
    except Exception:
        code = "666666"
        codec, audio = CODEC_AUTO, True
        fps, res = "30", RES_NATIVE
    h = Host(server, port, code, codec_mode=codec, audio_on=audio,
             fps_mode=fps, res_mode=res)
    try:
        h.run()
    except Exception:
        pass


def _probe_hardware():
    """v3.8: 命令行自检模式，打印本机硬件管线能力，便于多设备排查。
    结果同时写入 hw_probe.txt（windowed exe 的 stdout 可能丢失）。"""
    lines = []
    def out(s):
        print(s)
        lines.append(s)


    out("=== Remote 硬件能力探测 ===")
    _load_deps()
    out(f"PyAV: {av.__version__ if av else '不可用'}")
    # 采集
    dx = "不可用"
    if dxcam is not None and sys.platform == "win32":
        try:
            cam = dxcam.create()
            if cam and cam.grab() is not None:
                dx = "可用 (DXGI Desktop Duplication)"
            if cam:
                cam.stop()
        except Exception as e:
            dx = f"失败 ({str(e)[:40]})"
    out(f"采集 DXGI: {dx}")
    out(f"采集 mss : {'可用' if mss else '不可用'}")
    # 编码器：按 v3.17.5 自动选择链列出每档可用性（NVENC→WMF→软编）
    for codec, fam in H264Encoder.CODEC_FAMILY.items():
        chain = fam["hw"] + [fam["sw"]]
        out(f"编码 {codec:5s} 链: {' → '.join(chain)}")
        for name in chain:
            try:
                c = av.codec.CodecContext.create(name, "w")
                c.width, c.height = 64, 64
                c.pix_fmt = ("yuv444p" if name in ("libx264", "libx265")
                             else "yuv420p")
                c.framerate = 30
                if name == "libx264":
                    c.options = {"preset": "ultrafast"}
                c.open()
                out(f"    {name:14s}: 可用 ({c.pix_fmt})")
            except Exception as e:
                out(f"    {name:14s}: 不可用 ({str(e)[:26]})")
    # 解码器：按 v3.17.5 自动选择链显示实际选中项
    for codec in ("h264", "h265", "av1"):
        chain = VideoDecoder.HW[codec] + [VideoDecoder.SOFT[codec]]
        out(f"解码 {codec:5s} 链: {' → '.join(chain)}")
        try:
            d = VideoDecoder(codec)
            hw = any(t in d.name for t in ("cuvid", "_mf", "dav1d"))
            out(f"    自动选中: {d.name} ({'硬解' if hw else '软解'})")
            d.close()
        except Exception as e:
            out(f"    失败: {str(e)[:40]}")
    # 渲染
    out(f"渲染 OpenCL: {'可用' if _GPU_RENDER else '不可用 (CPU)'}")
    # 写文件（windowed exe stdout 可能丢失）
    for base in (os.path.dirname(os.path.abspath(sys.argv[0])), os.getcwd()):
        try:
            p = os.path.join(base, "hw_probe.txt")
            with open(p, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            break
        except Exception:
            continue


def main():
    argv = sys.argv[1:]
    # v3.8: 硬件能力自检（--probe-hw，可在打包 exe 上直接跑）
    if "--probe-hw" in argv:
        try:
            _probe_hardware()
        except Exception as e:
            import traceback
            for base in (os.path.dirname(os.path.abspath(sys.argv[0])), os.getcwd()):
                try:
                    p = os.path.join(base, "hw_probe.txt")
                    with open(p, "w", encoding="utf-8") as f:
                        f.write("PROBE ERROR: " + traceback.format_exc())
                    break
                except Exception:
                    continue
        return
    # 开机自启：隐蔽启动被控端
    if "--autostart-host" in argv:
        _autostart_host()
        return
    # v3.54: SYSTEM 解锁服务（Winlogon 安全桌面仅向 SYSTEM 开放）
    if "--unlock-svc-boot" in argv:
        import argparse as _ap
        _p = _ap.ArgumentParser()
        _p.add_argument("--code", default="666666")
        _a = _p.parse_args([x for x in argv if x != "--unlock-svc-boot"])
        return run_unlock_svc_boot(_a.code)
    if "--install-unlock-svc" in argv:
        import argparse as _ap
        _p = _ap.ArgumentParser()
        _p.add_argument("--code", default=None)
        _a = _p.parse_args([x for x in argv if x != "--install-unlock-svc"])
        _code = _a.code or _cfg_read().get("code", "666666")
        ok, msg = install_unlock_svc(_code)
        print("SYSTEM 解锁服务：" + msg)
        return
    if "--uninstall-unlock-svc" in argv:
        ok, msg = uninstall_unlock_svc()
        print("SYSTEM 解锁服务：" + msg)
        return
    if "--unlock-svc-status" in argv:
        print(json.dumps(unlock_svc_status(), ensure_ascii=False, indent=2))
        return
    # v3.55: SYSTEM Mesh 服务（自动装内置 Wintun 驱动 + 一次提权）
    if "--mesh-svc-boot" in argv:
        import argparse as _ap
        _p = _ap.ArgumentParser()
        _p.add_argument("--group", default=None)
        _p.add_argument("--vip", default=None)
        _p.add_argument("--wg-port", type=int, default=None)
        _a = _p.parse_args([x for x in argv if x != "--mesh-svc-boot"])
        return run_mesh_svc_boot(_a.group, _a.vip, _a.wg_port)
    if "--install-mesh-svc" in argv:
        import argparse as _ap
        _p = _ap.ArgumentParser()
        _p.add_argument("--group", default=None)
        _p.add_argument("--vip", default=None)
        _p.add_argument("--wg-port", type=int, default=None)
        _a = _p.parse_args([x for x in argv if x != "--install-mesh-svc"])
        ok, msg = install_mesh_svc(_a.group, _a.vip, _a.wg_port)
        print("Mesh SYSTEM 服务：" + msg)
        return
    if "--uninstall-mesh-svc" in argv:
        ok, msg = uninstall_mesh_svc()
        print("Mesh SYSTEM 服务：" + msg)
        return
    if "--mesh-svc-status" in argv:
        print(json.dumps(mesh_svc_status(), ensure_ascii=False, indent=2))
        return
    # v3.53.2: 正常停止解锁助手（让 PyInstaller bootloader 清理 _MEI 临时目录）
    if "--stop-unlock-helper" in argv:
        import argparse as _ap
        _p = _ap.ArgumentParser()
        _p.add_argument("--code", default="666666")
        _a = _p.parse_args([x for x in argv
                            if x != "--stop-unlock-helper"])
        ok, msg = _pipe_unlock_send(_a.code, {"action": "quit"})
        print("解锁助手已停止" if ok else f"停止失败：{msg}")
        return
    # v3.39: 锁屏/UAC 远程解锁助手（管理员运行；被控端 UI 按钮会拉起）
    if "--unlock-helper" in argv:
        import argparse as _ap
        _p = _ap.ArgumentParser()
        _p.add_argument("--code", default="666666")
        _a = _p.parse_args([x for x in argv if x != "--unlock-helper"])
        run_unlock_helper(_a.code)
        return
    if argv and argv[0] in ("-h", "--help"):
        argparse.ArgumentParser(
            description="远程桌面 / 中继 / CLI 与 AI Agent 控制").print_help()
        return
    if argv and not argv[0].startswith("--"):
        cfg = _cfg_read()
        p = argparse.ArgumentParser(
            description="远程桌面 / 中继 / CLI 与 AI Agent 控制")
        sub = p.add_subparsers(dest="role", required=True)
        sp = sub.add_parser("server")
        sp.add_argument("--port", type=int, default=DEF_PORT)
        hp = sub.add_parser("host")
        hp.add_argument("--server", default=HOST_SERVER)
        hp.add_argument("--port", type=int, default=HOST_PORT)
        hp.add_argument("--code", default="666666")
        hp.add_argument("--relays", default="",
                        help="备用中继 host:port;host2:port2")
        hp.add_argument("--allow-exec", action="store_true",
                        help="允许 CLI/AI Agent 远程执行命令（默认关闭）")
        vp = sub.add_parser("view")
        vp.add_argument("--server", default=cfg.get("ip", HOST_SERVER))
        vp.add_argument("--port", type=int,
                        default=int(cfg.get("port", DEF_PORT) or DEF_PORT))
        vp.add_argument("--code", default=cfg.get("code", "666666"))
        vp.add_argument("--relays", default="", help="备用中继列表")
        vp.add_argument("--exec", dest="exec_cmd", default=None,
                        help="CLI/AI Agent：单次远程执行命令（需被控端 allow_exec）")
        vp.add_argument("--shot", default=None,
                        help="CLI/AI Agent：单次远程截屏保存 PNG 路径")
        dp = sub.add_parser("doctor", help="一键网络诊断")
        dp.add_argument("--server", default=cfg.get("ip", HOST_SERVER))
        dp.add_argument("--port", type=int,
                        default=int(cfg.get("port", DEF_PORT) or DEF_PORT))
        dp.add_argument("--clock", action="store_true", help="含 HTTP Date 时钟偏移检测")
        dp.add_argument("--json", action="store_true", help="JSON 输出")
        pp = sub.add_parser("privacy", help="控制被控端隐私屏")
        pp.add_argument("--on", dest="on", action="store_true")
        pp.add_argument("--off", dest="off", action="store_true")
        ss = sub.add_parser("sessions", help="查看多会话状态")
        ss.add_argument("--list", action="store_true")
        mp = sub.add_parser("mesh", help="自研 WireGuard Mesh 组网（v3.55 内置 Wintun 驱动）")
        mp.add_argument("--on", action="store_true", help="启动并常驻")
        mp.add_argument("--off", action="store_true", help="停止运行中的 Mesh")
        mp.add_argument("--status", action="store_true", help="查看状态与 Wintun 诊断")
        mp.add_argument("--install-svc", action="store_true", help="安装 SYSTEM Mesh 服务（一次提权）")
        mp.add_argument("--uninstall-svc", action="store_true", help="卸载 SYSTEM Mesh 服务")
        mp.add_argument("--group", default=None, help="Mesh 组 ID")
        mp.add_argument("--vip", default=None, help="虚拟 IP（10.99.0.x）")
        mp.add_argument("--wg-port", type=int, default=None, help="WireGuard UDP 端口")
        mp.add_argument("--server", default=HOST_SERVER)
        mp.add_argument("--server-port", type=int, default=HOST_PORT)
        a = p.parse_args()
        if a.role == "server":
            Relay(a.port).run()
        elif a.role == "host":
            ec = bool(int(cfg.get("allow_exec", 0))) or a.allow_exec
            relays = a.relays or cfg.get("relays", "")
            srv = (a.server if "--server" in sys.argv
                   else cfg.get("ip")) or HOST_SERVER
            port = int(cfg.get("port") or HOST_PORT)
            Host(srv, port, a.code, relays=relays,
                 allow_exec=ec).run()
        elif a.role == "doctor":
            r = run_doctor(a.server, a.port, check_clock=a.clock,
                           on_status=(lambda *x: None) if a.json else debug)
            if a.json:
                print(json.dumps(r, ensure_ascii=False, indent=2))
            else:
                print("建议：" + r["advice"] + "（明细见 debug.log）")
        elif a.role == "privacy":
            want = 1 if a.on else (0 if a.off else
                                   (0 if int(cfg.get("privacy", 0)) else 1))
            _cfg_update(privacy=want)
            print("隐私屏已" + ("开启" if want else "关闭"))
        elif a.role == "mesh":
            upd = {k: v for k, v in (("mesh_group", a.group),
                                     ("mesh_vip", a.vip),
                                     ("mesh_wg_port", a.wg_port))
                   if v is not None}
            if upd:
                _cfg_update(**upd)
            c2 = _cfg_read()
            group = str(c2.get("mesh_group", MESH_GROUP_DEF))
            vip = str(c2.get("mesh_vip", MESH_VIP_DEF))
            wgp = int(c2.get("mesh_wg_port", 51820) or 51820)
            if a.uninstall_svc:
                ok, msg = uninstall_mesh_svc()
                print("Mesh SYSTEM 服务：" + msg)
            elif a.install_svc:
                ok, msg = install_mesh_svc(group, vip, wgp)
                print("Mesh SYSTEM 服务：" + msg)
            elif a.off:
                _cfg_update(mesh=0)
                print("Mesh 关闭指令已下发")
            elif a.on:
                if mesh_svc_status().get("installed"):
                    _cfg_update(mesh=1)
                    subprocess.run(["schtasks", "/Run", "/TN", MESH_SVC_TASK],
                                   capture_output=True, timeout=10, **_sub_nw())
                    print("Mesh 已通过 SYSTEM 服务启动")
                    return
                svc = MeshService(group=group, vip=vip,
                                  server=a.server, port=a.server_port,
                                  wg_port=wgp, on_status=debug)
                if not svc.start():
                    print("Mesh 启动失败：请先运行 `mesh --install-svc` "
                          "或以管理员执行（详见 debug.log）")
                    return
                try:
                    while svc.alive:
                        time.sleep(1)
                except KeyboardInterrupt:
                    pass
                finally:
                    _cfg_update(mesh=0)
                    svc.stop()
            else:
                st = mesh_svc_status()
                st["mesh"] = MeshService(group=group, vip=vip).status()
                print(json.dumps(st, ensure_ascii=False, indent=2))
        elif a.role == "sessions":
            try:
                sp_path = os.path.join(
                    os.path.dirname(os.path.abspath(sys.argv[0])), "sessions.json")
                with open(sp_path, encoding="utf-8") as f:
                    print(json.dumps(json.load(f), ensure_ascii=False, indent=2))
            except Exception:
                print("[]")
        else:
            relays = a.relays or cfg.get("relays", "")
            if a.exec_cmd or a.shot:
                v = Viewer(a.server, a.port, a.code, relays=relays)
                try:
                    if a.exec_cmd:
                        r = v.cli_run(lambda o: o.cli_exec(a.exec_cmd))
                        print(r.get("out", ""), end="")
                        if r.get("err"):
                            print(r["err"], file=sys.stderr)
                        sys.exit(int(r.get("rc", 1)))
                    if a.shot:
                        v.cli_run(lambda o: o.cli_shot(a.shot))
                        print("截屏已保存：" + a.shot)
                finally:
                    v.alive = False
            else:
                Viewer(a.server, a.port, a.code, relays=relays).run()
    else:
        App(role=_gui_role()).run()


if __name__ == "__main__":
    main()

#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""wgmesh.py — v3.53 自研 WireGuard Mesh 引擎

严格按 WireGuard 白皮书实现：
  * Noise_IKpsk2_25519_ChaChaPoly_BLAKE2s 握手（Initiation 148B / Response 92B /
    Cookie Reply 64B / Transport Data >=32B），与官方 WireGuard 协议互通
  * KDF1/KDF2/KDF3、keyed-BLAKE2s MAC、ChaCha20Poly1305 AEAD、XChaCha20Poly1305 Cookie
  * 2 分钟重密钥、10 秒 keepalive、64 位包序号与 64 位重放窗口、TAI64N 抗重放
  * Windows Wintun 虚拟网卡（ctypes，管理员权限），TUN <-> WireGuard 双向转发
  * 基于 allowed_ips 的 Mesh 路由与多端点选择

本模块不依赖 remote.py，可独立测试；由 remote.py 按需导入并接入中继控制平面。
"""

import ctypes
import hashlib
import ipaddress
import json
import os
import queue
import secrets
import socket
import struct
import subprocess
import sys
import threading
import time

try:
    from cryptography.hazmat.primitives.asymmetric import x25519
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    from cryptography.hazmat.primitives import serialization
except ImportError:                                    # pragma: no cover
    x25519 = ChaCha20Poly1305 = serialization = None

try:
    from nacl.bindings import (crypto_aead_xchacha20poly1305_ietf_encrypt as _xae_enc,
                               crypto_aead_xchacha20poly1305_ietf_decrypt as _xae_dec)
except ImportError:                                    # pragma: no cover
    _xae_enc = _xae_dec = None


# ========================= 协议常量（WireGuard 官方规范） =========================
WG_PORT = 51820
WG_MTU = 1420
WG_KEEPALIVE = 10.0
WG_REKEY = 120.0
WG_HANDSHAKE_RETRY = 5.0
WG_COOKIE_TTL = 120.0
WG_REPLAY_WINDOW = 64

WG_CONSTRUCTION = b"Noise_IKpsk2_25519_ChaChaPoly_BLAKE2s"
WG_IDENTIFIER = b"WireGuard v1 zx2c4 Jason@zx2c4.com"
WG_LABEL_MAC1 = b"mac1----"
WG_LABEL_COOKIE = b"cookie--"
WG_ZERO_PSK = b"\x00" * 32

WG_TYPE_INIT, WG_TYPE_RESP, WG_TYPE_COOKIE, WG_TYPE_DATA = 1, 2, 3, 4
WG_INIT_LEN, WG_RESP_LEN, WG_COOKIE_LEN = 148, 92, 64
WG_DEFAULT_SUBNET = "10.99.0.0/24"


# ========================= 密码学原语 =========================
def wg_hash(data):
    return hashlib.blake2s(data, digest_size=32).digest()


def wg_hmac(key, data):
    """HMAC-Blake2s(key, input, 32) = BLAKE2s(input, key=key, digest_size=32)"""
    return hashlib.blake2s(data, key=key, digest_size=32).digest()


def wg_mac(key, data):
    """MAC(key, input) = Keyed-Blake2s(key, input, 16)"""
    return hashlib.blake2s(data, key=key, digest_size=16).digest()


def wg_kdf1(key, inp):
    t = wg_hmac(key, inp)
    return wg_hmac(t, b"\x01")


def wg_kdf2(key, inp):
    t = wg_hmac(key, inp)
    ck = wg_hmac(t, b"\x01")
    return ck, wg_hmac(t, ck + b"\x02")


def wg_kdf3(key, inp):
    """返回 (chaining_key, temp2, key) —— 对应规范中 PSK 混合步骤"""
    t = wg_hmac(key, inp)
    ck = wg_hmac(t, b"\x01")
    temp2 = wg_hmac(t, ck + b"\x02")
    return ck, temp2, wg_hmac(t, temp2 + b"\x03")


def wg_aead_enc(key, counter, plain, ad=b""):
    nonce = b"\x00" * 4 + int(counter).to_bytes(8, "little")
    return ChaCha20Poly1305(key).encrypt(nonce, plain, ad)


def wg_aead_dec(key, counter, cipher, ad=b""):
    nonce = b"\x00" * 4 + int(counter).to_bytes(8, "little")
    return ChaCha20Poly1305(key).decrypt(nonce, cipher, ad)


def wg_xaead_enc(key, nonce, plain, ad=b""):
    if _xae_enc is None:
        raise RuntimeError("PyNaCl 不可用，无法生成 Cookie Reply")
    return _xae_enc(plain, ad, nonce, key)


def wg_xaead_dec(key, nonce, cipher, ad=b""):
    if _xae_dec is None:
        raise RuntimeError("PyNaCl 不可用，无法验证 Cookie Reply")
    return _xae_dec(cipher, ad, nonce, key)


def wg_dh(priv, pub):
    return x25519.X25519PrivateKey.from_private_bytes(priv).exchange(
        x25519.X25519PublicKey.from_public_bytes(pub))


def wg_pubkey(priv):
    return x25519.X25519PrivateKey.from_private_bytes(priv).public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def wg_genkey():
    k = x25519.X25519PrivateKey.generate()
    priv = k.private_bytes(serialization.Encoding.Raw,
                           serialization.PrivateFormat.Raw,
                           serialization.NoEncryption())
    return priv, k.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def wg_tai64n():
    """12 字节 TAI64N 时间戳（0x400000000000000a + unix_sec + 4B ns）"""
    now = time.time()
    sec = int(now)
    ns = int((now - sec) * 1e9)
    return (0x400000000000000A + sec).to_bytes(8, "big") + ns.to_bytes(4, "big")


def wg_mac1_key(peer_static_pub):
    return wg_hash(WG_LABEL_MAC1 + peer_static_pub)


def wg_cookie_key(static_pub):
    return wg_hash(WG_LABEL_COOKIE + static_pub)


# ========================= 会话与重放窗口 =========================
class WgSession:
    """已建立会话：发送/接收密钥、计数器与 64 位滑动重放窗口。"""

    def __init__(self, our_index, peer_index, send_key, recv_key):
        self.our_index = our_index
        self.peer_index = peer_index
        self.send_key = send_key
        self.recv_key = recv_key
        self.send_counter = 0
        self.recv_counter = 0
        self.replay_bitmap = 0
        self.created = time.time()
        self.last_handshake = self.created
        self.last_tx = self.created
        self.last_rx = self.created
        self.lock = threading.Lock()

    def next_send_counter(self):
        with self.lock:
            c = self.send_counter
            self.send_counter += 1
            self.last_tx = time.time()
            return c

    def accept_counter(self, c):
        """返回 True 表示序号新鲜（非重放），并推进窗口。"""
        if c < 0 or c >= (1 << 64):
            return False
        with self.lock:
            if c >= self.recv_counter:
                shift = min(64, c - self.recv_counter)
                self.replay_bitmap = ((self.replay_bitmap << shift) | 1) & (
                    (1 << WG_REPLAY_WINDOW) - 1)
                self.recv_counter = c + 1
                self.last_rx = time.time()
                return True
            diff = self.recv_counter - c
            if diff >= WG_REPLAY_WINDOW:
                return False
            bit = 1 << (diff - 1)
            if self.replay_bitmap & bit:
                return False
            self.replay_bitmap |= bit
            self.last_rx = time.time()
            return True


# ========================= Noise_IKpsk2 握手 =========================
class WgHandshake:
    """一次进行中的握手状态；严格按 WireGuard 白皮书两消息流程。"""

    def __init__(self, static_priv, static_pub, psk=WG_ZERO_PSK,
                 peer_static_pub=None, role="init"):
        self.static_priv = static_priv
        self.static_pub = static_pub
        self.psk = psk
        self.peer_static_pub = peer_static_pub
        self.role = role
        self.chaining_key = wg_hash(WG_CONSTRUCTION)
        self.hash = wg_hash(self.chaining_key + WG_IDENTIFIER)
        # Noise_IK 预消息只有响应方静态公钥：发起方用对端公钥，响应方用自身公钥
        mix_pub = (peer_static_pub if role == "init" else static_pub)
        if mix_pub is not None:
            self.hash = wg_hash(self.hash + mix_pub)
        self.eph_priv = None
        self.eph_pub = None
        self.peer_eph_pub = None
        self.sender_index = secrets.randbits(32)
        self.receiver_index = 0
        self.cookie = None
        self.cookie_at = 0.0
        self.last_mac1 = None

    @staticmethod
    def _data_keys(ck):
        t1 = wg_hmac(ck, b"")
        t2 = wg_hmac(t1, b"\x01")
        t3 = wg_hmac(t1, t2 + b"\x02")
        return t2, t3

    def make_initiation(self, responder_pub):
        """发起方构造 148 字节 Handshake Initiation。"""
        if self.peer_static_pub is None:
            self.peer_static_pub = responder_pub
            self.hash = wg_hash(self.hash + responder_pub)
        self.eph_priv, self.eph_pub = wg_genkey()
        self.hash = wg_hash(self.hash + self.eph_pub)
        self.chaining_key = wg_kdf1(self.chaining_key, self.eph_pub)

        ck, key = wg_kdf2(self.chaining_key,
                          wg_dh(self.eph_priv, responder_pub))
        self.chaining_key = ck
        enc_static = wg_aead_enc(key, 0, self.static_pub, self.hash)
        self.hash = wg_hash(self.hash + enc_static)

        ck, key = wg_kdf2(self.chaining_key,
                          wg_dh(self.static_priv, responder_pub))
        self.chaining_key = ck
        enc_ts = wg_aead_enc(key, 0, wg_tai64n(), self.hash)
        self.hash = wg_hash(self.hash + enc_ts)

        body = (struct.pack("<II", WG_TYPE_INIT, self.sender_index)
                + self.eph_pub + enc_static + enc_ts)
        mac1 = wg_mac(wg_mac1_key(responder_pub), body)
        cookie = (self.cookie if self.cookie and
                  time.time() - self.cookie_at < WG_COOKIE_TTL else None)
        mac2 = wg_mac(cookie, body + mac1) if cookie else b"\x00" * 16
        self.last_mac1 = mac1
        return body + mac1 + mac2

    def respond_to_initiation(self, msg):
        """响应方处理 148 字节 Initiation，返回 (resp_msg, session, ts)。
        peer_static_pub 必须在 __init__ 中指定（Noise_IK 已知发起方公钥）。"""
        if len(msg) != WG_INIT_LEN or self.peer_static_pub is None:
            raise ValueError("init length or unknown peer")
        mtype, peer_idx = struct.unpack_from("<II", msg, 0)
        if mtype != WG_TYPE_INIT:
            raise ValueError("init type")
        body, mac1, mac2 = msg[:116], msg[116:132], msg[132:148]
        if mac1 != wg_mac(wg_mac1_key(self.static_pub), body):
            raise ValueError("mac1")
        if self.cookie and time.time() - self.cookie_at < WG_COOKIE_TTL:
            if mac2 != wg_mac(self.cookie, body + mac1):
                raise ValueError("mac2")
        self.receiver_index = peer_idx
        self.peer_eph_pub = msg[8:40]
        enc_static, enc_ts = msg[40:88], msg[88:116]

        self.eph_priv, self.eph_pub = wg_genkey()
        self.hash = wg_hash(self.hash + self.peer_eph_pub)
        self.chaining_key = wg_kdf1(self.chaining_key, self.peer_eph_pub)

        # 对应发起方 DH(init_eph_priv, responder.static_public)
        ck, key = wg_kdf2(self.chaining_key,
                          wg_dh(self.static_priv, self.peer_eph_pub))
        self.chaining_key = ck
        pub = wg_aead_dec(key, 0, enc_static, self.hash)
        if pub != self.peer_static_pub:
            raise ValueError("static key mismatch")
        self.hash = wg_hash(self.hash + enc_static)

        ck, key = wg_kdf2(self.chaining_key,
                          wg_dh(self.static_priv, pub))
        self.chaining_key = ck
        ts = wg_aead_dec(key, 0, enc_ts, self.hash)
        self.hash = wg_hash(self.hash + enc_ts)

        # Second message: Response
        self.hash = wg_hash(self.hash + self.eph_pub)
        self.chaining_key = wg_kdf1(self.chaining_key, self.eph_pub)
        self.chaining_key = wg_kdf1(
            self.chaining_key, wg_dh(self.eph_priv, self.peer_eph_pub))
        self.chaining_key = wg_kdf1(
            self.chaining_key, wg_dh(self.eph_priv, pub))
        ck, temp2, key = wg_kdf3(self.chaining_key, self.psk)
        self.chaining_key = ck
        self.hash = wg_hash(self.hash + temp2)
        enc_nothing = wg_aead_enc(key, 0, b"", self.hash)
        self.hash = wg_hash(self.hash + enc_nothing)

        body2 = struct.pack("<III", WG_TYPE_RESP, self.sender_index,
                            self.receiver_index) + self.eph_pub + enc_nothing
        mac1_2 = wg_mac(wg_mac1_key(pub), body2)
        mac2_2 = (wg_mac(self.cookie, body2 + mac1_2)
                  if self.cookie and time.time() - self.cookie_at < WG_COOKIE_TTL
                  else b"\x00" * 16)
        t2, t3 = self._data_keys(self.chaining_key)
        # 规范：responder.receiving_key = t2, sending_key = t3
        sess = WgSession(self.sender_index, self.receiver_index, t3, t2)
        return body2 + mac1_2 + mac2_2, sess, ts

    def process_response(self, msg):
        """发起方处理 92 字节 Response；返回 WgSession。"""
        if len(msg) != WG_RESP_LEN:
            raise ValueError("resp length")
        mtype, sender_idx, recv_idx = struct.unpack_from("<III", msg, 0)
        if mtype != WG_TYPE_RESP or recv_idx != self.sender_index:
            raise ValueError("resp indices")
        body, mac1 = msg[:60], msg[60:76]
        # 规范：响应包的 mac1 使用【发起方】静态公钥派生密钥
        if mac1 != wg_mac(wg_mac1_key(self.static_pub), body):
            raise ValueError("mac1")
        self.peer_eph_pub = msg[12:44]
        enc_nothing = msg[44:60]
        self.hash = wg_hash(self.hash + self.peer_eph_pub)
        self.chaining_key = wg_kdf1(self.chaining_key, self.peer_eph_pub)
        self.chaining_key = wg_kdf1(
            self.chaining_key, wg_dh(self.eph_priv, self.peer_eph_pub))
        self.chaining_key = wg_kdf1(
            self.chaining_key, wg_dh(self.static_priv, self.peer_eph_pub))
        ck, temp2, key = wg_kdf3(self.chaining_key, self.psk)
        self.chaining_key = ck
        self.hash = wg_hash(self.hash + temp2)
        wg_aead_dec(key, 0, enc_nothing, self.hash)
        self.hash = wg_hash(self.hash + enc_nothing)
        t2, t3 = self._data_keys(self.chaining_key)
        # 规范：initiator.sending_key = t2, receiving_key = t3
        return WgSession(self.sender_index, sender_idx, t2, t3)


def wg_handshake_pair(psk=WG_ZERO_PSK):
    """本地生成一对设备并完成完整 Noise_IKpsk2 握手，
    返回 (init_priv, init_pub, resp_priv, resp_pub, init_session, resp_session)。"""
    ipriv, ipub = wg_genkey()
    rpriv, rpub = wg_genkey()
    ini = WgHandshake(ipriv, ipub, psk, peer_static_pub=rpub)
    init_msg = ini.make_initiation(rpub)
    resp = WgHandshake(rpriv, rpub, psk, peer_static_pub=ipub, role="resp")
    resp_msg, r_sess, _ = resp.respond_to_initiation(init_msg)
    i_sess = ini.process_response(resp_msg)
    return ipriv, ipub, rpriv, rpub, i_sess, r_sess


# ========================= Wintun 虚拟网卡 =========================
class WintunAdapter:
    """ctypes 封装 Wintun.dll，需要管理员权限与已安装的 Wintun 驱动。
    DLL 查找顺序：显式路径 > WINTUN_DLL 环境变量 > 当前目录 > 常见安装目录。"""

    def __init__(self, dll_path=None, on_status=None):
        self.on_status = on_status or (lambda *a: None)
        self.dll = None
        self.adapter = None
        self.session = None
        self.read_event = None
        self.name = "RemoteMesh"
        self.tunnel = "RemoteMeshTunnel"
        self.dll_path = self._find_dll(dll_path)

    @staticmethod
    def _dll_ok(p):
        """校验 DLL 架构与导出（跳过 32 位/损坏的 wintun.dll，避免 WinError 193）。"""
        try:
            d = ctypes.WinDLL(p)
            d.WintunGetRunningDriverVersion.restype = ctypes.c_uint32
            d.WintunGetRunningDriverVersion()
            return True
        except Exception:
            return False

    @staticmethod
    def _find_dll(path=None):
        # v3.55: 优先使用随程序打包的官方签名 wintun.dll（0.14.1 amd64），
        # 不再依赖用户机器上第三方软件安装的路径
        meipass = getattr(sys, "_MEIPASS", "")
        app_dir = (os.path.dirname(sys.executable)
                   if getattr(sys, "frozen", False)
                   else os.path.dirname(os.path.abspath(__file__)))
        cands = ([path] if path else []) + [
            os.path.join(meipass, "wintun", "wintun.dll") if meipass else "",
            os.path.join(meipass, "wintun.dll") if meipass else "",
            os.path.join(app_dir, "wintun", "wintun.dll"),
            os.path.join(app_dir, "wintun.dll"),
            os.environ.get("WINTUN_DLL", ""),
            os.path.join(os.getcwd(), "wintun.dll"),
            r"C:\Program Files\WireGuard\wintun.dll",
        ]
        if sys.platform == "win32":
            import glob as _glob
            for base in (r"C:\Program Files\Tencent\Androws\Application",
                         r"C:\Program Files (x86)\Tencent\Androws\Application"):
                cands += _glob.glob(os.path.join(base, "*", "xyacc", "wintun.dll"))
        for p in cands:
            if p and os.path.isfile(p) and WintunAdapter._dll_ok(p):
                return p
        return None

    @staticmethod
    def available():
        return sys.platform == "win32" and bool(WintunAdapter._find_dll())

    @staticmethod
    def driver_version(dll_path=None):
        p = WintunAdapter._find_dll(dll_path)
        if not p:
            return 0
        try:
            d = ctypes.WinDLL(p)
            d.WintunGetRunningDriverVersion.restype = ctypes.c_uint32
            return int(d.WintunGetRunningDriverVersion())
        except Exception:
            return 0

    @staticmethod
    def diagnose():
        """v3.55: 返回 DLL / 驱动 / 权限诊断，供 UI 与 CLI 显示（10s 缓存）。"""
        now = time.time()
        c = WintunAdapter._diagnose_cache
        if c.get("data") and now - c.get("ts", 0) < 10.0:
            return dict(c["data"])
        p = WintunAdapter._find_dll()
        drv = WintunAdapter.driver_version()
        admin = False
        system = False
        if sys.platform == "win32":
            try:
                admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
            except Exception:
                pass
            try:
                import win32security
                tok = win32security.OpenProcessToken(
                    win32security.GetCurrentProcess(),
                    win32security.TOKEN_QUERY)
                sid = win32security.GetTokenInformation(
                    tok, win32security.TokenUser)[0]
                system = str(sid) == "S-1-5-18"
            except Exception:
                pass
        data = {"dll": p, "dll_ok": bool(p), "driver": drv,
                "admin": admin, "system": system}
        WintunAdapter._diagnose_cache = {"ts": now, "data": data}
        return dict(data)

    _diagnose_cache = {"ts": 0.0, "data": None}

    def _bind(self):
        if self.dll is not None:
            return True
        if not self.dll_path:
            self.on_status("Mesh：未找到内置 wintun.dll（请检查安装包完整性）")
            return False
        d = ctypes.WinDLL(self.dll_path, use_last_error=True)
        d.WintunCreateAdapter.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p,
                                          ctypes.c_void_p]
        d.WintunCreateAdapter.restype = ctypes.c_void_p
        d.WintunOpenAdapter.argtypes = [ctypes.c_wchar_p]
        d.WintunOpenAdapter.restype = ctypes.c_void_p
        d.WintunCloseAdapter.argtypes = [ctypes.c_void_p]
        d.WintunStartSession.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        d.WintunStartSession.restype = ctypes.c_void_p
        d.WintunEndSession.argtypes = [ctypes.c_void_p]
        d.WintunGetReadWaitEvent.argtypes = [ctypes.c_void_p]
        d.WintunGetReadWaitEvent.restype = ctypes.c_void_p
        d.WintunReceivePacket.argtypes = [ctypes.c_void_p,
                                          ctypes.POINTER(ctypes.c_uint32)]
        d.WintunReceivePacket.restype = ctypes.c_void_p
        d.WintunReleaseReceivePacket.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        d.WintunAllocateSendPacket.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        d.WintunAllocateSendPacket.restype = ctypes.c_void_p
        d.WintunSendPacket.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        d.WintunDeleteDriver.argtypes = []
        d.WintunGetRunningDriverVersion.restype = ctypes.c_uint32
        self.dll = d
        return True

    def start(self, vip, prefix=24):
        if not self._bind():
            return False
        # v3.55: Wintun 0.14.1 的 WHQL 驱动内嵌在签名 wintun.dll 中，
        # WintunCreateAdapter 会在需要时自动安装驱动。因此不能在调用前
        # 以 driver_version()==0 拒绝启动（否则形成永远无法安装的死锁）。
        err = 0
        self.adapter = self.dll.WintunCreateAdapter(self.name, self.tunnel, None)
        if not self.adapter:
            err = ctypes.get_last_error()
            self.adapter = self.dll.WintunOpenAdapter(self.name)
        if not self.adapter:
            if err in (5, 1314):
                why = f"需要管理员或 SYSTEM 权限（WinError {err}）"
            else:
                why = f"WinError {err}"
            self.on_status(f"Mesh：Wintun 适配器创建失败，{why}")
            return False
        drv = int(self.dll.WintunGetRunningDriverVersion() or 0)
        self.session = self.dll.WintunStartSession(self.adapter, 0x400000)
        if not self.session:
            self.on_status(f"Mesh：Wintun 会话启动失败（WinError "
                           f"{ctypes.get_last_error()}）")
            return False
        self.read_event = self.dll.WintunGetReadWaitEvent(self.session)
        try:
            _nw = {"creationflags": 0x08000000} if sys.platform == "win32" else {}
            subprocess.run(
                ["netsh", "interface", "ipv4", "set", "address",
                 f"name={self.name}", "static", vip,
                 "255.255.255.0" if prefix == 24 else "255.255.0.0"],
                capture_output=True, timeout=8, **_nw)
            subprocess.run(
                ["netsh", "interface", "ipv4", "set", "dnsservers",
                 f"name={self.name}", "static", "127.0.0.1",
                 "validate=no", "register=none"],
                capture_output=True, timeout=8, **_nw)
        except Exception:
            pass
        self.on_status(f"Mesh 虚拟网卡已启动：{self.name} · {vip}/{prefix} · "
                       f"Wintun 驱动 {drv}")
        return True

    def read(self, wait_ms=200):
        if not self.session:
            return None
        n = ctypes.c_uint32()
        p = self.dll.WintunReceivePacket(self.session, ctypes.byref(n))
        if not p:
            if ctypes.get_last_error() in (0, 232):
                ctypes.WinDLL("kernel32").WaitForSingleObject(
                    self.read_event, wait_ms)
            return None
        try:
            return ctypes.string_at(p, n.value)
        finally:
            self.dll.WintunReleaseReceivePacket(self.session, p)

    def write(self, packet):
        if not self.session:
            return False
        p = self.dll.WintunAllocateSendPacket(self.session, len(packet))
        if not p:
            return False
        ctypes.memmove(p, packet, len(packet))
        self.dll.WintunSendPacket(self.session, p)
        return True

    def close(self, delete_adapter=False):
        if self.session:
            try:
                self.dll.WintunEndSession(self.session)
            except Exception:
                pass
            self.session = None
        if self.adapter:
            if delete_adapter:
                try:
                    self.dll.WintunDeleteDriver()
                except Exception:
                    pass
            try:
                self.dll.WintunCloseAdapter(self.adapter)
            except Exception:
                pass
            self.adapter = None


# ========================= WireGuard UDP 设备 =========================
class WgDevice:
    """一个 WireGuard 节点：管理静态密钥、握手、加密数据面与 peer 会话。"""

    def __init__(self, priv=None, pub=None, port=WG_PORT, psk=WG_ZERO_PSK,
                 bind_host="0.0.0.0", on_status=None, create_socket=True,
                 relay_send=None):
        if x25519 is None:
            raise RuntimeError("需要 cryptography 库（pip install cryptography）")
        self.static_priv = priv or wg_genkey()[0]
        self.static_pub = pub or wg_pubkey(self.static_priv)
        self.psk = psk
        # v3.53: 中继兜底发送回调 relay_send(target_pub_hex, wg_packet)
        self.relay_send = relay_send
        self.port = port
        self.on_status = on_status or (lambda *a: None)
        self.alive = True
        self.underload = False
        self.cookie_secret = secrets.token_bytes(32)
        self.cookie_secret_at = time.time()
        self.peers = {}          # pub -> {"endpoints", "allowed_ips", "session", "handshake", "last_handshake", "last_ts"}
        self.by_index = {}       # our_index -> (peer_pub, WgSession)
        self.sock = None
        self.rx_q = queue.Queue()
        self.lock = threading.RLock()
        self.bytes_tx = self.bytes_rx = 0
        self.handshakes_ok = 0
        if create_socket:
            self._open_socket(bind_host)

    def _open_socket(self, host):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
        except Exception:
            pass
        try:
            s.bind((host, self.port))
            self.port = s.getsockname()[1]
            self.sock = s
            threading.Thread(target=self._rx_loop, daemon=True).start()
            threading.Thread(target=self._maint_loop, daemon=True).start()
        except OSError as e:
            s.close()
            self.on_status(f"Mesh WireGuard UDP {host}:{self.port} 绑定失败：{e}")

    def add_peer(self, pub, endpoints=(), allowed_ips=()):
        with self.lock:
            p = self.peers.setdefault(pub, {"endpoints": [], "allowed_ips": [],
                                            "session": None, "handshake": None,
                                            "last_handshake": 0, "last_ts": None,
                                            "cookie": None})
            for ep in endpoints:
                t = (ep[0], int(ep[1]))
                if t not in p["endpoints"]:
                    p["endpoints"].append(t)
            for cidr in allowed_ips:
                if cidr not in p["allowed_ips"]:
                    p["allowed_ips"].append(cidr)
            return p

    def set_endpoints(self, pub, endpoints):
        with self.lock:
            p = self.peers.get(pub)
            if p:
                p["endpoints"] = [(e[0], int(e[1])) for e in endpoints]

    def _rotate_cookie(self):
        if time.time() - self.cookie_secret_at > WG_COOKIE_TTL:
            self.cookie_secret = secrets.token_bytes(32)
            self.cookie_secret_at = time.time()

    def _send_raw(self, packet, addr):
        if self.sock and addr:
            try:
                self.sock.sendto(packet, addr)
            except OSError:
                pass

    def _send_wire(self, pub, packet, addr=None):
        """优先直连；直连尚未证实可达时同时经中继兜底（DERP-lite）。
        对端 WireGuard 64 位重放窗口自动去重，双发不会产生重复 IP 包。"""
        with self.lock:
            p = self.peers.get(pub)
            if addr is None and p and p["endpoints"]:
                addr = p["endpoints"][0]
            direct_ok = bool(p and time.time() - p.get("direct_rx_at", 0) < 10)
        if addr:
            self._send_raw(packet, addr)
        if self.relay_send and not direct_ok:
            try:
                self.relay_send(pub, packet)
            except Exception:
                pass

    def initiate(self, peer_pub, addr=None):
        """主动向指定 peer 发起 Noise_IKpsk2 握手。"""
        with self.lock:
            p = self.peers.get(peer_pub)
            if not p:
                return False
            hs = WgHandshake(self.static_priv, self.static_pub, self.psk,
                             peer_static_pub=peer_pub)
            hs.cookie = p.get("cookie")
            msg = hs.make_initiation(peer_pub)
            p["handshake"] = hs
            p["last_initiate"] = time.time()
            target = addr or (p["endpoints"][0] if p["endpoints"] else None)
            self._send_wire(peer_pub, msg, target)
            return True

    def process_packet(self, packet, addr=None):
        """处理入站 WireGuard 包；数据面解密成功后 put 到 rx_q: (peer_pub, plain)。"""
        if len(packet) < 4:
            return
        mtype = struct.unpack_from("<I", packet, 0)[0]
        self._rotate_cookie()
        if mtype == WG_TYPE_INIT:
            self._on_init(packet, addr)
        elif mtype == WG_TYPE_RESP:
            self._on_resp(packet, addr)
        elif mtype == WG_TYPE_COOKIE:
            self._on_cookie(packet, addr)
        elif mtype == WG_TYPE_DATA:
            self._on_data(packet, addr)

    def _on_init(self, msg, addr):
        if len(msg) != WG_INIT_LEN:
            return
        body, mac1, mac2 = msg[:116], msg[116:132], msg[132:148]
        if mac1 != wg_mac(wg_mac1_key(self.static_pub), body):
            return
        peer_idx = struct.unpack_from("<I", msg, 4)[0]
        if self.underload:
            # Cookie Reply：cookie = MAC(secret, sender_ip)，XAEAD 加密
            secret = self.cookie_secret if addr is None else wg_mac(
                self.cookie_secret, str(addr[0]).encode())
            nonce = secrets.token_bytes(24)
            enc = wg_xaead_enc(wg_cookie_key(self.static_pub), nonce, secret, mac1)
            self._send_raw(struct.pack("<II", WG_TYPE_COOKIE, peer_idx)
                           + nonce + enc, addr)
            return
        # Noise_IK 已知发起方公钥：遍历已登记 peer 尝试解密（AEAD 认证即身份）
        with self.lock:
            candidates = [(pub, p) for pub, p in self.peers.items()
                          if p.get("cookie") is None or
                          mac2 == wg_mac(p["cookie"], body + mac1)]
        for pub, p in candidates:
            try:
                hs = WgHandshake(self.static_priv, self.static_pub, self.psk,
                                 peer_static_pub=pub, role="resp")
                resp, sess, ts = hs.respond_to_initiation(msg)
                break
            except Exception:
                continue
        else:
            return
        with self.lock:
            cur = self.peers.get(pub)
            if not cur:
                return
            if cur["last_ts"] is not None and ts <= cur["last_ts"]:
                return                       # TAI64N 抗重放
            cur["last_ts"] = ts
            old = cur["session"]
            if old:
                self.by_index.pop(old.our_index, None)
            cur["session"] = sess
            cur["handshake"] = None
            cur["last_handshake"] = time.time()
            self.by_index[sess.our_index] = (pub, sess)
            if addr and addr not in cur["endpoints"]:
                cur["endpoints"].insert(0, addr)
            if addr:
                cur["direct_rx_at"] = time.time()
            ep = cur["endpoints"][0] if cur["endpoints"] else None
        self.handshakes_ok += 1
        self._send_wire(pub, resp, ep)

    def _on_resp(self, msg, addr):
        if len(msg) != WG_RESP_LEN:
            return
        recv_idx = struct.unpack_from("<I", msg, 8)[0]
        with self.lock:
            match = None
            for pub, p in self.peers.items():
                hs = p.get("handshake")
                if hs and hs.sender_index == recv_idx:
                    match = (pub, p, hs)
                    break
        if not match:
            return
        pub, p, hs = match
        try:
            sess = hs.process_response(msg)
        except Exception:
            return
        with self.lock:
            old = p["session"]
            if old:
                self.by_index.pop(old.our_index, None)
            p["session"] = sess
            p["handshake"] = None
            p["last_handshake"] = time.time()
            self.by_index[sess.our_index] = (pub, sess)
            if addr and addr not in p["endpoints"]:
                p["endpoints"].insert(0, addr)
            if addr:
                p["direct_rx_at"] = time.time()
        self.handshakes_ok += 1

    def _on_cookie(self, msg, addr):
        if len(msg) != WG_COOKIE_LEN:
            return
        recv_idx, nonce = struct.unpack_from("<I24s", msg, 4)
        enc = msg[36:64]
        with self.lock:
            for p in self.peers.values():
                hs = p.get("handshake")
                if hs and hs.sender_index == recv_idx and hs.last_mac1:
                    try:
                        secret = wg_xaead_dec(
                            wg_cookie_key(self.static_pub), nonce, enc, hs.last_mac1)
                        p["cookie"] = secret
                        hs.cookie = secret
                        hs.cookie_at = time.time()
                    except Exception:
                        pass
                    break

    def _on_data(self, msg, addr=None):
        if len(msg) < 32:
            return
        recv_idx, counter = struct.unpack_from("<IQ", msg, 4)
        with self.lock:
            item = self.by_index.get(recv_idx)
        if not item:
            return
        peer_pub, sess = item
        if addr:
            p = self.peers.get(peer_pub)
            if p:
                p["direct_rx_at"] = time.time()
        if not sess.accept_counter(counter):
            return
        try:
            plain = _strip_wg_padding(wg_aead_dec(sess.recv_key, counter, msg[16:]))
        except Exception:
            return
        self.bytes_rx += len(plain)
        self.rx_q.put((peer_pub, plain))

    def encrypt(self, peer_pub, plain):
        """用当前会话加密一个 IP 包，返回完整 WireGuard Data 报文。"""
        with self.lock:
            p = self.peers.get(peer_pub)
            sess = p.get("session") if p else None
        if not sess:
            return None
        payload = plain + b"\x00" * ((-len(plain)) % 16)
        c = sess.next_send_counter()
        ct = wg_aead_enc(sess.send_key, c, payload)
        self.bytes_tx += len(payload)
        return struct.pack("<IIQ", WG_TYPE_DATA, sess.peer_index, c) + ct

    def decrypt(self, packet):
        """供中继传输层直接喂入加密包；返回 (peer_pub, plain) 或 None。"""
        self.process_packet(packet)
        try:
            return self.rx_q.get_nowait()
        except queue.Empty:
            return None

    def _rx_loop(self):
        while self.alive and self.sock:
            try:
                pkt, addr = self.sock.recvfrom(65535)
            except OSError:
                break
            self.process_packet(pkt, addr)

    def _maint_loop(self):
        while self.alive:
            time.sleep(1.0)
            now = time.time()
            with self.lock:
                items = list(self.peers.items())
            for pub, p in items:
                sess = p.get("session")
                has_path = bool(p["endpoints"] or self.relay_send)
                if sess and now - sess.last_tx >= WG_KEEPALIVE:
                    ka = self.encrypt(pub, b"")
                    if ka and has_path:
                        self._send_wire(pub, ka)
                if ((not sess or now - sess.last_handshake >= WG_REKEY) and
                        has_path and now - p.get("last_initiate", 0) >= 3):
                    self.initiate(pub)

    def close(self):
        self.alive = False
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None


# ========================= Mesh 节点：TUN + 路由 + 控制平面 =========================
def ipv4_dst(pkt):
    if len(pkt) < 20 or (pkt[0] >> 4) != 4:
        return None
    return socket.inet_ntoa(pkt[16:20])


def ipv4_src(pkt):
    if len(pkt) < 20 or (pkt[0] >> 4) != 4:
        return None
    return socket.inet_ntoa(pkt[12:16])


def _strip_wg_padding(raw):
    """WireGuard Data 明文为 IP 包 + 全零填充，按 IPv4 总长还原原始包。"""
    if len(raw) >= 20 and (raw[0] >> 4) == 4:
        total = struct.unpack_from(">H", raw, 2)[0]
        if 20 <= total <= len(raw):
            return raw[:total]
    return raw.rstrip(b"\x00")


def _ip_in_cidr(ip, cidr):
    try:
        return ipaddress.IPv4Address(ip) in ipaddress.ip_network(cidr, False)
    except Exception:
        return False


class WgMeshNode:
    """自研 WireGuard Mesh 节点：WgDevice + Wintun + allowed_ips 路由 + 发现回调。"""

    def __init__(self, vip, subnet=WG_DEFAULT_SUBNET, port=WG_PORT,
                 group="666666", wintun_dll=None, on_status=None,
                 discovery_send=None, advertised_endpoint="", relay_send=None):
        self.vip = vip
        self.subnet = subnet
        self.group = group
        self.on_status = on_status or (lambda *a: None)
        self.discovery_send = discovery_send or (lambda payload: None)
        self.advertised_endpoint = advertised_endpoint
        self.device = WgDevice(port=port, on_status=self.on_status,
                               relay_send=relay_send)
        self.tun = WintunAdapter(dll_path=wintun_dll, on_status=self.on_status)
        self.alive = False
        self.threads = []

    def announce(self):
        """广播本节点身份/公钥/虚拟 IP/公网端点，经中继控制平面发给同组节点。"""
        msg = {"t": "mesh_hello", "group": self.group,
               "pub": self.device.static_pub.hex(), "vip": self.vip,
               "port": self.device.port,
               "endpoint": self.advertised_endpoint}
        try:
            self.discovery_send(json.dumps(msg).encode())
        except Exception:
            pass
        return msg

    def on_peer_hello(self, data):
        """收到对端 Hello：登记 peer、allowed_ips 路由、端点并触发握手。"""
        try:
            o = json.loads(data.decode()) if isinstance(data, (bytes, bytearray)) else data
        except Exception:
            return None
        if o.get("t") != "mesh_hello" or o.get("group") != self.group:
            return None
        pub, vip = o.get("pub", ""), o.get("vip", "")
        if len(pub) != 64 or not vip:
            return None
        try:
            bytes.fromhex(pub)
            ipaddress.IPv4Address(vip)
        except Exception:
            return None
        eps = []
        ep = o.get("endpoint") or ""
        if ":" in ep:
            h, _, p = ep.rpartition(":")
            if p.isdigit():
                eps.append((h, int(p)))
        elif o.get("port"):
            eps.append(("", int(o["port"])))
        pub_b = bytes.fromhex(pub)
        self.device.add_peer(pub_b, endpoints=eps, allowed_ips=[vip + "/32"])
        self.device.initiate(pub_b)
        return pub

    def _route_peer(self, dst):
        with self.device.lock:
            for pub, p in self.device.peers.items():
                if any(_ip_in_cidr(dst, c) for c in p["allowed_ips"]):
                    return pub, (p["endpoints"][0] if p["endpoints"] else None)
        return None, None

    def _tun_to_wire(self):
        while self.alive:
            pkt = self.tun.read(200)
            if not pkt or not self.alive:
                continue
            dst = ipv4_dst(pkt)
            if not dst:
                continue
            pub, ep = self._route_peer(dst)
            if not pub:
                continue
            wire = self.device.encrypt(pub, pkt)
            if not wire:
                self.device.initiate(pub, ep)
                continue
            if ep or self.device.relay_send:
                self.device._send_wire(pub, wire, ep)

    def _wire_to_tun(self):
        while self.alive:
            try:
                pub, plain = self.device.rx_q.get(timeout=0.2)
            except queue.Empty:
                continue
            if not plain:
                continue                     # keepalive
            src = ipv4_src(plain)
            if src:
                with self.device.lock:
                    p = self.device.peers.get(pub)
                    allowed = list(p["allowed_ips"]) if p else []
                if not any(_ip_in_cidr(src, c) for c in allowed):
                    continue
            self.tun.write(plain)

    def start(self):
        if not self.tun.start(self.vip):
            return False
        self.alive = True
        self.threads = [threading.Thread(target=self._tun_to_wire, daemon=True),
                        threading.Thread(target=self._wire_to_tun, daemon=True)]
        for t in self.threads:
            t.start()
        self.announce()
        return True

    def status(self):
        with self.device.lock:
            peers = []
            for pub, p in self.device.peers.items():
                s = p.get("session")
                phex = pub.hex() if isinstance(pub, (bytes, bytearray)) else str(pub)
                peers.append({"pub": phex[:16] + "…", "vip": p["allowed_ips"],
                              "endpoints": p["endpoints"],
                              "connected": s is not None,
                              "last_handshake": round(p["last_handshake"], 1)})
        return {"vip": self.vip, "pub": self.device.static_pub.hex(),
                "port": self.device.port, "driver": self.tun.driver_version(),
                "adapter": self.tun.name if self.tun.session else None,
                "bytes_rx": self.device.bytes_rx, "bytes_tx": self.device.bytes_tx,
                "peers": peers}

    def stop(self, delete_adapter=False):
        self.alive = False
        self.tun.close(delete_adapter=delete_adapter)
        self.device.close()

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
remote_server.py — v3 云中继（Linux/宝塔，零第三方依赖）
======================================================
用法：  python3 remote_server.py [端口，默认59666]

与 Windows 版 remote.exe 的 `server` 角色同协议：
  * 5字节头 (4长+1型) + 负载
  * hello 明文，之后负载 AES-CTR 加密（中继只转发不解密）
  * 配对码一致即双向转发；双方都是"拨出"连接，穿透 NAT
  * 一方断开时把另一方也踢掉，让两端一起重连

v3 新增：HELLO 带 udp_port，WELCOME 带对方 P2P 端点(JSON)，
  两端据此 UDP 打洞直连；旧版客户端忽略 WELCOME 负载，兼容不受影响。

v3.2 新增：同端口 UDP STUN 反射。客户端用打洞 socket 发 "RS?"+tag，
  服务端回 "RS!"+tag+公网IP(4)+端口(2)，让客户端拿到 NAT 映射后的
  真实公网端点，显著提升 P2P 打洞成功率。UDP 绑不上不影响 TCP 中继。

v3.3 新增（提升打洞成功率）：WELCOME 下发【全部候选端点】而非单个。
  端点来源：客户端上报的 STUN/UPnP 公网端点 + TCP 源 IP + udp_port。
  云中继 UDP 常被安全组封，STUN 拿不到，但全锥 NAT 下 TCP 源 IP 配
  打洞端口往往可达——多候选一起打，谁先回 PONG 用谁。旧客户端只读
  ip/port 字段，完全兼容。

v3.20 新增（移植 nps 端口预测打洞）：STUN 在连续 3 个 UDP 端口
  [PORT, PORT+1, PORT+2] 都回射。对称 NAT 对不同目标端口分配不同
  映射端口，客户端据此推断端口增量、预测对端端口，突破对称 NAT。
  需要在安全组放行 PORT+1 / PORT+2 两个 UDP 端口。
  旧客户端只探主端口，行为不变，完全兼容。

宝塔部署见 README-宝塔.md
"""

import json
import socket
import struct
import sys
import threading

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 59666
STUN_PORT_SPAN = 2          # v3.20: 额外监听 PORT+1, PORT+2（共3个端口）
T_HELLO, T_WELCOME = 0x01, 0x0C
T_PING, T_PONG = 0x08, 0x09
T_MESH_HELLO, T_MESH_PKT = 0x21, 0x22
STUN_Q, STUN_A = b"RS?", b"RS!"
sessions = {}          # code -> {"host": conn, "view": conn}
mesh_groups = {}       # v3.53: group -> {conn: {"pub": hex, "hello": bytes}}
lock = threading.Lock()


def _stun_serve_one(port):
    """在单个 UDP 端口回射 STUN（v3.20 拆出，供多端口复用）。"""
    try:
        u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        u.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        u.bind(("0.0.0.0", port))
    except Exception as e:
        print(f"[STUN] UDP 端口 {port} 绑定失败（不影响其它端口）: {e}", flush=True)
        return
    print(f"[STUN] UDP 反射已启动 0.0.0.0:{port}", flush=True)
    while True:
        try:
            data, addr = u.recvfrom(512)
            if data.startswith(STUN_Q) and len(data) >= 10:
                tag = data[3:11]
                resp = (STUN_A + tag + socket.inet_aton(addr[0]) +
                        struct.pack(">H", int(addr[1])))
                u.sendto(resp, addr)
        except Exception:
            continue


def _stun_server():
    """UDP STUN：v3.20 在 [PORT, PORT+STUN_PORT_SPAN] 每个端口都回射，
    供客户端做 nps 式多端口探测推断 NAT 端口增量。
    某个额外端口绑不上（安全组未放行）不影响其它端口。"""
    for off in range(STUN_PORT_SPAN + 1):
        threading.Thread(target=_stun_serve_one,
                         args=(PORT + off,), daemon=True).start()


def _recvn(conn, n):
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise ConnectionError
        buf += chunk
    return buf


def recv_frame(conn):
    """返回 (mtype, payload)；hello 之外不解密，原样转发"""
    n, mtype = struct.unpack(">IB", _recvn(conn, 5))
    return mtype, _recvn(conn, n)


def send_frame(conn, mtype, payload):
    conn.sendall(struct.pack(">IB", len(payload), mtype) + payload)


def _is_global_v6(ip):
    """v3.41: 仅透传可路由公网 IPv6，排除回环/链路本地/ULA/Teredo/6to4。"""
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


def make_relay_ep(hello, src_ip):
    """由 HELLO 构造下发端点：主端点 + 全部候选（含 v6，与客户端同逻辑）。"""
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
    eps, seen = [], set()

    def add(ip, port):
        try:
            ip, port = str(ip).strip(), int(port)
            if ip and port and (ip, port) not in seen:
                seen.add((ip, port))
                eps.append({"ip": ip, "port": port})
        except Exception:
            pass

    for e in (hello.get("eps") or []):
        try:
            add(e.get("ip"), e.get("port"))
        except Exception:
            pass
    add(main["ip"], main["port"])
    add(src_ip, udp_port)
    if not eps:
        eps.append(main)
    out = dict(main)
    out["eps"] = eps
    # v3.41: 透传本端 IPv6 候选（与 remote.py 一致，否则客户端 IPv6 直连不生效）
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


def mesh_handle(conn, addr, group, hello):
    """v3.53: Mesh 节点发现 + WireGuard 密文兜底转发（与 host/view 隔离）。"""
    pub = str(hello.get("pub", "") or "").lower()
    with lock:
        g = mesh_groups.setdefault(group, {})
        if len(g) >= 64 and conn not in g:
            print(f"[mesh!] 组 {group} 已达 64 节点上限，拒绝 {addr[0]}", flush=True)
            return
        g[conn] = {"pub": pub, "hello": None}
        old_hellos = [m["hello"] for c, m in g.items() if c is not conn and m["hello"]]
    print(f"[mesh+] {addr[0]} 组={group} pub={pub[:12] or '?'} 节点={len(g)}", flush=True)
    try:
        for raw in old_hellos:
            try:
                send_frame(conn, T_MESH_HELLO, raw)
            except OSError:
                pass
        conn.settimeout(1.0)
        while True:
            try:
                mtype, data = recv_frame(conn)
            except socket.timeout:
                continue
            if mtype == T_MESH_HELLO:
                try:
                    p = str(json.loads(data.decode()).get("pub", "")).lower()
                except Exception:
                    p = ""
                if p:
                    with lock:
                        cur = mesh_groups.get(group, {}).get(conn)
                        if cur is not None:
                            cur["pub"] = p
                            cur["hello"] = data
                with lock:
                    targets = [c for c in mesh_groups.get(group, {}) if c is not conn]
                for c in targets:
                    try:
                        send_frame(c, T_MESH_HELLO, data)
                    except OSError:
                        pass
            elif mtype == T_MESH_PKT and len(data) > 32:
                target_pub = data[:32].hex()
                with lock:
                    g = mesh_groups.get(group, {})
                    exact = [c for c, m in g.items()
                             if c is not conn and m["pub"] == target_pub]
                    targets = exact if exact else [c for c in g if c is not conn]
                for c in targets:
                    try:
                        send_frame(c, T_MESH_PKT, data)
                    except OSError:
                        pass
            elif mtype == T_PING:
                send_frame(conn, T_PONG, data)
    except Exception as e:
        print(f"[mesh!] {addr[0]} 组={group} 异常："
              f"{type(e).__name__}: {str(e)[:60]}", flush=True)
    finally:
        with lock:
            g = mesh_groups.get(group)
            if g is not None:
                g.pop(conn, None)
                if not g:
                    mesh_groups.pop(group, None)
                left = len(g)
            else:
                left = 0
        print(f"[mesh-] {addr[0]} 组={group} 离开，剩余 {left} 节点", flush=True)


def handle(conn, addr):
    role = code = None
    try:
        conn.settimeout(10)                     # 10s 内必须发 hello，不然踢
        mtype, data = recv_frame(conn)
        if mtype != T_HELLO:
            return
        hello = json.loads(data.decode())
        role, code = hello["role"], hello["code"]
        if role == "mesh":
            mesh_handle(conn, addr, str(code), hello)
            return
        udp_port = int(hello.get("udp_port", 0))  # v3: 客户端 UDP 打洞端口
        # v3.3：主端点 + 全部候选，一起交给对端打洞
        my_ep = make_relay_ep(hello, addr[0])
        with lock:
            s = sessions.setdefault(code, {})
            old = s.get(role)                  # 同角色重连：踢掉旧的
            if old:
                try:
                    old.shutdown(socket.SHUT_RDWR)
                    old.close()
                except Exception:
                    pass
            s[role] = conn
            s[role + "_ep"] = my_ep            # v3: 存端点供打洞交换
        print(f"[+] {addr[0]}:{addr[1]}  {role}  code={code} udp={udp_port}", flush=True)

        # 配对齐了互相通知，并交换 P2P 端点（各自收到"对方"的端点）
        with lock:
            other = "view" if role == "host" else "host"
            peer = s.get(other)
            peer_ep = s.get(other + "_ep", {"ip": "", "port": 0})
        if peer:
            try:
                send_frame(conn, T_WELCOME, json.dumps(peer_ep).encode())
                send_frame(peer, T_WELCOME, json.dumps(my_ep).encode())
                print(f"[ICE] 交换端点 code={code}", flush=True)
            except OSError:
                pass

        conn.settimeout(1.0)                    # 主循环 1s 空转检查退出
        while True:
            try:
                mtype, data = recv_frame(conn)
            except socket.timeout:
                continue
            with lock:
                target = s.get("view" if role == "host" else "host")
            if target:
                try:
                    send_frame(target, mtype, data)
                except OSError:
                    pass
    except Exception as e:
        # v3.43: 记录中继异常类型，便于区分客户端主动断开与中继转发异常
        print(f"[!] {addr[0]} {role or '?'} 中继异常："
              f"{type(e).__name__}: {str(e)[:80]}", flush=True)
    finally:
        # 一方断开，把另一方也踢掉，让对端能感知并走重连逻辑。
        # 关键：只有"自己仍是该角色当前连接"时才算真正断线。重连会新建
        # 连接覆盖 sessions[code][role]，旧连接退出时若仍去踢对端，就会
        # 把刚重连上来的控制端踢下线——表现为"断开后重连不上，必须重启
        # 被控端"。旧连接退出只关自己，绝不碰会话和对端。
        peer = None
        if role and code and role != "mesh":
            with lock:
                s = sessions.get(code)
                is_current = bool(s and s.get(role) is conn)
                if is_current:
                    s.pop(role)
                    peer = s.get("view" if role == "host" else "host")
            print(f"[-] {addr[0]}  {role} 离开 code={code}"
                  + ("" if is_current else "（旧连接，已忽略）"), flush=True)
        if peer:
            try:
                peer.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                peer.close()
            except Exception:
                pass
        try:
            conn.close()
        except Exception:
            pass


def _stat_loop():
    """v3.52: 周期性活跃会话统计，便于判断配对后是否真的在转发。"""
    while True:
        time.sleep(60)
        with lock:
            n = len(sessions)
            roles = sum(len(s) for s in sessions.values())
            mg = sum(len(g) for g in mesh_groups.values())
        print(f"[STAT] 活跃会话 {n} 组 / {roles} 条连接"
              + (f" / Mesh {mg} 节点" if mg else ""), flush=True)


def main():
    threading.Thread(target=_stun_server, daemon=True).start()
    threading.Thread(target=_stat_loop, daemon=True).start()
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", PORT))
    srv.listen(16)
    print(f"remote relay listening on 0.0.0.0:{PORT} (TCP+UDP STUN)", flush=True)
    while True:
        c, a = srv.accept()
        c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        threading.Thread(target=handle, args=(c, a), daemon=True).start()


if __name__ == "__main__":
    main()

"""v3.41 IPv6 直连候选 + 路径一致性确认测试。"""
import json
import socket
import threading
import time
import remote as R

passed = 0
failed = 0


def ok(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS  {name}")
    else:
        failed += 1
        print(f"  FAIL  {name}  {detail}")


print("=== 1. 公网 IPv6 地址过滤 ===")
ok("全球单播 2001:4860::1 可用", R._is_global_v6("2001:4860::1"))
for bad in ("::1", "fe80::1", "fc00::1", "fd12::1", "ff02::1",
            "2001::1", "2002:4860::1", "192.168.1.5", "not-an-ip"):
    ok(f"排除 {bad}", not R._is_global_v6(bad))
ok("_local_v6_addrs 返回列表", isinstance(R._local_v6_addrs(), list))
for ip in R._local_v6_addrs():
    ok(f"枚举结果 {ip} 均为公网 IPv6", R._is_global_v6(ip))


print("=== 2. HELLO / make_relay_ep 透传 v6 候选 ===")
class Owner:
    v6_eps = [{"ip": "2408:8207::1", "port": 50001, "src": "v6"}]
    upnp_ip = ""
    stun_ip = ""
    stun_port = 0

hello = R._hello_p2p_fields(Owner(), {"role": "host"})
ok("HELLO 携带 v6", hello.get("v6") == Owner.v6_eps)
relay_ep = R.make_relay_ep(hello, "1.2.3.4")
ok("中继下发 v6", relay_ep.get("v6") == [{"ip": "2408:8207::1", "port": 50001}])

hello_bad = R.make_relay_ep({"v6": [{"ip": "fe80::1", "port": 9},
                                    {"ip": "2408:8207::2", "port": 7}]}, "1.2.3.4")
ok("中继过滤链路本地 v6", hello_bad.get("v6") == [{"ip": "2408:8207::2", "port": 7}])


print("=== 3. p2p_confirm 路径标签一致性 ===")
class FakeCh:
    def __init__(self, peer=None):
        self.peer = peer
        self.q = __import__("queue").Queue()

    def send(self, mt, data):
        self.peer.q.put((mt, data))

    def recv(self, timeout=1.0):
        return self.q.get(timeout=timeout)


a, b = FakeCh(), FakeCh()
a.peer, b.peer = b, a
res = {}
t = threading.Thread(target=lambda: res.update({"a": R.p2p_confirm(a, 2.0, "v6")}))
t.start()
ok("双端 v6 标签一致 -> 通过", R.p2p_confirm(b, 2.0, "v6"))
t.join()
ok("对端 v6 标签一致 -> 通过", res.get("a") is True)

a, b = FakeCh(), FakeCh()
a.peer, b.peer = b, a
res = {}
t = threading.Thread(target=lambda: res.update({"a": R.p2p_confirm(a, 2.0, "v6")}))
t.start()
ok("本端 v4 / 对端 v6 -> 拒绝", R.p2p_confirm(b, 2.0, "v4") is False)
t.join()
ok("对端同样拒绝", res.get("a") is False)

a, b = FakeCh(), FakeCh()
a.peer, b.peer = b, a
res = {}
t = threading.Thread(target=lambda: res.update({"a": R.p2p_confirm(a, 2.0, "v4")}))
t.start()
ok("兼容旧端 b'ok'", R.p2p_confirm(b, 2.0, "v4") is True)
t.join()
ok("旧端双向通过", res.get("a") is True)


print("=== 4. IPv6 真实打洞（::1 回环） ===")
try:
    s6a = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
    s6a.bind(("::1", 0))
    s6b = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
    s6b.bind(("::1", 0))
    pa, pb = s6a.getsockname(), s6b.getsockname()
    out = {}
    t = threading.Thread(target=lambda: out.update(
        {"r": R._hole_punch("666666", "", 0, sock=s6b,
                            extra_peers=[{"ip": pa[0], "port": pa[1]}],
                            timeout=2.0, rounds=2, on_status=lambda *a: None)}))
    t.start()
    sock, peer = R._hole_punch("666666", "", 0, sock=s6a,
                               extra_peers=[{"ip": pb[0], "port": pb[1]}],
                               timeout=2.0, rounds=2, on_status=lambda *a: None)
    t.join()
    ok("IPv6 打洞双方成功", sock is not None and out["r"][0] is not None)
    ok("IPv6 peer 为 4 元组", peer is not None and len(peer) == 4, str(peer))
    if sock and peer:
        uch = R.UdpChan(sock, peer, None)
        ok("UdpChan 可在 IPv6 通道收发", uch.alive)
        uch.close()
    if out["r"][0]:
        out["r"][0].close()
except Exception as e:
    ok("IPv6 打洞无异常", False, str(e))
finally:
    try:
        s6a.close()
        s6b.close()
    except Exception:
        pass


print("=== 5. _punch_best：IPv6 优先、IPv4 兜底 ===")
try:
    s6a = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
    s6a.bind(("::1", 0))
    s6b = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
    s6b.bind(("::1", 0))
    pa, pb = s6a.getsockname(), s6b.getsockname()
    out = {}
    t = threading.Thread(target=lambda: out.update(
        {"r": R._punch_best("666666",
                            {"v6": [{"ip": pa[0], "port": pa[1]}],
                             "ip": "127.0.0.1", "port": 1},
                            None, s6b, lambda *a: None)}))
    t.start()
    sock, peer, path = R._punch_best(
        "666666", {"v6": [{"ip": pb[0], "port": pb[1]}]},
        None, s6a, lambda *a: None)
    t.join()
    ok("存在 v6 候选且打洞通时使用 v6 路径", path == "v6", f"path={path}")
    ok("对端同样选中 v6", out["r"][2] == "v6", str(out["r"]))
    if sock:
        sock.close()
    if out["r"][0]:
        out["r"][0].close()
except Exception as e:
    ok("_punch_best 无异常", False, str(e))
finally:
    try:
        s6a.close()
        s6b.close()
    except Exception:
        pass

# 无 IPv6 候选时直接走 v4 标签
s4 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s4.bind(("127.0.0.1", 0))
s4.settimeout(0.2)
try:
    sock, peer, path = R._punch_best(
        "666666", {"ip": "127.0.0.1", "port": 9}, s4, None, lambda *a: None)
    ok("无 v6 时进入 IPv4 打洞（超时返回空）", path == "" and sock is None)
finally:
    s4.close()

print(f"\nRESULT: {passed} passed, {failed} failed")
assert failed == 0, f"{failed} tests failed"

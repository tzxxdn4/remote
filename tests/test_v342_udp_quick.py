"""v3.42 UDP 出站受限快速判定测试。"""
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


print("=== 1. 无任何候选时立即返回 ===")
s4 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s4.bind(("127.0.0.1", 0))
t0 = time.time()
sock, peer, path = R._punch_best("666666", {}, s4, None, lambda *a: None, quick=True)
dt = time.time() - t0
ok("空候选立即返回 None", sock is None and path == "")
ok(f"耗时 < 0.3s（实测 {dt:.2f}s）", dt < 0.3)
s4.close()


print("=== 2. quick=True 打洞超时上限 ===")
s4 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s4.bind(("127.0.0.1", 0))
statuses = []
t0 = time.time()
sock, peer, path = R._punch_best(
    "666666", {"ip": "127.0.0.1", "port": 1}, s4, None,
    statuses.append, quick=True)
dt = time.time() - t0
ok("不可达端点打洞失败", sock is None and path == "")
ok(f"耗时 < 3.5s（原 15s，实测 {dt:.2f}s）", dt < 3.5)
ok("给出快速回退状态提示", any("快速尝试" in s for s in statuses), str(statuses))
s4.close()


print("=== 3. quick=True 下 IPv6 仍可成功 ===")
try:
    s6a = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
    s6a.bind(("::1", 0))
    s6b = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
    s6b.bind(("::1", 0))
    pa, pb = s6a.getsockname(), s6b.getsockname()
    out = {}
    t = threading.Thread(target=lambda: out.update(
        {"r": R._punch_best("666666",
                            {"v6": [{"ip": pa[0], "port": pa[1]}]},
                            None, s6b, lambda *a: None, quick=True)}))
    t.start()
    sock, peer, path = R._punch_best(
        "666666", {"v6": [{"ip": pb[0], "port": pb[1]}]},
        None, s6a, lambda *a: None, quick=True)
    t.join()
    ok("IPv6 直连不受 quick 影响", path == "v6" and sock is not None)
    if sock:
        sock.close()
    if out["r"][0]:
        out["r"][0].close()
except Exception as e:
    ok("IPv6 quick 无异常", False, str(e))
finally:
    try:
        s6a.close()
        s6b.close()
    except Exception:
        pass


print(f"\nRESULT: {passed} passed, {failed} failed")
assert failed == 0, f"{failed} tests failed"

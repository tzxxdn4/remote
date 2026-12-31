"""v3.43 TCP 硬断连快速检测与重连测试。"""
import socket
import struct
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


print("=== 1. TCP EOF 时 Chan.alive 立即置 False ===")
srv = socket.socket()
srv.bind(("127.0.0.1", 0))
srv.listen(1)
port = srv.getsockname()[1]
cli = socket.create_connection(("127.0.0.1", port))
conn, _ = srv.accept()
ch = R.Chan(cli)
conn.close()
try:
    ch.recv(timeout=2.0)
    ok("应抛出 ConnectionError", False)
except ConnectionError:
    ok("EOF 抛出 ConnectionError", True)
ok("Chan.alive 同步置 False", ch.alive is False)
ch.close()
srv.close()


print("=== 2. TCP RST 异常时 Chan.alive 立即置 False ===")
srv = socket.socket()
srv.bind(("127.0.0.1", 0))
srv.listen(1)
port = srv.getsockname()[1]
cli = socket.create_connection(("127.0.0.1", port))
conn, _ = srv.accept()
# 设置 SO_LINGER(1,0) 触发 RST 而非 FIN
conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
conn.close()
ch = R.Chan(cli)
try:
    ch.recv(timeout=2.0)
    ok("应抛出 ConnectionError 系异常", False)
except ConnectionError as e:
    ok(f"RST 抛出 {type(e).__name__}", True)
ok("RST 后 Chan.alive 置 False", ch.alive is False)
ch.close()
srv.close()


print("=== 3. Viewer._net 硬断连立即退出并置 _net_dead ===")
class FakeViewer(R.Viewer):
    def __init__(self, ch):
        self.alive = True
        self.ch = ch
        self._net_dead = False
        self._bytes_dn = 0


srv = socket.socket()
srv.bind(("127.0.0.1", 0))
srv.listen(1)
port = srv.getsockname()[1]
cli = socket.create_connection(("127.0.0.1", port))
conn, _ = srv.accept()
conn.close()
ch = R.Chan(cli)
v = FakeViewer(ch)
t0 = time.time()
R.Viewer._net(v)
dt = time.time() - t0
ok("_net 退出并设置 _net_dead=True", v._net_dead is True)
ok(f"耗时 < 0.5s（原 20s 看门狗，实测 {dt:.2f}s）", dt < 0.5)
ch.close()
srv.close()


print(f"\nRESULT: {passed} passed, {failed} failed")
assert failed == 0, f"{failed} tests failed"

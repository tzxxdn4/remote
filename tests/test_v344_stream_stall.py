"""v3.44 首帧后断流关键帧自愈 + P2P 静默断流检测测试。"""
import textwrap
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


print("=== 1. 首帧之后断流仍会重发 T_KF_REQ ===")
src = open("remote.py", encoding="utf-8").read()
start = src.find("            # v3.40 / v3.44: 关键帧丢失自愈")
end = src.find("            # v3.22: 15ms→8ms", start)
block = src[start:end]
ok("关键帧重发已移除 screen is None 门控", "if (self.screen is None" not in block)


class FakeCh:
    def __init__(self):
        self.alive = True
        self.sent = []

    def send(self, mt, data):
        self.sent.append(mt)
        if not self.alive:
            raise OSError("closed")

    def close(self):
        self.alive = False


class FakeViewer(R.Viewer):
    def __init__(self, ch, last_frame_t, last_rx=None):
        self.alive = True
        self.ch = ch
        self.screen = object()   # 非 None：首帧已显示
        self._last_frame_t = last_frame_t
        self._last_rx = last_rx if last_rx is not None else time.time()
        self._last_kf_req_t = 0
        self._net_dead = False
        self._net_exited = False

    def on_status(self, s):
        pass


ns = {"self": FakeViewer(FakeCh(), time.time() - 5.0),
      "time": time, "R": R, "T_KF_REQ": R.T_KF_REQ,
      "debug": lambda *a: None}
exec(textwrap.dedent(block), ns)
ok("screen 非 None 且 5 秒无帧 -> 发出 T_KF_REQ",
   R.T_KF_REQ in ns["self"].ch.sent, str(ns["self"].ch.sent))


print("=== 2. 控制端心跳检测 P2P 静默断流 ===")
ch = FakeCh()
v = FakeViewer(ch, time.time(), last_rx=time.time() - (R.STALE_TIMEOUT + 1))
saved = R.PING_SEC
R.PING_SEC = 0.01
try:
    R.Viewer._heartbeat(v)
finally:
    R.PING_SEC = saved
ok("STALE_TIMEOUT 触发 _net_dead", v._net_dead is True)
ok("通道主动关闭", ch.alive is False)

# 正常心跳不误判（持续刷新 _last_rx，发 3 个 PING 后结束）
class PingCh(FakeCh):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.n = 0

    def send(self, mt, data):
        super().send(mt, data)
        self.n += 1
        self.owner._last_rx = time.time()
        if self.n >= 3:
            self.owner.alive = False


v2 = FakeViewer(None, time.time(), last_rx=time.time())
ch2 = PingCh(v2)
v2.ch = ch2
saved = R.PING_SEC
R.PING_SEC = 0.01
try:
    R.Viewer._heartbeat(v2)
finally:
    R.PING_SEC = saved
ok("正常链路不误判断流", v2._net_dead is False and R.T_PING in ch2.sent)


print("=== 3. _net 静默退出后主循环立即重连 ===")
import socket
srv = socket.socket()
srv.bind(("127.0.0.1", 0))
srv.listen(1)
port = srv.getsockname()[1]
cli = socket.create_connection(("127.0.0.1", port))
conn, _ = srv.accept()
conn.close()
ch3 = R.Chan(cli)
v3 = FakeViewer(ch3, time.time())
R.Viewer._net(v3)
early = (v3._net_dead or
         (v3._net_exited and (not v3.ch or not v3.ch.alive)))
ok("_net 退出置 _net_exited", v3._net_exited is True)
ok("主循环快重连条件成立", early is True)
ch3.close()
srv.close()


print(f"\nRESULT: {passed} passed, {failed} failed")
assert failed == 0, f"{failed} tests failed"

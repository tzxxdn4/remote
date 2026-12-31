"""v3.52 测试：移植 Peteroooooooo/remote-control 四类设计（独立等价实现）
 1) 跨网稳定性：多中继择优 + 路径 500ms 探测 / 2s 快速故障切换
 2) 弱网控制/音频优先：优先级队列 + 音频快通道 + 关键帧冗余
 3) 断连诊断 doctor：DNS/Fake-IP/IPv6/中继 TCP+UDP/出站/时钟
 4) 产品形态：隐私屏、多会话副窗、CLI/AI Agent 子命令与 exec/shot
"""
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import queue

import remote as R

R._load_deps()

passed = failed = 0
src = open("remote.py", encoding="utf-8").read()


def ok(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS  {name}")
    else:
        failed += 1
        print(f"  FAIL  {name}  {detail}")


class FakeConn:
    """可控阻塞的 TCP 连接替身，用于验证优先级队列出队顺序。"""
    def __init__(self, block_evt=None):
        self.sent = []
        self.block_evt = block_evt
        self.timeout = None

    def gettimeout(self):
        return self.timeout

    def settimeout(self, t):
        self.timeout = t

    def sendall(self, data):
        if self.block_evt is not None:
            self.block_evt.wait(2)
        self.sent.append(data)

    def close(self):
        pass


class FakeCh:
    def __init__(self, alive=True, loss=0.0):
        self.alive = alive
        self.sent = []
        self._loss = loss

    def send(self, mt, payload):
        if not self.alive:
            return
        self.sent.append((mt, payload))

    def send_json(self, mt, obj):
        self.send(mt, json.dumps(obj).encode())

    def loss_ratio(self):
        return self._loss

    def close(self):
        self.alive = False


print("=== 1. 协议与优先级分级 ===")
ok("v3.52 协议号不与既有冲突",
   len({R.T_PRIVACY, R.T_PATH_FALLBACK, R.T_EXEC_REQ, R.T_EXEC_REPLY,
        R.T_SHOT_REQ, R.T_SHOT_REPLY}) == 6
   and all(0x1B <= x <= 0x20 for x in (R.T_PRIVACY, R.T_PATH_FALLBACK,
                                        R.T_EXEC_REQ, R.T_EXEC_REPLY,
                                        R.T_SHOT_REQ, R.T_SHOT_REPLY)))
ok("控制消息优先级 0 / 音频 1 / 画面 2",
   R.Chan._prio_of(R.T_MOUSE) == 0 and R.Chan._prio_of(R.T_PING) == 0
   and R.Chan._prio_of(R.T_AUDIO) == 1
   and R.Chan._prio_of(R.T_FRAME_DESK) == 2)
ok("PRIO_VIDEO_MAX_Q 限制积压", R.PRIO_VIDEO_MAX_Q == 4)

blk = threading.Event()
conn = FakeConn(blk)
ch = R.Chan(conn, priority=True)
# 先塞一条让发送线程阻塞在 sendall，再灌入混合消息观察队列排序
ch.send(R.T_FRAME, b"F0")
time.sleep(0.05)
for i in range(6):
    ch.send(R.T_FRAME_DESK, b"V" * (i + 1))
ch.send(R.T_AUDIO, b"AAAA")
ch.send(R.T_MOUSE, b"MMMM")
with ch._pq_cv:
    order = [p[2] for p in sorted(ch._pq)]
    vcnt = sum(1 for p in ch._pq if p[0] == 2)
ok("优先级队列：控制 > 音频 > 画面",
   order[:2] == [R.T_MOUSE, R.T_AUDIO], f"order={order}")
ok("积压时画面帧最多保留 4 条，控制/音频不丢",
   vcnt <= R.PRIO_VIDEO_MAX_Q and R.T_MOUSE in order and R.T_AUDIO in order,
   f"vcnt={vcnt}")
blk.set()
time.sleep(0.1)
mtypes = [d[4] for d in conn.sent]
ch.close()
ok("实际发送顺序：控制与音频抢在积压画面之前",
   mtypes[:3] == [R.T_FRAME, R.T_MOUSE, R.T_AUDIO], f"mtypes={mtypes}")

ok("UdpChan 音频走 F_FAST 通道",
   "T_MOUSE, T_KEY, T_HOTKEY, T_CAPS, T_AUDIO" in src)
ok("UdpChan 控制/音频优先子队列",
   "self._prio_q = queue.Queue()" in src and
   "for q in (self._prio_q, self._fast_q):" in src)
ok("UdpChan 提供 loss_ratio 弱网判据",
   hasattr(R.UdpChan, "loss_ratio"))
# 直接验证优先子队列先于普通快队列交付
s1, s2 = socket.socketpair()
uch = R.UdpChan.__new__(R.UdpChan)
uch._prio_q = queue.Queue()
uch._fast_q = queue.Queue()
uch._pending = {}
uch._gap_since = {}
uch._ready = queue.Queue()
uch._next = 0
uch.alive = True
uch._fast_q.put((R.T_FRAME_DESK, b"V"))
uch._prio_q.put((R.T_AUDIO, b"A"))
ok("recv 优先取控制/音频快包", uch.recv(timeout=0.2) == (R.T_AUDIO, b"A"))
s2.close()

print("=== 2. 跨网稳定性：多中继与快速故障切换 ===")
ok("_parse_relays 去重保序",
   R._parse_relays("a.com", 59666, "b.com:59667;a.com:59666,c.com") ==
   [("a.com", 59666), ("b.com", 59667), ("c.com", 59666)])

srv = R.Relay(0, on_log=lambda *a: None)
# 临时端口：绑定后再取实际端口
srv.srv = socket.socket()
srv.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.srv.bind(("127.0.0.1", 0))
port = srv.srv.getsockname()[1]
srv.srv.listen(8)
srv.port = port
t_relay = threading.Thread(target=srv.run, daemon=True)
t_relay.start()
time.sleep(0.1)
ok("_probe_relay 实测本地中继延迟",
   R._probe_relay(("127.0.0.1", port))[0] is True)
ok("_probe_relay 死端口快速返回",
   R._probe_relay(("127.0.0.1", 1), timeout=0.3)[0] is False)

pool = R.RelayPool([("127.0.0.1", port), ("127.0.0.1", 1)],
                   on_status=lambda *a: None)
eps = pool.rank()
ok("RelayPool.rank 按延迟排序，死节点置尾",
   eps[0] == ("127.0.0.1", port) and ("127.0.0.1", 1) in pool.dead)
pool2 = R.RelayPool([("127.0.0.1", port), ("127.0.0.2", port),
                     ("127.0.0.1", 1)], on_status=lambda *a: None)
pool2.rank()
ok("RelayPool.next_after 切到次优健康节点",
   pool2.next_after(("127.0.0.1", port)) == ("127.0.0.2", port))
ok("多中继拨号失败即轮换（Host/Viewer）",
   "for ep in eps:" in src and "self.relay_pool.mark_dead(ep)" in src)
ok("会话中 P2P 路径 500ms 探测 / 2s 判死",
   R.PATH_PROBE_MS == 500 and R.PATH_DEAD_SEC == 2.0
   and "def _path_guard" in src)
ok("凝视中继 TCP 保活实现快速回退",
   "def _fallback_to_relay" in src and "T_PATH_FALLBACK" in src)

# Viewer 死路径回退（不构造真实 Viewer，避免 GUI/UDP 副作用）
v = R.Viewer.__new__(R.Viewer)
v.on_status = lambda *a: None
v.use_p2p = True
v.link_mode = "p2p"
v.ch = FakeCh()
v._relay_ch = FakeCh()
v._fallback_to_relay("test")
ok("Viewer 死路径 2s 内切回中继并通知对端",
   v.ch is v._relay_ch and v.link_mode == "relay"
   and (R.T_PATH_FALLBACK, b"\x01") in v._relay_ch.sent)
ok("中继侧 [STAT] 周期状态日志",
   "[STAT] 活跃会话" in src)

print("=== 3. 弱网控制/音频优先与关键帧冗余 ===")
h = R.Host.__new__(R.Host)
h._rtts = []
ok("弱网分级：好网=0", h._weak_net_level() == 0)
h.ch = FakeCh(loss=0.06)
ok("弱网分级：4% 重传=1", h._weak_net_level() == 1)
h.ch = FakeCh(loss=0.20)
ok("弱网分级：12% 重传=2", h._weak_net_level() == 2)
h.ch = FakeCh(loss=0.0)
h._rtts = [300.0, 320.0, 310.0]
ok("弱网分级：RTT 中位数 310ms=2", h._weak_net_level() == 2)

h.ch = FakeCh()
h._fec_resend_keyframe(R.T_FRAME_DESK, b"KEYFRAME", delay=0.02)
time.sleep(0.06)
ok("关键帧时间分集冗余（FEC-lite）",
   (R.T_FRAME_DESK, b"KEYFRAME") in h.ch.sent)
ok("弱网只压画面帧率、不阻塞控制/音频",
   "weak_gap = 1.0 if weak == 0 else (1.5 if weak == 1 else 2.5)" in src
   and "if full and weak >= 1:" in src)

print("=== 4. 断连诊断 doctor ===")
r = R.run_doctor("127.0.0.1", port, code="666666",
                 on_status=lambda *a: None, check_clock=False)
ok("doctor 返回完整体检项",
   all(k in r["checks"] for k in ("dns", "ipv6", "relay_tcp",
                                  "relay_udp", "udp_out")))
ok("doctor 正确测出本地中继 TCP 通",
   r["relay_tcp_ms"] >= 0 and r["ok"] is True)
ok("doctor 给出可执行建议", bool(r["advice"]))
ok("doctor 检测 Fake-IP 198.18/15",
   "198.18." in src and "Fake-IP" in src)
ok("doctor 支持 HTTP Date 时钟偏移（≥10 分钟告警）",
   "clock_skew_sec" in src and "skew < 600" in src)
ok("CLI 提供 doctor 子命令",
   'sub.add_parser("doctor"' in src and 'dp.add_argument("--json"' in src)

print("=== 5. 产品形态：隐私屏 / 多会话 / CLI exec+shot ===")
ok("隐私屏使用 WDA_EXCLUDEFROMCAPTURE 避免遮黑远程画面",
   R.PrivacyShield.WDA_EXCLUDEFROMCAPTURE == 0x11
   and "SetWindowDisplayAffinity" in src)
ok("隐私屏有 15 分钟自动解锁看门狗",
   R.PrivacyShield.PRIVACY_MAX_SEC == 900 and "_watchdog" in src)
ps = R.PrivacyShield(on_status=lambda *a: None)
ok("隐私屏默认关闭且 disable 幂等",
   ps.on is False and ps.disable() is False)
ok("被控端支持 T_PRIVACY 与 cfg 联动",
   "elif mtype == T_PRIVACY:" in src and "def _sync_privacy_cfg" in src)
ok("Host.stop 强制解除本地键鼠锁定",
   "self.privacy_shield.disable()" in src)

sm = R.SessionManager(status_path=os.path.join(tempfile.gettempdir(),
                                               "v352_sessions.json"),
                      on_status=lambda *a: None)
f1 = R.Viewer.__new__(R.Viewer)
f1.server, f1.port, f1.code = "h1", 59666, "111111"
f1._state, f1.link_mode, f1.alive = "paired", "p2p", True
f2 = R.Viewer.__new__(R.Viewer)
f2.server, f2.port, f2.code = "h2", 59666, "222222"
f2._state, f2.link_mode, f2.alive = "relay", "relay", True
sm.sessions[1] = f1
sm.sessions[2] = f2
sm._save_status()
ok("SessionManager 多会话隔离与状态落盘",
   len(sm.list_sessions()) == 2
   and os.path.isfile(sm.status_path)
   and len(json.load(open(sm.status_path, encoding="utf-8"))) == 2)
ok("SessionManager 单会话断开",
   sm.close(1) is True and len(sm.list_sessions()) == 1 and f1.alive is False)
sm.close_all()
ok("SessionManager 全部断开", len(sm.list_sessions()) == 0)
ok("独立窗口标题支持多屏副窗", 'win = f"Remote Desk [{code}] #{sid}"' in src)

# Host._handle 的 exec / shot 协议
hs = R.Host.__new__(R.Host)
hs.allow_exec = False
hs.ch = FakeCh()
hs._handle(R.T_EXEC_REQ, b"echo hi")
o = json.loads(hs.ch.sent[-1][1])
ok("默认禁止远程命令执行（allow_exec=0）", o["rc"] == 126)
hs.allow_exec = True
hs._handle(R.T_EXEC_REQ, b"echo hello_v352")
o = json.loads(hs.ch.sent[-1][1])
ok("allow_exec=1 时 exec 返回真实输出",
   o["rc"] == 0 and "hello_v352" in o["out"])
hs._capture = lambda: __import__("numpy").zeros((8, 8, 3), "uint8")
hs._handle(R.T_SHOT_REQ, b"")
ok("shot 返回 PNG 应答",
   hs.ch.sent[-1][0] == R.T_SHOT_REPLY
   and hs.ch.sent[-1][1].startswith(b"\x89PNG"))
ok("CLI 提供 exec / shot / privacy / sessions 子命令",
   all(x in src for x in ('"--exec"', '"--shot"',
                          'sub.add_parser("privacy"',
                          'sub.add_parser("sessions"')))

# cfg 扩展键保留
orig_cfg = R.cfg_path
with tempfile.TemporaryDirectory() as td:
    R.cfg_path = lambda: os.path.join(td, "remote.cfg")
    R._cfg_update(relays="b.com:59667", allow_exec=1, privacy=1)
    R._cfg_update(code="888888")
    c = R._cfg_read()
    ok("cfg 合并写回不丢失扩展键",
       c.get("relays") == "b.com:59667" and c.get("allow_exec") == 1
       and c.get("privacy") == 1 and c.get("code") == "888888")
R.cfg_path = orig_cfg

srv.stop()
srv.srv.close()
time.sleep(0.1)

print(f"\nRESULT: {passed} passed, {failed} failed")
sys.exit(1 if failed else 0)

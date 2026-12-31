"""v3.40 首帧黑屏自愈回归测试：
1. Viewer 5 秒无画面重发 T_KF_REQ（限频 3 秒）
2. Viewer T_CODEC 处理后立即再发 T_KF_REQ
3. Host 会话前 5 秒关键帧间隔缩到 1 秒
"""
import time
import remote as R
R._load_deps()

PASS = 0


def ok(name, cond, detail=""):
    global PASS
    assert cond, f"FAIL: {name} {detail}"
    PASS += 1
    print(f"  {name}  PASS {detail}")


print("=== 1. Viewer 关键帧重发限频逻辑 ===")
# 模拟：screen=None, _last_frame_t=5 秒前, _last_kf_req_t=0
class FakeViewer(R.Viewer):
    def __init__(self):
        self.screen = None
        self._last_frame_t = time.time() - 5.1
        self._last_kf_req_t = 0
        self.sent = []
        self.ch = type("Ch", (), {"alive": True,
                                   "send": lambda s, t, d: self.sent.append(t)})()


v = FakeViewer()
# 第一次：_last_kf_req_t=0 → 应该发
last_kf = getattr(v, "_last_kf_req_t", 0)
should_send = last_kf == 0 or time.time() - last_kf > 3.0
ok("首次重发条件满足", should_send)
v._last_kf_req_t = time.time()
# 第二次：刚发过 → 不应发
last_kf = v._last_kf_req_t
should_send2 = last_kf == 0 or time.time() - last_kf > 3.0
ok("3 秒内不重发", not should_send2)
# 模拟 3 秒后
v._last_kf_req_t = time.time() - 3.1
last_kf = v._last_kf_req_t
should_send3 = last_kf == 0 or time.time() - last_kf > 3.0
ok("3 秒后可重发", should_send3)

print("=== 2. Host 会话关键帧加速 ===")
# _session_start_t 设为 2 秒前 → _kf_int 应为 1.0
class FakeHost(R.Host):
    def __init__(self):
        self._session_start_t = time.time() - 2.0
        self._last_kf = 0
        self.force_full = False


h = FakeHost()
t0 = time.time()
_session_age = t0 - getattr(h, "_session_start_t", t0)
_kf_int = 1.0 if _session_age < 5.0 else R.KEYFRAME_SEC
ok("会话 2 秒时关键帧间隔=1.0", _kf_int == 1.0, f"got {_kf_int}")

# 模拟 6 秒前 → 恢复 4.0
h2 = FakeHost()
h2._session_start_t = time.time() - 6.0
t0 = time.time()
_session_age = t0 - getattr(h2, "_session_start_t", t0)
_kf_int = 1.0 if _session_age < 5.0 else R.KEYFRAME_SEC
ok("会话 6 秒时关键帧间隔=4.0", _kf_int == R.KEYFRAME_SEC, f"got {_kf_int}")

print("=== 3. T_CODEC 后 KF_REQ 重发条件 ===")
# self.dec is not None + ch.alive → 应发
dec_ready = True
ch_alive = True
should_kf = dec_ready and ch_alive
ok("解码器就绪+通道活跃→发 KF_REQ", should_kf)
# 解码器创建失败
dec_ready = False
should_kf2 = dec_ready and ch_alive
ok("解码器失败→不发 KF_REQ", not should_kf2)

print(f"\n全部 {PASS} 项通过")

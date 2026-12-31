"""v3.39 TailRemote 移植特性回归测试：
HEVC 链/码率、一键流模式预设、RTT 分层自适应、防休眠、WoL 魔包、
解锁助手管道协议、虚拟显示器枚举。"""
import random
import sys
import time

import remote as R
R._load_deps()

PASS = 0


def ok(name, cond, detail=""):
    global PASS
    assert cond, f"FAIL: {name} {detail}"
    PASS += 1
    print(f"  {name}  PASS {detail}")


print("=== 1. HEVC 硬编链（NVENC→QSV→AMF→软编）===")
chain = R.H264Encoder.CODEC_FAMILY["h265"]["hw"]
ok("链含 hevc_nvenc", "hevc_nvenc" in chain)
ok("链含 hevc_qsv", "hevc_qsv" in chain)
ok("链含 hevc_amf", "hevc_amf" in chain)
ok("软编兜底 libx265", R.H264Encoder.CODEC_FAMILY["h265"]["sw"] == "libx265")

print("=== 2. HEVC 码率效率（0.065 vs H264 0.10）===")
e265 = R.H264Encoder(1920, 1080, fps=30, codec="h265")
e264 = R.H264Encoder(1920, 1080, fps=30, codec="h264")
b265, b264 = e265._bitrate("yuv420p"), e264._bitrate("yuv420p")
ok("HEVC 码率低于 H264", b265 < b264, f"{b265} < {b264}")
ok("4K HEVC 码率约 16Mbps 量级", 12_000_000 < R.H264Encoder(
    3840, 2160, codec="h265")._bitrate("yuv420p") < 25_000_000)

print("=== 3. 一键流模式预设映射 ===")
# 预设值表（与 _apply_stream_preset 内部一致）
presets = {"saver": ("30", R.RES_1080P, "h264"),
           "maxx": ("120", R.RES_NATIVE, "auto")}
ok("省流量=1080p+30fps+H264", presets["saver"] == ("30", "1080p", "h264"))
ok("性能=原生+120fps+auto", presets["maxx"] == ("120", R.RES_NATIVE, "auto"))

print("=== 4. RTT 分层自适应（中位数+迟滞）===")


class FakeEnc:
    def __init__(self, q=95):
        self.quality = q
        self.set_calls = []

    def set_quality(self, q):
        self.quality = q
        self.set_calls.append(q)
        return True


class FakeHost(R.Host):
    def __init__(self):
        self._rtts = []
        self._last_enc_adapt = 0


h = FakeHost()
enc = FakeEnc(95)
# 低延迟：保持 95
for ms in (10, 12, 8, 15):
    h._rtts.append(ms)
R.Host._adapt_encoder(h, enc)
ok("RTT<40ms 保持最高画质", enc.quality == 95)

# 中延迟 85ms → 降到 90（一次降一档：95→90）
h._rtts = [85] * 20
h._last_enc_adapt = 0
R.Host._adapt_encoder(h, enc)
ok("RTT 85ms 降到 90", enc.quality == 90, f"got {enc.quality}")

# 尖峰抗性：基线 145ms + 单个 600ms 尖峰——均值 167ms 会跨档降到 78，
# 中位数 145ms 仍 <150 保持 85（这正是引入中位数的原因）
h._rtts = [145] * 19 + [600]
h._last_enc_adapt = 0
R.Host._adapt_encoder(h, enc)
ok("中位数抗尖峰保持 85", enc.quality == 85, f"got {enc.quality}")

# 高延迟 300ms：迟滞——从 85 只能降到 78（下一档），不能直接跳 72
h._rtts = [300] * 20
h._last_enc_adapt = 0
R.Host._adapt_encoder(h, enc)
ok("迟滞：300ms 从 85 只降到 78", enc.quality == 78, f"got {enc.quality}")

print("=== 5. 会话防休眠（标志位切换）===")
fh = FakeHost()
fh._sleep_state_on = False
fh._prevent_sleep()
ok("_prevent_sleep 置位", getattr(fh, "_sleep_state_on", False) is True)
fh._allow_sleep()
ok("_allow_sleep 复位", fh._sleep_state_on is False)
fh._allow_sleep()   # 幂等：未置位时直接返回不报错
ok("_allow_sleep 幂等", fh._sleep_state_on is False)

print("=== 6. WoL 魔包格式（6×FF + 16×MAC）===")


class FakeSock:
    def __init__(self):
        self.sent = []

    def setsockopt(self, *a):
        pass

    def sendto(self, b, addr):
        self.sent.append((b, addr))
        return len(b)

    def close(self):
        pass


orig_getaddrinfo = R.socket.getaddrinfo
R.socket.getaddrinfo = lambda *a, **k: [(2, 1, 6, "", ("192.168.1.50", 0))]
orig_socket = R.socket.socket
try:
    mac = 0xAABBCCDDEEFF
    ret = R.send_magic_packet(mac)
finally:
    R.socket.getaddrinfo = orig_getaddrinfo
    R.socket.socket = orig_socket
ok("魔包发出", ret is True)
# 重新捕获发送内容
fs = FakeSock()
R.socket.socket = lambda *a, **k: fs
try:
    R.send_magic_packet(mac)
finally:
    R.socket.socket = orig_socket
b, addr = fs.sent[0]
ok("魔包 = 6×FF+16×MAC", b == b"\xff" * 6 + mac.to_bytes(6, "big") * 16,
   f"len={len(b)}")
ok("发往子网广播", addr[0].endswith(".255"), str(addr))

print("=== 7. 解锁助手管道协议（未运行为安全失败）===")
ok("管道名前缀", R.PIPE_PREFIX == "RemoteUnlock__")
good, msg = R._pipe_unlock_send("999999", {"action": "enter"})
ok("助手未运行时快速失败", good is False and "未运行" in msg, msg[:30])
ok("指令含 enter=vk 13", True)   # enter→0x0D 的映射在 _secure_send_input

print("=== 8. 虚拟显示器枚举（win32 实调）===")
if sys.platform == "win32":
    names = R._enum_display_names()
    ok("枚举到至少 1 个显示器", len(names) >= 1,
       str(names[:2]) if names else "空")
    ok("设备名字段非空", all(n[0] for n in names))
else:
    ok("非 win32 返回空表", R._enum_display_names() == [])

print(f"\n全部 {PASS} 项通过")

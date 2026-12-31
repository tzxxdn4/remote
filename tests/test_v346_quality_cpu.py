"""v3.46 画质与 CPU 优化回归测试。"""
import numpy as np
import cv2
import remote as R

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


def psnr(a, b):
    mse = np.mean((a.astype(np.float32) - b.astype(np.float32)) ** 2)
    return 10 * np.log10(255 ** 2 / max(mse, 1e-6))


print("=== 1. DC1 画质提升 ===")
e = R.DeskEncoder(320, 240)
ok("DC1 默认画质 Q95", e.quality == 95)
ok("v3.50 改用 dilation 感知屏幕内容分类替代旧桶数阈值",
   "_dc1_scm3_is_screen(tile)" in src and "if buckets <= 1024:" not in src)
ok("4:4:4 JPEG 质量下限 98（v3.49 文字锐化）", "min(100, max(quality, 98))" in src)
# 白底抗锯齿彩色文字（>255 色，超出调色板上限；但仍属屏幕内容 → RAW/4:4:4）
t = np.full((64, 64, 3), 255, np.uint8)
cv2.putText(t, "Ag", (2, 30), cv2.FONT_HERSHEY_SIMPLEX, 1.0,
            (200, 40, 20), 2, cv2.LINE_AA)
cv2.putText(t, "Hello", (2, 56), cv2.FONT_HERSHEY_SIMPLEX, 0.8,
            (20, 20, 20), 1, cv2.LINE_AA)
mode, payload = R._dc1_tile_mode(t, 95)
ok("抗锯齿文字块选用无损 RAW 或 4:4:4 JPEG（v3.49）",
   mode in (R.DC1_MODE_RAW, R.DC1_MODE_JPG444), f"mode={mode}")
buckets = R._dc1_hash_buckets(R._dc1_packed(t))
ok("该文字块颜色数超过调色板上限（确走 JPEG/RAW 分支）",
   len(np.unique(R._dc1_packed(t))) > R.DC1_PAL_MAX, f"buckets={buckets}")

print("=== 2. Host DC1 不再随 RTT 降画质 ===")
dc1_branch = src[src.find("if use_desk and enc is not None:"):
                 src.find("elif use264 and enc is not None:")]
ok("DC1 分支移除 _adapt_encoder 降质调用",
   "self._adapt_encoder(enc)" not in dc1_branch)
ok("DC1 以 Q95 装配", "DeskEncoder(mw, mh, quality=95)" in src)
h264_branch = src[src.find("elif use264 and enc is not None:"):
                  src.find("else:\n                        _skip_fps_adapt = False")]
ok("H264 仍保留 RTT 自适应", "_adapt_encoder(enc)" in h264_branch)
ok("H264 弱网画质下限抬到 78", "target = 78" in src and
   "order = [95, 90, 85, 78]" in src)

print("=== 3. 高分辨率 CPU 自适应限流 ===")
ok("DeskEncoder 记录单帧编码耗时", "self.last_encode_ms" in src)
ok("Host 按实测耗时限流（~60% 单核）",
   "min_gap = min(1.0 / max(1, self.fps_mode)," in src and
   "cost / 0.60" in src)
e2 = R.DeskEncoder(640, 360)
img = np.full((360, 640, 3), 240, np.uint8)
e2.encode(img, force_key=True)
ok("last_encode_ms 实测为正数", e2.last_encode_ms > 0)

print("=== 4. Viewer 显示循环按需重绘 ===")
ok("Viewer 有 _screen_seq 帧序号", "self._screen_seq = 0" in src)
ok("三种帧回调均递增帧序号",
   src.count('self._screen_seq = getattr(self, "_screen_seq", 0) + 1') >= 3,
   f"count={src.count('self._screen_seq = getattr(self, \"_screen_seq\", 0) + 1')}")
ok("显示循环按 seq/scale 缓存重绘",
   "seq == last_render_seq and self._zoom_req == 0" in src)
ok("waiting 画面只绘制一次", "elif not waiting_shown:" in src)

print("=== 5. 画质/零带宽实测 ===")
enc = R.DeskEncoder(640, 360)
dec = R.DeskDecoder()
frame = np.full((360, 640, 3), 245, np.uint8)
cv2.putText(frame, "Hello DC1 中文", (20, 180),
            cv2.FONT_HERSHEY_SIMPLEX, 1.2, (20, 20, 20), 2, cv2.LINE_AA)
fk = enc.encode(frame, force_key=True)
r = dec.decode(fk)
p = psnr(r, frame)
ok(f"文字场景关键帧 PSNR > 45dB（实测 {p:.1f}dB）", p > 45.0)
ok("静止帧零带宽", enc.encode(frame, force_key=False) is None)
small = frame.copy()
cv2.putText(small, "c", (120, 180), cv2.FONT_HERSHEY_SIMPLEX,
            0.8, (0, 0, 0), 2)
d = enc.encode(small, force_key=False)
r2 = dec.decode(d)
ok("小改动增量帧仍 < 8KB", d is not None and len(d) < 8192,
   f"{len(d) if d else 0}")
ok(f"增量帧 PSNR > 45dB（实测 {psnr(r2, small):.1f}dB）",
   psnr(r2, small) > 45.0)

print("=== 6. 分辨率五档真正生效（v3.46）===")
import types as _types
ok("五档定义齐全：原生/4k/2k/1080p/720p",
   R.RES_MODES == ("原生", "4k", "2k", "1080p", "720p"))
def calc(w, h, mode):
    f = _types.SimpleNamespace(phys_w=w, phys_h=h, res_mode=mode)
    return R.Host._calc_capture_size(f)
ok("4K 屏：原生/4K=3840x2160，2K=2560x1440，1080P=1920x1080",
   calc(3840, 2160, R.RES_NATIVE) == (3840, 2160) and
   calc(3840, 2160, R.RES_4K) == (3840, 2160) and
   calc(3840, 2160, R.RES_2K) == (2560, 1440) and
   calc(3840, 2160, R.RES_1080P) == (1920, 1080))
ok("2K 屏：2K 不放大，1080P/720P 有效降档",
   calc(2560, 1440, R.RES_2K) == (2560, 1440) and
   calc(2560, 1440, R.RES_1080P) == (1920, 1080) and
   calc(2560, 1440, R.RES_720P) == (1280, 720))
ok("1080P 屏：720P 档仍可降分辨率",
   calc(1920, 1080, R.RES_NATIVE) == (1920, 1080) and
   calc(1920, 1080, R.RES_720P) == (1280, 720))
ok("apply_quality 在 DC1 模式下通知 desk 编解码器",
   "CODEC_DESK if getattr(self, \"_use_desk\", False)" in src)
ok("高档位不放大时给出明确提示", "不放大，选更低档位才会降分辨率" in src)


print(f"\nRESULT: {passed} passed, {failed} failed")
assert failed == 0, f"{failed} tests failed"

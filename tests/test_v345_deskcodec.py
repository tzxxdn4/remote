"""v3.45 自研 DC1 桌面差分编码引擎测试。"""
import time
import numpy as np
import cv2
import remote as R

passed = 0
failed = 0
src_v345 = open("remote.py", encoding="utf-8").read()


def ok(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS  {name}")
    else:
        failed += 1
        print(f"  FAIL  {name}  {detail}")


def make_desktop(w=640, h=480):
    """合成桌面：白底 + 纯色文字/UI 块 + 右侧渐变照片区。"""
    img = np.full((h, w, 3), 255, np.uint8)
    cv2.rectangle(img, (0, 0), (w, 40), (60, 60, 60), -1)
    cv2.putText(img, "DeskCodec DC1 - Lossless Text Test", (12, 28),
                cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2)
    for i in range(6):
        cv2.rectangle(img, (20 + i * 60, 70), (60 + i * 60, 110),
                      (30 * i, 80, 200 - 20 * i), -1)
    # 右侧照片/渐变区域（颜色多，走 JPEG 420）
    for x in range(int(w * 0.65), w):
        img[:, x] = (x * 7 % 256, x * 3 % 256, 180)
    return img


print("=== 1. 关键帧往返 ===")
img = make_desktop()
enc = R.DeskEncoder(img.shape[1], img.shape[0])
dec = R.DeskDecoder()
f0 = enc.encode(img, force_key=True)
ok("关键帧非空", f0 is not None and f0.startswith(R.DC1_MAGIC))
out = dec.decode(f0)
ok("解码尺寸一致", out is not None and out.shape == img.shape)
ok("调色板块用于文字/UI", enc.last_stats["pal"] > 0, str(enc.last_stats))
# 纯色/文字区域必须像素级无损（白底和工具栏）
ok("纯色/UI 块像素级无损", np.array_equal(out[64:128, 32:96], img[64:128, 32:96]))
psnr = cv2.PSNR(img, out)
ok(f"整帧 PSNR > 30dB（实测 {psnr:.1f}dB）", psnr > 30)


print("=== 2. 增量帧与零带宽 ===")
same = enc.encode(img.copy(), force_key=False)
ok("静止帧返回 None（零带宽）", same is None)

img2 = img.copy()
cv2.putText(img2, "EDIT", (80, 160), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 0), 2)
f1 = enc.encode(img2, force_key=False)
ok("变化帧非空且小于关键帧",
   f1 is not None and len(f1) < len(f0), f"{len(f1)} vs {len(f0)}")
out2 = dec.decode(f1)
ok("增量帧重建正确", out2 is not None and np.array_equal(out2[64:128, 32:96], img2[64:128, 32:96]))
psnr2 = cv2.PSNR(img2, out2)
ok(f"增量帧 PSNR > 30dB（实测 {psnr2:.1f}dB）", psnr2 > 30)


print("=== 3. 关键帧前增量帧不误解 ===")
dec2 = R.DeskDecoder()
ok("未收到关键帧时返回 None", dec2.decode(f1) is None)
ok("随后收到关键帧可正常解码", dec2.decode(f0) is not None)


print("=== 4. 自适应块尺寸与画质调节 ===")
enc2 = R.DeskEncoder(640, 480)
_ = enc2.encode(make_desktop(), force_key=True)
# 左上角小块变化 -> 低 dirty_ratio -> 32px 块
small = make_desktop()
cv2.rectangle(small, (10, 200), (30, 220), (0, 0, 255), -1)
fs = enc2.encode(small, force_key=False)
_, _, _, _, _, ts, _ = R.DC1_HDR.unpack_from(fs)
ok(f"小面积变化使用 32px 细块（实测 {ts}）", ts == 32)
# 大面积变化 -> 128px 块
big = make_desktop()
big[:, :] = big[:, ::-1]
_ = enc2.encode(big, force_key=False)   # 本帧用 32px，测得高变化率
fb = enc2.encode(big[:, ::-1], force_key=False)
_, _, _, _, _, tb, _ = R.DC1_HDR.unpack_from(fb)
ok(f"大面积变化使用 128px 粗块（实测 {tb}）", tb == 128)
ok("set_quality 生效", enc2.set_quality(78) and enc2.quality == 78)


print("=== 5. 1080p 性能基准（稳态增量帧 vs 全屏关键帧）===")
img1080 = make_desktop(1920, 1080)
e1080 = R.DeskEncoder(1920, 1080)
d1080 = R.DeskDecoder()
t0 = time.time()
fk = e1080.encode(img1080, force_key=True)
t_enc = (time.time() - t0) * 1000
t0 = time.time()
r = d1080.decode(fk)
t_dec = (time.time() - t0) * 1000
print(f"  1080p 全屏关键帧: {len(fk)/1024:.1f}KB, 编码 {t_enc:.1f}ms, 解码 {t_dec:.1f}ms")
ok(f"1080p 全屏关键帧每 4s 一次，合计 < 250ms（实测 {t_enc + t_dec:.1f}ms）",
   t_enc + t_dec < 250.0)

# 稳态：小范围文字/光标变化（绝大多数帧），多帧均值排除首次冷启动抖动
small1080 = img1080.copy()
cv2.putText(small1080, "cursor", (400, 300), cv2.FONT_HERSHEY_SIMPLEX,
            0.8, (0, 0, 0), 2)
enc_ms, dec_ms, fd, rd = [], [], None, None
for i in range(6):
    cur = small1080.copy()
    cv2.putText(cur, "cursor", (400 + i * 3, 300), cv2.FONT_HERSHEY_SIMPLEX,
                0.8, (0, 0, 0), 2)
    t0 = time.time()
    fd = e1080.encode(cur, force_key=False)
    enc_ms.append((time.time() - t0) * 1000)
    t0 = time.time()
    rd = d1080.decode(fd)
    dec_ms.append((time.time() - t0) * 1000)
td_enc = sum(enc_ms[1:]) / 5
td_dec = sum(dec_ms[1:]) / 5
print(f"  1080p 增量帧: {len(fd)/1024:.1f}KB, 编码 {td_enc:.1f}ms, 解码 {td_dec:.1f}ms")
ok(f"1080p 稳态增量帧编解码 < 16ms（60fps 16.6ms 预算内，实测 {td_enc + td_dec:.1f}ms）",
   td_enc + td_dec < 16.0)
ok("增量帧重建无损区域", np.array_equal(rd[128:256, 0:128], small1080[128:256, 0:128]))


print("=== 6. Viewer 协议集成 ===")
class FakeViewer(R.Viewer):
    def __init__(self):
        self.alive = True
        self.dec = R.DeskDecoder()
        self.dec_codec = R.CODEC_DESK
        self.screen = None
        self._last_frame_t = 0.0
        self._first_frame_logged = False
        self.lock = __import__("threading").Lock()

    def on_status(self, s):
        pass


v = FakeViewer()
R.Viewer._on_frame_desk(v, f0)
ok("Viewer 收到 DC1 帧后 screen 建立", v.screen is not None and v.screen.shape == img.shape)
ok("Viewer 首帧日志标记置位", v._first_frame_logged is True)
ok("Viewer 看门狗基线更新", v._last_frame_t > 0)


print("=== 7. 配置持久化与画质同步 ===")
ok("cfg 白名单包含 desk（重启后保留 DC1 选择）",
   '("auto", "h264", "h265", "av1", "desk")' in src_v345)
ok("DC1 模式下不触发 H264 编码器偏好重建",
   'if enc is not None and vcodec != "desk":' in src_v345 and
   'if enc is not None and vc != "desk":' in src_v345)
ok("Host 构造接受 desk 编码",
   '"desk"' in src_v345[src_v345.find("class Host"):src_v345.find("class Viewer")])


print(f"\nRESULT: {passed} passed, {failed} failed")
assert failed == 0, f"{failed} tests failed"

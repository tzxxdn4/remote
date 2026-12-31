"""v3.50 测试：DC1 tile 字典缓存（ClearCodec 思路）+ scm3 dilation 屏幕内容分类。"""
import time
import cv2
import numpy as np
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


def make_desktop():
    w, h = 1920, 1080
    img = np.full((h, w, 3), 245, np.uint8)
    img[0:40, :] = (45, 45, 48)
    img[60:1000, 80:980] = (255, 255, 255)
    for i in range(24):
        cv2.putText(img, f"Line {i}: The quick brown fox 12345 abcdefg",
                    (100, 100 + i * 36), cv2.FONT_HERSHEY_SIMPLEX, 0.55,
                    (25, 25, 25), 1, cv2.LINE_AA)
    for r in range(6):
        for c in range(4):
            x0, y0 = 1040 + c * 200, 80 + r * 150
            cv2.rectangle(img, (x0, y0), (x0 + 128, y0 + 128),
                          (250, 250, 250), -1)
            cv2.circle(img, (x0 + 64, y0 + 56), 26, (60, 100, 200), -1)
            cv2.putText(img, "ICON", (x0 + 30, y0 + 108),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, (30, 30, 30), 1,
                        cv2.LINE_AA)
    img[1040:1080, :] = (32, 32, 34)
    return img


print("=== 1. 协议常量与字典模型 ===")
ok("REF/PAL_ID/RAW_ID 为 4/5/6 不与旧模式冲突",
   (R.DC1_MODE_REF, R.DC1_MODE_PAL_ID, R.DC1_MODE_RAW_ID) == (4, 5, 6))
ok("字典容量与两端同源常量", R.DC1_CACHE_MAX == 384 and R.DC1_CACHE_DIGEST == 16)
ok("编码端编码前先查字典（REF 连整块编码都跳过）",
   'cid = cache_snap.get(digest)' in src and 'DC1_MODE_REF' in src)
ok("编码端只登记无损块（PAL/RAW）",
   "elif mode == DC1_MODE_RAW:" in src and "self._cache_put(digest)" in src)
ok("关键帧重置两端字典", "self._reset_cache()" in src)
ok("解码端两阶段：先并行解码，再串行登记/解析 REF",
   "解析 REF（同帧后面的 REF 可以引用" in src)
ok("解码端 REF 未命中置 need_key 不应用半帧",
   "self.need_key = True" in src and "return None" in src)
ok("Viewer 未命中立即补发 T_KF_REQ",
   "VIEW DC1 tile-cache miss -> KF_REQ" in src and "self.ch.send(T_KF_REQ, b\"\")" in src)

print("=== 2. 字典缓存往返正确性 ===")
W, H = 1920, 1080
base = make_desktop()
e, d = R.DeskEncoder(W, H, quality=95), R.DeskDecoder()
fk = e.encode(base, force_key=True)
r = d.decode(fk)
st = dict(e.last_stats)
ok("关键帧像素级一致", np.array_equal(r, base))
ok("关键帧内重复块走 REF（ref > 0）", st["ref"] > 0, str(st))
ok("关键帧体积因 REF 缩小（< 85KB）", len(fk) < 85 * 1024,
   f"{len(fk)/1024:.1f}KB")

# 2a. 同一行反复重绘（打字）
cur = base.copy()
typing_bytes = 0
typing_frames = 0
exact = True
stats_types = set()
for k in range(30):
    cur = cur.copy()
    cur[880:922, 90:480] = (255, 255, 255)
    cv2.putText(cur, f"typing {k:02d} hello world", (100, 912),
                cv2.FONT_HERSHEY_SIMPLEX, 0.55, (20, 20, 20), 1, cv2.LINE_AA)
    f = e.encode(cur)
    if f:
        out = d.decode(f)
        exact = exact and out is not None and np.array_equal(out, cur)
        typing_bytes += len(f)
        typing_frames += 1
        stats_types.add(bool(e.last_stats["ref"]))
ok("打字 30 帧逐帧像素级一致", exact and typing_frames >= 25,
   f"frames={typing_frames}")
ok("打字帧平均体积 < 1.4KB/帧（REF 生效）",
   typing_bytes / max(1, typing_frames) < 1400,
   f"{typing_bytes/1024/max(1,typing_frames):.2f}KB")

# 2b. 窗口切换 A↔B（同 tile 尺寸下 REF 复现）
A = base.copy()
B = base.copy()
cv2.rectangle(B, (80, 60), (980, 1000), (250, 240, 225), -1)
for i in range(24):
    cv2.putText(B, f"Other window {i}: 0123456789 zzz", (100, 100 + i * 36),
                cv2.FONT_HERSHEY_SIMPLEX, 0.55, (30, 30, 60), 1, cv2.LINE_AA)
fB1 = e.encode(B)
d.decode(fB1)
fA = e.encode(A)
outA = d.decode(fA)
fB2 = e.encode(B)
outB = d.decode(fB2)
ok("切回 A 像素级一致", outA is not None and np.array_equal(outA, A))
ok("再切回 B 像素级一致", outB is not None and np.array_equal(outB, B))
ok("第二次切 B 比首次更小（命中字典）", len(fB2) < len(fB1),
   f"{len(fB1)/1024:.1f}KB -> {len(fB2)/1024:.1f}KB")

print("=== 3. 字典容量 FIFO 与未命中自愈 ===")
e2, d2 = R.DeskEncoder(320, 240), R.DeskDecoder()
a = np.full((240, 320, 3), 240, np.uint8)
cv2.circle(a, (80, 80), 18, (0, 0, 0), -1)
fa = e2.encode(a, force_key=True)
ok("小图关键帧一致", np.array_equal(d2.decode(fa), a))
b = a.copy()
cv2.circle(b, (200, 150), 18, (0, 0, 0), -1)
fb = e2.encode(b)
ok("增量帧一致", np.array_equal(d2.decode(fb), b))
c = a.copy()                          # 撤销回 A：每块内容都回到关键帧登记过的内容
fc = e2.encode(c)
ok("撤销回 A 触发 REF", e2.last_stats["ref"] > 0, str(e2.last_stats))
outc = d2.decode(fc)
ok("撤销回 A 像素级一致", outc is not None and np.array_equal(outc, a))
# 单侧清空解码字典 → 先改画面再撤销回 a，脏块内容命中编码端字典发 REF，
# 解码端字典已空必然未命中
d2.cache.clear()
d2.cache_order.clear()
dd = a.copy()
cv2.circle(dd, (60, 190), 12, (0, 0, 255), -1)
fdd = e2.encode(dd)
d2.decode(fdd)                        # 本帧无 REF，正常解码并重新登记新块
fback = e2.encode(a.copy())           # 撤销：脏块内容 == 关键帧登记过的内容
ok("撤销帧发出 REF", e2.last_stats["ref"] > 0, str(e2.last_stats))
res = d2.decode(fback)
ok("解码端字典丢失时 REF 未命中返回 None 且置 need_key",
   res is None and d2.need_key is True)
fk2 = e2.encode(dd, force_key=True)
rk = d2.decode(fk2)
ok("关键帧重建字典后自愈", rk is not None and np.array_equal(rk, dd)
   and d2.need_key is False)
ok("关键帧重置编码端 next_id", e2.next_id > 0)

print("=== 4. scm3 dilation 感知分类 ===")
white = np.full((64, 64, 3), 255, np.uint8)
cv2.putText(white, "Hello", (4, 40), cv2.FONT_HERSHEY_SIMPLEX, 0.9,
            (20, 20, 20), 2, cv2.LINE_AA)
grad = np.zeros((64, 64, 3), np.uint8)
g = np.linspace(120, 255, 64, dtype=np.uint8)
grad[:, :, 0] = g[:, None]
grad[:, :, 1] = g[None, :]
grad[:, :, 2] = (g[:, None] + g[None, :]) // 2
rng = np.random.default_rng(1)
noise = rng.integers(0, 256, (64, 64, 3), dtype=np.uint8)
ok("白底抗锯齿文字判为屏幕内容", R._dc1_scm3_is_screen(white) is True)
ok("平滑渐变判为非屏幕内容（旧桶数法会误判）",
   R._dc1_scm3_is_screen(grad) is False)
ok("彩色噪声/照片判为非屏幕内容", R._dc1_scm3_is_screen(noise) is False)
m_grad = R._dc1_tile_mode(grad, 95)[0]
ok("渐变块走 4:2:0 JPEG", m_grad == R.DC1_MODE_JPG420, f"mode={m_grad}")
colored = np.full((64, 64, 3), 255, np.uint8)
cv2.putText(colored, "Ag", (2, 30), cv2.FONT_HERSHEY_SIMPLEX, 1.0,
            (200, 40, 20), 2, cv2.LINE_AA)
cv2.putText(colored, "Hello", (2, 56), cv2.FONT_HERSHEY_SIMPLEX, 0.8,
            (20, 20, 20), 1, cv2.LINE_AA)
m_col = R._dc1_tile_mode(colored, 95)[0]
ok("超 255 色抗锯齿彩色文字仍走 RAW/4:4:4",
   m_col in (R.DC1_MODE_RAW, R.DC1_MODE_JPG444), f"mode={m_col}")
ok("空块/极小尺寸不崩", R._dc1_scm3_is_screen(np.zeros((16, 16, 3), np.uint8))
   in (True, False))

print("=== 5. 性能 ===")
e3, d3 = R.DeskEncoder(W, H, quality=95), R.DeskDecoder()
fk3 = e3.encode(base.copy(), force_key=True)
d3.decode(fk3)
cur2 = base.copy()
costs, dcosts = [], []
for k in range(20):
    cur2 = cur2.copy()
    cur2[700:764, 896:960] = (255, 255, 255)
    cv2.circle(cur2, (920 + (k % 5) * 6, 724 + (k % 4) * 6), 6, (0, 0, 0), -1)
    t0 = time.perf_counter()
    f = e3.encode(cur2)
    t1 = time.perf_counter()
    if f:
        d3.decode(f)
        t2 = time.perf_counter()
        costs.append((t1 - t0) * 1000)
        dcosts.append((t2 - t1) * 1000)
ok("稳态增量编码平均 < 20ms", sum(costs) / max(1, len(costs)) < 20,
   f"{sum(costs)/max(1,len(costs)):.1f}ms")
ok("稳态增量解码平均 < 12ms", sum(dcosts) / max(1, len(dcosts)) < 12,
   f"{sum(dcosts)/max(1,len(dcosts)):.1f}ms")

print(f"\nRESULT: {passed} passed, {failed} failed")
assert failed == 0, f"{failed} tests failed"

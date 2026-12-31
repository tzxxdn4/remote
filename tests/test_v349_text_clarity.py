"""v3.49 文字清晰度专项测试：DC1 调色板上限 255 + 文字块无损 RAW 回退 + 显示锐化。"""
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


def make_text_desktop(w, h):
    img = np.full((h, w, 3), 235, np.uint8)
    img[0:40, :] = (45, 45, 48)
    img[h - 40:h, :] = (32, 32, 34)
    img[60:h - 80, 80:1000] = (255, 255, 255)
    img[60:h - 80, 1080:1860] = (250, 250, 248)
    for i in range(24):
        cv2.putText(img, f"Line {i}: The quick brown fox jumps over 12345 abcdefg",
                    (100, 100 + i * 36), cv2.FONT_HERSHEY_SIMPLEX, 0.55,
                    (25, 25, 28), 1, cv2.LINE_AA)
    for i in range(14):
        cv2.putText(img, f"测试文字 {i}: 清晰度 ABCD 8888",
                    (1100, 110 + i * 55), cv2.FONT_HERSHEY_SIMPLEX, 0.7,
                    (30, 30, 30), 2, cv2.LINE_AA)
    for i in range(6):
        cv2.putText(img, f"tiny {i} 0123456789", (120, h - 180 + i * 18),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.38, (40, 40, 40), 1, cv2.LINE_AA)
    return img


print("=== 1. 调色板与无损回退规则 ===")
ok("DC1_PAL_MAX 提升到 255", R.DC1_PAL_MAX == 255)
ok("调色板最大 255 色不溢出单字节计数",
   "bytes([n])" in src and "if n > DC1_PAL_MAX:" in src)
ok("文字块优先 RAW zlib 无损回退",
   'raw = zlib.compress(tile.tobytes(), 1)' in src and
   'len(raw) <= int(len(jpg) * 1.5)' in src)
ok("4:4:4 JPEG 下限提高到 98", "min(100, max(quality, 98))" in src)

# 255 色调色板逐像素往返
rng = np.random.default_rng(7)
pal = rng.integers(0, 256, (255, 3), dtype=np.uint8)
idx = rng.integers(0, 255, (64, 64), dtype=np.uint8)
tile = pal[idx]
mode, payload = R._dc1_pal_encode(tile)
ok("255 色调色板编码成功", mode == R.DC1_MODE_PAL and payload is not None)
ok("255 色调色板像素级无损解码",
   np.array_equal(R._dc1_pal_decode(payload, tile.shape), tile))
c256 = np.array([[(i & 255), ((i * 7) & 255), ((i * 13) & 255)]
                 for i in range(256)], np.uint8)
tile256 = np.tile(c256[None, :, :], (64, 1, 1))
ok("256 色安全退回非调色板模式（不抛 OverflowError）",
   R._dc1_pal_encode(tile256) is None)

print("=== 2. 真实文字桌面关键帧无损 ===")
W, H = 1920, 1080
img = make_text_desktop(W, H)
enc, dec = R.DeskEncoder(W, H, quality=95), R.DeskDecoder()
t0 = time.perf_counter()
fk = enc.encode(img, force_key=True)
t1 = time.perf_counter()
rec = dec.decode(fk)
t2 = time.perf_counter()
diff = np.abs(rec.astype(np.int16) - img.astype(np.int16))
ok("1080p 文字桌面关键帧像素级完全一致", np.array_equal(rec, img),
   "max=%d err=%.3f%%" % (diff.max(), np.count_nonzero(diff) / diff.size * 100))
ok("关键帧体积合理（<200KB）", len(fk) < 200 * 1024, "%.1fKB" % (len(fk) / 1024))
ok("关键帧编码耗时可接受（<350ms）", (t1 - t0) * 1000 < 350,
   "%.1fms" % ((t1 - t0) * 1000))
ok("无损命中率 > 90%（调色板 + v3.50 字典 REF）",
   (enc.last_stats["pal"] + enc.last_stats.get("ref", 0))
   / enc.last_stats["tiles"] > 0.9, str(enc.last_stats))

print("=== 3. 稳态增量文字帧无损与性能 ===")
costs, sizes, exact = [], [], True
for k in range(6):
    nxt = img.copy()
    cv2.putText(nxt, f"typing {k}: abcdefg 123", (120 + (k % 3) * 140, 400 + k * 20),
                cv2.FONT_HERSHEY_SIMPLEX, 0.55, (20, 20, 20), 1, cv2.LINE_AA)
    a = time.perf_counter()
    f = enc.encode(nxt)
    b = time.perf_counter()
    if f is None:
        continue
    out = dec.decode(f)
    c = time.perf_counter()
    costs.append((b - a) * 1000)
    sizes.append(len(f))
    exact = exact and np.array_equal(out, nxt)
    img = nxt
ok("增量文字帧全部像素级一致", exact and len(costs) >= 5)
ok("平均增量编码 < 40ms", sum(costs) / len(costs) < 40,
   "%.1fms" % (sum(costs) / len(costs)))
ok("增量帧体积合理（平均每帧 < 30KB）", sum(sizes) / len(sizes) < 30 * 1024,
   "%.1fKB" % (sum(sizes) / len(sizes) / 1024))

print("=== 4. 显示降采样锐度 ===")
ok("降采样改用 INTER_CUBIC 保住小字锐度",
   "cv2.INTER_CUBIC if self.scale < 1.0 else cv2.INTER_LINEAR" in src)
ok("仍保持按需重绘（静止帧零重绘）",
   "seq == last_render_seq and self._zoom_req == 0" in src)

print(f"\n结果: {passed} PASS / {failed} FAIL")
raise SystemExit(1 if failed else 0)

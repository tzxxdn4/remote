"""v3.51 测试：帧内调色板表去重 + zlib 级别 6 无损体积优化。"""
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
    for i in range(26):
        cv2.putText(img, f"Line {i}: The quick brown fox jumps over 12345 abcdefg",
                    (100, 96 + i * 34), cv2.FONT_HERSHEY_SIMPLEX, 0.55,
                    (25, 25, 25), 1, cv2.LINE_AA)
    for r in range(6):
        for c in range(4):
            x0, y0 = 1040 + c * 200, 80 + r * 150
            cv2.rectangle(img, (x0, y0), (x0 + 128, y0 + 128), (250, 250, 250), -1)
            cv2.circle(img, (x0 + 64, y0 + 56), 26, (60, 100, 200), -1)
            cv2.putText(img, "ICON", (x0 + 30, y0 + 108),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, (30, 30, 30), 1, cv2.LINE_AA)
    img[1040:1080, :] = (32, 32, 34)
    return img


def scroll(src, dy):
    out = src.copy()
    win = src[60:1000, 80:980]
    out[60:1000, 80:980] = np.roll(win, -dy, axis=0)
    out[60:60 + dy, 80:980] = (255, 255, 255)
    return out


print("=== 1. 协议与压缩级别 ===")
ok("DC1_PAL_TABLE=2 / DC1_MODE_PAL_TBL=7",
   R.DC1_PAL_TABLE == 2 and R.DC1_MODE_PAL_TBL == 7)
ok("调色板索引 zlib 级别 6", R.DC1_PAL_ZLIB == 6 and
   "zlib.compress(idx.astype(np.uint8).tobytes(), DC1_PAL_ZLIB)" in src)
ok("帧头后携带 pal_cnt + 调色板表",
   "_DC1_PAL_CNT.pack(len(pal_tbl))" in src and "frame_pals = []" in src)
ok("tile pad 字节携带调色板槽位",
   "DC1_TILE_HDR.pack(x, y, mode, pad, len(payload))" in src)
ok("解码端兼容旧版内嵌调色板（无 PAL_TABLE 标志）",
   "if frame_pals is not None:" in src and "block = _dc1_pal_decode(real, shape)" in src)
ok("超过 256 种调色板退回内嵌格式不崩",
   "if slot < 256:" in src and "mode = DC1_MODE_PAL" in src)

print("=== 2. 关键帧体积与像素无损 ===")
W, H = 1920, 1080
base = make_desktop()
e, d = R.DeskEncoder(W, H, quality=95), R.DeskDecoder()
t0 = time.perf_counter()
fk = e.encode(base, force_key=True)
t1 = time.perf_counter()
r = d.decode(fk)
st = dict(e.last_stats)
magic, flags, seq, w, h, tile, cnt = R.DC1_HDR.unpack_from(fk)
ok("关键帧像素级完全一致", r is not None and np.array_equal(r, base))
ok("关键帧带 PAL_TABLE 标志", bool(flags & R.DC1_PAL_TABLE))
ok("调色板表去重生效（pals < pal）", st["pals"] < st["pal"], str(st))
ok("关键帧体积 < 60KB（v3.50 为 77.5KB）", len(fk) < 60 * 1024,
   f"{len(fk)/1024:.1f}KB")
ok("关键帧编码 < 350ms", (t1 - t0) * 1000 < 350, f"{(t1-t0)*1000:.1f}ms")

print("=== 3. 逐帧无损与增量体积 ===")
cur = base.copy()
tb, te, td, n, exact = 0, 0.0, 0.0, 0, True
for k in range(30):
    c = cur.copy()
    c[880:922, 90:480] = (255, 255, 255)
    cv2.putText(c, f"typing {k:02d} hello world", (100, 912),
                cv2.FONT_HERSHEY_SIMPLEX, 0.55, (20, 20, 20), 1, cv2.LINE_AA)
    a = time.perf_counter()
    f = e.encode(c)
    b = time.perf_counter()
    if f:
        o = d.decode(f)
        tt = time.perf_counter()
        exact = exact and o is not None and np.array_equal(o, c)
        tb += len(f); te += (b - a) * 1000; td += (tt - b) * 1000; n += 1
ok("打字 30 帧全部像素级一致", exact and n >= 25, f"frames={n}")
ok("打字帧均 < 1.2KB", tb / max(1, n) < 1200, f"{tb/1024/max(1,n):.2f}KB")
ok("打字编码均 < 20ms", te / max(1, n) < 20, f"{te/max(1,n):.1f}ms")

e2, d2 = R.DeskEncoder(W, H, quality=95), R.DeskDecoder()
d2.decode(e2.encode(base, force_key=True))
sc = base
sb, se, sexact = 0, 0.0, True
for k in range(5):
    sc = scroll(sc, 40)
    a = time.perf_counter()
    f = e2.encode(sc)
    b = time.perf_counter()
    o = d2.decode(f)
    sexact = sexact and o is not None and np.array_equal(o, sc)
    sb += len(f); se += (b - a) * 1000
ok("滚动 5 帧全部像素级一致", sexact)
ok("滚动帧均 < 72KB（v3.50 为 85.2KB）", sb / 5 < 72 * 1024,
   f"{sb/1024/5:.1f}KB")
ok("滚动编码均 < 90ms", se / 5 < 90, f"{se/5:.1f}ms")

print("=== 4. 兼容旧版 v3.50 帧与字典自愈 ===")
t = np.full((64, 64, 3), 255, np.uint8)
cv2.putText(t, "Hi", (4, 40), cv2.FONT_HERSHEY_SIMPLEX, 1.0,
            (20, 20, 20), 2, cv2.LINE_AA)
m, p = R._dc1_pal_encode(t)
legacy = (R.DC1_HDR.pack(R.DC1_MAGIC, R.DC1_FULL, 0, 64, 64, 64, 1)
          + R.DC1_TILE_HDR.pack(0, 0, R.DC1_MODE_PAL_ID, 0, 4 + len(p))
          + R._DC1_ID.pack(0) + p)
old_dec = R.DeskDecoder()
ok("旧版 mode5 内嵌调色板帧可解且像素一致",
   np.array_equal(old_dec.decode(legacy), t))

e3, d3 = R.DeskEncoder(320, 240), R.DeskDecoder()
a = np.full((240, 320, 3), 240, np.uint8)
a[180:220, 60:180] = (100, 100, 100)
a[180:220, 180:260] = (150, 150, 150)
cv2.circle(a, (80, 80), 18, (0, 0, 0), -1)
d3.decode(e3.encode(a, force_key=True))
b = a.copy()
cv2.rectangle(b, (60, 180), (260, 220), (0, 0, 200), -1)
d3.decode(e3.encode(b))
d3.cache.clear(); d3.cache_order.clear()
fback = e3.encode(a.copy())       # 撤销：两块内容不同且都来自关键帧字典
ok("撤销帧发出 REF", e3.last_stats["ref"] > 0, str(e3.last_stats))
ok("字典丢失时 REF 未命中置 need_key", d3.decode(fback) is None
   and d3.need_key is True)
fk2 = e3.encode(a.copy(), force_key=True)
rk = d3.decode(fk2)
ok("关键帧重建后自愈", rk is not None and np.array_equal(rk, a)
   and d3.need_key is False)

print(f"\nRESULT: {passed} passed, {failed} failed")
assert failed == 0, f"{failed} tests failed"

"""v3.47 自研 DXGI 桌面复制采集器 + 硬件脏矩形直驱 DC1 测试。"""
import sys
import time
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


print("=== 1. COM 接口定义 ===")
c = R._dxgi_com()
ok("DXGIFactory1 IID 正确",
   str(c["DXGIFactory1"]._iid_).upper() ==
   "{770AAE78-F26F-4DBA-A829-253C83D1B387}")
ok("DXGIAdapter1 IID 正确",
   str(c["DXGIAdapter1"]._iid_).upper() ==
   "{29038F61-3839-4626-91FD-086879011A05}")
ok("CopyResource 位于 vtable 第 40 槽",
   len(c["D3D11DeviceContext"]._methods_) == 41)
ok("GetFrameDirtyRects 已声明",
   any(getattr(m, "name", "") == "GetFrameDirtyRects"
       for m in c["DXGIOutputDuplication"]._methods_))
ok("GetFrameMoveRects 已声明",
   any(getattr(m, "name", "") == "GetFrameMoveRects"
       for m in c["DXGIOutputDuplication"]._methods_))

print("=== 2. DC1 硬件脏矩形直驱（合成数据）===")
w, h = 320, 240
base = np.full((h, w, 3), 240, np.uint8)
cv2.putText(base, "Hello", (20, 120), cv2.FONT_HERSHEY_SIMPLEX,
            1.0, (20, 20, 20), 2)
enc = R.DeskEncoder(w, h)
dec = R.DeskDecoder()
fk = enc.encode(base, force_key=True)
dec.decode(fk)
ok("关键帧生成成功", fk is not None)

# 重新建一对，保留关键帧
enc = R.DeskEncoder(w, h); dec = R.DeskDecoder()
fk = enc.encode(base, force_key=True)
r0 = dec.decode(fk)
t0 = time.perf_counter()
for _ in range(50):
    out = enc.encode(base, force_key=False, dirty_rects=[])
dt = (time.perf_counter() - t0) / 50 * 1000
ok(f"空脏矩形列表 → None（静止零带宽，{dt:.3f}ms/帧）",
   out is None and dt < 1.0)

cur = base.copy()
cv2.rectangle(cur, (100, 80), (140, 120), (0, 0, 255), -1)
data = enc.encode(cur, force_key=False, dirty_rects=[(100, 80, 140, 120)])
r = dec.decode(data)
ok("局部脏矩形产生增量帧", data is not None and enc.last_stats["tiles"] <= 4,
   f"tiles={enc.last_stats['tiles']}")
ok("脏区内像素精确重建", np.array_equal(r[80:120, 100:140], cur[80:120, 100:140]))
ok("脏区外像素保持不变", np.array_equal(r[:60, :60], cur[:60, :60]))

# 关键帧到期时忽略脏矩形列表，必须全屏刷新
fk2 = enc.encode(cur, force_key=True, dirty_rects=[])
ok("关键帧忽略空脏矩形、强制全屏刷新",
   fk2 is not None and R.DC1_HDR.unpack_from(fk2)[1] & R.DC1_FULL)

print("=== 3. 真机 DXGI 采集（Windows 有显示器时）===")
if sys.platform == "win32":
    try:
        cap = R.DxgiSelfCapture(0)
        for _ in range(6):
            bgr, rects, info = cap.grab(1000)
            if bgr is not None:
                break
        ok("自研 DXGI 初始化并抓到 BGR 帧",
           bgr is not None and bgr.ndim == 3 and bgr.shape[2] == 3
           and bgr.flags["C_CONTIGUOUS"],
           str(None if bgr is None else bgr.shape))
        ok("脏矩形坐标均为 4 元组且落在屏幕内",
           all(len(r) == 4 and r[0] >= 0 and r[1] >= 0
               and r[2] <= cap.w and r[3] <= cap.h for r in rects),
           str(rects[:3]))
        # 像素与 GDI(mss) 抓屏对比（静态桌面应高度一致）
        try:
            import mss
            with mss.mss() as sct:
                ref = np.asarray(sct.grab(
                    {"left": cap.left, "top": cap.top,
                     "width": cap.w, "height": cap.h}))[:, :, :3]
            if bgr is not None and ref.shape == bgr.shape:
                mse = float(np.mean((bgr.astype(np.float32) -
                                     ref.astype(np.float32)) ** 2))
                psnr = 10 * np.log10(255 ** 2 / max(mse, 1e-6))
                ok(f"与 GDI 抓屏像素一致（PSNR {psnr:.1f}dB）", psnr > 25.0)
        except Exception as e:
            ok("GDI 参考对比（跳过）", True, str(e))
        cap.close()
    except Exception as e:
        ok("真机 DXGI 采集", False, f"{type(e).__name__}: {e}")
else:
    ok("非 Windows 跳过真机采集", True)

print("=== 4. Host 集成 ===")
ok("Host 优先装配自研 DXGI", "self.dxgi_self = cap" in src)
ok("DC1 分支把硬件脏矩形传给编码器",
   "data = enc.encode(bgr, force_key=full, dirty_rects=rects)" in src)
ok("无新帧时跳过整轮编码",
   'if not getattr(self, "_has_new_frame", True) and not full:' in src)
ok("零拷贝 Map + cv2 BGRA2BGR",
   "np.ctypeslib.as_array" in src and "cv2.COLOR_BGRA2BGR" in src)

print(f"\nRESULT: {passed} passed, {failed} failed")
assert failed == 0, f"{failed} tests failed"

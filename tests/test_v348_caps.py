"""v3.48 CapsLock/NumLock 大小写按键异常修复测试。"""
import ctypes
import struct
import types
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


print("=== 1. 协议与快速通道 ===")
ok("T_CAPS=0x1A 不与既有协议冲突", R.T_CAPS == 0x1A)
ok("T_CAPS 走 F_FAST 免 ACK 通道",
   "T_CAPS" in src and "T_AUDIO" in src and
   "if mtype in (T_MOUSE, T_KEY, T_HOTKEY, T_CAPS, T_AUDIO):" in src)

print("=== 2. 控制端轮询与状态同步 ===")
vks = [vk for vk, _ in R.Viewer._POLL_ORDER]
ok("轮询含 CapsLock(0x14) 与 NumLock(0x90)", 0x14 in vks and 0x90 in vks)
ok("锁定键不进 _VK_MAP（不会误当成 pyautogui 按键）",
   0x14 not in R.Viewer._VK_MAP and 0x90 not in R.Viewer._VK_MAP)
ok("锁定键轮询分支调用 _send_lock_state",
   "if vk in (0x14, 0x90):" in src and "self._send_lock_state()" in src)

sent = []
fake_v = types.SimpleNamespace(
    ch=types.SimpleNamespace(send=lambda mt, data: sent.append((mt, data))),
    _send_lock_state=lambda: None,
)
R.Viewer._send_lock_state(fake_v)
ok("会话建立时发送 2 字节锁状态",
   len(sent) == 1 and sent[0][0] == R.T_CAPS and len(sent[0][1]) == 2,
   str(sent))

print("=== 3. 被控端幂等同步 ===")
u32 = ctypes.windll.user32
orig_state, orig_event = u32.GetKeyState, u32.keybd_event
events = []
try:
    u32.GetKeyState = lambda vk: 0
    u32.keybd_event = lambda vk, scan, flags, extra: events.append((vk, flags))
    fake_h = types.SimpleNamespace()
    ok("被控端有 T_CAPS 处理分支", "elif mtype == T_CAPS:" in src)
    # 目标 Caps=1, Num=0：只应翻转 CapsLock(0x14)
    R.Host._sync_lock_state(fake_h, b"\x01\x00")
    ok("仅翻转状态不同的锁键（Caps↓↑，Num 不动）",
       events == [(0x14, 0), (0x14, 2)], str(events))
    events.clear()
    # 目标与当前一致：不产生任何按键事件
    R.Host._sync_lock_state(fake_h, b"\x00\x00")
    ok("状态已一致时不重复翻转", events == [])
    # 同时翻转两个锁键
    R.Host._sync_lock_state(fake_h, b"\x01\x01")
    ok("双锁键同时翻转",
       events == [(0x14, 0), (0x14, 2), (0x90, 0), (0x90, 2)], str(events))
finally:
    u32.GetKeyState, u32.keybd_event = orig_state, orig_event

print("=== 4. 新会话释放残留修饰键 ===")
ok("WELCOME 时松开 shift/ctrl/alt",
   'if mtype == T_WELCOME:' in src and
   'for _k in ("shift", "ctrl", "alt"):' in src)

print(f"\nRESULT: {passed} passed, {failed} failed")
assert failed == 0, f"{failed} tests failed"

"""v3.55.1 测试：消除反复弹出的命令窗口与 GUI 轮询卡顿
 1) 所有子进程统一 CREATE_NO_WINDOW
 2) mesh_svc_status 20s 缓存 + quick 模式不调用 schtasks
 3) GUI 常规轮询只读状态文件、每 30s 才完整诊断
"""
import re
import sys
import time
import types
import unittest.mock as mock

import remote as R

R._load_deps()

passed = failed = 0
src = open("remote.py", encoding="utf-8").read()
wsrc = open("wgmesh.py", encoding="utf-8").read()


def ok(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS  {name}")
    else:
        failed += 1
        print(f"  FAIL  {name}  {detail}")


print("\n[1] CREATE_NO_WINDOW 全覆盖")
ok("_sub_nw 返回 0x08000000", R._sub_nw()["creationflags"] == 0x08000000)
ok("CREATE_NO_WINDOW 常量", R.CREATE_NO_WINDOW == 0x08000000)

# 逐个 subprocess.run(...) 调用截取到匹配右括号，检查是否带无窗口标志
calls = [m.start() for m in re.finditer(r"subprocess\.run\(", src)]
ok("remote.py 存在 subprocess.run 调用", len(calls) >= 8)
no_flag = []
for pos in calls:
    depth = 0
    end = pos
    for i in range(pos, len(src)):
        if src[i] == "(":
            depth += 1
        elif src[i] == ")":
            depth -= 1
            if depth == 0:
                end = i
                break
    block = src[pos:end]
    if "_sub_nw()" not in block and "creationflags" not in block:
        no_flag.append(src[pos:pos + 80].replace("\n", " "))
ok("remote.py 所有 subprocess.run 均无窗口", not no_flag, "; ".join(no_flag))
ok("wgmesh.py netsh 无窗口", wsrc.count("0x08000000") >= 1
   and "capture_output=True, timeout=8, **_nw)" in wsrc)

print("\n[2] 状态查询缓存与 quick 模式")
R._MESH_SVC_CACHE.update({"ts": 0.0, "installed": False})
with mock.patch.object(R.subprocess, "run") as run:
    run.return_value = types.SimpleNamespace(returncode=0, stdout="OK", stderr="")
    R.mesh_svc_status()
    first = run.call_count
    ok("首次查询调用一次 schtasks", first >= 1)
    R.mesh_svc_status()
    R.mesh_svc_status(quick=True)
    ok("20s 内缓存命中，不重复调 schtasks", run.call_count == first)

with mock.patch.object(R.subprocess, "run") as run:
    R._MESH_SVC_CACHE.update({"ts": time.time(), "installed": True})
    st = R.mesh_svc_status(quick=True)
    ok("缓存有效时 quick=True 不启动 schtasks", run.call_count == 0)
    ok("quick=True 仍读取状态文件字段", "state" in st and "running" in st)
    ok("quick=True 不重复加载 wintun.dll", "driver" in st)
    R._MESH_SVC_CACHE.update({"ts": 0.0, "installed": True})
    R.mesh_svc_status(quick=True)
    ok("缓存过期时 schtasks 仍带无窗口标志",
       run.call_count == 1 and "creationflags" in run.call_args.kwargs)

with mock.patch.object(R, "_is_admin_win", return_value=True), \
     mock.patch.object(R, "_cfg_update"), \
     mock.patch.object(R.subprocess, "run") as run:
    run.return_value = types.SimpleNamespace(returncode=0, stdout="OK", stderr="")
    R.install_mesh_svc("777777", "10.99.0.9", 51821)
    ok("安装后立即刷新缓存为 installed=True", R._MESH_SVC_CACHE["installed"] is True)
    R.uninstall_mesh_svc()
    ok("卸载后立即刷新缓存为 installed=False", R._MESH_SVC_CACHE["installed"] is False)

print("\n[3] GUI 轮询降频")
ok("_mesh_status_loop 使用 quick 参数", "quick=(tick % 10 != 0)" in src)
ok("常规轮询间隔 3s", "self.root.after(3000," in src)
ok("手动刷新仍做完整诊断",
   '"🔄 刷新", self._mesh_status_refresh' in src)
ok("完整诊断 10s 缓存", "_diagnose_cache" in wsrc and "now - c.get(\"ts\", 0) < 10.0" in wsrc)

print(f"\n结果：{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)

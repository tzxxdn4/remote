"""v3.55 测试：Mesh 一次解决管理员权限 + 内置 Wintun 驱动
 1) 官方签名 wintun.dll 内置与查找优先级
 2) 驱动自动安装死锁修复（去掉 driver_version>0 前置门槛）
 3) SYSTEM Mesh 服务（计划任务、状态文件、UAC 一次提权）
 4) GUI 一键安装/启停/卸载与打包配置
"""
import hashlib
import os
import sys
import types
import unittest.mock as mock

import remote as R
import wgmesh as W

R._load_deps()

passed = failed = 0
src = open("remote.py", encoding="utf-8").read()
wsrc = open("wgmesh.py", encoding="utf-8").read()
hspec = open("remote_host.spec", encoding="utf-8").read()
vspec = open("remote_view.spec", encoding="utf-8").read()


def ok(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS  {name}")
    else:
        failed += 1
        print(f"  FAIL  {name}  {detail}")


print("\n[1] 内置官方 Wintun DLL")
dll = os.path.join("wintun", "wintun.dll")
ok("项目内置 wintun/wintun.dll", os.path.isfile(dll))
ok("内置 DLL 为官方 0.14.1 SHA-256",
   os.path.isfile(dll) and hashlib.sha256(open(dll, "rb").read()).hexdigest()
   == "e5da8447dc2c320edc0fc52fa01885c103de8c118481f683643cacc3220dafce")
ok("内置许可文件", os.path.isfile(os.path.join("wintun", "LICENSE.txt")))
found = W.WintunAdapter._find_dll()
ok("_find_dll 命中内置 DLL", bool(found) and os.path.abspath(found)
   == os.path.abspath(dll), str(found))
ok("_find_dll 优先 _MEIPASS", '"wintun", "wintun.dll"' in wsrc)
d = W.WintunAdapter.diagnose()
ok("diagnose 字段完整",
   all(k in d for k in ("dll", "dll_ok", "driver", "admin", "system")))
ok("diagnose 报告内置 DLL 可用", d["dll_ok"] is True)
ok("driver_version 为整数", isinstance(d["driver"], int))

print("\n[2] 驱动自动安装死锁修复")
ok("start() 无 driver_version() 前置拒绝",
   'if not self.dll.WintunGetRunningDriverVersion():' not in wsrc)
ok("WintunCreateAdapter 自动装内嵌驱动",
   "self.dll.WintunCreateAdapter(self.name, self.tunnel, None)" in wsrc)
ok("use_last_error 诊断 WinError",
   "ctypes.WinDLL(self.dll_path, use_last_error=True)" in wsrc
   and "ctypes.get_last_error()" in wsrc)
ok("权限不足精准提示", "err in (5, 1314)" in wsrc and "SYSTEM" in wsrc)
ok("移除过时的 pnputil/wintun.inf 指引",
   "pnputil" not in wsrc and "wintun.inf" not in wsrc)
ok("MeshService.available 不要求驱动预加载",
   "WintunAdapter.available()" in src
   and "driver_version() > 0" not in src.split("class MeshService:")[1]
   .split("# ========================= 被控端")[0])
ok("MeshService.diagnose 存在", "def diagnose():" in src)

# 模拟：driver_version()==0 时 start() 仍调用 WintunCreateAdapter
with mock.patch.object(W.WintunAdapter, "_bind", return_value=True):
    fake = types.SimpleNamespace(
        WintunCreateAdapter=mock.MagicMock(return_value=0x1234),
        WintunOpenAdapter=mock.MagicMock(return_value=0),
        WintunGetRunningDriverVersion=mock.MagicMock(return_value=0),
        WintunStartSession=mock.MagicMock(return_value=0x5678),
        WintunGetReadWaitEvent=mock.MagicMock(return_value=0x9ABC),
    )
    with mock.patch("wgmesh.subprocess.run"):
        a = W.WintunAdapter()
        a.dll = fake
        msgs = []
        a.on_status = msgs.append
        started = a.start("10.99.0.1")
    ok("驱动未预加载时仍能创建适配器并启动", started is True)
    ok("确实调用了 WintunCreateAdapter", fake.WintunCreateAdapter.called)
    ok("启动日志含驱动版本", any("Wintun 驱动" in m for m in msgs))

print("\n[3] SYSTEM Mesh 服务与提权")
ok("任务名常量", R.MESH_SVC_TASK == "RemoteMeshSvc")
for fn in ("run_mesh_svc_boot", "install_mesh_svc", "uninstall_mesh_svc",
           "mesh_svc_status", "_elevate_mesh_svc", "_mesh_svc_write_state",
           "_mesh_svc_read_state", "_mesh_svc_stop_flag"):
    ok(f"{fn} 已实现", callable(getattr(R, fn, None)))
ok("计划任务 SYSTEM + HIGHEST + ONSTART",
   '"/RU", "SYSTEM"' in src and '"/RL", "HIGHEST"' in src
   and '"/SC", "ONSTART"' in src)
ok("UAC 一次提权 ShellExecuteW runas",
   'None, "runas", exe, params, None, 1' in src)
ok("状态文件驱动 UI 显示", "_mesh_svc_state_path" in src)
ok("停止标志优雅退出", "mesh_svc.stop" in src)
ok("cfg 白名单保留 mesh_service", '"mesh_service"' in src)
ok("CLI 提供 SERVICE 参数",
   all(f'"{f}" in argv' for f in ("--mesh-svc-boot", "--install-mesh-svc",
                                   "--uninstall-mesh-svc", "--mesh-svc-status")))
ok("mesh 子命令 install/uninstall-svc",
   '"--install-svc"' in src and '"--uninstall-svc"' in src)

st = R.mesh_svc_status()
ok("mesh_svc_status 返回诊断字段",
   all(k in st for k in ("installed", "running", "dll_ok", "driver", "admin")))

with mock.patch.object(R, "_is_admin_win", return_value=True), \
     mock.patch.object(R, "_cfg_update"), \
     mock.patch.object(R.subprocess, "run") as run:
    run.return_value = types.SimpleNamespace(returncode=0, stdout="OK", stderr="")
    ok_r, msg_r = R.install_mesh_svc("777777", "10.99.0.9", 51821)
    ok("管理员安装直接执行计划任务", ok_r is True)
    cmds = [c.args[0][:2] for c in run.call_args_list]
    ok("包含 Create /Run", ["schtasks", "/Create"] in cmds
       and ["schtasks", "/Run"] in cmds)
    ok("TR 携带 SYSTEM boot 参数",
       any("--mesh-svc-boot" in str(c) for c in run.call_args_list))
    ok_ok, _ = R.uninstall_mesh_svc()
    ok("卸载包含 End / Delete", ok_ok is True
       and ["schtasks", "/Delete"] in [c.args[0][:2]
                                       for c in run.call_args_list])

with mock.patch.object(R, "_is_admin_win", return_value=False), \
     mock.patch.object(R.ctypes.windll.shell32, "ShellExecuteW",
                       return_value=42) as sh:
    ok_u, msg_u = R._elevate_mesh_svc("777777", "10.99.0.9", 51821)
    ok("普通权限触发一次 UAC 提权", ok_u is True and sh.called)
    ok("UAC 参数含 --install-mesh-svc",
       "--install-mesh-svc" in sh.call_args.args[3])

print("\n[4] GUI 与打包")
ok("GUI 一键安装按钮", '"⚙ 一键安装 Mesh"' in src
   and "_elevate_mesh_svc(g, v, wp)" in src)
ok("GUI 卸载服务按钮", '"🗑 卸载服务"' in src and "self._uninstall_mesh_svc" in src)
ok("GUI 普通权限启停不弹 UAC",
   'mesh_svc_status().get("installed")' in src and '"mesh=want"' not in src)
ok("GUI 自动轮询状态", "self._mesh_status_loop" in src)
ok("GUI 提示改为内置驱动", "内置签名 Wintun 驱动" in src)
ok("host.spec 打包 wintun.dll", "wintun.dll" in hspec and "WINTUN_DATAS" in hspec)
ok("view.spec 打包 wintun.dll", "wintun.dll" in vspec and "WINTUN_DATAS" in vspec)

print(f"\n结果：{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)

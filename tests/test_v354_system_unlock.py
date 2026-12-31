"""v3.54 测试：SYSTEM 解锁服务（Winlogon 安全桌面需 SYSTEM + SeTcbPrivilege）
 1) 权限诊断与 _is_system_process
 2) 会话注入 TokenSessionId=12、CreateProcessAsUserW 与守护循环
 3) 计划任务安装/卸载/状态查询（schtasks + GBK 解码）
 4) CLI 与 GUI 入口
"""
import sys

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


print("\n[1] 权限诊断")
ok("任务名常量", R.UNLOCK_SVC_TASK == "RemoteUnlockSvc")
ok("_is_system_process 返回布尔", isinstance(R._is_system_process(), bool))
ok("_is_admin_win 返回布尔", isinstance(R._is_admin_win(), bool))
ok("_wts_console_session 返回整数", isinstance(R._wts_console_session(), int))
ok("精确诊断 SeTcbPrivilege / err=5",
   "SeTcbPrivilege" in src and "err={err}" in src)
ok("64 位句柄 restype 声明",
   "user32.OpenDesktopW.restype = wintypes.HANDLE" in src)
ok("Winlogon 安全桌面错误码分支", "err in (5, 1314)" in src)

print("\n[2] 会话注入与守护")
ok("TokenSessionId 常量为 12", "a.SetTokenInformation(dup, 12," in src)
ok("复制 SYSTEM 主令牌",
   "a.DuplicateTokenEx" in src and "2, 1," in src)
ok("CreateProcessAsUserW 注入助手",
   "a.CreateProcessAsUserW" in src and "--unlock-helper" in src)
ok("互斥防止重复 boot",
   "Global\\\\RemoteUnlockBoot_" in src and "ERROR_ALREADY_EXISTS" in src
   or "== 183" in src)
ok("停止标志与优雅退出",
   "_unlock_svc_stop_flag" in src and
   '{"action": "quit"}' in src and "done.wait(3)" in src)
ok("助手崩溃后自动重启", "while not done.wait(1):" in src and "_t.sleep(2)" in src)

print("\n[3] 计划任务安装/卸载/状态")
ok("install_unlock_svc 使用 SYSTEM + HIGHEST",
   '"/RU", "SYSTEM"' in src and '"/RL", "HIGHEST"' in src)
ok("计划任务开机自启", '"/SC", "ONSTART"' in src)
ok("安装后立即运行", '"/Run", "/TN", UNLOCK_SVC_TASK' in src)
ok("卸载包含 End + Delete",
   '"/End", "/TN", UNLOCK_SVC_TASK' in src and
   '"/Delete", "/TN", UNLOCK_SVC_TASK, "/F"' in src)
ok("schtasks 输出 GBK 解码",
   src.count('encoding="gbk"') >= 4 and 'errors="replace"' in src)
st = R.unlock_svc_status("999991")
ok("status 返回结构", set(("installed", "helper", "code")) <= set(st))
ok("未安装任务时 installed=False", st["installed"] is False)

print("\n[4] CLI / GUI 接入")
for flag in ("--unlock-svc-boot", "--install-unlock-svc",
             "--uninstall-unlock-svc", "--unlock-svc-status"):
    ok(f"CLI 支持 {flag}", f'"{flag}" in argv' in src)
ok("GUI 安装/卸载按钮",
   "⚙ 安装 SYSTEM 解锁服务" in src and "🗑 卸载" in src)
ok("GUI 状态刷新", "_refresh_unlock_svc_state" in src)
ok("cfg 保留 unlock_svc_code", '"unlock_svc_code"' in src)

print(f"\n结果：{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)

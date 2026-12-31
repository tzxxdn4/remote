# 服务器多端口 STUN 部署说明（v3.20）

## 这个改动做什么

让中继服务器在 **3 个连续 UDP 端口**上都做 STUN 反射，客户端据此推断你的网络（NAT）端口分配规律，预测对端端口，提升 P2P 打洞成功率——尤其是对称 NAT 环境。这是从 nps 项目移植的核心算法。

## 服务器需要开放/监听的端口

| 端口 | 协议 | 用途 |
|---|---|---|
| 59666 | TCP + UDP | 中继主端口（原有，不用改） |
| 59667 | UDP | **新增**：STUN 多端口探测 |
| 59668 | UDP | **新增**：STUN 多端口探测 |

> 如果你的中继端口不是 59666，依次类推开放 `端口`、`端口+1`、`端口+2`。

## 第一步：服务器防火墙 / 云安全组放行

这是最容易漏的一步。在服务器控制台的安全组（或 iptables/firewalld）放行：

- **腾讯云/阿里云**：控制台 → 安全组 → 入站规则 → 添加 UDP 59667、59668
- **iptables**：
  ```bash
  iptables -I INPUT -p udp --dport 59667 -j ACCEPT
  iptables -I INPUT -p udp --dport 59668 -j ACCEPT
  ```
- **firewalld**：
  ```bash
  firewall-cmd --permanent --add-port=59667/udp
  firewall-cmd --permanent --add-port=59668/udp
  firewall-cmd --reload
  ```

主端口 59666 的 TCP+UDP 应该已经放行（否则现在就连不上），不用动。

## 第二步：更新服务器上的中继程序

服务器部署用的是独立文件 **`deploy/remote_server.py`**（零第三方依赖，宝塔/Linux 专用），
不是 `remote.py`！确认你服务器上跑的是这个文件（systemd 服务 `remote-relay.service`
里写的路径通常是 `/www/wwwroot/remote/remote_server.py`）。

必须用**新版的 `remote_server.py` 替换服务器上的旧文件**再重启。

### 情况 A：systemd 服务管理（推荐）

1. 把本地 **`deploy/remote_server.py`** 上传到服务器，覆盖旧文件
   （路径见 systemd 服务里的 ExecStart，一般是 `/www/wwwroot/remote/remote_server.py`）
2. 重启服务：
   ```bash
   systemctl restart remote-relay
   systemctl status remote-relay   # 确认 running
   ```
3. 看日志确认三行都出现：
   ```bash
   journalctl -u remote-relay -n 20 --no-pager
   ```
   应该看到：
   ```
   [STUN] UDP 反射已启动 0.0.0.0:59666
   [STUN] UDP 反射已启动 0.0.0.0:59667
   [STUN] UDP 反射已启动 0.0.0.0:59668
   ```

### 情况 B：守护脚本 + nohup（如果你用的是这种）

如果你服务器上有这样一个守护脚本（常配在 crontab 里定时执行）：

```bash
#!/bin/bash
if ! pgrep -f remote_server.py > /dev/null; then
  cd /www/wwwroot/remote
  nohup python3 remote_server.py 59666 >> /www/wwwroot/remote/relay.log 2>&1 &
fi
```

**这个脚本本身不用改**——启动命令 `python3 remote_server.py 59666` 不变，多端口是在
`remote_server.py` 内部实现的。

但要注意 `pgrep` 陷阱：**只要旧进程还在，脚本判定"已在运行"就不会启动新代码**。
所以正确步骤是：

1. 上传新版 `deploy/remote_server.py` 覆盖 `/www/wwwroot/remote/remote_server.py`
2. **手动杀掉旧进程**（关键！）：
   ```bash
   pkill -f "python3 remote_server.py"
   sleep 1
   pgrep -f remote_server.py || echo "旧进程已清除"
   ```
3. 执行你的守护脚本（或等 crontab 下次触发），它会用新文件重新启动：
   ```bash
   bash /路径/你的守护脚本.sh
   ```
4. 确认日志出现三行 `[STUN] UDP 反射已启动 ...`：
   ```bash
   tail -20 /www/wwwroot/remote/relay.log
   ```

> 只覆盖文件、不杀旧进程 = 跑的还是旧代码，多端口不会生效。

### 情况 C：宝塔面板

在宝塔的"Supervisor/进程守护"或"计划任务"里找到跑 `remote_server.py` 的进程，
替换文件后重启对应进程/任务。

## 第三步：更新本地客户端

把新打包的 `remote_view.exe` / `remote_host.exe` 替换掉本地旧版（主控端和被控端都要换）。

## 第四步：验证

1. 启动中继后，在本地 Python 环境测试三端口是否都通：
   ```bash
   python -c "
   import remote, socket
   remote._load_deps()
   s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.bind(('0.0.0.0',0)); s.setblocking(False)
   for p in (59666,59667,59668):
       ip,port=remote._stun_probe(s,'你的服务器域名或IP',p,'TEST',timeout=1.5)
       print(p, '->', ip, port)
   "
   ```
   三行都应该返回公网 IP:端口。如果某个端口返回 `None`，说明该端口没放行或服务没监听。

2. 启动客户端连接，状态栏如果出现 `STUN(中继+1) 反射 → ...`、`NAT端口增量=...` 说明多端口探测生效。

## 兼容性说明

- 如果服务器没升级（只监听主端口），客户端会静默跳过额外端口，回退到之前的公共 STUN 方案，**不影响正常使用**。
- 主端口 59666 行为完全不变，现有连接不受影响。
- 建议服务端和客户端同时更新，才能拿到完整的端口预测能力。

## 注意

- 端口跨度是固定 3 个（`STUN_PORT_SPAN=2`），代码里服务端和客户端必须一致。如果改了，两边都要改并重新部署。
- 确认服务器上游（机房/云厂商）没有额外防火墙拦截 UDP 59667/59668。

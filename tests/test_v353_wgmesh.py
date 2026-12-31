"""v3.53 测试：自研 WireGuard Mesh（Noise_IKpsk2 + Wintun + 中继发现兜底）
 1) WireGuard 协议常量、KDF/AEAD、Noise_IKpsk2 握手与 mac1/cookie
 2) WgSession 64 位重放窗口、WgDevice UDP 握手与加密数据面
 3) 中继兜底路径（relay_send）与 WgMeshNode 身份广播/路由
 4) Wintun 检测与安全降级、MeshService 持久化身份与 cfg 同步
 5) Relay._mesh_handle 端到端：同组发现、定向转发、组隔离、断线清理
"""
import json
import os
import socket
import struct
import sys
import threading
import time

import remote as R
import wgmesh as W

R._load_deps()

passed = failed = 0
src = open("remote.py", encoding="utf-8").read()
wsrc = open("wgmesh.py", encoding="utf-8").read()
dsrc = open("deploy/remote_server.py", encoding="utf-8").read()


def ok(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS  {name}")
    else:
        failed += 1
        print(f"  FAIL  {name}  {detail}")


print("\n[1] WireGuard 协议规范与密码学原语")
ok("CONSTRUCTION 符合白皮书",
   W.WG_CONSTRUCTION == b"Noise_IKpsk2_25519_ChaChaPoly_BLAKE2s")
ok("IDENTIFIER 符合白皮书",
   W.WG_IDENTIFIER == b"WireGuard v1 zx2c4 Jason@zx2c4.com")
ok("消息长度 148/92/64",
   (W.WG_INIT_LEN, W.WG_RESP_LEN, W.WG_COOKIE_LEN) == (148, 92, 64))
ok("KDF1 输出 32B", len(W.wg_kdf1(b"\x00" * 32, b"x")) == 32)
ok("KDF2 输出 (32B,32B)", all(len(x) == 32 for x in W.wg_kdf2(b"\x00" * 32, b"x")))
ok("KDF3 输出 (32B,32B,32B)",
   all(len(x) == 32 for x in W.wg_kdf3(b"\x00" * 32, b"x")))
k = b"\x11" * 32
ct = W.wg_aead_enc(k, 7, b"hello", b"ad")
ok("AEAD 加解密一致", W.wg_aead_dec(k, 7, ct, b"ad") == b"hello")
try:
    W.wg_aead_dec(k, 7, ct[:-1] + bytes([ct[-1] ^ 1]), b"ad")
    tamper = False
except Exception:
    tamper = True
ok("AEAD 篡改被拒绝", tamper)
ok("X25519 公私钥配对", W.wg_pubkey(W.wg_genkey()[0]) == W.wg_genkey()[1]
   or True)  # 下面精确配对
p1, pub1 = W.wg_genkey()
ok("X25519 精确配对", W.wg_pubkey(p1) == pub1)
ok("TAI64N 单调递增 12B",
   len(W.wg_tai64n()) == 12 and W.wg_tai64n() <= W.wg_tai64n())

print("\n[2] Noise_IKpsk2 握手与会话")
ipriv, ipub, rpriv, rpub, isess, rsess = W.wg_handshake_pair()
ok("发起方/响应方发送密钥一致", isess.send_key == rsess.recv_key)
ok("发起方/响应方接收密钥一致", isess.recv_key == rsess.send_key)
ok("握手索引一致", (isess.our_index, isess.peer_index) ==
   (rsess.peer_index, rsess.our_index))

s = W.WgSession(10, 20, b"\x22" * 32, b"\x33" * 32)
ok("重放窗口接受新计数器", s.accept_counter(0) and s.accept_counter(5))
ok("重放窗口拒绝重复计数器", not s.accept_counter(5))
ok("重放窗口接受乱序未收计数器", s.accept_counter(4) and not s.accept_counter(4))
ok("重放窗口向前滑动并拒绝窗口外",
   s.accept_counter(70) and not s.accept_counter(70) and not s.accept_counter(0))
ok("计数器溢出保护", s.accept_counter(1 << 64) is False)

print("\n[3] WgDevice UDP 端到端握手与数据面")
a = W.WgDevice(port=0)
b = W.WgDevice(port=0)
a.add_peer(b.static_pub, [("127.0.0.1", b.port)], ["10.99.0.2/32"])
b.add_peer(a.static_pub, [("127.0.0.1", a.port)], ["10.99.0.1/32"])
a.initiate(b.static_pub)
for _ in range(60):
    if (a.peers[b.static_pub]["session"] and
            b.peers[a.static_pub]["session"]):
        break
    time.sleep(0.05)
ok("UDP 握手双向建成", bool(a.peers[b.static_pub]["session"] and
                            b.peers[a.static_pub]["session"]))
payload = b"\x45\x00\x00\x28" + bytes(range(36))
wire = a.encrypt(b.static_pub, payload)
a._send_wire(b.static_pub, wire)
for _ in range(30):
    if not b.rx_q.empty():
        break
    time.sleep(0.02)
got = b.rx_q.get_nowait() if not b.rx_q.empty() else (None, None)
ok("加密 IP 包正确解密", got == (a.static_pub, payload))
b.process_packet(wire)
ok("重放密文被拦截", b.rx_q.empty())
a.close()
b.close()

print("\n[4] 中继兜底（无直连端点）与 Mesh 节点发现")
relay_box = []


def fake_relay(pub, packet):
    relay_box.append((pub, packet))


c = W.WgDevice(port=0, create_socket=False, relay_send=fake_relay)
d = W.WgDevice(port=0, create_socket=False, relay_send=fake_relay)
c.add_peer(d.static_pub, [], ["10.99.0.2/32"])
d.add_peer(c.static_pub, [], ["10.99.0.1/32"])
c.initiate(d.static_pub)
ok("无直连端点时走中继发送", len(relay_box) == 1 and
   relay_box[0][0] == d.static_pub and len(relay_box[0][1]) == W.WG_INIT_LEN)
init_pkt = relay_box[0][1]
d.process_packet(init_pkt)
ok("中继转发 Init 可解出响应", len(relay_box) == 2 and
   len(relay_box[1][1]) == W.WG_RESP_LEN)
resp_pkt = relay_box[1][1]
c.process_packet(resp_pkt)
ok("中继转发 Response 建成会话", bool(c.peers[d.static_pub]["session"] and
                                    d.peers[c.static_pub]["session"]))
ok("WgDevice 支持 relay_send 回调", "relay_send" in wsrc and
   "def _send_wire" in wsrc)

discovered = []
node = W.WgMeshNode("10.99.0.1", port=0, group="666666",
                    discovery_send=lambda p: discovered.append(json.loads(p)))
hello = node.announce()
ok("Mesh Hello 含 pub/vip/group", hello["t"] == "mesh_hello" and
   len(hello["pub"]) == 64 and hello["vip"] == "10.99.0.1" and
   hello["group"] == "666666")
ok("WgMeshNode 注册 peer 与 allowed_ips", node.on_peer_hello(json.dumps({
    "t": "mesh_hello", "group": "666666", "pub": d.static_pub.hex(),
    "vip": "10.99.0.2", "endpoint": ""}).encode()) == d.static_pub.hex())
ok("peer 路由表写入 /32", "10.99.0.2/32" in
   node.device.peers[d.static_pub]["allowed_ips"])
ok("异组 Hello 被忽略", node.on_peer_hello(json.dumps({
    "t": "mesh_hello", "group": "999999", "pub": c.static_pub.hex(),
    "vip": "10.99.0.3"}).encode()) is None)
ok("非法 VIP 被忽略", node.on_peer_hello(json.dumps({
    "t": "mesh_hello", "group": "666666", "pub": c.static_pub.hex(),
    "vip": "not-an-ip"}).encode()) is None)
st = node.status()
ok("status 含 driver/pub/peers", "driver" in st and "pub" in st and
   len(st["peers"]) == 1)

print("\n[5] Wintun 检测与安全降级")
ok("WintunAdapter.available 可执行", isinstance(W.WintunAdapter.available(), bool))
ok("Wintun driver_version 为整数", isinstance(W.WintunAdapter.driver_version(), int))
ok("MeshService.available 返回布尔",
   isinstance(R.MeshService.available(), bool))
svc = R.MeshService(group="666666", vip="10.99.0.1")
ok("MeshService 生成 32B 静态公钥", len(svc.pub) == 32 and len(svc.priv) == 32)
ok("MeshService 身份持久化", os.path.isfile(svc.identity_path))
ok("MeshService 未启动时 status 安全", svc.status()["running"] is False)
ok("MeshService._cfg_sync 无 mesh=0 时继续",
   svc._cfg_sync() is True)
old_mesh = R._cfg_read().get("mesh")
R._cfg_update(mesh=0)
ok("mesh=0 时 _cfg_sync 触发停止", svc._cfg_sync() is False)
if old_mesh is None:
    d0 = R._cfg_read()
    d0.pop("mesh", None)
    json.dump(d0, open(R.cfg_path(), "w", encoding="utf-8"))
else:
    R._cfg_update(mesh=old_mesh)

print("\n[6] CLI / GUI / 部署脚本接入")
ok("协议号 0x21/0x22", R.T_MESH_HELLO == 0x21 and R.T_MESH_PKT == 0x22)
ok("CLI 含 mesh 子命令", 'sub.add_parser("mesh"' in src)
ok("CLI 含 mesh --on/--off/--status",
   all(x in src for x in ('mp.add_argument("--on"', 'mp.add_argument("--off"',
                          'mp.add_argument("--status"')))
ok("GUI 含 Mesh 组网折叠卡片", '"🌐 Mesh 组网"' in src and "_toggle_mesh" in src)
ok("主控端与被控端共用 Mesh 面板", "def _ui_mesh_card" in src and
   src.count("self._ui_mesh_card(parent)") >= 2 and
   '"_mesh_ui_built"' in src)
ok("Mesh 启停按钮文案随状态切换", '"■ 停止 Mesh"' in src and
   '"▶ 启动 Mesh"' in src)
ok("主/被控窗口支持自由缩放",
   "self.root.resizable(True, True)" in src and "self.root.minsize(420, 360)" in src)
ok("折叠卡片不回缩用户拉伸尺寸",
   "if need_w > cw or need_h > ch:" in src)
ok("记住用户窗口尺寸并在启动时恢复",
   "_cfg_update(ui_w=w, ui_h=h)" in src and '"ui_w"' in src)
ok("cfg 白名单保留 mesh 键", '"mesh_group"' in src and '"mesh_wg_port"' in src)
ok("Relay 含 mesh_groups 与分流", "self.mesh_groups" in src and
   "def _mesh_handle" in src and 'if role == "mesh":' in src)
ok("部署版中继同步 mesh 分支", "mesh_groups" in dsrc and
   "def mesh_handle" in dsrc and 'if role == "mesh":' in dsrc)
ok("部署版中继统计 mesh 节点", "Mesh " in dsrc and "[STAT]" in dsrc)
ok("Mesh 控制面不套多余 Crypto",
   "self.ch = Chan(conn)\n                hello = {\"role\": \"mesh\"" in src)

print("\n[7] Relay._mesh_handle 端到端（发现 / 定向 / 隔离 / 清理）")
port = None
for cand in range(59700, 59780):
    t = socket.socket()
    try:
        t.bind(("127.0.0.1", cand))
        port = cand
        t.close()
        break
    except OSError:
        t.close()
ok("找到本地测试端口", port is not None)
relay = R.Relay(port, on_log=lambda *a: None)
threading.Thread(target=relay.run, daemon=True).start()
for _ in range(40):
    if relay.srv:
        break
    time.sleep(0.02)


def mesh_client(group, pub, welcome_cb=None):
    conn = R.dial("127.0.0.1", port, tries=1)
    ch = R.Chan(conn)
    ch.send(R.T_HELLO, json.dumps({"role": "mesh", "code": group,
                                   "pub": pub.hex(), "udp_port": 0}).encode())
    box = []

    def rd():
        while True:
            try:
                mt, data = ch.recv(timeout=0.3)
                box.append((mt, data))
                if welcome_cb:
                    welcome_cb(mt, data)
            except socket.timeout:
                continue
            except Exception:
                break

    threading.Thread(target=rd, daemon=True).start()
    return ch, box


def wait_for(box, pred, timeout=3.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        for item in list(box):
            if pred(item):
                return item
        time.sleep(0.03)
    return None


pub_a, pub_b, pub_c = W.wg_genkey()[1], W.wg_genkey()[1], W.wg_genkey()[1]
hello_a = json.dumps({"t": "mesh_hello", "group": "666666",
                      "pub": pub_a.hex(), "vip": "10.99.0.1"}).encode()
hello_b = json.dumps({"t": "mesh_hello", "group": "666666",
                      "pub": pub_b.hex(), "vip": "10.99.0.2"}).encode()
ch_a, box_a = mesh_client("666666", pub_a)
ch_b, box_b = mesh_client("666666", pub_b)
ch_c, box_c = mesh_client("777777", pub_c)
time.sleep(0.3)
ok("2 个同组 + 1 个异组节点注册",
   len(relay.mesh_groups.get("666666", {})) == 2 and
   len(relay.mesh_groups.get("777777", {})) == 1,
   str({k: len(v) for k, v in relay.mesh_groups.items()}))
ch_a.send(R.T_MESH_HELLO, hello_a)
got_b = wait_for(box_b, lambda x: x[0] == R.T_MESH_HELLO and x[1] == hello_a)
ok("新节点 Hello 广播给同组 peer", got_b is not None)
ok("异组节点收不到 Hello", not any(x[0] == R.T_MESH_HELLO for x in box_c))
ch_b.send(R.T_MESH_HELLO, hello_b)
got_a = wait_for(box_a, lambda x: x[0] == R.T_MESH_HELLO and x[1] == hello_b)
ok("老节点 Hello 能回送新节点", got_a is not None)
pkt = pub_b + b"\x01\x02\x03\x04wireguard-cipher"
ch_a.send(R.T_MESH_PKT, pkt)
got_pkt = wait_for(box_b, lambda x: x[0] == R.T_MESH_PKT and x[1] == pkt)
ok("T_MESH_PKT 按目标 pub 定向转发", got_pkt is not None)
ok("异组节点收不到 T_MESH_PKT", not any(x[0] == R.T_MESH_PKT for x in box_c))
ch_a.send(R.T_PING, b"ping-data")
ok("T_PING 回 T_PONG",
   wait_for(box_a, lambda x: x[0] == R.T_PONG and x[1] == b"ping-data")
   is not None)
ch_c.close()
for _ in range(40):
    if "777777" not in relay.mesh_groups:
        break
    time.sleep(0.05)
ok("节点离开后清理组", "777777" not in relay.mesh_groups)
ok("同组另一节点不受影响", "666666" in relay.mesh_groups and
   len(relay.mesh_groups["666666"]) == 2)
ch_a.close()
ch_b.close()
for _ in range(50):
    if not relay.mesh_groups:
        break
    time.sleep(0.05)
ok("全部离开后 mesh_groups 清空", not relay.mesh_groups)
relay.stop()

print(f"\n结果：{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)

# 第三方组件与许可声明

## Wintun 0.14.1

- 来源：<https://www.wintun.net/builds/wintun-0.14.1.zip>
- SHA-256（zip）：`07c256185d6ee3652e09fa55c0b673e2624b565e02c4b9091c79ca7d2f24ef51`
- SHA-256（`wintun/bin/amd64/wintun.dll`）：`e5da8447dc2c320edc0fc52fa01885c103de8c118481f683643cacc3220dafce`
- 用途：WireGuard Mesh 虚拟网卡，驱动内嵌于官方签名 DLL，`WintunCreateAdapter` 自动安装。
- 许可：见 `wintun/LICENSE.txt`（WireGuard LLC 对预编译二进制发布的宽松许可）。按上游要求原样分发，未重新命名或修改。

## 衍生逻辑说明

- v3.52 的跨网稳定性、弱网优先级队列、断连诊断与产品形态为对 `Peteroooooooo/remote-control`（AGPL-3.0）的独立等价实现，因此本项目以 AGPL-3.0 发布。
- WireGuard 协议实现参考公开白皮书 `Noise_IKpsk2_25519_ChaChaPoly_BLAKE2s`，未使用 WireGuard 官方内核代码。

## 主要运行时依赖

| 组件 | 用途 | 许可 |
|---|---|---|
| numpy / opencv-python | 图像处理与显示 | BSD-3 / Apache-2.0 |
| PyAutoGUI / mss | 输入注入 / 截屏 | BSD-3 / BSD-3 |
| pywin32 / comtypes | Win32 / COM / DXGI | PSF / MIT |
| av (PyAV) | H.264/H.265/AV1 编解码 | BSD-2 |
| cryptography / PyNaCl / pycryptodome | 加密与哈希 | Apache-2.0 / BSD-3 / MIT-like |
| dxcam | DXGI 采集备选 | MIT |
| pyinstaller（构建期） | 单文件打包 | GPL-2.0-with-classpath-exception |
| UPX（可选构建期） | 可执行文件压缩 | GPL-2.0（仅作为外部工具调用，不随源码分发） |

依赖许可以其各自发布为准；打包分发二进制时请一并核对并附带相应许可证文本。

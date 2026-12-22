# 本地验收记录 · 2026-12-22

本次验收在 Windows amd64 上使用 Go 1.24.13、Python 3.14.3 和本机浏览器。网络服务测试均使用回环地址、临时目录和临时鉴权值。

## 第三轮返修 · Nginx 重载后的 SNI 探测

据部署反馈，Nginx 重载时旧 worker 仍可能接收 443 连接，导致 TLS 握手失败（curl 退出码 35）。脚本现要求安装 `ss`，每轮先确认 `127.0.0.1:10450` 正在监听，再经本机 443 和域名 SNI 请求 `/healthz`。每次 curl 最长 5 秒，轮间等待 1 秒，连续两次成功才通过。15 轮内未稳定则触发回滚。首次签发证书时为 Certbot 添加 `--deploy-hook "systemctl reload nginx"`，已有证书的续期配置不会被改写。

`bash -n deploy/deploy-tokyo.sh` 通过，`python -m unittest discover -s worker/tests -v` 22 项全部通过。新增离线测试模拟监听延迟及间歇性握手失败，第 6 轮连续成功后通过。持续握手失败时，15 次探测、14 次等待后仅触发一次模拟回滚。本轮未连接东京服务器，未实际重载 Nginx 或执行证书续期。

## 第二轮返修

| 检查命令 | 最终复跑结果 |
|---|---|
| `go vet ./...` | 通过 |
| `go test -race -count=1 -v -ldflags="-extldflags=-lapi-ms-win-core-synch-l1-2-0" ./...` | 13 项通过，无数据竞争报告。沿用首轮 Windows 临时 Zig 工具链 |
| `python -m unittest discover -s worker/tests -v` | 20 项通过 |
| `nbformat.validate`、Notebook Python AST、`node --check hub/internal/web/static/studio.js`、CI YAML 解析 | 通过 |
| `python tools/test_studio.py` | 3 项通过。Playwright 使用本机 Edge、Git Bash、curl、jq 和临时 Go Hub，耗时 52.135 秒 |

HTTP/2 跨心跳测试耗时 15.19 秒。浏览器在首次刷新完成后观测 15.5 秒，未发生额外 GET 请求。随后从工作台之外创建任务，页面自动发出 3 个 GET 请求，分别读取 summary、workers 和 jobs。

- SSE 写入和刷新后立即清除本轮写期限。HTTP/2 测试在同一条连接中读取首帧、15 秒空闲心跳、注册节点和新建任务后的两帧。稳定排列运行任务和 CU 求和顺序，避免同一快照出现不同字节序列。前端忽略重复帧，刷新间隔改为 800 毫秒。
- 工作台的本地首帧在每次提交时单独上传。浏览器回归检查旧任务删除后对应首帧返回 404、重新提交产生不同 ID、历史首帧失效时提供中文提示及重新选图后的恢复。
- 浏览器从弹窗直接读取并执行 Bash/curl 和 Python 示例。每段分别执行文生与首帧图生。真实 Hub 配合模拟 Worker，逐项核对任务类型、首帧 ID 和下载字节。测试使用带 MP4 文件头的固定数据，首轮可播放短片的验证单独记录在下方。
- LRU 回收测试使用临时文件、模拟可用空间和下载器，覆盖总需求加 4 GiB、冷热顺序、共享权重和断点保护、孤立文件、取消和回收后仍不足的报错。Windows 上模拟了 Linux 文件锁接口。
- 模拟请求和子进程验证可选 HF 凭证通过请求头或 aria2c 的标准输入传递，检查命令行、子进程环境和对外错误中无测试凭证。另验证四种 GPU 费率、未知 GPU 和环境覆盖、调试隧道 HTTP/2 参数，以及 Notebook 三个必填项的缺失与空白、可选凭证有无和退出清理。
- 三个鉴权入口共享每 IP 60 秒滑动窗口，仅失败计数。覆盖第 13 次失败返回 429、重试提示 60 秒、有效凭证放行、IPv6 地址隔离、回环代理与直连来源识别、64 个并发失败请求、1,024 项上限和过期回收。
- 已核对首轮文件摘要并删除 `hub/dist/video-hub-linux-amd64`。工作台回归本地只在临时目录中构建 Windows 测试程序，测试结束后自动清理。CI 使用当次 Linux 构建产物运行工作台回归，正式发布以 Actions 为准。

## 首轮自动化检查（历史记录）

| 检查 | 本机结果 |
|---|---|
| `go vet ./...` | 通过 |
| `go test -count=1 ./...` | 11 项通过 |
| `go test -race -count=1 -v -ldflags="-extldflags=-lapi-ms-win-core-synch-l1-2-0" ./...` | 11 项通过，未报告数据竞争 |
| `python -m unittest discover -s worker/tests -v` | 13 项通过 |
| `nbformat.validate`、两个代码单元的 Python AST 解析 | 通过。Notebook 为 1 个 Markdown 和 2 个代码单元 |
| `node --check hub/internal/web/static/studio.js`、`bash -n deploy/deploy-tokyo.sh`、工作流 YAML 解析 | 通过，部署只做静态检查和 SNI 文本变换测试 |

本机竞态检测使用临时 Zig 0.13.0 的 `zig cc -target x86_64-windows-gnu`。初次链接缺少 Windows 的 `WaitOnAddress`、`WakeByAddressAll` 和 `WakeByAddressSingle`，显式指定工具链提供的同步库后通过。该参数仅适用于此次本地测试。Actions 在 Ubuntu 直接使用 `go test -race -v ./...`。

按 README 的发布参数交叉编译得到 6,422,712 字节的 Linux amd64 文件。检查 ELF 头，未见动态解释器或动态段，HTML、CSS、JS、SVG 字节内容都存在于二进制。此次本地 SHA-256 为 `e2481666cf42b84fb21886dc804358f51a97ea30af1dce3765e3fe28b26fcb9c`。部署以对应 CI 产物和校验文件为准，构建环境和 Git 元数据可能影响摘要。

## 首轮模板与媒体（历史记录）

- 五个原始文件的摘要已对照 `worker/templates/sources.sha256`。转换后的 122 个节点、164 条边经过引用和槽位检查，29 种节点类型均在 Notebook 固定版本的 ComfyUI 源码中找到注册定义。测试覆盖不同加速分支、H3 两种编码器、5B 有图及无图、首帧与自定义种子占位符。
- 对照 HF 镜像提供的两份仓库元数据，18 个文件路径、大小和 LFS SHA-256 与清单一致。未下载全套模型。测试使用小型模拟文件验证不完整或摘要错误的文件不会发布。
- 浏览器连接本地真实 Hub，使用 Python Worker HTTP 客户端模拟 GPU 节点。登录、批量四条、SSE 更新、取消、重试、复用、API 示例、首帧和自定义图提交、登出均通过。桌面宽度 1440 px，移动宽度 390 px，无横向滚动。FFmpeg 合成的 3 秒 H.264 测试片成功播放并定位到第 2 秒。`bytes=4-7` 返回 206 和 `ftyp`。
- 本机单独进行四个并发 HTTP 客户端的短时测试。三轮各四条任务，每条上报四次进度并上传带 MP4 文件头的 8 MiB 合成数据。12 条完成，20 MiB 配额下留存 2 个文件、共 16 MiB，10 条记录标记回收。49 个进程工作集样本范围 9.53–14.15 MiB。浏览器播放测试另一次采样为 15.45 MiB。数据仅代表本机短时负载。

## 上线前仍需实测

GitHub Actions 的 Ubuntu 测试与 Release、Colab 一键安装及 Secrets、真实模型下载和 GPU 推理、长视频与 H3 音轨、会话断线与 GPU 实际归还、极限上传和 VPS 长时间内存占用均未实测。东京服务器未连接。SNI、Certbot 和 systemd 需按实际配置验收。

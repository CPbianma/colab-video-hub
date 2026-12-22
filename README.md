# colab-video-hub

一个单机 Go 队列和一组只发起出站连接的 Colab GPU Worker。浏览器提交任务后立即得到 ID，生成期间可关闭页面。Hub 只保存任务、首帧和 MP4。ComfyUI 与模型始终留在 GPU 运行时。

[在 Colab 打开 Notebook](https://colab.research.google.com/github/CPbianma/colab-video-hub/blob/main/colab/colab_video_worker.ipynb) · [工作流来源](worker/templates/sources.sha256) · [权重清单](worker/weights.json) · [部署](#东京部署)

链接和 Notebook 默认从 `CPbianma/colab-video-hub@main` 读取。首次发布前链接不可用。Fork 后同步更新链接和第 1 格的 `REPO`，生产运行建议将 `REF` 固定到审核过的提交。不要将私有密钥、运行输出或视频提交到仓库。

## 运行原理

![工作台实拍，尚无节点连接](docs/studio.png)

[查看本地验收记录与验证边界](docs/verification.md)

```text
浏览器 / API ── HTTPS ──▶ Nginx SNI :443 ──▶ 127.0.0.1:10450 ──▶ Go :18090
    ▲                        ▲                                      │
    └── SSE / Range MP4 ─────┘                          state.json + uploads + artifacts
                             │
  acc1 … acc4 ─── 各自出站 HTTPS 注册、心跳、领取、进度与上传
       └── 每个运行时各有一份 127.0.0.1:8188 ComfyUI 和临时权重
```

- Hub 用 Go 1.24 标准库、`embed.FS` 和单进程内存索引。无需 Node 构建、数据库、Docker 或入站 Colab 隧道。请求不会等待整次推理。上传的 HTTP 连接仍受带宽、代理限制与超时约束，建议域名使用 DNS-only 直连 Nginx。
- 领取在同一把写锁内完成。一个 Worker 同时只持有一个任务。先匹配最低显存、预设系统内存、精确 GPU 档位以及指定账号或 Worker ID，再按 `priority + 等待分钟数 + 亲和度` 排序。热模型加 8，落盘加 4，同分先创建者优先。等待项持续增加，能超过有界的优先级差。
- Worker 每 10 秒发心跳，空队列每 3 秒再拉取。Hub 每 10 秒巡检，最后心跳超过 45 秒即失效，通常在第 45–55 秒处理。运行任务按 `attempts < MAX_JOB_RETRIES` 重新入队，默认最多共领取 3 次。重试从第一步开始，保留种子、参数和最近 100 条失败记录。客户端主动重试重置次数。
- 每次发放独立 `lease_id`。取消、重领、注销、同账号重新注册后，旧租约的进度和成片均会被拒绝。上传前和原子发布前各验证一次。网络分区可能导致重复计算，只有有效租约可以提交成品。
- `state.json.tmp → Sync → Rename` 后才公布新索引。启动时处理未提交的媒体和临时文件。首帧按引用共享，最后一条任务删除时回收，无人引用的上传 24 小时过期。限额统计已提交的首帧和视频，优先回收最早完成的 MP4，保留 `artifact_evicted=true` 的记录。单个结果超额返回 507。临时上传、打开中的旧文件和元数据另需空余磁盘。请定期清理历史任务，避免接近单机上限（2,000 条任务、2,048 个首帧、128 个节点记录、新任务元数据预算约 4 MiB）。
- `GOMEMLIMIT=40MiB` 是 Go 堆与运行时的软目标。systemd 设置 `MemoryHigh=64M`、`MemoryMax=128M`。上传先读 512 字节识别类型再流式落盘，支持最多 8 个同时写入，播放由 `http.ServeContent` 提供。20–40 MiB 是常规负载的设计目标，需在实际 Linux 服务上监测 RSS、cgroup 和页缓存。一个数据目录只能交给一个 Hub 实例。

## 模型选择与基准

以下大小按清单中 LFS 字节数相加，以 GiB 计，含默认 LoRA。共享文件只下载一次。表中的耗时来自上游公开资料，未在本项目的 Colab L4 或 A100 上复现。

| 预设 | 类型、默认模式 | 磁盘 | 建议环境 | 公开参考及限制 |
|---|---|---:|---|---|
| `wan22-14b-t2v` | 文生，16 fps，4 步 | 35.42 | L4 高内存 / A100 | 4090D 24GB、640²，FP8 首次/再次约 536/513 s，加 LoRA 约 108/71 s |
| `wan22-14b-i2v` | 图生，16 fps，4 步 | 35.42 | L4 高内存 / A100 | 同规格，FP8 约 536/513 s，加 LoRA 约 97/71 s |
| `wan22-5b-ti2v` | 文生或图生，24 fps，20 步 | 16.90 | L4 / A100 | Wan 官方报告单张消费级 GPU 生成 5 秒 720P 少于 9 分钟，推理配置不同 |
| `minimax-h3-t2v` | 文生音画，24 fps，8 步 | 49.81 / 39.14 | L4 约 53GB 系统内存 / A100 | 官方介绍原生立体声音画、最高 2K 和 15 秒。未找到本量化组合可比的出片耗时 |
| `minimax-h3-i2v` | 首帧音画，24 fps，8 步 | 同上 | 同上 | 与 H3 文生共用模型。实际分辨率随输入图比例变化 |
| `custom-comfyui` | 自定义 API 图 | 由图决定 | 自选 | 需预装自定义节点及其权重，必须输出 MP4 |

数据出处为 [Wan T2V 模板说明](https://github.com/Comfy-Org/workflow_templates/blob/main/templates/video_wan2_2_14B_t2v.json)、[Wan I2V 模板说明](https://github.com/Comfy-Org/workflow_templates/blob/main/templates/video_wan2_2_14B_i2v.json)、[Wan2.2 官方 README](https://github.com/Wan-Video/Wan2.2)、[MiniMax H3 介绍](https://www.minimax.io/blog/minimax-h3)。上游指标不含本系统网络搬运，厂商能力上限也不保证每张卡都能达到。Wan 预设对应 Apache-2.0 权重系列，请另行查看各模型、LoRA 及生成内容的许可条款。

### 模板与文件核对

1. `tools/convert_templates.py` 接收下载目录。使用原始 `benchmarks_video_wan2_2_14B_t2v.json`、`benchmarks_video_minimax_h3_t2v.json` 和三个 UI 文件 `templates_video_wan2_2_14B_i2v.json`、`templates_video_wan2_2_5B_ti2v.json`、`templates_video_minimax_h3_i2v.json`。依照图内连线、控件顺序和子图端口展开。原文件摘要见 `worker/templates/sources.sha256`。执行 `python tools/convert_templates.py /path/to/comfy_templates` 可重建。
2. Wan 14B 使用高噪与低噪两段 `KSamplerAdvanced`。LightX2V 为 2+2 步、CFG 1，关闭后为 10+10 步、CFG 3.5。T2V 为 `EmptyHunyuanLatentVideo`，I2V 从 `LoadImage` 接 `WanImageToVideo`，输出 0/1/2 分别接正向、反向、初始 latent。5B 用 `Wan22ImageToVideoLatent`，无图时直接移除 `start_image` 及孤立节点。Wan 目标帧数按 `4 × floor(duration × fps / 4) + 1` 对齐。
3. H3 使用 `MiniMaxH3ImageToVideo`、`BasicGuider`、`SamplerCustomAdvanced`、视频与音频 VAE 双解码后经 `CreateVideo` 合流。无独立负向提示词，固定 24 fps，帧数按模板先取整再向上对齐到 `17k+5`，5 秒为 124 帧。T2V 用显式宽高替代 `ResolutionSelector`。I2V 原文件默认由选择器供给宽高，另有一条未接入的缩放支路。本项目将 `LoadImage` 接到 `first_frame`，同时通过 `ImageScaleToTotalPixels → GetImageSize` 供给宽高，以请求宽高乘积作为像素预算，保持原图比例并对齐 32。按 8 步 LoRA 配置覆盖子图内部的 6 步控件，标准模式 20 步。
4. 生成前裁剪开关及未选择的权重支路，校验节点、必填输入、上游槽位、环和文件名。默认 `SaveVideo` 写 H.264 MP4。ComfyUI 固定到 [3e5ff5a](https://github.com/Comfy-Org/ComfyUI/tree/3e5ff5a1de4ba9e0718c35464f28e4093ae1f0c7)。升级前核对新版本的节点 schema。
5. `worker/models_catalog.py` 从模板取依赖，根据 `worker/weights.json` 构造带提交号的 [Wan](https://huggingface.co/Comfy-Org/Wan_2.2_ComfyUI_Repackaged) 和 [H3](https://huggingface.co/Comfy-Org/MiniMax-H3) 下载地址。18 项大小及 SHA-256 取自 HF 镜像的 LFS 元数据，其中 Wan 旧地址对应的仓库 ID 已显示为 `Comfy-Org/Wan-2.2`。实际下载走 huggingface.co。`aria2c -x16 -s16 -c` 优先，缺失时走 requests Range。使用文件锁、临时文件、逐字节摘要验证、原子改名。不会向仓库写入权重。校验通过后同一进程按 mtime 和大小复用。
6. L4 和 A100 默认加载 `qwen3vl_32b_minimax_h3_int8_convrot.safetensors`，计算能力 ≥ 10.0 默认使用 `qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors`。下载与 `CLIPLoader.clip_name` 同源。强制 NVFP4 前自行确认 GPU 和算子支持。

### 预算与四账号运行

CU 费率会随时间、GPU、内存配置和套餐变化。下表是规划假设，按每号每月可用 100 CU、合计约 400 CU 估算，启动、模型下载和空闲时间都可能消耗 CU。用 Colab 资源面板显示的当期费率覆盖 `CU_PER_HOUR`。

| GPU | 假设 CU/h | 每号可用 GPU 小时 | 四号合计 GPU 小时 | 15 分钟空闲消耗 CU |
|---|---:|---:|---:|---:|
| T4 | 1.8 | 55.56 | 222.22 | 0.45 |
| L4 | 2.2 | 45.45 | 181.82 | 0.55 |
| A100 | 7.5 | 13.33 | 53.33 | 1.88 |
| H100 | 18.5 | 5.41 | 21.62 | 4.63 |

未知 GPU 档位默认记为 0，表示缺少估算数据。每号和四号小时数分别按 100 和 400 除以费率计算，空闲 15 分钟按费率乘 0.25 计算，结果四舍五入到小数点后两位。

单条估算费用为 `运行秒数 × 费率 / 3600`，另加冷启动和空闲分摊。四张相同卡并行时，单位墙钟时间的 CU 消耗也约为四倍。账号额度各自结算，Hub 不读取余额或登录 Google。遵守 Colab 使用条款、可用配额和服务限制。

- 日常只开启一格运行中的 Worker。换号时先让下一个账号上线，再停止原账号。优先让当前任务完成。断线会重新计算。需要自动接力的任务请使用自动路由，固定账号或 GPU 类型后只会等待匹配节点。
- 集中抽卡时可先用 5B 做预览，再用一组同模型任务复用缓存。开启 2–4 个不同账号，选 4× 创建独立种子。Hub 按请求先后派工，不保证每号刚好一条。Colab 本地空间有限，建议把 H3 和 14B 分配到不同运行时。
- 无可领取任务的计时从第一次空响应开始。达到阈值后注销、关闭自管 ComfyUI，并在 Colab 内调用 `google.colab.runtime.unassign()`。计费停止以 Colab 的实际资源面板为准。`IDLE_TIMEOUT_MIN=0` 关闭空闲释放。心跳持续失联或注册失效时 Worker 也会停止，检查是否需要重新启动。
- `active_model` 表示最近一次成功推理的预设，用作缓存亲和度提示。ComfyUI 的 offload 可能主动回收显存。`installed_models` 表示该预设的默认完整文件已按大小落盘，首次使用仍会进行 SHA 校验。
- **请为 Worker 使用独立的 ComfyUI 模型目录。** 每次预热和执行预设前，Worker 在下载锁内计算本任务还需下载的总字节，并预留 4 GiB。空间不足时，按最近使用时间从旧到新回收 `models/` 下非本任务所需的 `.safetensors` 和孤立的 `.part`、`.aria2`、`.corrupt-*` 文件。命中已验证的权重也会刷新使用时间。当前任务的共享权重与续传文件受保护。自定义图自身不触发清理，但手工存放在该目录下的其他权重可能在后续切换预设时被回收，请另存原件。

## Colab 三格启动

1. 从上面的链接打开同一个 Notebook，选择 GPU 运行时。四个账号分别打开左侧钥匙图标，在 Secrets 添加前三项，逐个启用该笔记本的访问开关。第四项按需添加。

   | Secret | 内容 |
   |---|---|
   | `HUB_URL` | `https://video.cplearn.me` |
   | `WORKER_TOKEN` | 服务器 `WORKER_AUTH_TOKEN` 的值 |
   | `ACCOUNT_LABEL` | 每个运行时唯一，例如 `acc1` 到 `acc4` |
   | `HF_TOKEN` | 可选。用于 Hugging Face 权重下载，建议使用只读凭证，未配置时可匿名下载 |

2. 读第 0 格的说明。第 1 格拉取项目与固定版本的 ComfyUI，通过 uv 安装依赖。可配置 `PRELOAD_PRESET` 预下载单个预设、`IDLE_TIMEOUT_MIN`。第 2 格在 Notebook 内核中读取 Secrets 并运行 Agent，保持该格运行。预热只下载并校验权重，带时间戳的 `[preload]` 输出约每 5 秒显示下载量、速度和预计剩余时间，随后显示 SHA-256 校验进度。完成后立即通过心跳更新 `installed_models`，不会把预下载的模型标记为 `active_model`。无需 Drive 同步。新提交生效前先重启运行时以清除 Python 模块缓存。
3. 可在第 1 格用 `os.environ` 覆盖 `MINIMAX_CLIP_VARIANT=auto|int8|nvfp4` 和 `CU_PER_HOUR`。可选的 `HF_TOKEN` 由第 2 格在 Worker 运行期间写入环境变量，退出时恢复。下载器用 requests 请求头或 aria2c 的标准输入传递凭证。默认不公开 ComfyUI。仅调试时可选 `DEBUG_TUNNEL`，单独使用强制 HTTP/2 的 Quick Tunnel 和本地 Caddy 临时密码，约 30 分钟关闭。临时凭证仅显示在该格，勿分享输出。正常队列完全不需要此选项。
4. 普通 Linux GPU 主机也可运行。先装好兼容的 GPU PyTorch、ComfyUI 及其 requirements 和 `worker/requirements.txt`，设置上述三个同名环境变量及 `COMFY_DIR`，在仓库根执行 `python -m worker.worker_agent`。显存小于 20 GiB 时追加 `--lowvram`。显存达到 20 GiB 的 L4、A100、H100 等使用 ComfyUI 原生默认 DynamicVRAM，不传显存模式参数。ComfyUI 只监听 `127.0.0.1:8188`，日志位于其父目录的 `comfy.log`。等待就绪时，若受管子进程提前退出，Worker 会立即报告退出码及脱敏后的日志尾部（最多 30 个非空行、1,500 字符）。每个运行时只运行一个 Agent 和一份专用 ComfyUI。

工作台的任务进度中，3%–28% 对应权重准备，各文件均分这段进度。新下载文件的前 90% 用于下载，最后 10% 用于校验。已在磁盘上但尚未验证的文件使用完整区间校验。续传速度按采样间隔内的新增字节计算，速度为零时暂不估算剩余时间。

## 东京部署

Actions 在 push、PR 和手动触发时运行 `go vet`、`go test -race`、Python 单测、Notebook 校验及 Linux 静态编译。通过后上传 `video-hub-linux-amd64` artifact，推送 tag 时创建 Release。东京只部署 CI 产物。先验证流水线来源、提交号与 SHA256SUMS。

1. 确认域名 A/AAAA、80/443、防火墙、Nginx stream 的 `ssl_preread` 和 `proxy_protocol on`、现有 Certbot 账户、可用的 `127.0.0.1:10450` 和 `127.0.0.1:18090`。备份数据目录。脚本假设 Ubuntu 24.04 amd64，站点使用 `sites-available` 与 `sites-enabled`。输入文件需与 CI 构建来自同一版本。
2. 将解压后的二进制、`SHA256SUMS` 和本项目 `deploy/` 放到部署主机。由管理员审核后执行以下命令。脚本不会安装 Go、编译或运行 Docker。

   ```bash
   sudo bash deploy/deploy-tokyo.sh /path/to/extracted-artifact
   sudo systemctl status video-hub --no-pager
   curl -fsS http://127.0.0.1:18090/healthz
   curl -4fsS https://video.cplearn.me/healthz
   curl -6fsS https://video.cplearn.me/healthz
   sudo systemctl show video-hub -p MemoryCurrent -p MemoryPeak
   ```

3. 首次部署随机生成两把独立密钥，保存在 root 专用的 `/etc/video-hub/hub.env`，重跑不覆盖。通过安全渠道将客户端密钥用于工作台登录，Worker 密钥仅用于 Colab。修改环境后 `sudo systemctl restart video-hub`。Cookie 会话重启即失效。
4. 新证书首次签发先启用 80 webroot 站点。已有证书直接复用。`deploy/sni.py` 仅在唯一的 `ds.cplearn.me` 映射前加入 `video.cplearn.me 127.0.0.1:10450;`，发现冲突时退出。站点仅在回环上终止 TLS 并消费 PROXY protocol。`nginx -t` 后才 reload。脚本最后通过本机 443 验证 SNI。需另外检查公网 IPv4/IPv6、Certbot 自动续签与证书更新后的 reload hook。原始文件备份在 `/var/backups/video-hub.*`，中途失败会尝试还原二进制、单元和 Nginx 文件，不回滚持久数据或证书。
5. Nginx 允许 512 MiB 请求体并关闭请求和响应缓冲，读取上限 600 s。Hub 本身限制成片 500 MiB、首帧 20 MiB。若仍使用外层 CDN，另核对其单次上传上限。排查用 `sudo journalctl -u video-hub -n 100 --no-pager`，不要粘贴密钥或完整敏感提示词。

### Hub 环境

| 名称 | 默认值 / 说明 |
|---|---|
| `LISTEN_ADDR` | `127.0.0.1:18090` |
| `DATA_DIR` | `/var/lib/video-hub`，仅服务用户读写 |
| `CLIENT_API_TOKEN` | 必填，工作台与客户端 |
| `WORKER_AUTH_TOKEN` | 必填，与客户端密钥不同 |
| `PUBLIC_BASE_URL` | 可留空，本部署设为 `https://video.cplearn.me` |
| `MAX_STORAGE_BYTES` | `10737418240`，10 GiB |
| `WORKER_OFFLINE_TIMEOUT_SEC` | `45`，需大于心跳周期并留出网络余量 |
| `MAX_JOB_RETRIES` | `3`，按总领取次数判断 |

## API

登录、客户端和 Worker 共享按 IP 统计的鉴权失败次数。60 秒滑动窗口内，从第 13 次失败起返回 `429` 和 `Retry-After: 60`。有效凭证仍可正常访问。最多记录 1,024 个来源，自动淘汰过期和最久未活动的条目。仅当直接连接来自回环地址时才接受 Nginx 重写的 `X-Real-IP`，其他连接使用 TCP 对端地址。

工作台每次提交都会重新上传本地首帧，批量任务共享该次上传。复用历史任务时使用服务器上的首帧 ID，若最后一个引用它的任务已删除，需重新选图。SSE 保持 15 秒心跳，客户端忽略内容相同的帧，并在 800 毫秒内合并刷新请求。

客户端传 `Authorization: Bearer <CLIENT_API_TOKEN>`，Worker 传独立的 `Authorization: Bearer <WORKER_AUTH_TOKEN>`。除媒体外请求与响应使用 JSON。Web 通过 Bearer 换取 12 小时 HttpOnly、SameSite=Strict Cookie，HTTPS 时带 Secure。Cookie 仅作用于 `/api/v1/`。SSE 和浏览器视频自动携带它。禁止把主密钥放入查询参数。所有客户端共享一个私有队列，持有客户端密钥即可执行自定义图，只授予可信使用者，避免安装不可信插件。

| 客户端路径 | 用法 |
|---|---|
| `GET /healthz` | 公开，仅状态、在线数、排队数 |
| `POST /api/v1/auth/session` · `DELETE /api/v1/auth/session` | 登录换 Cookie、注销会话 |
| `GET /api/v1/summary` | 节点数、各任务计数、估算 CU/h、存储字节及比例 |
| `GET /api/v1/models` · `GET /api/v1/workers` | 预设、热节点、硬件、缓存和心跳 |
| `POST /api/v1/uploads` | PNG/JPEG/WebP 原始字节或第一个 multipart 字段 `file`，返回 `upload_id` |
| `POST /api/v1/jobs` · `POST /api/v1/jobs/batch` | 单个任务返回对象，批量传 `count` 1–32，返回对象数组，工作台一次最多 4 条 |
| `GET /api/v1/jobs?status=running&page=1&page_size=20` | 返回 `items,total,page,page_size`。每页最多 100，省略 status 返回全部 |
| `GET /api/v1/jobs/{id}` · `DELETE /api/v1/jobs/{id}` | 查详情或删除。运行中需先取消 |
| `POST /api/v1/jobs/{id}/cancel` · `POST /api/v1/jobs/{id}/retry` | 排队或运行任务可取消，失败或取消后可重试 |
| `GET /api/v1/jobs/{id}/video` | 支持 Range，`?download=1` 附件下载，已回收返回 410 |
| `GET /api/v1/events` | SSE 默认 message 事件推送 `workers,running,summary`，变化时更新，最长约 15 秒刷新 |

单条请求使用 `model`、`prompt`，可附 `negative_prompt`、`width`、`height`（默认 832×480，128–2048，32 的倍数）、`duration`（1–15 秒，默认 5）、`fps`（8–30，H3 固定 24）、`turbo`、`seed`（0 至 2⁵³−1）、`upload_id`、`priority`（0–100，越大越优先）、`min_vram_gb`、`required_gpu_tier`（t4/l4/a100/h100/other）、`preferred_worker`（标签或 ID）。省略种子自动随机，多条批次每个任务重新随机。14B、5B、H3 的默认显存/内存门槛分别为 20/24、14/12、20/48 GiB，属于调度估计。任务状态为 `queued/running/completed/failed/cancelled`。参数错误返回 400，鉴权 401，资源不存在 404，状态或租约冲突 409，超限或格式错误 413/415，配额不足 507。

```bash
# 在本机终端私下设置 CLIENT_API_TOKEN
base=https://video.cplearn.me/api/v1
auth="Authorization: Bearer $CLIENT_API_TOKEN"
curl -fsS -H "$auth" "$base/summary"
curl -fsS -H "$auth" -H 'Content-Type: application/json' "$base/jobs/batch" \
  -d '{"model":"wan22-14b-t2v","prompt":"晨雾中的山谷，镜头平稳前移","count":4,"turbo":true}'
curl -fsS -H "$auth" -F 'file=@frame.jpg' "$base/uploads"
curl -N -H "$auth" "$base/events"
```

```python
import os, time
from pathlib import Path
import requests

root = "https://video.cplearn.me/api/v1"
session = requests.Session()
session.headers["Authorization"] = "Bearer " + os.environ["CLIENT_API_TOKEN"]
def call(method, path, **kwargs):
    r = session.request(method, root + path, timeout=90, **kwargs)
    r.raise_for_status()
    return r

u = call("POST", "/uploads", data=Path("frame.jpg").read_bytes()).json()
job = call("POST", "/jobs", json={
    "model": "wan22-14b-i2v", "prompt": "云层缓慢移动，固定机位",
    "upload_id": u["upload_id"], "duration": 5, "turbo": True
}).json()
path = "/jobs/" + job["job_id"]
while job["status"] in ("queued", "running"):
    time.sleep(5)
    job = call("GET", path).json()
    print(job["status"], job["progress"], job["stage"])
if job["status"] == "completed" and not job["artifact_evicted"]:
    with call("GET", path + "/video", stream=True) as video, open("result.mp4", "wb") as out:
        for part in video.iter_content(1 << 20):
            out.write(part)
else:
    print(job.get("error"), job["failover_history"])
```

自定义模式将 ComfyUI 导出的 **API Prompt 对象** 放在 `workflow` 字段中，设置 `model="custom-comfyui"`。工作台直接粘贴该对象。节点输入值为完整字符串 `"{{input_image}}"` 时替换为 ComfyUI 上传后的首帧文件名，`"{{seed}}"` 替换为整数种子。其余参数由图自身控制。Worker 优先取 `SaveVideo` 输出，图无该节点时允许插件输出 `videos/gifs/images` 中的 MP4。自定义工作流使用可信节点，并由操作者提供未收录的模型。

### Worker 协议

所有路径以 `/worker/v1` 开头，使用 Worker Bearer。ID 为 32 位小写 hex。

| 路径 | 请求与返回 |
|---|---|
| `POST /register` | `account_label,gpu_name,gpu_tier,vram_gb,ram_gb,disk_free_gb,installed_models,active_model,idle_seconds,idle_timeout_sec,estimated_cu_per_hour`，返回包含 `worker_id` 的节点 |
| `POST /heartbeat` | 注册信息及 `worker_id,current_job_id,lease_id`，返回 `ok,cancel_job_ids`。取消时移除等待中的 prompt 并向本机 `/interrupt` 提交对应 prompt ID |
| `POST /claim` | `{"worker_id":"…"}`，无可接任务返回 204，否则返回含 `lease_id` 的完整任务 |
| `GET /uploads/{id}` | 首帧原始字节与 MIME |
| `POST /jobs/{id}/progress` | `worker_id,lease_id,progress,stage`，进度范围 0–100 |
| `POST /jobs/{id}/complete` | 原始 MP4 流，头 `X-Worker-ID`、`X-Lease-ID`。返回 `stored,artifact_bytes,ok` |
| `POST /jobs/{id}/fail` | `worker_id,lease_id,retryable,error` |
| `POST /deregister` | `worker_id`，遗留任务走故障重排 |

## 开发与验收

```bash
python -m pip install -r worker/requirements.txt nbformat
python -m unittest discover -s worker/tests -v
python -c "import nbformat; nbformat.validate(nbformat.read('colab/colab_video_worker.ipynb', 4))"
node --check hub/internal/web/static/studio.js
bash -n deploy/deploy-tokyo.sh
# 浏览器回归另需 Chrome、Bash、curl 和 jq，可用 TEST_CHROME、TEST_BASH 指定路径
python -m pip install playwright
python tools/test_studio.py
cd hub
go vet ./...
go test -race -v ./...
GOOS=linux GOARCH=amd64 CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o dist/video-hub-linux-amd64 ./cmd/video-hub
```

竞态检测使用支持 cgo 的测试环境，发布二进制禁用 cgo。Python 测试运行本地模拟 HTTP Hub、ComfyUI 和模拟 WebSocket，覆盖图注入、错误、取消、成片定位、摘要校验、空闲释放和 SNI 变换。真实 GPU 验收建议先出一条 5B 短片，再逐个验证 14B 加速与标准分支、H3 音轨和编码器。两节点接力时断开运行节点，核对失败记录、相同种子和唯一成片。四节点压力测试记录冷启动时间、峰值内存、CU 费率与暂存盘变化。

项目代码采用 [MIT](LICENSE)。转换的 Comfy Org 模板保留[上游许可](worker/templates/LICENSE)。项目不包含模型文件、Google 凭证或服务器密钥。

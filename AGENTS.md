# AGENTS.md

> 小爱音箱与外部 AI 服务（小智 AI、OpenClaw）的桥接器。
> 接管音箱音频输入输出，实现与第三方 AI 的对话。

## 系统架构

详见 [README.md 系统架构](README.md#系统架构)（含 Mermaid 流程图和各模块工作流程）。


## 组件地图

> **逐组件源码级细节**（项目结构树 · 各组件 API/字段/事件面 · 服务层端点表 · 设备能力扩展面盘点）在
> `docs/architecture-components.md`——本文只留「不知道就会做错」的判据。**改任何组件前先读该文档对应节**（见 `../docs/adr/0002-bridge-agents-md-fork-divergence.md`）。

| 目录 | 职责（一句话） |
|---|---|
| `main.py` · `config.py` | 入口与用户配置（生产版双指令表在 `deploy/config.py`） |
| `core/app.py` · `core/xiaoai.py` | 主控制器生命周期 · 设备接入与事件桥接 |
| `core/xiaozhi.py` · `core/openclaw.py` | 小智 WS 协议客户端 · OpenClaw 网关客户端 |
| `core/external_conversation.py` + `*_conversation.py` | 外部后端对话循环主体与各后端薄封装 |
| `core/wakeup_session.py` · `core/ref.py` | 唤醒会话状态机 · 全局引用注册表（依赖注入） |
| `core/device/` · `core/tools/` · `core/commands/` | 类型化设备能力层 · Agent 工具层（四分级护栏）· 指令层双表执行器 |
| `core/music/` | 托管播放（队列 / 幂等回执 / 代次闸门 / TTS 互斥编排） |
| `core/services/audio/` | 采集与播放链（多声道 / 波束 / VAD / KWS / ASR / 回声抑制 / 旁路采集） |
| `core/services/` 其余 | 音箱硬件控制 · HTTP API · 鉴权 · 健康 · 注入控制 · 后台面板 · 托管 API · 记忆 · TTS 路由 |
| `core/utils/` | 日志 · 配置热重载 · 管线态 · 句读切分 · 用量台账 · 埋点 |
| `native/` | Rust PyO3 扩展（TCP :4399 音频服务器 + 回调中心 + TTS 处理） |

## 核心组件（判据）

> 源码级确认块（client 轮询 tmpfs 日志的证据链、`file.rs` 三行语义、排障对照表、三个坑、
> `kws.log` 死通道、4399 前置判据、两个已知缺陷）已逐字下沉到
> `docs/architecture-components.md`「ASR 事件的真实来源」节。**本节只留判据**：
> ASR 文本不经 IPC，是 client 10ms 轮询设备 `/tmp/mico_aivs_lab/instruction.log`；
> monitor 重启 = 丢那段时间的 ASR（已知取舍，不建议改）；排障先确认 4399 是 `ESTABLISHED`。

#### 接新设备能力的施工纪律

> 能力盘点全表（红外 / 音量直控 / 播放控制 / 离线指令 / 闹钟 / 播放完成回调 / 本地直放 + 验证状态）在 `docs/architecture-components.md`「设备能力扩展面」节。

**施工纪律**：
1. 接新方法前，先查逆向侧 `run/assumptions.md` 对应编号的 `INVALIDATED` 标记 —— **有 6 条结论标题仍是错的、正文已更正**（含「8821cs 是主 WiFi」）
2. `code:0` **不等于成功**（`player_play_url` 已实证），批量接入须加**状态回读确认**
3. 建议抽出一张「设备能力表」（方法名 + policy + 验证状态），避免 `speaker.py` 里硬编码膨胀


#### ⭐ 优先复用原厂 CLI：`mphelper`（别自己拼 ubus）

> 取证：逆向侧 `run/2026-10-19-lx06-mphelper-playback-cli.md`；落地参考 [`../docs/devices/lx06/mphelper-playback-cli.md`](../docs/devices/lx06/mphelper-playback-cli.md)

原厂提供了一个**完整的播控 CLI**（`/usr/bin/mphelper`，shell 脚本），
把播放/音量操作都封装好了，且包含 bridge 自己拼 ubus 时**缺失的三样东西**：

| `mphelper` 提供 | bridge 自己拼 ubus 的缺口 |
|---|---|
| **voip 通话闸门**（`voip_call`） | 通话中也可能被 bridge 播放打断 |
| **声纹注册闸门**（`voice_print_registing`） | 声纹注册中可能被打断 |
| **按键提示音 + `aivs_track_post` 埋点** | 行为与原厂不一致（云端看不到这些操作） |

常用命令全表见 `docs/architecture-components.md`「mphelper 常用命令全表」节。

**三条容易踩错的点**：
1. ⚠️ 取当前音量用 **`mediaplayer player_get_context`**（解析 `info.volume`），**不是** `get_media_volume`
2. ⚠️ **`mute_stat` 名不副实** —— 它返回 `player_get_play_status` 的 `info.status`（**播放状态**），不是静音状态
3. ⚠️ **LX06 的音量步进是 4**（`mphelper` 默认 4；仅 LX01/LX05A/LX05/L07A 是 8）；
   且原厂 `volume_up/down` **没做 0–100 clamp**，bridge 自己实现时要加
   ⚠️ **2026-10-20 修正**：「步进 4」**不严格** —— 实测档位 0/2/4/6 的 `get_media_volume` 全是 25，
   8/10 全是 40 ⇒ **存在平台段**，`v` 与 `v+4` 不一定差一档。
   ⚠️ 另：`player_set_volume` 的 `unit`/`type` 字段**不能切换量纲**（传 `unit:"percent"` 仍按档位映射）

⇒ **建议**：`speaker.py` 的播放/音量类操作**改调 `mphelper`**，
可免费获得上述闸门与一致性；同时修掉 §SpeakerManager 的 `set_mic` 语义反转。


## 运行模式

### 模式 1: 仅小爱（默认）
```bash
uv run main.py
```
- 不启动 KWS/VAD 初始化
- `core/services/audio/kws/keywords.py` 在此模式下应直接退出成功

### 模式 2: 小智 AI
```bash
XIAOZHI_ENABLE=1 uv run main.py
```
- 启动 VAD + KWS，唤醒后连接小智 AI
- KWS 初始化失败应视为启动失败

### 模式 3: OpenClaw
```bash
OPENCLAW_ENABLE=1 uv run main.py
```
- 小爱指令拦截 → 转发到 OpenClaw → TTS 播放结果

### 模式 4: 小智 + OpenClaw（混合）
```bash
XIAOZHI_ENABLE=1 OPENCLAW_ENABLE=1 uv run main.py
```
- config.py `before_wakeup` 按唤醒词路由到小智或 OpenClaw 连续对话
- OpenClaw 连续对话：VAD → ASR → OpenClaw → TTS 循环
- 退出关键词：config `openclaw.exit_keywords`

### 启用 API Server
```bash
API_SERVER_ENABLE=1 uv run main.py
```

## 开发规范

### 代码风格
- 中文注释和文档字符串
- 英文 commit message
- 类型提示: `dict[str, asyncio.Future]`

### 异步编程
- 所有 I/O 使用 `async/await`
- 线程安全使用 `asyncio.run_coroutine_threadsafe()`
- `MainApp.loop` 是业务协程主循环
- `XiaoAI.async_loop` 仅用于原生扩展回调桥接，不挂新业务状态机（既有豁免：录音看门狗循环、sidecar 采集泵——均属 I/O 泵而非业务状态机，新增类似挂载先在此注记）

### 日志规范
- 所有日志必须带模块标识：通过 `module=` 参数或 `[Module]` 前缀
- 使用 `core.utils.logger.logger`，禁止裸 `print`
- 调试输出用 `DEBUG` 级别，不污染 `INFO`
- 消息体不要重复模块名（模块名已在日志前缀中）
- 唯一允许的裸输出：启动 ASCII banner

API 清单以 `core/ref.py` 为准（`set_*/get_*` 八个注册点），不在本文件复述。

### 兼容约束
- `CLI` 环境变量不再作为功能开关，不要引入依赖 `CLI` 的运行时分支
- `XIAOZHI_ENABLE=0` 时必须允许跳过 KWS 初始化
- `scripts/start.sh` 在仅小爱模式下不应检查 `core/models/` 下的模型文件
- 工具回环三开关缺一即回退纯对话：`tool_calls_enabled` / `get_all_tools()` 非空 / api_style 为 `chat_completions`——排障时按此顺序查
- `reasoning_content` 守卫只能收紧不能放松：thinking+tools 场景漏回传 = 400（详见「Agent 工具层」）

## 构建与部署

- **镜像必须本地构建**：fork 深度演进后，`kws/__init__.py`、`api_server.py`、`openai.py`、`tools/` 等代码改动**烤进镜像**，bind-mount（config.py/models）覆盖不到——拉上游镜像 = 丢功能。构建与验收流程见 [deploy/REBUILD.md](deploy/REBUILD.md)
- **家庭部署手册**（NAS 部署 / LX06 接入 / 验收 / 安全）：[deploy/README.md](deploy/README.md)
- **HA 配置片段权威**：工作区 `deploy/ha/`（按代际编号）——本仓库内不含 HA 配置
- `config.py` 有两份：根目录 = 开发基线；`deploy/config.py` = 生产版（scp 到群晖，热重载生效）——改错文件是已踩过的坑（首次部署只推镜像漏推 config.py → 唤醒失败）

## 测试

```bash
# 无音箱流式冒烟测试
python3 tests/test_tts_stream.py

# 比较长文本 mp3/pcm 流式时延
python3 tests/test_tts_latency.py --formats mp3,pcm --rounds 3 --repeat 8

# OpenClaw 连通性测试
python3 tests/test_openclaw_live_connectivity.py

# 后台面板冒烟测试（无需音箱/模型/Rust 扩展；用法见脚本头注释）
python3 tests/test_admin_panel.py
```

## 音箱设备控制命令

小爱音箱（LX06 等）基于 OpenWrt + busybox，设备端命令和行为如下：

### 音频播放通道

音箱上有多条独立的音频播放通道，中断时需要分别处理：

四条独立播放通道（PCM 直通 / 阻塞 TTS / 非阻塞 TTS / 媒体播放器）及其触发与中断方式，
见 `docs/architecture-components.md`「音频播放四通道与中断方式表」节。**中断时必须分通道处理。**

### tts_play.sh 工作流程

> **默认阻塞播报已不走此脚本**（ticket 03）：优先 `text_to_speech {save:1,play:0}` 落盘 →
> `player_play_url file://<path>` → 回读 `player_get_context.info.status` 到空闲 →
> `rm -f /tmp/tts/<path>` 清理。`tts_play.sh` 仅在合成失败时兜底；
> 兜底路径的成败判据已登记进能力表（P0 ticket 01）：rc∈{0,1}（成功时 rc 也可能是 1）+ stderr 出现 `Failed to parse` 判失败，业务层只读结构化 `ok`。

设备侧 `tts_play.sh` 的内部四步与三条注意事项见 `docs/architecture-components.md`「tts_play.sh 设备侧内部流程」节。

### 录音通道

| 操作 | 命令 | 说明 |
|------|------|------|
| 停止录音 | `XiaoAI.stop_recording()`（包装 native） | 杀掉设备端 `arecord`；同时标记看门狗 expected=false |
| 恢复录音 | `XiaoAI.start_recording()`（包装 native） | 重启 `arecord`；标记 expected=true，音频恢复流入 `GlobalStream` |

**注意**：会话层通过 `XiaoAI` 包装调用，不要直接调 `open_xiaoai_server`，否则看门狗的 expected 标志不会更新。
client 的录音读循环 **500ms 无数据即退出且不通知服务端**；`core/xiaoai.py` 看门狗 1s 无帧执行
「先停后启」，失败按指数退避重试，状态见 `XiaoAI.audio_health()`。

OpenClaw 对话中 TTS 播放时会 `stop_recording` 防止回声。如果在此期间触发中断（"小爱同学"），必须在中断处理中调用 `start_recording` 恢复录音，否则 KWS 将因无音频数据而永久失效。

### on_interrupt 中断处理要点

`on_interrupt()` 触发时（用户喊"小爱同学"），需要完成以下步骤：
1. Cancel OpenClaw asyncio task
2. 让 OpenClaw controller 自己停止当前 TTS（使用自己持有的 `playback_token`）
3. `SpeakerManager.stop_device_audio()` — 停止阻塞 TTS / 非阻塞 TTS / PCM，并重置 PCM 通道
4. `start_recording` — 恢复录音（KWS 依赖此通道）
5. `XiaoAI.stop_conversation()` — 停止连续对话

### KWS 播放闸门（TTS 自触发回环防护）

**问题**（2026-09-17 事故，见工作区 `docs/plan/incident-kws-self-trigger-loop.md`）：
TTS 播报期间 KWS 从未被暂停 → 播报文案命中自身词表 → 音箱听见自己 → 自触发回环。

**实现**：`core/services/audio/kws/__init__.py`

闸门 API 表（`gate_on` / `gate_off` / `paused` / `gate_status`）与落点收敛记录见
`docs/architecture-components.md`「KWS 播放闸门 API 表与落点收敛记录」节。

**硬约束**：
- 必须 `try/finally`（异常也要 `gate_off`），否则 KWS 永久失效
- 闸门归零与 `resume()` 恢复时都必须 `SherpaOnnx.reset()`，丢弃播报回声帧
  （AGENTS.md「VAD 状态泄漏陷阱」同一教训）
- 兜底 timer 防调用方遗忘/异常导致 KWS 永久失效
- **播报文案不得包含任何 KWS 词表词**（见下）

### TTS 文案安全约束（自触发防护第二道）

**播报文案绝不可包含 KWS 词表（`config.py` 的 `wakeup.keywords` / `DIRECT_COMMANDS` 键）中的任意子串。**
历史教训：`"正在开启高保真模式"` 命中 `高保真模式`+`开启高保真`；`"高保真模式已开启"` 命中 `高保真模式`。
现文案已改为 `"正在准备客厅音响"`（bridge）/ `"客厅音响已就绪"`（HA `nuc_tts`）。

新增/修改任何 TTS 文案后，必须跑一次词表交叉检查（`tests/test_kws_gate.py` 之外的手工清单见
工作区 `docs/plan/incident-kws-self-trigger-loop.md` §5 建议 2）。
> ✅ **P0 ticket 02（2026-10-25）**：该检查已自动化——`speaker.announce` 对每次播报文案现取
> `wakeup.keywords` + config 模块指令键两组词源做子串交叉，命中默认拒绝（`AnnounceRejected`）；
> 手工清单降级为兜底（覆盖不经 announce 的路径）。

### 不可用的中断方式

以下方式在实践中验证**不可靠或有副作用**：
- `abort_xiaoai()`（重启 `mico_aivs_lab`）— 会导致小爱整体不可用，恢复需 1-2 秒
- `pkill miplayer` — busybox `pkill` 无法匹配 `miplayer` 进程名
- `ubus call mediaplayer player_play_operation '{"action":"pause"}'` — 对 `mibrain text_to_speech` 触发的播放无效

### 相关讨论

- [open-xiaoai#36](https://github.com/idootop/open-xiaoai/issues/36) — 小爱 TTS 打断方案讨论

## 参考资源

- 项目主页: https://github.com/coderzc/open-xiaoai-bridge
- 刷机教程: https://github.com/idootop/open-xiaoai/blob/main/docs/flash.md
- Client 端补丁: [docs/client-rust.md](docs/client-rust.md)（协议契约、idootop/coderzc 版本谱系、部署与更新判据、已知缺陷——排障/升级 client 前先读）

## Agent skills

### Issue tracker

Issues are local markdown files under `.scratch/<feature>/`. See `docs/agents/issue-tracker.md`.

### Domain docs

Single-context: `GLOSSARY.md` at repo root + `docs/adr/`. See `docs/agents/domain.md`.

## 测试运行口径（2026-10-25 成文）

裸 `python3 -m unittest` 会因缺依赖报 ImportError（aiohttp/websockets 等）。完整口径（WSL 侧）：

```bash
cd <bridge根目录>
uv venv .venv-test && uv pip install --python .venv-test/bin/python aiohttp websockets requests cryptography numpy
PYTHONPATH=. .venv-test/bin/python -m unittest discover -s tests -t tests -p "test_*.py"
```

当前基线**以本机实测为准**（跑上面的命令）；历史累计与未逐项归因段已下沉到
`docs/architecture-components.md`「测试基线历史累计」节，不在本文件维护。

## 部署唯一权威（铁律，2026-11-21）

- **代码库是唯一权威**：NAS 的 `docker-compose.yml` / `config.py` / 部署脚本形态一律以仓库为准；NAS 出现仓库没有的配置行 = 漂移，先回写仓库再部署。
- **部署脚本以仓库为唯一权威**：统一入口 `deploy/upgrade-image.sh`（preflight → 推镜像 → 同步 compose+config.py → recreate）。**禁止**手工 scp 覆盖 compose；**禁止**从仓库同步 `.env`（只校验键名，值仅存 NAS）。
- 必填 `.env` 键（缺键 = 功能静默失败）：`OPEN_XIAOAI_TOKEN`、`ADMIN_TOKEN`、`BRIDGE_TOKEN`、`SONGLOFT_PASSWORD`、`BRIDGE_API_TOKEN` 或 `BRIDGE_API_TOKENS` 至少其一。
- 事故记录：2026-11-21 compose 覆盖抹掉 `BRIDGE_TOKEN` → `musicctl`/`speak` 前置失败、`host_cmd` 报 `NEED_M5`（「设备未就绪」）。详见 `deploy/REBUILD.md` §2。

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

#### ⭐ ASR 事件的真实来源（源码级确认，2026-10-19）

> 取证：`dev: reverse/lx06-firmware-reverse/run/client-monitor-reverse.md`
> 上游源码：`coderzc/open-xiaoai` `packages/client-rust/src/services/monitor/file.rs`

**`xiaoai_asr` 的 ASR 文本不经任何 IPC，是 client 轮询设备 tmpfs 上的日志文件**：

```
client（设备侧，Rust + tokio）
  └─ loop { read_line; if EOF { sleep(10ms) } }     ← 10ms 轮询，无 inotify
       ├─ /tmp/mico_aivs_lab/instruction.log         ← ASR 结果（原文透传，不做 JSON 解析）
       └─ /tmp/open-xiaoai/kws.log                   ← 唤醒词
  └─ arecord 子进程 → PCM 16k                        ← 音频（不是 ALSA API）
```

**`file.rs` 的关键三行语义**：

```rust
let mut position = metadata.len();   // ★ 启动时跳到末尾 ⇒ 不重放历史
if current_size < position { position = 0; }      // 检测截断/重建
sleep(Duration::from_millis(10)).await;           // 轮询间隔
```

**排障对照表**：

| 症状 | 先查什么 | 不要查 |
|---|---|---|
| ASR 偶发丢结果 | ① **monitor 是否重启过**（每次 WS 重连 `start()` 都会 abort 旧 task，新 task 从文件末尾起 ⇒ 重启窗口内的 ASR 永久丢失）；② 设备上 `instruction.log` 是否被截断 | ❌ 网络 RTT / token / 后端 / 模型参数 |
| 唤醒词丢事件 | `/tmp/open-xiaoai/kws.log` 同上 | ❌ KWS 模型参数 |
| 解析失败 | ✅ 已排除：client **不做 JSON 解析**（`NewLine(String)` 原文透传），bridge 侧用 `.get()` 容错 | ❌ 别再怀疑格式 |

**三个坑**：

0. **LX06 硬件是 6 麦，不是 8 麦**（真机逐通道实测：ch0~ch5 有信号；ch6/ch7 非麦克风——
   **空闲态恒零，播放时是回声参考对**，两者完全相同；`hw:0,3` 的 8ch 只是音频格式）。
   6 路底噪接近（−59~−55 dBFS）⇒ 环形阵列等权、
   无明显主通道 ⇒ 不要指望「取单通道最优」能提升识别率。
   详见 [`docs/plan/asr-input-reliability.md`](docs/plan/asr-input-reliability.md) §1.1；待办见 [`docs/plan/README.md`](docs/plan/README.md) B-03


1. **`arecord` 抢 ALSA 设备**：client 用 `arecord --quiet -t raw -D -f -r -c …` 抓麦克风，
   与 bridge 的 `arecord -D noop` 采集**不能同时在 client 级并发** ——
   这是 `hw:0,3` → `noop` patch 的另一面（`dsnoop` 让 1ch 与 6ch 可同时**打开**，
   但两次独立 `arecord` 进程仍可能互抢）。
1.5 🔴 **自己调 `arecord` 必须加 `-t raw`**：实测不加时 `-d 1` 产出 **32,044 字节**
   （预期 32,000）⇒ 多出 **44 字节 WAVE 头**，会把 ASR 的 PCM 流整体打歪。
   这是「低成本高杀伤」的坑（client 源码里有 `-t raw`，所以它没问题）。
2. **延迟下限 = 10 ms 轮询**（不是网络）。调 `xiaoai_asr` 响应延迟先看这个。

3. 🔴 **`InjectRelay` 的 WS 文本订阅曾整窗收不到**（bridge 侧第二根因，与上表
   「monitor 重启」并列）：`publish_text()` 只做实时广播，而 `text_queues` 的订阅者是
   **WS 连接时才创建** ⇒ 订阅晚于 ASR 结果产生时，那段文本永久丢失。
   判据：bridge 日志 `[InjectRelay] texts=N`（N>0）但 WS 客户端什么都没收到。
   ✅ **已修（2026-10-21）**：改为 `seq` + `?since=N` 断点续取 + 有界回放（`MAX_TEXT_LOG=200`），
   且**先回放后订阅实时队列**（结构性消除顺序陷阱）。
   ⚠️ **同一轮实测**：一句话会产生**多条** `RecognizeResult`（累积快照），`is_final` 只在最后一条
   ⇒ 帧里必须带 `is_final`，客户端要区分「预览/提交」并**覆盖**而非追加。
   ⚠️ **不要**用「窗口期 buffer + `open_session` 清空」的方案：清空时机与新窗口绑定，
   会误杀「窗口结束后才连 WS」这个正常场景（详见
   [`docs/plan/inject-relay-text-buffer-replay.md`](docs/plan/inject-relay-text-buffer-replay.md) §5）。

**🚫 死通道：`kws.log`（别被 `kws.rs` 误导）**

`/tmp/open-xiaoai/` 目录**根本不存在**（实测）⇒ client 的 `kws_monitor` 永远卡在
`while !exists { sleep(10ms) }` 空转，不产生事件、无副作用。

- 唯一写入方是 `examples/kws` 那套**独立方案**的 `monitor` 二进制，**当前未安装**；
- bridge 的唤醒走**自己的 sherpa-onnx**（`core/services/audio/kws/sherpa.py`，消费 WS 的 PCM）；
- `core/xiaoai.py` 只分支 `instruction` 与 `playing`，**从不处理 `kws` 事件**。

⇒ 两条技术路线二选一，当前选 bridge 侧。**读 `kws.rs` 会以为「唤醒从这来」，实际没走过。**
⚠ 若将来启用，先修 `kws.rs` 的 `data[0].parse().unwrap()` + `data[1]` 直接索引
（一行坏数据即 panic，tokio task 不会自动重启）。

**🔴 排障前置判据：先确认 4399 是 `ESTABLISHED`**

实测 `SYN_SENT`（持续重连）时：client 活着，但连不上 NAS 的 bridge
⇒ 没有音频 ⇒ 没有 ASR ⇒ `instruction.log` 不再增长（实测 1 小时无新写入）。
**没有这条连接，一切下游现象都无意义**，否则会把网络故障误判成 ASR 缺陷。

**⚠ 已知缺陷（不改，但要知道）**：`position = metadata.len()` 让 client 启动时跳过历史
⇒ **monitor 重启 = 丢那段时间的 ASR**。改成 `position = 0` 会重放全部历史（可能重复执行指令），
**当前取舍更安全，不建议改**。排障时把它当成「已知丢事件窗口」，别误判为后端故障。

**🔴 另一个已知缺陷：`Speaker.play(blocking=True)` 的 TTS 文本未做 JSON 转义**

`core/services/speaker.py:75` 只做了 shell 单引号转义，而 `tts_play.sh` 内部把 `$1`
**直接插进 `{"text":"$1"}`**（无 JSON 转义）⇒ 文本含 `"` / `\` / 换行时 **JSON 破裂**：
ubus 解析失败（`exit 1`）或文本被静默截断。

- `blocking=False` 分支**安全**（走 `json_encode` = `json.dumps`）；
- 因播报文案多为中文短句，**该缺陷一直未暴露**——属潜伏；
- 完整取证与修法（**注意：必须先 JSON 转义、后 shell 转义，顺序反了会被破坏**）见
  [`../docs/devices/lx06/tts-text-escaping-defect.md`](../docs/devices/lx06/tts-text-escaping-defect.md)；待办见 [`docs/plan/README.md`](docs/plan/README.md) B-04。

> 方法论：Rust 二进制去符号后反编译（2104 个匿名 `poll` 状态机）性价比很低。
> **先 `git clone` 找上游源码**是正确顺序——本轮 5 个文件就拿到了比逆向更确定的答案。


#### 接新设备能力的施工纪律

> 能力盘点全表（红外 / 音量直控 / 播放控制 / 离线指令 / 闹钟 / 播放完成回调 / 本地直放 + 验证状态）在 `docs/architecture-components.md`「设备能力扩展面」节。

**施工纪律**：
1. 接新方法前，先查逆向侧 `run/assumptions.md` 对应编号的 `INVALIDATED` 标记 —— **有 6 条结论标题仍是错的、正文已更正**（含「8821cs 是主 WiFi」）
2. `code:0` **不等于成功**（`player_play_url` 已实证），批量接入须加**状态回读确认**
3. 建议抽出一张「设备能力表」（方法名 + policy + 验证状态），避免 `speaker.py` 里硬编码膨胀


#### ⭐ 优先复用原厂 CLI：`mphelper`（别自己拼 ubus）

> 取证：逆向侧 `run/mphelper-playback-cli.md`；落地参考 [`../docs/devices/lx06/mphelper-playback-cli.md`](../docs/devices/lx06/mphelper-playback-cli.md)

原厂提供了一个**完整的播控 CLI**（`/usr/bin/mphelper`，shell 脚本），
把播放/音量操作都封装好了，且包含 bridge 自己拼 ubus 时**缺失的三样东西**：

| `mphelper` 提供 | bridge 自己拼 ubus 的缺口 |
|---|---|
| **voip 通话闸门**（`voip_call`） | 通话中也可能被 bridge 播放打断 |
| **声纹注册闸门**（`voice_print_registing`） | 声纹注册中可能被打断 |
| **按键提示音 + `aivs_track_post` 埋点** | 行为与原厂不一致（云端看不到这些操作） |

**常用命令**：`play` / `pause` / `toggle` / `toggle_quiet` / `next` / `prev` /
**`iot_next` / `iot_prev`**（无提示音无埋点，IoT 场景更干净）/ `mute_stat` /
`volume_get` / `volume_set N [beep]` / `continuous_volume_set` / `volume_up` / `volume_down` / `tone <url>`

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

### 全局引用 (ref.py)
- `set_app/get_app`, `set_xiaozhi/get_xiaozhi`, `set_xiaoai/get_xiaoai`
- `set_vad/get_vad`, `set_kws/get_kws`, `set_speaker/get_speaker`
- `set_audio_codec/get_audio_codec`, `set_speech_frames/get_speech_frames`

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

| 通道 | 进程/服务 | 触发方式 | 中断方式 |
|------|-----------|---------|---------|
| PCM 直通 | `aplay` | `open_xiaoai_server.start_playing()` → WebSocket stream | `open_xiaoai_server.stop_playing()` |
| 阻塞 TTS | `tts_play.sh` → `miplayer -f <file>` | `speaker.play(blocking=True)` | `killall tts_play.sh miplayer` |
| 非阻塞 TTS | `mibrain_service` (内部播放) | `speaker.play(blocking=False)` → `ubus call mibrain text_to_speech` | `mphelper pause`（不一定可靠） |
| 媒体播放器 | `mediaplayer` (系统守护进程) | `ubus call mediaplayer player_play_url` | `mphelper pause` / `ubus call mediaplayer player_play_operation '{"action":"pause"}'` |

### tts_play.sh 工作流程

> **默认阻塞播报已不走此脚本**（ticket 03）：优先 `text_to_speech {save:1,play:0}` 落盘 →
> `player_play_url file://<path>` → 回读 `player_get_context.info.status` 到空闲 →
> `rm -f /tmp/tts/<path>` 清理。`tts_play.sh` 仅在合成失败时兜底；
> 兜底路径的成败判据已登记进能力表（P0 ticket 01）：rc∈{0,1}（成功时 rc 也可能是 1）+ stderr 出现 `Failed to parse` 判失败，业务层只读结构化 `ok`。

`/usr/sbin/tts_play.sh` 是设备上的阻塞 TTS 脚本，内部流程：
1. `mphelper pause` — 暂停当前播放
2. `ubus call mibrain text_to_speech '{"text":"...","save":1}'` — 生成音频文件到 `/tmp/tts/`
3. `miplayer -f <path>` — 播放音频文件（子进程）
4. `rm <path>` — 清理临时文件

**关键注意事项**：
- 杀掉 `tts_play.sh` **不会**自动杀掉子进程 `miplayer`，必须同时 `killall miplayer`
- `miplayer` 是一次性播放器（非守护进程），杀掉后不影响后续 TTS 调用
- busybox 的 `pkill` 无法匹配到 `miplayer`，必须用 `killall`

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

| 方法 | 作用 |
|---|---|
| `gate_on(reason, max_seconds)` | 开闸门（引用计数 +1），返回 token；挂兜底 timer |
| `gate_off(token)` | 关闸门（-1）；归零时 reset Sherpa 流 |
| `paused`（派生属性） | `_conv_paused or 闸门计数>0` —— 会话暂停与播放闸门**正交** |
| `gate_status()` | `(计数, 原因列表)`，供可观测性 |

**落点**（P0 ticket 02/03 起全部收敛到 `speaker.announce`）：
1. `speaker.announce(...)`（`core/services/speaker.py`）—— **唯一权威位置**：双闸门 + 词表安全检查 +
   完成等待 + finally 归还；`/api/play/text`（票 02）、`/api/play/url`、`/api/play/file`、
   `deploy/config.py` 的 `_run_steps`（均票 03）已全部切换
2. ~~各入口的 mic_gate/`gate_on` 手工编排~~ 已删除——闸门知识只活在 announce 与 KWS 类内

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

当前基线：**1110 tests OK (skipped=3)**（2026-11-02，含本轮 `test_kws_sherpa_config.py` +5：主路 score/threshold/max_active_paths 全来自配置）。口径：b6ae705 上为 810 项（含 5 个夹具滞后失败，B-01 补齐两处对话 fake 的 `note_raw_turn_text` 后全绿），B-02 新增 18 项设备命令 quoting / loop 闸门 = 828，B-03 新增 18 项完成代次/质量门用例 = 846，B-04 新增 11 项托管 store/executor = 857，B-05 新增 19 项命令/事件/SSE = 876，B-06 新增 27 项 EOF/后端矩阵/运行期/迁移 = 903，B-05 收尾（预算/observed/CORS）新增 6 项 = 909，B-07 focus/四 provider 新增 18 项 = 927，接线新增 7 项 = 934，真机修复（`unknown` 不接管、媒体命令单轮、去抖 5s）后 = 951，B-09 GENA 新增 15 项 = 966，B-08 设备执行接线新增 10 项 = 976（同批含解析器用例 = 980），duration 补写/快照字段 = 981，推进失败跳过（#12）= 985，并发推进守卫（#13）= 986，裸媒体命令 +19 = 1008，stop-unknown +2 = 1010，livez/readyz/traceparent +5 = 1015，native 僵尸 watchdog +1 = 1016，stop 设备确认 +1 = 1017，focus 健康面 +1 = 1018，阻塞播报起播序号（§15 #9）+2 = 1020，命令路径首次起播失败可见停止 +2 = 1022，长播报质量门（§15 #10，§7.1.6）+4 = 1026，纯动作提示音（§1.5）+3 = 1029，对话内裸媒体命令提示音（stop/pause）+5 = 1034，六麦波束 fixed/DOA/契约 +9 = 1043（2026-10-31，`test_audio_beamform.py`），影子 KWS 文件发现/日志 +6 = 1049（2026-10-31，`test_kws_shadow.py`）；acfd529 时实测 1056（较上记 +7，未逐项归因）；影子命中留证 PCM / context 修正 / ch0 计数（`test_kws_shadow.py` 重构）+13 = 1069（2026-11-01）；停止聆听确认闸门（`test_commands.py`）+3 = 1072（`1d6d9e4`）；keywords.py 模型适配 +4 = 1076（2026-11-02，`1e53ecf`/`9a04981`，含显示名用例）；B-36 批次（pcm 后端 / 命令 payload 透传 / seek 走设备执行器 / 录音接收）累计 +29 = **1105**（未逐项归因）；KWS 主路参数配置化 `test_kws_sherpa_config.py` +5 = **1110 OK (skipped=3)**（2026-11-02）。⚠ 该累计数已被后续批次抬高且未逐项归因——**2026-11-04 本机实测 1266 OK (skipped=3)**（同树未含本票时 1252）：lx06-beamform-8ch 票 01 = `test_audio_beamform.py` 15→24（+9：8ch 参与通道、参考声道排除、坐标告警与反例、子集收窄与 ≥2 路边界）+ 新文件 `tests/test_xiaoai_audio_wiring.py` +5（标定注入、构建回落、健康字段）。历史：706（2026-10-27，B-31/B-32 批后）。每次 main 合入后应复跑此基线；现场树若含他票未提交的测试工作，计数会高于基线，按文件归属折算。B-37 外部文本入口批（`test_external_text{,_turn,_api}.py`）+71 = **1337 OK (skipped=3)**（2026-11-16，施工前 HEAD `5d0f443`）。onnxruntime/sherpa-onnx 等重依赖仅功能运行需要，测试不需要（`test_pipeline.py` 自带 sherpa_onnx stub）。

## 部署唯一权威（铁律，2026-11-21）

- **代码库是唯一权威**：NAS 的 `docker-compose.yml` / `config.py` / 部署脚本形态一律以仓库为准；NAS 出现仓库没有的配置行 = 漂移，先回写仓库再部署。
- **部署脚本以仓库为唯一权威**：统一入口 `deploy/upgrade-image.sh`（preflight → 推镜像 → 同步 compose+config.py → recreate）。**禁止**手工 scp 覆盖 compose；**禁止**从仓库同步 `.env`（只校验键名，值仅存 NAS）。
- 必填 `.env` 键（缺键 = 功能静默失败）：`OPEN_XIAOAI_TOKEN`、`ADMIN_TOKEN`、`BRIDGE_TOKEN`、`SONGLOFT_PASSWORD`、`BRIDGE_API_TOKEN` 或 `BRIDGE_API_TOKENS` 至少其一。
- 事故记录：2026-11-21 compose 覆盖抹掉 `BRIDGE_TOKEN` → `musicctl`/`speak` 前置失败、`host_cmd` 报 `NEED_M5`（「设备未就绪」）。详见 `deploy/REBUILD.md` §2。

# auto-heros3

> **让 LLM agent 像玩家一样亲自玩《魔法门之英雄无敌 III》——基于 VCMI，公平、可复核、可回放。**
> **An LLM agent plays Heroes of Might and Magic III on the VCMI engine — fair, verifiable, recordable.**

[简体中文](#简体中文) · [English](#english)

---

## 简体中文

`auto-heros3` 让大语言模型通过 MCP 扮演《英雄无敌 III》中的一名玩家。在冒险地图上，模型可以指挥英雄探路、收集资源、经营城镇和招募部队。进入战斗后，它可以指挥兵团移动和攻击，让英雄施放法术。模型根据玩家可见的信息作决定，VCMI 引擎按游戏规则执行指令。[VCMI 引擎](https://vcmi.eu/)

你可以让模型从一张冒险地图开始玩，也可以用种子生成双方军队和战场，直接开打一场战斗。想看看模型是怎么打的，可以录下游戏画面和声音，再对照操作日志回看关键回合。

### 已实现能力

| 类别 | 能力 | 主要入口 |
|---|---|---|
| 感知 | 资源/日期/英雄/军队/城镇/可见地图对象 | `game_observe` `game_brief` |
| 感知 | 英雄详情（四维/技能/法术书/装备/魔法值/运气士气/特长） | `game_brief` `game_observe` |
| 感知 | 战斗单位/格子/回合顺序/合法动作/可用法术 | `game_observe` `battle_actions` |
| 感知 | 路径预览（引擎寻路，含传送/上船标记） | `path_preview` |
| 经营 | 建造、招兵、兵种升级、拆/合/换兵、市场交易 | `game_act` `town_info` `army_info` |
| 英雄 | 招第二英雄（酒馆）、移动、就近移动、居中镜头、打开英雄装备界面 | `game_act` `move_near` |
| 魔法 | 打开魔法行会、购买魔法书、施放冒险或战斗法术。传送与牺牲的两阶段选目标仍待支持 | `game_act` `battle_actions` |
| 战斗 | 选择合法目标，分步下令或按指定目标连续执行 1–10 轮；读取胜负和双方损失 | `battle_actions` `battle_round` |
| 单场竞技场 | 按种子生成双方军队和战场，直接进入一场真实 VCMI 战斗 | `tools/battle_sim.py` `session_start(battle_only=…)` |
| 探索 | 沿战争迷雾的边缘探索，逐步揭开地图 | `explore_toward` `path_preview` |
| 对话 | 阻塞对话框转 `query` / `answer`，不弹阻塞 UI | `game_events` `game_act` |
| 界面 | 城镇/酒馆/英雄装备界面（真实窗口）/ 控件树 / 模拟点击 / 关窗（观众可见） | `game_act` `ui_tree` |
| 存档与回看 | 保存和读取进度，录制游戏画面与声音，通过事件和操作日志复盘 | `save_game` `load_game` `recording_*` |
| 记忆 | 玩家/对局/长期记忆（带 revision 的 CAS 写入） | `memory_read` `memory_write` |

> 用 `path_preview` 查看路线。如果前方还被迷雾遮住，就用 `explore_toward` 让英雄先去探路。

### 安装

> 目前**仅支持 Windows 10/11 x64**：屏幕外窗口抓帧、进程静音、单写者租约都依赖 Win32 API。Linux / macOS 未验证。
> 本仓库**不包含 VCMI 二进制**，也**不包含任何原版游戏数据**；OBS/libobs 运行库与私有录制产物
> （`platform/obs-recorder/build-media/`、`platform/obs-recorder/bin/`、`platform/sdl-capture-patch/stage/`）
> 同样不入库，需按对应 README 本地构建/部署。

#### 0. 环境要求

| 组件 | 要求 |
|---|---|
| 操作系统 | Windows 10/11 x64 |
| 原版游戏数据 | 正版《英雄无敌 III 完整版》或《死亡阴影》的游戏数据 |
| Git | 较新版本 |
| PowerShell | Windows PowerShell 5.1（启动客户端用）+ PowerShell 7（构建脚本用） |
| Python | 3.14.x（`pyproject.toml` 要求 >=3.14,<3.15；实测 3.14.2） |
| uv | 创建 `.venv` 并按 `uv.lock` 冻结安装依赖 |
| MSVC | Visual Studio 2022 或更新版本的 Build Tools，含"使用 C++ 的桌面开发"与 Windows SDK |
| CMake | 较新版本 |
| Ninja | 较新版本 |
| Conan | 2.x（装在独立 venv） |
| ffmpeg | 可选：仅 legacy 录制后端与部分诊断需要；默认 native 录制不需要 |
| MCP 客户端 | 任意支持 stdio 的 MCP host |

> VCMI 官方预编译依赖包由 v142 编译；本项目实测以 MSVC 14.51（v143 及以上）链接通过，ABI 兼容。

#### 1. 获取代码

```powershell
git clone https://github.com/Passerby-Hans/auto-heros3.git
cd auto-heros3
```

#### 2. 创建 Python 环境

使用 CPython 3.14.x（本轮实测 3.14.2）和仓库的 `uv.lock` 安装。OCR 使用 `rapidocr==3.10.0`。

```powershell
uv venv --python 3.14 .venv
uv sync --frozen
```

- 不要用手工 `pip install` 的旧六包清单覆盖冻结环境；需要变更依赖时修改 `pyproject.toml` 后重新 `uv lock`。
- 核对：`uv sync --frozen --dry-run` 应报告无需变更；`uv lock --check` 应通过。
- `pycaw` 用于进程级静音；缺失时只会跳过静音。默认游戏录音走 **SDL a3capture → 共享内存 → native**；`process-audio-capture`（WASAPI process loopback）仅保留为历史/诊断路径。

> 可选（逆向/手册/OCR 研究工具）已纳入 lock；如只需最小 MCP 服务器，仍建议保留同一冻结环境以保证可复现。

#### 3. 构建带桥接补丁的 VCMI 客户端

需要从 VCMI 1.7.5 源码构建一个打了 `AgentBridge` 补丁的客户端。补丁的唯一来源是
[`platform/vcmi-patch/`](platform/vcmi-patch/)，由构建脚本自动应用（幂等）。

**3.1 拉取 VCMI 1.7.5 源码**

```powershell
git clone --depth 1 --branch 1.7.5 https://github.com/vcmi/vcmi vendor\vcmi-src
git -C vendor\vcmi-src submodule update --init --recursive --depth 1
```

**3.2 安装 Conan，并恢复官方预编译依赖**

```powershell
py -3.12 -m venv vendor\conan-venv
vendor\conan-venv\Scripts\python.exe -m pip install conan
vendor\conan-venv\Scripts\conan.exe profile detect

# 官方预编译依赖，约 108 MB；来源：https://github.com/vcmi/vcmi-dependencies/releases/tag/2026-07-07
New-Item -ItemType Directory -Force vendor\downloads | Out-Null
curl.exe -L -o vendor\downloads\dependencies-windows-x64.txz `
  https://github.com/vcmi/vcmi-dependencies/releases/download/2026-07-07/dependencies-windows-x64.txz
vendor\conan-venv\Scripts\conan.exe cache restore vendor\downloads\dependencies-windows-x64.txz
```

> 没有 `py` 启动器时，把 `py -3.12` 换成你本机的 Python（3.12 或更高）。

**3.3 解析依赖（在 VCMI 源码目录内执行）**

```powershell
Push-Location vendor\vcmi-src
..\conan-venv\Scripts\conan.exe install . --output-folder=conan-msvc --build=never `
  --profile=dependencies\conan_profiles\msvc-x64 `
  -s '&:build_type=RelWithDebInfo' `
  -c 'tools.env.virtualenv:powershell=powershell.exe'
Pop-Location
```

> 输出目录必须叫 `conan-msvc`：应用补丁的脚本按这个路径查找 `conan_toolchain.cmake` 和 `conanrun.ps1`。

**3.4 按本机路径修改构建脚本**

编辑 [`tools/vcmi_build.ps1`](tools/vcmi_build.ps1) 顶部与配置段的路径，指向你的工具链：

```powershell
$vs    = 'C:\Program Files (x86)\Microsoft Visual Studio\18\BuildTools'  # 你的 VS / Build Tools 目录
$ninja = 'C:\msys64\mingw64\bin\ninja.exe'                               # 你的 ninja.exe
# 脚本后面调用的 cmake.exe 路径（默认 C:\msys64\mingw64\bin\cmake.exe）同样要改
```

**3.5 构建**

```powershell
# 首次构建：客户端 + 服务端（单机对局需要 VCMI_server.exe）
pwsh -NoProfile -File tools\vcmi_build.ps1 -Jobs 16

# 之后只改 client 时做增量构建（首次全量约 10 分钟，增量约 1-3 分钟）
pwsh -NoProfile -File tools\vcmi_build.ps1 -Targets VCMI_client.exe -Jobs 16
```

脚本会先调用 `platform\vcmi-patch\apply.py` 把补丁注入 `vendor\vcmi-src`，再进入 MSVC + Ninja 构建。
产物：

```text
vendor\vcmi-src\build\bin\VCMI_client.exe
vendor\vcmi-src\build\bin\VCMI_server.exe
vendor\vcmi-src\build\bin\VCMI_lib.dll
```

> - 首次构建前确认 `vendor\vcmi-src\conan-msvc\conanrun.ps1` 已由 3.3 生成；MCP server 启动客户端时会先
>   dot-source 它来设置依赖 DLL 的 PATH。
> - `tools/bridge_contract.json` 记录了已验证客户端的 SHA-256、桥接协议版本和补丁输入指纹。本地构建的二进制或补丁输入与记录不同时，启动日志会提示重新核验；协议版本不匹配会中止启动。
> - 修改桥接补丁后请重新构建、验证，再更新契约记录。

#### 4. 导入原版游戏数据

VCMI 自身不含任何原版美术/音效/地图，需要你合法拥有的《英雄无敌 III》数据：

1. 下载官方 VCMI 1.7.5 Windows 包（[Releases](https://github.com/vcmi/vcmi/releases/tag/1.7.5)，`VCMI-Windows.zip`），
   或使用你已安装的 VCMI。
2. 在 `VCMI_launcher.exe` 中导入 GOG 离线安装包，或使用已有的完整版或《死亡阴影》安装目录。[VCMI 官方 Windows 导入指南](https://vcmi.eu/players/Installation_Windows/)
3. 导入完成后，确认默认用户目录里已有数据：

```text
%USERPROFILE%\Documents\My Games\vcmi\Data
%USERPROFILE%\Documents\My Games\vcmi\Maps
%USERPROFILE%\Documents\My Games\vcmi\Mp3
```

```powershell
# 快速验证（应返回 True）
Test-Path "$env:USERPROFILE\Documents\My Games\vcmi\Data\H3bitmap.lod"
```

> 本项目自编译的客户端读取同一个用户目录，不需要把数据复制到 `vendor\` 下。
> 源游戏目录建议保持只读；VCMI 只从副本读。

#### 5. 安装自检

```powershell
# MCP server 自检：打印能力清单并做一次租约 acquire/release（不会启动游戏）
.\.venv\Scripts\python.exe -X utf8 tools\mcp_server_v2.py --selftest

# 构建产物与依赖环境检查
Test-Path vendor\vcmi-src\build\bin\VCMI_client.exe
Test-Path vendor\vcmi-src\build\bin\VCMI_server.exe
Test-Path vendor\vcmi-src\conan-msvc\conanrun.ps1
```

#### 6. 注册到 MCP 客户端

把 MCP server 注册到任意支持 stdio 的 MCP 客户端。通用 `mcpServers` 配置（把路径换成你的绝对路径）：

```json
{
  "mcpServers": {
    "auto-heros3": {
      "type": "stdio",
      "command": "E:\\path\\to\\auto-heros3\\.venv\\Scripts\\python.exe",
      "args": ["-X", "utf8", "E:\\path\\to\\auto-heros3\\tools\\mcp_server_v2.py"],
      "env": { "PYTHONIOENCODING": "utf8" }
    }
  }
}
```

Claude Code 可直接：

```powershell
claude mcp add auto-heros3 -- "E:\path\to\auto-heros3\.venv\Scripts\python.exe" -X utf8 "E:\path\to\auto-heros3\tools\mcp_server_v2.py"
```

DeepSeek Harness（DSH）：在它的 MCP 客户端配置里填同样的 stdio 命令即可。

验收：

1. 客户端工具列表出现 `auto-heros3` 的工具（如 `game_status`）；
2. 调用 `game_status` **不会**启动游戏（进程列表无 `VCMI_client.exe`）；
3. 只有显式调用 `session_start` 才会开局。

#### 7. 开第一局

在 MCP 客户端里按顺序操作：

1. `game_status()`：确认当前没有对局。
2. `session_start(map_name="Maps/Arrogance", difficulty="easy", player_color="red", starting_town="castle")`
   - `map_name` 必须是你的数据目录里存在的地图；`Maps/Arrogance` 是 H3 自带图，导入完整数据后即有。
   - 高级选项只对新局生效。恢复已有进度时，优先使用逻辑存档名，例如 `session_start(map_name="Saves/agent/day3")`。当前版本用绝对 `*.vsgm1` 路径启动仍可能超时。
3. `lease_acquire()`：取得单写者租约（MCP 进程重启后需要重新获取）。
4. `game_observe()` / `game_brief()`：读取玩家可见局面。
5. `game_act(action="end_turn")`、`game_act(action="build", args={"town": 0, "id": 8})`、
   `game_act(action="recruit", args={"town": 0, "level": 1, "amount": 12})` 等；每个动作返回 `status` 与证据。
6. 出现决策点（升级/宝箱/战斗/结算）时先 `game_events()`；对话框用 `game_act(action="answer", args={"value": 0})` 应答。
7. 战斗时用 `battle_strategy()` 读取[通用战斗提示](agent/battle_strategy.md)。`battle_actions()` 显示当前兵堆的合法攻击。`battle_round(target=目标兵团ID, rounds=1)` 依指定目标推进，用 `allow_move`、`allow_defend` 和 `allow_retarget` 控制够不到时的行为。只有显式设置 `require_reachable=True` 才会逐队检查可达性，并在够不到时中断集火、返回可打目标。
   - `battle_spell_preview(spell=法术ID)` 列出目标能否受效和范围内的敌我兵堆，可传 `x,y` 核查指定格。预览不会施法。用 `game_act` 单步移动、攻击、防御或施法。战后把带有证据、例外和验证条件的候选经验写入战斗记忆。
   - 终局读 `outcome` 和 `battle_result`。最后一次调用可以只收到结算，此时 `orders=[]`；正常败局也可以是 `status="completed"`、`ok=false`。已交付的同一份战果不会在回到地图后再次返回。
8. 其他动作：`game_act(action="open_hero", args={"hero": 0})` 打开英雄装备界面（保持打开，便于观察/录屏）；
   冒险法术 `game_act(action="cast_spell", args={"hero": 0, "spell": <id>})`。
9. 卡住时探索：`explore_toward(hero=0, x=…, y=…, z=…, map_w=36, map_h=36)` 沿黑幕边界逐格开雾；
   遇到战斗或未应答 query 会直接返回对应状态。
10. 需要录像：`recording_start()` … `recording_stop()`。默认使用链接 **libobs** 的自有原生进程，
    不启动 OBS 界面。当前支持 1920×1080、CFR60、H.264（8Mbps CBR）和 AAC 44.1kHz 双声道；
    游戏窗口以 WGC 捕获，右侧显示思考/操作。容器 60fps 不代表 60 个不同游戏画面，沿用 basic-60 合同。
    默认每 900 秒或接近 1.5GB 分段；在闭 GOP 关键帧切换，实际切点和 TIME/SIZE 原因进入原生证据。
    1.5GB 指十进制最终 MP4 上限；触发预留 2%，封口后仍逐段校验，超限标 partial，不能当成功。
    音频默认为私有 **SDL a3capture → 带 QPC/样本索引/CRC 的共享内存实时流 → native source → AAC**，
    同一 PCM 独立归档为 framed 文件，磁盘写入不承担实时送音。不打开物理播放端点，
    不修改 Windows 音量或静音。若游戏音量为 0，session 临时提升到 30/40，
    session_stop 逐字节恢复设置。音频源绑定当前 session，缺 ready、错误 DLL 或旧会话身份会明确拒绝。
    首次使用需安装/构建本机验证的 native checkpoint，见 `platform/obs-recorder/README.md` 与 `NOTICE.md`。
    手动回退：设置 `AUTO_HEROS3_AUDIO_DRIVER=disk`，结束并重新启动 session，再调用
    `recording_start(backend='legacy')`（legacy 需要 `ffmpeg`）。不在同一次录制中自动切换后端。
11. 结束：`session_stop()`（只关闭本会话拥有的客户端）。

> 游戏由 MCP server 自动以**屏幕外**窗口（虚拟桌面之外，如 -1600,0）、**仅向录制链路输出游戏声音**的方式启动，不抢你的鼠标和焦点。
> 想用命令行调试也可以：
> `python -X utf8 tools\vcmi_act.py start --map Maps/Arrogance`，随后 `state` / `do "end_turn"` / `shot` / `stop`。

#### 只跑一场战斗

构建好 VCMI 后，可以跳过冒险地图，用种子固定起始场景。从仓库根目录执行：

```powershell
.\.venv\Scripts\python.exe -X utf8 tools\battle_sim.py roll --seed 2
```

生成的 `var/sim/battle-2.json` 是开局参数。将它读成 JSON 对象，传给 `session_start(map_name="BattleOnly", battle_only=对象)`，再用与整局相同的 MCP 工具指挥。相同种子便于比较起始阵容，战斗过程和结局仍会随指令变化。

要让 DSH 换边，给同一份开局 JSON 指定 `player_color="red"`（默认进攻）或 `player_color="blue"`（防守）。核对启动返回的 `battle_side` 为 0 或 1。旧客户端需要重新构建。镜像复制进攻方的英雄、兵堆、法术和装备，仅支持野战。换边不交换开局槽位，也不保证先手或战斗随机数相同。

下面的命令用内置简单策略验证真实客户端，从同一份文件各跑一场。评估 DSH 策略时通过 MCP 让 DSH 指挥。

```powershell
.\.venv\Scripts\python.exe -X utf8 tools\battle_sim.py roll --seed 2 --mirror
.\.venv\Scripts\python.exe -X utf8 tools\battle_sim.py auto --file var/sim/battle-2-mirror.json --side attacker
.\.venv\Scripts\python.exe -X utf8 tools\battle_sim.py auto --file var/sim/battle-2-mirror.json --side defender
```

在远程桌面上省略 `--display-index` 即可离屏运行。一次跑一场，正常停止后恢复 VCMI 配置。`auto` 在 `var/runs/arena/` 下为每局单独保存开局、状态和 `summary.json`。退出码 0 表示结算、伤亡和清理检查通过，胜负见 `outcome`。伤亡价值按引擎记录的损失数量乘以兵种基础 AI 价值计算。带战术布阵的开局请用 MCP `battle_start()`。

#### 两个玩家共用一场战斗（实验）

在已登记的项目根目录启动两个 DSH 会话。使用已构建的最新 VCMI 客户端，保持 DSH 桌面端及本机的工作区归组插件运行。下面的命令会调用两份模型会话并产生相应的模型用量。

```powershell
.\.venv\Scripts\python.exe -X utf8 tools\battle_sim.py duel --seed 8 --mirror --stacks 3 --dsh
```

同一台机器只运行一个离屏客户端。红方进攻、蓝方防守，各自通过 `turn()` 等待本方行动，再用 `play(turn=编号, ...)` 下令。施法或士气触发后即使仍是同一兵堆，也要以新的行动编号为准。双方共用战场，各自读取自己的可选动作和法术。这是同机协作测试，两个会话仍处于同一 Windows 用户权限下。

- `--stacks 3` 保留随机阵容的前三队，省略时为七队。可用 `--file 路径` 代替种子和生成参数，复用原始战场配置。
- 省略 `--dsh` 时由调用者接入两个本地 MCP 玩家，使用控制台打印的两个命令分别启动红蓝方的 stdio 服务。请勿让两个玩家重复启动游戏。
- 本实验支持无战术布阵的野战，未接入录像。控制台 `EVIDENCE` 目录中的 `groups.json`（DSH 模式）、`turns.jsonl`、`orders.jsonl` 和 `summary.json` 分别记录会话归组、行动视图、指令回执和双方结算。超时或会话中断不会判对手获胜。

### 工程结构

```text
platform/vcmi-patch/            唯一补丁源（AgentBridge C++ + apply.py）
platform/memory_templates/      LLM 玩家记忆模板（PLAYER / CURRENT / long_term）
platform/obs-recorder/          libobs 原生录制器（源码/构建/私有产物清单；不启动 OBS 界面）
platform/sdl-capture-patch/     a3capture 的 SDL2 私有补丁与部署
platform/audio-protocol/        a3 音频共享内存协议、framing 与 A/V 验收工具
src/auto_heros3/                实现包（MCP server、runtime context、recorder、投影、动作表、探索）
tools/mcp_server_v2.py          MCP 入口兼容壳（module alias → src/auto_heros3/mcp/server.py）
tools/vcmi_agent.py             客户端驱动兼容壳（→ src/auto_heros3/runtime/vcmi_agent.py）
tools/vcmi_build.ps1            MSVC + Ninja + Conan 构建脚本
tools/vcmi_overlay_recorder.py  离屏录屏兼容壳（→ src/auto_heros3/recording/overlay_recorder.py）
tools/fog_path.py               黑幕边界 BFS 探索器兼容壳（→ src/auto_heros3/exploration/fog_path.py）
tools/fog_path_live.py          实机黑幕探索演示 CLI
tools/fog_battle.py             战斗机械执行器（演示/诊断用；正式对局由 LLM 决策）
tools/battle_round_livecheck.py  从 MCP 开战、记录终局并核对退出后的进程
tests/offline/                  离线测试（tools/run_offline_suite.py）
tests/live/                     实机测试（tools/run_live_audit.py 顺序执行）
tools/bridge_contract.json      锁定客户端 sha256 / protocol / 冻结行为
agent/h3/                       Track A 零售版逆向（历史保留，当前主轨不使用）
var/                            运行期状态、证据、录像（部分目录不入 git）
doc/                            工程文档 / HANDOVER / LOG（本地维护，不入 git）
```

`tools/field_eval/` 和 `tools/display_probe.py` 是开发用探针，部分脚本写有开发机绝对路径和历史存档名。在其他位置使用前，请先调整脚本中的 `ROOT` 和需要的存档。

### 验证与测试

在仓库根目录先运行离线回归。它使用测试白名单，不启动游戏。安装自检另见上文第 5 步。

```powershell
.\.venv\Scripts\python.exe -X utf8 tools\run_offline_suite.py
```

要复测战斗结算和录像，在已部署 VCMI、ffmpeg 和 legacy 游戏音频的机器上运行：

```powershell
.\.venv\Scripts\python.exe -X utf8 tools\battle_round_livecheck.py --seed 2 --mirror --side defender --rounds 3 --record
```

该自检在离屏时默认选 legacy 抓窗（GDI/DIB）和 disk 音频，显式选屏时默认用 libobs。`--recording-backend` 可以覆盖选择。查看控制台的 `EVIDENCE` 目录，里面有录像和 `result.json`，记录战果、双方损失、清理和录像检查。每段达到 20 秒后会抽查 8 帧游戏区，排除右侧文字更新造成的假象。

**DSH 直接调用 MCP 录制时**，完全离屏的 libobs/WGC 可能只录到第一帧战场。请在启动该 MCP 进程前设置 `AUTO_HEROS3_AUDIO_DRIVER=disk`、`AUTO_HEROS3_LEGACY_GDI_BITMAP=dib`，再用 `recording_start(backend="legacy")`。已有会话的音频驱动无法在录制中途切换。直接调用 `recording_start()` 的默认后端仍为 libobs。

更多实机用例由 `tools/run_live_audit.py` 依次运行。战斗和录像测试默认离屏运行，无需启用虚拟显示器。如需把游戏放在已连接的屏幕上，先用 `tools/display_probe.py` 查看当前 SDL 索引，再给单项测试传入 `--display-index`。这个选项不会更改 Windows 显示布局。

### 路线图

- 让模型尝试陌生地图，改进探索和经营策略。
- 改进战斗中的集火、拉开距离和撤退决策。
- 增加换装和背包操作，支持传送、牺牲等需要分两步选目标的法术。
- 覆盖造船厂、任务对话框和市场等游戏窗口。
- 完善录制中断后的恢复、音画同步与播放器兼容性，提供可复现的对局示例。

### 参考项目与致谢

本项目在设计与实现阶段参考/使用了以下开源项目：

- **[VCMI](https://vcmi.eu/)**（[GitHub](https://github.com/vcmi/vcmi)，**GPL-2.0-or-later**）—
  英雄无敌 3 的开源引擎重实现。本项目在其 1.7.5 源码上打最小补丁并在本地构建
  （补丁源在 [`platform/vcmi-patch/`](platform/vcmi-patch/)，保留出处与许可证）。
- **[OBS Studio / libobs](https://obsproject.com/)**（[GitHub](https://github.com/obsproject/obs-studio)，
  **GPL-2.0-or-later**）— 自有原生录制器链接 **libobs 32.1.0** 并选择性加载其模块
  （win-capture/WGC、obs-x264、obs-ffmpeg/AAC、obs-outputs 等）；不启动 OBS 界面、不使用 OBS 场景配置。
  `platform/obs-recorder/custom-output/` 是 OBS Studio 32.1.0 `plugins/obs-outputs` 的衍生修改，
  按 GPL-2.0-or-later 分发；对应源码、修改与许可证声明见 `platform/obs-recorder/NOTICE.md`
  与 `platform/obs-recorder/custom-output/README.md`。
- **[SDL2](https://www.libsdl.org/)**（[GitHub](https://github.com/libsdl-org/SDL)，**zlib license**）—
  游戏音频 `a3capture`：在 SDL 2.32.10 的音频输出路径上打私有补丁
  （`platform/sdl-capture-patch/`），把 PCM 送入共享内存实时链路；私有补丁源码与构建锁随仓库保留。
- **[Model Context Protocol / MCP](https://modelcontextprotocol.io/)** — 本项目的 agent 接入协议。
  服务端基于 **[官方 Python SDK](https://github.com/modelcontextprotocol/python-sdk)**（**MIT**，
  `mcp==2.3.0`）实现；SDK 文档见 [py.sdk.modelcontextprotocol.io](https://py.sdk.modelcontextprotocol.io/)。
- **[heros3-agent-companion](https://github.com/sibylsea-hub/heros3-agent-companion)** —
  在 VCMI 上让 AI agent 入局的先行项目（mod 本体 **MIT**；其 `tools/vcmi_src/` 为 VCMI 修改版，
  **GPL-2.0-or-later**）。本项目仅作设计参考；其 GM / 改档 / 开图类命令**违反本项目公平性约束，未使用**。
- **[vcmi-llm-opponent](https://github.com/SergiiMytakii/vcmi-llm-opponent)** —
  更早把 LLM 接进 VCMI 当对手的探索项目，作为相关工作参考。
- **[DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)** —
  开发期使用的 MCP host；其官方 `@deepseek-ai/dsh-mcp-client` 支持 stdio MCP。
- **[VCMI dependencies](https://github.com/vcmi/vcmi-dependencies/releases/tag/2026-07-07)** —
  VCMI 1.7.5 的官方预编译依赖包（Qt / SDL2 / Boost / ffmpeg 等）。
- **[FFmpeg](https://ffmpeg.org/)** — 录像编码。

以下大模型也参与了本项目的开发：GPT-6 astra, GPT-6.2 astra, GLM 5.3, GLM 5.3 flash, Kimi K3.1 pro, deepseek v4.1flash 1017。

> 引用规则：若在代码/工具中使用上述项目的代码、数据或接口，必须在相关源码头与本文注明出处
> （仓库链接 + 许可证）。

### 免责声明

本项目不包含任何原版游戏文件。《魔法门之英雄无敌》是 Ubisoft 的商标，本项目与 Ubisoft、VCMI 团队均无关联。
运行需要玩家自备正版游戏，请遵守所在地区的法律与游戏许可协议。
`debug_resources` 为引擎调试通道，调用会写入 ledger 并标记 `debug-cheat`，不得用于公平性证据。
VCMI 本体及其衍生补丁遵循 GPL-2.0-or-later；原版游戏数据不在本项目分发范围内。

### 许可证

本项目以 **GPL-2.0-or-later**（GNU General Public License v2.0 或更高版本）发布，完整文本见 [LICENSE](LICENSE)。

原因：`platform/vcmi-patch/` 是 VCMI（GPL-2.0-or-later）的衍生补丁，
`platform/obs-recorder/custom-output/` 是 OBS Studio 32.1.0 `plugins/obs-outputs` 的衍生修改，
均按 GPL 要求以同一许可证分发；为保持一致，仓库内的原创代码也在同一许可证下发布。
第三方组件保留各自许可证（VCMI、OBS Studio/libobs、x264：GPL-2.0-or-later；SDL2：zlib；
MCP Python SDK：MIT 等）。

---

## English

`auto-heros3` lets a language model play *Heroes of Might and Magic III* through MCP. On the adventure map, the model sends heroes to explore and collect resources, develops towns and recruits armies. In battle it directs troop movements and attacks and chooses spells for its heroes. The model sees what a player can see, and the VCMI engine checks its orders against the rules of the game. [VCMI engine](https://vcmi.eu/)

You can start on an adventure map or generate two armies and a battlefield from a seed and go straight into combat. To review a key turn, play back the game footage and audio alongside the action log.

### Features

| Area | Capability | Entry points |
|---|---|---|
| Observe | resources/date/heroes/army/towns/visible map objects | `game_observe` `game_brief` |
| Observe | full hero detail (primary stats / skills / spellbook / artifacts / mana / luck, morale / specialty) | `game_brief` `game_observe` |
| Observe | battle stacks/hexes/turn order/legal actions/available spells | `game_observe` `battle_actions` |
| Observe | path preview (engine pathfinder, teleport/embark flags) | `path_preview` |
| Economy | build, recruit, upgrade, split/merge/transfer stacks, market trade | `game_act` `town_info` `army_info` |
| Heroes | hire a second hero (tavern), move, move near, center the camera, open the hero screen | `game_act` `move_near` |
| Magic | Open the mage guild, buy a spellbook and cast adventure or battle spells. Two-stage targeting for Teleport and Sacrifice remains open | `game_act` `battle_actions` |
| Battle | Select a legal target, issue individual orders or play 1–10 rounds, then read the outcome and casualties | `battle_actions` `battle_round` |
| Standalone battle | Generate armies and a battlefield from a seed and start a real VCMI battle directly | `tools/battle_sim.py` `session_start(battle_only=…)` |
| Explore | Scout the edge of the fog of war to reveal more of the map | `explore_toward` `path_preview` |
| Dialogs | blocking dialogs become `query` / `answer` | `game_events` `game_act` |
| UI | town/tavern/hero-equipment screens (real windows) / widget tree / simulated clicks / close window (visible to spectators) | `game_act` `ui_tree` |
| Saves and recordings | Save and resume a game, record video and audio, and review turns using events and the action log | `save_game` `load_game` `recording_*` |
| Memory | player / game / long-term memory (CAS writes with revisions) | `memory_read` `memory_write` |

> Use `path_preview` to check a route. If the way ahead is still covered by fog, send the hero to scout with `explore_toward`.

### Installation

> **Windows 10/11 x64 only** for now: off-screen capture, process muting and the single-writer lease rely on
> Win32 APIs. Linux/macOS are untested.
> This repository ships **no VCMI binaries** and **no original game data**; the OBS/libobs runtime and the
> private recording artifacts (`platform/obs-recorder/build-media/`, `platform/obs-recorder/bin/`,
> `platform/sdl-capture-patch/stage/`) are not committed either — build/deploy them locally as described in
> the corresponding READMEs.

#### 0. Requirements

| Component | Requirement |
|---|---|
| OS | Windows 10/11 x64 |
| Original game data | A legally owned copy of *Heroes III Complete* or *Shadow of Death* |
| Git | any recent version |
| PowerShell | Windows PowerShell 5.1 (used to start the client) + PowerShell 7 (build script) |
| Python | 3.14.x (`pyproject.toml` requires >=3.14,<3.15; tested 3.14.2) |
| uv | creates `.venv` and installs the frozen `uv.lock` environment |
| MSVC | Visual Studio 2022 or newer Build Tools with "Desktop development with C++" and the Windows SDK |
| CMake | a recent version |
| Ninja | a recent version |
| Conan | 2.x (in a separate venv) |
| ffmpeg | optional; only the legacy recording backend and some diagnostics need it (the default native recorder does not) |
| MCP client | any stdio-capable MCP host |

> VCMI's official prebuilt dependencies were compiled with v142; this project builds and links with MSVC
> 14.51 (v143+) and is ABI-compatible in practice.

#### 1. Get the code

```powershell
git clone https://github.com/Passerby-Hans/auto-heros3.git
cd auto-heros3
```

#### 2. Create the Python environment

Use CPython 3.14.x (tested on 3.14.2) and install from the repository's `uv.lock`. The OCR dependency is `rapidocr==3.10.0`.

```powershell
uv venv --python 3.14 .venv
uv sync --frozen
```

- Do not overwrite the frozen environment with an unlocked manual `pip install` list; change
  `pyproject.toml` and re-lock if dependencies must change.
- Verify with `uv sync --frozen --dry-run` (no changes) and `uv lock --check`.
- `pycaw` provides per-process muting; if it is missing, muting is simply skipped.
- The default game-audio path is **SDL a3capture → shared memory → native**; `process-audio-capture`
  (WASAPI process loopback) is kept only for legacy/diagnostic use.

> Optional reverse-engineering / manual / OCR tooling is part of the same lock. Keep the frozen
> environment for reproducibility even if you only need the MCP server.

#### 3. Build the patched VCMI client

The client must be built from VCMI 1.7.5 sources with the `AgentBridge` patch. The patch's single source of
truth is [`platform/vcmi-patch/`](platform/vcmi-patch/); the build script applies it automatically (idempotent).

**3.1 Clone VCMI 1.7.5**

```powershell
git clone --depth 1 --branch 1.7.5 https://github.com/vcmi/vcmi vendor\vcmi-src
git -C vendor\vcmi-src submodule update --init --recursive --depth 1
```

**3.2 Install Conan and restore the official prebuilt dependencies**

```powershell
py -3.12 -m venv vendor\conan-venv
vendor\conan-venv\Scripts\python.exe -m pip install conan
vendor\conan-venv\Scripts\conan.exe profile detect

# Official prebuilt dependencies (~108 MB), from
# https://github.com/vcmi/vcmi-dependencies/releases/tag/2026-07-07
New-Item -ItemType Directory -Force vendor\downloads | Out-Null
curl.exe -L -o vendor\downloads\dependencies-windows-x64.txz `
  https://github.com/vcmi/vcmi-dependencies/releases/download/2026-07-07/dependencies-windows-x64.txz
vendor\conan-venv\Scripts\conan.exe cache restore vendor\downloads\dependencies-windows-x64.txz
```

> If you do not have the `py` launcher, replace `py -3.12` with your local Python (3.12 or newer).

**3.3 Resolve dependencies (from inside the VCMI source tree)**

```powershell
Push-Location vendor\vcmi-src
..\conan-venv\Scripts\conan.exe install . --output-folder=conan-msvc --build=never `
  --profile=dependencies\conan_profiles\msvc-x64 `
  -s '&:build_type=RelWithDebInfo' `
  -c 'tools.env.virtualenv:powershell=powershell.exe'
Pop-Location
```

> Keep the output folder name `conan-msvc`: the patch script looks for
> `conan_toolchain.cmake` and `conanrun.ps1` under that path.

**3.4 Point the build script at your toolchain**

Edit the paths at the top of [`tools/vcmi_build.ps1`](tools/vcmi_build.ps1):

```powershell
$vs    = 'C:\Program Files (x86)\Microsoft Visual Studio\18\BuildTools'  # your VS / Build Tools dir
$ninja = 'C:\msys64\mingw64\bin\ninja.exe'                               # your ninja.exe
# also update the cmake.exe path used later in the script (default: C:\msys64\mingw64\bin\cmake.exe)
```

**3.5 Build**

```powershell
# First build: client + server (single-player needs VCMI_server.exe)
pwsh -NoProfile -File tools\vcmi_build.ps1 -Jobs 16

# Later, client-only incremental builds (first full build ~10 min; incremental ~1-3 min)
pwsh -NoProfile -File tools\vcmi_build.ps1 -Targets VCMI_client.exe -Jobs 16
```

The script first runs `platform\vcmi-patch\apply.py` to inject the patch into `vendor\vcmi-src`, then builds
with MSVC + Ninja. Artifacts:

```text
vendor\vcmi-src\build\bin\VCMI_client.exe
vendor\vcmi-src\build\bin\VCMI_server.exe
vendor\vcmi-src\build\bin\VCMI_lib.dll
```

> - Make sure `vendor\vcmi-src\conan-msvc\conanrun.ps1` exists (created in 3.3); the MCP server dot-sources
>   it before starting the client so that dependency DLLs are on `PATH`.
> - `tools/bridge_contract.json` records the verified client SHA-256, bridge protocol version and patch input fingerprint. Startup warns when the binary or patch inputs differ and stops on a protocol mismatch.
> - After changing bridge sources, rebuild and verify the client before updating the contract.

#### 4. Import the original game data

VCMI ships no original art/audio/maps; you need data from a legally owned *Heroes III* copy:

1. Download the official VCMI 1.7.5 Windows package
   ([releases](https://github.com/vcmi/vcmi/releases/tag/1.7.5), `VCMI-Windows.zip`), or use an existing
   VCMI installation.
2. In `VCMI_launcher.exe`, import the GOG offline installer or use an existing installation of *Complete* or *Shadow of Death*. [VCMI’s Windows installation guide](https://vcmi.eu/players/Installation_Windows/)
3. Verify the default user directory now contains the data:

```text
%USERPROFILE%\Documents\My Games\vcmi\Data
%USERPROFILE%\Documents\My Games\vcmi\Maps
%USERPROFILE%\Documents\My Games\vcmi\Mp3
```

```powershell
# quick check (should print True)
Test-Path "$env:USERPROFILE\Documents\My Games\vcmi\Data\H3bitmap.lod"
```

> The self-built client reads the same user directory; do not copy data into `vendor\`.
> Keep the source game directory read-only; VCMI only reads from the imported copy.

#### 5. Verify the installation

```powershell
# MCP server self-test: prints the capability list and does one lease acquire/release (does NOT start the game)
.\.venv\Scripts\python.exe -X utf8 tools\mcp_server_v2.py --selftest

# Build artifacts and runtime environment
Test-Path vendor\vcmi-src\build\bin\VCMI_client.exe
Test-Path vendor\vcmi-src\build\bin\VCMI_server.exe
Test-Path vendor\vcmi-src\conan-msvc\conanrun.ps1
```

#### 6. Register the MCP server

Register the server with any stdio-capable MCP client. Generic `mcpServers` config (use absolute paths):

```json
{
  "mcpServers": {
    "auto-heros3": {
      "type": "stdio",
      "command": "E:\\path\\to\\auto-heros3\\.venv\\Scripts\\python.exe",
      "args": ["-X", "utf8", "E:\\path\\to\\auto-heros3\\tools\\mcp_server_v2.py"],
      "env": { "PYTHONIOENCODING": "utf8" }
    }
  }
}
```

With Claude Code:

```powershell
claude mcp add auto-heros3 -- "E:\path\to\auto-heros3\.venv\Scripts\python.exe" -X utf8 "E:\path\to\auto-heros3\tools\mcp_server_v2.py"
```

For DeepSeek Harness (DSH), configure the same stdio command in its MCP client settings.

Acceptance:

1. The client lists `auto-heros3` tools (e.g. `game_status`);
2. Calling `game_status` does **not** start the game (no `VCMI_client.exe` process);
3. Only an explicit `session_start` starts a game.

#### 7. Play the first game

In your MCP client:

1. `game_status()` — confirm no game is running.
2. `session_start(map_name="Maps/Arrogance", difficulty="easy", player_color="red", starting_town="castle")`
   - `map_name` must be a map present in your data directory; `Maps/Arrogance` ships with H3 Complete.
   - Advanced options apply to a new scenario. To resume, use a logical slot such as `session_start(map_name="Saves/agent/day3")`. Starting from an absolute `*.vsgm1` path can still time out.
3. `lease_acquire()` — take the single-writer lease (re-acquire after an MCP process restart).
4. `game_observe()` / `game_brief()` — read the player-visible state.
5. `game_act(action="end_turn")`, `game_act(action="build", args={"town": 0, "id": 8})`,
   `game_act(action="recruit", args={"town": 0, "level": 1, "amount": 12})`, etc. Each action returns a
   `status` and evidence.
6. On decision points (level-up/chest/battle/game-over) call `game_events()` first; answer dialogs with
   `game_act(action="answer", args={"value": 0})`.
7. Read the reusable playbook with `battle_strategy()`. Use `battle_actions()` to inspect legal attacks. With `battle_round(target=stack_id, rounds=1)`, choose movement, defense and retargeting through the corresponding options. Set `require_reachable=True` to check each stack and pause with a list of alternatives when it cannot attack the chosen target. This check is off by default.
   - Use `battle_spell_preview(spell=id)` for target eligibility and friendly/enemy coverage, optionally supplying `x,y` to check a specific hex. The preview issues no cast. Use `game_act` for an individual move, attack, defense or cast. Record a candidate lesson with evidence, exceptions and a test for future battles.
   - Read `outcome` and `battle_result` for the final result. A call that receives only the result can return `orders=[]`. A normal defeat can return `status="completed"` with `ok=false`. Once `battle_round` delivers a result, later polls on the adventure map omit it.
8. Other actions: `game_act(action="open_hero", args={"hero": 0})` opens the hero screen (left open for
   observation/recording); adventure spells: `game_act(action="cast_spell", args={"hero": 0, "spell": <id>})`.
9. When stuck: `explore_toward(hero=0, x=…, y=…, z=…, map_w=36, map_h=36)` walks the shroud border and
   reveals it tile by tile; an active battle or an unanswered query is reported as its own status.
10. Recording: `recording_start()` … `recording_stop()`. The default is our own native process linked
    to **libobs**, with no OBS UI. The supported profile is 1920×1080 CFR60, H.264 at 8Mbps CBR,
    and stereo AAC at 44.1kHz. WGC captures the game with a reasoning/action panel alongside it.
    The existing basic-60 capture contract applies; a 60fps container does not prove 60 distinct frames.
    Rollover defaults to 900 seconds or approaching 1.5GB at closed-GOP keyframes; native evidence records
    the presentation boundary and TIME/SIZE reason. The decimal final-MP4 cap has a 2% trigger reserve;
    finalized files are checked and any excess is partial, never successful.
    Private **SDL a3capture → QPC/sample-index/CRC shared-memory live ring → native source → AAC** captures audio.
    The same PCM is archived independently in a framed file; disk writes do not drive live delivery.
    This path opens no physical playback endpoint and does not change Windows mute/volume. Zero game volume is
    temporarily raised to 30/40 and settings are restored byte-for-byte on session_stop. Audio selection
    follows the current session; missing readiness, mismatched DLLs and old session identity fail closed.
    Native use requires the locally verified checkpoint described in `platform/obs-recorder/README.md`
    and `NOTICE.md`.
    Manual fallback: set `AUTO_HEROS3_AUDIO_DRIVER=disk`, stop and restart the game session, then call
    `recording_start(backend='legacy')` (requires `ffmpeg`). A run never silently changes backends.
11. Finish with `session_stop()` (only closes the client owned by this session).

> The MCP server starts the game **off-screen** (outside the virtual desktop, e.g. -1600,0) with **recording-only game audio**, so
> it never steals your mouse or focus. For command-line debugging you can also use:
> `python -X utf8 tools\vcmi_act.py start --map Maps/Arrogance`, then `state` / `do "end_turn"` / `shot` / `stop`.

#### Play a standalone battle

After building VCMI, you can start directly on a battlefield. Generate the starting scenario from the repository root:

```powershell
.\.venv\Scripts\python.exe -X utf8 tools\battle_sim.py roll --seed 2
```

Read `var/sim/battle-2.json` as a JSON object and pass it to `session_start(map_name="BattleOnly", battle_only=scenario)`. The regular battle tools then control the game. Reusing a seed gives you the same initial setup. Subsequent orders can change how the battle plays out.

Use `roll --seed 2 --mirror` for a field battle with identical heroes, armies, spells and equipment. Replay `var/sim/battle-2-mirror.json` with MCP `player_color="red"` (attacker, default) or `player_color="blue"` (defender). Rebuild older clients before switching sides. Check `battle_side` for the actual seat, 0 or 1. The two slots retain their order. Initiative and combat randomness can still affect the outcome.

For a scripted smoke test run `tools/battle_sim.py auto --file var/sim/battle-2-mirror.json --side defender`. DSH uses MCP for its own decisions. On remote desktops omit `--display-index` for off-screen placement. Run one client at a time. A normal stop restores VCMI settings. Exit code 0 indicates a verified settlement, matching casualties and successful cleanup. See `outcome` in the per-run `summary.json` under `var/runs/arena/` for victory or defeat. Loss values use the engine's casualty counts and base creature AI values. Use MCP `battle_start()` for tactics deployment.

#### Two local players in one battle (experimental)

```powershell
.\.venv\Scripts\python.exe -X utf8 tools\battle_sim.py duel --seed 8 --mirror --stacks 3 --dsh
```

Rebuild the client first. Run this from the registered workspace root with the DSH desktop app and its local workspace registration plugin running. This starts two model sessions and consumes model usage for both. One off-screen VCMI client hosts the red attacker and blue defender. Each session calls `turn()` and submits a single `play(turn=..., ...)` order per activation. A new activation after a spell or morale bonus can belong to the same stack. The two local players share a Windows account and are intended for cooperative testing.

The example keeps the first three stacks of a mirrored field battle. Omit `--stacks` for seven stacks, or use `--file` in place of the generation options. Omit `--dsh` to connect your own two local MCP clients using the printed stdio commands. The experiment excludes tactics deployment, siege battles and recording. Inspect `turns.jsonl`, `orders.jsonl` and `summary.json` in the printed evidence directory. A timeout or an agent disconnect never awards a win.

### Repository layout

```text
platform/vcmi-patch/            single patch source (AgentBridge C++ + apply.py)
platform/memory_templates/      LLM player memory templates (PLAYER / CURRENT / long_term)
platform/obs-recorder/          native libobs recorder (sources / build / private artifact manifest; no OBS UI)
platform/sdl-capture-patch/     private SDL2 patch and deployment for a3capture
platform/audio-protocol/        a3 shared-memory audio protocol, framing and A/V verification tools
src/auto_heros3/                implementation package (MCP server, runtime context, recorder, projections, action table, exploration)
tools/mcp_server_v2.py          MCP entry compatibility shim (module alias → src/auto_heros3/mcp/server.py)
tools/vcmi_agent.py             client driver compatibility shim (→ src/auto_heros3/runtime/vcmi_agent.py)
tools/vcmi_build.ps1            MSVC + Ninja + Conan build script
tools/vcmi_overlay_recorder.py  off-screen recorder compatibility shim (→ src/auto_heros3/recording/overlay_recorder.py)
tools/fog_path.py               shroud-border BFS explorer compatibility shim (→ src/auto_heros3/exploration/fog_path.py)
tools/fog_path_live.py          live shroud-exploration demo CLI
tools/fog_battle.py             mechanical battle executor (demo/diagnostics; real games are LLM-decided)
tools/battle_round_livecheck.py  start a battle via MCP, record the result and check for leftover processes
tests/offline/                  offline regression suites (tools/run_offline_suite.py)
tests/live/                     live suites (tools/run_live_audit.py runs them serially)
tools/bridge_contract.json      pinned client sha256 / protocol / frozen behaviour
agent/h3/                       Track A retail-binary reverse engineering (kept for reference; unused by the main track)
var/                            runtime state, evidence, recordings (parts excluded from git)
doc/                            engineering docs / handover / log (kept locally, not in git)
```

`tools/field_eval/` and `tools/display_probe.py` are development probes. Some use the developer’s checkout path and historical saves. Adjust `ROOT` and supply the relevant saves when running them elsewhere.

### Verification and tests

Run the offline suite from the repository root. It uses an explicit list of tests and keeps the game client closed. For the MCP installation self-test, see step 5 above.

```powershell
.\.venv\Scripts\python.exe -X utf8 tools\run_offline_suite.py
```

To check battle results and recording on a machine with VCMI, ffmpeg and legacy game audio installed, run:

```powershell
.\.venv\Scripts\python.exe -X utf8 tools\battle_round_livecheck.py --seed 2 --mirror --side defender --rounds 3 --record
```

The live check selects legacy GDI/DIB with disk audio off-screen and libobs on an explicitly selected display. Override this with `--recording-backend`. Follow the `EVIDENCE` path for the recording and `result.json`. Each clip of at least 20 seconds gets an eight-frame motion check within the game area, excluding the sidebar.

Direct MCP calls to `recording_start()` still default to libobs. Fully off-screen WGC can freeze on the first game frame. For DSH on a remote desktop set `AUTO_HEROS3_AUDIO_DRIVER=disk` and `AUTO_HEROS3_LEGACY_GDI_BITMAP=dib` in the MCP process environment before launch, then call `recording_start(backend="legacy")`. The audio driver is fixed at session start.

For more live tests, `tools/run_live_audit.py` runs the suites in sequence. Battle and recording tests run off-screen by default and need no virtual display. To place the game on an active display, check its current SDL index with `tools/display_probe.py` and pass `--display-index` to the individual test. This option leaves the Windows display layout unchanged.

### Roadmap

- Play unfamiliar maps and improve exploration and town management.
- Improve focus fire, kiting and retreat decisions in battle.
- Add equipment and backpack actions, and support two-stage targeting for Teleport and Sacrifice.
- Support more game windows, including the shipyard, quest dialogs and market.
- Improve recording recovery, audio/video sync and player compatibility, and publish reproducible example games.

### References and acknowledgements

This project was designed and implemented with reference to (and use of) the following open-source projects:

- **[VCMI](https://vcmi.eu/)** ([GitHub](https://github.com/vcmi/vcmi), **GPL-2.0-or-later**) — the
  open-source Heroes III engine. This project patches its 1.7.5 sources with a minimal bridge and builds them
  locally (patch source: [`platform/vcmi-patch/`](platform/vcmi-patch/); attribution and license are kept).
- **[OBS Studio / libobs](https://obsproject.com/)** ([GitHub](https://github.com/obsproject/obs-studio),
  **GPL-2.0-or-later**) — the native recorder links **libobs 32.1.0** and selectively loads its modules
  (win-capture/WGC, obs-x264, obs-ffmpeg/AAC, obs-outputs, …); it never starts the OBS frontend or uses OBS
  scene profiles. `platform/obs-recorder/custom-output/` is a derivative of OBS Studio 32.1.0
  `plugins/obs-outputs`, distributed under GPL-2.0-or-later; corresponding sources, modifications and
  license notices are in `platform/obs-recorder/NOTICE.md` and `custom-output/README.md`.
- **[SDL2](https://www.libsdl.org/)** ([GitHub](https://github.com/libsdl-org/SDL), **zlib license**) —
  the game-audio `a3capture` path patches SDL 2.32.10's audio output (`platform/sdl-capture-patch/`) to feed
  PCM into the shared-memory live stream; the private patch sources and build lock ship with the repository.
- **[Model Context Protocol / MCP](https://modelcontextprotocol.io/)** — the agent-facing protocol used here.
  The server is built on the **[official Python SDK](https://github.com/modelcontextprotocol/python-sdk)**
  (**MIT**, `mcp==2.3.0`); SDK docs: [py.sdk.modelcontextprotocol.io](https://py.sdk.modelcontextprotocol.io/).
- **[heros3-agent-companion](https://github.com/sibylsea-hub/heros3-agent-companion)** — an earlier project
  that lets an AI agent join VCMI as a player (mod: **MIT**; its `tools/vcmi_src/`: **GPL-2.0-or-later**).
  Used as a design reference only; its GM / save-editing / map-reveal commands **violate this project's
  fairness constraints and are not used**.
- **[vcmi-llm-opponent](https://github.com/SergiiMytakii/vcmi-llm-opponent)** — an earlier exploration of
  LLM opponents in VCMI, referenced as related work.
- **[DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)** — the MCP host used during
  development; its official `@deepseek-ai/dsh-mcp-client` supports stdio MCP.
- **[VCMI dependencies](https://github.com/vcmi/vcmi-dependencies/releases/tag/2026-07-07)** — official
  prebuilt dependencies for VCMI 1.7.5 (Qt / SDL2 / Boost / ffmpeg, …).
- **[FFmpeg](https://ffmpeg.org/)** — video encoding.

The following large language models also took part in the development: GPT-6 astra, GPT-6.2 astra, GLM 5.3, GLM 5.3 flash, Kimi K3.1 pro, deepseek v4.1flash 1017.

> Attribution rule: whenever code, data or interfaces from these projects are used, the source file headers
> and this document must state the origin (repository link + license).

### Disclaimer

This project contains no original game files. *Heroes of Might and Magic* is a trademark of Ubisoft; this
project is not affiliated with Ubisoft or the VCMI team. You need your own legal copy of the game, and you
must comply with the laws and game licenses of your jurisdiction. `debug_resources` is an engine debug
channel; every use is written to the ledger and tagged `debug-cheat` and must never be used as fair-play
evidence. VCMI itself and the derived patch are licensed under GPL-2.0-or-later; original game data is not
distributed by this project.

### License

This project is released under **GPL-2.0-or-later** (GNU General Public License v2.0 or any later version);
the full text is in [LICENSE](LICENSE).

Rationale: `platform/vcmi-patch/` is a derivative patch of VCMI (GPL-2.0-or-later) and
`platform/obs-recorder/custom-output/` is a derivative of OBS Studio 32.1.0 `plugins/obs-outputs`; both must
be distributed under the same license, and to stay consistent the original code in this repository is
released under the same license as well. Third-party components keep their own licenses (VCMI,
OBS Studio/libobs, x264: GPL-2.0-or-later; SDL2: zlib; MCP Python SDK: MIT; etc.).

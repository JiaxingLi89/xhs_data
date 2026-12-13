# 小红书研究采集：跨平台（macOS / Windows / Linux）从测试到查看数据

本项目已统一为 **macOS / Windows / Linux 单套代码**，默认启用新版低足迹[月度抽样（v2）](docs/月度抽样更新说明.md)：全部 `keywords` 合为一组，在 `2021-11` 至 `2025-12` 每月随机抽取最多 10 篇（含总表复用）。新版改为**浅页纯搜索（每词最多 12 页 + 连续重复页早停）+ 本地 `note_id` 零请求时间预筛 + 先抽样后拉详情并紧接采评论**，并支持日间活跃时段 `active_hours: [9, 22]`（可设为 `null` 关闭），同时支持旧版 v1 `discovering` 数据库（如 `data_medical`）无损就地升级续跑。

当前默认启用更贴近真人浏览习惯的**会话式节奏（`session_pacing`）**与**评论抽样页数上限（`comment_pages_per_note: 8`）**：每次会话活跃 20–40 分钟（或 25–40 次请求），会话内单帖连续翻完评论（最多 8 页，约 160 条一级评论，记为 `complete` + `comment_cap`）后再打开下一篇，评论翻页间隔 18–50 秒、正文阅读间隔 30–80 秒、搜索翻页间隔 35–90 秒并附带 12% 概率的 2.5–7 分钟长停顿，会话结束后关闭浏览器休息 75–180 分钟，每日上限收紧为 220 次（将 `session_pacing` 或 `comment_pages_per_note` 设为 `null` 可回退至旧版均匀间隔与不限量评论）。跨平台唤醒统一采用本机回环 Token 通信（`batch-endpoint.json`），进程锁自动适配 POSIX `fcntl` 与 Windows `msvcrt`，并支持 `browser` 命令在 Chrome / Edge / Playwright Chromium 间安全切换。需要分发给 Windows / Linux / macOS 协作者时，运行 `python3 scripts/build_distribution.py` 即可按白名单生成不含任何个人会话与数据的干净 zip 包（自带 `01_install`–`09_review` 的 `.cmd` 与 `.sh` 启动脚本）。

三端统一启动方式（以下示例 macOS / Linux 用 `.venv/bin/python`，Windows 替换为 `.venv\Scripts\python.exe`）：
- 安装依赖：`python scripts/setup_live.py`（国内可加 `--source tuna`，已内置 `tzdata`）
- 检查环境 / 切换浏览器：`.venv/bin/python -m xhs_research doctor` / `.venv/bin/python -m xhs_research browser`
- 登录 / 采集 / 状态 / 导出：`.venv/bin/python -m xhs_research login|run|status|export|resume`

启动命令仍为 `.venv/bin/python -m xhs_research run`。休息时再次执行同一命令会唤醒现有程序，跳过批次休息；正在采集时不会重复启动或重置计数。手动唤醒仍遵守每日额度、请求间隔及异常暂停。`login` 成功后也进入自动循环。`status` 中的 `automatic_batches` 显示状态、进程号、上批原因和下次启动时间；强制杀进程后状态可能残留，以进程实际存活为准。

按 Ctrl+C 结束整个循环。请保持 Mac 唤醒和终端打开；不提供开机启动或崩溃重启。审核、目标完成、候选耗尽、登录超时及异常仍结束循环，需人工处理。旧 `run --scheduled` 仍只运行单批。旧配置缺省关闭自动分批；`batch_rest_seconds` 默认 `[9000, 10800]`。

这个项目按关键词采集小红书笔记正文和一级评论，并导出 CSV、Excel。默认关键词是“母乳喂养”。


你需要依次确认三件不同的事：

| 检查 | 能证明什么 | 不能证明什么 |
|---|---|---|
| 单元测试、离线演示通过 | 程序在模拟条件下能处理和导出数据 | 能连接小红书 |
| `doctor` 显示 `live_ready: true` | 本机依赖和所检查的环境条件就绪 | 登录有效、平台接口可用 |
| 真实试采并核对导出内容 | 实际获取到了可核对的数据 | 已完成整个研究样本采集 |

## 1. 文件夹里都是什么

| 文件或目录 | 用途 | 你需要做什么 |
|---|---|---|
| `README.md` | 本入门指南 | 按下面步骤操作 |
| `config.json` | 关键词、采集数量、间隔、输出位置 | 初次沿用默认值；需要时修改关键词 |
| `scripts/setup_live.py` | 安装真实采集依赖 | 按第 4 步运行，不必编辑 |
| `.venv/` | 项目专用 Python 环境（隐藏目录） | 后续命令使用里面的 Python |
| `xhs_research/` | 程序源码 | 日常使用无需修改 |
| `tests/` | 离线自动测试 | 按第 3 步运行 |
| `demo_output/` | 历次模拟结果 | 仅用于练习，不作真实研究数据 |
| `data/` | 真实数据库、断点和浏览器会话 | 运行相关命令后生成；不要随意删除，会影响续采与登录 |
| `exports/` | 真实数据导出结果 | 执行 `export` 后生成，在这里找 Excel |
| `schedule/` | 定时任务文件和日志 | 初次测试不用操作；文件存在不表示任务已启用 |
| `requirements-live.txt`、`pyproject.toml` | 依赖版本与项目定义 | 无需手动修改 |
| `requirements-resolved.txt` | 安装成功后生成的依赖记录 | 留作环境复现 |
| `third_party/`、`upstream.lock.json` | 上游来源、许可证和适配快照 | 保留，不随意修改 |
| `docs/运行与维护.md` | 异常恢复、定时运行、配额等细节 | 需要时查阅 |
| `VALIDATION.md` | 已验证与待验证事项 | 判断项目目前做到哪一步 |
| `__pycache__/`、`.DS_Store` | Python 缓存、macOS 文件夹记录 | 不属于采集结果，无需操作 |

浏览器会话和数据库含访问凭证，保留在本地；需要反馈问题时提供错误信息即可，不要分享会话目录。

## 2. 打开终端并进入项目（或使用分发包启动脚本）

如果收到的是 `build_distribution.py` 生成的分发包，解压后先阅读其中的 `START_HERE.md`：Windows 可直接按编号双击 `01_install.cmd`、`02_doctor.cmd`、`03_login.cmd`、`04_run.cmd`；Linux / macOS 可在项目目录执行 `./01_install.sh`、`./02_doctor.sh` 等脚本。

使用命令行时，先打开终端（Windows PowerShell / CMD、Linux 终端或 macOS“终端”）并进入解压后的项目目录，例如：

```bash
cd "/你的解压路径/xhs-research"
```

以下命令均在这个目录执行。每次输入一条，等待执行完成后再输入下一条。项目移动后，需要相应修改上面的路径。

## 3. 先跑离线测试：无需登录

```bash
python3 -m unittest discover -v
```

末尾出现 `OK` 表示离线测试通过。这里的测试不访问真实小红书账号。离线核心需要 Python 3.9 以上。

再运行演示：

```bash
python3 -m xhs_research demo
```

使用当前默认配置时，演示生成 20 条候选、15 篇模拟笔记和 900 条模拟评论。演示保留短批次模式，使用虚拟时钟，不需要真的等待请求间隔。终端最后打印“模拟数据导出：”及完整路径。

打开该路径中的 `research.xlsx`，可提前了解表格格式。结果位于 `demo_output/日期时间/exports/时间戳/`；其中 `manifest.json` 的 `synthetic_demo` 为 `true`，表示全部是模拟数据。

**看到演示表格，只说明模拟流程成功。接下来才是准备真实采集。**

## 4. 安装依赖并检查环境

默认需要已安装 Google Chrome，并在 Mac 桌面登录状态下操作。实采需要 Python 3.10 以上，推荐 3.12；脚本会查找本机已有的兼容 Python。

```bash
python3 scripts/setup_live.py
```

脚本在项目内创建或使用 `.venv` 并安装固定版本依赖，需要联网。若提示安装未完成，先处理安装错误，不要直接跳到登录。

安装后检查：

```bash
.venv/bin/python -m xhs_research doctor
```

| 输出 | 怎么理解 |
|---|---|
| `core_ready: true` | 核心命令能够启动，不等于所有离线测试通过 |
| `live_ready: true` 且 `issues: []` | 本机检查通过，可以开始真实试采 |
| `live_ready: false` | 还缺条件，按 `issues` 中的提示处理 |
| 退出码为 2 | 这次环境检查没有通过，不代表采集过且失败 |

`doctor` 不访问小红书、不打开登录页面。请以当前 doctor 结果判断依赖是否就绪；[验收记录](VALIDATION.md) 中的安装问题是历史记录。

## 5. 第一次真实试采

初次可沿用 `config.json` 中的“母乳喂养”和所有限额。若研究关键词不同，可先修改 `keywords`，保留 JSON 的双引号和逗号格式。

环境检查通过后运行：

```bash
.venv/bin/python -m xhs_research login
```

程序会打开专用浏览器。按页面提示扫码登录；短信或验证码也在浏览器中自行完成。

Mac 采集浏览器默认直连。需要让登录页面使用系统代理时，在 `config.json` 中将 `browser_proxy_mode` 从 `direct` 改为 `system`，下次打开采集浏览器时生效。`doctor` 会显示当前设置。系统级 VPN 的出口仍由 macOS 路由决定。

**登录成功后会自动开始本次采集，不需要同时再执行 `run`。** 保持终端和浏览器打开，等待命令结束、终端重新出现输入提示符。

默认每次受控请求间隔 **2–5 分钟**，登录检查也可能等待。终端每 30 秒更新一次当前步骤、剩余秒数、预计继续时间和数据库中已完成的笔记数量。这是本地进度提示，不会额外请求小红书。

扫码后请在手机上确认，并保持专用窗口打开。二维码和登录弹窗消失、网页出现可见的“我”主页入口且登录凭证齐备时，终端会提示“网页已显示登录，等待服务端校验”。等待间隔结束后，程序再次检查网页状态，再发送一次校验请求。

浏览器启动已明确开启 Chromium 沙箱。如果 Chrome 启动失败，需要检查本机兼容性，程序不会自动退回关闭沙箱的方式。


需要中途停止时，在终端按 `Ctrl+C`；已经提交的数据会保留。以后继续采集使用：

```bash
.venv/bin/python -m xhs_research run
```

请保持 Mac 唤醒、终端与浏览器打开。50 篇试采审核、1500 篇总目标、候选耗尽和原有异常仍会结束运行；审核、登录或异常处理后需手动启动。程序不自动解除风控暂停，不提供开机启动或崩溃重启。重新启动不会清除请求历史、等待、冷却或暂停。


### 用户字段与旧数据补采

笔记新增 `author_user_id`、`author_ip_location`，评论新增 `commenter_user_id`、`commenter_ip_location`，均带 `identity_observed_at`。字段来源与 Windows 一致，缺失留空；IP 属地是接口返回的属地，并非原始 IP 地址或常住地。

首次打开旧库会在进程锁内升级至 schema 3，升级前自动保存 `data/research.pre-identity-*.sqlite3` 备份。请先结束旧版采集进程，再启动新版本。`status` 和 `export` 不触发网络补采。下次 `run` 优先补采旧笔记与已有评论的身份字段，使用独立游标、正常请求额度和每批名额；不新增旧评论，不修改原完成状态或正文。每个任务最多遍历 20 页，已观察过但接口缺失的字段不反复重试。`identity_backfill` 和导出说明记录任务状态与缺失数；补采时新增完成篇数可能为 0。

### 广告／分享初筛与人工复核

规则与 Windows 的 `promotion-rules-v1` 一致：检查合作声明、赞助赠品、优惠码、购买引导、私信购买、代理招募，保存规则和原文证据。自动标签为“疑似商业推广”“未发现推广线索”“无法判断”；品牌名或正面评价不单独作为证据，未命中不能证明是真实分享。

```bash
.venv/bin/python -m xhs_research classify
.venv/bin/python -m xhs_research review-menu
```

新正文自动初筛；`classify` 对已有正文离线初筛，不发网络请求。也可用 `review-export`（加 `--all` 导出全部）导出 CSV，只编辑 `human_review_label` 和 `human_review_note`，再用 `review-import "文件路径.csv"` 导入。允许人工标签：明确商业推广、疑似商业推广、普通经验分享、无法判断。空白标签不清除旧复核，正文变化会使原复核失效。

`export` 保留全量 CSV/Excel，并增加 `without_confirmed_promotion/` 筛选版，仅排除人工确认且对应当前正文的明确商业推广及关联评论、来源。数据库不删除任何记录。两套导出均包含身份字段、推广证据和复核信息。


## 6. 查看状态、导出并判断成功

采集结束后，先看状态：

```bash
.venv/bin/python -m xhs_research status
```

重点看 `notes` 中各状态的数量：`complete` 表示按当前规则完成的笔记，其他状态需要进一步核对；没有 `complete` 项时，不要当作已经有完整样本。`business_requests_today` 是当天请求尝试数，**不是成功数**。`auth_waiting: true` 表示等待登录；`pause` 非空表示有暂停记录。

滚动模式重点看 `rolling_requests_used`（最近 24 小时已用）、`rolling_requests_remaining`（剩余）、`rolling_outcomes`（按结果分类）和 `next_release_local`（最早一笔额度释放的本地时间）。额度逐次释放，不在午夜归零；额度释放不等于解除暂停。带 `today` 的字段是自然日统计。`reserved` 表示已预留但未记录最终结果，也计入额度。

再导出：

```bash
.venv/bin/python -m xhs_research export
```

终端会打印本次导出目录，默认在 `exports/时间戳/`。每次导出都会创建新目录；运行采集本身不会自动生成这些 Excel 文件。

| 导出文件 | 查看内容 |
|---|---|
| `research.xlsx` | Excel 中的笔记、评论、来源三个工作表 |
| `notes.csv` | 标题、正文、时间、互动数、状态 |
| `comments.csv` | 一级评论，通过 `note_id` 与笔记关联 |
| `sources.csv` | 搜索关键词和发现来源 |
| `manifest.json` | 数据行数、关键词、模拟标记等说明 |

**采集前放置总表：** 数据汇总由你在本项目文件夹之外完成。将合并好的 `totalresearch.xlsx` 手动放入项目根目录，再启动 `login` 或 `run`。`config.json` 已启用 `"total_research_path": "totalresearch.xlsx"`；相对路径以配置文件所在目录为准。总表沿用 `research.xlsx` 的 `notes`、`comments`、`sources` 三张工作表及完整表头格式。

程序启动采集时会读取总表，并显示路径及去重 ID 数量；文件缺失、损坏或格式无效时会报错停止，不发送采集请求。总表 `notes` 或 `sources` 中出现的帖子按 `note_id` 跳过，包括本机尚未处理的候选和未完成帖子，评论续采及身份字段补采也会跳过这些帖子；本机已有数据保留。

采集和普通 `export` 导出都不会生成、更新或覆盖总表。更新总表后，在下一次启动采集时使用新版。各电脑需分别放置最新总表；手动分发存在时间差，并行采集仍可能重复。

首次成功标准：

- **笔记链路**：至少一篇真实笔记的标题、正文等能与网页核对；`manifest.json` 中 `synthetic_demo` 为 `false`。标记为 `false` 本身不能证明采到了数据。
- **评论链路**：选一篇实际有评论的笔记，确认导出包含对应评论，`note_id` 关联正确，内容能核对。零条评论不能单独证明评论采集成功或失败。
- **完整样本**：查看 `state` 是否为 `complete`；停止原因为 `comment_cap` 表示达到评论上限，`exhausted` 表示接口当前返回结束，都不代表获取了所有历史评论。

仅打开浏览器、扫码成功、程序正常退出或生成一个空 Excel，都不能算真实采集成功。

首次链路验证后，再做累计 50 篇试采和至少 10 篇人工核对。转正式阶段的操作见 [运行与维护](docs/运行与维护.md)，不需要在第一次测试时完成。

## 7. 常见问题

| 看到什么 | 意味着什么 | 下一步 |
|---|---|---|
| `No module named xhs_research` 或找不到 `config.json` | 可能不在项目目录 | 重新执行第 2 步的 `cd` |
| `.venv/bin/python` 不存在 | 虚拟环境尚未创建 | 执行安装脚本 |
| `doctor` 提示依赖未安装 | 环境不完整 | 重新执行安装脚本，保留完整错误信息 |
| 安装时报网络错误或无法获取版本列表 | 尚不能判定是版本不存在还是连接失败 | 检查终端联网情况；本地安装方式见维护文档 |
| 浏览器已打开，但没有数据 | 可能尚未确认登录，或正在限速等待 | 查看终端提示，完成扫码并等待；登录最多等待 10 分钟 |
| `auth_waiting: true` | 上次登录等待未完成 | 处理已有暂停后使用 `login`。程序会先打开登录页面，即使浏览器中已有会话 Cookie |
| 本批笔记或请求额度用完 | 本批结束 | 自动休息2.5–3小时后继续 |
| 最近24小时请求额度用完 | 跨批累计达到上限 | 查看下一笔额度释放时间，不删除历史 |
| 提示网络或浏览器连接中断 | 已保存进度并退避 | 在终端或数据目录的 `browser-diagnostics.jsonl` 查看失败步骤和代理、DNS、超时等错误码。按提示等待或处理暂停 |
| 验证、限流、风控暂停 | 程序已进入「风控停止」（`status` 中 `risk_halt` 非空），不会自动恢复 | 不要换账号或网络继续跑。确认账号状态后，冷却结束才能用 `resume --acknowledge-risk` 并输入确认短语解除；普通 `resume` 和重新登录都不会清除 |
| App 内收到账号违规预警 | 程序看不到 App 内通知 | 立即运行 `halt`（`10_halt`）登记并停止采集，之后同上 |
| 登录校验未通过，如 `auth_check，HTTP 200，小红书业务码 -104` | 登录校验请求已收到平台的业务错误 | 在小红书页面人工检查账号状态，再决定是否恢复 |
| 沿用上次协议异常暂停，本批受控请求 0 次 | 启动时读到了上次保存的暂停 | 查看终端显示的原始时间和请求类型。完成检查后用 `resume` 解除暂停，并按提示使用 `login` 或 `run` |
| 导出为空或只有候选 | 尚未获得可用正文、评论 | 查看 `status`、终端信息和导出状态，确认运行的是实采而非演示 |

## 进阶说明

[运行与维护](docs/运行与维护.md) 包含完整的限额、恢复规则、自定义配置、定时运行和导出字段口径；[上游说明](third_party/README.md) 记录来源与许可证。

滚动模式只允许手动开启批次，拒绝创建定时任务；已有定时任务触发时会退出，不执行采集。旧 daily 模式保留原有定时功能。

### 浏览器受限诊断

遇到 `browser_page_restricted` 时，程序会在配置的采集数据目录（`research.sqlite3` 所在目录）追加 `browser-diagnostics.jsonl`，并在终端显示脱敏记录。记录包含 UTC 时间、状态码、白名单域名和接口路径、资源类型及观察到响应时的程序阶段；未知路径和动态标识会隐藏，不记录查询参数、请求头、Cookie 或正文。阶段仅表示当时程序状态，不证明请求由该阶段发起。

下次自然出现异常后，可提供该诊断文件或终端中的“浏览器受限诊断”行用于排查；不要提供浏览器配置目录或完整数据库。此修改不改变暂停、冷却或登录确认规则，也不能补回此前未记录的触发请求。

### 手动分批采集配额


`browser_page_restricted` 冷却改为 2 小时。旧版现有同类暂停首次打开数据库时迁移为原始开始时间加 2 小时；到期仍需手动 `resume`，必要时 `login` 后再采集。

### 评论页数抽样上限、会话式节奏与旧帖补采

- **计划抽样页数上限（`comment_pages_per_note`）**：默认 `8`（每篇最多采集前 8 页一级评论，达到后笔记标为 `complete`、`stop_reason="comment_cap"`，不会触发异常暂停；少于 8 页仍为 `exhausted`）。这与安全兜底参数 `max_comment_pages`（超限标为 `needs_review`）不同。
- **会话式节奏（`session_pacing`）**：按请求类型区分间隔（右偏 Beta 分布 + 偶发长停顿），单次会话 20–40 分钟或 25–40 次请求后关闭浏览器休息 75–180 分钟，且在月度模式下读完当前帖子的评论页数再打开下一篇帖子，避免多帖交错翻页。设为 `null` 时回退至 `request_interval_seconds` 与 `batch_rest_seconds`。修改 `comment_pages_per_note` 或 `session_pacing` 不会改变月度抽样指纹，已有进度可无缝续跑。
- **全部一级评论与旧帖补采**：当 `comments_per_note`、`max_comment_pages`、`comment_pages_per_note` 均为 `null` 时启用不限量采集。首次按不限量配置运行（非月度模式），会先备份数据库为 `data/research.pre-all-comments-*.sqlite3`，再将此前因 `comment_cap` 或 `comment_page_limit` 停止的帖子从第一页重新分页，保留已有评论并按 ID 去重。

已计入样本的旧帖不会因补采失败而触发新帖替代；查看 `state` 和 `stop_reason` 判断当前完整性。接口结束仅表示当时可访问的一级评论返回结束，不保证所有历史评论均可见，也不采集二级回复。现有请求额度、间隔与暂停机制继续生效。

多个 `keywords` 分别检索、按帖子 ID 合并去重，来源保存在 `sources`；不是要求同时包含全部词。默认启用 `monthly_sampling` 按月随机抽样，详见[月度抽样更新说明](docs/月度抽样更新说明.md)。

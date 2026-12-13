# 先看这里：小红书研究采集（分发版）

本包同时支持 Windows 10/11、Linux 桌面版和 macOS。**不含任何人的登录会话或数据**，首次需自行扫码登录。

## 1. 准备

| 系统 | 需要安装 |
|---|---|
| Windows | 64 位 Python 3.12（安装时勾选 Add to PATH）、Google Chrome 或 Edge |
| Linux | 图形桌面（不能是无界面服务器）、`python3`、`python3-venv`、Google Chrome（`google-chrome`）|
| macOS | Python 3.10+、Google Chrome |

## 2. 按编号运行

| Windows（双击） | Linux / macOS（终端里执行） | 作用 |
|---|---|---|
| `01_install.cmd` | `./01_install.sh` | 创建 `.venv` 并安装依赖；国内网络可加 `--source tuna` |
| `02_doctor.cmd` | `./02_doctor.sh` | 环境检查，`live_ready: true` 才继续 |
| `03_login.cmd` | `./03_login.sh` | 打开专用浏览器扫码；登录成功后自动开始采集 |
| `04_run.cmd` | `./04_run.sh` | 以后从断点继续采集（休息中再运行一次可提前唤醒） |
| `05_status.cmd` | `./05_status.sh` | 查看进度 |
| `06_export.cmd` | `./06_export.sh` | 导出 Excel/CSV 到 `exports/时间戳/` |
| `07_resume.cmd` | `./07_resume.sh` | 风控/异常暂停检查完毕后解除暂停 |
| `08_browser.cmd` | `./08_browser.sh` | 在 Chrome / Edge / Chromium 之间切换 |
| `09_review.cmd` | `./09_review.sh` | 推广初筛与人工复核菜单 |

Linux 若提示没有执行权限：`chmod +x *.sh`。

## 3. 开始前修改 `config.json`

- `keywords`：改成**你负责的**关键词组（整组一个数组）。
- 不要和别人共用 `data/` 目录或登录会话；`data/` 里含你的登录凭证，**不要发给任何人**。
- 把最新的 `totalresearch.xlsx` 放在本目录（与 `config.json` 同级）后再启动。
- 已设为 `stage: "pilot"`：试采达到 `pilot_notes` 后程序会停下，人工核对至少 10 篇再执行：
  - Windows：`.venv\Scripts\python.exe -m xhs_research promote --reviewed-notes 10`
  - Linux / macOS：`.venv/bin/python -m xhs_research promote --reviewed-notes 10`

## 4. 账号安全建议

- 一个账号只在一台电脑、一个固定网络上使用；不要用 VPN/代理来回切换，不要在云服务器上跑。
- 平台提示“账号异常”后先停 24–72 小时，再 `resume`。
- 默认启用 `session_pacing`（会话式节奏）和 `comment_pages_per_note`（每帖评论页数上限），说明见 README。

详细说明见 `README.md` 与 `docs/`。

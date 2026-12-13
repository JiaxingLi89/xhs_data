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
| `07_resume.cmd` | `./07_resume.sh` | 普通异常暂停检查完毕后解除；风控停止需加 `--acknowledge-risk` 并输入确认短语 |
| `08_browser.cmd` | `./08_browser.sh` | 在 Chrome / Edge / Chromium 之间切换 |
| `09_review.cmd` | `./09_review.sh` | 推广初筛与人工复核菜单 |
| `10_halt.cmd` | `./10_halt.sh` | **账号收到违规预警时立即运行**：登记并停止采集 |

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
- 默认只在北京时间 07:00–23:00（`active_hours`）运行，并关闭自动分批（`auto_restart_batches: false`）；每批结束后需要人工再次运行。
- 默认启用 `session_pacing`（会话式节奏）和 `comment_pages_per_note`（每帖评论页数上限），说明见 README。

## 5. 收到风控或违规预警怎么办

- 在 App/网页看到“账号异常”“违规预警”“安全验证”等提示：**立即运行 `10_halt`**，程序会登记并停止采集。
- 程序自己遇到限流、验证、403/461/471 等风控信号时，也会自动进入同样的「风控停止」状态。
- 风控停止后，`04_run` 和普通 `07_resume` 都会被拒绝，程序不会自动恢复。
- **不要更换账号、换网络或换电脑继续运行**，并告知项目负责人。
- 只有在和负责人确认账号状态、决定继续之后，才运行 `07_resume --acknowledge-risk`，并按提示输入「我已确认账号状态」解除。

详细说明见 `README.md` 与 `docs/`。

# Colab Pro 算力监控看板（Colab Monitor Dashboard）

基于 `google-colab-cli` 与 `pywebview` 的多账号 Google Colab Pro 算力实时监控与并发抢卡桌面看板。

## 下载与使用（Windows 单文件）

前往 [Releases 页面](https://github.com/qiyue9400/colab-monitor-dashboard/releases/latest) 下载最新 Windows 单文件可执行程序（或直接下载 [ColabMonitorDashboard-v5.6-win-x64.exe](https://github.com/qiyue9400/colab-monitor-dashboard/releases/download/v5.6/ColabMonitorDashboard-v5.6-win-x64.exe)），双击直接运行，无需配置 Python 环境。

- 需提前安装并登录 [`colab` CLI](https://github.com/googlecolab/colab-cli)。
- 首次运行会在 `~/.config/colab-monitor/` 自动生成本机配置与历史账单目录，启动后点击右上角「⚙ 账号/设置」配置 `colab.exe` 路径与账号凭据即可使用。

## 界面预览

> 以下截图均基于脱敏演示数据生成，不含真实账号信息。

### 1. 实时监控（多账号额度 + GPU 遥测 + 任务/Epoch 进度 + 训练日志）

![实时监控](docs/images/live_monitor.png?v=5.2)

### 2. 显卡申请首页（在线算力快速释放 + 并发/聚合抢卡总览 + 语音提醒）

![显卡申请首页](docs/images/gpu_requester_home.png?v=5.2)

### 3. 并发抢卡任务（GPU / PRO 6000 / TPU / 秒级会话名 / 多账号聚合竞速）

![并发抢卡任务](docs/images/gpu_requester_task.png?v=5.2)

### 4. 历史账单（累计消耗统计 + 按硬件分布 + 账单导出）

![历史账单](docs/images/usage_history.png?v=5.2)

### 5. AI 提示词（自动同步本机多账号 CLI + 日志与进度规范 + 一键复制）

![AI 提示词](docs/images/ai_prompt.png?v=5.2)

## 主要功能

- **多账号统一监控（支持 1–5 个账号）**
  - 同时支持 `OAuth2` 主号与多个 `ADC`（`authorized_user` JSON 凭据）副号。
  - 实时显示各账号剩余积分（CU）、实时计费速率（CU/hr）、预计续航、活跃会话列表及全局汇总，支持横向滚动与滚轮切换。
  - **网络波动防误判与断联防抖（v5.3）**：内置 ADC 凭据刷新抖动/超时瞬时重试、计费速率与会话列表交叉校验、波动期间自动保活上次在线状态（避免短暂波动时误报“显卡已释放停用”或提前结束账单），以及非手动释放的 2 次连续确认（约 4 秒快速复核）机制。
  - **闲置自动释放保护（v5.5）**：默认开启，申请到卡后连续 30 分钟无操作自动停止并释放算力。支持在「实时监控 · 全局汇总」、「显卡申请首页」及「⚙ 账号/设置」三处随时开关与调整（预设 `15 / 20 / 30 / 45 / 60 / 120` 分钟，点击「自定义…」弹出独立毛玻璃弹窗输入 5–720 分钟，点击「确认」保存并立即重置闲置计时；调大超时后自动重置预警状态）。综合判断 GPU 利用率、CPU 负载、Jupyter 非遥测内核状态与活跃时间、训练日志/产物更新、`task_progress.json` 运行状态及本地 `colab-cli` 非遥测操作记录，避免误杀后台训练；执行前做实时复核，断网或连接异常时暂缓释放；剩余 3 分钟弹窗与语音预警，支持一键重置计时。
  - **内置在线检查更新与自动替换重启（v5.6）**：点击「⚙ 账号/设置 → 🔄 检查更新」，自动检测 GitHub 仓库最新 Release（优先 REST API，遇 403 限流自动切换网页兜底）。发现新版本后支持一键下载校验（文件大小、PE 头 `MZ`、Release 内 `SHA256` 校验码）并无黑框自动替换当前 `.exe` 后重启。
  - 邮箱隐私脱敏展示：实时监控卡片与算力申请界面自动对邮箱脱敏（如 `use***@gmail`），仅在「账号管理与全局设置」弹窗中显示完整邮箱。
- **GPU / TPU 实时遥测与训练任务进度面板**
  - 采用独立空闲 Jupyter 内核直连采集（REST + WebSocket），即使主内核正在前台同步执行耗时训练也不会阻塞或超时。
  - 展示远程实例的 GPU 利用率、显存占用、温度、功耗、主机 CPU/内存/磁盘及单会话历史趋势曲线。
  - **训练任务实时进度面板（`/content/task_progress.json`）**：自动读取远端 `/content/task_progress.json`（兼容 1–2 层项目子目录），实时展示总任务进度（`任务 xx/xx` 与总进度条）、所有正在运行的子任务（`Epoch xx/xx`、单任务进度条与关键指标）以及已完成任务的完整名称列表。
  - 自动递归扫描 `/content`（自动跳过 `data`/`datasets`/`weights`/`.git`/`drive` 等大目录，最多 6 层）与 `/tmp` 下的 `.log`/`.out` 日志文件及项目 `outputs/`、`results/`、`zips/` 下的最新产物（`.zip`/`.csv`/`.json`/`.jsonl`）；若当前训练未落盘到 `.log`，日志区会提示并展示最近产出的结果文件列表。
- **标签页式并发抢卡器（GPU + TPU + 高内存 + 多账号聚合竞速）**
  - 固定「🏠 首页」展示全局在线算力、快速释放按钮、并发任务总览与汇总日志；点击「＋ 新建任务」可同时开启多个独立倒计时任务标签页，申请间隔支持 `5s / 10s / 15s / 30s / 1m / 2m / 3m / 5m` 快捷切换及 5–3600 秒自定义。
  - **多账号聚合申请（第 6 项）**：支持勾选多个有积分账号同时竞速申请同一规格显卡/TPU，先抢到即保留并立即取消其余账号申请；若同轮有多个账号同时申请成功，则随机保留 1 个并自动释放多余显卡（同时对被中断的在途请求做兜底巡检防残留计费）。余额为 `0 CU` 的账号会自动置灰不可选，前后端双重拦截。
  - 会话名称默认按当前时间精确到秒自动生成（如 `colab_a100_20261129_160215`），并在同秒或与在线会话冲突时自动追加序号后缀，同时支持手动修改与一键刷新时间名，并发开多卡基本不会重名。
  - 支持 `H100 (80G)`、`PRO 6000 / G4 (96G)`、`A100 (40G)`、`L4 (24G)`、`T4 (16G)`、`TPU v6e (32G HBM)`、`TPU v5e (16G HBM)`，并支持 `--high-mem` 高内存开关（对不支持高内存的单规格加速卡自动禁用提示）。
  - 抢到算力与释放算力均支持 Windows 原生桌面弹窗通知 + 精简中文语音连播 3 遍（可在看板内随时静音或测试）。
- **历史账单与安全保护**
  - 本地持久化记录每次会话的时长、计费速率、消耗积分与峰值显存/功耗，支持按账号筛选与导出 CSV 账单。
  - 释放显卡、停止运行中抢卡任务、移除账号、清空日志均提供二次确认弹窗；清理已结束历史账单需手动输入「确认删除」才可解锁执行。
- **内置「AI 提示词」标签页（位于「历史账单」右侧）**
  - 自动读取你本机配置好的 `colab` CLI 路径、1–5 个启用账号（OAuth2 / ADC）与当前在线会话，实时生成可直接粘贴给 Codex / Antigravity / Claude Code 等 AI 助手的完整协作提示词（包含后台脱离内核启动模板、`/content/<任务名>.log` 日志落盘规范与 `/content/task_progress.json` 原子写入函数）。
  - 支持 `PowerShell` / `Bash` 切换、脱敏分享模式切换、手动微调与大号「📋 一键复制完整提示词」按钮，不用每次翻聊天记录找提示词。

## 环境要求

1. Python 3.10+
2. 已安装并登录 [`colab` CLI](https://github.com/googlecolab/colab-cli)（可在终端直接运行 `colab usage` 和 `colab sessions`）。
3. Windows 桌面通知与中文语音播报使用系统内置 `System.Windows.Forms` 和 `System.Speech`，无需额外依赖。

## 快速开始

### 1. 安装依赖

```bash
pip install -r requirements.txt
```

### 2. 直接运行

```bash
python colab_monitor.py
```

首次运行会在用户目录下自动生成本机配置与数据目录（不包含在仓库中）：

- `~/.config/colab-monitor/settings.json`：账号列表、CLI 路径、默认抢卡参数与提醒开关（格式可参考 `settings.example.json`）
- `~/.config/colab-monitor/usage_history.json`：历史使用账单
- `~/.config/colab-monitor/last_accounts_cache.json`：上次余额缓存

启动后点击右上角「⚙ 账号/设置」，按需配置 `colab.exe` 路径与 1–5 个账号的认证方式及凭据路径，点击「💾 保存配置并刷新」即可生效。

### 3. 打包为 Windows 单文件 `.exe`（可选）

```bash
pip install pillow pyinstaller
python build_exe.py
```

如果本机装有 `uv`，`build_exe.py` 会自动调用 `uv run --with pywebview --with pyinstaller` 完成打包，产物输出在 `dist/ColabMonitorDashboard.exe`。

## 搭配 AI 编程助手协作提示词模板

如果你配合 Codex / Antigravity / Claude Code 等 AI 编程助手在本地写代码、在 Colab Pro 远程训练，可以把下面这段模板贴给 AI（按你本机的实际路径替换尖括号占位符即可）：

````markdown
你现在在我的本机工作区中协助我完成实验代码编写与 Google Colab Pro 远程 GPU/TPU 训练。请严格遵守以下连接配置和协作流程：

## 一、多账号 Colab Pro CLI 连接方式

本机已配置好 `colab` CLI（`<你的 colab 可执行文件路径，如 colab>`）：

1. 账号 1（OAuth2 主号）：
   - 查会话 / 查额度：`colab --auth=oauth2 sessions` / `colab --auth=oauth2 usage`
   - 上传 / 下载：`colab --auth=oauth2 upload -s <会话名> <本地路径> <远程路径>` / `colab --auth=oauth2 download -s <会话名> <远程路径> <本地路径>`
   - 执行远程 Python：通过 stdin 传入脚本调用 `colab --auth=oauth2 exec -s <会话名> --timeout 45`
   - 释放算力：`colab --auth=oauth2 stop -s <会话名>`

2. 账号 2 / 账号 3（ADC 凭据，可按需增删）：
   - 设置环境变量 `GOOGLE_APPLICATION_CREDENTIALS=<ADC JSON 路径，如 ~/.config/colab-cli/account2_adc.json>`
   - 指定独立会话文件 `--config <会话配置路径，如 ~/.config/colab-cli/sessions_account2.json>`
   - 完整命令前缀：`colab --auth=adc --config <会话配置路径> <sessions|usage|upload|download|exec|stop> ...`

> 桌面监控看板本地 HTTP 状态接口默认在 `http://127.0.0.1:17865/`。看板会自动读取远端 `/content/task_progress.json` 展示任务与 Epoch 实时进度，自动扫描 `/content`（最多 6 层，自动跳过 `data`/`datasets`/`weights`/`.git`/`drive`）及 `/tmp` 下的 `.log` / `.out` 日志文件，以及 `outputs/`、`results/`、`zips/` 下的最新产物文件。

## 二、严格协作流程

1. 先本地写代码与验证，绝不自动申请显卡：
   - 严禁私自调用 `colab new` 申请 GPU/TPU。
   - 先在本地完成代码编写、配置核对、语法编译（`py_compile`）以及 CPU 单元测试 / `--dry-run` 验证。
2. 代码就绪后通知我申请算力：
   - 本地检查通过后暂停并告知：代码已就绪、建议申请的显卡/TPU 规格及预计耗时。
   - 等我通过监控看板抢到算力并通知你后，再执行 `sessions` 确认在线会话并连接上机。
3. 远程执行、日志落盘与任务进度上报规范：
   - PowerShell 下通过单引号 here-string（`@' ... '@`）向 `colab exec` 传 Python 代码，避免变量误展开。
   - 严禁在 Jupyter 内核里前台同步阻塞跑长时间训练（不要直接 `subprocess.run(...)` 跑训练），否则会占死默认内核并导致后续 `colab exec` 排队超时。
   - 所有长时间训练/评测必须脱离内核后台启动，且强制无缓冲（`python3 -u` / `PYTHONUNBUFFERED=1`）把 `stdout` 和 `stderr` 重定向到 `/content/<任务名>.log`（方便监控看板 `auto` 模式自动捕获并实时滚屏）：
     ```python
     import os, subprocess
     log_path = "/content/<任务名>.log"
     env = {**os.environ, "PYTHONUNBUFFERED": "1"}
     with open(log_path, "ab") as f:
         p = subprocess.Popen(
             ["python3", "-u", "/content/<项目>/<脚本>.py", "..."],
             stdin=subprocess.DEVNULL,
             stdout=f,
             stderr=subprocess.STDOUT,
             env=env,
             start_new_session=True,
         )
     print(f"STARTED PID={p.pid} LOG={log_path}")
     ```
     或使用 shell 方式：`nohup env PYTHONUNBUFFERED=1 python3 -u ... > /content/<任务名>.log 2>&1 < /dev/null &`。
   - **实时写入训练任务进度文件 `/content/task_progress.json`**：在训练/调度脚本中，每次任务开始、每个 Epoch 结束、每个任务完成时，使用「临时文件 + `os.replace`」原子更新 `/content/task_progress.json`（多进程并发时注意加文件锁或由主调度进程汇总写入），格式如下：
     ```json
     {
       "suite_name": "实验套件名称",
       "total_tasks": 12,
       "completed_tasks": 3,
       "running": [
         {
           "name": "variantA_seed1",
           "epoch": 12,
           "total_epochs": 30,
           "metric": "val_auc=0.9312",
           "note": "loss=0.142"
         }
       ],
       "completed": [
         {"name": "baseline_seed1", "metric": "test_auc=0.9250", "finished_at": "16:12:05"}
       ],
       "updated_at": "2026-11-29 16:20:30"
     }
     ```
     参考原子写入函数：
     ```python
     import json, os, time
     def write_task_progress(data, path="/content/task_progress.json"):
         data["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
         tmp = path + ".tmp"
         with open(tmp, "w", encoding="utf-8") as f:
             json.dump(data, f, ensure_ascii=False, indent=2)
         os.replace(tmp, path)
     ```
   - 启动后必须立即向我汇报：后台进程 `PID`、远端日志文件完整路径（如 `/content/<任务名>.log`）、进度文件路径（`/content/task_progress.json`）以及产物输出目录；之后配合定时巡检读取日志尾部和 `nvidia-smi` 查看进度。
   - 断点续跑优先：每完成关键阶段及时打包（建议放到 `/content/zips/` 或 `/content/outputs/`）拉回本地存档并校验完整性。
4. 跑完立刻拉回结果并释放算力：
   - 全部训练结束并把结果拉回本地校验完整后，立即执行 `colab ... stop -s <会话名>` 释放算力，并用 `sessions` 和 `usage` 确认在线会话为 `0`、计费速率为 `0.00/hr`，清理临时打包文件后汇报结果与余额。

收到请简短确认，然后等我交代本次具体任务。
````

## 安全说明

- 本仓库不包含任何个人 Google 账号、邮箱、OAuth2 Token 或 ADC 凭据文件。
- 所有本地凭据路径与会话记录仅保存在你本机的 `~/.config/colab-monitor/` 与 `~/.config/colab-cli/` 目录下，并已在 `.gitignore` 中排除。

## 许可证

基于 [MIT License](LICENSE) 开源。

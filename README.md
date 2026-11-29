# Colab Pro 算力监控看板（Colab Monitor Dashboard）

基于 `google-colab-cli` 与 `pywebview` 的多账号 Google Colab Pro 算力实时监控与并发抢卡桌面看板。

## 界面预览

> 以下截图均基于脱敏演示数据生成，不含真实账号信息。

### 1. 实时监控（多账号额度 + GPU 遥测 + 趋势图 + 训练日志）

![实时监控](docs/images/live_monitor.png)

### 2. 显卡申请首页（在线算力快速释放 + 并发抢卡总览 + 语音提醒）

![显卡申请首页](docs/images/gpu_requester_home.png)

### 3. 并发抢卡任务（GPU / PRO 6000 / TPU / 高内存规格 + 独立倒计时）

![并发抢卡任务](docs/images/gpu_requester_task.png)

### 4. 历史账单（累计消耗统计 + 按硬件分布 + 账单导出）

![历史账单](docs/images/usage_history.png)

## 主要功能

- **多账号统一监控（支持 1–5 个账号）**
  - 同时支持 `OAuth2` 主号与多个 `ADC`（`authorized_user` JSON 凭据）副号。
  - 实时显示各账号剩余积分（CU）、实时计费速率（CU/hr）、预计续航、活跃会话列表及全局汇总，支持横向滚动与滚轮切换。
  - 邮箱隐私脱敏展示：实时监控卡片与算力申请界面自动对邮箱脱敏（如 `use***@gmail`），仅在「账号管理与全局设置」弹窗中显示完整邮箱。
- **GPU / TPU 实时遥测**
  - 展示远程实例的 GPU 利用率、显存占用、温度、功耗、主机 CPU/内存/磁盘、运行进程及训练日志自动追踪（支持下拉切换监控会话与保留单会话趋势曲线）。
- **标签页式并发抢卡器（GPU + TPU + 高内存）**
  - 固定「🏠 首页」展示全局在线算力、快速释放按钮、并发任务总览与汇总日志；点击「＋ 新建任务」可同时开启多个独立倒计时任务标签页。
  - 支持 `H100 (80G)`、`PRO 6000 / G4 (96G)`、`A100 (40G)`、`L4 (24G)`、`T4 (16G)`、`TPU v6e (32G HBM)`、`TPU v5e (16G HBM)`，并支持 `--high-mem` 高内存开关（对不支持高内存的单规格加速卡自动禁用提示）。
  - 抢到算力与释放算力均支持 Windows 原生桌面弹窗通知 + 精简中文语音连播 3 遍（可在看板内随时静音或测试）。
- **历史账单与安全保护**
  - 本地持久化记录每次会话的时长、计费速率、消耗积分与峰值显存/功耗，支持按账号筛选与导出 CSV 账单。
  - 释放显卡、停止运行中抢卡任务、移除账号、清空日志均提供二次确认弹窗；清理已结束历史账单需手动输入「确认删除」才可解锁执行。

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

## 安全说明

- 本仓库不包含任何个人 Google 账号、邮箱、OAuth2 Token 或 ADC 凭据文件。
- 所有本地凭据路径与会话记录仅保存在你本机的 `~/.config/colab-monitor/` 与 `~/.config/colab-cli/` 目录下，并已在 `.gitignore` 中排除。

## 许可证

基于 [MIT License](LICENSE) 开源。

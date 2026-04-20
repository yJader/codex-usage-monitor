# Codex 用量快照工具

一个本地单机、低负载、静默运行的小工具，用来在 Codex 额度刷新前记录当前用量快照。

## 功能说明

- 只读取本机已有的 `~/.codex/sessions/*.jsonl` 日志。
- 不调用任何外部 API，也不主动拉取账户额度。
- 通过 `launchd` 每 10 分钟静默运行一次。
- 在刷新前 15 分钟内，为每一轮 `primary`（5 小时）和 `secondary`（7 天）窗口最多记录一条快照。
- 同时记录百分比用量和按 `Plus` 单位折算的用量。

## 目录说明

- `codex_usage_monitor.py`: 主脚本，提供 `check` 和 `report` 两个命令。
- `install_launchd.sh`: 安装并启动用户级 `launchd` 后台任务。
- `uninstall_launchd.sh`: 卸载 `launchd` 后台任务。
- `tests/`: 基于 fixture 的单元测试。

## 安装与启动

进入目录后执行：

```bash
cd /path/to/codex-usage-monitor
zsh install_launchd.sh
```

安装脚本会自动完成以下操作：

- 立即采集一轮当前用量快照，让 `report` 安装后立刻有结果。
- 生成 `~/Library/LaunchAgents/local.codex-usage-monitor.plist`
- 用 `launchctl` 注册任务
- 立即触发一次后台执行

## 常用命令

先用真实本机日志做一次只读检查：

```bash
python3 codex_usage_monitor.py check --dry-run
```

立即补采当前快照，不等刷新前窗口：

```bash
python3 codex_usage_monitor.py bootstrap
```

查看当前摘要和最近历史：

```bash
python3 codex_usage_monitor.py report
```

如果你想显式指定日志目录，也可以：

```bash
python3 codex_usage_monitor.py report --sessions-dir ~/.codex/sessions
```

卸载后台任务：

```bash
zsh uninstall_launchd.sh
```

## 数据目录

工具默认把数据写到 `~/.codex/usage-monitor/`，包含以下文件：

- `config.json`: 配置文件，可直接修改 `plus_multiplier` 等参数。
- `state.json`: 最近一次读取到的额度状态，以及去重记录。
- `snapshots.ndjson`: 原始快照历史，按行追加写入。
- `launchd.stdout.log`: 可选的标准输出日志。
- `launchd.stderr.log`: 可选的错误日志。

默认配置如下：

```json
{
  "plus_multiplier": 20.0,
  "refresh_window_seconds": 900,
  "report_history_limit": 10,
  "scan_recent_files": 30
}
```

## 快照字段

每条 `snapshots.ndjson` 记录包含：

- `captured_at`: 采集时间。
- `capture_reason`: 采集原因，`install` 表示安装时立即采集，`pre_reset` 表示刷新前自动采集。
- `window`: 窗口类型，取值为 `primary` 或 `secondary`。
- `used_percent`: 当前窗口已使用百分比。
- `window_minutes`: 窗口时长，单位分钟。
- `resets_at`: 当前窗口刷新时间。
- `plan_type`: 日志中原始套餐类型。
- `source_event_timestamp`: 生成本次快照所依据的原始事件时间。
- `plus_multiplier`: `Plus` 折算倍率，默认是 `20`。
- `used_plus_units`: 按 `Plus` 单位折算后的已使用额度。
- `remaining_plus_units`: 按 `Plus` 单位折算后的剩余额度。

## 结果怎么看

日常查看建议直接用：

```bash
python3 codex_usage_monitor.py report
```

它会输出两部分：

- 顶部盒子摘要：优先显示最新本地 `rate_limits` 事件，所以会尽量跟 Codex `/status` 更接近。
- `Recent history`: 最近若干条已落盘快照，按 `captured_at` 聚合；每行同时展示 `5h limit` 和 `Weekly limit`。

如果你想自己做进一步分析，也可以直接查看原始文件：

```bash
cat ~/.codex/usage-monitor/snapshots.ndjson
```

## 测试

运行单元测试：

```bash
python3 -m unittest discover -s tests -p 'test_*.py'
```

## 说明与边界

- 这是“被动快照”工具，不保证主动获取账户的绝对实时值。
- 它记录的是本机最近一次从 Codex 日志中看到的服务端额度状态。
- 当前默认按 `Pro = 20x Plus` 处理；如果后续套餐变化，只需要改 `config.json` 里的 `plus_multiplier`。

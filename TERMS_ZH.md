[English](TERMS.md) | 简体中文

# 归档与使用边界

本仓库公开的是一套用于在 Windows 上协同运行多个编程智能体 CLI 的脚本、配置样例与笔记快照。仓库内全部内容均在 MIT 许可证下按现状提供。

## 适用范围与实测环境

[README_ZH.md](README_ZH.md) 与 [docs/WINDOWS_PITFALLS_ZH.md](docs/WINDOWS_PITFALLS_ZH.md) 中记录的版本号、命令行参数、钩子载荷和 Windows 行为，仅描述核对当时观察到的环境。编程智能体 CLI 经常在版本更新中调整参数、钩子协议和会话记录格式。这里不对其他操作系统、本机目录布局、客户端版本或后续更新作兼容性承诺。

## 运行风险与非安全沙箱声明

- 这些脚本不是安全沙箱。PreToolUse 钩子只能检查客户端上报的工具调用字段并按配置模式匹配。无头调用 `agy` 时会传入 `--dangerously-skip-permissions`，其 `--review` 模式只依赖提示词前缀约束（`"confinement": "prompt-only"`）。需要安全隔离边界时，请使用操作系统级隔离（独立账户、虚拟机或容器）。
- 仓库内包含会产生实际本地副作用的脚本：`reaper/agent_orphan_reaper.ps1` 会强制结束其判定为空闲孤儿的 Windows 进程树；`reaper/register_scheduled_task.ps1` 会注册 Windows 计划任务；`sync/platform_sync.py --apply-rules --yes` 会覆盖客户端规则文件；`lint/privacy_lint.py --install-hook` 会写入 `.git/hooks/pre-push`。
- 在对真实文件或运行中的进程执行任何脚本之前，请先阅读源码。先用 `-DryRun`、`--dry-run`、`--check` 或不带 `--yes` 的 `--apply-rules` 查看输出，再决定是否实际运行。使用者自行评估风险、做好备份并承担运行后果；离线单元测试通过不能代替对本机环境的核查。

## 支持与维护

本仓库不承诺受理 issue、功能请求、排错协助或售后支持，也没有固定的维护和更新排期。后续是否调整取决于个人需求与时间。

## 许可与第三方名称

- 本仓库中的原创脚本、测试和文档采用 MIT 许可证授权，详见 [LICENSE](LICENSE)。
- Antigravity、Claude Code、OpenAI Codex、Windows、PowerShell 等产品名称与商标归各自权利人所有。本仓库为独立整理，与上述厂商无隶属或官方合作关系。

公开前的脱敏范围与限制见[隐私与来源边界](docs/PRIVACY_ZH.md)。

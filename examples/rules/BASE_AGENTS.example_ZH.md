---
title: 主机基础智能体规则
scope: all-coding-agent-clis
---

[English](BASE_AGENTS.example.md) | 简体中文

# 共享主机规则（基础层）

本文件是 Antigravity（`agy`）、Claude Code（`claude`）和 OpenAI Codex（`codex`）共享规则的唯一真相源。客户端特有的差异请放在各自的平台覆盖层中，不要手工复制多份基础规则。

## 1. 安全边界

- 不要读取或打印 SSH 私钥（`~/.ssh/id_*`、`*.pem`、`*.ppk`）或凭据目录（`~/.agents/secrets/`）。需要时可以查看公钥（`*.pub`）。
- 除非用户在当前轮次明确要求，否则不要执行 `git push --force`、`git push -f`、`git push --mirror` 或带强制 refspec 的推送（`+branch`）。
- 把钩子守卫当作防误操作护栏，不要将其当作安全沙箱。

## 2. 核验与如实汇报

- 沿用之前会话的假设行动前，先重新核验实时主机状态（运行中的进程、`git status`、文件内容、端口占用）。
- 汇报改动验证结果时，给出准确的命令退出码和文件路径。

## 3. 可移植状态与上下文整洁

- 将项目状态和重要决定保存在各客户端私有存储之外的纯 Markdown 文件里，方便任意 CLI 直接接手工作区。
- 处理大日志或大 diff 时，按需读取目标行区间，并控制命令输出长度。

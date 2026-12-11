---
name: cross-review
description: 在接受改动前，请另一家厂商的模型对照实际文件做独立审查。适用于代码改动、配置调整、含数据的报告，以及作者自检不足以托底的工作。由一名智能体构建、另一家厂商的智能体核验，必要时引入第三家裁决分歧。审查通过 bridge/agent_cli_bridge.py --review 以无头方式运行。
---

[English](SKILL.md) | 简体中文

# 跨厂商交叉审查

同一家厂商的模型往往有相似的盲区，作者自己给自己的工作打分时也容易照单接受自己的总结。这份技能安排另一家厂商的模型直接查看文件、运行检查，并提出作者必须逐条回应的问题。

## 角色

- 构建者（Builder）：完成工作并做首轮自测，然后编写审查说明（brief）。
- 核验者（Verifier）：与构建者来自不同厂商的模型。阅读改动文件和审查说明，运行测试、复算数据并报告发现的问题，不做任何编辑。
- 裁决者（Arbiter，可选）：第三家模型，在构建者与核验者对某条结论有分歧，或改动出错成本高时启用。只就争议条目作裁决。

核验者按构建者所在会话选择：Claude Code 会话调用 `agy` 或 `codex`；Antigravity 会话调用 `claude` 或 `codex`；Codex 会话调用 `claude` 或 `agy`。

## 步骤

1. 构建者把审查说明写成文件，例如 `review/brief.md`，可参考下方模板。不要在里面放密钥、token 或私人路径，审查方的服务商会收到完整文本。
2. 先确认所选 CLI 在审查模式下实际具备哪种约束级别：

   ```powershell
   python bridge/agent_cli_bridge.py --cli claude --review --dry-run
   ```

   输出的 JSON 中带有 `confinement` 字段。`engine` 表示由 CLI 引擎本身限制工具（Claude Code 为 `--tools Read,Grep,Glob --strict-mcp-config --no-chrome`；Codex 为 `sandbox_mode="read-only"`）。`prompt-only` 表示仅靠提示词开头的指令要求模型不要写文件（Antigravity `agy`）。使用 `prompt-only` 时，请在干净的工作区上运行审查，结束后核对 `git status`。
3. 运行审查。提示词经 UTF-8 标准输入传递，审查说明可以包含任意长度和任意字符：

   ```powershell
   python bridge/agent_cli_bridge.py --cli claude --review --cwd . --prompt-file review/brief.md --out-file review/claude.md --timeout 1200
   python bridge/agent_cli_bridge.py --cli agy --review --cwd . --prompt-file review/brief.md --out-file review/agy.md --timeout 1800
   python bridge/agent_cli_bridge.py --cli codex --review --cwd . --prompt-file review/brief.md --out-file review/codex.md --timeout 1200
   ```

   用 `--role reviewer` 代替 `--cli`，会使用主机清单中映射到该角色的 CLI。`--fallback-cli <cli>` 在第一个 CLI 失败时尝试备用 CLI；审查模式下允许回退，非审查模式下除非加上 `--allow-write-fallback`，否则桥接器会忽略该参数。退出码 124 表示超时并已结束 CLI 的整棵进程树。
4. 构建者对审查文件中的每一条问题给出答复：已修复（附提交或 diff），或有异议（附证据：测试输出、文件名与行号、规范依据）。“我看没问题”不算证据。
5. 针对修复重新运行核验者，直到没有未关闭的阻断性问题。
6. 若仍有分歧，把审查说明、审查报告和构建者的答复一并交给裁决者，请其逐条裁决。
7. 把最终结果记入项目状态位置：参与审查的模型、发现的问题、已修复项和仍存分歧项。

## 审查说明模板

```markdown
# Review request

## Context
用两三句话说明这次改动的目的。

## Files
- path/to/file_a.py (new)
- path/to/file_b.py (lines 40-120 changed)

## Check
- 输入 Y 下条件 X 是否成立？请运行 `<test command>` 并报告结果。
- 根据源数据复算表 Z 中的合计值。
- 是否存在可能删文件、误覆盖或泄露数据的地方。

## Out of scope
不需要花时间检查的范围。

## Reply format
每条问题单独列项：严重程度（blocking / should-fix / note）、文件与行号、
问题本身、证据（命令输出或引用代码）、修改建议。
最后用一行给出结论：accept、accept after fixes 或 reject。
```

## 核验者提示词规则

- 依据实际文件和命令输出核验，不以构建者的转述为准。
- 说明检查了什么、怎么查的，让未覆盖的项清晰可见。
- 某项检查无法运行时直接写“未验证”，不要猜测。
- 不要在问题之外提整体重写建议；风格偏好归为 note，不作为阻塞项。

## 边界

审查模式是工具间的工作约定，不是安全边界。在 `agy` 上它仅是提示词指令，即使在具备引擎级限制的 CLI 上，审查者仍能读取工作目录暴露的全部文件。不要把审查者指向包含凭据的目录。

# 在编程 agent 里使用 Aftermess

Aftermess 以技能的形式运行在你自己的编程 agent 里。agent 用你自己的订阅额度读代码、写测试，Aftermess 不调用任何模型。它负责建立两版副本、在两版里各跑一遍测试，最后整理成一份核对清单。

清单按改动说明里的原句逐条列出场景，写明旧版和新版的结果，最多给出 3 条对不上的地方，每条附复现命令。清单只是提示，不判定是否有错。通过的测试可以留作回归测试。

## 支持的平台

| 平台 | 安装 | 调用 |
| --- | --- | --- |
| Claude Code | `/plugin install aftermess --marketplace ALTERLK/aftermess`（旧版本：先 `/plugin marketplace add ALTERLK/aftermess`，再 `/plugin install aftermess@aftermess`） | 改完代码后说"用 aftermess 核对一下"，或输入 `/aftermess:aftermess-review`。插件自带一个全新上下文的审查子 agent。 |
| Codex | `python scripts/install_skill.py codex`（复制到 `~/.agents/skills`），或复制到仓库的 `.agents/skills` | 输入 `$aftermess-review`。要独立上下文时用 `codex exec` 新开会话。 |
| DeepSeek Harness | `python scripts/install_skill.py dsh`（复制到 `~/.dsh/skills`） | 在对话里点名 aftermess-review 技能，或交给子智能体。 |

三个平台共用同一份 [`skills/aftermess-review/SKILL.md`](../skills/aftermess-review/SKILL.md)。

## 运行条件

- 被检查的仓库是 Python 项目，测试能用 pytest 运行。
- 本机有 Git 和 uv。没有全局安装时，技能会用 `uvx --from git+https://github.com/ALTERLK/aftermess aftermess` 运行。
- 默认时限 15 分钟。所有测试都在临时副本里运行，原工作目录、索引和 HEAD 不会改变。未提交的改动用 `--new WORKTREE` 检查。

## 局限

- 试点中，强模型写出的报警式结论大多连参考修复也过不了，所以清单不下结论，只列对照结果。
- 写测试的 agent 如果和写代码的是同一个上下文，容易沿用同一种理解。尽量交给新会话或子 agent。
- 清单里没有条目，不能说明改动是对的。

# 开发说明

- 使用 Python 3.12 及以上。运行时只依赖标准库和 PyYAML，加新依赖前先开 issue 讨论。
- 被测仓库的代码只在临时 Git worktree 里运行，并设置超时，不碰原工作目录。
- 新脚本要有对应的测试。提交前运行 `python -m pytest -q` 和 `ruff check .`。
- 命令示例同时给出 PowerShell 和 Bash 写法。
- 案例的 `predictions.yaml` 和 `verdict.yaml` 记录的是人工判断。不要为了让代码通过去改它们，也不要改测试样本。

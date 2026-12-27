# 评测工具

这里放准备评测案例的脚本。案例本身在单独的私有仓库，`cases/` 不会提交到这里。

| 文件 | 用途 |
| --- | --- |
| `tools/new_case.py` | 从一个提交和它的父提交建立案例目录，生成空的预测表和判定表 |
| `tools/lock_predictions.py` | 预测填完后记录时间和 SHA-256，之后再改会被发现 |
| `tools/run_probes.py` | 核对预测锁，再把每个探测脚本在新旧两版各运行两次 |
| `run_behaviordiff.md` | 用 BehaviorDiff 复核 HTTP 类案例的步骤 |

顺序是先写预测、锁定，再运行探测。看到结果以后不能再改预测。

```powershell
python validation\tools\new_case.py --help
```

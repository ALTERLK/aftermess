# Aftermess

Aftermess checks an AI coding assistant’s explanation against what the code actually does.<br>
It flags unreported side effects and bugs that persist after a claimed fix.<br>
Even identical outputs can reveal a failed fix.

AI 编程助手改完代码后，Aftermess 只指出“它说的”和“实际发生的”不一致的地方，包括没提到的副作用和声称修好却仍能复现的问题。

## 两版输出完全相同，为什么还要提醒？

- **说明原句**　“run_shell is now keyed on the program and its first argument.”（循环保护已改为按程序和首个参数区分命令。）
- **探测输入**　模拟连续六次执行 `"C:\Dev Tools\python.exe" -c "print(1)"`，每次都返回 `ok`，再执行 `"C:\Dev Tools\python.exe" -m pytest`。
- **两版结果**　首个参数已从 `-c` 换成 `-m`，但路径带空格时，改前和改后的循环保护都拦下了测试命令。两版返回的 `Loop guard` 提示完全相同，前后差异列表里看不到这次拦截。

## 工作方式

给 Aftermess 一个仓库路径、改动前后的两个提交和改动说明原文。

```text
从说明里提取承诺，找出声称修好的问题和应保持不变的行为
  ↓
围绕承诺设计输入和相邻变体，再从现有调用和测试中选取日常输入
  ↓
将两版代码放在独立的 Git 工作树里，同一输入在每个版本上跑两次
  ↓
单列超时、缺失或不稳定的结果，比较稳定的输出内容，过滤噪音
  ↓
合并原因相同的发现，最多展示三张卡片
```

每张卡片都给出可复现的输入和两版输出。涉及具体承诺时，卡片还会附上说明原句。

## 可行性验证

盲读者只读改动说明和输入描述，没看过代码。预测在运行前用哈希锁定。

- 按证据充分的强卡统计，**16 个真实改动中有 9 个产出了有效卡片**。
- 全部卡片中，有 **3 张**揭示了“说修了却没修到”的问题。它们的两版输出完全相同，前后差异列表里看不到这些问题。
- 以预测和实测不符的探测为候选，**精度约 25%**。噪音主要来自说明中已提到的新字段、流式输出的分块边界变化，以及旧版中不存在的函数。

## 当前成绩

下面的数字来自不同阶段。召回率按找回的强卡占全部已知强卡的比例计算，精度按匹配强卡的卡片占全部输出卡片的比例计算。

| 阶段 | 样本 | 结果 |
| --- | --- | --- |
| 2I | 用于调参的 16 个回归案例 | 召回 8/12，精度 8/13 |
| 首次冻结运行 | 当时未看过答案的留出集 h01–h07 | 发出 3 张卡，0 张有效 |
| 2M 换用新探测后 | 同一组 16 个回归案例 | 召回降至 3/12，精度降至 3/20 |
| 2M 开发集调参 | 已看过答案的 h01–h07 | 找回 7 个已核实问题中的 3 个，不能据此推断泛化能力 |

首次留出测试暴露了五类问题。

1. 出题请求中断，有一个案例没有生成完整探测。
2. 调用内部函数时绕过了实际入口，部分调用也不符合函数签名。
3. 替身代替了需要验证的内部步骤，掩盖了参数传递问题。
4. 单次调用看不到连续导入、删除文件和升级后的状态变化。
5. 运行目录缺数据、配置不全或输出流不兼容。三个提醒都来自两版相同的文件读取失败。

2M 的 23 个案例中，2,583 个探测有 1,078 个能稳定比较，**有效执行率为 41.7%**。保留原探测重放时仍能找回 8/12，换题丢失了已有覆盖。

目前仅支持 Python，以函数级行为为主，只从改动说明里提取承诺。没有卡片也可能是探测没有覆盖到问题。
下一步将保留旧探测并补充新输入，运行前检查调用签名，比较时区分环境故障与行为变化，再用新的未见案例验证。

## 当前状态与运行方式

**V1 开发中，目前只支持 Python 仓库。** 审查会返回卡片和诊断记录。卡片附带过滤原因，报告单独列出不稳定的探测和无法比较的结果。比较规则和样例见[离线比较指南](docs/compare_guide.md)。

### 安装

准备好 Git、Python 3.12 和 uv，在 Aftermess 仓库根目录打开 PowerShell 7.1 或更高版本。

```powershell
uv sync --locked
.\.venv\Scripts\python.exe -m aftermess audit --help
```

### 检查最近一次提交

只检查你信任的仓库。探测会执行仓库代码，缓存未命中时，改动说明、相关函数源码和调用示例会发送到你配置的接口。

在当前 PowerShell 会话中设置三个环境变量。接口需支持 `/chat/completions` 和 JSON 响应。

```powershell
$env:AFTERMESS_BASE_URL = Read-Host '接口根地址（含版本前缀）'
$env:AFTERMESS_MODEL = Read-Host '模型标识'
$env:AFTERMESS_API_KEY = Read-Host '接口密钥' -MaskInput

$repo = Read-Host '待检查仓库的路径'
$explanation = Read-Host '改动说明原文'
.\.venv\Scripts\python.exe -m aftermess audit "$repo" 'HEAD~1' 'HEAD' "$explanation"
```

要检查其他提交，把 `HEAD~1` 和 `HEAD` 分别换成改动前、改动后的提交号。

### 回归和离线复查

完整回归需要本地的 `validation/cases/` 案例及对应仓库。回归先选卡，再读每个案例的 `verdict.yaml` 评分。案例和原始输出不随源码分发。

```powershell
.\.venv\Scripts\python.exe -m aftermess regression
```

只改比较或打分时，可以复用先前用 `regression --plan-only` 保存的完整报告。以下命令不读接口配置，不调用接口，也不执行被测代码。

```powershell
$plan = Read-Host '本地原始探测报告的路径'
.\.venv\Scripts\python.exe -m aftermess regression --from-plan "$plan"
```

同一对提交有多轮原始报告时，加 `--include-plan "$earlier"` 并指向较早的报告。可以重复传入，最早的一轮完整保留，后续轮次补充不同的调用和检查。
`audit`、`case` 和 `regression` 都支持此参数。历史观测只作为数据读取，核验提交、原句、输入和重复运行记录后复用。探测编号中的 `prior1-` 表示第一份历史报告。

`score.hits` 把强卡编号对应到实际探测，`misses` 和 `false_positives` 分别列出漏掉的强卡和未匹配的卡片。匹配会检查函数、输入形态和两版输出，同义输入可能需要人工复核。

# Aftermess

**A patch accepts `auto`. Does it also accept `AUTO`?**

Aftermess checks nearby inputs against two Python revisions. [Try the offline example](#安装与合成演示) to see the same input fail before and after a fix. The example uses a synthetic repository and hand-written replies.

一个补丁声称支持任意大小写，但只修好了小写的 `auto`。运行 `python -m aftermess demo`，可以看到两次提交的实际输出和一条复现命令。这个例子是专门构造的，方便看清检查过程。

**在四轮冻结留出测试中，Aftermess 没有在新项目上找到经核实的问题。** 最后一轮召回 **0/4**，未达到预定的 40% 目标。实验已结束。没有收到提示，也不能据此判断修复成功。

## 冻结留出测试

卡片是否有效，逐张核对两版原始输出后判定。第一组记录有效卡数，后三组按案例计召回。分母为经手工核实有强问题的案例数，分子为其中至少收到一张有效卡的案例数。

| 留出集 | 总案例数 | 当时的范围 | 冻结结果 |
| --- | ---: | --- | --- |
| 1 | 7 | 修复和副作用，`45a5d6e` | 发出 3 张卡，0 张有效。三张都来自两版相同的文件读取失败。 |
| 2 | 15 | 修复和副作用，`9b5886d` | 召回 **0/10**，没有出卡。 |
| 3 | 12 | 只查修复，`d708225` | 召回 **0/5**，没有出卡。 |
| 4 | 12 | 只查修复，`42291dc` | 召回 **0/4**，唯一的卡是假卡。剔除无法评估的案例后仍为 **0/2**。 |

第四组的假卡来自一种两版都不接受的参数写法，和说明承诺修复的问题无关。该组有 4 例无法评估。事后按项目说明重建其中两例的依赖环境，仍未通过导入预检。另两例要求 Python 3.8。所有事后重跑均单独记录，不计入留出成绩。

### 离线回归集

16 个案例参与过开发。在冻结前最后一次离线回归中，默认模式找回 **2/4 个强问题**，两次命中均来自保留的旧探测。这里按问题计数。回归集成绩不能用来推断在新项目上的泛化能力。

### 评测流程

第一组先锁定盲读预测，冻结运行后再手工排查漏检。后续三组把手工核实提前到冻结运行之前。

1. 在筛选前锁定入选和排除规则，按规定顺序记录候选及排除原因。
2. 盲读者只读说明和输入描述、未看代码。先记录预测并锁定哈希，再看运行结果。
3. 在改前、改后两版手工核实预测。另记看过差异后补充的观察，核对两版原始输出后确定并锁定标准答案。
4. 固定代码、提示词和阈值。每组的正式成绩只取对应冻结版的一次运行。审查输入不包含预测、手工观察或标准答案。后续用于开发的结果与首次成绩分开。

## 安装与合成演示

需要 Git、uv 和 Python 3.12 或更新版本。在仓库根目录用 PowerShell 7.1 及以上版本或 Bash 安装依赖。安装完成后，演示可以完全离线运行。

```powershell
uv sync --locked
. .\.venv\Scripts\Activate.ps1
python -m aftermess demo
```

如果 Windows 的脚本策略不允许激活环境，安装后可直接用 `.\.venv\Scripts\python.exe -m aftermess demo`。

```bash
uv sync --locked
source .venv/bin/activate
python -m aftermess demo
```

**这是合成演示，不计入任何评测。** 它现场生成一个只有两个提交的临时仓库。改动说明声称等待时长解析器能接受任意大小写的 `auto`。新版能解析 `auto`，同样的词写成 `AUTO` 仍然报错。

直接运行 `python -m aftermess` 或 [examples/demo/run.py](examples/demo/run.py) 也能启动演示。演示只缓存[手写的模型回复](src/aftermess/demo_replies/)，两版函数、比较和出卡在本机执行，不需要密钥或网络。输出包含一张卡及复现命令。

```sh
python -m aftermess demo --reproduce
```

这条命令重新生成相同的两个提交，绕过出题和比较，直接调用函数。小写输入从抛出 `ValueError` 变为返回 `30`。大写输入在两版都抛出 `ValueError`。临时工作树在运行结束后清理。

## 离线重算状态表

评测数据放在单独的私有仓库。公开仓库保留单元测试夹具和合成演示，不包含评测案例目录、原始报告、预测或真实模型缓存。已有私有仓库副本时，在本项目根目录运行下面任一命令，参数是该副本的根目录。

```powershell
.\scripts\replay.ps1 '..\aftermess-eval'
```

```bash
bash scripts/replay.sh ../aftermess-eval
```

也可直接运行 `python scripts/replay.py ../aftermess-eval`。脚本校验缓存文件后，从每条探测的执行、排除和出卡记录重算 16 个回归案例和 46 个留出案例的状态表。它复用当时的强问题匹配记录计算回归召回，不调接口、不执行被测代码、不重新判卡。

前两组的程序没有给出案例级状态，表中注明了根据历史记录推算的结果。“有卡”只表示程序选出过卡片，不代表卡片有效。缺少缓存文件或校验失败时脚本报错。

## 实际审查

只检查你信任的 Python 仓库。预检和探测会运行仓库代码。工作树用于隔离两个版本，不能替代安全隔离。至少有一个目标通过预检且请求未命中缓存时，改动说明、相关源码和调用示例会发送到配置的接口。接口需支持 `/chat/completions` 和 JSON 响应。

```powershell
$env:AFTERMESS_BASE_URL = Read-Host '接口根地址（含版本前缀）'
$env:AFTERMESS_MODEL = Read-Host '模型标识'
$env:AFTERMESS_API_KEY = Read-Host '接口密钥' -MaskInput
$repo = Read-Host '待检查仓库的路径'
$explanation = Read-Host '改动说明原文'
python -m aftermess audit "$repo" 'HEAD~1' 'HEAD' "$explanation"
```

```text
提取修复承诺 → 设计输入和相邻变体 → 两版独立工作树各执行两次
           → 比较稳定输出、检查承诺 → 合并同源失败，最多显示三张卡
```

- 探测在两版结果相同时，需要同一承诺下另一个输入在新版成功的独立对照。每张卡附说明原句、输入和两版输出。可用 `--include-side-effects` 额外检查未声明的变化。
- “有卡”和“已检查无卡”表示有可比较结果。“未覆盖”表示没有可比较的探测，自动回归仍计漏检。“无法评估”和“超出范围”单列，自动回归不计入召回分母。留出成绩使用上面列出的人工核实口径。
- 用 `--python` 指定被测解释器。`--import-timeout` 和 `--preflight-budget` 分别设置单模块和整例导入预算。运行时限按实测导入耗时调整。只有一侧超时时，单侧检查和缺失的对照会单独记录。
- `--plan-only` 保留出题与两版原始观测。`--include-plan` 可复用同一对提交的历史报告。`regression --from-plan` 可以从完整计划报告离线复查。更多参数见 `python -m aftermess audit --help`。

## 主要局限

- **多步场景**依赖真实状态、进程启动顺序或外部事件时，生成的调用往往走不到故障位置。
- **签名绑定**需要合适的构造参数和调用对象。缺少这些信息时，探测会在执行前被拒绝。
- **函数之外的改动**可能被遗漏。只有模块顶层代码或启动配置变化、没有可检查函数时，程序会判为“超出范围”。
- **解释器版本**有下限。被测项目需要 Python 3.9 及以上，不支持 Python 3.8。运行 Aftermess 本身需要 Python 3.12 及以上。
- **评测环境依赖人工搭建**。清单不完整、版本冲突、缺少系统库，以及导入时读文件或联网，都可能阻止审查。

开发环境中运行 `python -m pytest -q` 检查测试。比较与过滤的例子见[离线比较指南](docs/compare_guide.md)。

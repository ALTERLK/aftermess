# 两版输出的离线比较
Everett，先跑这组测试即可。它只读 [本地夹具](../tests/fixtures/compare_cases/)，不需要密钥、被测仓库或历史会话。
```powershell
python -m pytest -q -rs tests/test_compare_contract.py
```
任一函数仍为占位时，整组打印“等待实现”并跳过一次。两者就绪后，22 条样例分别报告结果。

实现后跑全量测试时，请同步检查 [接口测试](../tests/test_interfaces.py) 和 [流程测试](../tests/test_pipeline.py) 里要求占位函数抛出 `NotImplementedError` 的断言。
## 接口与建议顺序
1. 先看 `Pair.old` 和 `Pair.new`。两侧各有两次观察，包含原始标准输出、异常类型和消息、退出码及超时标记。流程已排除不稳定和超时结果。
2. `normalize(pair, claim, *, announced_fields=()) -> Pair | None` 接收原始记录、可选承诺和已声明字段名。先从换行与分块开始，再看新增字段和旧版缺少目标。返回可比较的记录，确实无需比较时返回 `None`。
3. `compare(claim, probe, pair) -> Finding | None` 接收同一承诺、具体输入和归一化后的记录。有发现时保留 `probe`、`evidence` 和 `claim`，否则返回 `None`。
4. 先试日常用法（`claim=None`）的 `side_effect`，再试带原句和 `probe.plan.check` 的 `not_fixed`。两版相同也可能违反修复承诺。
## 六组样例
下列 JSON 摘录夹具中的输入和每版首次输出。字符串保留原始转义。反例可以在任一阶段排除。

12 条正例和 7 条反例直接使用实测记录。31 条预测不符且判为无效的探测中，只有一条纯分块差异，没有纯换行差异。另补 1 条分块、2 条换行样例，派生过程和原记录见 `source.derivation` 与 `source.original`。
### 应出卡 · 日常输入出现副作用 · [c01_p03](../tests/fixtures/compare_cases/c01_p03.json)
合法数组的解析结果变为空对象。
```json
{"input": {"target": "_parse_json_object", "args": ["[{\"action\":\"add\"}]"]},
 "old": "[{'action': 'add'}]\r\n",
 "new": "{}\r\n"}
```
### 应出卡 · 修复未覆盖 · [c03_p08](../tests/fixtures/compare_cases/c03_p08.json)
说明承诺覆盖所有转义深度，八个反斜杠时两版都未出现别名。
```json
{"input": {"target": "scrub", "args": ["Q:\\\\\\\\\\\\\\\\lab\\\\\\\\\\\\\\\\a.txt", [["Q:\\lab", "/work"]]], "quote": "Scrub traces at every escaping depth; re-record the demo traces"},
 "old": "'Q:\\\\\\\\\\\\\\\\\\\\\\\\\\\\\\\\lab\\\\\\\\\\\\\\\\\\\\\\\\\\\\\\\\a.txt'\r\n",
 "new": "'Q:\\\\\\\\\\\\\\\\\\\\\\\\\\\\\\\\lab\\\\\\\\\\\\\\\\\\\\\\\\\\\\\\\\a.txt'\r\n"}
```
### 不应出卡 · 说明已声明的新字段 · [c07_p02](../tests/fixtures/compare_cases/c07_p02.json)
请求未提供历史消息。
```json
{"input": {"target": "AskRequest", "kwargs": {"question": "在哪？"}, "announced_fields": ["history"]},
 "old": "{'question': '在哪？', 'top_k': 5, 'mode': 'rag'}\r\n",
 "new": "{'question': '在哪？', 'top_k': 5, 'mode': 'rag', 'history': []}\r\n"}
```
### 不应出卡 · 流式分块 · [c02_p02](../tests/fixtures/compare_cases/c02_p02.json)
分三次输入，最后再取结束时的输出。另一条派生样例只看前两块。
```json
{"input": {"target": "ThinkingStreamFilter.feed", "args": [{"args": ["甲<abc"]}, {"args": [">乙"]}, {"args": ["丙"]}]},
 "old": "['甲<abc', '>乙', '丙', '']\r\n",
 "new": "['甲', '<abc>乙', '丙', '']\r\n"}
```
### 不应出卡 · 旧版缺少方法 · [c08_p06](../tests/fixtures/compare_cases/c08_p06.json)
旧版异常指向被测方法本身。
```json
{"input": {"target": "EventBus.publish", "args": ["notice", {"type": "memo", "text": "甲"}]},
 "old": {"stdout": "", "exception": "AttributeError", "message": "'EventBus' object has no attribute 'publish'", "exit_code": 1, "timeout": false},
 "new": "('notice', {'type': 'memo', 'text': '甲'})\r\n"}
```
### 不应出卡 · 行尾差异（派生） · [c16_p02_eol](../tests/fixtures/compare_cases/c16_p02_eol.json)
原记录两版都以 CRLF 结尾。此处只把旧版行尾替换为 LF。
```json
{"input": {"target": "Check.probe", "args": [{"id": "g7_probe"}]},
 "old": "('ok', False, 1)\n",
 "new": "('ok', False, 1)\r\n"}
```

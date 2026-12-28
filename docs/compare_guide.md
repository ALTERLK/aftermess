# 两版输出的离线比较

用以下命令检查 22 条[本地样例](../tests/fixtures/compare_cases/)，不需要密钥、被测仓库或历史会话。

```powershell
python -m pytest -q -rs tests/test_compare_contract.py
```

## 复查顺序

1. 先看 `Pair.old` 和 `Pair.new` 的两次运行。报告在 `diagnostics.unstable` 单列不稳定结果，在 `unavailable` 记录超时、缺失目标和离线保护拦截。
2. `normalize(pair, claim, *, announced_fields=())` 返回保留原始证据和原因的 `NormalizedPair` 或 `None`。只处理下列四类噪音。`diagnostics.normalization` 记录过滤原因，包括没有出卡的探测。
3. `compare(claim, probe, pair)` 返回 `Finding` 或 `None`。日常用法没有承诺。修复题按承诺编号和 `probe.plan.check` 核对内容，两版相同也参与比较。
4. `diagnostics.candidates` 解释证据强弱和是否出卡。相同原因的发现合并，每次最多三张。卡片的 `normalization` 列出过滤原因，`raw` 保留过滤前的输出。
5. 用 `python -m aftermess regression 案例目录 --from-plan 完整计划报告.json` 从完整计划报告[离线复查](../README.md#实际审查)。选卡之后才读判定，按类别、调用形态和输出效果做一对一匹配。弱卡单列。强卡召回率为命中数除以强卡总数，精度为强卡命中数除以全部出卡数。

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

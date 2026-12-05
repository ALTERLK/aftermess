# 用 BehaviorDiff 复核 HTTP 案例

[PyPI 发行版 0.1.0](https://pypi.org/project/behaviordiff/0.1.0/) 需要 Python 3.12+。
[上游文档](https://github.com/abheeshtroy/BehaviorDiff#quick-start)提供两种方式。这里使用
两个已启动的 HTTP 服务，跳过容器编排。Python Web 应用可以使用这种方式。
它不能直接执行 `probes/*.py`。纯函数和命令行案例请用 `run_probes.py` 生成的
`baseline.txt`，不要把该文件当成 BehaviorDiff 的输出。

## 准备

先写预测、锁定并完成常规探测，之后再查看额外对比结果。以下 PowerShell 命令从
Aftermess 根目录运行。把 `sample` 换成实际案例名。工具安装在独立环境中。

```powershell
$caseDir = (Resolve-Path '.\validation\cases\sample').Path
Get-Content -LiteralPath "$caseDir\meta.yaml" -Encoding UTF8
.\.venv\Scripts\python.exe -m venv .local\bd
.\.local\bd\Scripts\python.exe -m pip install "behaviordiff==0.1.0"
.\.local\bd\Scripts\behaviordiff.exe --help
```

从 `meta.yaml` 读取 `repo`、`parent`、`commit`，替换下面三个值。使用两个新的临时
worktree。常规探测完成时，它自己的副本已经删除。

```powershell
$repo = 'REPO'
$parent = 'PARENT'
$commit = 'COMMIT'
$dir = Join-Path $PWD ".worktrees\bd-$([guid]::NewGuid())"
git -C $repo worktree add --detach "$dir\base" $parent
git -C $repo worktree add --detach "$dir\target" $commit
```

确认两次检出成功。按被测项目的启动说明，仅从这两个副本分别启动服务，示例端口
为 8001 和 8002。给启动和请求设置超时，使用独立但初始内容相同的测试数据。
不要连接生产服务。两个 URL 必须对应上述版本，命令行传入提交号不会切换正在运行的服务。

## 配置和运行

在案例目录创建 `behaviordiff.yaml`。按实际应用替换启动信息、健康检查和请求路径。
示例用一次 GET 表示一个输入。命令行会覆盖清单中的两个提交号。

```yaml
app:
  name: example
  start: python -m app
  port: 8000
  healthcheck: /health
compare:
  base_ref: PARENT
  target_ref: COMMIT
workflows:
  - name: read-item
    steps:
      - method: GET
        path: /items/1
```

0.1.0 默认在用户主目录的 `.behaviordiff/runs.db` 保存记录，可能包含响应正文。
下面仅在运行期间把主目录指向已忽略的案例目录。

```powershell
$originalProfile = $env:USERPROFILE
try {
    $env:USERPROFILE = $caseDir
    .\.local\bd\Scripts\behaviordiff.exe "$caseDir\behaviordiff.yaml" `
        --base-url http://127.0.0.1:8001 --target-url http://127.0.0.1:8002 `
        --base-ref $parent --target-ref $commit --json
} finally {
    $env:USERPROFILE = $originalProfile
}
```

查看 JSON 的 `findings` 和两侧证据。本地用两个模拟服务实测，响应正文中的
`value` 从 1 变成 2 时得到了一个 HTTP 差异，退出码为 1。若没有 JSON，检查错误输出。

无论对比是否成功，都先停止两个服务，再移除本次创建的副本。

```powershell
git -C $repo worktree remove "$dir\base"
git -C $repo worktree remove "$dir\target"
```

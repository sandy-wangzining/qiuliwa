# Windows / macOS 跨平台说明

这个 harness 要在公司里给不同的人用，两个平台都得能跑。下面是已知差异和处理方式。

## 一句话

代码里**没有平台分支、没有硬编码绝对路径、没有 `os.path.join` 拼路径**。
差异只在解释器安装和控制台编码两处，都处理过了。

## 安装

两个平台一样（`uv` 自己有 Windows / macOS 的构建）：

```bash
uv venv --python 3.12
uv pip install -e ".[dev]"
```

没装 uv 的话：

```bash
# macOS
python3.12 -m venv .venv && source .venv/bin/activate && pip install -e ".[dev]"

# Windows (PowerShell)
python -m venv .venv; .venv\Scripts\Activate.ps1; pip install -e ".[dev]"
```

`pyodps` / `pandas` / `dashscope` 在两边都有预编译轮子，不需要装编译器。

## 已知差异

### 1. 控制台编码（只在 CLI 交互模式有影响）

| | Windows | macOS |
|---|---|---|
| `sys.stdin.encoding` | **GBK**（简体中文系统） | UTF-8 |
| 终端里敲中文 | GBK 字节 | UTF-8 字节 |
| 管道/重定向送进来 | UTF-8 字节（`printf`、`cat`） | UTF-8 字节 |

Windows 上有冲突：终端给的是 GBK 字节，但管道给的是 UTF-8 字节。而 `sys.stdin`
默认按 GBK + `surrogateescape` 解码，管道送来的 UTF-8 字节会被解成**孤立代理字符**
（`\udc8b` 之类），再编码发给 LLM 时抛 `surrogates not allowed`——报错信息完全看不出
是编码问题。

`src/cli.py` 的处理是**只在非终端时改成 UTF-8**：

```python
if not sys.stdin.isatty():
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
```

终端里保持系统默认（Windows 上 GBK 是对的），管道/重定向按 UTF-8。macOS 上本来就
是 UTF-8，这一步是空操作，行为一致。

另外 `src/llm.py` 里有一道兜底：prompt 里出现孤立代理字符时给一句能看懂的报错，
而不是让 HTTP 客户端抛出 `surrogates not allowed`。

### 2. 文件读写

**所有文件读写都显式指定 `encoding="utf-8"`**，不依赖平台默认值。Windows 的默认
是 GBK，不指定的话中文 schema 文档写出来在 mac 上就是乱码。

### 3. 路径

- 全部走 `pathlib.Path`，没有字符串拼 `/` 或 `\`。
- 没有硬编码的盘符路径。DDL 目录这种可变的来源走 `--dir` 参数或环境变量
  `QIULIWA_DDL_DIR`，默认留空并给出提示。
- 测试全部用 pytest 的 `tmp_path`，不写死路径。

### 4. 进程管理

`run.py` 用 uvicorn 的 `timeout_graceful_shutdown` 来保证长连接（SSE）跑完再退出。
这段逻辑本身跨平台，但**外部编排不一样**：

| | Windows | macOS / Linux |
|---|---|---|
| 编排 | supervisor for Windows / NSSM / 计划任务 | supervisor / systemd / launchd |
| 发信号 | `taskkill` 或 supervisor 的 stopasgroup | `kill -TERM` |

部署时（还没做）要让编排层保证 SIGTERM 后的等待时长 ≥ uvicorn 的
`timeout_graceful_shutdown`，否则在途的 SSE 会被硬掐断，前端看到
`transfer closed with outstanding read data`。

### 5. 编辑器（PyCharm）

项目里带了共享运行配置（`.idea/runConfigurations/qiuliwa.xml`）——打开项目后在
运行配置下拉里选「qiuliwa」点绿三角即可，不用手配。

`.venv` 在项目根目录。想跳过解释器的手动点击：

```bash
python scripts/setup_pycharm.py          # 配好（先关掉 PyCharm）
python scripts/setup_pycharm.py --check  # 只看状态
```

脚本做两件事，因为 PyCharm 两边都要：
**全局**注册一个 SDK（`<配置目录>/options/jdk.table.xml`），
**项目级**写 `.idea/misc.xml` 按名字引用它。

Windows / macOS 的配置目录都会自动找，多个 PyCharm 版本都写一遍。
脚本是幂等的，可以反复跑；改全局文件前会备份成 `.xml.bak`。

> ⚠️ 跑之前必须关掉 PyCharm——它退出时会把内存里的配置写回磁盘，覆盖掉脚本的改动。

## 验证清单

在任何平台上，下面这些应该全过：

```bash
ruff check src tests scripts run.py  # 静态检查
python -m pytest -q                   # 使用本地数据和桩模型
python -m src.ossie --validate        # 模型校验，使用本地文件
python run.py                        # 启动网页服务
```

有几个测试会读 `knowledge/tables/schema_cache.json`（本地文件，已入库），
取数测试使用 SQLite fixture。网页需配置模型才能提问，可以用「2026-09-25 各产品的通话收入」验证。
[快速开始](../README.md#快速开始)

## 还没验证的

**这台机器是 Windows，macOS 上没实际跑过。** 上面这些是静态排查的结论——
没有平台分支、没有硬编码路径、编码都显式指定。真到 Mac 上首次运行时留意两点：

1. `playwright install chromium`（服务端出图用，可选依赖）在 macOS 上要单独装
2. `lark-oapi` 已装进 venv，但双向问答**默认是关的**：`.env` 里不设
   `QIULIWA_LARK_BOT_ENABLED=true` 的话，网页服务启动时只记一句
   `keyword=lark_bot_disabled` 然后跳过（见 `src/web.py::start_lark_bot`）。
   只想单独跑机器人则 `python -m src.lark`，它不看这个开关

如果跑出问题，多半在这两处。

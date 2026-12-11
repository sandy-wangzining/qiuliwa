"""表结构同步：DDL 解析和落盘。

这个模块以前一条测试都没有，而它做的是**最容易悄悄出错**的活：用正则从建表语句里
抠字段、类型、中文注释。抠错了不会报错，只会让知识库里的字段清单少一列或者注释错位
——而字段注释是"模型写得对不对"的能力上限，错了没人看得出来。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from src.models import ColumnSchema, PartitionSchema, TableSchema
from src.sync_schema import (
    collect_nodes,
    latest_partition_value,
    main,
    parse_ddl_file,
    parse_partition_spec,
    safe_filename,
    sync_from_ddl,
    write_cache,
    write_entities,
    write_etl,
)

DDL = """CREATE TABLE IF NOT EXISTS sitindw.dwd_demo_di (
    `id`         string        COMMENT '主键，注意：不是自增',
    amount       decimal(19,4) COMMENT '金额, 含税',
    tags         map<string,int> COMMENT '标签',
    created_at   string        COMMENT '创建时间'
)
COMMENT '示例表'
PARTITIONED BY (
    pt string COMMENT '分区（yyyyMMdd）'
)
STORED AS ALPHABET
"""


def test_解析_ddl_字段类型和注释(tmp_path):
    path = tmp_path / "dwd_demo_di.sql"
    path.write_text(DDL, encoding="utf-8")

    schema = parse_ddl_file(path)

    assert schema is not None
    assert schema.name == "sitindw.dwd_demo_di"
    assert schema.bare_name == "dwd_demo_di"
    assert schema.comment == "示例表"
    # 分区列也进 columns：pyodps 的 `schema.columns` 本来就含分区列，现网的
    # schema_cache.json 也是这个形状。两个源不一致的话，多表卡片的关联键（pt）
    # 会被判"这张表里不存在"。
    assert [c.name for c in schema.columns] == ["id", "amount", "tags", "created_at", "pt"]
    # 类型里的逗号和尖括号不能被行切分切坏：这是最容易错的一处
    assert schema.columns[1].type == "decimal(19,4)"
    assert schema.columns[2].type == "map<string,int>"
    # 注释里的逗号 / 冒号 / 括号要原样保留
    assert schema.columns[0].comment == "主键，注意：不是自增"
    assert schema.columns[1].comment == "金额, 含税"
    assert [p.name for p in schema.partitions] == ["pt"]
    assert schema.partition_key == "pt"


def test_解析不了的文件要报出来而不是静默丢掉(tmp_path):
    """跳过一个文件等于那张表连同它的字段清单一起消失——必须留痕。"""
    (tmp_path / "dwd_ok.sql").write_text(DDL, encoding="utf-8")
    (tmp_path / "dwd_broken.sql").write_text("这不是建表语句\n", encoding="utf-8")
    (tmp_path / "other_table.sql").write_text(
        DDL.replace("dwd_demo_di", "ods_other"), encoding="utf-8"
    )  # 表名不是 dim_/dwd_/dws_ 开头，不收（过滤看**表名**，不看文件名）

    cache, skipped = sync_from_ddl(tmp_path)

    # 缓存 key 用**裸表名**——和 odps 源、和现网的 schema_cache.json 一致。
    # 用 DDL 里的 `sitindw.xxx` 当 key 会让按裸名查表的地方（kb.table /
    # 完整性测试 / card_draft）全都找不到表。
    assert list(cache) == ["dwd_demo_di"]
    assert skipped == ["dwd_broken.sql"]


def test_ads_表不进知识库(tmp_path):
    """ADS / AL 是报表产物，口径为单张报表定制——知识库里不该出现它们。

    这条和 `src/guard.py` 的硬拦是一对：护栏拦"取"，这里拦"进"。
    """
    (tmp_path / "dwd_ok.sql").write_text(DDL, encoding="utf-8")
    (tmp_path / "ads_core_index_di.sql").write_text(
        DDL.replace("dwd_demo_di", "ads_core_index_di"), encoding="utf-8"
    )

    cache, _ = sync_from_ddl(tmp_path)

    assert list(cache) == ["dwd_demo_di"]


def test_临时备份表不进知识库(tmp_path):
    """`_bak_YYYYMMDD` 是改表前的临时备份，不是数仓模型。

    收进来会让 agent 把备份当正式表查；它通常没有字段注释，还会把
    「缺注释字段数」的告警淹没。
    """
    (tmp_path / "dwd_ok.sql").write_text(DDL, encoding="utf-8")
    (tmp_path / "dwd_bak.sql").write_text(
        DDL.replace("dwd_demo_di", "dwd_demo_di_bak_20261020"), encoding="utf-8"
    )

    cache, _ = sync_from_ddl(tmp_path)

    assert list(cache) == ["dwd_demo_di"]


def _pager(pages: list[tuple[list[dict], int]]):
    """按页返回的假接口，顺便记下被请求了哪些页。"""
    asked: list[int] = []

    def fetch(page: int):
        asked.append(page)
        index = page - 1
        return pages[index] if index < len(pages) else ([], 0)

    return fetch, asked


def test_节点列表要按页取完():
    """超过一页时不能只取第一页——少拉的节点是**静默**少的。

    ETL 是口径的权威来源，少一个节点就是少一份口径依据，而没有任何地方会报错。
    """
    page1 = [{"NodeName": f"n{i}"} for i in range(100)]
    page2 = [{"NodeName": f"m{i}"} for i in range(30)]
    fetch, asked = _pager([(page1, 130), (page2, 130)])

    nodes = collect_nodes(fetch)

    assert len(nodes) == 130
    assert asked == [1, 2], "第二页不满一页就停"


def test_节点列表只取需要的页():
    fetch, asked = _pager([([{"NodeName": "only"}], 1)])
    assert len(collect_nodes(fetch)) == 1
    assert asked == [1], "第一页就不满 100 个，不该再请求第二页"


def test_节点列表不会因为接口乱报总数而死循环():
    """接口报的总数如果不可信（比如永远返回 0 或比实际大），不能无限翻页。"""
    full_page = ([{"NodeName": f"x{i}"} for i in range(100)], 999999)
    fetch, asked = _pager([full_page] * 100)

    nodes = collect_nodes(fetch, max_pages=3)

    assert len(nodes) == 300
    assert asked == [1, 2, 3], "到 max_pages 就必须停"


def test_节点名里的路径分隔符不会毁掉整批落盘(tmp_path):
    """DataWorks 的节点名是人起的，`支付/订单合并` 这种名字真会出现。

    Windows 上 `/` 是路径分隔符：直接拿来当文件名会写到不存在的子目录，
    抛 FileNotFoundError，整批 ETL 一条都不落。
    """
    assert safe_filename("支付/订单合并") == "支付_订单合并"
    assert safe_filename("a:b*c?d") == "a_b_c_d"
    assert safe_filename("   ") == "node"
    assert safe_filename("...hidden") == "hidden"

    out = tmp_path / "etl"
    write_etl({"支付/订单合并": "select 1", "普通节点": "select 2"}, out, project="sitindw")

    files = sorted(p.name for p in out.glob("*.sql"))
    assert files == ["支付_订单合并.sql", "普通节点.sql"]
    # 原始节点名留在文件头里，改过的只是文件名
    assert (out / "支付_订单合并.sql").read_text(encoding="utf-8").startswith("-- 支付/订单合并")


# ---------------------------------------------------------------------------
# 多级分区：取第一级
# ---------------------------------------------------------------------------


class _分区:
    """pyodps 的分区对象：`name` 是整条路径，`partition_spec` 是逗号分隔的键值串。"""

    def __init__(self, name: str, partition_spec: str | None = None):
        self.name = name
        if partition_spec is not None:
            self.partition_spec = partition_spec


class _表:
    def __init__(self, name: str, partitions):
        self.name = name
        self.partitions = partitions


def test_分区串两种形态都认():
    """pyodps 各版本给的分区串不一样，两种都得认。"""
    assert parse_partition_spec("pt=20260925/hour=10") == {"pt": "20260925", "hour": "10"}
    # partition_spec 的值带引号
    assert parse_partition_spec("pt='20260925',hh='10'") == {"pt": "20260925", "hh": "10"}


def test_多级分区取的是第一级的最新值():
    """`pt=20260925/hour=10` 时 `split("=")[-1]` 拿到的是**小时**（10）。

    拿它去拼 `WHERE pt = '10'` 查到的是空分区——业务字典静默变成空表，
    比报错难查得多（表现是实体解析查不到词，而用户已经说过一遍了）。
    """
    table = _表(
        "dwd_ug_ad_data_di",
        [
            _分区("pt=20260924/hour=23"),
            _分区("pt=20260925/hour=10"),
        ],
    )

    assert latest_partition_value(table, "pt") == "20260925"


def test_逗号形态的多级分区也取第一级():
    """pyodps 的 `partition_spec` 是 `pt='20260925',hh='10'` 这种形态（值带引号）。"""
    table = _表(
        "dwd_ug_ad_data_di",
        [
            _分区("ignored", partition_spec="pt='20260924',hh='23'"),
            _分区("ignored", partition_spec="pt='20260925',hh='10'"),
        ],
    )

    assert latest_partition_value(table, "pt") == "20260925"


def test_单级分区照常取最新(tmp_path):
    """单级分区没被多级分区的改法带坏。"""
    table = _表("dim_pub_app_df", [_分区("pt=20260924"), _分区("pt=20260925")])

    assert latest_partition_value(table, "pt") == "20260925"


def test_表没有分区时报能照着做的错():
    """原来 `max()` 抛的是 `max() arg is an empty sequence`——看不出是哪张表、
    也不知道下一步该干什么。"""
    table = _表("dim_pub_app_df", [])

    with pytest.raises(RuntimeError) as e:
        latest_partition_value(table, "pt")

    assert "dim_pub_app_df" in str(e.value), "报错要说清是哪张表"
    assert "分区" in str(e.value)


# ---------------------------------------------------------------------------
# 写缓存：临时文件名不能固定
# ---------------------------------------------------------------------------


def _一张表(name: str = "dwd_demo_di") -> TableSchema:
    return TableSchema(
        name=name,
        columns=[ColumnSchema(name="pt", type="string")],
        partitions=[PartitionSchema(name="pt", type="string")],
    )


def test_临时文件名不固定_两个人同时同步不会互相踩(tmp_path, monkeypatch):
    """固定名 `.tmp` 时两个人会往同一个临时文件里写，replace 出来的
    schema_cache.json 是 A 的前半截 + B 的后半截——一份非法 JSON。

    而它在 **import 期**被读（web.py 构造 KnowledgeBase），坏了整个服务起不来。
    """
    written: list[str] = []
    real = Path.write_text

    def spy(self, data, *args, **kwargs):
        written.append(self.name)
        return real(self, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", spy)
    out = tmp_path / "schema_cache.json"

    write_cache({"dwd_demo_di": _一张表()}, out)
    write_cache({"dwd_other_di": _一张表("dwd_other_di")}, out)

    assert len(written) == 2
    assert written[0] != written[1], "两次同步写了同一个临时文件，并发跑就会互相踩"
    assert all(name.endswith(".tmp") for name in written)
    assert [p.name for p in tmp_path.iterdir()] == ["schema_cache.json"], "临时文件不许留下"


def test_写缓存失败时不留下半截(tmp_path, monkeypatch):
    """写坏了必须回滚到旧缓存：半截 JSON 会让服务在 import 期起不来。"""
    out = tmp_path / "schema_cache.json"
    out.write_text('{"_meta": {"tables": 0}}', encoding="utf-8")
    real = Path.write_text

    def boom(self, data, *args, **kwargs):
        if self != out:  # 只让临时文件写失败，模拟磁盘写满 / 中途被打断
            real(self, data[:10], *args, **kwargs)  # 半截内容已经落盘了
            raise OSError("No space left on device")
        return real(self, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", boom)

    with pytest.raises(OSError):
        write_cache({"dwd_demo_di": _一张表()}, out)

    assert out.read_text(encoding="utf-8") == '{"_meta": {"tables": 0}}', "旧缓存不能被半截盖掉"
    assert [p.name for p in tmp_path.iterdir()] == ["schema_cache.json"], "失败后临时文件要清掉"


# ---------------------------------------------------------------------------
# 业务字典：自由文本不能把 YAML 写坏
# ---------------------------------------------------------------------------


def test_渠道名里的特殊字符不会把字典写坏(tmp_path):
    """渠道名来自广告明细表的自由文本。`#` 会被当注释、`a: b` 会被读成嵌套映射、
    `[x]` 直接解析报错、`123` 会被读成数字——而实体解析是**精确匹配**，
    值错一点就查不出数据。解析路径与 kb.load_entities 一致（yaml.safe_load）。
    """
    entries = [
        {"key": "Facebook #1", "value": "Facebook #1"},
        {"key": "a: b", "value": "a: b"},
        {"key": "[x]", "value": "123"},
        {"key": "TikTok", "value": "TikTok", "platform": "no"},
    ]
    path = tmp_path / "channels.yaml"

    write_entities(entries, kind="channel", column="channel", path=path)

    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert raw["kind"] == "channel"
    assert raw["column"] == "channel"
    assert [(e["key"], e["value"]) for e in raw["entries"]] == [
        ("Facebook #1", "Facebook #1"),
        ("a: b", "a: b"),
        ("[x]", "123"),  # 数字形态不能被读成 int，EntityEntry.value 是 str
        ("TikTok", "TikTok"),
    ]
    assert raw["entries"][3]["platform"] == "no", "`no` 不能被 YAML 读成布尔"


def test_正常值保持裸标量_这份字典是给人看的(tmp_path):
    """全量套引号最省事，但这份文件是人读、人改的——普通渠道名别加引号。"""
    path = tmp_path / "channels.yaml"

    write_entities([{"key": "Facebook", "value": "Facebook"}], kind="channel", column="channel", path=path)

    text = path.read_text(encoding="utf-8")
    assert "  - key: Facebook\n" in text
    assert "    value: Facebook\n" in text


def test_注释里的括号不会吃掉后面的列(tmp_path):
    """列注释里带括号是常态（`comment '金额(不含税)'`）。

    只数括号字符的话，注释里那个 `)` 会被当成列的结束——**它后面所有列被静默丢掉**，
    而 `parse_ddl_file` 照样返回一个"成功"的 TableSchema：错得没有任何信号。
    字段清单直接进 prompt，模型只能照着残缺的清单猜。
    """
    path = tmp_path / "dwd_t.sql"
    # 注释里那个孤立的 `)` 就是杀招：**成对的括号不会触发**这个 bug（depth 会正常
    # 回到 0），所以用例必须用真实的"半个括号"——中文注释里写编号 `2)` 太常见了。
    path.write_text(
        "create table dwd_t (\n"
        "  id bigint comment '主键，见需求 2)',\n"
        "  name string comment '名称(不含税)',\n"
        "  amt decimal(19,4) comment '金额'\n"
        ")\n"
        "partitioned by (pt string)\n",
        encoding="utf-8",
    )

    schema = parse_ddl_file(path)

    assert schema is not None, "整份 DDL 都解析失败了"
    assert [c.name for c in schema.columns] == ["id", "name", "amt", "pt"], (
        f"列被注释里的括号吃掉了：{[c.name for c in schema.columns]}"
    )
    assert schema.columns[0].comment == "主键，见需求 2)"
    assert schema.columns[1].comment == "名称(不含税)"


def test_空缓存时拒绝覆盖已有缓存(tmp_path, capsys):
    """一次"目录选错了"的同步会把生产缓存清成 `{}`，而护栏的表白名单就来自它——
    服务随即对**所有**取数报「表 X 不在知识库中」，而排查方向完全错
    （没人会想到是同步工具干的）。这次同步的退出码还应该是非零。
    """
    out = tmp_path / "schema_cache.json"
    out.write_text('{"dwd_real": {"name": "dwd_real", "comment": "", "columns": []}}', encoding="utf-8")
    wrong_dir = tmp_path / "ddl"
    wrong_dir.mkdir()
    # 指到了 ETL 脚本目录：全是 insert ... select，没有 create table
    (wrong_dir / "dwd_something.sql").write_text("insert into t select 1;", encoding="utf-8")

    code = main(["--source", "ddl", "--dir", str(wrong_dir), "--out", str(out)])

    assert code == 1, "一张表都没解析出来却返回了成功"
    assert "dwd_real" in out.read_text(encoding="utf-8"), "已有缓存被清空了"
    assert "没有覆盖" in capsys.readouterr().err


def test_给了_force_才允许清空(tmp_path):
    """确有需要（重建知识库）时留一个明确的出口。"""
    out = tmp_path / "schema_cache.json"
    out.write_text('{"dwd_real": {"name": "dwd_real", "comment": "", "columns": []}}', encoding="utf-8")
    empty = tmp_path / "ddl"
    empty.mkdir()

    code = main(["--source", "ddl", "--dir", str(empty), "--out", str(out), "--force"])

    assert code == 0
    assert "dwd_real" not in out.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# DDL 解析：文件名不算数、注释不算数、约束不算列
# ---------------------------------------------------------------------------


def _建表(name: str, *columns: str) -> str:
    body = ",\n".join(f"  {c}" for c in columns)
    return f"create table {name} (\n{body}\n)\n"


def test_前缀过滤按表名而不是文件名(tmp_path):
    """文件名是"当年谁建的这份文件"，表名才是"这份 DDL 建了哪张表"。

    按文件名过滤两个方向都会错：`ads_report.sql` 里建的 dim 表被静默丢掉
    （该收的没收），`dwd_fake.sql` 里建的 ads 表被收进缓存（不该收的收了，
    而护栏的表白名单就来自这份缓存）。
    """
    (tmp_path / "ads_report.sql").write_text(
        _建表("dim_hidden", "id bigint comment '主键'"), encoding="utf-8"
    )
    (tmp_path / "dwd_fake.sql").write_text(
        _建表("ads_secret", "id bigint comment '主键'"), encoding="utf-8"
    )
    (tmp_path / "dwd_ok.sql").write_text(
        _建表("dwd_ok_di", "id bigint comment '主键'"), encoding="utf-8"
    )
    # Hive 允许逐段加反引号（`` `sitindw`.`dwd_x` ``），裸表名要先规范化再比前缀
    (tmp_path / "dwd_quoted.sql").write_text(
        _建表("`sitindw`.`dwd_quoted_di`", "id bigint comment '主键'"), encoding="utf-8"
    )

    cache, _ = sync_from_ddl(tmp_path)

    assert sorted(cache) == ["dim_hidden", "dwd_ok_di", "dwd_quoted_di"], (
        f"该收的没收 / 不该收的收了：{sorted(cache)}"
    )


def test_表级约束不会被当成列(tmp_path):
    """`primary key (id) disable novalidate` 切开后同样长得像"名字 类型"。

    以前它会变成一条名叫 primary、类型是 `key (id) disable novalidate` 的**假列**，
    写进 schema_cache.json 并进 prompt——字段清单是"模型写得对不对"的能力上限，
    多一条假列就是多一个让模型写错的机会。
    """
    path = tmp_path / "dwd_t.sql"
    path.write_text(
        "create table dwd_t (\n"
        "  id bigint comment '主键',\n"
        "  amount decimal(19,4) comment '金额',\n"
        "  primary key (id) disable novalidate\n"
        ")\n",
        encoding="utf-8",
    )

    schema = parse_ddl_file(path)

    assert schema is not None
    assert [c.name for c in schema.columns] == ["id", "amount"]


def test_没有注释的列照常收(tmp_path):
    """兜底分支本来就是给"没写 comment 的列"用的，排约束行不能顺手把它关了。"""
    path = tmp_path / "dwd_nc.sql"
    path.write_text(
        "create table dwd_nc (\n  id bigint,\n  amount double\n)\n", encoding="utf-8"
    )

    schema = parse_ddl_file(path)

    assert schema is not None
    assert [(c.name, c.type) for c in schema.columns] == [
        ("id", "bigint"),
        ("amount", "double"),
    ]


def test_注释掉的建表语句不会被解析(tmp_path):
    """文件里保留改表**之前**的旧 DDL（注释掉）是常见做法。

    以前 `_CREATE.search` 会命中注释里的那一段，解析出一张**列全空**的假表进缓存
    和白名单——而它看起来完全正常。
    """
    path = tmp_path / "dwd_hist.sql"
    path.write_text(
        "-- 改表前的旧定义，留着对账用：\n"
        "-- create table dwd_hist (\n"
        "--   old_col string comment '旧列'\n"
        "-- )\n"
        "create table dwd_hist (\n"
        "  id bigint comment '主键',\n"
        "  note string comment '这里有连字符 -- 但不是注释'\n"
        ")\n",
        encoding="utf-8",
    )

    schema = parse_ddl_file(path)

    assert schema is not None
    assert [c.name for c in schema.columns] == ["id", "note"], "命中了注释里的旧 DDL"
    assert schema.columns[1].comment == "这里有连字符 -- 但不是注释", (
        "字符串字面量里的 -- 被当成注释切掉了"
    )


def test_行尾注释不污染类型(tmp_path):
    """`id bigint, -- 主键` 会让 `_COLUMN` 整体失配、落到兜底分支：
    type 解析成 `bigint, -- 主键`、comment 变成空——错的字段清单进 prompt，
    模型照着它写出来的 SQL 直接语法错。
    """
    path = tmp_path / "dwd_inline.sql"
    path.write_text(
        "create table dwd_inline (\n"
        "  id bigint, -- 主键\n"
        "  amt decimal(19,4) comment '金额(不含税)' -- 含税口径见 wiki\n"
        ")\n",
        encoding="utf-8",
    )

    schema = parse_ddl_file(path)

    assert schema is not None
    assert [(c.name, c.type, c.comment) for c in schema.columns] == [
        ("id", "bigint", ""),
        ("amt", "decimal(19,4)", "金额(不含税)"),
    ]


def test_odps_没配_AK_时给一句人话(tmp_path, capsys, monkeypatch):
    """未设 AK 时 pyodps 抛的是裸 `KeyError: 'ALIYUN_AK_ID'`，main 里变成完整 traceback。

    这条路径恰恰是新维护者会跑的第一条命令，而真实含义只是"你的 .env 没填"。
    """
    import dotenv

    # 真实 .env 里可能已经有 AK，而这个用例要的就是"什么都没配"的状态
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: None)
    for key in ("ALIYUN_AK_ID", "ALIYUN_AK_SECRET"):
        monkeypatch.delenv(key, raising=False)

    code = main(
        [
            "--source",
            "odps",
            "--project",
            "sitindw",
            "--endpoint",
            "http://service.cn-shanghai.maxcompute.aliyun.com/api",
            "--out",
            str(tmp_path / "schema_cache.json"),
        ]
    )

    captured = capsys.readouterr()
    assert code == 1, "跑不起来要返回非零退出码"
    assert "ALIYUN_AK_ID" in captured.err, "要说清缺的是哪个键"
    assert ".env.example" in captured.err, "要给出下一步：照着 .env.example 填 .env"
    assert "Traceback" not in captured.err


def test_odps_连不上时也给一句人话(tmp_path, capsys, monkeypatch):
    """AK 配了但认证失败 / 网络不通，同样不该甩栈——真到了排查那一步，
    第一行的"同步失败：…"才是线索，四十行调用链不是。"""
    from src import sync_schema

    def boom(*args, **kwargs):
        raise ConnectionError("Connection timed out")

    monkeypatch.setattr(sync_schema, "sync_from_odps", boom)

    code = main(
        [
            "--source",
            "odps",
            "--project",
            "sitindw",
            "--endpoint",
            "http://service.cn-shanghai.maxcompute.aliyun.com/api",
            "--out",
            str(tmp_path / "schema_cache.json"),
        ]
    )

    captured = capsys.readouterr()
    assert code == 1
    assert "从 MaxCompute 同步失败" in captured.err
    assert "Connection timed out" in captured.err, "原始错因要留着"


def test_这个模块里的写文件都走原子写():
    """新加一处 `path.write_text(...)` 就红。

    直接写会留下**截断的文件**（Ctrl-C / OOM 中断时），后果按文件不同：
    缓存坏了服务起不来、`apps.yaml` 坏了所有带实体的取数全挂、DDL 截在行边界上
    会静默少几个字段。这四处以前只有 `write_cache` 做了原子写——同文件里、隔几十行
    就有一个正确实现，靠人记着是记不住的，钉在测试里。
    """
    from src import sync_schema

    source = Path(sync_schema.__file__).read_text(encoding="utf-8")
    # 唯一的例外是 `write_text_atomic` 自己写临时文件那一次
    offenders = [
        line.strip()
        for line in source.splitlines()
        if ".write_text(" in line and "tmp_path.write_text" not in line
    ]
    assert not offenders, f"这些写文件的地方绕过了 write_text_atomic：{offenders}"
    assert source.count("write_text_atomic(") >= 5, "原子写入口被谁撤掉了？"


def test_业务字典里的非法值不许落盘(tmp_path, caplog):
    """值里带单引号/换行就不写进字典——它会同时进提示词、护栏和代码拼的 SQL。

    现状词典里全是 slug 所以没暴露，但那是**运气**不是保证：值一旦带 `'`，SQL 字面量
    提前闭合，查出来的东西静默变样（真实事故形态：`'from haven'` 被改写）。同步这一层
    是唯一能挡住它的地方——护栏只看形状，拦不住"值本身带引号"。
    """
    import logging

    path = tmp_path / "apps.yaml"
    caplog.set_level(logging.WARNING, logger="src.sync_schema")
    write_entities(
        [
            {"key": "haven", "value": "haven"},
            {"key": "bad", "value": "x' OR '1'='1"},
            {"key": "multiline", "value": "a\nb"},
        ],
        kind="app",
        column="app_name",
        path=path,
    )
    text = path.read_text(encoding="utf-8")
    assert "haven" in text, "合法的那条要照写"
    assert "OR" not in text and "multiline" not in text, f"非法值被写进去了：{text}"
    assert "entity_value_rejected" in caplog.text, "跳过要留痕（别静默丢）"


def test_临时test与shadow表不进知识库(tmp_path):
    """生产里出现过 `_wf_test_YYYYMMDD` / `_wf_shadow_test_YYYYMMDD` 影子表。"""
    (tmp_path / "dwd_ok.sql").write_text(DDL, encoding="utf-8")
    for suffix in ("wf_test_20261207", "wf_shadow_test_20261207"):
        name = f"dws_demo_df_{suffix}"
        (tmp_path / f"{name}.sql").write_text(
            DDL.replace("dwd_demo_di", name), encoding="utf-8"
        )
    cache, _ = sync_from_ddl(tmp_path)
    assert list(cache) == ["dwd_demo_di"]


def test_任意段的test与bak表都不进知识库(tmp_path):
    """不仅带日期的影子表；`_test`/`_bak`/`_backup` 作为名字段出现也要排除。"""
    (tmp_path / "dwd_ok.sql").write_text(DDL, encoding="utf-8")
    for name in ("dws_demo_df_test", "dws_demo_df_bak", "dws_demo_df_backup_20260101"):
        (tmp_path / f"{name}.sql").write_text(
            DDL.replace("dwd_demo_di", name), encoding="utf-8"
        )
    cache, _ = sync_from_ddl(tmp_path)
    assert list(cache) == ["dwd_demo_di"]

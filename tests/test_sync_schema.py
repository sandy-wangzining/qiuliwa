"""表结构同步：DDL 解析和落盘。

这个模块以前一条测试都没有，而它做的是**最容易悄悄出错**的活：用正则从建表语句里
抠字段、类型、中文注释。抠错了不会报错，只会让知识库里的字段清单少一列或者注释错位
——而字段注释是"模型写得对不对"的能力上限，错了没人看得出来。
"""

from __future__ import annotations

from src.sync_schema import (
    collect_nodes,
    parse_ddl_file,
    safe_filename,
    sync_from_ddl,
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
    (tmp_path / "other_table.sql").write_text(DDL, encoding="utf-8")  # 前缀不符，直接不收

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

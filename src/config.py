"""配置。敏感项一律走环境变量，代码里不留默认值（见 .env.example）。"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent
KB_DIR = ROOT / "knowledge"
ENTITIES_DIR = ROOT / "entities"
OSSIE_MODEL_PATH = ROOT / "ossie" / "sitin.yaml"
MCS_MODEL_PATH = ROOT / "mcs" / "sitin.osi.yaml"
STATIC_DIR = ROOT / "static"
OUTPUT_DIR = ROOT / "output"

# .env 同时灌进进程环境：AK/SK 这类要被第三方库（pyodps）直接读的键，
# 光让 pydantic 读到不够。与 siyu 家族的 ANALYST_ENV_FILE 是同一个取舍。
load_dotenv(ROOT / ".env")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ROOT / ".env",
        env_prefix="QIULIWA_",
        extra="ignore",
    )

    # ---- LLM ----
    llm_provider: str = "openai"  # anthropic | openai（兼容端点）
    llm_base_url: str = ""
    llm_api_key: str = ""
    model_sql: str = ""  # 查询参数、旧入口 SQL 生成和 agent 路由
    model_parse: str = ""  # 意图解析，可小模型
    model_interpret: str = ""  # 解读，可小模型
    # 出图 option（数据 → ECharts JSON），留空时依次使用 model_interpret、model_sql。
    model_chart: str = ""
    # 显式限制单次请求超时与网络重试，避免沿用 SDK 默认的十分钟超时。
    # 整轮取数会进一步按剩余预算缩短超时，重试也受同一个截止时间约束。
    llm_timeout_seconds: int = Field(default=120, gt=0)
    llm_max_retries: int = Field(default=2, ge=0)

    # ---- 数据源 ----
    # 取值必须在这里就挡住。以前是裸 str，写错（比如 `QIULIWA_DATASOURCE=odps2`）
    # 能一路加载成功，错误推迟到 build_datasource() 才抛——那已经是服务/流程跑到
    # 中途了。改成枚举后，load_settings() 那句人话报错能把它覆盖住。
    datasource: Literal["fixture", "odps"] = "fixture"
    fixture_dir: str = str(ROOT / "tests" / "fixtures")
    ossie_model_path: Path = OSSIE_MODEL_PATH
    mcs_model_path: Path = MCS_MODEL_PATH

    # ---- 入口兼容 ----
    # **一个 release 的逃生门**，默认关闭。关闭时 CLI / 飞书 / 旧 `/api/ask`
    # 和网页一样走受限参数编译：模型自行加的筛选、分组会被 `compile_sql` 拒绝，
    # 不再静默交付另一个问题的数。设 1 后这三条入口回到"模型直接写 SQL"的旧路径。
    # 网页 `/api/query` 始终走编译路径，不受这个开关影响；`generate.generate_sql`
    # 与旧路径代码全部保留，本开关只切换入口传入的 `structured`。
    legacy_sql: bool = False

    @field_validator("ossie_model_path", mode="before")
    @classmethod
    def _empty_ossie_model_path_means_default(cls, value: object) -> object:
        return OSSIE_MODEL_PATH if value is None or not str(value).strip() else value

    @field_validator("mcs_model_path", mode="before")
    @classmethod
    def _empty_mcs_model_path_means_default(cls, value: object) -> object:
        return MCS_MODEL_PATH if value is None or not str(value).strip() else value

    # ---- 链路参数 ----
    max_sql_retry: int = 3  # 取数内部 generate→guard→execute 的硬上限
    # **快路径**：像"要一个数"的问题直连取数工具，跳过循环的路由轮与收尾轮。
    # 那两次模型往返都不产出任何数字（路由只为在两个工具里挑一个，收尾那句
    # "已完成"会被直接丢掉），实测一问从 6 次调用降到 4 次。
    # 判定拿不准的问题（像问结构、像问归因、上一轮是归因）仍然走循环。
    # 关掉它就回到"每一问都先问一次模型"的老行为。
    fast_path: bool = True
    # agent 循环的四层预算（各自独立触发，见 src/harness/budget.py）。
    # 以前只有步数可配，另外三层写死在 Budget 的默认值里——线上想放宽/收紧
    # 只能改代码。
    max_agent_steps: int = 8  # 模型的 think 轮数上限
    max_tool_calls_per_tool: int = 4  # 同一个工具在一轮里最多被调几次
    max_agent_seconds: float = Field(default=300.0, gt=0)  # 整轮的墙钟上限（秒）
    max_dialogue_tokens: int = 60_000  # 整轮的上下文估算上限（按字符数估，见 budget.py）
    max_chart_retry: int = 3  # option JSON 解析失败重试
    # 归因那一轮「同一个工具最多调几次」：模型要自己决定查哪些切片，
    # 默认的 4 次连「按卡片声明的每个维度各看一次」都不够（思语那边是 50 次）。
    # 整轮的墙钟仍由 max_agent_seconds 管——归因现在是循环里多次调用，
    # 不再是「一次工具调用内部跑完整套」，所以不需要另设墙钟。
    attribution_tool_calls: int = 12
    row_limit: int = 10000  # 结果集行数上限
    # 单次 MaxCompute 查询的墙钟上限。超时会**主动停掉 MC 侧实例**——按扫描量计费，
    # 客户端放弃了它照样跑照样计费，而且挂着的查询一直占着工作线程。
    odps_query_timeout_seconds: int = 900
    # 执行前的成本硬门控：预估扫描量超过这个字节数时，MaxCompute 直接拒绝执行
    # （对应 `odps.sql.metering.value.max`），**且不产生费用**。
    #
    # **默认 50GB**。它是"兜底"，不是"精确控制"：正常取数有护栏强制分区裁剪，
    # 单日查询通常远在 1GB 以内；而它要挡的是"某一环失效导致扫了整张历史表"
    # ——那一次就是几百 GB 到 TB，按扫描量计费，是这套系统最贵的一种失败。
    # 它也是护栏之外**唯一**的成本防线：护栏是文本启发式，不是 SQL 解析器。
    #
    # 正常的大区间查询被挡住时，报错是明确的（不是静默给错数），调大或设 0 关掉即可；
    # 想设得贴合实际，先用 `COST SQL` 观察几天真实扫描量再收窄。
    odps_max_scan_bytes: int = 50 * 1024**3  # 50 GiB
    # 分区未产出时回退的天数（0 = 不回退，直接提示数据未产出）
    partition_fallback_days: int = 1

    # ---- 飞书 ----
    lark_app_id: str = ""
    lark_app_secret: str = ""
    lark_mode: str = "ws"  # ws | http
    # 双向问答（在飞书里提问、机器人回卡片）**默认关**。
    #
    # 关掉的理由很实际：卡片里的数字/表格/图片不方便选中复制，而日常要把数字粘进
    # 文档或群聊时，网页上选中复制更顺手。所以改成"网页为主、要推的时候点转发"。
    # 注意：那个「转发到飞书」按钮**还没接**（`src/lark.py::share_card` 已就绪，
    # 缺前端按钮和后端路由），所以现在要把结果推到飞书只有手工复制。
    # 想恢复"在飞书里直接问"，把它设成 true 即可（通知不受这个开关影响）；
    # 只想跑一次机器人则用 `python -m src.lark`，它不看这个开关。
    lark_bot_enabled: bool = False
    # 自定义机器人 webhook。**跟机器人应用不是一回事**：这个只出不进，
    # 用来把"没录入的指标"推给维护者，不需要 App 凭证。
    lark_webhook: str = ""
    # 没有 webhook 时，改用机器人应用主动发（走 App ID/Secret）。
    # 这里填收件人，类型由下面那个字段决定：open_id / user_id / email / chat_id。
    # 用 open_id 最稳；email 不用查通讯录，只要有 im:message 权限就能发。
    lark_notify_to: str = ""
    lark_notify_id_type: str = "open_id"

    # ---- 服务 ----
    # 默认只绑本机。以前默认 0.0.0.0 = 把"全公司都能连"当成默认值，而这个服务
    # 的接口默认是要鉴权的（见 web.py 的 require_token）——安全默认应该是**关**。
    # 要开放给他人：设 QIULIWA_HOST=0.0.0.0 **并且**设 QIULIWA_API_TOKEN。
    host: str = "127.0.0.1"
    port: int = 18050
    # 访问令牌。**非空即开启鉴权**：所有需要保护的 /api 接口都要求请求头
    # `X-QIULIWA-Token`（`?token=` 作为手测兜底）与它相等；留空时只放行本机来源
    # （本机来源判定见 web.py::require_token）。多人使用时分配不同的 api_tokens，
    # 再把 host 显式改成 0.0.0.0。
    api_token: str = ""
    # 个人账号到令牌的映射；旧 api_token 继续对应原单人账号。
    api_tokens: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _unique_access_tokens(self) -> Settings:
        if any(
            not name.strip() or name != name.strip() or len(name) > 128
            or not token.strip() or token != token.strip()
            for name, token in self.api_tokens.items()
        ):
            raise ValueError("个人访问账号和令牌不能为空，账号最多 128 个字符")
        tokens = list(self.api_tokens.values()) + ([self.api_token] if self.api_token else [])
        if len(tokens) != len(set(tokens)):
            raise ValueError("每个账号必须使用不同的访问令牌")
        return self
    # 每个账号图表目录内历史产物的保留上限（最新的 N 个 `*.html`；0 = 不清理）。
    # 每次取数会写一个 HTML，不设上限会只增不减。清理后老的 html_url 会 404，属预期。
    output_keep: int = 500
    # 本地数据目录（历史对话 history.db、缺口台账 gaps.db）。
    # 单独抽成配置是为了**测试隔离**：跑冒烟/联调时把它指到临时目录，
    # 就不会往使用者的真实历史里写测试问答（踩过）。
    data_dir: Path = ROOT / "data"

    @field_validator("data_dir", mode="before")
    @classmethod
    def _empty_data_dir_means_default(cls, value: object) -> object:
        """`.env` 里写 `QIULIWA_DATA_DIR=`（留空）时用默认目录。

        不留这个校验的话，空字符串会被解析成 `Path(".")`——历史和台账就写到
        当前工作目录去了，比"没配"危险得多（看不见、还会散落一地）。
        """
        if value is None or str(value).strip() == "":
            return ROOT / "data"
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()


def load_settings() -> Settings:
    """入口（命令行 / 服务）用的配置加载：把 pydantic 的报错换成人话。

    `.env` 里把值留空（"我以为留空 = 用默认值"）是最常见的写法，pydantic 会直接甩一段
    ValidationError 栈——用户看到四十行调用链，而真正要改的只是 `.env` 里那一行。

    只报字段名和原因，**不回显取值**：值可能是密钥，而报错会进终端历史/日志。
    """
    from pydantic import ValidationError

    try:
        return get_settings()
    except ValidationError as e:
        lines = []
        for err in e.errors():
            field = ".".join(str(part) for part in err.get("loc", ()))
            lines.append(f"  QIULIWA_{field.upper()}：{err.get('msg', '')}")
        raise SystemExit(
            "配置有问题，起不来：\n"
            + "\n".join(lines)
            + "\n改 .env 里对应的键。注意：留空不等于用默认值，要默认值就把那一行删掉。"
        ) from e

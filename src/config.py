"""配置。敏感项一律走环境变量，代码里不留默认值（见 .env.example）。"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent
KB_DIR = ROOT / "knowledge"
TABLES_DIR = KB_DIR / "tables"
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
    model_sql: str = ""  # 生成 SQL，必须旗舰模型
    model_parse: str = ""  # 意图解析，可小模型
    model_interpret: str = ""  # 解读，可小模型
    # 单次请求的超时与 SDK 层重试。**必须显式传**：SDK 默认超时是 10 分钟，
    # 网关卡住时一个请求能把工作线程占住十分钟，而 loop 的墙钟预算只在
    # "两次 think 之间"检查，拦不住正在飞的那一次调用。
    # 最坏情况 ≈ (1 + 重试) × 超时 = 6 分钟/次调用，嫌慢就把超时调小。
    llm_timeout_seconds: int = 120
    llm_max_retries: int = 2

    # ---- 数据源 ----
    datasource: str = "fixture"  # fixture | odps
    fixture_dir: str = str(ROOT / "tests" / "fixtures")

    # ---- 链路参数 ----
    max_sql_retry: int = 3  # 取数内部 generate→guard→execute 的硬上限
    # agent 循环的四层预算（各自独立触发，见 src/harness/budget.py）。
    # 以前只有步数可配，另外三层写死在 Budget 的默认值里——线上想放宽/收紧
    # 只能改代码。
    max_agent_steps: int = 8  # 模型的 think 轮数上限
    max_tool_calls_per_tool: int = 4  # 同一个工具在一轮里最多被调几次
    max_agent_seconds: float = 300.0  # 整轮的墙钟上限（秒）
    max_dialogue_tokens: int = 60_000  # 整轮的上下文估算上限（按字符数估，见 budget.py）
    max_chart_retry: int = 3  # option JSON 解析失败重试
    # 归因（"为什么跌"）的两个上限。**必须显式设**：agent 循环的墙钟预算只在两次
    # think 之间检查，而归因是在**一次工具调用内部**跑完的，那层拦不住它。
    # 条数上限对应"一次归因最多查几条 SQL"（正常卡片是 2 + 2×可拆维度数）；
    # 墙钟上限对应 MaxCompute 按扫描量计费——客户端放弃了它照样跑照样计费。
    attribution_max_queries: int = 20
    attribution_deadline_seconds: float = 180.0
    row_limit: int = 10000  # 结果集行数上限
    # 单次 MaxCompute 查询的墙钟上限。超时会**主动停掉 MC 侧实例**——按扫描量计费，
    # 客户端放弃了它照样跑照样计费，而且挂着的查询一直占着工作线程。
    odps_query_timeout_seconds: int = 900
    # 执行前的成本硬门控：预估扫描量超过这个字节数时，MaxCompute 直接拒绝执行
    # （对应 `odps.sql.metering.value.max`）。**默认 0 = 不限**——不设默认上限，
    # 免得把正常查询挡掉；要用就显式配，例如 50GB = 53687091200。
    odps_max_scan_bytes: int = 0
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
    host: str = "0.0.0.0"
    port: int = 18050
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

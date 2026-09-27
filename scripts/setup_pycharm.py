"""在 PyCharm 里给这个项目配好解释器（项目级 + 全局 SDK 注册）。

为什么写脚本而不是手写 XML：PyCharm 的 SDK 注册表在**全局配置**里
（`<配置目录>/options/jdk.table.xml`），项目里的 `.idea/misc.xml` 只能按**名字**引用它。
所以两边都要写，而且顺序和格式都不能错。脚本可以反复跑（幂等）。

**跑之前请关掉 PyCharm**——它退出时会把内存里的配置写回磁盘，覆盖掉这里的改动。

用法：
    python scripts/setup_pycharm.py            # 配好
    python scripts/setup_pycharm.py --check    # 只看当前状态，不改

Windows / macOS 都支持，会自动找配置目录。
"""

from __future__ import annotations

import argparse
import platform
import re
import sys
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
VENV_PYTHON = (
    HERE / ".venv" / ("Scripts/python.exe" if platform.system() == "Windows" else "bin/python")
)
VENV_SITE = HERE / ".venv" / ("Lib/site-packages" if platform.system() == "Windows" else "lib")


def find_pycharm_config_dirs() -> list[Path]:
    """找所有 PyCharm 版本的配置目录。多版本都写上，免得升级后失效。"""
    home = Path.home()
    system = platform.system()
    if system == "Windows":
        roots = [home / "AppData/Roaming/JetBrains"]
    elif system == "Darwin":
        roots = [home / "Library/Application Support/JetBrains"]
    else:
        roots = [home / ".config/JetBrains"]

    found: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        for item in root.iterdir():
            if item.is_dir() and re.match(r"PyCharm\d", item.name):
                found.append(item)
    return sorted(found)


def venv_base_python() -> Path:
    """从 pyvenv.cfg 读基础解释器目录（venv 的标准库里那部分要指向它）。"""
    cfg = HERE / ".venv" / "pyvenv.cfg"
    if not cfg.exists():
        raise SystemExit(f"没找到 {cfg}——先在项目根目录跑 uv venv --python 3.12")
    for line in cfg.read_text(encoding="utf-8").splitlines():
        if line.startswith("home"):
            return Path(line.split("=", 1)[1].strip())
    raise SystemExit("pyvenv.cfg 里没有 home 字段")


def python_version() -> str:
    v = sys.version_info
    return f"Python {v.major}.{v.minor}.{v.micro}"


def sdk_name() -> str:
    return f"{python_version()} ({HERE.name})"


def build_sdk_xml(base: Path) -> str:
    """生成一条 SDK 注册项。格式照抄 PyCharm 自己写出来的样子。"""
    base_url = base.as_posix()
    venv_url = (HERE / ".venv").as_posix()
    site_url = VENV_SITE.as_posix()
    roots = [
        f"{base_url}/DLLs",
        f"{base_url}/Lib",
        base_url,
        venv_url,
        site_url,
        "file://$APPLICATION_HOME_DIR$/plugins/python-ce/helpers/typeshed/stdlib",
        "file://$APPLICATION_HOME_DIR$/plugins/python-ce/helpers/typeshed/stubs/setuptools",
    ]
    class_path = "\n".join(
        f'            <root url="{r if r.startswith("file://") else "file://" + r}" type="simple" />'
        for r in roots
    )
    return (
        '    <jdk version="2">\n'
        f'      <name value="{sdk_name()}" />\n'
        '      <type value="Python SDK" />\n'
        f'      <version value="{python_version()}" />\n'
        f'      <homePath value="{VENV_PYTHON.as_posix()}" />\n'
        "      <roots>\n"
        "        <classPath>\n"
        '          <root type="composite">\n'
        f"{class_path}\n"
        "          </root>\n"
        "        </classPath>\n"
        "        <sourcePath>\n"
        '          <root type="composite" />\n'
        "        </sourcePath>\n"
        "      </roots>\n"
        f'      <additional ASSOCIATED_PROJECT_PATH="{HERE.as_posix()}" '
        f'SDK_UUID="{uuid.uuid4()}">\n'
        '        <setting name="FLAVOR_ID" value="VirtualEnvSdkFlavor" />\n'
        '        <setting name="FLAVOR_DATA" value="{}" />\n'
        "      </additional>\n"
        "    </jdk>"
    )


def register_sdk(config_dir: Path, base: Path, *, check: bool) -> str:
    table = config_dir / "options" / "jdk.table.xml"
    table.parent.mkdir(parents=True, exist_ok=True)
    if not table.exists():
        text = (
            '<?xml version="1.0" encoding="UTF-8"?>\n<application>\n'
            '  <component name="ProjectJdkTable">\n  </component>\n</application>\n'
        )
    else:
        text = table.read_text(encoding="utf-8")

    name = sdk_name()
    if f'<name value="{name}" />' in text:
        return f"已存在，跳过：{config_dir.name}"

    if check:
        return f"需要注册：{config_dir.name}"

    # 备份一次（不覆盖已有的备份，保留最初的原始状态）
    backup = table.with_suffix(".xml.bak")
    if table.exists() and not backup.exists():
        backup.write_text(text, encoding="utf-8")

    entry = build_sdk_xml(base)
    if "<component name=\"ProjectJdkTable\">" not in text:
        raise SystemExit(f"{table} 结构不认识，没找到 ProjectJdkTable")
    text = text.replace(
        '  <component name="ProjectJdkTable">',
        '  <component name="ProjectJdkTable">\n' + entry,
        1,
    )
    table.write_text(text, encoding="utf-8")
    return f"已注册：{config_dir.name}"


def write_project_files(*, check: bool) -> list[str]:
    idea = HERE / ".idea"
    name = sdk_name()
    files = {
        "misc.xml": (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<project version="4">\n'
            '  <component name="ProjectRootManager" version="2" '
            f'project-jdk-name="{name}" project-jdk-type="Python SDK" />\n'
            "</project>\n"
        ),
        "modules.xml": (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<project version="4">\n'
            '  <component name="ProjectModuleManager">\n'
            "    <modules>\n"
            f'      <module fileurl="file://$PROJECT_DIR$/.idea/{HERE.name}.iml" '
            f'filepath="$PROJECT_DIR$/.idea/{HERE.name}.iml" />\n'
            "    </modules>\n"
            "  </component>\n"
            "</project>\n"
        ),
        f"{HERE.name}.iml": (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<module type="PYTHON_MODULE" version="4">\n'
            '  <component name="NewModuleRootManager">\n'
            '    <content url="file://$MODULE_DIR$">\n'
            '      <excludeFolder url="file://$MODULE_DIR$/.venv" />\n'
            '      <excludeFolder url="file://$MODULE_DIR$/output" />\n'
            '      <excludeFolder url="file://$MODULE_DIR$/knowledge/tables/etl" />\n'
            "    </content>\n"
            f'    <orderEntry type="jdk" jdkName="{name}" jdkType="Python SDK" />\n'
            '    <orderEntry type="sourceFolder" forTests="false" />\n'
            "  </component>\n"
            "</module>\n"
        ),
    }
    written: list[str] = []
    for filename, content in files.items():
        path = idea / filename
        if path.exists() and path.read_text(encoding="utf-8") == content:
            continue
        written.append(filename)
        if not check:
            idea.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="给 qiuliwa 配 PyCharm 解释器")
    parser.add_argument("--check", action="store_true", help="只看状态，不修改")
    args = parser.parse_args(argv)

    if not VENV_PYTHON.exists():
        print(f"找不到解释器：{VENV_PYTHON}", file=sys.stderr)
        print("先在项目根目录跑：uv venv --python 3.12 && uv pip install -e \".[dev]\"", file=sys.stderr)
        return 1

    base = venv_base_python()
    print(f"解释器   {VENV_PYTHON}")
    print(f"基础环境 {base}")
    print(f"SDK 名字 {sdk_name()}")
    print()

    dirs = find_pycharm_config_dirs()
    if not dirs:
        print("没找到 PyCharm 配置目录——装过 PyCharm 吗？", file=sys.stderr)
        return 1
    for config_dir in dirs:
        print(" ", register_sdk(config_dir, base, check=args.check))

    changed = write_project_files(check=args.check)
    if changed:
        print(f"  项目配置 {'需要更新' if args.check else '已写入'}：{', '.join(changed)}")
    else:
        print("  项目配置已是最新")

    if not args.check:
        print()
        print("下一步：如果刚才 PyCharm 开着，请**重启它**——它退出时会覆盖全局配置。")
        print("重启后还没生效的话，再跑一次这个脚本（脚本是幂等的）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

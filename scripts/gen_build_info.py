"""生成 app/build_info.py：写入版本号与 GitHub 仓库。

版本来源：环境变量 BUILD_VERSION（CI 用 tag），否则 0.0.0-dev。
仓库来源：环境变量 GITHUB_REPOSITORY，否则解析 git origin 地址。
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _repo_from_git() -> str:
    try:
        url = subprocess.check_output(
            ["git", "remote", "get-url", "origin"],
            cwd=ROOT,
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return ""
    m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?$", url)
    return m.group(1) if m else ""


def main() -> None:
    version = (os.environ.get("BUILD_VERSION") or "0.0.0-dev").strip()
    if version[:1] in ("v", "V"):
        version = version[1:]
    if not re.fullmatch(r"[0-9A-Za-z.+-]+", version):
        raise SystemExit(f"invalid BUILD_VERSION: {version!r}")

    repo = (os.environ.get("GITHUB_REPOSITORY") or _repo_from_git()).strip()
    if repo and not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise SystemExit(f"invalid repository: {repo!r}")

    out = ROOT / "app" / "build_info.py"
    out.write_text(
        '"""构建信息，由 scripts/gen_build_info.py 生成，请勿手工编辑。"""\n'
        f'APP_VERSION = "{version}"\n'
        f'GITHUB_REPO = "{repo}"\n',
        encoding="utf-8",
    )
    print(f"build_info: version={version} repo={repo or '(none)'}")


if __name__ == "__main__":
    main()

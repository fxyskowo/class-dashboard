"""程序版本与发布仓库。构建时由 scripts/gen_build_info.py 生成 build_info.py。"""
from __future__ import annotations

try:
    from .build_info import APP_VERSION, GITHUB_REPO
except ImportError:  # 源码运行 / 未生成构建信息
    APP_VERSION = "0.0.0-dev"
    GITHUB_REPO = ""

CURRENT_VERSION = APP_VERSION

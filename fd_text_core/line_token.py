"""线侧门 K 票校验（本线 text-core）——薄适配层，实现与安全面在 `fd-line-auth`。

历史上这里是一份实现，全系七条线各存一份、靠文件头注维持一致。现在唯一的实现
是 `fd_line_auth`；本模块只注入本线的配置（线名与 `FD_TEXT_CORE_` 环境变量前缀），
并保留调用方与测试用到的模块级名字。
"""

from __future__ import annotations

from fd_line_auth import (
    MAX_TTL_SECONDS,
    LineTokenIdentity,
    LineTokenRejected,
    LineTokenSettings,
    env_names,
    verify_line_token,
)
from fd_line_auth import settings_from_env as _settings_from_env

__all__ = [
    "ENV_ISSUER",
    "ENV_JWKS_URI",
    "ENV_LINE",
    "ENV_PEM",
    "MAX_TTL_SECONDS",
    "LineTokenIdentity",
    "LineTokenRejected",
    "LineTokenSettings",
    "settings_from_env",
    "verify_line_token",
]

LINE_NAME = 'text-core'

_NAMES = env_names('FD_TEXT_CORE')
ENV_ISSUER = _NAMES["issuer"]
ENV_LINE = _NAMES["line"]
ENV_PEM = _NAMES["pem"]
ENV_JWKS_URI = _NAMES["jwks_uri"]


def settings_from_env(env: dict[str, str] | None = None) -> LineTokenSettings:
    return _settings_from_env(env, prefix='FD_TEXT_CORE', default_line=LINE_NAME)

"""Desktop monitoring runs as one ordinary user, including across exec."""

import os
import sys


def require_session_user():
    real, effective, saved = os.getresuid()
    if not real or real != effective or real != saved:
        print("请以普通用户运行天空洞察。需要授权的服务操作由系统单独确认。", file=sys.stderr)
        raise SystemExit(1)

"""使用本机 sub-auto-router 的非交互执行器（单次内存过滤剔除 kimi 并关闭告警）。"""

from __future__ import annotations

from dataclasses import replace
import json
import sys

from sub_auto_router.config import load_config  # type: ignore[import-not-found]
from sub_auto_router.models import AlertsConfig  # type: ignore[import-not-found]
from sub_auto_router.runner import run_profile  # type: ignore[import-not-found]
from sub_auto_router.state import StateStore  # type: ignore[import-not-found]


def main() -> int:
    config = load_config()
    medium = config.profiles["medium"]
    filtered = replace(medium, candidates=[c for c in medium.candidates if c.provider != "kimi"])
    scoped = replace(config, profiles={"medium": filtered}, alerts=AlertsConfig())
    result = run_profile(
        "medium",
        (),
        scoped,
        StateStore(),
        prompt=sys.stdin.read(),
        timeout=115,
        max_retries=2,
    )
    attempt = result.attempts[-1] if result.attempts else None
    print(
        json.dumps(
            {
                "provider": attempt.provider if attempt else None,
                "model": attempt.model if attempt else None,
                "returncode": result.returncode,
                "output": result.stdout if result.returncode == 0 else "",
                "attempts": [
                    {"provider": a.provider, "model": a.model, "returncode": a.returncode}
                    for a in result.attempts
                ],
            },
            ensure_ascii=False,
        )
    )
    return int(result.returncode)


if __name__ == "__main__":
    raise SystemExit(main())

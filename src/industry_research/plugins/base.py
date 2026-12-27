"""采集插件抽象基类与软降级执行包装。"""

from __future__ import annotations

from abc import ABC, abstractmethod
import threading
from typing import Any

from ..core.contracts import ResearchSubject, SourceResult, VALID_SOURCE_STATUSES


class CollectorPlugin(ABC):
    """所有数据源采集插件统一继承的基类。"""

    name: str = "base"

    @abstractmethod
    def collect(self, subject: ResearchSubject) -> SourceResult:
        """采集并返回标准 SourceResult。"""


def safe_collect(
    plugin: CollectorPlugin,
    subject: ResearchSubject,
    timeout: float | None = None,
) -> SourceResult:
    """安全调用采集插件：任何异常或超时均转为 degraded，绝不抛断流水线。"""
    source_name = getattr(plugin, "name", "unknown")

    if timeout is None or timeout <= 0:
        try:
            result = plugin.collect(subject)
        except Exception as exc:  # noqa: BLE001 — 软降级边界必须兜底全部异常
            return SourceResult(
                source=source_name,
                status="degraded",
                reason=f"exception:{type(exc).__name__}",
            )
    else:
        holder: dict[str, Any] = {}

        def _target() -> None:
            try:
                holder["result"] = plugin.collect(subject)
            except Exception as exc:  # noqa: BLE001 — 软降级边界必须兜底全部异常
                holder["error"] = exc

        worker = threading.Thread(target=_target, daemon=True)
        worker.start()
        worker.join(timeout=timeout)
        if worker.is_alive():
            return SourceResult(
                source=source_name,
                status="degraded",
                reason="timeout",
            )
        if "error" in holder:
            return SourceResult(
                source=source_name,
                status="degraded",
                reason=f"exception:{type(holder['error']).__name__}",
            )
        result = holder.get("result")

    if not isinstance(result, SourceResult) or result.status not in VALID_SOURCE_STATUSES:
        return SourceResult(
            source=source_name,
            status="degraded",
            reason="invalid_plugin_result",
        )
    return result

"""独立本地推理封装（仅通过 sub-auto-router medium 配置执行，剔除 kimi）。"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Callable

LOG = logging.getLogger(__name__)

ModelRunner = Callable[[str], str]

DEFAULT_SUB_ROUTER_PYTHON = Path.home() / ".local/share/sub-auto-router/current/.venv/bin/python"
DEFAULT_RUNNER_SCRIPT = Path(__file__).with_name("_sub_router_runner.py")
DEFAULT_TIMEOUT_SECONDS = 370


class SubRouterClient:
    """调用本地 sub-auto-router 独立子进程完成文本生成。"""

    def __init__(
        self,
        python_path: Path | str | None = None,
        script_path: Path | str | None = None,
        timeout: int = DEFAULT_TIMEOUT_SECONDS,
        runner: ModelRunner | None = None,
    ) -> None:
        configured_python = os.environ.get("INDUSTRY_RESEARCH_ROUTER_PYTHON")
        self.python_path = Path(python_path or configured_python or DEFAULT_SUB_ROUTER_PYTHON).expanduser()
        self.script_path = Path(script_path) if script_path is not None else DEFAULT_RUNNER_SCRIPT
        self.timeout = timeout
        self._runner = runner

    def generate(self, prompt: str) -> str:
        if not prompt.strip():
            raise ValueError("推理 Prompt 不能为空")
        if self._runner is not None:
            output = self._runner(prompt)
            if not isinstance(output, str) or not output.strip():
                raise RuntimeError("自定义推理 runner 返回空内容")
            return output.strip()

        with tempfile.TemporaryDirectory() as directory:
            proc = subprocess.run(
                [str(self.python_path), str(self.script_path)],
                input=prompt,
                text=True,
                capture_output=True,
                timeout=self.timeout,
                cwd=directory,
                check=False,
            )
        try:
            response = json.loads(proc.stdout)
        except ValueError:
            LOG.warning("medium runner failed exit=%s", proc.returncode)
            raise RuntimeError("medium runner unavailable") from None

        attempts = response.get("attempts", [])
        LOG.info("medium attempts=%s", attempts)
        if (
            proc.returncode == 0
            and response.get("provider") != "kimi"
            and isinstance(response.get("output"), str)
            and response["output"].strip()
        ):
            return response["output"].strip()
        raise RuntimeError("medium inference failed")


def generate_text(prompt: str, runner: ModelRunner | None = None) -> str:
    """便捷函数：使用默认 SubRouterClient 或注入的 mock runner 生成报告。"""
    return SubRouterClient(runner=runner).generate(prompt)

"""Shared test helpers and mock OpenAI completion builders."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace
from typing import Any

from PIL import Image

ORIGIN = "http://127.0.0.1:18785"
MUT_HEADERS = {"Origin": ORIGIN, "X-Relic": "1"}


def make_png_bytes(color: tuple[int, int, int] = (30, 180, 140)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (24, 24), color).save(buf, format="PNG")
    return buf.getvalue()


def fake_tool_resp(name: str, args_dict: dict[str, Any]) -> Any:
    call = SimpleNamespace(
        type="function",
        function=SimpleNamespace(name=name, arguments=json.dumps(args_dict, ensure_ascii=False)),
    )
    msg = SimpleNamespace(content="", tool_calls=[call])
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


def fake_text_resp(text: str) -> Any:
    msg = SimpleNamespace(content=text, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

"""读取 DSH v4 会话（流式 zstd 多帧）。"""
from pathlib import Path

import zstandard as zstd


def read(path) -> bytes:
    with open(path, "rb") as f:
        dctx = zstd.ZstdDecompressor()
        with dctx.stream_reader(f) as r:
            return r.read()

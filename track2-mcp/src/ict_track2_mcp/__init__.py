"""引用回查 MCP 服务（AgentArts / 赛题 2）。"""

from .lookup import (
    Chunk,
    Corpus,
    FastQuoteVerifier,
    fast_verify_quote,
    format_verify_result,
    get_fast_verifier,
)

__all__ = [
    "Chunk",
    "Corpus",
    "FastQuoteVerifier",
    "fast_verify_quote",
    "format_verify_result",
    "get_fast_verifier",
]
__version__ = "0.1.0"

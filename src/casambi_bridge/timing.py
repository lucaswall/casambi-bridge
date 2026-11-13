from __future__ import annotations

_U32 = 0xFFFFFFFF


def elapsed(now: int, last: int, interval: int) -> bool:
    """Masked: right across the 32-bit ms rollover (~49.7 days), where now >= last + interval stalls."""
    return (now - last) & _U32 >= interval & _U32

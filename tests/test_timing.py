from __future__ import annotations

from casambi_bridge.timing import elapsed

U32 = 0xFFFFFFFF


# The rollover case is why this helper exists: once now has wrapped past U32 it is numerically below
# last, and (now >= last + interval) stalls the loop for ~49.7 days. The masks reproduce the
# firmware's wrapped uint32 sums.
def test_survives_rollover() -> None:
    assert not elapsed(499, 0, 500)
    assert elapsed(500, 0, 500)

    last = U32 - 100
    assert not elapsed((last + 99) & U32, last, 500)
    assert elapsed((last + 500) & U32, last, 500)

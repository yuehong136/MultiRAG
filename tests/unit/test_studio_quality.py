import pytest

from api.media.studio_protocol import StudioError
from api.media.studio_quality import FRAME, Signal, measure, signal


def test_inspection_flags_reference_exact_frames_and_never_scores_identity() -> None:
    rgb = b"".join(bytes([v]) * FRAME for v in (90, 90, 255, 90, 90, 0, 0))
    result = measure(signal(rgb), 8, False)
    assert result["curve"] == [90, 90, 255, 90, 90, 0, 0]
    assert {row["kind"] for row in result["flags"]} == {"black", "white", "length", "flash"}
    assert {"kind": "flash", "at": 2, "end": 3} in result["flags"]
    assert {"kind": "black", "at": 5, "end": 7} in result["flags"]
    assert set(result) == {"frames", "expected", "flags", "curve"}


def test_holds_and_normal_ramps_do_not_report_motion_artifacts() -> None:
    frames = [Signal(120, 38, 0.0)] * 48
    assert not measure(frames, 48, False)["flags"]
    assert measure(frames, 48, True)["flags"] == [{"kind": "freeze", "at": 0, "end": 48}]
    assert not measure([Signal(i, 22, 1.3) for i in range(40, 180)], 140, True)["flags"]
    assert measure([Signal(120, 30, 0.0), Signal(42, 22, 94.0)], 2, True)["flags"] == [{"kind": "jump", "at": 1, "end": 2}]
    assert measure([Signal(108, 0, 0.0)], 1, False)["flags"] == [{"kind": "flat", "at": 0, "end": 1}]
    with pytest.raises(StudioError):
        signal(b"short")
    with pytest.raises(StudioError):
        measure([], 0, False)

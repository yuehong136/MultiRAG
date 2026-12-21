"""Preview conflicts must remain stable between requests; applying a resolution never bypasses edit policy."""

from copy import deepcopy

import pytest

from api.media.studio_compare import difference, join_cuts
from api.media.studio_protocol import Board, Clip, Cut, Layer, Shot, StudioError

A, B, C, S, L, M = [f"{i:032x}" for i in range(6)]


def reel() -> Cut:
    return Cut(shots=[Shot(id=S, title="Sail")], clips=[Clip(id=id_, shot_id=S, frames=48) for id_ in (A, B, C)], board=Board(layers=[Layer(id=L, kind="rect"), Layer(id=M, kind="rect")]))


def test_clip_deletion_plus_edit_is_one_explicit_choice() -> None:
    base, ours, theirs = reel(), reel(), reel()
    del theirs.clips[1]
    ours.clips[1].frames = 10
    initial = deepcopy(ours)
    doc, choices = join_cuts(base, ours, theirs, {})
    assert not doc and [f["key"] for f in choices] == ["clips"]
    for side, expected in (("current", ours), ("incoming", theirs)):
        result, again = join_cuts(base, ours, theirs, {"clips": "current" if side == "current" else "incoming"})
        assert result == expected and choices == again
    with pytest.raises(StudioError, match="merge_changed"):
        join_cuts(base, ours, theirs, {"clips/" + A: "incoming"})
    assert initial == ours


def test_reordering_and_changing_other_item_keep_both_edits() -> None:
    base, ours, theirs = reel(), reel(), reel()
    ours.clips.reverse()
    theirs.clips[0].frames = 72
    theirs.board.layers.reverse()
    result, choices = join_cuts(base, ours, theirs, {})
    assert result and not choices and result.clips[-1].id == A and result.clips[-1].frames == 72
    layers = difference(ours, result, "board")
    assert layers["board"] and layers["layers"] == 2
    timing = difference(ours, result, "review")["items"]
    assert len(timing) == 1 and timing[0]["flags"] == ["frames"]


def test_join_enforces_resolved_positions_including_a_lock_added_after_fork() -> None:
    base, ours, theirs = reel(), reel(), reel()
    ours.clips[2].locked = True
    theirs.clips[1].frames += 1
    with pytest.raises(StudioError, match="placement_locked"):
        join_cuts(base, ours, theirs, {})


def test_order_and_field_decisions_are_independent() -> None:
    base, ours, theirs = reel(), reel(), reel()
    ours.clips.reverse()
    theirs.clips = [*theirs.clips[1:], theirs.clips[0]]
    ours.clips[2].frames += 12
    theirs.clips[2].frames += 24
    path = "clips/" + A
    doc, first = join_cuts(base, ours, theirs, {"clips/order": "incoming"})
    assert doc is None and {v["key"] for v in first} == {path, "clips/order"}
    result, again = join_cuts(base, ours, theirs, {path: "incoming", "clips/order": "current"})
    assert result and [v.id for v in result.clips] == [C, B, A] and result.clips[-1].frames == 72 and first == again


def test_only_divergent_shot_fields_need_a_choice() -> None:
    base, ours, theirs = reel(), reel(), reel()
    ours.shots[0].title = "Wide"
    ours.shots[0].scene = "Pier"
    theirs.shots[0].title = "Sunrise"
    theirs.shots[0].note = "Light from the right"
    doc, choices = join_cuts(base, ours, theirs, {})
    path = "shots/" + S + "/title"
    assert doc is None and choices == [{"key": path, "base": "Sail", "current": "Wide", "incoming": "Sunrise"}]
    with pytest.raises(StudioError, match="merge_changed"):
        join_cuts(base, ours, theirs, {"shots/" + S: "current"})
    merged, again = join_cuts(base, ours, theirs, {path: "current"})
    assert merged and choices == again and merged.shots[0] == Shot(id=S, title="Wide", scene="Pier", note="Light from the right")
    assert not ours.shots[0].note and not theirs.shots[0].scene
    theirs.shots[0].scene = "Bay"
    other = path.removesuffix("title") + "scene"
    result, conflicts = join_cuts(base, ours, theirs, {path: "incoming", other: "current"})
    assert [row["key"] for row in conflicts] == [path, other]
    assert result and result.shots[0] == Shot(id=S, title="Sunrise", scene="Pier", note="Light from the right")

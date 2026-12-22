import json

import pytest
from pydantic import ValidationError

from api.skills.knowledge_rules import Check, Fragment, MethodDraft, review_key


def sample() -> MethodDraft:
    rule = Check(source=Fragment(document="d" * 32, chunk="private:01", digest="a" * 64), instruction="片名最多六字", kind="max_chars", value="6", basis="direct")
    return MethodDraft(
        title="星引片名", trigger="片名", exclude="字幕", inputs="角色与道具", deliverable="一行片名", checks=[rule], eligible="请给岚设计片名", example="星引", unrelated="只翻译片名字幕"
    )


def test_rehearsal_verifies_rules_and_negative_control() -> None:
    d = sample()
    assert d.test() == {"positive": True, "negative": True, "checks": [True], "passed": True}
    for values in [{"unrelated": d.eligible}, {"eligible": "翻译字幕"}, {"example": "星引之岚踏破苍穹"}, {"exclude": "片名"}]:
        assert not d.model_copy(update=values).test()["passed"]
    c = d.checks[0]
    assert c.accepts("é" * 6) and c.accepts("e\u0301" * 6)
    assert not c.model_copy(update={"kind": "max_lines", "value": "1"}).accepts("岚\n星仪")
    assert c.model_copy(update={"kind": "include", "value": "Lan"}).accepts("ＬＡＮ")
    assert not c.model_copy(update={"kind": "exclude", "value": "Lan"}).accepts("lan")
    for value in ["０", "0", "-1", "20.0", "999"]:
        with pytest.raises(ValidationError):
            Check.model_validate({**c.model_dump(), "value": value})


def test_receipt_binds_examples_without_disclosing_them() -> None:
    d = sample()
    prompt = json.dumps(d.context("1"), ensure_ascii=False)
    assert "片名最多六字" in prompt
    assert all(t not in prompt for t in ("private:01", "d" * 32, "a" * 64, d.eligible, d.unrelated))
    key = review_key({}, "g1", d)
    assert key != review_key({}, "g2", d)
    assert key != review_key({"owner": 1}, "g1", d)
    assert key != review_key({}, "g1", d.model_copy(update={"example": "举起星仪"}))


def test_local_word_is_checked_but_never_interpolated_into_host_guidance() -> None:
    from api.skills.schemas import SkillError

    d = sample()
    c = d.checks[0].model_copy(update={"kind": "private_exclude", "value": "Lan-01", "instruction": "Keep the project code private"})
    private = d.model_copy(update={"checks": [c]})
    assert private.test()["passed"]
    assert not c.accepts("请输入 Ｌａｎ-01")
    assert "lan-01" not in json.dumps(private.context("1")).lower()
    assert review_key({}, "a", private) != review_key({}, "a", private.model_copy(update={"checks": [c.model_copy(update={"value": "Lan-02"})]}))
    for leak in ({"title": "ＬＡＮ-01"}, {"inputs": "lan-01"}, {"checks": [c, c.model_copy(update={"kind": "include"})]}):
        with pytest.raises(SkillError) as problem:
            private.model_copy(update=leak).instructions()
        assert problem.value.code == "METHOD_PRIVATE_VALUE"

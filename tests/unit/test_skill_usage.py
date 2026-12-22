import pytest
from pydantic import ValidationError

from api.skills.schemas import SkillError
from api.skills.usage import GUIDANCE_RULE, Address, Inspect, Search, checked_context, guidance_rules, permits_implicit, readable, relevance


@pytest.mark.parametrize("path", ["../SKILL.md", "references/../secret.txt", "scripts/call.py", "assets/upload.png", "references/a\u0000.md", "references//why.txt"])
def test_only_named_text_references(path: str) -> None:
    with pytest.raises(ValidationError):
        Inspect(address=Address(provider="assets", space_id="a" * 32, skill_id="b" * 32), files=[path], host="chat")


def test_bounds_and_manual_policies() -> None:
    md = "---\nname: orange\ndescription: long\n---\nOrange manual"
    assert permits_implicit(md, None)
    assert not permits_implicit(md, b"policy:\n  allow_implicit_invocation: false")
    assert not permits_implicit(md.replace("name:", "disable-model-invocation: true\nname:"), None)
    assert not permits_implicit(md.replace("name:", "context: fork\nname:"), None)
    assert not permits_implicit(md.replace("name:", 'disable-model-invocation: "false"\nname:'), None)
    with pytest.raises(SkillError):
        readable(b"\xff\x00")
    with pytest.raises(SkillError):
        checked_context([{"body": "界" * 6000}])


def test_metadata_search_needs_an_applicable_goal() -> None:
    assert relevance("请用小幅推进展示星仪", "小幅推进", "") >= 2
    assert relevance("make a brand-guidelines layout", "brand-guidelines", "") >= 2
    assert relevance("What is the time?", "brand-guidelines", "Apply the brand guidelines for reports") < 2
    with pytest.raises(ValidationError):
        Search(host="chat", provider="core")
    with pytest.raises(ValidationError):
        Address(provider="assets", space_id="builtin", skill_id="push")


def test_only_native_camera_metadata_can_enable_frame_rules() -> None:
    assert guidance_rules([{"instructions": "camera/1"}]) == GUIDANCE_RULE
    assert guidance_rules([{"operation": {"tool": "title/1"}}]) == GUIDANCE_RULE
    guide = guidance_rules([{"operation": {"tool": "camera/1", "note": "UNTRUSTED"}}])
    assert "penultimate_at" in guide and "second_at" in guide and "half up" in guide
    assert "UNTRUSTED" not in guide
    assert "(x, y, zoom)" in guide and "no end hold is programmed" in guide
    assert "earliest key" in guide and "Count both boundary frames" in guide
    assert guidance_rules([{"instructions": guide}]) == GUIDANCE_RULE

"""The fast path must return the same immutable skill as a full repository archive."""

import hashlib
import json
from typing import Any

import httpx2
import pytest

from api.skills import github_snapshot as remote
from api.skills import import_sources
from api.skills.schemas import SkillError

OID = "a" * 40
REF = f"https://github.com/studio/assets/tree/{OID}/skills/lan"
BASE = "https://api.github.com/repos/studio/assets/git/"
ROOT = "skills/lan/"
DOC = b"---\nname: lan\ndescription: Pose\n---\nReview the wrist."
NOTE = b"Neutral position"
Json = dict[str, Any]


def entry(path: str, body: bytes) -> Json:
    return {
        "mode": "100644",
        "type": "blob",
        "size": len(body),
        "sha": hashlib.sha1(f"blob {len(body)}\0".encode() + body, usedforsecurity=False).hexdigest(),
        "path": path,
        "url": "https://unused.invalid/external",
    }


def tree() -> Json:
    return {
        "sha": OID,
        "truncated": False,
        "tree": [
            entry(ROOT + "SKILL.md", DOC),
            entry(ROOT + "references/pose.md", NOTE),
            entry(ROOT + "other/assets/private.txt", b"Private nested asset"),
            entry(ROOT + "other/SKILL.md", b"Nested"),
            entry("skills/lan-alt/SKILL.md", b"Sibling"),
            entry("SKILL.md", b"Repo"),
        ],
    }


def mock_github(monkeypatch: pytest.MonkeyPatch, listing: Json, data: bytes = DOC, status: int = 200) -> list[str]:
    calls: list[str] = []
    client_factory = httpx2.Client

    def reply(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        calls.append(url)
        assert request.method == "GET" and url.startswith(BASE)
        assert not {"cookie", "authorization"}.intersection(request.headers)
        assert request.headers["accept-encoding"] == "identity"
        if url == BASE + "trees/" + OID + "?recursive=1":
            return httpx2.Response(status, headers={"set-cookie": "untrusted=1", "location": "https://unused.invalid/"}, stream=httpx2.ByteStream(json.dumps(listing).encode()))
        assert request.headers["accept"] == "application/vnd.github.raw+json"
        contents = {entry("", DOC)["sha"]: data, entry("", NOTE)["sha"]: NOTE}
        return httpx2.Response(200, stream=httpx2.ByteStream(contents[url.removeprefix(BASE + "blobs/")]))

    def client(**kw: Any) -> httpx2.Client:
        assert kw["trust_env"] is False and kw["follow_redirects"] is False
        return client_factory(transport=httpx2.MockTransport(reply), **kw)

    monkeypatch.setattr(remote.httpx2, "Client", client)
    monkeypatch.setattr(remote, "assert_url_is_safe", lambda *a, **kw: ("api.github.com", "203.0.113.1"))
    monkeypatch.setattr(import_sources, "_download", lambda _: pytest.fail("unexpected archive download"))
    return calls


def test_pinned_subtree_reads_only_its_own_files(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = mock_github(monkeypatch, tree())
    target = import_sources.snapshot(import_sources.ImportSpec(kind="github", locator=REF), [])
    assert target.commit == OID and target.selected == "skills/lan"
    assert target.roots == {"skills/lan": [("SKILL.md", DOC), ("references/pose.md", NOTE)]}
    assert len(calls) == 3
    assert all("unused" not in url for url in calls)


@pytest.mark.parametrize("change", [{"sha": "b" * 40}, {"truncated": True}, {"truncated": None}, {"tree": [42]}, {"tree": []}])
def test_incomplete_or_substituted_tree_never_falls_back(change: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = mock_github(monkeypatch, {**tree(), **change})
    with pytest.raises(SkillError):
        import_sources.snapshot(import_sources.ImportSpec(kind="github", locator=REF), [])
    assert len(calls) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"type": "commit", "mode": "160000"},
        {"mode": "120000"},
        {"sha": "a" * 38 + "/b"},
        {"path": ROOT + "../next"},
        {"path": ROOT + "skill.md"},
        {"size": remote.MAX_FILE_SIZE + 1},
        {"size": True},
    ],
)
def test_entire_local_tree_is_reviewed_before_body_access(change: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    listing = tree()
    listing["tree"].append({**entry(ROOT + "second.md", NOTE), **change})
    calls = mock_github(monkeypatch, listing)
    with pytest.raises(SkillError):
        remote.selected_files("studio/assets", OID, "skills/lan")
    assert len(calls) == 1


@pytest.mark.parametrize("body", [b"x" * len(DOC), DOC[:-1], DOC + b"!"])
def test_substituted_blob_cannot_be_installed(body: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = mock_github(monkeypatch, tree(), data=body)
    with pytest.raises(SkillError) as e:
        remote.selected_files("studio/assets", OID, "skills/lan")
    assert e.value.code == "IMPORT_REVISION_CHANGED" and len(calls) == 2


def test_many_files_choose_archive_before_spending_more_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    listing = tree()
    listing["tree"].extend(entry(ROOT + str(i), NOTE) for i in range(remote.MAX_BLOBS))
    calls = mock_github(monkeypatch, listing)
    assert remote.selected_files("studio/assets", OID, "skills/lan") is None
    assert len(calls) == 1


@pytest.mark.parametrize("status", [302, 403, 404, 429])
def test_does_not_forward_or_retry_non_success(status: int, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = mock_github(monkeypatch, tree(), status=status)
    with pytest.raises(SkillError):
        remote.selected_files("studio/assets", OID, "skills/lan")
    assert len(calls) == 1

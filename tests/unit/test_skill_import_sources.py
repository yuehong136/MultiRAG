import io
import stat
import zipfile
from typing import Any

import pytest
from pydantic import ValidationError

from api.skills import import_sources as imports
from api.skills.import_sources import ImportSpec, collect, resolve, snapshot
from api.skills.package import read_archive
from api.skills.schemas import SkillError

SHA = "d4" * 20
FILES = [("LICENSE", b"outside"), ("skills/hero/SKILL.md", b"hero"), ("skills/hero/layers/hair.png", b"hair"), ("skills/hero/pose/SKILL.md", b"pose"), ("skills/bird/SKILL.md", b"bird")]


def bundle(files: list[tuple[str, bytes]], comment: bytes = b"") -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as arc:
        arc.comment = comment
        for name, data in files:
            arc.writestr(name, data)
    return out.getvalue()


def test_repo_and_portable_folders_select_one_skill_only(monkeypatch: pytest.MonkeyPatch) -> None:
    def get(source: imports.Repository) -> bytes:
        assert source.slug == "draw/team" and source.ref in ("HEAD", SHA)
        return bundle([("wrapper/" + p, b) for p, b in FILES], SHA.encode())

    monkeypatch.setattr(imports, "_download", get)
    monkeypatch.setattr(imports, "selected_files", lambda *_: None)  # Large folders use the archive.
    github = snapshot(ImportSpec(kind="github", locator="draw/team"), [])
    assert github.selected is None and len(github.choices()) == 3 and github.commit == SHA
    for locator in [f"https://github.com/draw/team/tree/{SHA}/skills/hero", f"https://github.com/draw/team/blob/{SHA}/skills/hero/SKILL.md", "https://skills.sh/draw/team/hero"]:
        found = snapshot(ImportSpec(kind="github", locator=locator, revision=SHA), [])
        assert found.selected == "skills/hero"
        assert found.roots[found.selected] == [("SKILL.md", b"hero"), ("layers/hair.png", b"hair")]
    folders = snapshot(ImportSpec(kind="directory", paths=[p for p, _ in FILES]), [v for _, v in FILES])
    zipped = snapshot(ImportSpec(kind="zip"), [bundle(FILES)])
    assert folders.roots == zipped.roots == github.roots
    assert snapshot(ImportSpec(kind="markdown"), [b"text"]).roots == {".": [("SKILL.md", b"text")]}


@pytest.mark.parametrize(
    "ref",
    [
        "https://github.com:8443/a/b",
        "http://github.com/a/b",
        "a/..",
        "a/./tree/main",
        "a/b/tree/../x",
        "a/b/tree/main/%2e%2e",
        "a/b@main",
        "https://github.com/a/b?path=./foo",
        "file:///a/b",
        "https://redirect.invalid/a/b",
        "https://a@github.com/a/b",
        "https://skills.sh/a/b/abc?foo=x",
    ],
)
def test_reject_locator_without_fetching(ref: str) -> None:
    with pytest.raises(SkillError):
        resolve(ref, None)


def test_pin_and_subdirectory_mismatch_do_not_fall_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(imports, "_download", lambda _s: bundle([("wrapper/SKILL.md", b"body")], SHA.encode()))
    for spec in [
        ImportSpec(kind="github", locator="draw/book", revision="b" * 40),
        ImportSpec(kind="github", locator=f"draw/book/tree/{SHA}", revision="a" * 40),
        ImportSpec(kind="github", locator="draw/book/tree/main/absent"),
        ImportSpec(kind="github", locator="draw/book/tree/main/absent", root="."),
        ImportSpec(kind="github", locator="https://skills.sh/a/b/absent"),
    ]:
        with pytest.raises(SkillError):
            snapshot(spec, [])
    with pytest.raises(ValidationError):
        ImportSpec(kind="github", locator="draw/book", revision="main")
    with pytest.raises(SkillError):
        ImportSpec(kind="zip", locator="draw/book")


@pytest.mark.parametrize("name", ["../x", "c:/secret", "a//b", "a\\b", "SKIll.md", "./foo", "a:", "a/ " * 33 + "a", "a/.. ", "foo/" + ("x/" * 64) + "deep"])
def test_unsafe_or_ambiguous_portable_names(name: str) -> None:
    with pytest.raises(SkillError):
        collect([("SKILL.md", b"x"), (name, b"y")])


def test_disguised_directory_or_null_aliases_are_rejected() -> None:
    data = bundle([("SKILL.md", b"x"), ("alpha@", b"")]).replace(b"alpha@", b"alpha\x00")
    with pytest.raises(SkillError):
        read_archive(data)
    arc = io.BytesIO()
    with zipfile.ZipFile(arc, "w") as z:
        entry = zipfile.ZipInfo("not-a-directory/")
        entry.external_attr = (stat.S_IFREG | 0o644) << 16
        z.writestr(entry, b"")
    with pytest.raises(SkillError):
        read_archive(arc.getvalue())


def test_fetch_disallows_redirects_and_forwarded_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager
    from types import SimpleNamespace

    class Fake:
        def __init__(self, **opts: Any):
            assert opts["trust_env"] is False and opts["follow_redirects"] is False
            assert set(opts["headers"]) == {"Accept-Encoding", "User-Agent"}

        def __enter__(self) -> "Fake":
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        @contextmanager
        def stream(self, method: str, url: str) -> Iterator[Any]:
            assert method == "GET" and url == f"https://codeload.github.com/draw/package/zip/{SHA}"
            yield SimpleNamespace(status_code=302, headers={"location": "https://other.invalid/"})

    monkeypatch.setattr(imports.httpx2, "Client", Fake)
    monkeypatch.setattr(imports, "assert_url_is_safe", lambda *_a, **_kw: ("codeload.github.com", "203.0.113.1"))
    with pytest.raises(SkillError) as e:
        imports.github(resolve("draw/package", SHA))
    assert e.value.code == "IMPORT_SOURCE_UNAVAILABLE"

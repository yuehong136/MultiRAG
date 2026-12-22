"""Frame counts describe the rendered portion even during the final package steps."""

from api.db.db_models import StudioJob
from api.db.services.studio_bakes import progress


def test_readable_progress_during_export() -> None:
    job = StudioJob(payload={"production": {"source": {"frames": 120}, "quality": "fine", "plan_id": None}})
    assert progress(job, "build_character", 0, {})["done"] == 0
    assert progress(job, "render_frames", 33, {})["done"] == 33
    assert progress(job, "export_scene", 0, {"render_frames": {"receipt": {"completed": 63}}})["done"] == 0
    for phase in ("export_scene", "assemble", "interrupted"):
        view = progress(job, phase, 0, {"render_frames": {"receipt": {"completed": 120}}})
        assert view["done"] == view["frames"] == 120 and view["stage"] == phase

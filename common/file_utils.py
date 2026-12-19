import os

PROJECT_BASE: str | None = None


def _default_project_base_directory() -> str:
    return os.path.dirname(os.path.dirname(os.path.realpath(__file__)))


def get_project_base_directory(*args: str) -> str:
    global PROJECT_BASE
    project_base = os.getenv("RAG_PROJECT_BASE") or os.getenv("RAG_DEPLOY_BASE")
    if not project_base:
        if PROJECT_BASE is None:
            PROJECT_BASE = _default_project_base_directory()
        project_base = PROJECT_BASE
    return os.path.join(project_base, *args)


def traversal_files(base):
    for root, ds, fs in os.walk(base):
        for f in fs:
            fullname = os.path.join(root, f)
            yield fullname

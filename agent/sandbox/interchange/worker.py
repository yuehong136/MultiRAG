"""Run a single fixed phase, then exit. No stage or USD cache survives a phase."""

import os
import resource
import sys
from pathlib import Path

resource.setrlimit(resource.RLIMIT_CPU, (155, 158))
resource.setrlimit(resource.RLIMIT_FSIZE, (256 << 20, 256 << 20))
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
os.umask(0o077)
sys.path.insert(0, str(Path(__file__).resolve().parent))


def main(step: str) -> None:
    if step == "extract":
        sys.path.append(str(Path(__file__).resolve().parents[1] / "production" / "engine"))
        from native import extract

        extract()
    elif step in ("compose", "restore", "verify"):
        from scene import run

        run(step)
    elif step in ("assemble", "reopen"):
        from editorial import run as editorial

        editorial(step)
    else:
        raise ValueError("Invalid phase")


if __name__ == "__main__":
    main(sys.argv[1])

"""The environment of a child process that gets its connections from an overlay file.

An override variable beats the overlay for every reader, the database engine
included. One left in the developer's shell would therefore send a child to the
configured database instead of the scratch database its overlay names.
"""

import os
from collections.abc import Collection


def without_overrides(sections: Collection[str]) -> dict[str, str]:
    """This environment without the variables that would change the given sections."""
    prefixes = tuple(f"MULTIRAG_{section.upper()}__" for section in sections)
    aliases = {"MINIO_HOST"} if "minio" in sections else set()
    return {name: value for name, value in os.environ.items() if not name.upper().startswith(prefixes) and name not in aliases}

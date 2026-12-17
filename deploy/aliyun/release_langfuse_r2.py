"""Release the verified Langfuse proxy isolation over the SDK baseline."""

import hashlib
import importlib.util
import re
from pathlib import Path

ROOT = Path("/opt/anlan2")
ENGINEERING_HELPER = ROOT / "release-engineering-20261119.py"
ENGINEERING_HELPER_SHA = "5d4a17f5f3a7bf5a7e400b2619aa66ae57d53abedbb4cff8e6ca8a49e3d9ad88"
BASE = ROOT / "releases/langfuse-20261217"
NEW = ROOT / "releases/langfuse-20261217-r2"
BACKUP = ROOT / "shared/before-langfuse-20261217-r2"
WHEEL_SHA = "363adb4603d130cb8baba40f25089d231e756f7dcb8ff705bfe226cc01df94cb"
REQUIRED = frozenset({"anlan/infrastructure/observability.py"})


def load_release(path: Path = ENGINEERING_HELPER):
    path = Path(path)
    if hashlib.sha256(path.read_bytes()).hexdigest() != ENGINEERING_HELPER_SHA:
        raise ValueError("Unexpected helper fingerprint")
    if re.fullmatch(r"[0-9a-f]{64}", WHEEL_SHA) is None:
        raise ValueError("Candidate wheel is not pinned")
    spec = importlib.util.spec_from_file_location("summary_base_release", path)
    if spec is None or spec.loader is None:
        raise ValueError("Verified helper cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.BASE = BASE
    module.NEW = NEW
    module.BACKUP = BACKUP
    module.WHEEL_SHA = WHEEL_SHA
    module.REQUIRED = set(module.REQUIRED) | REQUIRED
    return module


def main(argv=None):
    return load_release().main(argv)


def entry(argv=None):
    raise SystemExit(main(argv))


if __name__ == "__main__":
    entry()



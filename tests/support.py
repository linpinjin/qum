from pathlib import Path
from tempfile import TemporaryDirectory

TEMP_ROOT = Path(__file__).resolve().parents[1] / "temp"


def temporary_directory(prefix="qum-test-"):
    TEMP_ROOT.mkdir(parents=True, exist_ok=True)
    return TemporaryDirectory(prefix=prefix, dir=str(TEMP_ROOT))

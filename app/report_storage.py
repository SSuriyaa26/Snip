from pathlib import Path

from .config import settings


def _reports_root() -> Path:
    root = Path(settings.reports_dir)
    root.mkdir(parents=True, exist_ok=True)
    return root


def _report_path(storage_key: str) -> Path:
    safe_name = Path(storage_key).name
    if not safe_name or safe_name in (".", ".."):
        raise ValueError("Invalid report storage key")
    return _reports_root() / safe_name


def save_report(storage_key: str, data: bytes) -> Path:
    """Persist generated report bytes to local report storage."""
    path = _report_path(storage_key)
    path.write_bytes(data)
    return path


def read_report(storage_key: str) -> bytes | None:
    """Read generated report bytes from storage, or None if missing."""
    path = _report_path(storage_key)
    if not path.is_file():
        return None
    return path.read_bytes()

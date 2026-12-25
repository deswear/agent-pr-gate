from __future__ import annotations

from .cli import __version__
from .gate import (
    DEFAULT_MAX_DIFF_LINES,
    VALID_MODES,
    ValidationResult,
    analyze_diff,
    build_secret_scrubbed_env,
    compute_file_sha256,
    parse_test_summary,
    snapshot_harness_hashes,
    validate_pr,
)
from .git_ops import force_rmtree
from .patterns import is_harness_config_path, is_protected_path, is_test_path
from .receipt import verify_report

__all__ = [
    "DEFAULT_MAX_DIFF_LINES",
    "VALID_MODES",
    "ValidationResult",
    "__version__",
    "analyze_diff",
    "build_secret_scrubbed_env",
    "compute_file_sha256",
    "force_rmtree",
    "is_harness_config_path",
    "is_protected_path",
    "is_test_path",
    "parse_test_summary",
    "snapshot_harness_hashes",
    "validate_pr",
    "verify_report",
]

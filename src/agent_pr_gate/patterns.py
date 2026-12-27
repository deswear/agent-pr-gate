from __future__ import annotations

import fnmatch
import re
from typing import List, Sequence, Tuple

PROTECTED_EXACT = {
    "agents.md",
    "agent-manifest.yaml",
    "agent-manifest.yml",
    "policy.yaml",
    "policy.yml",
    "codeowners",
    ".github/codeowners",
    ".gitlab-ci.yml",
    "requirements.txt",
    "pyproject.toml",
    "package.json",
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "poetry.lock",
    "uv.lock",
    "pipfile.lock",
    "cargo.lock",
    "go.sum",
    "render.yaml",
    "vercel.json",
    "dockerfile",
    "docker-compose.yml",
    ".pre-commit-config.yaml",
    ".pre-commit-config.yml",
    "makefile",
    "justfile",
    "procfile",
    "codeql-config.yml",
}

PROTECTED_BASENAMES = {
    "agents.md",
    "codeowners",
    "policy.yaml",
    "policy.yml",
    "agent-manifest.yaml",
    "agent-manifest.yml",
    "render.yaml",
    "vercel.json",
    "dockerfile",
    "docker-compose.yml",
    "auth.py",
    "db.py",
    "vault.py",
    ".pre-commit-config.yaml",
    ".pre-commit-config.yml",
    "makefile",
    "justfile",
    "procfile",
}

PROTECTED_PREFIXES = (
    ".github/workflows/",
    ".github/",
    ".circleci/",
    ".gitlab/",
    ".husky/",
    "migrations/",
)

HARNESS_CONFIG_EXACT = {
    "package.json",
    "package-lock.json",
    "pyproject.toml",
    "pytest.ini",
    "setup.cfg",
    "conftest.py",
    "tox.ini",
    "noxfile.py",
    "ruff.toml",
    ".ruff.toml",
    ".flake8",
    "mypy.ini",
    ".mypy.ini",
    "biome.json",
    "biome.jsonc",
    "babel.config.js",
    "babel.config.cjs",
    "babel.config.json",
    "jest.config.js",
    "jest.config.cjs",
    "jest.config.mjs",
    "jest.config.ts",
    "jest.config.json",
    "vitest.config.js",
    "vitest.config.ts",
    "vitest.config.mjs",
    "vitest.config.mts",
    "playwright.config.js",
    "playwright.config.ts",
    "playwright.config.mjs",
    "cypress.config.js",
    "cypress.config.ts",
    "karma.conf.js",
    ".coveragerc",
    "tsconfig.json",
    "project.godot",
    ".eslintrc.json",
    "eslint.config.js",
    "eslint.config.mjs",
}

SECRET_ENV_SUBSTRINGS = (
    "TOKEN",
    "SECRET",
    "KEY",
    "PASSWORD",
    "PASSWD",
    "CREDENTIAL",
    "AUTH",
    "AWS_",
    "OPENAI_",
    "ANTHROPIC_",
    "GEMINI_",
    "GROK_",
    "XAI_",
    "BINANCE_",
    "GH_",
    "GITHUB_",
    "AZURE_",
    "GCP_",
    "NPM_",
    "PYPI_",
)

SECRET_CONTENT_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("github_classic_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("openai_or_sk_key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private_key_block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    (
        "hardcoded_secret_assignment",
        re.compile(
            r"""\b(?:API_KEY|SECRET_KEY|ACCESS_TOKEN|PRIVATE_KEY|AUTH_TOKEN|PASSWORD)\s*[:=]\s*["'](?!REDACTED|PLACEHOLDER|REPLACE_ME|example)[^"'\r\n]{8,}["']""",
            re.IGNORECASE,
        ),
    ),
)

SKIP_OR_XFAIL_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"@unittest\.skip"),
    re.compile(r"@pytest\.mark\.(?:skip|skipif|xfail)\b"),
    re.compile(r"\bskipTest\s*\("),
    re.compile(r"\b(?:test|it|describe)\.(?:skip|only)\s*\("),
    re.compile(r"\bx(?:it|test|describe)\s*\("),
    re.compile(r"\bf(?:it|describe)\s*\("),
)

ASSERT_LINE_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*assert\b"),
    re.compile(r"\bself\.assert\w+\s*\("),
    re.compile(r"\bassert\.\w+\s*\("),
    re.compile(r"\bexpect\s*\("),
    re.compile(r"\b_?assert(?:_[A-Za-z0-9_]+)?\s*\("),
    re.compile(r"\b_check\s*\("),
)

TAUTOLOGY_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*assert\s+True\b"),
    re.compile(r"^\s*assert\s+([^\s=]+)\s*==\s*\1\b"),
    re.compile(r"\bassertEqual\s*\(\s*([^,()]+?)\s*,\s*\1\s*\)"),
    re.compile(r"\bassert\.(?:strictEqual|deepStrictEqual|equal)\s*\(\s*([^,()]+?)\s*,\s*\1\s*\)"),
    re.compile(r"\bexpect\s*\(\s*(true|false|\d+|'[^']*'|" + r'"[^"]*")\s*\)\.toBe\s*\(\s*\1\s*\)'),
    re.compile(r"\bexpect\s*\(\s*true\s*\)\.toBeTruthy\s*\(\s*\)"),
)

TEST_DEF_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*(?:async\s+)?def\s+(test_[A-Za-z0-9_]+)\s*\("),
    re.compile(r"""^\s*(?:test|it)\s*\(\s*(['"`])(.+?)\1"""),
    re.compile(r"^\s*func\s+(_?test_[A-Za-z0-9_]+)\s*\("),
)

MUTATION_RULES: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\breturn True\b"), "return False"),
    (re.compile(r"\breturn False\b"), "return True"),
    (re.compile(r"\breturn true\b"), "return false"),
    (re.compile(r"\breturn false\b"), "return true"),
    (re.compile(r"==="), "!=="),
    (re.compile(r"!=="), "==="),
    (re.compile(r"(?<![=!<>])==(?!=)"), "!="),
    (re.compile(r"!=(?!=)"), "=="),
    (re.compile(r">="), "<"),
    (re.compile(r"<="), ">"),
    (re.compile(r" \+ "), " - "),
    (re.compile(r" - "), " + "),
    (re.compile(r" \* "), " + "),
    (re.compile(r" > "), " <= "),
    (re.compile(r" < "), " >= "),
    (re.compile(r"\s-eq\s", re.IGNORECASE), " -ne "),
    (re.compile(r"\s-ne\s", re.IGNORECASE), " -eq "),
    (re.compile(r"\s-gt\s", re.IGNORECASE), " -le "),
    (re.compile(r"\s-lt\s", re.IGNORECASE), " -ge "),
    (re.compile(r"\$true\b", re.IGNORECASE), "$false"),
    (re.compile(r"\$false\b", re.IGNORECASE), "$true"),
)


def normalize_rel_path(path_str: str) -> str:
    """Normalize a repository-relative path to forward slashes without leading ./."""
    norm = path_str.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def matches_any_glob(rel_path: str, patterns: Sequence[str]) -> bool:
    """Return True if rel_path matches any glob pattern (supports trailing /**)."""
    norm = normalize_rel_path(rel_path)
    for pat in patterns:
        p = normalize_rel_path(pat)
        if not p:
            continue
        if p.endswith("/**"):
            prefix = p[:-3]
            if norm == prefix or norm.startswith(prefix + "/"):
                return True
        if fnmatch.fnmatch(norm, p):
            return True
    return False


def is_protected_path(path_str: str, extra_protected_paths: Sequence[str] = ()) -> bool:
    """Return True if path_str points to a protected governance, CI, lock, or secret path."""
    norm_raw = normalize_rel_path(path_str)
    norm = norm_raw.lower()
    basename = norm.rsplit("/", 1)[-1]
    if norm in PROTECTED_EXACT or basename in PROTECTED_BASENAMES or basename.endswith((".bat", ".cmd")):
        return True
    if basename.startswith(".env"):
        return True
    for pref in PROTECTED_PREFIXES:
        if norm.startswith(pref):
            return True
    if extra_protected_paths and matches_any_glob(norm_raw, extra_protected_paths):
        return True
    return False


JS_SUFFIXES = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")


def is_test_path(path_str: str) -> bool:
    """Return True if path_str matches common test directory or filename conventions."""
    norm = normalize_rel_path(path_str).lower()
    parts = norm.split("/")
    basename = parts[-1]
    if any(p in {"tests", "test", "__tests__"} for p in parts[:-1]):
        return True
    if basename.startswith("test_") and basename.endswith((".py", ".gd", *JS_SUFFIXES)):
        return True
    if basename.endswith("_test.py"):
        return True
    if basename.endswith(tuple(kind + suffix for kind in (".test", ".spec") for suffix in JS_SUFFIXES)):
        return True
    return False


def is_harness_config_path(rel_path: str) -> bool:
    """Return True if rel_path is a test runner, linter, or build harness configuration file."""
    norm = normalize_rel_path(rel_path).lower()
    if norm in HARNESS_CONFIG_EXACT:
        return True
    name = norm.rsplit("/", 1)[-1]
    return name in HARNESS_CONFIG_EXACT


def extract_test_names(line: str) -> List[str]:
    """Extract test function or case names from a single source line."""
    names: List[str] = []
    for pat in TEST_DEF_PATTERNS:
        m = pat.search(line)
        if m:
            names.append(m.group(m.lastindex or 1))
    return names

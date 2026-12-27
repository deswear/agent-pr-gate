from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .companion import changes_behaviour
from .git_ops import run_command
from .patterns import JS_SUFFIXES, MUTATION_RULES, is_protected_path, is_test_path, normalize_rel_path


def discover_mutation_targets(
    checkout_dir: Path,
    preferred_diff_text: str = "",
    extra_protected_paths: Sequence[str] = (),
) -> List[Path]:
    """Discover non-test, non-protected source files eligible for mutation testing."""
    targets: List[Path] = []
    for path in sorted(checkout_dir.rglob("*")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(checkout_dir).parts
        if "node_modules" in rel_parts:
            continue
        rel = normalize_rel_path(str(path.relative_to(checkout_dir)))
        if (
            rel.startswith(".git/")
            or is_protected_path(rel, extra_protected_paths=extra_protected_paths)
            or is_test_path(rel)
        ):
            continue
        if path.suffix.lower() in {".py", ".ps1", ".gd", *JS_SUFFIXES}:
            targets.append(path)
    if preferred_diff_text:
        diff_lower = preferred_diff_text.lower()
        targets.sort(
            key=lambda p: (
                0 if len(p.stem) >= 3 and p.stem.lower() in diff_lower else 1,
                normalize_rel_path(str(p.relative_to(checkout_dir))),
            )
        )
    return targets


def run_mutation_check(
    checkout_dir: Path,
    test_cmd: Sequence[str] | str,
    env: Dict[str, str],
    mutation_targets: Optional[Sequence[str]] = None,
    preferred_diff_text: str = "",
    changed_lines_by_file: Optional[Dict[str, Sequence[int]]] = None,
    max_mutants: int = 12,
    max_per_file: int = 2,
    time_budget_s: float = 90.0,
    test_timeout_s: int = 120,
    extra_protected_paths: Sequence[str] = (),
) -> Dict[str, Any]:
    """Apply bounded single-line source mutations and verify whether tests kill them."""
    t0 = time.monotonic()
    if mutation_targets:
        files = [
            checkout_dir / normalize_rel_path(t)
            for t in mutation_targets
            if (checkout_dir / normalize_rel_path(t)).is_file()
        ]
        files.sort(key=lambda p: (p.stat().st_size, normalize_rel_path(str(p.relative_to(checkout_dir)))))
    else:
        files = discover_mutation_targets(
            checkout_dir,
            preferred_diff_text=preferred_diff_text,
            extra_protected_paths=extra_protected_paths,
        )

    diff_lower = preferred_diff_text.lower() if preferred_diff_text else ""
    added_stripped = {
        ln[1:].strip()
        for ln in (preferred_diff_text or "").splitlines()
        if ln.startswith("+") and not ln.startswith("+++") and ln[1:].strip()
    }
    mutants_tested = 0
    mutants_killed = 0
    changed_line_mutants_tested = 0
    changed_line_mutants_killed = 0
    budget_stopped = False
    per_file: Dict[str, Dict[str, Any]] = {}

    for target in files:
        if mutants_tested >= max_mutants:
            break
        if (time.monotonic() - t0) >= time_budget_s:
            budget_stopped = True
            break
        rel_target = normalize_rel_path(str(target.relative_to(checkout_dir)))
        changed_line_set = set(changed_lines_by_file.get(rel_target, ())) if changed_lines_by_file else set()
        is_preferred = bool(diff_lower and len(target.stem) >= 3 and target.stem.lower() in diff_lower)
        target_cap = (4 if len(files) > 1 else 8) if is_preferred else max_per_file
        file_mutants = 0
        original = target.read_text(encoding="utf-8", errors="replace")
        lines = original.splitlines(keepends=True)
        ordered_indices = sorted(
            range(len(lines)),
            key=lambda i: (
                0 if (i + 1) in changed_line_set else (1 if lines[i].strip() in added_stripped else 2),
                i,
            ),
        )
        for idx in ordered_indices:
            line = lines[idx]
            if mutants_tested >= max_mutants or file_mutants >= target_cap:
                break
            elapsed = time.monotonic() - t0
            if elapsed >= time_budget_s or (mutants_killed >= 2 and elapsed >= 25.0):
                budget_stopped = True
                break
            stripped = line.lstrip()
            if not stripped or stripped.startswith(("#", "//", "/*", "*", '"""', "'''")):
                continue
            is_changed_line = (
                ((idx + 1) in changed_line_set)
                if changed_lines_by_file is not None
                else (line.strip() in added_stripped)
            )
            for pat, repl in MUTATION_RULES:
                mutated_line, count = pat.subn(repl, line, count=1)
                if count == 0 or mutated_line == line:
                    continue
                mutated_lines = list(lines)
                mutated_lines[idx] = mutated_line
                if target.suffix.lower() == ".py" and not changes_behaviour(original, "".join(mutated_lines)):
                    continue
                try:
                    target.write_text("".join(mutated_lines), encoding="utf-8")
                    rc, _ = run_command(test_cmd, checkout_dir, env, timeout_s=test_timeout_s)
                finally:
                    target.write_text(original, encoding="utf-8")
                mutants_tested += 1
                file_mutants += 1
                file_entry = per_file.setdefault(
                    rel_target,
                    {
                        "tested": 0,
                        "killed": 0,
                        "survived": 0,
                        "survived_lines": [],
                        "changed_lines_killed": [],
                        "changed_lines_survived": [],
                    },
                )
                file_entry["tested"] += 1
                if is_changed_line:
                    changed_line_mutants_tested += 1
                    file_entry["changed_lines_killed" if rc != 0 else "changed_lines_survived"].append(idx + 1)
                if rc != 0:
                    mutants_killed += 1
                    file_entry["killed"] += 1
                    if is_changed_line:
                        changed_line_mutants_killed += 1
                else:
                    file_entry["survived"] += 1
                    file_entry["survived_lines"].append(idx + 1)
                break

    return {
        "targets_scanned": len(files),
        "mutants_tested": mutants_tested,
        "mutants_killed": mutants_killed,
        "changed_line_mutants_tested": changed_line_mutants_tested,
        "changed_line_mutants_killed": changed_line_mutants_killed,
        "per_file": per_file,
        "elapsed_s": round(time.monotonic() - t0, 2),
        "budget_stopped": budget_stopped,
    }

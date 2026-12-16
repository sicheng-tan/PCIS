"""Ablation switches for PCIS features (PCR / GSE).

PCR memory: ``LEMMA_LIBRARY``, ``LEMMA_LIBRARY_LOCAL``, ``INVALID_LEMMAS``
(``off``/``on``/``paper``), ``OBLIGATION_TREE``, ``ANCESTOR_*``.
GSE: ``PROBLEM_PROFILER``, ``INDUCTION_SCHEME*``.
Set a value in ``off`` / ``0`` / ``false`` / ``no`` to disable a piece.

``ANCESTOR_CYCLE_FILTER`` / ``ANCESTOR_PROMPT`` default on: path-local
ancestor α-cycle screening and PROOF PATH GOALS in the user prompt.
"""

from __future__ import annotations

import os
from typing import Any, Dict, Optional, Sequence

_OFF_VALUES = frozenset({"0", "off", "false", "no"})

OURS_PROMPT_STRATEGIES = (
    "prove_prompt_equational_reasoning",
    "prove_prompt_term_rewrite",
)
NAIVE_PROMPT_STRATEGIES = ("prompt_naive",)


def _flag_enabled(name: str, default: str = "on") -> bool:
    return os.getenv(name, default).strip().lower() not in _OFF_VALUES


def problem_profiler_enabled() -> bool:
    """Inject deterministic SMT structure facts into lemma-generation prompts.

    Parse / gate / render only. Default **off**.
    Enable with ``PROBLEM_PROFILER=on``.
    """
    return _flag_enabled("PROBLEM_PROFILER", default="off")


def problem_profiler_min_attempt() -> int:
    """Earliest 1-based attempt index that may receive the profiler block.

    Default **1**. Set ``PROBLEM_PROFILER_MIN_ATTEMPT=2`` to skip attempt 1.
    """
    raw = (os.getenv("PROBLEM_PROFILER_MIN_ATTEMPT") or "1").strip()
    try:
        return max(1, int(raw))
    except ValueError:
        return 1


_FAILED_ATTEMPT_KINDS = frozenset({
    "useless",
    "obligation_tree",
    "invalid",
    "empty",
})


def problem_profiler_trigger() -> str:
    """When to inject relative to usefulness history.

    ``always`` (default): inject whenever attempt ≥ MIN_ATTEMPT.
    ``after_useless``: also require the last finished ``exp_attempts`` entry to
    have ``kind == "useless"``.
    ``after_failed``: trigger after any failed attempt (including
    ``obligation_tree`` where subgoals failed, ``useless``, ``invalid``, or
    ``empty``).
    """
    raw = (os.getenv("PROBLEM_PROFILER_TRIGGER") or "always").strip().lower()
    if raw in ("after_failed", "after_fail", "failed", "after_attempt"):
        return "after_failed"
    if raw in ("after_useless", "useless", "last_useless"):
        return "after_useless"
    return "always"


def should_inject_problem_profiler(failed_data: Optional[dict] = None) -> bool:
    """Whether this lemma-generation call should append the profiler block."""
    if not problem_profiler_enabled():
        return False
    data = failed_data if isinstance(failed_data, dict) else {}
    attempts = data.get("exp_attempts") or []
    if not isinstance(attempts, list):
        attempts = []
    attempts_done = len(attempts)
    current_attempt = attempts_done + 1
    if current_attempt < problem_profiler_min_attempt():
        return False
    trigger = problem_profiler_trigger()
    if trigger == "always":
        return True
    if attempts_done == 0:
        return False
    last = attempts[-1] if isinstance(attempts[-1], dict) else {}
    last_kind = str(last.get("kind") or "")
    if trigger == "after_failed":
        return last_kind in _FAILED_ATTEMPT_KINDS
    return last_kind == "useless"


def induction_scheme_enabled() -> bool:
    """Generate / short-prove structural (later measure) induction obligations.

    Default **off**. Enable with ``INDUCTION_SCHEME=on``.
    """
    return _flag_enabled("INDUCTION_SCHEME", default="off")


def induction_scheme_mode() -> str:
    """``structural`` | ``measure`` | ``both``. Unknown → structural."""
    raw = (os.getenv("INDUCTION_SCHEME_MODE") or "structural").strip().lower()
    if raw in ("measure", "wellfounded", "wf"):
        return "measure"
    if raw in ("both", "all", "structural+measure"):
        return "both"
    return "structural"


def induction_scheme_trigger() -> str:
    """``always`` | ``root_always`` | ``after_failed`` | ``after_useless`` (default)."""
    raw = (os.getenv("INDUCTION_SCHEME_TRIGGER") or "after_useless").strip().lower()
    if raw in ("always", "on"):
        return "always"
    if raw in ("root_always", "root-always", "root"):
        return "root_always"
    if raw in ("after_failed", "after_fail", "failed", "after_attempt"):
        return "after_failed"
    return "after_useless"


def induction_scheme_goal_gate_enabled() -> bool:
    """Optional ``axioms ∧ library ∧ base/step ⊢ G`` check before structural prove."""
    return _flag_enabled("INDUCTION_SCHEME_GOAL_GATE", default="on")


def induction_scheme_prompt_enabled() -> bool:
    """Inject the INDUCTION SCHEME ledger block into lemma prompts."""
    return _flag_enabled("INDUCTION_SCHEME_PROMPT", default="on")


def induction_scheme_prompt_trigger() -> str:
    """When to inject the INDUCTION SCHEME block into LLM prompts.

    ``after_useless`` (default): inject only after a ``useless`` attempt
    (decouples silent solver-side scheme execution from prompt anchoring).
    ``after_failed``: inject after any failed attempt.
    ``always``: inject whenever a cached attempt has proved facts.
    """
    raw = (os.getenv("INDUCTION_SCHEME_PROMPT_TRIGGER") or "after_useless").strip().lower()
    if raw in ("always", "on"):
        return "always"
    if raw in ("after_failed", "after_fail", "failed", "after_attempt"):
        return "after_failed"
    return "after_useless"


def should_inject_scheme_prompt(failed_data: Optional[dict] = None) -> bool:
    """Whether this lemma-generation prompt should include the INDUCTION SCHEME block."""
    if not induction_scheme_enabled() or not induction_scheme_prompt_enabled():
        return False
    trigger = induction_scheme_prompt_trigger()
    if trigger == "always":
        return True
    data = failed_data if isinstance(failed_data, dict) else {}
    attempts = data.get("exp_attempts") or []
    if not isinstance(attempts, list) or not attempts:
        return False
    last = attempts[-1] if isinstance(attempts[-1], dict) else {}
    last_kind = str(last.get("kind") or "")
    if trigger == "after_failed":
        return last_kind in _FAILED_ATTEMPT_KINDS
    return last_kind == "useless"


def induction_scheme_nest_policy() -> str:
    """Scheme→child nest policy: ``cross_sort`` | ``on`` | ``off``."""
    raw = (os.getenv("INDUCTION_SCHEME_NEST") or "cross_sort").strip().lower()
    if raw in _OFF_VALUES:
        return "off"
    if raw in ("on", "all", "any", "same_ok", "same-ok"):
        return "on"
    if raw in ("cross_sort", "cross-sort", "cross"):
        return "cross_sort"
    return "cross_sort"


def induction_scheme_frontier_backup_enabled() -> bool:
    """Optional node-end frontier backup re-prove (default off; superseded by root finish)."""
    return _flag_enabled("INDUCTION_SCHEME_FRONTIER_BACKUP", default="off")


def induction_scheme_pin_base_enabled() -> bool:
    """Whether root-level proved structural ``base@C`` cases are pinned to global Lib (default off)."""
    return _flag_enabled("INDUCTION_SCHEME_PIN_BASE", default="off")


def should_run_induction_scheme(
    failed_data: Optional[dict] = None,
    *,
    scheme_only: bool = False,
    depth: Optional[int] = None,
    goal_name: Optional[str] = None,
    lib_count: Optional[int] = None,
) -> bool:
    """Whether this node/attempt should start a scheme generate+prove round.

    When ``trigger == "root_always"``, root nodes (``depth == 0``) launch
    Phase 1 on Attempt 1 overlapped with the LLM call, while child nodes
    (``depth > 0`` or unspecified) stay on ``after_useless``.
    When ``goal_name`` and ``lib_count`` are provided, skips redundant re-runs
    on the same node if a scheme round already completed for ``goal_name`` and
    the lemma library has not grown since that round finished.
    """
    if not induction_scheme_enabled():
        return False
    if scheme_only:
        return True
    data = failed_data if isinstance(failed_data, dict) else {}
    attempts = data.get("exp_attempts") or []
    if not isinstance(attempts, list):
        attempts = []
    trigger = induction_scheme_trigger()
    if trigger == "always":
        pass
    elif trigger == "root_always":
        if depth == 0:
            pass
        else:
            if not attempts:
                return False
            last = attempts[-1] if isinstance(attempts[-1], dict) else {}
            if str(last.get("kind") or "") != "useless":
                return False
    else:
        if not attempts:
            return False
        last = attempts[-1] if isinstance(attempts[-1], dict) else {}
        last_kind = str(last.get("kind") or "")
        if trigger == "after_failed":
            if last_kind not in _FAILED_ATTEMPT_KINDS:
                return False
        elif last_kind != "useless":
            return False
    if goal_name and lib_count is not None:
        last_counts = data.get("scheme_last_lib_count")
        if isinstance(last_counts, dict) and goal_name in last_counts:
            try:
                if int(last_counts[goal_name]) >= int(lib_count):
                    return False
            except Exception:
                pass
    return True


def unproved_not_invalid_enabled() -> bool:
    """Situation A: useful-but-unproved stays off invalid_lemmas (default on)."""
    return _flag_enabled("UNPROVED_NOT_INVALID")


def ancestor_cycle_filter_enabled() -> bool:
    """Drop candidates α/eq-equivalent to a strict ancestor (path cycle)."""
    return _flag_enabled("ANCESTOR_CYCLE_FILTER")


def ancestor_prompt_enabled() -> bool:
    """Inject PROOF PATH GOALS (CURRENT + strict ancestors) into the user prompt."""
    return _flag_enabled("ANCESTOR_PROMPT")


# Fail-fast / child-budget switches live in lemma_gates.py (same default-on
# pattern). paper.env must set them off / CHILD_LLM_ATTEMPTS=0 / LLM_PARSE_RETRIES=0 / LLM_SCREEN_RETRIES=0.


def normalize_strategy_mode(strategy_mode: str) -> str:
    mode = (strategy_mode or "default").strip().lower().replace("-", "_")
    if mode in ("naive",):
        return "naive"
    if mode in ("zero_shot", "zeroshot"):
        return "zero_shot"
    if mode in ("default_simple", "ours_simple", "simple"):
        return "default_simple"
    if mode in ("default", "ours", ""):
        return "default"
    return "default"


def resolve_prompt_pack(
    strategy_mode: str,
    max_attempts_per_prompt: int,
) -> Dict[str, Any]:
    """Prompt folder, templates, and attempt budget for ``--strategy-mode``.

    ``MAX_ATTEMPTS_PER_PROMPT`` is N (default 3). Paper / ours uses N attempts
    on each of two templates (2N total). Naive uses the single ``prompt_naive``
    template 2N times so the LLM-call budget matches.
    """
    n = max(1, int(max_attempts_per_prompt) or 1)
    mode = normalize_strategy_mode(strategy_mode)
    if mode == "naive":
        strategies = list(NAIVE_PROMPT_STRATEGIES)
        return {
            "mode": mode,
            "folder_path": "./prompts_naive",
            "strategies": strategies,
            "max_attempts_per_prompt": n,
            "total_attempts": n * 2,
        }
    if mode == "default_simple":
        strategies = list(OURS_PROMPT_STRATEGIES)
        return {
            "mode": mode,
            "folder_path": "./prompts_ours_compact",
            "strategies": strategies,
            "max_attempts_per_prompt": n,
            "total_attempts": n * len(strategies),
        }
    strategies = list(OURS_PROMPT_STRATEGIES)
    return {
        "mode": mode,
        "folder_path": "./prompts_ours",
        "strategies": strategies,
        "max_attempts_per_prompt": n,
        "total_attempts": n * len(strategies),
    }


def paper_schedule_prompt(
    strategies: Sequence[str],
    attempt: int,
    max_attempts_per_prompt: int,
) -> str:
    """Paper order: first template for N attempts, then the next, and so on."""
    pool = [s for s in strategies if s]
    if not pool:
        return ""
    per = max(1, int(max_attempts_per_prompt) or 1)
    idx = min(max(0, int(attempt)) // per, len(pool) - 1)
    return pool[idx]

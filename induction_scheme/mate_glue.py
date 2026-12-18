"""Shared Mate_new / Mate_new_vampire hooks for InductionScheme."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from exp_flags import (
    induction_scheme_enabled,
    induction_scheme_mode,
    should_run_induction_scheme,
)

from .constants import MAX_INCREMENTAL_REPROVES
from .dispatch import (
    SchemeSession,
    consume_pending_scheme_close,
    finalize_after_attempt,
    open_obligation_ids_for_reprove,
    run_incremental_scheme_reprove,
    start_incremental_scheme_session,
    start_scheme_session,
)
from .ledger import (
    format_scheme_prompt_block,
    harvest_scheme_proved_to_library,
    harvest_scheme_refuted_to_invalid,
    latest_scheme_attempt,
    save_scheme_attempt,
)
from .types import SchemeRoundResult

ProveFn = Callable[[Path, int, Sequence[str]], object]


def scheme_prove_kwargs_for_backend(backend: str) -> dict:
    """Prove fn + profiles for scheme short-prove / gate / frontier.

    Backend must match usefulness (cvc5 Mate → CVC portfolio; Vampire Mate →
    serial tip→portfolio[+Int reserve] when ``VAMPIRE_SERIAL_DUAL=on``, else
    single ``induction_portfolio``). Scheme Vampire wall adds
    ``VAMPIRE_SERIAL_SCHEME_EXTRA_S`` (default +5).
    """
    name = (backend or "cvc5").strip().lower()
    if name in ("vampire", "vamp"):
        from .constants import VAMPIRE_PROVE_PROFILES
        from .prove import default_vampire_prove

        return {
            "prove_fn": default_vampire_prove,
            "profiles": list(VAMPIRE_PROVE_PROFILES),
        }
    from .constants import PROVE_PROFILES
    from .prove import default_cvc_prove

    return {
        "prove_fn": default_cvc_prove,
        "profiles": list(PROVE_PROFILES),
    }


def _count_llm_lemmas(base_path: Optional[str]) -> int:
    """Count non-scheme (LLM/PCR-proved) lemmas currently in the shared library."""
    if not base_path:
        return 0
    try:
        from proof_context_reuse.obligation_tree import (
            lemma_library_enabled,
            load_lemma_library,
        )
        if not lemma_library_enabled():
            return 0
        items = load_lemma_library(base_path) or []
        return sum(
            1
            for item in items
            if not str((item or {}).get("origin") or "").startswith("scheme:")
        )
    except Exception:
        return 0


def _cached_attempt_for_goal(failed_data: Optional[dict], goal_name: str):
    att = latest_scheme_attempt(failed_data, goal_name=goal_name)
    if att is not None and att.goal_name == goal_name:
        return att
    return None


def maybe_start_scheme_session(
    *,
    failed_data: dict,
    smt_content: str,
    goal_name: str,
    work_dir: Path,
    depth: int,
    max_depth: int,
    current_goal: Optional[str] = None,
    base_path: Optional[str] = None,
    prove_fn: Optional[ProveFn] = None,
    profiles: Optional[Sequence[str]] = None,
) -> Optional[SchemeSession]:
    """Two-phase decoupled GSE launcher.

    - Phase 1 (no cached attempt for ``goal_name``): profile + generate + gate +
      initial short-prove ONCE (gated by ``INDUCTION_SCHEME_TRIGGER``).
    - Phase 2 (cached attempt exists): child nodes (``depth > 0``) never re-run;
      root node (``depth == 0``) incrementally re-proves ONLY remaining open
      obligations whenever ``Lib`` gains new non-scheme (LLM) lemmas, up to
      ``MAX_INCREMENTAL_REPROVES`` times.
    """
    if not induction_scheme_enabled():
        return None

    cached = _cached_attempt_for_goal(failed_data, goal_name)
    if cached is None:
        if not should_run_induction_scheme(failed_data, depth=depth):
            return None
        return start_scheme_session(
            smt_content=smt_content,
            goal_name=goal_name,
            work_dir=work_dir,
            mode=induction_scheme_mode(),
            depth=depth,
            max_depth=max_depth,
            current_goal=current_goal,
            prove_fn=prove_fn,
            profiles=profiles,
        )

    # Cached scheme already exists for this goal_name.
    if depth > 0:
        return None
    if not open_obligation_ids_for_reprove(cached):
        return None
    data = failed_data if isinstance(failed_data, dict) else {}
    inc_runs = int((data.get("scheme_incremental_runs") or {}).get(goal_name, 0))
    if inc_runs >= MAX_INCREMENTAL_REPROVES:
        return None
    last_llm = int((data.get("scheme_last_llm_lib_count") or {}).get(goal_name, 0))
    cur_llm = _count_llm_lemmas(base_path)
    if cur_llm <= last_llm:
        return None
    return start_incremental_scheme_session(
        cached_attempt=cached,
        smt_content=smt_content,
        goal_name=goal_name,
        work_dir=work_dir,
        prove_fn=prove_fn,
        profiles=profiles,
    )


def barrier_and_finalize(
    session: Optional[SchemeSession],
    *,
    load_failed,
    save_failed,
    usefulness_succeeded: bool,
    base_path: Optional[str] = None,
    depth: int = 0,
) -> Optional[SchemeRoundResult]:
    """Wait for scheme short-prove, persist ledger, harvest proved bridges."""
    if session is None:
        return None
    rr = session.wait()
    data = load_failed()
    data = finalize_after_attempt(
        rr, failed_data=data, usefulness_succeeded=usefulness_succeeded,
    )
    if rr is not None and base_path:
        harvest_scheme_proved_to_library(
            rr.attempt, base_path, depth=depth,
        )
        harvest_scheme_refuted_to_invalid(
            rr.attempt, base_path, goal_name=rr.attempt.goal_name,
        )
    if rr is not None and rr.attempt is not None and rr.attempt.goal_name:
        gname = rr.attempt.goal_name
        llm_cnt = _count_llm_lemmas(base_path)
        llm_counts = data.get("scheme_last_llm_lib_count")
        if not isinstance(llm_counts, dict):
            llm_counts = {}
        llm_counts[gname] = llm_cnt
        data["scheme_last_llm_lib_count"] = llm_counts
        if rr.incremental:
            runs = data.get("scheme_incremental_runs")
            if not isinstance(runs, dict):
                runs = {}
            runs[gname] = int(runs.get(gname, 0)) + 1
            data["scheme_incremental_runs"] = runs
    save_failed(data)
    return rr


def scheme_prompt_suffix(
    failed_data: dict,
    *,
    goal_name: Optional[str] = None,
) -> str:
    if not induction_scheme_enabled():
        return ""
    try:
        from exp_flags import should_inject_scheme_prompt
        if not should_inject_scheme_prompt(failed_data):
            return ""
    except Exception:
        pass
    return format_scheme_prompt_block(failed_data, goal_name=goal_name)


def library_for_prompt(
    library: Sequence[Any],
    failed_data: Optional[dict],
    *,
    goal_name: Optional[str] = None,
) -> List[Any]:
    """Library rows for the LLM prompt (hide low-signal pins & shown scheme dups)."""
    if not induction_scheme_enabled():
        return list(library or [])
    exclude_current = True
    try:
        from exp_flags import (
            induction_scheme_prompt_enabled,
            should_inject_scheme_prompt,
        )
        if not induction_scheme_prompt_enabled():
            return list(library or [])
        exclude_current = should_inject_scheme_prompt(failed_data)
    except Exception:
        pass
    from .ledger import filter_library_excluding_current_scheme

    return filter_library_excluding_current_scheme(
        library,
        failed_data,
        goal_name=goal_name,
        exclude_current_scheme=exclude_current,
    )


def try_scheme_close_after_attempt(
    *,
    load_failed,
    save_failed,
    set_outcome,
    goal_name: str,
) -> bool:
    """If pending scheme close was set after this attempt, close the node."""
    data = load_failed()
    reason = consume_pending_scheme_close(data)
    if not reason:
        return False
    save_failed(data)
    set_outcome(kind="scheme", reason=reason, source="induction_scheme")
    logging.info("InductionScheme closed %s (%s) after attempt", goal_name, reason)
    return True


def try_incremental_scheme_close_at_node_end(
    *,
    load_failed,
    save_failed,
    smt_content: str,
    goal_name: str,
    work_dir: Path,
    set_outcome,
    base_path: Optional[str] = None,
    depth: int = 0,
    prove_fn: Optional[ProveFn] = None,
    profiles: Optional[Sequence[str]] = None,
) -> bool:
    """Final root-level Phase-2 check right before root_finish_prove.

    Only fires at ``depth == 0`` when the final attempt added new LLM lemmas to
    ``Lib`` and the cached structural scheme still has open obligations.
    """
    if depth != 0 or not induction_scheme_enabled():
        return False
    data = load_failed()
    cached = _cached_attempt_for_goal(data, goal_name)
    if cached is None or not open_obligation_ids_for_reprove(
        cached, structural_only=True
    ):
        return False
    last_llm = int((data.get("scheme_last_llm_lib_count") or {}).get(goal_name, 0))
    cur_llm = _count_llm_lemmas(base_path)
    if cur_llm <= last_llm:
        return False

    rr = run_incremental_scheme_reprove(
        cached_attempt=cached,
        smt_content=smt_content,
        goal_name=goal_name,
        work_dir=work_dir,
        prove_fn=prove_fn,
        profiles=profiles,
        structural_only=True,
    )
    data = save_scheme_attempt(data, rr.attempt)
    llm_counts = data.get("scheme_last_llm_lib_count")
    if not isinstance(llm_counts, dict):
        llm_counts = {}
    llm_counts[goal_name] = cur_llm
    data["scheme_last_llm_lib_count"] = llm_counts
    if rr.close_parent:
        rr.attempt.closed = True
        rr.attempt.close_reason = "incremental_reprove"
        data = save_scheme_attempt(data, rr.attempt)
        save_failed(data)
        set_outcome(
            kind="scheme", reason="incremental_reprove", source="induction_scheme"
        )
        logging.info(
            "InductionScheme final incremental re-prove closed %s", goal_name
        )
        return True
    save_failed(data)
    return False

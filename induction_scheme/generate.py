"""Generate and structurally validate induction-scheme obligations."""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Set, Tuple

from smt_patterns import normalize_lemma_formula, peel_implication, sexpr_head_args

from problem_profiler import build_problem_profile
from problem_profiler.induction_attempts import (
    _int_binders_used_by_int_recursion,
    _arg_positions_of_var,
    _split_forall,
    _subst_free,
    _vars_used_as_args,
)
from problem_profiler.analyze import structural_rec_arg_positions
from problem_profiler.types import ProblemProfile

from .constants import MAX_VARS
from .types import SchemeAttempt, SchemeObligation

_INT_SORTS = frozenset({"Int"})
_INT_BASE = "0"
_INT_STEP = "(+ 1 _)"


def generate_scheme(
    smt_text: str,
    *,
    goal_name: str = "",
    mode: str = "structural",
    depth: int = 0,
    nest_budget: int = 1,
    current_goal: Optional[str] = None,
) -> SchemeAttempt:
    """Build ≤1 scheme attempt (see ``generate_scheme_candidates`` for both).

    ``mode=both`` returns the *first* ordered candidate without proving; the
    prove path in ``run_scheme_round`` may pick the other if its goal-gate wins.
    """
    cands = generate_scheme_candidates(
        smt_text,
        goal_name=goal_name,
        mode=mode,
        depth=depth,
        nest_budget=nest_budget,
        current_goal=current_goal,
    )
    if cands:
        return cands[0]
    # Skipped placeholder with combined reasons.
    attempt = SchemeAttempt(
        goal_name=goal_name or "",
        mode=(mode or "structural").strip().lower() or "structural",
        depth=depth,
        nest_budget=nest_budget,
        skipped=True,
        skip_reason="no_scheme_candidate",
    )
    return attempt


def generate_scheme_candidates(
    smt_text: str,
    *,
    goal_name: str = "",
    mode: str = "structural",
    depth: int = 0,
    nest_budget: int = 1,
    current_goal: Optional[str] = None,
) -> List[SchemeAttempt]:
    """Return validated structural and/or measure candidates.

    For ``both``, both axes are included when each validates (RC goals order
    measure first). Dispatch short-proves all viable axes and merges
    nest/harvest — it does not pick a single winner by gate alone.
    """
    mode_l = (mode or "structural").strip().lower()
    if mode_l not in ("structural", "measure", "both"):
        return []

    profile = build_problem_profile(smt_text, problem_id=goal_name or "scheme")
    if current_goal:
        goal_raw = normalize_lemma_formula(current_goal)
    else:
        goal_raw = _goal_raw(profile)
    if not goal_raw:
        return []
    binders, matrix = _split_forall(goal_raw)
    if not matrix:
        return []

    def _struct() -> Optional[SchemeAttempt]:
        att = _fill_structural_attempt(
            SchemeAttempt(
                goal_name=goal_name or "",
                mode=mode_l if mode_l != "both" else "structural",
                depth=depth,
                nest_budget=nest_budget,
            ),
            profile,
            binders,
            matrix,
        )
        if att.skipped or not att.validated:
            return None
        return att

    def _meas() -> Optional[SchemeAttempt]:
        att = _fill_measure_attempt(
            SchemeAttempt(
                goal_name=goal_name or "",
                mode=mode_l if mode_l != "both" else "measure",
                depth=depth,
                nest_budget=nest_budget,
            ),
            profile,
            binders,
            matrix,
            smt_text=smt_text,
        )
        if att.skipped or not att.validated:
            return None
        return att

    if mode_l == "structural":
        s = _struct()
        return [s] if s else []
    if mode_l == "measure":
        m = _meas()
        return [m] if m else []

    # both
    s = _struct()
    m = _meas()
    rc_first = _goal_has_recursive_call(profile)
    ordered: List[SchemeAttempt] = []
    if rc_first:
        if m:
            ordered.append(m)
        if s:
            ordered.append(s)
    else:
        if s:
            ordered.append(s)
        if m:
            ordered.append(m)
    return ordered


def _goal_has_recursive_call(profile: ProblemProfile) -> bool:
    goal_syms: Set[str] = set()
    for rec in profile.formulas:
        if rec.formula_id == profile.goal_formula_id or rec.role == "goal":
            goal_syms = set(rec.symbols or [])
            break
    if not goal_syms:
        return False
    for fact in profile.recursion_structure:
        if fact.kind != "recursive_call":
            continue
        if any(p in goal_syms for p in fact.function.split("/") if p):
            return True
    return False


def _fill_structural_attempt(
    attempt: SchemeAttempt,
    profile: ProblemProfile,
    binders: Sequence[Tuple[str, str]],
    matrix: str,
    *,
    forced_choice: Optional[Tuple[str, str]] = None,
) -> SchemeAttempt:
    choice = forced_choice if forced_choice is not None else select_induct_var(profile, binders, matrix)
    if choice is None:
        attempt.skipped = True
        attempt.skip_reason = "no_induct_var"
        return attempt

    var, sort = choice
    attempt.induct_var = var
    attempt.induct_sort = sort

    if sort in _INT_SORTS:
        obligations = _generate_int(binders, matrix, var, sort)
    else:
        obligations = _generate_adt(profile, binders, matrix, var, sort)

    if not obligations:
        attempt.skipped = True
        attempt.skip_reason = "empty_obligations"
        return attempt

    ok, errors = validate_scheme(
        obligations, binders=binders, matrix=matrix, var=var, sort=sort,
        profile=profile,
    )
    attempt.obligations = obligations
    attempt.validated = ok
    attempt.validate_errors = errors
    for obl in obligations:
        obl.validated = ok and not obl.validate_errors
    return attempt


def generate_secondary_structural_candidate(
    smt_text: str,
    *,
    exclude_var: str,
    goal_name: str = "",
    depth: int = 0,
    nest_budget: int = 1,
    current_goal: Optional[str] = None,
) -> Optional[SchemeAttempt]:
    """Build the next-best validated structural attempt excluding ``exclude_var``."""
    profile = build_problem_profile(smt_text, problem_id=goal_name or "scheme")
    if current_goal:
        goal_raw = normalize_lemma_formula(current_goal)
    else:
        goal_raw = _goal_raw(profile)
    if not goal_raw:
        return None
    binders, matrix = _split_forall(goal_raw)
    if not matrix:
        return None

    for var, sort in select_induct_var_candidates(profile, binders, matrix, max_vars=3):
        if var == exclude_var:
            continue
        att = _fill_structural_attempt(
            SchemeAttempt(
                goal_name=goal_name or "",
                mode="structural",
                depth=depth,
                nest_budget=nest_budget,
            ),
            profile,
            binders,
            matrix,
            forced_choice=(var, sort),
        )
        if not att.skipped and att.validated:
            return att
    return None


def _has_nonstructural_recursion_for_sort(
    profile: ProblemProfile,
    sort: str,
) -> bool:
    """True when goal-closure F_G contains a non-structural recursive_call over ``sort``.

    Synthesizing a fresh Int size measure (``__scheme_list_len`` / ``__scheme_adt_size``)
    introduces LIA axioms into otherwise pure-ADT (UFDT) problems; we restrict
    synthetic measures to sorts involved in non-structural recursion while keeping
    all existing signature measures (``len``, ``hsize``, etc.) always eligible.
    """
    from .bridges import _goal_symbol_closure

    closure = set(_goal_symbol_closure(profile))
    fun_sorts = dict(profile.signature.get("fun_sorts") or {})

    for fact in profile.recursion_structure:
        if fact.kind != "recursive_call":
            continue
        funs = [f for f in fact.function.split("/") if f]
        if closure and not any(f in closure for f in funs):
            continue
        for f in funs:
            sig = fun_sorts.get(f) or {}
            if sort in (sig.get("input_sorts") or []):
                return True
        for peer in list(fact.bridge_peers or []):
            sig = fun_sorts.get(peer) or {}
            if sort in (sig.get("input_sorts") or []) or sig.get("return_sort") == sort:
                return True
    return False


def _resolve_measure_for_sort(
    profile: ProblemProfile,
    sort: str,
    existing_mu: Optional[str],
) -> Tuple[Optional[str], str, str, str]:
    """Return ``(mu, ret_sort, prelude, skip_reason)`` for an ADT ``sort``."""
    from .bridges import pick_or_synthesize_measure

    if existing_mu:
        fun_sorts = dict(profile.signature.get("fun_sorts") or {})
        ret = str((fun_sorts.get(existing_mu) or {}).get("return_sort") or "Int")
        prelude = ""
        if ret != "Int":
            prelude = _nat_to_int_prelude(profile, ret) or ""
            if not prelude:
                if _has_nonstructural_recursion_for_sort(profile, sort):
                    mu2, ret2, prelude2 = pick_or_synthesize_measure(profile, sort)
                    if mu2 and ret2 == "Int":
                        return mu2, ret2, prelude2, ""
                return None, "", "", f"no_nat_to_int:{ret}"
        return existing_mu, ret, prelude, ""

    if not _has_nonstructural_recursion_for_sort(profile, sort):
        return None, "", "", "no_measure_fun_structural_only"

    mu, ret, prelude = pick_or_synthesize_measure(profile, sort)
    if not mu:
        return None, "", "", "no_measure_fun"
    return mu, ret, prelude, ""


def _measure_binder_candidates(
    profile: ProblemProfile,
    binders: Sequence[Tuple[str, str]],
    matrix: str,
) -> List[Tuple[str, str, Optional[str]]]:
    """Ordered ``(var, sort, existing_mu)`` candidates across ADT binders (1 per sort).

    Tries the primary measure/structural ADT binder first; if it yields no
    concrete bridges (e.g. a multi-ADT goal whose first binder has no bridges
    while a secondary ADT binder does), callers can fall through to the rest.
    """
    datatypes: Set[str] = set(profile.signature.get("datatypes") or [])
    out: List[Tuple[str, str, Optional[str]]] = []
    seen_sorts: Set[str] = set()

    primary = select_induct_var_for_measure(profile, binders, matrix)
    if primary is not None:
        v, s, mu = primary
        if s not in _INT_SORTS and s not in seen_sorts:
            out.append((v, s, mu))
            seen_sorts.add(s)

    struct = select_induct_var(profile, binders, matrix)
    if struct is not None:
        v, s = struct
        if s not in _INT_SORTS and s in datatypes and s not in seen_sorts:
            out.append((v, s, select_measure_fun(profile, s)))
            seen_sorts.add(s)

    rec_positions = structural_rec_arg_positions(profile)
    struct_funs = _structural_funs(profile)
    conclusion = _matrix_conclusion(matrix)
    rest: List[Tuple[int, int, int, str, str, Optional[str]]] = []
    for idx, (var, sort) in enumerate(binders):
        if sort not in datatypes or sort in _INT_SORTS or sort in seen_sorts:
            continue
        mu = select_measure_fun(profile, sort)
        sc, _, _ = _adt_induct_score(
            var,
            sort,
            matrix=matrix,
            conclusion=conclusion,
            struct_funs=struct_funs,
            rec_positions=rec_positions,
            binder_index=idx,
        )
        rest.append((1 if mu else 0, sc, -idx, var, sort, mu))
    rest.sort(key=lambda t: (-t[0], -t[1], -t[2]))
    for _, _, _, var, sort, mu in rest:
        if sort in seen_sorts:
            continue
        seen_sorts.add(sort)
        out.append((var, sort, mu))
    return out


def _fill_measure_attempt(
    attempt: SchemeAttempt,
    profile: ProblemProfile,
    binders: Sequence[Tuple[str, str]],
    matrix: str,
    *,
    smt_text: str = "",
) -> SchemeAttempt:
    del smt_text
    from .bridges import generate_bridge_obligations

    candidates = _measure_binder_candidates(profile, binders, matrix)
    if not candidates:
        attempt.skipped = True
        attempt.skip_reason = "no_measure_induct_var"
        return attempt

    chosen: Optional[Tuple[str, str, str, str, str, bool, List[SchemeObligation]]] = None
    last_skip_reason = "no_measure_bridges"
    first_meta: Optional[Tuple[str, str, str, str, str]] = None

    for var, sort, existing_mu in candidates:
        mu, ret, prelude, err_reason = _resolve_measure_for_sort(
            profile, sort, existing_mu,
        )
        if not mu:
            if not first_meta:
                last_skip_reason = err_reason or "no_measure_fun"
            continue
        if first_meta is None:
            first_meta = (var, sort, mu, ret, prelude)
        use_nat = bool(prelude) and "__scheme_nat_to_int" in prelude
        bridges = generate_bridge_obligations(
            profile,
            binders=binders,
            matrix=matrix,
            induct_var=var,
            induct_sort=sort,
            measure_fun=mu,
            measure_ret_sort=ret,
            use_nat_to_int=use_nat,
        )
        if bridges:
            chosen = (var, sort, mu, ret, prelude, use_nat, bridges)
            break

    if chosen is None:
        if first_meta is not None:
            var, sort, mu, ret, prelude = first_meta
            attempt.induct_var = var
            attempt.induct_sort = sort
            attempt.measure_fun = mu
            attempt.measure_ret_sort = ret
            attempt.measure_prelude = prelude
            if attempt.mode not in ("measure", "both"):
                attempt.mode = "measure"
            last_skip_reason = "no_measure_bridges"
        attempt.skipped = True
        attempt.skip_reason = last_skip_reason
        return attempt

    var, sort, mu, ret, prelude, use_nat, bridges = chosen
    attempt.induct_var = var
    attempt.induct_sort = sort
    attempt.measure_fun = mu
    attempt.measure_ret_sort = ret
    attempt.measure_prelude = prelude
    if attempt.mode not in ("measure", "both"):
        attempt.mode = "measure"

    nonneg = _generate_measure_nonneg(
        var, sort, mu, use_nat_to_int=use_nat,
    )
    obligations = ([nonneg] if nonneg else []) + bridges
    attempt.bridge_primary = True

    if not obligations:
        attempt.skipped = True
        attempt.skip_reason = "empty_measure_obligations"
        return attempt

    ok, errors = validate_scheme(
        obligations, binders=binders, matrix=matrix, var=var, sort=sort,
        profile=profile,
    )
    attempt.obligations = obligations
    attempt.validated = ok
    attempt.validate_errors = errors
    for obl in obligations:
        obl.validated = ok and not obl.validate_errors
    return attempt


def _is_measure_return_sort(profile: ProblemProfile, ret_sort: str) -> bool:
    """True for SMT-LIB ``Int`` or any Peano-shaped ADT (1 nullary + 1 unary rec ctor)."""
    if not ret_sort:
        return False
    if ret_sort in _INT_SORTS:
        return True
    return _nat_zero_succ(profile, ret_sort) is not None


def _collect_ite_leaves(expr: str) -> List[str]:
    """Flatten nested ``ite`` / ``let`` expressions to their value leaf branches."""
    t = (expr or "").strip()
    if not t.startswith("("):
        return [t]
    head, args = sexpr_head_args(t)
    if head == "ite" and len(args) == 3:
        return _collect_ite_leaves(args[1]) + _collect_ite_leaves(args[2])
    if head == "let" and len(args) >= 2:
        return _collect_ite_leaves(args[-1])
    return [t]


def _measure_step_rhs_matches(
    rhs: str,
    *,
    name: str,
    ret_sort: str,
    ret_step_ops: Set[str],
) -> Tuple[bool, int]:
    """Check whether ``rhs`` folds recursive ``(name ...)`` calls via a step op."""
    t = (rhs or "").strip()
    needle = f"({name} "
    if needle not in t:
        return False, 0
    if not t.startswith("("):
        return False, 0
    head, args = sexpr_head_args(t)
    if not head or head not in ret_step_ops:
        return False, 0
    self_apps = t.count(needle)
    if head == "+":
        # Require an explicit positive increment (e.g. + 1 ...) or combining >=2 sub-measures.
        has_pos_const = any(
            a.strip().isdigit() and int(a.strip()) > 0
            for a in args
        )
        if not (has_pos_const or self_apps >= 2):
            return False, 0
    return True, self_apps


def _measure_defn_score(profile: ProblemProfile, name: str, sort: str) -> int:
    """Score how much unary ``name : sort -> ret`` looks like a size via defining equations.

    Purely structural (zero symbol-name heuristics): inspects constructor-pattern
    LHS and selector/``ite`` defining equations against ``Int`` (``0`` / ``+``)
    or Peano-shaped return ADTs (nullary zero / unary successor / binary ret op).
    Returns 0 unless both a zero-like base case and a recursive step case exist.
    """
    if not name or not sort:
        return 0
    fun_sorts = dict(profile.signature.get("fun_sorts") or {})
    meta = fun_sorts.get(name) or {}
    inputs = [str(s) for s in (meta.get("input_sorts") or [])]
    ret = str(meta.get("return_sort") or "")
    if len(inputs) != 1 or inputs[0] != sort:
        return 0
    if not _is_measure_return_sort(profile, ret):
        return 0

    dt = {
        str(k): [str(x) for x in (v or [])]
        for k, v in (profile.signature.get("datatype_constructors") or {}).items()
    }
    arities = {
        str(k): [str(x) for x in (v or [])]
        for k, v in (profile.signature.get("constructor_arities") or {}).items()
    }
    ctors = set(dt.get(sort) or [])
    if not ctors:
        return 0
    base_ctors = {
        c for c in ctors
        if not any(s == sort for s in (arities.get(c) or []))
    }
    rec_ctors = {
        c for c in ctors
        if any(s == sort for s in (arities.get(c) or []))
    }
    if not base_ctors or not rec_ctors:
        return 0

    ret_zeros: Set[str] = set()
    ret_step_ops: Set[str] = set()
    if ret in _INT_SORTS:
        ret_zeros.add("0")
        ret_step_ops.add("+")
    else:
        pair = _nat_zero_succ(profile, ret)
        if pair is None:
            return 0
        z_ctor, s_ctor = pair
        ret_zeros.add(z_ctor)
        ret_step_ops.add(s_ctor)
        # Any binary ret × ret → ret operator (e.g. Peano addition) can fold sub-measures.
        for fn, fmeta in fun_sorts.items():
            fins = [str(x) for x in (fmeta.get("input_sorts") or [])]
            fret = str(fmeta.get("return_sort") or "")
            if len(fins) == 2 and fins[0] == ret and fins[1] == ret and fret == ret:
                ret_step_ops.add(fn)

    base_hit = False
    step_hit = False
    step_self_apps = 0

    def _strip_forall(body: str) -> str:
        cur = (body or "").strip()
        while cur.startswith("(forall"):
            _h, args = sexpr_head_args(cur)
            if len(args) < 2:
                break
            cur = args[-1].strip()
        return cur

    for rec in profile.formulas:
        if rec.role == "goal" or rec.role_source in ("lemma_library", "attempt_feedback"):
            continue
        raw = (rec.raw or "").strip()
        if not raw:
            continue
        body = peel_implication(_strip_forall(raw)).strip()
        if not body.startswith("(="):
            continue
        _eq, args = sexpr_head_args(body)
        if len(args) < 2:
            continue
        lhs, rhs = args[0].strip(), args[1].strip()
        if not lhs.startswith("("):
            continue
        head, lhs_args = sexpr_head_args(lhs)
        if head != name or len(lhs_args) != 1:
            continue
        arg0 = lhs_args[0].strip()

        # Style 1: constructor-pattern LHS.
        lhs_ctor = None
        if arg0 in ctors:
            lhs_ctor = arg0
        elif arg0.startswith("("):
            ch, _ = sexpr_head_args(arg0)
            if ch in ctors:
                lhs_ctor = ch

        if lhs_ctor in base_ctors:
            if any(leaf in ret_zeros for leaf in _collect_ite_leaves(rhs)):
                base_hit = True
            continue
        if lhs_ctor in rec_ctors:
            for leaf in _collect_ite_leaves(rhs):
                ok_step, apps = _measure_step_rhs_matches(
                    leaf, name=name, ret_sort=ret, ret_step_ops=ret_step_ops,
                )
                if ok_step:
                    step_hit = True
                    step_self_apps = max(step_self_apps, apps)
            continue

        # Style 2: selector/tester `ite` LHS — (= (f x) (ite (is-C x) ... 0))
        if not arg0.startswith("("):
            for leaf in _collect_ite_leaves(rhs):
                if leaf in ret_zeros:
                    base_hit = True
                    continue
                ok_step, apps = _measure_step_rhs_matches(
                    leaf, name=name, ret_sort=ret, ret_step_ops=ret_step_ops,
                )
                if ok_step:
                    step_hit = True
                    step_self_apps = max(step_self_apps, apps)

    if not (base_hit and step_hit):
        return 0

    score = 60 + min(24, step_self_apps * 8)
    return score


def select_measure_fun(profile: ProblemProfile, sort: str) -> Optional[str]:
    """Pick unary ``μ : sort → Int/Peano`` strictly from defining equations.

    Requires unary domain ``sort``, an ``Int`` or Peano-shaped return sort, and
    defining equations exhibiting both a zero base case and a recursive step
    increment/fold. Zero symbol-name heuristics; ties break by return sort
    (``Int`` preferred), structural observer status, and SMT declaration order
    (preserving α-renaming invariance).
    """
    if not sort:
        return None
    fun_sorts = dict(profile.signature.get("fun_sorts") or {})
    decl_order = [str(f) for f in (profile.signature.get("functions") or [])]
    decl_rank = {fn: i for i, fn in enumerate(decl_order)}
    obs_by_name = {obs.function: obs for obs in profile.observer_candidates}

    candidates: List[Tuple[int, int, int, int, str]] = []
    seen: Set[str] = set()

    def consider(name: str) -> None:
        if not name or name in seen:
            return
        seen.add(name)
        meta = fun_sorts.get(name) or {}
        inputs = [str(s) for s in (meta.get("input_sorts") or [])]
        ret = str(meta.get("return_sort") or "")
        if len(inputs) != 1 or inputs[0] != sort:
            return
        if not _is_measure_return_sort(profile, ret):
            return
        defn = _measure_defn_score(profile, name, sort)
        if defn <= 0:
            return
        int_pref = 1 if ret in _INT_SORTS else 0
        obs = obs_by_name.get(name)
        obs_pref = 2 if (obs and obs.evidence_level == "structural") else (1 if obs else 0)
        order_idx = decl_rank.get(name, len(decl_order))
        candidates.append((defn, int_pref, obs_pref, -order_idx, name))

    for name in decl_order:
        consider(name)
    for name in fun_sorts:
        consider(name)

    if not candidates:
        return None
    candidates.sort(key=lambda t: (-t[0], -t[1], -t[2], -t[3]))
    return candidates[0][4]


def select_induct_var_for_measure(
    profile: ProblemProfile,
    binders: Sequence[Tuple[str, str]],
    matrix: str,
) -> Optional[Tuple[str, str, str]]:
    """Return ``(var, sort, measure_fun)`` for an *existing* size-like symbol.

    Prefer the structural induct var when it admits a measure; else any ADT
    binder with a measure. Callers may synthesize ``__scheme_list_len`` /
    ``__scheme_adt_size`` when this returns None (see ``_fill_measure_attempt``).
    """
    datatypes: Set[str] = set(profile.signature.get("datatypes") or [])
    struct_choice = select_induct_var(profile, binders, matrix)
    if struct_choice is not None:
        var, sort = struct_choice
        if sort not in _INT_SORTS:
            mu = select_measure_fun(profile, sort)
            if mu:
                return (var, sort, mu)

    scored: List[Tuple[int, str, str, str]] = []
    rec_positions = structural_rec_arg_positions(profile)
    struct_funs = _structural_funs(profile)
    conclusion = _matrix_conclusion(matrix)
    for idx, (var, sort) in enumerate(binders):
        if sort not in datatypes:
            continue
        mu = select_measure_fun(profile, sort)
        if not mu:
            continue
        sc, _, _ = _adt_induct_score(
            var,
            sort,
            matrix=matrix,
            conclusion=conclusion,
            struct_funs=struct_funs,
            rec_positions=rec_positions,
            binder_index=idx,
        )
        scored.append((sc, var, sort, mu))
    if not scored:
        return None
    scored.sort(key=lambda t: (-t[0], t[1]))
    _, var, sort, mu = scored[0]
    return (var, sort, mu)


def _nat_zero_succ(
    profile: ProblemProfile, nat_sort: str,
) -> Optional[Tuple[str, str]]:
    """Return ``(zero_ctor, succ_ctor)`` for a Peano-like datatype."""
    dt_ctors = {
        str(k): [str(x) for x in (v or [])]
        for k, v in (profile.signature.get("datatype_constructors") or {}).items()
    }
    arities = {
        str(k): list(v or [])
        for k, v in (profile.signature.get("constructor_arities") or {}).items()
    }
    ctors = list(dt_ctors.get(nat_sort) or [])
    if not ctors:
        return None
    zeros = [c for c in ctors if not arities.get(c)]
    succs = [
        c for c in ctors
        if arities.get(c) == [nat_sort]
    ]
    if len(zeros) == 1 and len(succs) == 1:
        return zeros[0], succs[0]
    return None


def _nat_to_int_prelude(profile: ProblemProfile, nat_sort: str) -> Optional[str]:
    pair = _nat_zero_succ(profile, nat_sort)
    if pair is None:
        return None
    zero, succ = pair
    fun = "__scheme_nat_to_int"
    return (
        f"; induction scheme Nat→Int for measure comparisons\n"
        f"(declare-fun {fun} ({nat_sort}) Int)\n"
        f"(assert (= ({fun} {zero}) 0))\n"
        f"(assert (forall ((__n {nat_sort})) "
        f"(= ({fun} ({succ} __n)) (+ 1 ({fun} __n)))))\n"
    )


def _measure_term(measure_fun: str, arg: str, *, use_nat_to_int: bool) -> str:
    raw = f"({measure_fun} {arg})"
    if use_nat_to_int:
        return f"(__scheme_nat_to_int {raw})"
    return raw


def _generate_measure_nonneg(
    var: str,
    sort: str,
    measure_fun: str,
    *,
    use_nat_to_int: bool = False,
) -> Optional[SchemeObligation]:
    """Optional μ≥0 side obligation (cheap; often short-proves).

    Historical note: an abstract WF obligation
    ``(∀y. μ(y)<μ(x)⇒P[y]) ⇒ P[x]`` used to be generated alongside this
    (see git history / ``_generate_measure``). It was dropped — CVC almost
    never discharges it on bottleneck goals, and concrete bridges replace it.
    """
    mu_x = _measure_term(measure_fun, var, use_nat_to_int=use_nat_to_int)
    nonneg = normalize_lemma_formula(
        f"(forall (({var} {sort})) (>= {mu_x} 0))"
    )
    return SchemeObligation(
        obl_id="measure_nonneg",
        kind="measure",
        ctor="nonneg",
        formula=nonneg,
        induct_var=var,
        induct_sort=sort,
        inst_term=var,
    )


def _generate_measure(
    binders: Sequence[Tuple[str, str]],
    matrix: str,
    var: str,
    sort: str,
    measure_fun: str,
    *,
    ret_sort: str = "Int",
    use_nat_to_int: bool = False,
) -> List[SchemeObligation]:
    """Retired: abstract WF + nonneg. Kept as a no-op stub for import traces.

    Prefer ``_generate_measure_nonneg`` + ``generate_bridge_obligations``.
    """
    del binders, matrix, ret_sort
    obl = _generate_measure_nonneg(
        var, sort, measure_fun, use_nat_to_int=use_nat_to_int,
    )
    return [obl] if obl else []


def _matrix_conclusion(matrix: str) -> str:
    """Peel a top-level implication; prefer consequent for induct-var scoring."""
    if not matrix or not matrix.startswith("("):
        return matrix
    head, args = sexpr_head_args(matrix)
    if head == "=>" and len(args) >= 2:
        return args[-1]
    return matrix


def _adt_induct_score(
    var: str,
    sort: str,
    *,
    matrix: str,
    conclusion: str,
    struct_funs: Set[str],
    rec_positions: Dict[str, Set[int]],
    binder_index: int,
) -> Tuple[int, int, int]:
    """Higher is better. Tie-break: earlier binder (smaller index).

    Priority among structural ADT candidates:
    1. Occupies a **defining recursive argument position** of a structural fun
       in the goal **conclusion** (not only antecedent / parameter slots).
    2. Same, counted over the full matrix.
    3. Soft: any structural-fun argument occurrence (legacy coverage).
    """
    del sort  # sort kept for call-site symmetry; positions dominate type heuristics
    rec_conc = 0
    param_conc = 0
    rec_all = 0
    param_all = 0
    any_all = 0
    for fun in struct_funs:
        rpos = rec_positions.get(fun) or set()
        for i in _arg_positions_of_var(conclusion, fun, var):
            if i in rpos:
                rec_conc += 1
            else:
                param_conc += 1
        for i in _arg_positions_of_var(matrix, fun, var):
            if i in rpos:
                rec_all += 1
            else:
                param_all += 1
        if var in _vars_used_as_args(matrix, fun, {var}):
            any_all += 1

    # Strong preference: conclusion recursive slots; parameters get little credit.
    score = (
        20 * rec_conc
        + 4 * rec_all
        + 1 * any_all
        - 3 * param_conc
        - 1 * param_all
    )
    return (score, -binder_index, binder_index)


def _rank_adt_induct_vars(
    candidates: Sequence[Tuple[str, str]],
    matrix: str,
    struct_funs: Set[str],
    rec_positions: Dict[str, Set[int]],
) -> List[Tuple[str, str]]:
    conclusion = _matrix_conclusion(matrix)
    ranked = sorted(
        enumerate(candidates),
        key=lambda it: _adt_induct_score(
            it[1][0],
            it[1][1],
            matrix=matrix,
            conclusion=conclusion,
            struct_funs=struct_funs,
            rec_positions=rec_positions,
            binder_index=it[0],
        ),
        reverse=True,
    )
    return [pair for _, pair in ranked]


def _best_adt_induct_var(
    candidates: Sequence[Tuple[str, str]],
    matrix: str,
    struct_funs: Set[str],
    rec_positions: Dict[str, Set[int]],
) -> Tuple[str, str]:
    return _rank_adt_induct_vars(candidates, matrix, struct_funs, rec_positions)[0]


def select_induct_var_candidates(
    profile: ProblemProfile,
    binders: Sequence[Tuple[str, str]],
    matrix: str,
    *,
    max_vars: int = 2,
) -> List[Tuple[str, str]]:
    """Return up to ``max_vars`` ranked structural induction variables.

    The first element always matches ``select_induct_var``. Secondary variables
    allow structural induction to fall back cleanly on multi-variable goals
    (e.g. symmetric algebraic properties) when the primary axis does not close.
    """
    if max_vars <= 0:
        return []
    datatypes: Set[str] = set(profile.signature.get("datatypes") or [])
    struct_funs = _structural_funs(profile)
    nonstruct_funs = _nonstructural_funs(profile)
    goal_syms = _goal_symbols(profile)
    rec_positions = structural_rec_arg_positions(profile)

    adt_struct: List[Tuple[str, str]] = []
    adt_nonstruct_only: Set[str] = set()
    for var, sort in binders:
        if sort not in datatypes:
            continue
        used_by_struct = False
        used_by_nonstruct = False
        for fun in struct_funs:
            if var in _vars_used_as_args(matrix, fun, {var}):
                used_by_struct = True
                break
        for fun in nonstruct_funs:
            if var in _vars_used_as_args(matrix, fun, {var}):
                used_by_nonstruct = True
                break
        if used_by_struct:
            adt_struct.append((var, sort))
        elif used_by_nonstruct and not used_by_struct:
            adt_nonstruct_only.add(var)

    out: List[Tuple[str, str]] = []
    seen_vars: Set[str] = set()

    def _extend(pairs: Sequence[Tuple[str, str]]) -> None:
        for v, s in pairs:
            if v in seen_vars:
                continue
            seen_vars.add(v)
            out.append((v, s))
            if len(out) >= max_vars:
                return

    if adt_struct:
        _extend(_rank_adt_induct_vars(adt_struct, matrix, struct_funs, rec_positions))
        if len(out) >= max_vars:
            return out

    fun_sorts = dict(profile.signature.get("fun_sorts") or {})
    struct_input_sorts: Set[str] = set()
    for fun in struct_funs:
        meta = fun_sorts.get(fun) or {}
        for s in meta.get("input_sorts") or []:
            struct_input_sorts.add(str(s))

    adt_fallback: List[Tuple[str, str]] = []
    for var, sort in binders:
        if sort not in datatypes or var in seen_vars:
            continue
        if var in adt_nonstruct_only and sort not in struct_input_sorts:
            continue
        if sort not in struct_input_sorts and _sort_is_nonstructural_only(
            profile, sort, goal_syms
        ):
            continue
        if sort in struct_input_sorts or struct_funs:
            adt_fallback.append((var, sort))

    if adt_fallback:
        preferred = [(v, s) for v, s in adt_fallback if s in struct_input_sorts]
        rest = [(v, s) for v, s in adt_fallback if s not in struct_input_sorts]
        if preferred:
            _extend(_rank_adt_induct_vars(preferred, matrix, struct_funs, rec_positions))
        if len(out) < max_vars and rest:
            _extend(_rank_adt_induct_vars(rest, matrix, struct_funs, rec_positions))
        if len(out) >= max_vars:
            return out

    int_ok = _int_binders_used_by_int_recursion(profile, binders, matrix)
    int_pairs = [
        (var, sort) for var, sort in binders
        if sort in _INT_SORTS and var in int_ok and var not in seen_vars
    ]
    if int_pairs:
        _extend(int_pairs)

    return out[:max_vars]


def select_induct_var(
    profile: ProblemProfile,
    binders: Sequence[Tuple[str, str]],
    matrix: str,
) -> Optional[Tuple[str, str]]:
    """Prefer structural-recursion ADT args; else Peano Int; skip non-structural.

    Among several ADT binders, prefer those that occupy **recursive argument
    positions** (from defining equations) of structural functions in the
    goal conclusion — e.g. ``xs`` in ``(append xs ys)``, not parameter ``ys``.
    """
    cands = select_induct_var_candidates(profile, binders, matrix, max_vars=1)
    return cands[0] if cands else None


def peek_structural_induct_sort(
    smt_text: str,
    goal_formula: str,
    *,
    goal_name: str = "",
) -> Optional[str]:
    """Sort ``select_induct_var`` would pick for ``goal_formula`` (no obligations)."""
    formula = normalize_lemma_formula(goal_formula or "")
    if not formula:
        return None
    profile = build_problem_profile(smt_text, problem_id=goal_name or "scheme_peek")
    binders, matrix = _split_forall(formula)
    if not matrix:
        matrix = formula
        binders = []
    if not binders and matrix.startswith("(forall"):
        binders, matrix = _split_forall(matrix)
    choice = select_induct_var(profile, binders, matrix)
    return choice[1] if choice else None


def validate_scheme(
    obligations: Sequence[SchemeObligation],
    *,
    binders: Sequence[Tuple[str, str]],
    matrix: str,
    var: str,
    sort: str,
    profile: Optional[ProblemProfile] = None,
) -> Tuple[bool, List[str]]:
    """Structural checks only — no solver gate ``base∧step ⊢ G``."""
    errors: List[str] = []
    if not obligations:
        return False, ["empty"]

    binder_vars = {v for v, _ in binders}
    if var not in binder_vars:
        errors.append(f"var_not_in_binders:{var}")

    ctor_arities: Dict[str, List[str]] = {}
    if profile is not None:
        ctor_arities = {
            str(k): list(v or [])
            for k, v in (profile.signature.get("constructor_arities") or {}).items()
        }

    for obl in obligations:
        obl.validate_errors = []
        if not obl.formula or not obl.formula.strip().startswith("("):
            errors.append(f"illformed:{obl.obl_id}")
            obl.validate_errors.append("illformed")
            continue

        if obl.kind == "measure":
            # Measure obligations are not ctor substitutions of the matrix.
            continue

        # Non-nullary constructors must appear applied, never as bare constants.
        ar = ctor_arities.get(obl.ctor)
        if ar is None:
            # Int Peano uses synthetic ctors 0 / (+ 1 _).
            ar = [] if obl.ctor == _INT_BASE else (
                ["Int"] if obl.ctor == _INT_STEP else None
            )
        if ar is not None and len(ar) > 0:
            term = (obl.inst_term or obl.ctor).strip()
            if not term.startswith("("):
                errors.append(f"bare_ctor:{obl.obl_id}:{obl.ctor}")
                obl.validate_errors.append("bare_ctor")
            elif obl.ctor not in term:
                errors.append(f"ctor_missing_in_term:{obl.obl_id}")
                obl.validate_errors.append("ctor_missing_in_term")

        if not _matrix_consistent(obl, binders, matrix, var):
            errors.append(f"subst_mismatch:{obl.obl_id}")
            obl.validate_errors.append("subst_mismatch")

    measure_only = bool(obligations) and all(o.kind == "measure" for o in obligations)
    if measure_only:
        kinds = {o.ctor for o in obligations}
        bridge_ctors = kinds - {"nonneg", "wf"}
        if not bridge_ctors:
            # Abstract WF retired; measure schemes must carry concrete bridges.
            errors.append("missing_measure_bridges")
            return (len(errors) == 0), errors
        return (len(errors) == 0), errors

    if sort in _INT_SORTS:
        kinds = {(o.kind, o.ctor) for o in obligations}
        if ("base", _INT_BASE) not in kinds:
            errors.append("missing_base@0")
        if ("step", _INT_STEP) not in kinds:
            errors.append("missing_step@+1")
    else:
        expected = set()
        if profile is not None:
            dt_ctors = dict(profile.signature.get("datatype_constructors") or {})
            expected = set(dt_ctors.get(sort) or [])
            if not expected:
                for c, ar in ctor_arities.items():
                    if not ar or sort in ar:
                        expected.add(c)
        covered = {o.ctor for o in obligations}
        if expected and not expected.issubset(covered):
            missing = sorted(expected - covered)
            errors.append("incomplete_ctors:" + ",".join(missing))
        # Must not claim success with zero obligations for a non-empty datatype.
        if expected and not obligations:
            errors.append("empty_cover")

    return (len(errors) == 0), errors


def _generate_adt(
    profile: ProblemProfile,
    binders: Sequence[Tuple[str, str]],
    matrix: str,
    var: str,
    sort: str,
) -> List[SchemeObligation]:
    ctor_arities: Dict[str, List[str]] = dict(
        profile.signature.get("constructor_arities") or {}
    )
    dt_ctors: Dict[str, List[str]] = {
        str(k): [str(x) for x in (v or [])]
        for k, v in (profile.signature.get("datatype_constructors") or {}).items()
    }
    allowed = list(dt_ctors.get(sort) or [])
    if not allowed:
        for c, ar in sorted(ctor_arities.items()):
            if not ar or sort in ar:
                allowed.append(c)
    out: List[SchemeObligation] = []
    for ctor in allowed:
        arg_sorts = list(ctor_arities.get(ctor) or [])
        if sort not in arg_sorts:
            # Non-recursive ctor on ``sort``: still apply foreign-sort args
            # (e.g. Z.P : Nat → Z must become ``(P _b0)``, never bare ``P``).
            formula, inst_term = _make_base_formula(
                binders, matrix, var, ctor, arg_sorts,
            )
            out.append(SchemeObligation(
                obl_id=f"base_{ctor}",
                kind="base",
                ctor=ctor,
                formula=formula,
                induct_var=var,
                induct_sort=sort,
                inst_term=inst_term,
            ))
            continue
        formula, inst_term = _make_step_formula(
            binders, matrix, var, sort, ctor, arg_sorts,
        )
        if not formula:
            continue
        out.append(SchemeObligation(
            obl_id=f"step_{ctor}",
            kind="step",
            ctor=ctor,
            formula=formula,
            induct_var=var,
            induct_sort=sort,
            inst_term=inst_term,
        ))
    _ = MAX_VARS
    return out


def _generate_int(
    binders: Sequence[Tuple[str, str]],
    matrix: str,
    var: str,
    sort: str,
) -> List[SchemeObligation]:
    base_f = _instantiate_goal(binders, matrix, var, _INT_BASE)
    step_f, step_term = _make_int_step_formula(binders, matrix, var)
    out = [
        SchemeObligation(
            obl_id="base_0",
            kind="base",
            ctor=_INT_BASE,
            formula=base_f,
            induct_var=var,
            induct_sort=sort,
            inst_term=_INT_BASE,
        ),
    ]
    if step_f:
        out.append(SchemeObligation(
            obl_id="step_s",
            kind="step",
            ctor=_INT_STEP,
            formula=step_f,
            induct_var=var,
            induct_sort=sort,
            inst_term=step_term,
        ))
    return out


def _fresh_name(prefix: str, used: Set[str]) -> str:
    name = prefix
    n = 0
    while name in used:
        n += 1
        name = f"{prefix}_{n}"
    used.add(name)
    return name


def _make_base_formula(
    binders: Sequence[Tuple[str, str]],
    matrix: str,
    var: str,
    ctor: str,
    arg_sorts: Sequence[str],
) -> Tuple[str, str]:
    """Case obligation for a non-recursive constructor (possibly with args)."""
    used = {v for v, _ in binders}
    fresh_args: List[str] = []
    fresh_binders: List[Tuple[str, str]] = []
    for i, asort in enumerate(arg_sorts):
        name = _fresh_name(f"_b{i}", used)
        fresh_args.append(name)
        fresh_binders.append((name, asort))
    inst_term = f"({ctor} {' '.join(fresh_args)})" if fresh_args else ctor
    body = _subst_free(matrix, {var: inst_term})
    outer = [(v, s) for v, s in binders if v != var] + fresh_binders
    if not outer:
        return normalize_lemma_formula(body), inst_term
    parts = " ".join(f"({v} {s})" if s else f"({v})" for v, s in outer)
    return normalize_lemma_formula(f"(forall ({parts}) {body})"), inst_term


def _make_int_step_formula(
    binders: Sequence[Tuple[str, str]],
    matrix: str,
    var: str,
) -> Tuple[Optional[str], str]:
    ih = matrix
    step_term = f"(+ 1 {var})"
    concl = _subst_free(matrix, {var: step_term})
    body = f"(=> {ih} {concl})"
    parts = " ".join(f"({v} {s})" if s else f"({v})" for v, s in binders)
    return normalize_lemma_formula(f"(forall ({parts}) {body})"), step_term


def _make_step_formula(
    binders: Sequence[Tuple[str, str]],
    matrix: str,
    var: str,
    sort: str,
    ctor: str,
    arg_sorts: Sequence[str],
) -> Tuple[Optional[str], str]:
    """``(forall (…) (=> (and P[t_i]…) P[C(...)]))`` for recursive positions."""
    used = {v for v, _ in binders}
    fresh_args: List[str] = []
    fresh_binders: List[Tuple[str, str]] = []
    rec_vars: List[str] = []
    for i, asort in enumerate(arg_sorts):
        name = _fresh_name(f"_ih{i}", used)
        fresh_args.append(name)
        fresh_binders.append((name, asort))
        if asort == sort:
            rec_vars.append(name)
    if not rec_vars:
        return None, ""
    ctor_term = f"({ctor} {' '.join(fresh_args)})" if fresh_args else ctor
    ihs = [_subst_free(matrix, {var: rv}) for rv in rec_vars]
    if len(ihs) == 1:
        ih_body = ihs[0]
    else:
        ih_body = "(and " + " ".join(ihs) + ")"
    concl = _subst_free(matrix, {var: ctor_term})
    body = f"(=> {ih_body} {concl})"
    outer = [(v, s) for v, s in binders if v != var] + fresh_binders
    parts = " ".join(f"({v} {s})" if s else f"({v})" for v, s in outer)
    return normalize_lemma_formula(f"(forall ({parts}) {body})"), ctor_term


def _instantiate_goal(
    binders: Sequence[Tuple[str, str]],
    matrix: str,
    var: str,
    term: str,
) -> str:
    body = _subst_free(matrix, {var: term})
    kept = [(v, s) for v, s in binders if v != var]
    if not kept:
        return normalize_lemma_formula(body)
    parts = " ".join(f"({v} {s})" if s else f"({v})" for v, s in kept)
    return normalize_lemma_formula(f"(forall ({parts}) {body})")


def _peel_forall_body(formula: str) -> str:
    text = (formula or "").strip()
    if not text.startswith("("):
        return text
    head, args = sexpr_head_args(text)
    if head == "forall" and args:
        return args[-1]
    return text


def _matrix_consistent(
    obl: SchemeObligation,
    binders: Sequence[Tuple[str, str]],
    matrix: str,
    var: str,
) -> bool:
    """Obligation body must be matrix[var:=inst] (step: under a top-level =>)."""
    body = _peel_forall_body(obl.formula or "")
    inst = (obl.inst_term or obl.ctor).strip()
    if not inst:
        return False
    expected = _subst_free(matrix, {var: inst})
    if obl.kind == "base":
        # Do NOT peel => — the whole matrix instance is the base obligation.
        return _formulas_alpha_eq_matrix(body, expected)
    # step: (=> IH* concl) with concl == matrix[var:=ctor_term]
    bh, ba = sexpr_head_args(body) if body.strip().startswith("(") else (None, [])
    if bh not in ("=>", "implies") or len(ba) < 2:
        return False
    concl = ba[-1]
    if not _formulas_alpha_eq_matrix(concl, expected):
        return False
    # IH side must mention at least one recursive subterm variable (_ih*).
    ih = ba[0]
    return "_ih" in ih or var in ih


def _formulas_alpha_eq_matrix(left: str, right: str) -> bool:
    a = normalize_lemma_formula(left)
    b = normalize_lemma_formula(right)
    return bool(a) and a == b


def _goal_raw(profile: ProblemProfile) -> Optional[str]:
    gid = profile.goal_formula_id
    for rec in profile.formulas:
        if rec.formula_id == gid or rec.role == "goal":
            raw = rec.raw or ""
            # Goals are often stored as the positive forall (profiler peels not).
            return raw
    return None


def _goal_symbols(profile: ProblemProfile) -> Set[str]:
    gid = profile.goal_formula_id
    for rec in profile.formulas:
        if rec.formula_id == gid or rec.role == "goal":
            return set(rec.symbols)
    return set()


def _structural_funs(profile: ProblemProfile) -> Set[str]:
    out: Set[str] = set()
    for fact in profile.recursion_structure:
        if fact.kind == "structural_recursion":
            for f in fact.function.split("/"):
                if f:
                    out.add(f)
    return out


def _nonstructural_funs(profile: ProblemProfile) -> Set[str]:
    out: Set[str] = set()
    for fact in profile.recursion_structure:
        if fact.kind in ("recursive_call", "other_decreasing_recursion"):
            # other_decreasing may still be Int Peano — not ADT non-structural.
            if fact.kind == "other_decreasing_recursion":
                continue
            for f in fact.function.split("/"):
                if f:
                    out.add(f)
    return out


def _sort_is_nonstructural_only(
    profile: ProblemProfile,
    sort: str,
    goal_syms: Set[str],
) -> bool:
    """True when goal-related recursion on ``sort`` is only recursive_call."""
    fun_sorts = dict(profile.signature.get("fun_sorts") or {})
    saw_struct = False
    saw_nonstruct = False
    for fact in profile.recursion_structure:
        funs = [f for f in fact.function.split("/") if f]
        if goal_syms and not any(f in goal_syms for f in funs):
            continue
        touches = False
        for f in funs:
            meta = fun_sorts.get(f) or {}
            inputs = [str(s) for s in (meta.get("input_sorts") or [])]
            if sort in inputs:
                touches = True
                break
        if not touches:
            continue
        if fact.kind == "structural_recursion":
            saw_struct = True
        elif fact.kind == "recursive_call":
            saw_nonstruct = True
    return saw_nonstruct and not saw_struct

"""Descent + μ-homomorphism (R1/R2) bridges for measure-style schemes.

Concrete lemmas only — no abstract WF, no symbol-name heuristics or
benchmark-named templates. All bridges are driven purely by SMT signatures,
constructor arities, defining equations, and goal-related recursion structure.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Set, Tuple

from smt_patterns import (
    equality_lhs,
    forall_matrix,
    normalize_lemma_formula,
    peel_implication,
    sexpr_head_args,
)

from problem_profiler.types import ProblemProfile

from .types import SchemeObligation

# Standard SMT-LIB core / LIA built-ins never treated as user μ-domain helpers.
_R1_SKIP_FUNS = frozenset({
    "ite", "and", "or", "not", "=>", "=", "<", ">", "<=", ">=",
    "+", "-", "*", "div", "mod", "abs",
})


def generate_bridge_obligations(
    profile: ProblemProfile,
    *,
    binders: Sequence[Tuple[str, str]],
    matrix: str,
    induct_var: str,
    induct_sort: str,
    measure_fun: str,
    measure_ret_sort: str,
    use_nat_to_int: bool,
) -> List[SchemeObligation]:
    """Concrete descent + domain bridges (no abstract WF, no name heuristics).

    Descent peers are taken first from goal-related recursive-call analysis;
    when that set is empty, a pure defining-equation non-increasing check is
    applied over the goal's transitive function dependency closure.
    """
    out: List[SchemeObligation] = []
    seen: Set[str] = set()
    goal_norm = normalize_lemma_formula(
        f"(forall ({' '.join(f'({v} {s})' for v, s in binders)}) {matrix})"
    ) if binders else normalize_lemma_formula(matrix)

    def _add(obl: SchemeObligation) -> None:
        key = normalize_lemma_formula(obl.formula)
        if not key or key in seen:
            return
        # Never emit the goal itself as a "bridge".
        if goal_norm and key == goal_norm:
            return
        seen.add(key)
        out.append(obl)

    rc_descents = _descent_from_recursive_calls(
        profile,
        induct_var=induct_var,
        induct_sort=induct_sort,
        measure_fun=measure_fun,
        use_nat_to_int=use_nat_to_int,
    )
    for obl in rc_descents:
        _add(obl)
    # Pure defining-equation fallback over goal-related functions when RC peers yield none.
    if not rc_descents:
        for obl in _descent_from_nonincreasing_defs(
            profile,
            induct_var=induct_var,
            induct_sort=induct_sort,
            measure_fun=measure_fun,
            use_nat_to_int=use_nat_to_int,
        ):
            _add(obl)

    # μ domain for R1/R2: prefer the measure's input sort over induct_sort
    # (they usually match; multi-ADT goals may measure a secondary ADT).
    mu_sort = (
        _sort_of_fun_input(dict(profile.signature.get("fun_sorts") or {}), measure_fun, 0)
        or induct_sort
    )
    for obl in _mu_homomorphism_bridges(
        profile,
        measure_fun=measure_fun,
        measure_ret_sort=measure_ret_sort,
        mu_sort=mu_sort,
        use_nat_to_int=use_nat_to_int,
    ):
        _add(obl)

    for obl in _mu_strict_descent_bridges(
        profile,
        measure_fun=measure_fun,
        mu_sort=mu_sort,
        use_nat_to_int=use_nat_to_int,
    ):
        _add(obl)

    return out


def pick_or_synthesize_measure(
    profile: ProblemProfile,
    sort: str,
) -> Tuple[Optional[str], str, str]:
    """Return ``(measure_fun, ret_sort, prelude)``.

    Prefers an existing size-like symbol. If none, synthesizes a working-copy
    measure over recursive constructors (``__scheme_list_len`` for single-spine
    list shapes; ``__scheme_adt_size`` for trees / multi-arm spines).
    """
    from .generate import select_measure_fun, _nat_to_int_prelude

    mu = select_measure_fun(profile, sort)
    fun_sorts = dict(profile.signature.get("fun_sorts") or {})
    if mu:
        ret = str((fun_sorts.get(mu) or {}).get("return_sort") or "Int")
        prelude = ""
        if ret != "Int":
            prelude = _nat_to_int_prelude(profile, ret) or ""
            if not prelude:
                return None, "", ""
        return mu, ret, prelude

    synth = _synthesize_adt_size(profile, sort)
    if synth is None:
        return None, "", ""
    fun, prelude = synth
    return fun, "Int", prelude


def is_bridge_primary(obligations: Sequence[SchemeObligation]) -> bool:
    """True when measure obligations are concrete bridges (not bare WF)."""
    if not obligations:
        return False
    if any(o.kind != "measure" for o in obligations):
        return False
    return any(o.ctor not in ("nonneg", "wf") for o in obligations)


def _mu_term(measure_fun: str, arg: str, *, use_nat_to_int: bool) -> str:
    raw = f"({measure_fun} {arg})"
    if use_nat_to_int:
        return f"(__scheme_nat_to_int {raw})"
    return raw


def _obl(
    *,
    obl_id: str,
    ctor: str,
    formula: str,
    induct_var: str,
    induct_sort: str,
) -> SchemeObligation:
    return SchemeObligation(
        obl_id=obl_id,
        kind="measure",
        ctor=ctor,
        formula=normalize_lemma_formula(formula),
        induct_var=induct_var,
        induct_sort=induct_sort,
        inst_term=induct_var,
    )


def _ctor_tables(
    profile: ProblemProfile, sort: str,
) -> Tuple[List[str], Dict[str, List[str]]]:
    dt = {
        str(k): [str(x) for x in (v or [])]
        for k, v in (profile.signature.get("datatype_constructors") or {}).items()
    }
    ar = {
        str(k): [str(x) for x in (v or [])]
        for k, v in (profile.signature.get("constructor_arities") or {}).items()
    }
    return list(dt.get(sort) or []), ar


def _rec_positions(arg_sorts: Sequence[str], sort: str) -> List[int]:
    return [i for i, s in enumerate(arg_sorts) if s == sort]


def _list_nil_cons(
    profile: ProblemProfile, sort: str,
) -> Optional[Tuple[str, str, str]]:
    """``(nil, cons, elem_sort)`` for a *single-spine* list-like datatype.

    Requires exactly one nullary/non-recursive ctor and one ctor with
    **exactly one** recursive argument of ``sort`` (any index). Binary trees
    ``(node T T)`` are excluded (two recursive args).
    """
    ctors, ar = _ctor_tables(profile, sort)
    if len(ctors) < 2:
        return None
    nils = [c for c in ctors if not _rec_positions(ar.get(c) or [], sort)]
    spines = [
        c for c in ctors
        if len(_rec_positions(ar.get(c) or [], sort)) == 1
    ]
    if len(nils) == 1 and len(spines) == 1 and set(nils) | set(spines) == set(ctors):
        cons = spines[0]
        args = ar.get(cons) or []
        rec = _rec_positions(args, sort)[0]
        elem_args = [args[i] for i in range(len(args)) if i != rec]
        elem = str(elem_args[0]) if elem_args else "Int"
        return nils[0], cons, elem
    return None


def _synthesize_list_len(
    profile: ProblemProfile, sort: str,
) -> Optional[Tuple[str, str]]:
    """Backward-compatible alias: single-spine list measure only."""
    if _list_nil_cons(profile, sort) is None:
        return None
    return _synthesize_adt_size(profile, sort)


def _smt_sum(terms: Sequence[str]) -> str:
    terms = [t for t in terms if t]
    if not terms:
        return "0"
    if len(terms) == 1:
        return terms[0]
    out = terms[0]
    for t in terms[1:]:
        out = f"(+ {out} {t})"
    return out


def _synthesize_adt_size(
    profile: ProblemProfile, sort: str,
) -> Optional[Tuple[str, str]]:
    """Synthesize a WF size over recursive constructors (working copy only).

    * Single-spine list shape → ``__scheme_list_len``
    * Otherwise (trees, Bin, …) → ``__scheme_adt_size`` with
      ``1 + Σ size(rec_i)`` on each recursive constructor.
    """
    ctors, ar = _ctor_tables(profile, sort)
    if len(ctors) < 2:
        return None
    bases = [c for c in ctors if not _rec_positions(ar.get(c) or [], sort)]
    rec_ctors = [c for c in ctors if _rec_positions(ar.get(c) or [], sort)]
    if not bases or not rec_ctors:
        return None

    list_pair = _list_nil_cons(profile, sort)
    if list_pair is not None:
        fun = "__scheme_list_len"
        tag = "list length"
    else:
        fun = "__scheme_adt_size"
        tag = "ADT size"

    lines = [
        f"; induction scheme synthesized {tag} (working copy only)",
        f"(declare-fun {fun} ({sort}) Int)",
    ]
    ordered = list(bases) + [c for c in ctors if c not in bases]
    for ctor in ordered:
        args = list(ar.get(ctor) or [])
        recs = _rec_positions(args, sort)
        binders = [f"(__a{i} {args[i]})" for i in range(len(args))]
        app_args = " ".join(f"__a{i}" for i in range(len(args)))
        # Nullary ctors must be bare ``nil`` (not ``(nil)``): cvc5 --parse-only
        # rejects parenthesized nullaries; Vampire accepts both.
        app = ctor if not args else f"({ctor} {app_args})"
        if not recs:
            eqn = f"(= ({fun} {app}) 0)"
        else:
            parts = ["1"] + [f"({fun} __a{i})" for i in recs]
            eqn = f"(= ({fun} {app}) {_smt_sum(parts)})"
        if binders:
            lines.append(
                f"(assert (forall ({' '.join(binders)}) {eqn}))"
            )
        else:
            lines.append(f"(assert {eqn})")
    return fun, "\n".join(lines) + "\n"


def _descent_from_recursive_calls(
    profile: ProblemProfile,
    *,
    induct_var: str,
    induct_sort: str,
    measure_fun: str,
    use_nat_to_int: bool,
) -> List[SchemeObligation]:
    """μ(bridge-result) ≤ μ(arg) style lemmas from recursive_call peers in F_G."""
    closure = set(_goal_symbol_closure(profile))
    out: List[SchemeObligation] = []
    fun_sorts = dict(profile.signature.get("fun_sorts") or {})
    mu = measure_fun
    peers_seen: Set[str] = set()

    for fact in profile.recursion_structure:
        if fact.kind != "recursive_call":
            continue
        funs = [f for f in fact.function.split("/") if f]
        if closure and not any(f in closure for f in funs):
            continue
        for peer in list(fact.bridge_peers or []):
            if peer in peers_seen:
                continue
            peers_seen.add(peer)
            out.extend(
                _descent_for_peer(
                    profile,
                    peer=peer,
                    induct_var=induct_var,
                    induct_sort=induct_sort,
                    measure_fun=mu,
                    use_nat_to_int=use_nat_to_int,
                    fun_sorts=fun_sorts,
                )
            )
    return out


def _strip_forall(expr: str) -> str:
    cur = (expr or "").strip()
    while cur.startswith("(forall"):
        _h, args = sexpr_head_args(cur)
        if len(args) < 2:
            break
        cur = args[-1].strip()
    return cur


def _collect_branches(expr: str) -> List[str]:
    t = (expr or "").strip()
    if not t.startswith("("):
        return [t]
    h, a = sexpr_head_args(t)
    if h == "ite" and len(a) == 3:
        return _collect_branches(a[1]) + _collect_branches(a[2])
    if h == "let" and len(a) >= 2:
        return _collect_branches(a[-1])
    return [t]


def _goal_symbol_closure(profile: ProblemProfile) -> List[str]:
    """Functions reachable from goal symbols via defining equations (SMT decl order)."""
    fun_sorts = dict(profile.signature.get("fun_sorts") or {})
    decl_order = [str(f) for f in (profile.signature.get("functions") or [])]
    known_funs: Set[str] = set(fun_sorts) | set(decl_order)
    deps: Dict[str, Set[str]] = {}
    for rec in profile.formulas:
        if rec.role == "goal" or rec.role_source in ("lemma_library", "attempt_feedback"):
            continue
        lhs = equality_lhs(rec.raw) or equality_lhs(peel_implication(forall_matrix(rec.raw)))
        if not lhs:
            continue
        head = sexpr_head_args(lhs)[0] if lhs.startswith("(") else lhs
        if not head:
            continue
        bucket = deps.setdefault(head, set())
        for sym in rec.symbols or []:
            if sym != head and sym in known_funs:
                bucket.add(sym)

    seen: Set[str] = set(_goal_symbols(profile)) & known_funs
    stack = list(seen)
    while stack:
        cur = stack.pop()
        for nxt in deps.get(cur, ()):
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)

    ordered: List[str] = [f for f in decl_order if f in seen]
    for f in fun_sorts:
        if f in seen and f not in ordered:
            ordered.append(f)
    return ordered


def _is_syntactically_nonincreasing(
    profile: ProblemProfile,
    fun: str,
    sort: str,
) -> bool:
    """Pure defining-equation check for size-nonincreasing ``sort`` transformers.

    Inspects only signatures, constructors, and defining equations (zero symbol-name
    heuristics). Accepts unary (``τ → τ``) or single-parameter (``α × τ → τ`` /
    ``τ × α → τ`` with ``α ≠ τ``) self-recursive functions whose defining equations
    never wrap a recursive result in more than one ``sort`` constructor, never invoke
    another non-constructor ``sort``-returning helper, and include at least one
    element-dropping or base-shrinking branch.
    """
    fun_sorts = dict(profile.signature.get("fun_sorts") or {})
    meta = fun_sorts.get(fun) or {}
    in_sorts = [str(s) for s in (meta.get("input_sorts") or [])]
    ret = str(meta.get("return_sort") or "")
    if ret != sort or in_sorts.count(sort) != 1 or len(in_sorts) not in (1, 2):
        return False

    sort_arg_idx = in_sorts.index(sort)
    ctors_list, arities = _ctor_tables(profile, sort)
    ctors = set(ctors_list)
    if not ctors:
        return False
    all_ctors = set(profile.signature.get("constructors") or [])
    nullaries = {c for c in ctors if not _rec_positions(arities.get(c) or [], sort)}
    rec_ctors = {c for c in ctors if _rec_positions(arities.get(c) or [], sort)}
    selectors = set(profile.signature.get("selectors") or [])

    eqs: List[Tuple[List[str], str]] = []
    for rec in profile.formulas:
        if rec.role == "goal" or rec.role_source in ("lemma_library", "attempt_feedback"):
            continue
        body = _strip_forall(rec.raw)
        if not body.startswith("(="):
            continue
        _eq, args = sexpr_head_args(body)
        if len(args) != 2:
            continue
        lhs, rhs = args[0].strip(), args[1].strip()
        if not lhs.startswith("("):
            continue
        lh, la = sexpr_head_args(lhs)
        if lh == fun and len(la) == len(in_sorts):
            eqs.append((la, rhs))
    if not eqs:
        return False

    has_self_rec = False
    has_shrink = False

    def _rec_ctor_depth(term: str) -> Optional[int]:
        """Count nested recursive ``sort`` constructors; None if an unknown helper is called."""
        t = (term or "").strip()
        if not t.startswith("("):
            return 0
        h, a = sexpr_head_args(t)
        if not h:
            return None
        if h == fun or h in selectors:
            return 0
        if h in ctors:
            rec_pos = _rec_positions(arities.get(h) or [], sort)
            if not rec_pos:
                return 0
            total = 0
            for idx in rec_pos:
                if idx >= len(a):
                    return None
                sub_d = _rec_ctor_depth(a[idx])
                if sub_d is None:
                    return None
                total += sub_d
            return 1 + total
        h_ret = str((fun_sorts.get(h) or {}).get("return_sort") or "")
        if h_ret == sort:
            return None
        return 0

    for la, rhs in eqs:
        sort_arg = la[sort_arg_idx].strip()
        sort_lhs_is_rec_ctor = (
            sort_arg.startswith("(")
            and (sexpr_head_args(sort_arg)[0] in rec_ctors)
        )
        sort_lhs_is_base_ctor = (
            sort_arg in nullaries
            or (sort_arg.startswith("(") and sexpr_head_args(sort_arg)[0] in nullaries)
        )
        any_lhs_ctor = any(
            (a.strip() in all_ctors)
            or (a.strip().startswith("(") and sexpr_head_args(a.strip())[0] in all_ctors)
            for a in la
        )

        for branch in _collect_branches(rhs):
            if f"({fun} " in branch:
                has_self_rec = True
            depth = _rec_ctor_depth(branch)
            if depth is None:
                return False
            if sort_lhs_is_rec_ctor:
                if depth > 1:
                    return False
                if depth == 0:
                    has_shrink = True
            elif sort_lhs_is_base_ctor:
                if depth > 0:
                    return False
            elif any_lhs_ctor:
                # Non-sort parameter matched a constructor (e.g. take(zero, xs) = nil).
                if depth > 0:
                    return False
                if branch.strip() in nullaries:
                    has_shrink = True
            else:
                # Selector/tester `ite` style: LHS has variables only.
                if depth > 1:
                    return False
                if depth == 0:
                    has_shrink = True

    return has_self_rec and has_shrink


def _descent_from_nonincreasing_defs(
    profile: ProblemProfile,
    *,
    induct_var: str,
    induct_sort: str,
    measure_fun: str,
    use_nat_to_int: bool,
) -> List[SchemeObligation]:
    """Pure defining-equation descent candidates over the goal dependency closure."""
    fun_sorts = dict(profile.signature.get("fun_sorts") or {})
    out: List[SchemeObligation] = []
    for name in _goal_symbol_closure(profile):
        if not _is_syntactically_nonincreasing(profile, name, induct_sort):
            continue
        out.extend(
            _descent_for_peer(
                profile,
                peer=name,
                induct_var=induct_var,
                induct_sort=induct_sort,
                measure_fun=measure_fun,
                use_nat_to_int=use_nat_to_int,
                fun_sorts=fun_sorts,
            )
        )
    return out


def _selectors_to_sort(
    profile: ProblemProfile,
    product_sort: str,
    elem_sort: str,
) -> List[str]:
    """Selectors / unary funs ``product_sort → elem_sort`` (e.g. Pair→list)."""
    fun_sorts = dict(profile.signature.get("fun_sorts") or {})
    sel_to_ctor = {
        str(k): str(v)
        for k, v in (profile.signature.get("selector_to_ctor") or {}).items()
    }
    arities = {
        str(k): [str(x) for x in (v or [])]
        for k, v in (profile.signature.get("constructor_arities") or {}).items()
    }
    dt = {
        str(k): [str(x) for x in (v or [])]
        for k, v in (profile.signature.get("datatype_constructors") or {}).items()
    }
    ctor_domain = {
        ctor: sort
        for sort, ctors in dt.items()
        for ctor in (ctors or [])
    }
    selector_order = [str(s) for s in (profile.signature.get("selectors") or [])]

    out: List[str] = []
    # From declare-datatypes selectors (may lack fun_sorts entries).
    for sel, ctor in sel_to_ctor.items():
        domain = ctor_domain.get(ctor)
        if domain != product_sort:
            continue
        args = arities.get(ctor) or []
        siblings = [s for s in selector_order if sel_to_ctor.get(s) == ctor]
        if sel not in siblings:
            siblings = sorted(s for s, c in sel_to_ctor.items() if c == ctor)
        try:
            idx = siblings.index(sel)
        except ValueError:
            continue
        if idx < len(args) and args[idx] == elem_sort:
            out.append(sel)

    # Also unary functions with explicit sorts (declaration order).
    decl_order = [str(f) for f in (profile.signature.get("functions") or [])]
    names: List[str] = []
    for n in selector_order + decl_order + list(fun_sorts):
        if n not in names:
            names.append(n)
    for name in names:
        meta = fun_sorts.get(name) or {}
        inputs = [str(s) for s in (meta.get("input_sorts") or [])]
        ret = str(meta.get("return_sort") or "")
        if len(inputs) == 1 and inputs[0] == product_sort and ret == elem_sort:
            out.append(name)

    dedup: List[str] = []
    for n in out:
        if n not in dedup:
            dedup.append(n)
    return dedup


def _descent_for_peer(
    profile: ProblemProfile,
    *,
    peer: str,
    induct_var: str,
    induct_sort: str,
    measure_fun: str,
    use_nat_to_int: bool,
    fun_sorts: dict,
) -> List[SchemeObligation]:
    mu = measure_fun
    peer_meta = fun_sorts.get(peer) or {}
    peer_in = [str(s) for s in (peer_meta.get("input_sorts") or [])]
    peer_out = str(peer_meta.get("return_sort") or "")
    out: List[SchemeObligation] = []

    # Same-sort transformers (single ``induct_sort`` input; binary τ×τ→τ combinators
    # are handled by R1 homomorphism / R2 strict descent instead).
    if peer_out == induct_sort and peer_in.count(induct_sort) == 1:
        if len(peer_in) == 2 and peer_in[-1] == induct_sort:
            p_sort = peer_in[0]
            filt = f"({peer} __p __xs)"
            body = (
                f"(forall ((__p {p_sort}) (__xs {induct_sort})) "
                f"(<= {_mu_term(mu, filt, use_nat_to_int=use_nat_to_int)} "
                f"{_mu_term(mu, '__xs', use_nat_to_int=use_nat_to_int)}))"
            )
            out.append(_obl(
                obl_id=f"descent_{peer}_le",
                ctor=f"descent_{peer}",
                formula=body,
                induct_var=induct_var,
                induct_sort=induct_sort,
            ))
        elif len(peer_in) == 2 and peer_in[0] == induct_sort:
            p_sort = peer_in[1]
            filt = f"({peer} __xs __p)"
            body = (
                f"(forall ((__xs {induct_sort}) (__p {p_sort})) "
                f"(<= {_mu_term(mu, filt, use_nat_to_int=use_nat_to_int)} "
                f"{_mu_term(mu, '__xs', use_nat_to_int=use_nat_to_int)}))"
            )
            out.append(_obl(
                obl_id=f"descent_{peer}_le",
                ctor=f"descent_{peer}",
                formula=body,
                induct_var=induct_var,
                induct_sort=induct_sort,
            ))
        elif len(peer_in) == 1 and peer_in[0] == induct_sort:
            body = (
                f"(forall ((__xs {induct_sort})) "
                f"(<= {_mu_term(mu, f'({peer} __xs)', use_nat_to_int=use_nat_to_int)} "
                f"{_mu_term(mu, '__xs', use_nat_to_int=use_nat_to_int)}))"
            )
            out.append(_obl(
                obl_id=f"descent_{peer}_le",
                ctor=f"descent_{peer}",
                formula=body,
                induct_var=induct_var,
                induct_sort=induct_sort,
            ))

    # Product unwrap: f : τ → σ with selector s : σ → τ.
    if (
        peer_out
        and peer_out != induct_sort
        and induct_sort in peer_in
        and len(peer_in) == 1
        and peer_in[0] == induct_sort
    ):
        for sel in _selectors_to_sort(profile, peer_out, induct_sort):
            body = (
                f"(forall ((__xs {induct_sort})) "
                f"(<= {_mu_term(mu, f'({sel} ({peer} __xs))', use_nat_to_int=use_nat_to_int)} "
                f"{_mu_term(mu, '__xs', use_nat_to_int=use_nat_to_int)}))"
            )
            out.append(_obl(
                obl_id=f"descent_{peer}_{sel}_le",
                ctor=f"descent_{peer}_{sel}",
                formula=body,
                induct_var=induct_var,
                induct_sort=induct_sort,
            ))
            break  # one selector is enough

    return out


def _mu_domain_helpers(
    profile: ProblemProfile,
    *,
    mu_sort: str,
    measure_fun: str,
) -> List[str]:
    """Same-sort binary helpers in the goal dependency closure F_G (SMT decl order)."""
    fun_sorts = dict(profile.signature.get("fun_sorts") or {})
    out: List[str] = []
    for name in _goal_symbol_closure(profile):
        if name == measure_fun or name in _R1_SKIP_FUNS:
            continue
        meta = fun_sorts.get(name) or {}
        inputs = [str(s) for s in (meta.get("input_sorts") or [])]
        ret = str(meta.get("return_sort") or "")
        if len(inputs) == 2 and inputs[0] == mu_sort and inputs[1] == mu_sort and ret == mu_sort:
            out.append(name)
    return out


def _mu_nullary_ctors(profile: ProblemProfile, mu_sort: str) -> List[str]:
    dt = {
        str(k): [str(x) for x in (v or [])]
        for k, v in (profile.signature.get("datatype_constructors") or {}).items()
    }
    ar = {
        str(k): list(v or [])
        for k, v in (profile.signature.get("constructor_arities") or {}).items()
    }
    return [c for c in (dt.get(mu_sort) or []) if not ar.get(c)]


def _mu_guard_preds(profile: ProblemProfile, mu_sort: str) -> List[str]:
    """Unary Bool predicates on ``mu_sort`` that appear in the goal (decl order)."""
    goal_syms = _goal_symbols(profile)
    fun_sorts = dict(profile.signature.get("fun_sorts") or {})
    decl_order = [str(f) for f in (profile.signature.get("functions") or [])]
    ordered = [n for n in decl_order if n in goal_syms]
    for n in fun_sorts:
        if n in goal_syms and n not in ordered:
            ordered.append(n)
    out: List[str] = []
    for name in ordered:
        meta = fun_sorts.get(name) or {}
        inputs = [str(s) for s in (meta.get("input_sorts") or [])]
        ret = str(meta.get("return_sort") or "")
        if len(inputs) == 1 and inputs[0] == mu_sort and ret == "Bool":
            out.append(name)
    return out


def _find_peano_add_op(profile: ProblemProfile, nat_sort: str) -> Optional[str]:
    """Identify a binary Peano addition op purely via its defining equations."""
    from .generate import _nat_zero_succ

    pair = _nat_zero_succ(profile, nat_sort)
    if pair is None:
        return None
    zero, succ = pair
    fun_sorts = dict(profile.signature.get("fun_sorts") or {})
    decl_order = [str(f) for f in (profile.signature.get("functions") or [])]
    candidates = [
        f for f in (decl_order + [k for k in fun_sorts if k not in decl_order])
        if (fun_sorts.get(f) or {}).get("input_sorts") == [nat_sort, nat_sort]
        and (fun_sorts.get(f) or {}).get("return_sort") == nat_sort
    ]
    for op in candidates:
        base_ok = False
        step_ok = False
        for rec in profile.formulas:
            if rec.role == "goal" or rec.role_source in ("lemma_library", "attempt_feedback"):
                continue
            body = _strip_forall(rec.raw)
            if not body.startswith("(="):
                continue
            _eq, args = sexpr_head_args(body)
            if len(args) != 2:
                continue
            lhs, rhs = args[0].strip(), args[1].strip()
            if not lhs.startswith("("):
                continue
            lh, la = sexpr_head_args(lhs)
            if lh != op or len(la) != 2:
                continue
            a0, a1 = la[0].strip(), la[1].strip()
            if (a0 == zero and rhs == a1) or (a1 == zero and rhs == a0):
                base_ok = True
            if (
                (a0.startswith(f"({succ} ") or a1.startswith(f"({succ} "))
                and rhs.startswith(f"({succ} ")
                and f"({op} " in rhs
            ):
                step_ok = True
        if base_ok and step_ok:
            return op
    return None


def _mu_plus_op(
    profile: ProblemProfile,
    measure_ret_sort: str,
    *,
    use_nat_to_int: bool = False,
) -> str:
    if use_nat_to_int or measure_ret_sort == "Int":
        return "+"
    return _find_peano_add_op(profile, measure_ret_sort) or "+"


def _mu_homomorphism_bridges(
    profile: ProblemProfile,
    *,
    measure_fun: str,
    measure_ret_sort: str,
    mu_sort: str,
    use_nat_to_int: bool,
) -> List[SchemeObligation]:
    """R1: μ(H c x)=μ(x), μ(H x y)=μ(x)⊕μ(y), optional guard / predicate preserve."""
    if not measure_fun or not mu_sort:
        return []
    helpers = _mu_domain_helpers(profile, mu_sort=mu_sort, measure_fun=measure_fun)
    if not helpers:
        return []
    nullaries = _mu_nullary_ctors(profile, mu_sort)
    guards = _mu_guard_preds(profile, mu_sort)
    plus = _mu_plus_op(
        profile, measure_ret_sort, use_nat_to_int=use_nat_to_int,
    )
    out: List[SchemeObligation] = []

    def _mu(arg: str) -> str:
        return _mu_term(measure_fun, arg, use_nat_to_int=use_nat_to_int)

    def _sum(a: str, b: str) -> str:
        return f"({plus} {_mu(a)} {_mu(b)})"

    def _with_guards(body: str, vars_: Sequence[str]) -> str:
        if not guards:
            return body
        parts = [f"({g} {v})" for g in guards for v in vars_]
        if len(parts) == 1:
            return f"(=> {parts[0]} {body})"
        return f"(=> (and {' '.join(parts)}) {body})"

    for H in helpers:
        tag = H.replace("-", "_")
        for c in nullaries:
            # μ(H x c) = μ(x) and μ(H c x) = μ(x)
            out.append(_obl(
                obl_id=f"mu_hom_{tag}_base_r_{c}",
                ctor="mu_hom_base",
                formula=(
                    f"(forall ((x {mu_sort})) "
                    f"(= {_mu(f'({H} x {c})')} {_mu('x')}))"
                ),
                induct_var="x",
                induct_sort=mu_sort,
            ))
            out.append(_obl(
                obl_id=f"mu_hom_{tag}_base_l_{c}",
                ctor="mu_hom_base",
                formula=(
                    f"(forall ((x {mu_sort})) "
                    f"(= {_mu(f'({H} {c} x)')} {_mu('x')}))"
                ),
                induct_var="x",
                induct_sort=mu_sort,
            ))

        step_eq = f"(= {_mu(f'({H} a b)')} {_sum('a', 'b')})"
        step_body = _with_guards(step_eq, ("a", "b"))
        out.append(_obl(
            obl_id=f"mu_hom_{tag}_step",
            ctor="mu_hom_step",
            formula=f"(forall ((a {mu_sort}) (b {mu_sort})) {step_body})",
            induct_var="a",
            induct_sort=mu_sort,
        ))

        for P in guards:
            # Predicate preservation under H (generic leftist-style companion).
            preserve = f"({P} ({H} a b))"
            body = _with_guards(preserve, ("a", "b"))
            out.append(_obl(
                obl_id=f"mu_prop_{tag}_{P}",
                ctor="mu_prop_preserve",
                formula=f"(forall ((a {mu_sort}) (b {mu_sort})) {body})",
                induct_var="a",
                induct_sort=mu_sort,
            ))

    return out


def _mu_strict_descent_bridges(
    profile: ProblemProfile,
    *,
    measure_fun: str,
    mu_sort: str,
    use_nat_to_int: bool,
) -> List[SchemeObligation]:
    """R2: μ(H l r) < μ(C … l … r …) for ctors with ≥2 recursive μ-sort args."""
    if not measure_fun or not mu_sort:
        return []
    helpers = _mu_domain_helpers(profile, mu_sort=mu_sort, measure_fun=measure_fun)
    if not helpers:
        return []
    dt = {
        str(k): [str(x) for x in (v or [])]
        for k, v in (profile.signature.get("datatype_constructors") or {}).items()
    }
    ar = {
        str(k): list(v or [])
        for k, v in (profile.signature.get("constructor_arities") or {}).items()
    }
    out: List[SchemeObligation] = []

    def _mu(arg: str) -> str:
        return _mu_term(measure_fun, arg, use_nat_to_int=use_nat_to_int)

    for ctor in dt.get(mu_sort) or []:
        args = [str(s) for s in (ar.get(ctor) or [])]
        rec_idxs = [i for i, s in enumerate(args) if s == mu_sort]
        if len(rec_idxs) < 2:
            continue
        # Quantify all ctor args; compare H on first two recursive positions.
        binders = []
        terms = []
        for i, s in enumerate(args):
            v = f"_a{i}"
            binders.append(f"({v} {s})")
            terms.append(v)
        i0, i1 = rec_idxs[0], rec_idxs[1]
        left = terms[i0]
        right = terms[i1]
        ctor_term = f"({ctor} {' '.join(terms)})" if terms else ctor
        for H in helpers:
            tag = H.replace("-", "_")
            body = (
                f"(forall ({' '.join(binders)}) "
                f"(< {_mu(f'({H} {left} {right})')} {_mu(ctor_term)}))"
            )
            out.append(_obl(
                obl_id=f"mu_lt_{tag}_{ctor}",
                ctor="mu_lt",
                formula=body,
                induct_var=left,
                induct_sort=mu_sort,
            ))
    return out


def bridge_role(ctor: str) -> str:
    """Classify measure obligation for prompts: descent | semantic | side."""
    c = (ctor or "").strip()
    if c in ("nonneg", "wf"):
        return "side"
    if (
        c.startswith("descent_")
        or c.endswith("_le")
        or c == "mu_lt"
    ):
        return "descent"
    if (
        c.startswith("mu_hom_")
        or c.startswith("mu_prop_")
        or c.startswith("semantic_")
    ):
        return "semantic"
    return "other"


def _goal_symbols(profile: ProblemProfile) -> Set[str]:
    for rec in profile.formulas:
        if rec.formula_id == profile.goal_formula_id or rec.role == "goal":
            return set(rec.symbols or [])
    return set()


def _sort_of_fun_input(fun_sorts: dict, fun: str, idx: int) -> Optional[str]:
    meta = fun_sorts.get(fun) or {}
    inputs = [str(s) for s in (meta.get("input_sorts") or [])]
    if 0 <= idx < len(inputs):
        return inputs[idx]
    return None


def _ret(fun_sorts: dict, fun: str) -> str:
    return str((fun_sorts.get(fun) or {}).get("return_sort") or "")

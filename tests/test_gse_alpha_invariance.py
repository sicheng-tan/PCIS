"""Alpha-renaming invariance & name-free GSE verification tests.

Verifies that Profiler and InductionScheme depend solely on SMT signatures,
constructor arities, defining equations, and goal-related recursion structure —
never on user-chosen sort, constructor, selector, or function names.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Dict, Set, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from induction_scheme.generate import generate_scheme_candidates, select_measure_fun
from problem_profiler import build_problem_profile
from smt_patterns import normalize_lemma_formula

_FIX = Path(__file__).resolve().parent / "fixtures" / "induction_scheme"
_BENCH = Path(__file__).resolve().parents[1] / "benchmarks" / "preprocessed"

_SMT_BUILTINS = frozenset({
    "set-logic", "declare-datatypes", "declare-datatype", "declare-sort",
    "declare-fun", "declare-const", "define-fun", "define-fun-rec", "assert",
    "check-sat", "get-model", "exit", "forall", "exists", "let", "ite", "match",
    "and", "or", "not", "=>", "implies", "=", "distinct", "true", "false",
    "Int", "Bool", "Real", "String", "ALL", "UFDT", "UFDTLIA", "UFDTNIA",
    "AUFDTLIA", "QF_UFDT", "LIA", "NIA", "UF", "+", "-", "*", "div", "mod",
    "abs", "<", ">", "<=", ">=", "_", "is", "as", "par", "!",
})


def _alpha_rename_smt(smt: str) -> Tuple[str, Dict[str, str]]:
    """Deterministically rename all user sorts, ctors, selectors, and funs."""
    prof = build_problem_profile(smt, problem_id="orig")
    sig = prof.signature
    mapping: Dict[str, str] = {}
    counter = 0

    def _assign(sym: str, prefix: str) -> None:
        nonlocal counter
        if not sym or sym in _SMT_BUILTINS or sym in mapping or sym.startswith("__scheme_"):
            return
        mapping[sym] = f"{prefix}_{counter}"
        counter += 1

    for s in sig.get("datatypes") or []:
        _assign(str(s), "Sort")
    for s in sig.get("sorts") or []:
        _assign(str(s), "Sort")
    for c in sig.get("constructors") or []:
        _assign(str(c), "Ctor")
    for sel in sig.get("selectors") or []:
        _assign(str(sel), "Sel")
    for fn in sig.get("functions") or []:
        _assign(str(fn), "Fn")
    for fn in (sig.get("fun_sorts") or {}).keys():
        _assign(str(fn), "Fn")

    # Also map (is-Ctor ...) testers when constructor Ctor is renamed.
    token_map = dict(mapping)
    for orig, new in list(mapping.items()):
        if new.startswith("Ctor_"):
            token_map[f"is-{orig}"] = f"is-{new}"

    def _subst_line(line: str) -> str:
        # Leave comments untouched so markers like `; proof goal` remain intact.
        if ";" in line:
            code, comment = line.split(";", 1)
            return _subst_tokens(code) + ";" + comment
        return _subst_tokens(line)

    tok_re = re.compile(r"[^\s()]+")

    def _subst_tokens(text: str) -> str:
        return tok_re.sub(lambda m: token_map.get(m.group(0), m.group(0)), text)

    renamed = "\n".join(_subst_line(ln) for ln in smt.splitlines())
    if smt.endswith("\n"):
        renamed += "\n"
    return renamed, mapping


def _apply_map_to_formula(formula: str, mapping: Dict[str, str]) -> str:
    token_map = dict(mapping)
    for orig, new in list(mapping.items()):
        if new.startswith("Ctor_"):
            token_map[f"is-{orig}"] = f"is-{new}"
    tok_re = re.compile(r"[^\s()]+")
    return normalize_lemma_formula(
        tok_re.sub(lambda m: token_map.get(m.group(0), m.group(0)), formula)
    )


def _assert_alpha_invariant(smt: str, label: str) -> None:
    renamed_smt, mapping = _alpha_rename_smt(smt)

    cands_orig = generate_scheme_candidates(smt, goal_name=label, mode="both")
    cands_ren = generate_scheme_candidates(renamed_smt, goal_name=label, mode="both")

    assert len(cands_orig) == len(cands_ren), (
        f"{label}: axis count changed after renaming: {len(cands_orig)} vs {len(cands_ren)}"
    )

    for a0, a1 in zip(cands_orig, cands_ren):
        assert a0.mode == a1.mode, f"{label}: mode mismatch {a0.mode} vs {a1.mode}"
        assert a0.bridge_primary == a1.bridge_primary
        if a0.measure_fun:
            expected_mu = mapping.get(a0.measure_fun, a0.measure_fun)
            assert a1.measure_fun == expected_mu, (
                f"{label}: measure changed {a0.measure_fun} -> {a1.measure_fun} (expected {expected_mu})"
            )
        else:
            assert not a1.measure_fun

        f0: Set[str] = {
            _apply_map_to_formula(o.formula, mapping) for o in a0.obligations
        }
        f1: Set[str] = {
            normalize_lemma_formula(o.formula) for o in a1.obligations
        }
        assert f0 == f1, (
            f"{label} ({a0.mode}): obligations differ after alpha-renaming!\n"
            f"  only orig->renamed: {f0 - f1}\n"
            f"  only renamed:       {f1 - f0}"
        )


def test_alpha_invariance_on_all_measure_fixtures() -> None:
    for name in (
        "measure_len_append.smt2",
        "measure_nat_len.smt2",
        "measure_bubsort_len.smt2",
        "measure_qsort_partition.smt2",
    ):
        smt = (_FIX / name).read_text(encoding="utf-8")
        _assert_alpha_invariant(smt, name)


def test_alpha_invariance_on_goal_related_nonincreasing_defs() -> None:
    smt = """
(set-logic UFDTLIA)
(declare-datatypes ((Nat 0) (Lst 0)) (
  ((zero) (succ (pred Nat)))
  ((nil) (cons (head Int) (tail Lst)))
))
(declare-fun len (Lst) Int)
(declare-fun take (Nat Lst) Lst)
(declare-fun drop (Nat Lst) Lst)
(declare-fun append (Lst Lst) Lst)
(assert (= (len nil) 0))
(assert (forall ((x Int) (xs Lst)) (= (len (cons x xs)) (+ 1 (len xs)))))
(assert (forall ((n Nat)) (= (take n nil) nil)))
(assert (forall ((xs Lst)) (= (take zero xs) nil)))
(assert (forall ((n Nat) (x Int) (xs Lst)) (= (take (succ n) (cons x xs)) (cons x (take n xs)))))
(assert (forall ((n Nat)) (= (drop n nil) nil)))
(assert (forall ((xs Lst)) (= (drop zero xs) xs)))
(assert (forall ((n Nat) (x Int) (xs Lst)) (= (drop (succ n) (cons x xs)) (drop n xs))))
(assert (forall ((ys Lst)) (= (append nil ys) ys)))
(assert (forall ((x Int) (xs Lst) (ys Lst)) (= (append (cons x xs) ys) (cons x (append xs ys)))))
(assert (not (forall ((n Nat) (xs Lst)) (= (append (take n xs) (drop n xs)) xs))))
(check-sat)
"""
    _assert_alpha_invariant(smt, "take_drop_append")
    cands = generate_scheme_candidates(smt, goal_name="tda", mode="measure")
    assert cands
    ctors = {o.ctor for o in cands[0].obligations}
    assert "descent_take" in ctors
    assert "descent_drop" in ctors
    assert "descent_append" not in ctors
    assert "mu_hom_step" in ctors


def test_alpha_invariance_on_real_benchmarks() -> None:
    targets = [
        ("autoproof", "standard", "sort_QSortIsSort"),
        ("autoproof", "standard", "sort_NMSortTDIsSort"),
        ("autoproof", "standard", "sort_BubSortCount"),
        ("autoproof", "standard", "sort_SSortIsSort"),
        ("dtt", "dtt-leon", "heap-goal9"),
        ("dtt", "dtt-leon", "heap-goal10"),
        ("dtt", "dtt-clam", "goal20"),
        ("dtt", "dtt-isa", "goal19"),
        ("dtt", "dtt-isa", "goal64"),
    ]
    for parts in targets:
        p = _BENCH.joinpath(*parts) / "template.smt2"
        if p.exists():
            _assert_alpha_invariant(p.read_text(encoding="utf-8"), "/".join(parts))


def test_guarded_defining_eq_nonincreasing_and_multi_adt_measure_fallback() -> None:
    """Guarded Int-LIA defining eqs (`=> (>= x 0) (= ...)`) and multi-ADT fallback."""
    p19 = _BENCH / "dtt" / "dtt-isa" / "goal19" / "template.smt2"
    if p19.exists():
        cands = generate_scheme_candidates(p19.read_text(encoding="utf-8"), goal_name="g19", mode="both")
        meas = [c for c in cands if c.measure_fun]
        assert meas, "Expected measure axis for guarded drop in dtt-isa/goal19"
        assert any(o.ctor == "descent_drop" for o in meas[0].obligations)

    ph9 = _BENCH / "dtt" / "dtt-leon" / "heap-goal9" / "template.smt2"
    if ph9.exists():
        cands = generate_scheme_candidates(ph9.read_text(encoding="utf-8"), goal_name="h9", mode="both")
        meas = [c for c in cands if c.measure_fun]
        assert meas, "Expected measure axis fallback to secondary ADT binder Heap"
        assert meas[0].induct_sort == "Heap"
        assert meas[0].measure_fun == "hsize"
        ctors = {o.ctor for o in meas[0].obligations}
        assert {"mu_hom_base", "mu_hom_step", "mu_lt"} <= ctors


def test_rejects_uninterpreted_measure_and_multi_arg_ops() -> None:
    smt = """
(set-logic ALL)
(declare-datatypes ((Nat 0) (Lst 0)) (
  ((zero) (succ (pred Nat)))
  ((nil) (cons (head Int) (tail Lst)))
))
(declare-fun len (Lst) Nat)
(declare-fun plus (Nat Nat) Nat)
(assert (forall ((y Nat)) (= (plus zero y) y)))
(assert (forall ((x Nat) (y Nat)) (= (plus (succ x) y) (succ (plus x y)))))
(assert (not (forall ((x Nat) (xs Lst)) (= (plus x zero) x))))
(check-sat)
"""
    prof = build_problem_profile(smt)
    # `len` has no defining equations → must NOT be selected by name alone.
    assert select_measure_fun(prof, "Lst") is None
    # `plus` is binary (Nat × Nat → Nat) → must NOT be selected as unary μ.
    assert select_measure_fun(prof, "Nat") is None


def test_ignores_irrelevant_prelude_nonincreasing_funs() -> None:
    smt = """
(set-logic UFDTLIA)
(declare-datatypes ((Lst 0)) (((nil) (cons (head Int) (tail Lst)))))
(declare-fun len (Lst) Int)
(declare-fun filter (Int Lst) Lst)
(declare-fun delete (Int Lst) Lst)
(declare-fun append (Lst Lst) Lst)
(assert (= (len nil) 0))
(assert (forall ((x Int) (xs Lst)) (= (len (cons x xs)) (+ 1 (len xs)))))
(assert (forall ((k Int)) (= (filter k nil) nil)))
(assert (forall ((k Int) (x Int) (xs Lst))
  (= (filter k (cons x xs)) (ite (< x k) (cons x (filter k xs)) (filter k xs)))))
(assert (forall ((k Int)) (= (delete k nil) nil)))
(assert (forall ((k Int) (x Int) (xs Lst))
  (= (delete k (cons x xs)) (ite (= x k) (delete k xs) (cons x (delete k xs))))))
(assert (forall ((ys Lst)) (= (append nil ys) ys)))
(assert (forall ((x Int) (xs Lst) (ys Lst)) (= (append (cons x xs) ys) (cons x (append xs ys)))))
(assert (not (forall ((xs Lst)) (= (len (append xs nil)) (len xs)))))
(check-sat)
"""
    cands = generate_scheme_candidates(smt, goal_name="len_app", mode="measure")
    assert cands
    ctors = {o.ctor for o in cands[0].obligations}
    assert "descent_filter" not in ctors
    assert "descent_delete" not in ctors
    assert "mu_hom_step" in ctors


def test_alpha_invariance_profiler_arg_roles() -> None:
    """Simultaneous recursion and accumulator/state-arg profiling are α-invariant."""
    cases = [
        ("autoproof/standard/bin_plus/template.smt2", "plus"),
        ("autoproof/standard/regexp_RecPlus/template.smt2", "recognise"),
        ("autoproof/standard/tree_Flatten2/template.smt2", "flatten2"),
        ("autoproof/standard/rotate_snoc_self/template.smt2", "rotate"),
    ]
    for rel, fun in cases:
        smt = (_BENCH / rel).read_text(encoding="utf-8")
        renamed_smt, mapping = _alpha_rename_smt(smt)
        p0 = build_problem_profile(smt, problem_id=f"{fun}_orig")
        p1 = build_problem_profile(renamed_smt, problem_id=f"{fun}_ren")

        f0 = next(
            f for f in p0.recursion_structure
            if f.function == fun and f.kind == "structural_recursion"
        )
        rfun = mapping[fun]
        f1 = next(
            f for f in p1.recursion_structure
            if f.function == rfun and f.kind == "structural_recursion"
        )
        assert f0.rec_arg_positions == f1.rec_arg_positions, (fun, f0, f1)
        assert f0.simultaneous_recursion == f1.simultaneous_recursion, (fun, f0, f1)
        assert f0.accumulator_positions == f1.accumulator_positions, (fun, f0, f1)
        expected_ops = sorted(mapping.get(op, op) for op in f0.accumulator_ops)
        assert f1.accumulator_ops == expected_ops, (fun, f1.accumulator_ops, expected_ops)

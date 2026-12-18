"""Hard-wired InductionScheme defaults (not exposed as env knobs)."""

from __future__ import annotations

# Same Vampire schedule as usefulness / node-goal prove (paper default).
from solver_profiles import VAMPIRE_RACE_PROFILES as VAMPIRE_PROVE_PROFILES

# Short prove budget per obligation (seconds).
# Vampire serial scheme adds ``VAMPIRE_SERIAL_SCHEME_EXTRA_S`` (default +5 → 15).
PROVE_TIMEOUT_S = 10

# Same budget for optional axioms∧base∧step ⊢ G gate.
# Vampire goal_gate uses the same serial extra when prove_fn is Vampire.
GOAL_GATE_TIMEOUT_S = 10

# Scheme short-prove / frontier / goal-gate profiles.
# CVC: classic usefulness 4-arm portfolio.
PROVE_PROFILES = (
    "cvc5_inductive",
    "cvc5_simple",
    "cvc5_inductive_no_ematching",
    "cvc4_default",
)

# Vampire: imported paper list is single ``induction_portfolio``. With
# ``VAMPIRE_SERIAL_DUAL=on``, ``default_vampire_prove`` runs serial tip→portfolio
# instead of racing that singleton list.

# At most one induct variable per node.
MAX_VARS = 1

# Cap short-prove obligations per scheme axis (priority order; rest left open).
SCHEME_PROVE_MAX_OBLS = 8

# Max Phase-2 incremental re-proves per root node when Lib gains LLM lemmas.
MAX_INCREMENTAL_REPROVES = 3

# Ledger keys under failed_lemmas.json.
SCHEME_ATTEMPTS_KEY = "scheme_attempts"
SCHEME_PENDING_KEY = "scheme_pending_close"

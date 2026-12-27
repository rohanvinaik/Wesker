# Wesker code map

A navigation reference for the whole Wesker codebase, written to test it against the shared-language / cassette architecture (Uroboros ▸ Detective ▸ Wesker). Read-only survey: no existing code was changed; this is the one new file.

- **Measured:** 2026-12-27, `main`, Wesker 1.2.2. Suite run once under `.venv/bin/python` with `pytest-cov`: **2140 passed, 11 skipped, 512 s**; line coverage **80.0 %** (7,515 of 9,395 statements) over the files `pyproject.toml` does not omit.
- **How the tables were built.** Symbols come from `ast` (every top-level def/class and every method; nested closures are not listed). `cov` is *executed/measured lines inside the symbol's span* from that coverage run. `refs` is `prod/Detective/tests`: the number of identifier occurrences (Name, Attribute, import alias, string constant equal to the name) in `Wesker/*.py` / `Detective/*.py` / `tests/**/*.py`. It is a name count, not an LSP call graph, so it over-counts shared names and under-counts dynamic dispatch; it is good for finding the zero cases. `flag` marks: `framework-hook` (called by pytest/ast/importlib by name), `tests-only`, `Detective-only`, `ORPHAN`.
- **Two separate axes.** `cov` (reachability: does it run) is measured. **Alignment to the actual thesis** (the two papers: SSL and Significance Weighting) is a reading judgment, kept apart in section F: KEEP / RE-DO / RETIRE per unit, and stale tests deleted. A passing, covered test is not evidence the code is wanted.
- **Tools not used.** `hamilton` does not apply (Wesker is not a Hamilton dataflow project). Serena's LSP call graph was not driven; the name-count method above stands in for it, and every orphan claim in section D was re-checked by `grep` over Wesker, Detective and docs.

## Size

| | |
|---|---|
| Package files | 30 `.py` in `Wesker/` (+ `py.typed`) |
| Package lines | 28,819 (`engine.py` 12,113 = 42 %; `engine` + `ci` = 52 %) |
| Symbols | 816 listed (functions, classes, methods); 824 functions counting nested ones; 34 classes |
| Functions over 100 lines | 34; over 60: 72; over 40: 131 |
| Tests | 166 files in `tests/` (+ `tests/detective/` Detective-generated pins), 2,140 collected passing |
| Omitted from coverage by config | `cli.py`, `metrics.py`, `__main__.py`, `__init__.py` (their lines are unmeasured, `n/m` below) |
| Dependency | none beyond the test framework (`pytest` optional); Python 3.14, uses `ast`, `sys.monitoring`, `sys.settrace`, `pytest` plugin hooks |

---

# E. The critical sub-question, answered first (sections are ordered E, B, C, D, F, A: answer, seams, violations, work, alignment to the thesis, then the full map)

**Does Wesker's survivor/kill record carry the μ⁻ operator name (`none`, `const`, `id`) as a field, or only the `dimension` (`OUTPUT:return_none`)?**

**Neither, strictly. It carries `dimension`, and `dimension` carries the *mode* (a finer, different name), not the operator. Under a non-default setting it carries nothing.**

1. **Where the operator concept originates.** The perturbation is built by `_OutputMutator` (`engine.py:2096`; Form A) or by `_generate_output_wrappers` / `form_b` (`engine.py:3720`, `mu_minus.py:186`; Form B). Both are driven by a **mode string** (`return_none`, `return_const`, `return_identity`, `return_negate`, `yield_truncate`, `raise_swallow`, …) held in three hand-kept tables in `engine.py` (`_OUTPUT_SUB_MODES` 3386, `_OUTPUT_TYPE_CONDITIONAL` 3402, `_OUTPUT_YIELD_SUB_MODES` 3590, `_OUTPUT_CALL_SUB_MODES` 3611) plus `_OUTPUT_TEMPLATES`. The loop variable `mode` is in scope at the moment each `Mutant` is built (`_generate_output_perturbations`, `engine.py:3810`, the `for mode, desc in _output_sub_modes(observed)` loop). **The operator is never named at the point the mutant is built.**
2. **What `MU_MINUS_CATALOG` is.** `mu_minus.py:237`: 38 `MuMinusOperator(key, family, form, status, modes, note)` rows, i.e. *operator → set of `CATEGORY:mode` strings*, with a standing (`built` 30, `partial` 2, `realized_by` 2, `unsupported` 4). It is a **descriptive table**: its only production consumer is `policy.py:619`, which lists the `partial`/`unsupported` rows in the two-sign policy manifest as `negative_policy.unbuilt`; its only other consumer is a doc-consistency test (`tests/test_mu_minus_catalog_doc_intent.py`). **No function maps a mode (or a dimension) back to an operator, and no `Mutant` field holds an operator.**
3. **What is on the record Wesker hands up.** `Mutant` (`engine.py:186`) has `category, original_node, mutated_node, description, location, mutant_id, target_index, mutated_line, dimension, wrapper_factory`. The survivor dict (`ProfilingResult.value_survivor_records`, `engine.py:860`; `_unscored_record`, `engine.py:1119`) has `mutant_id, mutant (prose description), category, mutated_line, dimension, change, diff_summary, killed_by, elapsed_ms, survivor_class` (+ `equivalent`, `equivalence_warrant`). There is no `operator` and no `sub_mode` key.
4. **What `dimension` holds, measured by running `generate_mutants` on a two-return function:**
   - default (`greedy=True`): `OUTPUT:return_none:3`, `OUTPUT:return_identity:4` (`OUTPUT:<mode>:<source line>`, minted by `_OutputMutator._note`, `engine.py:2216`; Form B: `engine.py:3755`);
   - `greedy=False`: **`dimension == ""`** for every OUTPUT mutant, so the mode is not on the record at all and only the opaque `mutant_id` / prose `description` remain.
   The record is therefore not self-sufficient for the concept even at the mode level.
5. **Mode ≠ operator, and mode→operator is not a function in the catalog.** The catalog has 39 distinct mode strings over 38 operators, with
   - one operator to several modes: `±1` (`return_plus_one`, `return_minus_one`), `±ε` (`return_next_up`, `return_next_down`), `yield` (4 modes), `dict` (`return_drop`, `return_field_default`), `state-noop` (`STATE:remove_assign`, `STMT`);
   - one mode shared by two operators: **`OUTPUT:return_const` belongs to both `const` and `0`; `OUTPUT:return_drop` to both `drop` and `dict`**.
   So even a correct lookup needs a designated primary operator per mode, which the catalog does not state.
6. **How it crosses to Detective today: as a re-derived string, not a concept.** Detective's `equivalence.form_b_mode(dimension)` (`Detective/equivalence.py:2503`) splits `dimension` on `:` and tests the middle part against Wesker's `YIELD_MODES`/`CALL_MODES` to recover "which Form B mode is this". Its own docstring says: *"a dedicated `sub_mode` field on Wesker's mutant record would replace the parse"*. Detective also receives `mutant.wrapper_factory` and `mutated_node` (Python AST / live callable) directly (`Detective/engine.py:1730, 1735, 2345`). Detective names the operator nowhere; it carries `rec["dimension"]` and the prose `diff_summary`.
7. **Wesker re-derives it from its own field too.** `isolated_mutant_node` (`engine.py:3782`) does `mutant.dimension.split(":")[1] if mutant.dimension.count(":") >= 2 else ""` to get a mode it had when it built the mutant.

**Conclusion for the passthrough.** The operator cannot ride up the stack today: it exists only as the (implicit) mode choice at generation time and as a catalog that is never joined to a mutant. It *can* become a passthrough with a small, local change in Wesker, because the information is present at the exact point of construction. Minimum needed: (a) `Mutant` gains `operator` (and `mode`) set in the two generators from the mode loop variable; (b) the catalog gains one `mode → primary operator` lookup, resolving the two shared modes; (c) both appear on the survivor/kill record; (d) `isolated_mutant_node` and Detective's `form_b_mode` read the field instead of parsing `dimension`. Until then, Detective must re-derive from `dimension` (and fails to for `greedy=False`).

---

# B. The seams: what crosses, and in what form

| # | Seam | What crosses | Value or concept | Shared vocabulary? |
|---|---|---|---|---|
| S1 | **Python import surface** `from Wesker.engine/ci/... import ...` | ~60 names used by Detective: `generate_mutants`, `run_function_profiling`, `walk_functions`, `discover_test_callables`, `run_with_live_suite`, `refresh_live_suite`, `callable_*`, `bounded_join`, `purge_caches`, `MonitoringUnavailable`, … and **private** `_SESSION_BASELINE`, `_PROJECT_ROOT` | live Python objects and functions | No. This is a library API, not a language of values. A non-Python edition cannot satisfy it. |
| S2 | **`Mutant` object** | `original_node`/`mutated_node` (`ast.AST`), `wrapper_factory` (a live Python callable), `mutant_id`, `dimension`, `mutated_line` | the AST and callable are **implementation**; `dimension`/`mutated_line`/`mutant_id` are values | Partly. Detective compiles `mutated_node` itself (`Detective/engine.py:1735`) and diffs `ast.dump`s (`:2345`), so Python's AST is part of the contract. |
| S3 | **Survivor / kill record** (`value_survivor_records`, `killed_records`, `_unscored_record`; dict) | `mutant_id`, `mutant`, `category`, `mutated_line`, `dimension`, `change`, `diff_summary`, `killed_by`, `survivor_class`, `equivalent`, `equivalence_warrant` | `dimension`, `category`, `mutated_line`, `killed_by` are **values** (and `category`, `killed_by`, `survivor_class` are in a controlled vocabulary). `change`/`diff_summary`/`mutant` are **Python-source prose**. The *concept* (operator, sub-mode, "none fence") is **absent**. | Values yes; concepts no. |
| S4 | **`ProfilingResult.to_dict()` / JSON report** (`engine.py:935`, `ci.py profile_codebase`, `cli.py`, `.wesker-report.json`) | counts, `spec_pct`, `dof_*`, `kill_matrix`, `kill_relation`, plus many named **standing codes**: `execution_standing`, `fast_mode`, `memory_standing`, `determinism`, `kill_relation_standing`, `coverage_depth`, `is_gateable` | standing codes are genuine **concepts** (the lower layer's interpretation as a clean string) | Yes in form (this is the pattern the architecture wants). Some are Python-runtime-specific in meaning (`fast_mode` refuses on in-process hazards; `memory_standing` on `RLIMIT_AS`). |
| S5 | **Rates / classes** (`rates.py`): `survivor_class`, `kill_rate`, `rate_pct`, `NONE_SCORED` | one derivation of each rate and class, consumed by `engine`, `shards`, `action`, `sarif` | **concept**, computed once | Yes. The best-shaped seam in the package. |
| S6 | **Policy manifest** (`policy.mutation_policy(two_sign)`) | versioned, hashed description of what μ is: categories, eligibility, sub-modes, `negative_policy.unbuilt` | value + concept (the policy id is the certificate's key) | Yes in intent; but its mode lists are re-typed from `engine.py` tables (see V4). |
| S7 | **Trace evidence / session baseline** (`trace_evidence.py`, `trace_cache.py`, `session_manifest.py`) | per-TestId line/arc reach with admissibility; manifest digest; regime digest | values + concepts (`admissible`, `trace_admissibility` codes) | Concept names yes; content is Python line/arc and pytest node ids. |
| S8 | **SARIF / Action output** (`sarif.py`, `action.py`) | outward to CI, not up the stack | derived from S3 | n/a for cassettes; `sarif._RULE_HELP` is a parallel category vocabulary (V4). |
| S9 | **Isolated worker wire** (`isolation.py` ⇄ `_isolated_worker.py`) | source text + node ids in, verdict + exit code out, over a subprocess | value-only protocol; source text is Python | The one place a language-neutral boundary already exists in shape (a process with a text protocol), though its payload is Python source and pytest ids. |

**What would a cassette swap have to reimplement?** Everything Detective touches in S1 and S2: mutant generation over `ast`, compile/eval of mutants, pytest-driven test discovery and execution, `sys.monitoring` tracing, and the object model of `Mutant`. There is no seam above these that a Rust/C++ edition could fill without also being a Python process.

---

# C. Architecture violations, ranked by harm to a cassette swap / shared-language discipline

**V1. Concepts cross as Python objects and raw strings, not as a language (highest).** S1+S2: Detective consumes `ast.AST` nodes and a live `wrapper_factory` callable, imports private names, and calls into `engine`/`ci` directly. A swap beneath Detective is impossible, because the contract *is* Wesker's Python implementation. Fix class: a declared, serializable record vocabulary (see D1).

**V2. The mutant's concept (operator, mode) is dropped at construction and re-derived downstream from `dimension`.** Section E. Specific sites: `engine.py:3782` (Wesker re-parses its own field), `Detective/equivalence.py:2503` (`form_b_mode`), and `dimension == ""` when `greedy=False` (`engine.py:3810`, the `dimension=keys[i] if i < len(keys) else ""` expression). `dimension` is doing three jobs: greedy cover-set key, positional identifier (`:line`), and the only carrier of the sub-mode. Detective's docstring already asks for a `sub_mode` field.

**V3. Operator ↔ mode ↔ dimension is three vocabularies with no single source.** `MU_MINUS_CATALOG` (`mu_minus.py`) lists operators and `OUTPUT:mode` strings; `engine.py` holds four separate tuples (`_OUTPUT_SUB_MODES`, `_OUTPUT_TYPE_CONDITIONAL`, `_OUTPUT_YIELD_SUB_MODES`, `_OUTPUT_CALL_SUB_MODES`) plus `_OUTPUT_TEMPLATES` and the `if self.mode == ...` ladder in `_OutputMutator._perturbed` (`engine.py:~2150`); `mu_minus.py` has `YIELD_MODES`/`CALL_MODES`; `policy.py:391-402,608-613` re-lists them; `MU_MINUS_CATALOG.md` re-states them. Consistency is enforced only by `test_mu_minus_catalog_doc_intent.py`, i.e. by a test, not by one source. (The catalog is the better home: it already carries family, form and standing.)

**V4. Duplicated category vocabulary.** `MutationCategory` (`engine.py:153`), `policy._categories` (142 lines of per-category manifest), `filter.py` category tables, `sarif._RULE_HELP` (lacks `DATAFLOW` and `OUTPUT`, so those fall to `_GENERIC_HELP`), `action.py` text, and `tests`. A category added to the enum is silently incomplete in SARIF (the module even says it degrades "to a generic rule instead of raising").

**V5. Non-SICP shape: three engine functions are whole subsystems.** `run_function_profiling` **1,084 lines**, `run_function_converged` **793**, `evaluate_mutant` **616**, then `profile_codebase` 318, `build_session_baseline` 298, `run_in_session` 287, `_build_test_scope` 258, `cli.main` 238, `_trace_one_multi` 237, `run_with_live_suite` 218, `metrics.main` 216, `trace_suite` 208, `mutation_policy` 187, `action.main` 187. 34 functions exceed 100 lines. Each does generation + scoping + execution + classification + record building in one body; the same record is built in more than one place (`_unscored_record` exists *because* "two builders of one record are two answers to one question", its own docstring).

**V6. `engine.py` is 12,113 lines in one file with 29 classes and 313 functions** spanning eight unrelated concerns (record types; the AST mutators; mutant generation; greedy dimension cover; session baseline + trace budgets; evaluation/patching/timeouts/memory watch; profiling/sampling; equivalence; multi-pass convergence). The package already shows the right pattern elsewhere (`tce`, `rates`, `swap_plan`, `subsumption`, `shards`, `write_authority`, `monitoring`, `interrupt`, each one concern), so this is unfinished extraction, not a style. It also hides the seam: S1's private imports (`_SESSION_BASELINE`) exist because the baseline lives inside `engine`.

**V7. Values re-computed instead of consumed (the AGENTS.md "measurement/decision gap").** Examples in the code: `_count_output_targets` runs the mutator in record mode "so the counter and the transformer cannot drift" (good: one place) but `_count_output_wrapper_targets` and `_generate_output_wrappers` each call `form_b_output_modes(_has_own_yield, _has_own_raise)` separately (two reads of the same facts); the target index `target_index` is positional and the `dimension` string re-encodes position (`:line`); `isolated_mutant_node` re-parses the dimension (V2); `survivor_class` is derived in `rates.py` (good) but `killed_by not in ("assertion","exception")` is re-tested in `value_survivor_records` (`engine.py:890`) beside it.

**V8. Python-specific encoding in the records handed up.** `change` (`'n >= 10 → n > 10'`), `diff_summary` and `mutant` description are unparsed Python source/prose; the `description` for an OUTPUT mutant is a sentence ("return value -> None (does any test pin that the output exists?)") used as both identity text and human help. A non-Python edition would have to fabricate Python-looking strings.

**V9. Dead or orphaned code (small).** Re-checked by grep, so these are firm:
- `memory_guard.worker_count` (`memory_guard.py:299`, 26 lines): **no caller in Wesker, Detective or tests**; named in two docstrings as the basis of "the portable memory guarantee". Orphaned (deliberately-built-but-unwired, or dead).
- `isolation.run_mutant_isolated` (400) and `run_pytest_node_isolated` (256): no production caller in Wesker or Detective; used only by tests; superseded by the persistent-worker path (`isolation.py:765` says the one-shot "pays pytest startup per mutant"). `isolation.aggregate_kill_reason` (380): pinned by a Detective-generated test, no production caller.
- `ci.callable_base_name` (953): tests-only. `ProfilingResult.observed_union/admissible_union/admissible_arc_union` (`engine.py:905-925`): tests-only.
- `ci.profile_function` (1380): documented public entry (`docs/usage.md`), referenced by Detective docstrings, exercised only by a subprocess test (so `cov 1/32` here); not orphaned, but unreached in-process.
- `Mutant.wrapper_factory` is a live in-process callable on a record type that is otherwise data; it is a seam leak (V1), not dead.
- Not dead, but easy to misread as such: all `visit_*` and `pytest_*` methods (framework-dispatched; flagged `framework-hook`).

**V10. Unreached code (coverage, not orphan).** `_isolated_worker.py` 17 % (it runs in a child process, which `pytest-cov` did not follow; the suite does exercise it through `tests/test_isolation.py`, so this is a measurement gap, not an untested file), `verification_manifest.py` 0 % (a pytest plugin loaded in a subprocess, same cause), `write_authority.py` 52 %, `action.py` 66 %, `memory_guard.py` 70 %, `shards.py` 73 %, `pytest_discovery.py` 74 %, `monitoring.py` 75 %, `line_coverage.py` 78 %. Treat the first two as unmeasured, not untested; the rest are real unreached lines (per-symbol detail in section A).

**Positives to preserve** (already the target shape): `rates.py` (one derivation per rate/class), the named standing codes of S4, `tce.py`/`subsumption.py`/`swap_plan.py`/`shards.py`/`trace_evidence.py` (single-concern, pure), the pure-decision pattern (`stale_memory_standing`, `form_b_output_modes`, `aggregate_kill_reason`), and `ProfilingResult.to_dict` already being a plain-dict serialization.

---

# D. Work needed: Wesker's "new process"

In dependency order. Each is a change in Wesker only; none changes Detective's code except where noted as the consumer that deletes its re-derivation.

1. **Declare the seam as data (fixes V1, V8).** One module (e.g. `Wesker/record.py`) defining the survivor/kill record as a plain, JSON-serializable shape with a controlled vocabulary, produced by one builder that `_unscored_record`, `value_survivor_records`, `killed_records` and `to_dict` all call. Fields: the existing values (`mutant_id`, `category`, `mutated_line`, `dimension`, `killed_by`, `survivor_class`) plus the concepts below. `ast` objects and `wrapper_factory` stay inside Wesker (a Detective-side change to stop reading `mutated_node` is separate and follows).
2. **Put the operator and mode on the mutant at construction (fixes V2, answers E).** `Mutant.operator` and `Mutant.mode`, set in `_generate_output_perturbations` and `_generate_output_wrappers` from the `mode` loop variable; both carried to the record from step 1; `dimension` stays the cover-set key only, and is set for `greedy=False` too (or the record stops depending on it). Delete `engine.py:3782`'s parse. Detective then deletes `form_b_mode`'s parse.
3. **One source for the μ⁻ vocabulary (fixes V3).** Make `MU_MINUS_CATALOG` rows own `mode`, description, Form A/B, applicable types and the Form B decorator name; derive `_OUTPUT_SUB_MODES`, `_OUTPUT_TYPE_CONDITIONAL`, `_OUTPUT_YIELD_SUB_MODES`, `_OUTPUT_CALL_SUB_MODES`, `YIELD_MODES`, `CALL_MODES`, the policy manifest lists and `MU_MINUS_CATALOG.md` from it. Add `operator_of(mode)`, with an explicit primary operator for `return_const` and `return_drop`. The consistency test then checks the derivation instead of two hand-kept copies.
4. **One category vocabulary (fixes V4).** Give `MutationCategory` members (or a table keyed by them) the SARIF help, policy blurb and filter metadata; delete the parallel dicts; add `DATAFLOW` and `OUTPUT` SARIF help.
5. **Split `engine.py` along its eight concerns and break the three giants (fixes V5, V6).** Suggested modules: `records.py` (Mutant/MutantResult/CategoryResult/ProfilingResult), `mutators.py` (the `_*Mutator` classes), `generate.py`, `cover.py` (greedy), `baseline.py` (SessionBaseline/trace budgets/`_SESSION_BASELINE`), `evaluate.py`, `profiling.py`, `equivalence.py`, `converge.py`. Then decompose `run_function_profiling`, `run_function_converged`, `evaluate_mutant` into named stage functions each returning one value consumed by the next. Keep every public name importable from `Wesker.engine` until Detective is updated, so the split is a no-op for the seam.
6. **Retire the private imports (fixes part of V1).** Expose `session_baseline()` accessors instead of `_SESSION_BASELINE` and `_PROJECT_ROOT`; Detective's six uses switch to them.
7. **Make each derived fact be computed once (fixes V7).** `form_b_output_modes` read once per function and passed to both counter and generator; `killed_by not in (...)` replaced by the `survivor_class` already computed in `rates.py`.
8. **Settle orphans (fixes V9).** Decide for `memory_guard.worker_count` (wire it into worker admission, as its docstring says, or delete it and fix the two docstrings); remove `run_mutant_isolated`/`run_pytest_node_isolated` if the persistent worker is the only path, or record them as pending integration with the intended consumer; the three `ProfilingResult.*_union` methods likewise.
9. **Measure what is unmeasured (V10).** Enable subprocess coverage so `_isolated_worker.py` and `verification_manifest.py` report real numbers; then the reached/unreached column is complete for the whole package.
10. **Decide the cassette boundary explicitly (a design decision, not a fix).** Today only S9 (the isolated worker's source-in / verdict-out process boundary) has the shape of a language-neutral seam. Whether the swappable "cassette" is the whole of S1–S4 or the S9 process protocol determines the scope of steps 1 and 6. This needs the owner's ruling before it is specified.

---

# F. Alignment to the actual thesis (separate from reachability)

**Yardstick.** Not the in-repo docs, not the tests. The two papers: *Semantic Specification Learning* (SSL; §§1-5 and the mandatory joint-space phase) and *Significance Weighting* (§§1-9). What they require of a perturbation generator, stated as the checks used below:

- **T1. A finite space of admissible readings, resolved by observation.** For a program: the behaviors the spec/tests leave open. Each mutant is one *question*, one distinction (SSL "the experimental unit is a question about one missing coordinate in one definition"; significance weighting "semantic obligations describe what must be distinguished"). A survivor is an unresolved obligation.
- **T2. A signed, scoped distinction as the unit.** SSL: "a coordinate may have a justified sign in {-1,0,+1}", "the reusable output is a signed, scoped implication with a recorded derivation". For Wesker: each perturbation must be minted as a **clean sign**: its polarity (μ⁺ / μ⁻), its operator concept, its scope (site), at its origin, so higher layers consume it without re-deriving.
- **T3. Zero is substantive; unknown is never zero.** A proven orthogonality is a conclusion; an unmeasured or unproven thing stays open and never counts as resolved or as zero.
- **T4. Certificate cost σ(R), not coverage.** σ(R) = least test cost to detect every obligation in R. The next query is the one that drops minimum residual cost, "not the most immediate coverage"; "never one uncalibrated score". The input σ needs from the bottom layer is the **per-test detection relation D(e) ⊆ P**.
- **T5. Joint space, not marginal.** SSL reports the joint count and says the marginal sum "remains an upper bound, not a substitute"; dependencies between distinctions (exclusions, implications) must be carried.
- **T6. Structural amplification and bridge complementarity.** One resolution enables others; the borrowed fixed-union greedy guarantee does *not* hold when reachability changes (Significance Weighting §4).
- **T7. Keep the incomplete candidate; do not sample the completeness claim.** (SSL step 5; a sample is not a completeness measurement.)

**Wesker's role (given):** perturbation generation. It produces the μ⁺ and μ⁻ distinctions that probe the space and the raw per-test kill relation; Detective measures σ; Uroboros runs the learning conversation.

Verdicts per unit: **KEEP** (instantiates the thesis), **RE-DO** (plays a thesis role but in the wrong form), **RETIRE** (the thesis does not call for it), plus **UNDECIDED** where the code's role depends on a ruling I cannot read from the papers. Units are whole modules or named regions (26 in all). These are reading judgments, not measurements.

## F1. Verdict per unit

| # | unit | thesis role | verdict | reason against T1-T7 |
|---|---|---|---|---|
| U1 | `Mutant` record and the survivor/kill record builders (`engine.py:186`, `_unscored_record` 1119, `value_survivor_records` 860) | the **sign** as carried to the next layer (T2) | **RE-DO** | The distinction's polarity, operator and scope are not signs on the record. Polarity is implicit in `category == OUTPUT` / a `two_sign` flag (no `polarity` field); the operator is absent (section E); the sub-mode lives inside the `dimension` string, which is also the cover-set key and a position (`:line`). Python `ast` nodes and a live callable ride on the record instead. The signed, scoped, recorded-derivation form (T2) is not what is minted. |
| U2 | μ⁺ perturbation family: `MutationCategory` + `_Value/_Boundary/_Swap/_State/_Type/_Exception/_Arithmetic/_Logical/_Stmt/_Dataflow Mutator` and their generators (`engine.py:1218-3193`) | the **perturbation family** (T1): each mutant a distinct question; a survivor is an unresolved obligation | **KEEP** | Each operator is built as "one behavioral question" with its own dimension ("Four independent questions per operator, each its own behavioral dimension"); conservatism rules withhold a dimension rather than fabricate one (T3 direction). Local guards (W1, `docs/KNOWABILITY_II_WESKER.md`) make the BOUNDARY family complete over the 3-region local type, which is exactly "the distinctions σ needs". Caveat for review, not a verdict change: DATAFLOW "TRIPLES the universe" (its own comment); whether each added dimension is a distinction the spec leaves open or a count inflating the space is a question for Rohan. |
| U3 | μ⁻ OUTPUT family: `_OutputMutator`, `_OUTPUT_*` mode tables, `_OUTPUT_TEMPLATES`, `_generate_output_perturbations`, `_generate_output_wrappers`, `isolated_mutant_node` (`engine.py:2096-2290, 3386-3900`) | the **forbidden-output family** μ⁻ (T1) and the sign it must mint (T2) | **RE-DO** | The family is right (Def. 11.8, type-conditional Fork 2, Form A/B): it correctly generates the output distinctions σ(P, μ∪μ⁻) needs. The form is wrong: it discards the operator the loop is iterating over, mints the mode as a substring of `dimension`, sets `dimension=""` when `greedy=False`, and re-parses it (`engine.py:3782`). Mechanism (mode strings, the if-ladder, four parallel tables) leaks where a sign should be. |
| U4 | `MU_MINUS_CATALOG` / `MuMinusOperator` (`mu_minus.py:204-466`) | the **sign vocabulary** for μ⁻: 38 operators, family, form, standing | **KEEP** | This is the shared-language object the thesis wants, with a standing that already honours T3 (`built`/`partial`/`realized_by`/`unsupported`, and the manifest lists what a certificate does *not* cover). It is the one source and is **not consumed per mutant**; D2/D3 wire it. Needs `mode → operator` with a primary operator for the two shared modes. |
| U5 | μ⁻ Form B runtime wrappers (`form_b`, `_yield_wrapper`, `_stale_wrapper`, `_swallow_wrapper`, `stale_memory_standing`) | μ⁻ distinctions not expressible as a return rewrite (generator yields, previous return, swallowed raise) | **KEEP** | Real distinctions (stale, yield, raise) the family calls for; `stale_memory_standing` ties a stale kill to one test boundary so the verdict is a fact about the suite, not order (a T3-style honesty). |
| U6 | greedy dimension cover and its coverage guarantee: `_select_greedy`, `dimension_budget`, `coverage_floor`, `greedy_coverage_guarantee`, `dof_covered`/`dof_pct` | selecting which perturbations to run | **RE-DO** | The dimension as obligation identity is right (keep that). The *framing* is the fixed-union submodular coverage guarantee, which Significance Weighting §4 says does not transfer once reachability changes, and `action.py` itself says the headline is "~always 100%" and "a proof of selection, not of the suite". Selection by marginal coverage is the thing T4 distinguishes from residual certificate cost. With a singleton cover set per mutant it reduces to "one mutant per dimension", so the guarantee machinery carries no thesis load. |
| U7 | mutant evaluation: `evaluate_mutant`, `_run_test_with_timeout`, `_evaluate_isolated`, `StepPlan`, `_PatchProof`, `MutantResult` | observing whether a test distinguishes the perturbation | **KEEP** | Its dispositions implement T3: `diverged`/`undetermined` never a kill, `entered=None` is "not observed" (never `not_entered` by guess), `constructed/installed` separate harness failure from survival, `unscored` mutants stay out of the denominator under their own names. Its *shape* (three 600-1,100-line functions) is a separate SICP matter (V5), not a thesis verdict. |
| U8 | the per-test kill relation: `kill_relation`, `killer_reasons`, `unresolved_tests`, `kill_relation_standing` (`engine.py` full-matrix scan, Detective #145) | **D(e) ⊆ P**, the input to σ(R) (T4) | **KEEP** (central) | It is exactly the set-cover input: for each mutant, *every* test that kills it, with `unresolved` cells neither kill nor pass, and a standing code saying whether the relation is whole ("an empty dict is a claim ONLY under the standing 'complete'"). The most thesis-fit structure in Wesker. |
| U9 | `kill_matrix` (first-killer credit) | an older kill record | **RE-DO** | Its own docstring: "a fact about execution order", not about the suite. T4 needs the full relation (U8). Keep only as a derived view; stop treating it as the record. 8 test files read it. |
| U10 | aggregation and the scalar headline: `ProfilingResult.to_dict`, `spec_pct`, `dof_pinned/dof_total`, `effective_kill_pct`, `survival_rate` | reporting the resolved fraction | **RE-DO** | `spec_pct` = pinned dimensions / total dimensions is a **coverage fraction and a marginal count**, and is published as the one headline. T4: "never one uncalibrated score"; T5: dimension count is the marginal potential, not the joint. The named standing codes (`execution_standing`, `none_scored`, `memory_standing`, `kill_relation_standing`) are KEEP-quality and should be the surface; the scalar should be derived downstream, with the obligation set and relation carried. |
| U11 | `run_function_sampling`, `SamplingResult`, sampling options | a budget-limited sample of the universe | **RETIRE** | T7: a sample "is not a completeness measurement"; Wesker's own `subsumption.py` says manage cost "by duplication, not by sampling". Nothing in Wesker or Detective calls it (only `__init__` re-export and a Detective docstring); one test file touches it. |
| U12 | `run_function_converged` (793 lines) and multi-pass convergence | repeated passes until every dimension has a mutant | **UNDECIDED** | Used by `ci.py`. The papers' loop is "resolve, learn, replay"; this loop re-selects further mutants per dimension for confidence. Whether that is the thesis's resolution loop (Detective's `converge` supersedes it) or leftover coverage chasing depends on how Detective's converge relates to it; ask Rohan. |
| U13 | equivalence: `tce.py`, `check_equivalent`, boundary-probe, warrants (`equivalence_warrant`, `candidate_equivalent`) | removing a "perturbation" that is the same reading | **KEEP** | A mutant identical to the original is not a distinction (T1). The two classes are kept apart, "candidate-equivalent UNPROVEN stays in the denominator", never promoted by assertion: T3 exactly. |
| U14 | `subsumption.py` (+ W1 `subsumed_by` in `KNOWABILITY_II_WESKER.md`) | structural amplification / dependence among distinctions (T5, T6) | **KEEP** | Empirical redundancy groups are labelled as an empirical fact about the current suite, never shrinking the universe. Gap, not defect: only the *empirical* half exists ("Static subsumption ... is NOT implemented"), so Wesker cannot supply the joint (not marginal) obligation space T5 asks for. |
| U15 | `rates.py` | one derivation per class and rate | **KEEP** | `survivor_class` (`survived`/`candidate_equivalent`/`proven_equivalent`/`crash_class`) is a clean concept computed once; `NONE_SCORED` is "unknown is never zero" as a value. |
| U16 | reach / evidence stack: `trace_evidence.py`, `trace_cache.py`, `session_manifest.py`, `line_coverage.py`, `monitoring.py` | whether a test reaches the site at all (the first condition for D(e)); admissibility of an observation | **KEEP** | Reach is evidence about whether a test *could* distinguish; its admissibility ledger (baseline-failing, truncated, uncontained) keeps a bad observation from resolving anything (T3). Python line/arc tracing is edition-specific (D10). |
| U17 | containment substrate: `isolation.py`, `_isolated_worker.py`, `interrupt.py`, `memory_guard.py`, `write_authority.py` | making "survived" mean *unresolved*, not "harness failed" | **KEEP** | A runaway or a refused write must come out `undetermined`/`uncontained`, not as a kill or a survivor (T3). Edition-specific mechanism, thesis-required behaviour. |
| U18 | `shards.py` | merging whole-codebase measurements | **KEEP** | Merge with named standings and reconciling counts; no silent shrink of the base. |
| U19 | `pytest_runner.py`, `pytest_discovery.py`, `self_profile.py`, `verification_manifest.py` | running the suite (the certificate) against a perturbation | **KEEP** | Required to produce D(e); pytest-specific, so the part a cassette swap replaces. |
| U20 | `policy.py` | declaring the family as a versioned, hashed object (the declared basis; `negative_policy.unbuilt` names what a certificate does not cover) | **KEEP** | Matches SSL's "freeze the candidate, coordinate basis ... and retain each unresolved sign domain" and T3 (names what is not covered). Its OUTPUT mode lists should be *derived from* U4, not re-typed (D3). |
| U21 | `filter.py`, `swap_plan.py` | not generating distinctions the code cannot ask (Monty Hall; hard budget on argument-order questions) | **KEEP** | Withholds a dimension rather than fabricating one. |
| U22 | `sarif.py` | surfacing each unresolved obligation as a located task | **RE-DO** | The purpose is thesis-right (a survivor is a work item). The form carries a parallel category vocabulary (`_RULE_HELP`) with no `OUTPUT`/`DATAFLOW` entry, so a μ⁻ survivor arrives as a generic rule. The task should render from the sign (operator + site), not from a category label. |
| U23 | `action.py` | CI summary, badge, gate | **RE-DO** | A single "N % spec" headline and gate is the one-score reading T4 rejects. The content to report is the obligation set, the relation's standing and the named standings. |
| U24 | `metrics.py` (704 lines; omitted from coverage) | "specification metrics engine for badge generation": text-level operator swaps, MC/DC, "mean sigma", written for ModelAtlas/LintGate | **RETIRE** | A parallel, older mutation measurement beside the real engine, with its own `σ` label for a different quantity, MC/DC scoring-core checks and badge output. The thesis calls for none of it; the real σ is Detective's, and Wesker's perturbations come from `engine.py`. |
| U25 | `cli.py`, and `ci.py` orchestration (`profile_codebase`, `run_with_live_suite`, `callable_*` identity) | running the measurement over a codebase; naming each test/callable | **KEEP** | `callable_test_id`/`callable_node_id` are the shared test-identity concept (D(e) needs a stable test vocabulary). Orchestration shape is an SICP issue (V5), not a thesis verdict. |
| U26 | orphans: `run_mutant_isolated`, `run_pytest_node_isolated`, `aggregate_kill_reason`, `memory_guard.worker_count`, `ProfilingResult.observed_union`/`admissible_union`/`admissible_arc_union`, `ci.callable_base_name` | none | **RETIRE** | No production consumer anywhere (V9). The persistent isolated worker supersedes the one-shot path. |

**Totals: 26 units. KEEP 15, RE-DO 7 (U1, U3, U6, U9, U10, U22, U23), RETIRE 3 (U11, U24, U26), UNDECIDED 1 (U12).**
KEEP units: U2, U4, U5, U7, U8, U13, U14, U15, U16, U17, U18, U19, U20, U21, U25 (15).

## F2. Headline thesis-fit findings

1. **The perturbation family is the thesis's; the sign is not.** Wesker generates the right distinctions (μ⁺ operators each as one behavioral question; μ⁻ Def. 11.8 with Fork 2 type conditionals; Form B). It mints them as a mutant plus a positional string, not as a signed, scoped distinction. Polarity, operator and scope are the three parts of a sign (T2); none is a field today (section E). This is the single largest gap, and it sits at the origin, so every layer above must re-derive.
2. **Unknown-is-never-zero is already Wesker's strongest, most native practice** (U7, U13, U15, U17, `none_scored`, `entered=None`, `undetermined`, `candidate_equivalent` kept in the denominator). KEEP and do not disturb it while re-doing U1/U3.
3. **The per-test kill relation (U8) is the thesis-shaped output.** It is D(e) ⊆ P. What Wesker lacks is the *obligation set itself as a first-class value* alongside it (P with identities that survive across runs). `dimension` and `mutant_id` are the nearest things, and `dimension` is positional and sometimes empty.
4. **Coverage reasoning is the part that contradicts the papers.** The greedy guarantee, `dof_pct`, `spec_pct`, and the single headline (U6, U10, U23) are the "most immediate coverage" and "one uncalibrated score" the significance paper separates from certificate cost. They were built correctly for their stated purpose; the purpose is superseded.
5. **Joint vs marginal (T5) is unimplemented on this side.** `dof_total` is the marginal count; only empirical subsumption exists; static subsumption is explicitly absent. Wesker can supply neither the joint obligation space nor amplification beyond what one suite happens to show.
6. **Wesker carries a whole second product (U24 `metrics.py`)** with its own "mean sigma" and MC/DC badge. It uses the word σ for a different quantity than the thesis's σ(P, μ) and is unconnected to the engine; retire before it confuses the vocabulary.
7. **Dead weight with no thesis role:** sampling (U11, contradicts T7) and the orphan set (U26).

## F3. Tests: delete or rewrite, per the thesis (stale tests die)

A test pinning wrong-per-thesis code is deleted, and the replacement is written from the thesis, not from the old behaviour. Counts are files among the 219 under `tests/` that mention the symbol; each still needs reading before deletion.

| pins | files | verdict |
|---|---|---|
| the mode recovered by parsing `dimension` (`m.dimension.split(":")[1]`, `[2]` as line): `test_mu_minus_form_b_intent.py:65`, `test_output_perturbation_mu_minus_intent.py:101,115,220`, `test_mu_minus_families_intent.py:115` | 3 | **DELETE the parse assertions**; replace with assertions that each μ⁻ mutant carries `operator`, `mode` and `polarity` as fields (written from the catalog, T2). Highest priority: these tests are why U1/U3 look correct. |
| `.dimension` read as the sign carrier (other uses as the cover-set/obligation key are fine): `test_engine.py`, `test_dof_budget.py`, `test_dataflow.py`, `test_shard_merge_intent.py`, `test_b_classes_intent.py`, `test_stale_test_boundary_intent.py`, `test_annotation_exclusion_intent.py` | up to 13 | **REVIEW each**: keep where `dimension` is the obligation identity (T1); delete where it stands in for operator/mode. |
| `wrapper_factory`, `mutated_node`/`original_node` as the record's content | 3 / 17 | **REWRITE** against a record view without Python objects once U1 is re-done; the AST stays an internal of generation. |
| `kill_matrix` first-killer (U9): `test_isolation.py`, `test_scope_matrix_differential.py`, `test_scope_tests_verdict_exact.py`, `test_subsumption.py`, `test_nested_measurement_intent.py`, `test_kill_relation_intent.py` (this one is U8: KEEP) | 8 | **DELETE** those that pin first-killer credit as the record; **KEEP** `test_kill_relation_intent.py`. |
| coverage guarantee (U6): `test_coverage_floor_synth.py` (Detective-generated) | 1 | **DELETE** with `greedy_coverage_guarantee`/`coverage_floor`; do not edit a generated pin. |
| sampling (U11): `test_b_classes_intent.py` (mentions `SamplingResult`) | 1 | **DELETE** the sampling assertions only; the file's other classes (B-classes, `survivor_class`) are U15: KEEP. |
| `metrics.py` (U24): `detective/test_Wesker_metrics_mcdc_standing_3802a2c657_synth.py` | 1 | **DELETE** with the module. |
| `action.py` headline/gate (U23): `test_action_gates.py`, `test_action_stack_dump_intent.py`, `test_action_stream_reentry.py`, three `detective/*action*_synth.py`, and about 14 more | up to 20 | **REVIEW**: keep those pinning containment, truncation and refusal honesty (T3); delete those pinning the single-percentage headline. |
| one-shot isolated and orphans (U26): `test_isolation.py` (parts), `detective/test_Wesker_isolation_aggregate_kill_reason_..._synth.py`, `test_ci.py` / `test_trace_evidence.py` / `test_baseline_outcome_typing_intent.py` (the three `*_union` / `callable_base_name` uses) | 5 | **DELETE** with the symbols. |
| the catalog-vs-engine-table consistency tests: `test_mu_minus_catalog_doc_intent.py`, `test_mu_minus_catalog_intent.py`, `test_output_mode_applies_intent.py`, `test_policy.py` | 4 | **REWRITE** after D3: the consistency they police disappears when one source derives the rest. |
| SARIF vocabulary | 0 | none pin it (gap: add a thesis-derived test that a μ⁻ survivor renders from its operator). |

Detective-generated `tests/detective/*_synth.py` pins are regenerated after the function is re-done, never edited.

## F4. Effect on section D (work needed)

D1-D3 are re-aimed at the thesis, not at "cleanliness": U1/U3 are the **sign-minting** repair (polarity, operator, scope as fields at origin) and U4 becomes the single source. Add: **D12** carry the obligation set P and the full relation D(e) as first-class values with stable identities (U8 plus a non-positional obligation id), keeping `kill_matrix` only as a derived view; **D13** replace the headline scalar by named standings plus the relation (U10, U23); **D14** retire U11, U24 and U26 with their pins; **D15** rule on U12; **D16** (a design item, not a fix) static subsumption to give a joint rather than marginal obligation space (T5), which is the one capability the thesis asks of the bottom layer that Wesker does not have at all. D11 (re-aim the suite) is replaced by F3 above.

---

# A. Module-by-module map

Navigation order: record types → generation → evaluation → profiling → orchestration → support. One-line role of each file, then its symbol table (with line, length, per-symbol coverage, purpose from its docstring, reference counts, flag).

| file | lines | role | cov |
|---|---|---|---|
| `engine.py` | 12,113 | the mutation engine: records, mutators, generation, greedy cover, session baseline, evaluation, profiling, equivalence, convergence | 87 % |
| `ci.py` | 2,819 | whole-codebase runner: test discovery, live-suite, `profile_codebase`, per-callable identity (`callable_*`), report | 84 % |
| `action.py` | 1,278 | GitHub Action entry; markdown summary, badge, gate | 66 % |
| `monitoring.py` | 1,184 | sole owner of `sys.monitoring`; deterministic step budget | 75 % |
| `line_coverage.py` | 1,063 | per-test line/arc tracing of a target function | 78 % |
| `_isolated_worker.py` | 1,227 | child-process worker: run node ids against mutants | 17 % (subprocess; unmeasured) |
| `pytest_runner.py` | 972 | live-session pytest execution (`run_in_session`) | 86 % |
| `isolation.py` | 926 | parent side of the isolated worker; hazards; fast-mode standing | 91 % |
| `interrupt.py` | 644 | stopping a runaway test thread; bounded join | 91 % |
| `policy.py` | 636 | the versioned mutation policy object | 100 % |
| `write_authority.py` | 591 | where a test under a mutant may write | 52 % |
| `memory_guard.py` | 508 | capacity-aware memory guard | 70 % |
| `shards.py` | 486 | shard plan / record / merge of the whole-codebase run | 73 % |
| `mu_minus.py` | 466 | μ⁻ Form B runtime wrappers + operator catalog | 98 % |
| `metrics.py` | 704 | spec-metrics / badge generation | n/m |
| `trace_cache.py` | 428 | persisted session baseline | 95 % |
| `pytest_discovery.py` | 408 | pytest-driven test discovery | 74 % |
| `session_manifest.py` | 405 | what pytest actually did (manifest, regime digest) | 98 % |
| `trace_evidence.py` | 345 | outcome-qualified per-TestId evidence ledger | 100 % |
| `cli.py` | 286 | `wesker` console command | n/m |
| `tce.py` | 254 | trivial-compiler equivalence | 88 % |
| `filter.py` | 245 | Monty Hall category filtering | 100 % |
| `sarif.py` | 230 | SARIF 2.1.0 output | 95 % |
| `self_profile.py` | 224 | private copy of Wesker so it can profile itself | 88 % |
| `rates.py` | 122 | every rate / survivor class, one derivation each | 97 % |
| `swap_plan.py` | 72 | argument-order questions at a call site | 100 % |
| `subsumption.py` | 67 | empirical mutant redundancy | 100 % |
| `verification_manifest.py` | 43 | pytest plugin emitting the collection basis (subprocess) | 0 % (subprocess; unmeasured) |
| `__init__.py`, `__main__.py` | 68, 5 | public re-exports; `python -m Wesker` | n/m |

### Where things live inside `engine.py` (by line range)

| lines | concern | main symbols |
|---|---|---|
| 1–1217 | constants; record types and their serialization; kill/survivor record builders | `MutationCategory` 153, `Mutant` 186, `MutantResult` 220, `CategoryResult` 523, `SamplingResult` 574, `ProfilingResult` 636, `_unscored_record`, `_containment_lost` |
| 1218–2927 | the AST mutators, one per category | `_BaseMutator` 1221, `_Value/_Boundary/_Swap/_State/_Type/_Exception/_Output/_Arithmetic/_Logical/_Stmt/_Dataflow Mutator` |
| 2928–3193 | per-category mutant generation, dimension counting | `_generate_*`, `_record_*_dimensions`, `_count_*_targets` |
| 3193–3932 | greedy cover; μ⁻ OUTPUT generation (3386–3900) | `_select_greedy`, `_output_sub_modes`, `_generate_output_perturbations` 3810, `_generate_output_wrappers` 3720; `generate_mutants` (dispatch) is at 5570 |
| 3933–5830 | session baseline and trace budgets; test scoping | `SessionBaseline` 3970, `LazySessionBaseline` 4158, `build_session_baseline` 4613, `_build_test_scope` 5172, `_SESSION_BASELINE` |
| 5831–8952 | mutant evaluation: patching, timeouts, memory watch, isolated path | `evaluate_mutant` 7621, `_run_test_with_timeout` 8743, `_evaluate_isolated` 9418, `_PatchProof`, `_MemoryWatch`, `StepPlan` |
| 8953–10867 | sampling and profiling | `run_function_sampling` 8956, `run_function_profiling` 9782 |
| 10868–11284 | universe estimation; equivalence | `estimate_universe_size`, `check_equivalent` |
| 11285–12113 | multi-pass convergence | `run_function_converged` 11321 |

---

## Symbol tables

### `Wesker/__init__.py` (68 lines; omitted from coverage by pyproject)

_Wesker — in-process AST mutation testing for Python._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|

### `Wesker/__main__.py` (5 lines; omitted from coverage by pyproject)

_Allow `python -m Wesker` invocation._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|

### `Wesker/_isolated_worker.py` (1227 lines; statements 518, covered 17%)

_Worker:_

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 52 | `standalone_load_standing` | def | 21 | 6/6 | How a target no collected test imported may be loaded (#46, pure — pinned). | 1/0/2 |  |
| 75 | `_real_name_candidates` | def | 15 | 1/14 | Dotted names ``target`` could import under, one per ``sys.path`` entry that contains it. | 1/0/0 |  |
| 92 | `_import_or_none` | def | 7 | 1/5 | ``importlib.import_module(name)``, or None when that name does not import. | 1/0/0 |  |
| 101 | `_import_under_real_name` | def | 8 | 1/7 | The module for ``target`` imported by a dotted name whose ``__file__`` is that file, or None. | 1/0/0 |  |
| 111 | `_read_text` | def | 7 | 1/6 | The file's text, or empty when it cannot be read (the load below then fails by itself). | 1/0/0 |  |
| 120 | `_uses_relative_import` | def | 13 | 1/9 | True when any source holds ``from . | 1/0/0 |  |
| 135 | `_build_mutant` | def | 62 | 1/32 | Compile in the namespace pytest actually imported for this source. | 1/0/0 |  |
| 199 | `robust_hook_standing` | def | 13 | 2/2 | Whether an import hook can still install the mutant before the target imports (#18, pure — pinned). | 1/0/2 |  |
| 214 | `_MutantLoader` | class | 29 | 5/22 | Execute the target module's source with the target function's definition replaced (#18). | 1/0/0 |  |
| 217 | `_MutantLoader.__init__` | method | 3 | 1/3 |  |  |  |
| 221 | `_MutantLoader.__getattr__` | method | 2 | 1/2 |  |  |  |
| 224 | `_MutantLoader.create_module` | method | 2 | 1/2 |  | 1/0/0 | framework-hook |
| 227 | `_MutantLoader.exec_module` | method | 16 | 1/14 |  | 2/2/29 | framework-hook |
| 245 | `_MutantImportHook` | class | 79 | 5/41 | A ``sys.meta_path`` finder that gives the target module the mutant at IMPORT time (#18). | 4/0/0 |  |
| 256 | `_MutantImportHook.__init__` | method | 7 | 1/7 |  |  |  |
| 264 | `_MutantImportHook.entry` | method | 5 | 1/4 |  | 42/93/23 |  |
| 270 | `_MutantImportHook.find_spec` | method | 17 | 1/12 |  | 3/4/0 | framework-hook |
| 288 | `_MutantImportHook.replace_definition` | method | 36 | 1/17 | ``tree`` with the target function's definition replaced by the mutant's (raises if absent). | 1/0/0 |  |
| 333 | `_FreshArgumentsPlugin` | class | 16 | 4/7 | Give every evaluation fresh test arguments: | 2/0/0 |  |
| 342 | `_FreshArgumentsPlugin.pytest_collection_finish` | method | 3 | 1/3 |  | 1/0/0 | framework-hook |
| 347 | `_FreshArgumentsPlugin.pytest_runtest_setup` | method | 2 | 1/2 |  | 0/0/0 | framework-hook |
| 351 | `memory_cut_standing` | def | 20 | 4/4 | Whether the address-space cap stopped one node, and how we know (#45, pure — pinned). | 1/0/2 |  |
| 373 | `_MemoryErrorWatch` | class | 39 | 5/29 | Record whether a `MemoryError` was RAISED anywhere while armed, caught or not (#45). | 3/0/0 |  |
| 381 | `_MemoryErrorWatch.__init__` | method | 4 | 1/4 |  |  |  |
| 386 | `_MemoryErrorWatch.__enter__` | method | 14 | 1/14 |  |  |  |
| 401 | `_MemoryErrorWatch._raised` | method | 3 | 1/3 |  | 1/0/0 |  |
| 405 | `_MemoryErrorWatch.__exit__` | method | 7 | 1/7 |  |  |  |
| 414 | `_node_failure_reason` | def | 20 | 1/10 | The kill-vocabulary word for one node's call outcome, or None (pass / not a failure). | 2/0/0 |  |
| 436 | `_ControlPlugin` | class | 20 | 4/10 | Run nodes against the ORIGINAL and record how each fails (#55, the original control). | 3/0/0 |  |
| 445 | `_ControlPlugin.__init__` | method | 2 | 1/2 |  |  |  |
| 449 | `_ControlPlugin.pytest_runtest_call` | method | 7 | 1/6 |  | 0/0/0 | framework-hook |
| 458 | `_AuthoredControlPlugin` | class | 5 | 2/3 | The original control on the AUTHORED objects: | 1/0/0 |  |
| 461 | `_AuthoredControlPlugin.pytest_runtest_setup` | method | 2 | 1/2 |  | 0/0/0 | framework-hook |
| 469 | `_MutantPlugin` | class | 263 | 11/116 | Install the mutant into each test's namespace for the duration of its call, and CLASSIFY why each node failed (#19). | 1/0/0 |  |
| 480 | `_MutantPlugin.__init__` | method | 70 | 1/27 |  |  |  |
| 551 | `_MutantPlugin.pytest_runtest_logstart` | method | 3 | 1/2 | A test boundary (#49): | 0/0/0 | framework-hook |
| 555 | `_MutantPlugin.pytest_collection_modifyitems` | method | 4 | 1/3 | A continuation round runs only what an earlier round did not (#55). | 0/0/0 | framework-hook |
| 560 | `_MutantPlugin.pytest_runtest_logreport` | method | 5 | 1/5 |  | 0/0/0 | framework-hook |
| 566 | `_MutantPlugin.pytest_collection_finish` | method | 23 | 1/9 | Compile after pytest establishes the actual package/import regime. | 1/0/0 | framework-hook |
| 590 | `_MutantPlugin._step_arm_for` | method | 8 | 1/6 | The codes and cap one node's mutant observation runs under (W#27). | 1/0/0 |  |
| 600 | `_MutantPlugin.pytest_runtest_call` | method | 77 | 1/40 |  | 0/0/0 | framework-hook |
| 678 | `_MutantPlugin._record` | method | 35 | 1/12 | Name why THIS node failed and remember it, or do nothing if it passed. | 9/0/0 |  |
| 714 | `_MutantPlugin.settle` | method | 18 | 1/10 | Rebuild ``reasons`` and ``first_failing_node`` from the failing nodes not in ``voided``. | 2/0/0 |  |
| 734 | `_CheapFailureRepr` | class | 16 | 2/4 | Give every item this worker collects the measurement session's cheap failure repr (W#34). | 2/0/0 |  |
| 747 | `_CheapFailureRepr.pytest_collection_modifyitems` | method | 3 | 1/3 |  | 0/0/0 | framework-hook |
| 752 | `_resolve_target` | def | 4 | 1/2 |  | 3/0/0 |  |
| 758 | `_evaluate_full` | def | 149 | 1/39 | Run the node IDs against ONE mutant; | 2/0/1 |  |
| 909 | `_unbuilt_payload` | def | 18 | 1/2 | The verdict payload of a mutant that was not built: | 1/0/0 |  |
| 929 | `_pytest_round` | def | 24 | 1/3 | One ``pytest.main`` over ``node_ids`` with ``plugin``; | 4/0/0 |  |
| 955 | `_control_in_fresh_process` | def | 20 | 1/7 | How each node fails against the ORIGINAL, measured in a process the import hook never touched (#18). | 1/0/0 |  |
| 977 | `_voided_by_control` | def | 57 | 1/31 | The failing nodes whose failure the ORIGINAL reproduces in this process state, and the ones that reproduce it only be... | 1/0/0 |  |
| 1036 | `_apply_mem_limit` | def | 13 | 1/5 | Apply the worker's address-space cap (W#21), returning whether the OS accepted it. | 1/0/0 |  |
| 1051 | `_trace_baseline_run` | def | 67 | 1/24 | Run node IDs against the UNMUTATED target under a line tracer, in THIS fresh process (#19). | 1/0/0 |  |
| 1125 | `_setup` | def | 9 | 1/7 |  | 4/0/0 |  |
| 1136 | `_serve` | def | 36 | 1/19 | Persistent protocol: | 1/0/0 |  |
| 1174 | `main` | def | 50 | 1/30 |  | 11/3/13 |  |

### `Wesker/action.py` (1278 lines; statements 460, covered 66%)

_The GitHub Action entry point — specification completeness as a CI check._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 68 | `_git` | def | 18 | 4/6 | Run git, returning stdout, or None if git is unavailable/failed. | 4/0/0 |  |
| 88 | `changed_files` | def | 30 | 1/11 | Python files that differ from ``base_ref``, relative to the repo root. | 1/0/0 |  |
| 123 | `gate_execution_mode` | def | 11 | 5/5 | Refuse anything but a pytest-judged run. | 3/0/4 |  |
| 136 | `gate_suite_health` | def | 34 | 13/13 | Refuse to measure a codebase whose own suite does not pass. | 2/0/10 |  |
| 172 | `gate_truncation` | def | 25 | 7/7 | Refuse to call a CUT measurement a completeness measurement — cut by the budget, by a worker that could not be stoppe... | 1/0/8 |  |
| 199 | `gate_unresolved` | def | 22 | 4/7 | Refuse to call a run with no-verdict mutants a completeness measurement (#27). | 1/0/5 |  |
| 223 | `_completeness_refusal` | def | 9 | 5/8 | The refusal a cut or unresolved run earns, or None — under ``allow_sample``, warnings instead. | 2/0/4 |  |
| 237 | `_summary_markdown` | def | 128 | 23/23 | The step summary — where the argument lives. | 1/0/4 |  |
| 371 | `_obligation_rows` | def | 20 | 10/11 | The table rows for ``records``, capped at 25 and saying so. | 2/0/0 |  |
| 393 | `_write_github_file` | def | 6 | 6/6 |  | 3/0/0 |  |
| 401 | `_write_outputs` | def | 23 | 4/4 | GITHUB_OUTPUT for downstream steps (badges, gates, custom reporting). | 1/0/2 |  |
| 426 | `_annotate` | def | 42 | 20/21 | Workflow-command annotations: | 1/0/2 |  |
| 480 | `_is_nested` | def | 5 | 2/2 | Whether an Action in THIS process already owns the streams (reads the marker; | 2/0/0 |  |
| 487 | `_stream_reentry` | def | 47 | 13/13 | Snapshot the REAL stdout/stderr fds; | 1/0/2 |  |
| 536 | `progress_gap_notice` | def | 15 | 4/4 | The line that says this run's log is missing progress lines, or "" when it is not (W#52, pure — pinned). | 1/0/4 |  |
| 553 | `_open_progress` | def | 18 | 5/5 | A line-buffered text stream on a PRIVATE duplicate of the real stdout, made before profiling (W#52). | 1/0/0 |  |
| 573 | `_profile_live` | def | 51 | 21/22 | Run the live profile between the stream re-entry and the stack dump; | 1/0/3 |  |
| 626 | `worker_lost_types` | def | 14 | 8/8 | `interrupt.WorkerLost` from every loaded copy of Wesker (W#29). | 3/0/0 |  |
| 642 | `worker_lost_reason` | def | 8 | 2/2 | The refusal a lost worker earns (W#29): | 3/0/0 |  |
| 652 | `no_live_session_reason` | def | 34 | 11/11 | The refusal text when no live pytest session produced a report, by cause (W#29, pure — pinned). | 1/0/4 |  |
| 688 | `_session_detail` | def | 12 | 5/6 | The detail a missing session came with: | 1/0/0 |  |
| 702 | `escaped_exception_reason` | def | 15 | 4/4 | The refusal an exception that escaped the measurement earns (W#29, pure — pinned). | 1/0/3 |  |
| 719 | `_innermost_frame` | def | 9 | 1/8 | ``file:line in function`` of the deepest frame ``exc`` unwound through, or "" when it has none. | 1/0/0 |  |
| 730 | `_fail` | def | 4 | 4/4 |  | 15/0/0 |  |
| 736 | `stack_dump_setting` | def | 23 | 10/10 | Whether the run arms a periodic all-thread stack dump, and how often (pure — pinned). | 1/0/4 |  |
| 761 | `stack_dump_owner` | def | 15 | 2/2 | Whether THIS process already owns an armed stack dump (W#52, pure — pinned). | 2/0/2 |  |
| 805 | `_arm_stack_dump` | def | 95 | 7/41 | Arm a periodic all-thread stack dump on a PRIVATE copy of stderr; | 1/0/1 |  |
| 902 | `_stack_dump_from_env` | def | 26 | 5/12 | Arm the dump ``WESKER_STACK_DUMP_S`` asks for and return its cancel (a no-op when off). | 1/0/0 |  |
| 930 | `main` | def | 187 | 50/77 |  | 11/3/13 |  |
| 1119 | `_conclude` | def | 21 | 9/9 | Outputs, step summary, banner and the threshold gate: | 2/0/2 |  |
| 1150 | `_resolve_targets` | def | 5 | 3/3 | The files a run measures: | 2/0/0 |  |
| 1157 | `_write_shard_record` | def | 26 | 7/7 | Write ``.wesker/shard_report.json``: | 2/0/0 |  |
| 1185 | `_plan_main` | def | 19 | 1/15 | ``--plan-shards N``: | 1/0/0 |  |
| 1206 | `_merge_main` | def | 58 | 1/39 | ``--merge``: | 1/0/0 |  |
| 1266 | `_version` | def | 9 | 1/6 |  | 1/0/0 |  |

### `Wesker/ci.py` (2819 lines; statements 847, covered 84%)

_Wesker CI runner — the next era of mutation testing._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 57 | `_pct_color` | def | 8 | 7/8 |  | 1/0/6 |  |
| 70 | `_name_matches_convention` | def | 35 | 3/3 |  | 1/0/2 |  |
| 107 | `_discover_by_convention` | def | 66 | 30/35 | Find test files by naming convention (fast, high precision). | 1/0/3 |  |
| 178 | `_build_static_impact_map` | def | 20 | 14/14 | Build a map of function_name -> [test_file] by scanning test ASTs. | 2/0/3 |  |
| 200 | `_impact_lookup_keys` | def | 18 | 4/4 | The identifier keys a test may reference ``func_name`` under, for the static impact map. | 2/0/2 |  |
| 230 | `_is_test_filename` | def | 9 | 2/2 | Whether ``basename`` is a pytest test module under ``patterns`` (pure — pinned). | 1/0/3 |  |
| 241 | `_discover_all_test_files` | def | 78 | 29/33 | Every candidate test file pytest WOULD collect, and no others — the impact map narrows this pool by reachability, so ... | 2/0/9 |  |
| 321 | `relevant_test_files` | def | 46 | 11/11 | Layers 1+2 of :func:`discover_tests` — convention and static impact, WITHOUT the full-tree fallback. | 1/2/10 |  |
| 369 | `route_test_item` | def | 71 | 16/16 | Route ONE collected item against a target — skip only the provably-impossible (#15, pure — pinned). | 2/0/16 |  |
| 442 | `route_admits` | def | 14 | 6/6 | Whether a routed item stays in the candidate pool (#15, pure — pinned). | 1/0/13 |  |
| 458 | `callable_fixture_origins` | def | 10 | 3/3 | The files where a live item's fixtures are DEFINED, or () (#15). | 5/2/0 |  |
| 470 | `_fixture_files_reaching_target` | def | 18 | 11/11 | Fixture-definition files whose source statically references the target (#15, fixture edge). | 2/0/0 |  |
| 490 | `_route_live_callables` | def | 29 | 13/13 | Filter the live suite by routing each item (#15) — keep all but the provably-impossible. | 1/0/0 |  |
| 521 | `_files_referencing_target` | def | 24 | 11/14 | Realpaths of the ``files`` whose AST statically references ``target_name`` (the target's simple name). | 1/0/0 |  |
| 547 | `_item_body_names` | def | 30 | 13/17 | The simple names the item's OWN function body statically references (#15, per-item). | 1/0/0 |  |
| 579 | `_unknown_stratum_rank` | def | 14 | 2/2 | Order the widen (unknown) stratum most-likely-reacher first (#15 C/B), so an item-incremental widen discharges its ob... | 1/0/7 |  |
| 595 | `partition_live_callables` | def | 71 | 27/27 | Partition into candidate / TAGGED-unknown / proof-grade impossible for ONE function (#15). | 0/2/4 | Detective-only |
| 671 | `_parametrize_cases` | def | 67 | 4/31 | Expand a ``@pytest.mark.parametrize``-decorated test into one bound, runnable callable per case — the legacy loader's... | 1/0/0 |  |
| 740 | `load_test_callables` | def | 76 | 27/43 | Load all test_* callables from test files, including class methods. | 1/2/0 |  |
| 891 | `callable_origin` | def | 19 | 8/8 | Absolute path of the test FILE a discovered callable came from, or None. | 8/11/14 |  |
| 912 | `callable_source` | def | 12 | 2/2 | The USER's underlying test function for a discovered callable — itself when it is already the plain function. | 3/2/5 |  |
| 926 | `callable_item_status` | def | 25 | 9/9 | pytest's terminal category for the LAST run of a live-item callable, or ``unobserved``. | 4/2/4 |  |
| 953 | `callable_base_name` | def | 11 | 3/3 | The test's FUNCTION name with any parametrize row id stripped — ``test_x[case0]`` → ``test_x``. | 0/0/8 | tests-only |
| 966 | `callable_case_id` | def | 19 | 8/8 | The parametrize row id, or ``""`` for a non-parametrized test — ``test_x[case0]`` → ``case0``. | 1/0/8 |  |
| 987 | `callable_node_id` | def | 11 | 2/2 | The most discriminating identity string a discovered callable carries: | 6/2/2 |  |
| 1000 | `resolve_test_id` | def | 45 | 10/10 | The pure DECISION behind :func:`callable_test_id`: | 1/0/2 |  |
| 1047 | `callable_test_id` | def | 34 | 3/3 | The SUITE-WIDE identity of a discovered test: | 76/6/49 |  |
| 1083 | `discover_test_callables` | def | 124 | 22/29 | Discover runnable test callables — a dial over two backends. | 2/12/24 |  |
| 1212 | `resolve_original_func` | def | 31 | 16/17 | The LIVE function object for ``(source file, qualname)``, or None. | 2/0/9 |  |
| 1245 | `walk_functions` | def | 17 | 12/12 | Walk AST yielding (qualname, node) for each function. | 2/25/10 |  |
| 1267 | `_load_cached_state` | def | 20 | 8/8 | Load cached mutation report from a previous Wesker run. | 1/0/4 |  |
| 1292 | `profile_file` | def | 83 | 22/26 | Profile all functions in a file with multi-pass convergence. | 1/0/5 |  |
| 1380 | `profile_function` | def | 88 | 1/32 | Profile a single function by name — the interactive/library entry point. | 0/0/0 | ORPHAN(no refs in prod/Detective/tests) |
| 1476 | `refresh_live_suite` | def | 109 | 24/26 | Re-collect ONE test file into the live suite after writing it. | 0/6/3 | Detective-only |
| 1587 | `run_with_live_suite` | def | 218 | 31/34 | Run ``fn()`` inside a LIVE pytest session — the public seam for any consumer. | 1/2/31 |  |
| 1807 | `profile_codebase_live` | def | 54 | 1/8 | :func:`profile_codebase`, executed inside a LIVE pytest session. | 7/0/3 |  |
| 1863 | `suite_health` | def | 35 | 1/6 | What the session baseline learned about the suite, for the report. | 3/0/1 |  |
| 1900 | `is_truncated_measurement` | def | 12 | 2/2 | Whether one function's profile is a TRUNCATED/INVALID measurement the completeness gate must drop rather than count (... | 1/0/3 |  |
| 1914 | `truncation_cause` | def | 24 | 5/6 | WHY one function's profile was cut, named for the remedy it needs (pure). | 1/0/4 |  |
| 1971 | `unresolved_causes` | def | 42 | 5/5 | Every no-verdict cause a function evaluated in FULL still holds, in table order (#27, W#51; | 1/0/11 |  |
| 2015 | `harness_dispositions` | def | 14 | 3/3 | Every harness disposition a function holds, in table order (W#54, pure — pinned). | 1/0/4 |  |
| 2031 | `harness_standing` | def | 13 | 4/4 | What a report says about the mutants the harness kept out of its kill rate (W#54, pure — pinned). | 1/0/6 |  |
| 2046 | `memory_rollup_standing` | def | 26 | 12/12 | What the run can say about memory, as one named code (W#45, pure — pinned). | 3/0/5 |  |
| 2074 | `describe_memory` | def | 44 | 20/20 | The memory line that stands beside the kill rate (W#45, pure). | 4/0/5 |  |
| 2157 | `describe_harness` | def | 42 | 24/25 | The harness line that stands beside a kill rate, or "" never: | 8/0/6 |  |
| 2233 | `_blocked_at` | def | 4 | 3/3 | ``" — blocked at <site>"`` when the entry says where its worker is parked, else "" (W#29, pure). | 2/0/0 |  |
| 2239 | `_describe_containment_lost` | def | 23 | 8/11 | The lines naming what could not be stopped for one cut function (pure). | 1/0/2 |  |
| 2264 | `describe_truncation` | def | 31 | 18/19 | The cut functions, grouped by cause, each group under the remedy it needs (pure). | 3/0/13 |  |
| 2297 | `unreached_entries` | def | 19 | 5/6 | The survivors of one function that NO test ran against, as a rollup entry (pure). | 1/0/4 |  |
| 2318 | `describe_unreached` | def | 21 | 10/10 | The note for survivors that no test ran against, or "" when there are none (pure). | 1/0/4 |  |
| 2341 | `completeness_warnings` | def | 33 | 16/16 | The warnings a codebase rollup's ratio must carry beside it, or "" when it needs none (W#51, pure). | 4/0/7 |  |
| 2433 | `describe_unresolved` | def | 30 | 18/19 | The functions holding mutants with no verdict, grouped by cause under its remedy (pure). | 3/0/9 |  |
| 2465 | `_harness_entries` | def | 23 | 9/9 | One entry per harness disposition one function's result holds (W#54). | 1/0/0 |  |
| 2490 | `_harness_totals` | def | 10 | 9/9 | Mutants per harness disposition across the run, in table order (W#54). | 3/0/0 |  |
| 2502 | `profile_codebase` | def | 318 | 84/93 | Profile all functions across multiple files with multi-pass convergence. | 5/0/9 |  |

### `Wesker/cli.py` (286 lines; omitted from coverage by pyproject)

_Wesker CLI — mutation testing from the command line._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 21 | `_discover_python_files` | def | 12 | n/m | Expand directories into .py files, pass files through. | 1/0/1 |  |
| 35 | `_parse_mcdc_targets` | def | 8 | n/m | Parse file.py::function specs into (file, function) tuples. | 1/0/0 |  |
| 45 | `main` | def | 238 | n/m |  | 11/3/13 |  |

### `Wesker/engine.py` (12113 lines; statements 3984, covered 87%)

_AST mutation engine — in-process mutant generation and evaluation._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 153 | `MutationCategory` | class | 30 | 12/12 | Semantic mutation category (§6.4 dispatch table). | 85/2/279 |  |
| 186 | `Mutant` | class | 31 | 11/11 | A single AST-level mutation. | 44/0/8 |  |
| 220 | `MutantResult` | class | 79 | 21/21 | Result of evaluating a single mutant against tests. | 38/0/13 |  |
| 328 | `mutant_disposition` | def | 68 | 18/18 | What a mutant's outcome is EVIDENCE OF (issue #18). | 6/0/31 |  |
| 398 | `survivor_reach` | def | 21 | 4/4 | Whether any test RAN against a surviving mutant (W#29/item 4, pure — pinned). | 1/0/4 |  |
| 421 | `baseline_reach` | def | 31 | 11/11 | Whether the tests that RAN against a mutant reached its function on the unmutated baseline. | 1/0/7 |  |
| 454 | `not_entered_cause` | def | 41 | 12/12 | WHY an installed mutant was never entered, named where it can be decided (#18, pure — pinned). | 1/0/14 |  |
| 497 | `merge_unscored` | def | 23 | 7/7 | Fold per-category unscored breakdowns into one ``(total, by_reason)`` pair (#18). | 2/0/2 |  |
| 523 | `CategoryResult` | class | 48 | 21/21 | Aggregated results for one mutation category. | 13/5/9 |  |
| 550 | `CategoryResult.survival_rate` | method | 2 | 2/2 |  | 10/0/0 |  |
| 554 | `CategoryResult.value_killed` | method | 11 | 2/2 | Mutants whose VALUE behavior is pinned. | 2/22/7 |  |
| 567 | `CategoryResult.value_survived` | method | 4 | 2/2 | Value-unspecified DOF: | 1/6/2 |  |
| 574 | `SamplingResult` | class | 59 | 17/17 | Result of inline mutation sampling for a function. | 4/0/2 |  |
| 592 | `SamplingResult.to_dict` | method | 41 | 3/3 |  | 2/0/30 |  |
| 636 | `ProfilingResult` | class | 445 | 112/117 | Result of exhaustive mutation profiling for a function. | 6/17/11 |  |
| 795 | `ProfilingResult.execution_standing` | method | 10 | 2/2 | The gateability tier this result earns from its execution mode (#19). | 2/0/6 |  |
| 807 | `ProfilingResult.empirical_redundancy_groups` | method | 10 | 2/2 | Killed mutants the CURRENT suite cannot tell apart, grouped (W#25). | 3/0/2 |  |
| 819 | `ProfilingResult.distinct_obligations` | method | 9 | 2/2 | How many ACTUALLY-DISTINCT behavioural obligations this run witnesses (W#25). | 3/0/6 |  |
| 830 | `ProfilingResult.not_entered_causes` | method | 14 | 7/7 | How many `not_entered` mutants each named cause accounts for (#18). | 4/5/3 |  |
| 846 | `ProfilingResult.value_killed` | method | 7 | 2/2 | Mutants whose return value is pinned: | 2/22/7 |  |
| 855 | `ProfilingResult.value_survived` | method | 3 | 1/2 | Value-unspecified DOF: | 1/6/2 |  |
| 860 | `ProfilingResult.value_survivor_records` | method | 43 | 3/3 | Survivor-shaped record for every value-unspecified mutant — the true survivors plus each crash kill (reshaped from ``... | 4/11/2 |  |
| 905 | `ProfilingResult.observed_union` | method | 8 | 2/2 | Every line ANY test executed — conservative routing/diagnostic reach (#17). | 0/0/2 | tests-only |
| 915 | `ProfilingResult.admissible_union` | method | 8 | 2/2 | Every line an ADMISSIBLE observation executed — the lines proof may rest on (#17). | 0/0/2 | tests-only |
| 925 | `ProfilingResult.admissible_arc_union` | method | 9 | 2/2 | Every branch edge an ADMISSIBLE observation executed — arc obligations proof may rest on (#17). | 0/0/1 | tests-only |
| 935 | `ProfilingResult.to_dict` | method | 146 | 35/39 |  | 2/0/30 |  |
| 1083 | `_containment_lost` | def | 34 | 13/15 | What could not be stopped during one profile, named: | 2/0/4 |  |
| 1119 | `_unscored_record` | def | 32 | 10/12 | One mutant kept out of the denominator, named (#28): | 1/0/0 |  |
| 1153 | `_not_entered_detail` | def | 36 | 8/8 | The cause of one `not_entered` mutant, and the facts it was decided from (#18). | 2/0/2 |  |
| 1191 | `_named_unscored_record` | def | 25 | 7/7 | The unscored record of one mutant, with its not-entered cause where it has one (#18). | 3/0/4 |  |
| 1221 | `_BaseMutator` | class | 90 | 39/48 | Base class for all category mutators — tracks ``applied`` state. | 13/0/0 |  |
| 1234 | `_BaseMutator.__init__` | method | 10 | 6/6 |  |  |  |
| 1245 | `_BaseMutator._mark_applied` | method | 5 | 2/2 | Record that the mutation fired at ``node`` — sets the applied flag and the source line changed. | 23/0/0 |  |
| 1251 | `_BaseMutator._note` | method | 4 | 3/3 | Record the behavioral dimension of the current candidate site. | 23/2/0 |  |
| 1262 | `_BaseMutator.visit_arg` | method | 3 | 2/2 |  | 0/0/0 | framework-hook |
| 1266 | `_BaseMutator._visit_node_list` | method | 14 | 9/12 |  | 6/0/0 |  |
| 1281 | `_BaseMutator._visit_func_def` | method | 7 | 5/5 |  | 3/0/0 |  |
| 1289 | `_BaseMutator.visit_FunctionDef` | method | 2 | 2/2 |  | 1/0/0 | framework-hook |
| 1292 | `_BaseMutator.visit_AsyncFunctionDef` | method | 2 | 2/2 |  | 1/0/0 | framework-hook |
| 1295 | `_BaseMutator.visit_ClassDef` | method | 6 | 1/6 |  | 0/0/0 | framework-hook |
| 1302 | `_BaseMutator.visit_AnnAssign` | method | 6 | 5/5 |  | 0/0/0 | framework-hook |
| 1309 | `_BaseMutator.visit_TypeAlias` | method | 2 | 1/2 |  | 0/0/0 | framework-hook |
| 1313 | `_ValueMutator` | class | 96 | 40/41 | Replace constants with boundary values. | 5/0/9 |  |
| 1331 | `_ValueMutator.__init__` | method | 7 | 3/3 |  |  |  |
| 1339 | `_ValueMutator.visit_Constant` | method | 23 | 16/16 |  | 0/0/0 | framework-hook |
| 1364 | `_ValueMutator._alternatives` | method | 45 | 18/19 | Ordered (replacement value, dimension label) for one constant. | 6/0/9 |  |
| 1411 | `_BoundaryMutator` | class | 112 | 41/44 | Relational-operator mutation (ROR), complete for a comparison. | 8/0/0 |  |
| 1469 | `_BoundaryMutator._alternatives` | method | 25 | 16/16 | Ordered (replacement, dimension label) for one comparison operator. | 6/0/9 |  |
| 1495 | `_BoundaryMutator.visit_Compare` | method | 28 | 20/23 |  | 0/0/0 | framework-hook |
| 1525 | `_stmt_call_ids` | def | 12 | 2/2 | ids of Call nodes in expression-STATEMENT position (``log.info(x)``, ``items.append(y)``). | 2/0/2 |  |
| 1539 | `_swap_arg_keys` | def | 10 | 4/4 | Each positional argument of ``node`` as ``ast.dump`` spells it (W#53): | 2/0/0 |  |
| 1551 | `_SwapMutator` | class | 179 | 68/69 | Call-shape mutations: | 8/0/5 |  |
| 1571 | `_SwapMutator.__init__` | method | 4 | 4/4 |  |  |  |
| 1576 | `_SwapMutator.visit` | method | 8 | 5/5 |  | 21/24/1 |  |
| 1599 | `_SwapMutator._dual_eligible` | method | 35 | 14/15 | Only a callee that RESOLVES to the curated table gets a dual dimension. | 1/0/0 |  |
| 1636 | `_SwapMutator._alternatives` | method | 40 | 15/15 | Ordered (spec, dimension label) for one call site — a spec is the ``(i, j)`` pair of positional indices to transpose,... | 6/0/9 |  |
| 1678 | `_SwapMutator._withheld` | method | 10 | 2/2 | Argument-order questions the budget did not ask at this call site (policy 7). | 2/0/1 |  |
| 1689 | `_SwapMutator.visit_Call` | method | 41 | 23/23 |  | 0/0/0 | framework-hook |
| 1732 | `_is_none_constant` | def | 3 | 2/2 | Whether an expression is the literal ``None`` — the value STATE's return_none writes. | 1/0/0 |  |
| 1737 | `_StateMutator` | class | 110 | 67/67 | Remove self.x writes (plain, annotated, and augmented spellings — all three are the same behavioral question per attr... | 3/0/0 |  |
| 1748 | `_StateMutator.__init__` | method | 3 | 3/3 |  |  |  |
| 1752 | `_StateMutator.visit_Assign` | method | 27 | 15/15 |  | 0/0/0 | framework-hook |
| 1780 | `_StateMutator.visit_AnnAssign` | method | 18 | 10/10 |  | 0/0/0 | framework-hook |
| 1799 | `_StateMutator.visit_AugAssign` | method | 15 | 10/10 |  | 0/0/0 | framework-hook |
| 1815 | `_StateMutator.visit_Return` | method | 12 | 10/10 |  | 0/0/0 | framework-hook |
| 1828 | `_StateMutator.visit_Break` | method | 9 | 9/9 |  | 0/0/0 | framework-hook |
| 1838 | `_StateMutator.visit_Continue` | method | 9 | 9/9 |  | 0/0/0 | framework-hook |
| 1849 | `_TypeMutator` | class | 13 | 11/11 | Replace isinstance(x, T) with True. | 2/0/0 |  |
| 1852 | `_TypeMutator.visit_Call` | method | 10 | 10/10 |  | 0/0/0 | framework-hook |
| 1864 | `_exc_type_name` | def | 13 | 6/12 | Readable name for a raised/caught exception expression. | 4/0/0 |  |
| 1879 | `_swapped_exc` | def | 8 | 2/2 | A DIFFERENT builtin exception to raise instead of ``name``. | 1/0/0 |  |
| 1889 | `_ExceptionMutator` | class | 70 | 36/38 | Exception-behavior mutation — the operator class Wesker had none of. | 3/0/0 |  |
| 1917 | `_ExceptionMutator.__init__` | method | 3 | 3/3 |  |  |  |
| 1921 | `_ExceptionMutator.visit_Raise` | method | 17 | 13/14 |  | 0/0/0 | framework-hook |
| 1939 | `_ExceptionMutator.visit_ExceptHandler` | method | 20 | 19/20 |  | 0/0/0 | framework-hook |
| 2062 | `_output_template` | def | 3 | 2/2 | The parsed template expression (cached; | 1/0/0 |  |
| 2067 | `_instantiate_output_template` | def | 15 | 9/9 | The template with its ``__mu_value__`` load replaced by a copy of the return value. | 1/0/0 |  |
| 2084 | `_templated_return` | def | 10 | 4/4 | One of Def. | 1/0/0 |  |
| 2096 | `_OutputMutator` | class | 123 | 50/51 | Output-space (codomain) perturbation — μ⁻ Form A (return-site rewrite). | 2/0/2 |  |
| 2123 | `_OutputMutator.__init__` | method | 5 | 5/5 |  |  |  |
| 2129 | `_OutputMutator.visit_FunctionDef` | method | 13 | 6/6 |  | 1/0/0 | framework-hook |
| 2146 | `_OutputMutator._perturbed` | method | 59 | 24/25 | The replacement return-value node for this sub-mode, or None when the perturbation is a no-op on this value (a guaran... | 1/0/0 |  |
| 2206 | `_OutputMutator.visit_Return` | method | 13 | 13/13 |  | 0/0/0 | framework-hook |
| 2221 | `_handler_is_noop` | def | 3 | 2/2 | True when a handler's body is already a no-op, so swallowing it changes nothing. | 1/0/0 |  |
| 2247 | `_statically_str` | def | 19 | 10/10 | True only when ``node`` PROVABLY evaluates to str in an original that runs: | 7/0/12 |  |
| 2268 | `_type_impossible_swap` | def | 24 | 8/8 | True when every swap of this operator is crash-only BY TYPE, so the mutant would measure reachability, not specificat... | 1/0/2 |  |
| 2294 | `_ArithmeticMutator` | class | 94 | 40/40 | Replace arithmetic operators: | 4/0/0 |  |
| 2327 | `_ArithmeticMutator.visit_BinOp` | method | 16 | 11/11 |  | 0/0/0 | framework-hook |
| 2344 | `_ArithmeticMutator.visit_UnaryOp` | method | 30 | 16/16 | Complete over the arithmetic `ast.unaryop` -- USub, Invert and UAdd. | 0/0/0 | framework-hook |
| 2375 | `_ArithmeticMutator.visit_AugAssign` | method | 13 | 11/11 |  | 0/0/0 | framework-hook |
| 2390 | `_LogicalMutator` | class | 34 | 22/23 | Replace logical operators: | 4/0/0 |  |
| 2402 | `_LogicalMutator.visit_BoolOp` | method | 11 | 10/11 |  | 0/0/0 | framework-hook |
| 2414 | `_LogicalMutator.visit_UnaryOp` | method | 10 | 10/10 |  | 0/0/0 | framework-hook |
| 2426 | `_deletable_stmt_ids` | def | 127 | 63/63 | The SOURCE POSITION ``(lineno, col_offset)`` of every statement in ``func_node`` whose deletion cannot raise NameError. | 2/0/4 |  |
| 2555 | `_stmt_label` | def | 33 | 12/13 | Dimension label for a deletable statement. | 1/0/4 |  |
| 2590 | `_assign_target_label` | def | 11 | 7/10 | Stable name for an assignment target, used as its dimension key. | 5/0/0 |  |
| 2603 | `_StmtMutator` | class | 56 | 26/26 | Statement deletion (SDL) — replace a statement with ``pass`` and ask whether any test notices the side effect is gone. | 2/0/0 |  |
| 2619 | `_StmtMutator.__init__` | method | 3 | 3/3 |  |  |  |
| 2623 | `_StmtMutator.visit` | method | 8 | 4/4 |  | 21/24/1 |  |
| 2632 | `_StmtMutator._consider` | method | 15 | 10/10 |  | 4/0/0 |  |
| 2648 | `_StmtMutator.visit_Expr` | method | 2 | 2/2 |  | 0/0/0 | framework-hook |
| 2651 | `_StmtMutator.visit_Assign` | method | 2 | 2/2 |  | 0/0/0 | framework-hook |
| 2654 | `_StmtMutator.visit_AugAssign` | method | 2 | 2/2 |  | 0/0/0 | framework-hook |
| 2657 | `_StmtMutator.visit_AnnAssign` | method | 2 | 2/2 |  | 0/0/0 | framework-hook |
| 2676 | `_dataflow_candidates` | def | 136 | 64/64 | ``id(Name-load node) → (sub_mode, original name, candidate names)`` for every reference the DATAFLOW family may subst... | 1/0/8 |  |
| 2814 | `_DataflowMutator` | class | 38 | 26/26 | Substitute one loaded reference for another visible, compatible one. | 3/0/0 |  |
| 2825 | `_DataflowMutator.__init__` | method | 4 | 4/4 |  |  |  |
| 2830 | `_DataflowMutator.visit` | method | 4 | 4/4 |  | 21/24/1 |  |
| 2835 | `_DataflowMutator.visit_Name` | method | 17 | 17/17 |  | 0/0/0 | framework-hook |
| 2854 | `_record_dataflow_dimensions` | def | 9 | 6/6 | Dimension keys for one DATAFLOW sub-mode, in transformer-visit order. | 3/0/10 |  |
| 2865 | `_count_dataflow_targets` | def | 6 | 2/2 | Targets for one DATAFLOW sub-mode — counted by RUNNING the mutator in record mode, the same one-analysis rule as ever... | 1/0/2 |  |
| 2873 | `_generate_dataflow_mutants` | def | 53 | 21/21 | Generate DATAFLOW mutants across the sub-modes (return + loaded refs). | 1/0/0 |  |
| 2931 | `_docstring_positions` | def | 19 | 6/6 | Return (lineno, col_offset) of docstring Constant nodes in a function. | 2/0/0 |  |
| 2952 | `_walk_behavioral` | def | 35 | 26/31 | Walk an AST omitting inert annotation subtrees (Option A, Wesker#30). | 2/0/0 |  |
| 2989 | `_count_targets` | def | 68 | 17/17 | Count how many mutation targets exist for a category in a function. | 3/0/12 |  |
| 3059 | `count_swap_withheld` | def | 17 | 2/2 | Argument-order questions the per-call-site budget did not ask, across a whole function. | 2/0/0 |  |
| 3078 | `_is_self_assign` | def | 9 | 2/2 | True exactly for a ``self.x`` write target. | 3/0/0 |  |
| 3089 | `_content_mutant_id` | def | 14 | 4/4 | A content-addressed, invocation-stable mutant id. | 6/0/0 |  |
| 3105 | `_mutant_module` | def | 15 | 4/4 | Wrap a mutant's function definition in a compilable module. | 2/0/3 |  |
| 3122 | `_generate_state_mutants` | def | 69 | 21/21 | Generate STATE mutants across the sub-modes (assign + return + loop flow). | 1/0/2 |  |
| 3211 | `_is_dead` | def | 2 | 2/2 |  | 4/0/4 |  |
| 3215 | `_scope_bindings` | def | 52 | 29/33 | Provenance of every name the analyzed function's OWN scope binds (issue #5, second round): | 2/0/0 |  |
| 3269 | `_callee_name` | def | 8 | 7/7 | Best-effort callable name for SWAP dimension keys. | 3/1/4 |  |
| 3279 | `_isinstance_type_name` | def | 12 | 10/11 | Type-argument name of an ``isinstance(x, T)`` call for TYPE dimension keys. | 1/0/4 |  |
| 3309 | `_record_dimensions` | def | 21 | 8/8 | Behavioral dimension of each target index, in transformer-visit order. | 3/0/22 |  |
| 3332 | `_record_state_dimensions` | def | 9 | 6/6 | Dimension keys for one STATE sub-mode, in transformer-visit order. | 3/0/8 |  |
| 3350 | `_count_state_targets` | def | 7 | 2/2 | Targets for one STATE sub-mode. | 3/0/2 |  |
| 3359 | `_record_exception_dimensions` | def | 9 | 6/6 | Dimension keys for one EXCEPTION sub-mode, in transformer-visit order. | 3/0/0 |  |
| 3370 | `_count_exception_targets` | def | 7 | 2/2 | Targets for one EXCEPTION sub-mode. | 2/0/0 |  |
| 3548 | `output_mode_applies` | def | 17 | 2/2 | Whether a type-conditional μ⁻ OUTPUT perturbation is APPLICABLE to an observed return set (Def. | 1/0/6 |  |
| 3567 | `_output_sub_modes` | def | 18 | 5/5 | The OUTPUT sub-mode list — the SINGLE SOURCE for both counting and generation, so count == generation by construction... | 2/0/8 |  |
| 3631 | `_has_own_yield` | def | 13 | 10/10 | True when the function's OWN body yields — its codomain is the yielded sequence. | 2/0/0 |  |
| 3646 | `_has_own_raise` | def | 14 | 10/10 | True when the function's OWN body contains a ``raise``, re-raises included. | 2/0/6 |  |
| 3662 | `form_b_output_modes` | def | 18 | 6/6 | Which μ⁻ Form B perturbations a target's codomain admits (#44, pure — pinned). | 2/0/5 |  |
| 3682 | `_form_b_node` | def | 16 | 9/9 | A copy of the target's own definition carrying the Form B decorator INNERMOST. | 2/0/3 |  |
| 3700 | `_wrapper_callee` | def | 5 | 2/2 | The function a runtime wrapper must call. | 1/0/0 |  |
| 3707 | `_make_generator_wrapper` | def | 11 | 4/4 | A factory ``original -> wrapped`` for one yield mode: | 1/0/2 |  |
| 3720 | `_generate_output_wrappers` | def | 40 | 15/15 | μ⁻ Form B mutants: | 1/0/3 |  |
| 3762 | `_count_output_wrapper_targets` | def | 8 | 2/2 | Form B OUTPUT targets: | 1/0/0 |  |
| 3772 | `isolated_mutant_node` | def | 16 | 7/7 | The node an isolated worker compiles for ``mutant``: | 1/0/3 |  |
| 3790 | `_record_output_dimensions` | def | 9 | 6/6 | Dimension keys for one OUTPUT (μ⁻) sub-mode, in transformer-visit order. | 2/0/0 |  |
| 3801 | `_count_output_targets` | def | 7 | 2/2 | Targets for one OUTPUT sub-mode. | 2/0/0 |  |
| 3810 | `_generate_output_perturbations` | def | 56 | 19/20 | Generate OUTPUT (μ⁻ Form A) perturbations across all sub-modes. | 1/0/0 |  |
| 3868 | `_generate_exception_mutants` | def | 58 | 19/20 | Generate EXCEPTION mutants across all three sub-modes. | 1/0/0 |  |
| 3928 | `_live_dimension_count` | def | 3 | 2/2 | Distinct behavioral dimensions among candidate sites (dead sites excluded). | 9/0/0 |  |
| 3934 | `PendingPersist` | class | 34 | 10/10 | The cells ONE partial baseline build would have written to the persistent trace cache, held back because the caller b... | 8/0/0 |  |
| 3958 | `PendingPersist.merged` | method | 10 | 2/2 |  | 15/15/20 |  |
| 3970 | `SessionBaseline` | class | 186 | 24/24 | The suite-global half of the baseline, computed ONCE per session. | 9/0/2 |  |
| 4019 | `SessionBaseline.__init__` | method | 64 | 16/16 |  |  |  |
| 4084 | `SessionBaseline.replaced` | method | 72 | 6/6 | This baseline with every test named in ``affected`` re-measured from ``partial``. | 3/3/5 |  |
| 4158 | `LazySessionBaseline` | class | 344 | 78/107 | A :class:`SessionBaseline` that is not built until something actually reads it. | 6/0/57 |  |
| 4192 | `LazySessionBaseline.__init__` | method | 41 | 13/15 |  |  |  |
| 4234 | `LazySessionBaseline.get` | method | 20 | 9/9 | The baseline, building it on first call. | 446/441/96 |  |
| 4256 | `LazySessionBaseline.built` | method | 3 | 2/2 | Whether the pass has actually run — for callers that must not force it. | 30/9/17 |  |
| 4261 | `LazySessionBaseline.budgets` | method | 10 | 2/2 | The ``(per_test, session)`` trace budgets this baseline is built with, or None. | 22/12/19 |  |
| 4273 | `LazySessionBaseline.regime_digest` | method | 10 | 2/2 | The pytest execution-regime digest of this session's collection, or ``""`` (#63). | 15/3/20 |  |
| 4285 | `LazySessionBaseline.target_files` | method | 10 | 2/2 | The real paths of the files this baseline's trace covers, or empty when not declared. | 19/3/19 |  |
| 4296 | `LazySessionBaseline.invalidate` | method | 17 | 3/3 | Discard the built baseline so the next read rebuilds it from the CURRENT suite. | 3/0/0 |  |
| 4314 | `LazySessionBaseline.refresh` | method | 36 | 10/10 | Re-measure only the tests ``affected`` names, keeping the rest. | 6/0/15 |  |
| 4351 | `LazySessionBaseline.freshen_proof` | method | 49 | 7/21 | Re-observe the PROOF-facing tests FRESH this session, so their reach leaves `replayed`. | 1/0/0 |  |
| 4401 | `LazySessionBaseline.seed` | method | 14 | 5/5 | Build the baseline over ONLY the routed candidate subset, not the whole suite (#15, target-first). | 5/4/33 |  |
| 4416 | `LazySessionBaseline.expand` | method | 42 | 11/15 | Widen a seeded baseline by measuring ``more`` and splicing them in — lazy widening. | 3/0/15 |  |
| 4459 | `LazySessionBaseline.flush` | method | 23 | 4/13 | Write every cell :meth:`expand` held back, in ONE save. | 11/9/5 |  |
| 4483 | `LazySessionBaseline.fork` | method | 19 | 2/2 | A fresh, UNBUILT holder over the same build closure, budgets, and regime — for a per-function seeded baseline that mu... | 1/2/7 |  |
| 4511 | `baseline_build_seconds` | def | 9 | 3/3 | Seconds the live session's baseline took to build, or 0.0 before it is built or outside a session (W#29). | 4/0/2 |  |
| 4522 | `session_baseline` | def | 8 | 3/3 | The live session's baseline, built on demand, or None outside a live session. | 6/0/3 |  |
| 4541 | `session_identity` | def | 8 | 2/2 | The live collection's ``(standing, conflicts, proof_basis)`` for THIS session, or None outside one. | 2/0/0 |  |
| 4551 | `_freshen_proof_covering` | def | 32 | 11/11 | Re-observe THIS function's covering tests FRESH before the mutation loop, so a reach the trace cache replayed leaves ... | 2/0/0 |  |
| 4585 | `session_budgets` | def | 13 | 3/3 | The ``(per_test, session)`` trace budgets the live session's baseline is built under, or None outside a live session. | 0/2/0 | Detective-only |
| 4600 | `session_regime_digest` | def | 11 | 3/3 | The pytest execution-regime digest the live session's baseline is built under, or ``""`` outside a live session (#63). | 0/2/2 | Detective-only |
| 4613 | `build_session_baseline` | def | 298 | 86/92 | Run the suite-global baseline passes ONCE. | 2/0/24 |  |
| 4913 | `baseline_probe_disposition` | def | 40 | 8/8 | What a baseline probe's outcome MEANS for the measurement (#14, pure — pinned). | 3/0/5 |  |
| 4955 | `baseline_failure_standing` | def | 25 | 5/6 | Whether a test's baseline run is a WRONG EXPECTATION a person should read (#17, pure — pinned). | 2/0/2 |  |
| 4982 | `_baseline_failures` | def | 130 | 26/37 | ``id()`` of every test that FAILS against the UNMUTATED function, under ``evaluate_mutant``'s own call convention, AN... | 2/0/5 |  |
| 5114 | `attribution_standing` | def | 24 | 6/6 | Whether ONE pool test may be credited with a kill (#31, pure — pinned). | 1/0/2 |  |
| 5140 | `mutant_scope_route` | def | 30 | 9/10 | Which tests may run against ONE mutant, and if not the covering ones, WHY (#31, pure — pinned). | 1/0/2 |  |
| 5172 | `_build_test_scope` | def | 258 | 67/70 | Build the mutant -> covering-tests resolver shared by both profiling entry points. | 7/0/2 |  |
| 5432 | `_carry_unscreened` | def | 18 | 6/7 | Stamp each survivor with its mutant's CURRENT typed-unknown remainder, or clear a stale one (#31). | 2/0/0 |  |
| 5452 | `dimension_budget` | def | 44 | 8/8 | The DOF-derived per-category budget: | 1/0/13 |  |
| 5498 | `dof_universe` | def | 12 | 2/2 | Total degrees of freedom of a function — the DOF-coverage denominator. | 1/0/3 |  |
| 5512 | `_greedy_dimension_order` | def | 36 | 25/25 | Greedy submodular order over target indices by their dimension keys. | 1/0/7 |  |
| 5550 | `_select_greedy` | def | 18 | 7/7 | Select ``limit`` target indices for pass ``pass_index`` by greedy coverage. | 5/0/7 |  |
| 5570 | `generate_mutants` | def | 141 | 41/44 | Generate mutants for a function across specified categories. | 5/6/123 |  |
| 5713 | `_stable_target_order` | def | 3 | 1/2 | Return a deterministic pseudo-shuffled order for target indices. | 1/0/0 |  |
| 5718 | `_stable_target_key` | def | 4 | 1/3 | Build a stable hash key for deterministic mutant sampling order. | 1/0/0 |  |
| 5724 | `_make_transformer` | def | 34 | 16/23 | Create the appropriate transformer for a category + target index. | 1/0/0 |  |
| 5761 | `BoundaryInput` | class | 6 | 4/4 | A synthesized boundary test input from a Compare mutation. | 5/0/0 |  |
| 5769 | `extract_boundary_inputs` | def | 36 | 1/16 | Extract boundary test inputs from a BOUNDARY mutant. | 2/0/0 |  |
| 5807 | `_extract_compare_parts` | def | 22 | 1/10 | Extract (parameter_name, constant_value) from a Compare node. | 1/0/0 |  |
| 5834 | `_is_private_copy` | def | 25 | 2/2 | True for a module belonging to the private self-profiling copy of this package. | 3/0/5 |  |
| 5861 | `_safe_code` | def | 19 | 5/5 | ``obj.__code__`` or None, surviving a foreign module's hostile ``__getattr__``. | 4/0/0 |  |
| 5882 | `_precompute_patch_targets` | def | 73 | 39/48 | Discover the current module-qualified patch targets for one evaluation (#40). | 1/0/3 |  |
| 5957 | `_Bindings` | class | 4 | 2/2 | The bindings `_patch_module_qualified` took, as ``[(owner, saved)]``, plus how many it was REFUSED (#50). | 3/0/0 |  |
| 5963 | `_patch_module_qualified` | def | 60 | 15/17 | Patch every module-level binding of the ORIGINAL function to the mutant. | 3/0/5 |  |
| 6025 | `_co_filename_matches` | def | 20 | 10/12 | True when a code object's file is the function-under-test's source. | 3/0/7 |  |
| 6059 | `_own_attr` | def | 13 | 6/6 | ``obj.__dict__[name]``, or None — read without running any ``__getattr__`` (#18). | 4/0/0 |  |
| 6074 | `_unwrapped_original` | def | 14 | 8/8 | The plain function a mutant stands in for: | 3/0/0 |  |
| 6090 | `_holder_shape` | def | 23 | 12/14 | How calling or reading ``value`` reaches ``target`` (#18). | 2/0/0 |  |
| 6115 | `_wraps` | def | 12 | 8/9 | Whether ``value``'s ``__wrapped__`` chain reaches ``target`` (#18), read from the instance dictionaries `functools.wr... | 1/0/0 |  |
| 6129 | `_cell_holds` | def | 6 | 3/5 | Whether one closure cell holds ``target`` (#18); | 1/0/0 |  |
| 6137 | `_callable_shape` | def | 12 | 9/9 | `_holder_shape` for a plain callable (#18): | 1/0/0 |  |
| 6151 | `_holder_children` | def | 61 | 26/29 | The ``(label, item)`` pairs one level inside ``value`` the holder scan reads (#18). | 1/0/0 |  |
| 6214 | `_install_rebinds` | def | 5 | 3/3 | Whether `_patch_module_qualified` rebinds a module binding of ``value`` under the target's name (#18): | 2/0/0 |  |
| 6221 | `_walk_holders` | def | 35 | 12/12 | One level of the holder scan below a module global (#18). | 2/0/0 |  |
| 6258 | `_holder_scan_order` | def | 30 | 12/14 | The order the holder scan reads modules in, most likely holders first (#18). | 1/0/2 |  |
| 6290 | `_original_holders` | def | 69 | 31/36 | Module-level references to the ORIGINAL that installing a mutant does not rebind (#18). | 4/0/7 |  |
| 6380 | `bare_binding_standing` | def | 13 | 2/2 | Whether a bare name may be rebound in a test's namespace as an install site (#50, pure — pinned). | 1/0/2 |  |
| 6395 | `install_standing` | def | 29 | 6/6 | Whether the in-process evaluation installed the mutant, and whether that is KNOWN (#50, pure — pinned). | 1/0/2 |  |
| 6426 | `_patch_mutant_into_test` | def | 11 | 3/3 | `_patch_mutant_into_test_ex` without the refusal flag: | 3/0/5 |  |
| 6439 | `_patch_mutant_into_test_ex` | def | 81 | 28/38 | Patch mutated function into the test's namespace, and say whether a binding was REFUSED (#50). | 2/0/0 |  |
| 6522 | `_resolve_qualified_owner` | def | 67 | 41/53 | Resolve the owning object for a qualified symbol like ``Class.method``. | 1/0/0 |  |
| 6591 | `_get_closure_bindings` | def | 15 | 11/13 | Extract ``(freevar_name, value, cell)`` bindings from a test closure. | 1/0/0 |  |
| 6608 | `_find_closure_cell` | def | 9 | 4/5 | Find the closure cell that directly binds a symbol name. | 1/0/0 |  |
| 6619 | `_metaclass_owns_name` | def | 19 | 8/8 | Whether assigning ``name`` on the class ``owner`` lands on its METACLASS, not the class (W#38). | 1/0/5 |  |
| 6640 | `_get_raw_attr` | def | 8 | 6/6 | Get the raw stored attribute to preserve descriptor identity. | 6/0/0 |  |
| 6650 | `_unwrap_descriptor` | def | 5 | 3/4 | Extract the underlying callable from classmethod/staticmethod wrappers. | 13/2/0 |  |
| 6657 | `_entry_probe` | def | 43 | 12/12 | Wrap a compiled mutant so that ENTERING it is observable (issue #18). | 6/0/0 |  |
| 6702 | `_preserve_descriptor_shape` | def | 26 | 5/11 | Wrap the mutant to match the original descriptor semantics. | 2/0/0 |  |
| 6730 | `_preserve_closure_binding_shape` | def | 5 | 3/4 | Wrap the mutant to match common closure-bound callable shapes. | 3/0/0 |  |
| 6737 | `_unpatch_mutant` | def | 25 | 7/8 | Restore the original function after mutation evaluation. | 6/0/3 |  |
| 6773 | `_adaptive_allowance` | def | 30 | 7/7 | The wall-clock a single UNARMED mutant observation gets (#13, W#27, pure — pinned). | 1/0/19 |  |
| 6805 | `_unbounded_ceiling_ms` | def | 10 | 3/3 | The stand-in for "no aggregate deadline" in an allowance, in ms (W#27). | 4/0/3 |  |
| 6817 | `_machine_allowance` | def | 7 | 3/3 | `_adaptive_allowance` under this machine's calibrated slowdown (W#27). | 6/0/3 |  |
| 6826 | `_stretched_wall_ms` | def | 11 | 3/3 | A reference-time wall, stretched by this machine's calibrated slowdown (W#27). | 3/0/4 |  |
| 6839 | `_original_count_wall_ms` | def | 8 | 2/2 | The wall the ORIGINAL's counted run of a test gets, in ms (W#27). | 2/0/4 |  |
| 6849 | `_live_collection_identity` | def | 43 | 12/14 | The live session's module-identity standing, conflicting names, and node-ID proof basis (#58). | 5/0/2 |  |
| 6894 | `_measurement_gateable` | def | 34 | 2/2 | Whether a profiling result may gate a downstream verdict (COMPLETE, auto-apply, CI). | 2/0/7 |  |
| 6930 | `_measure_scoped_baseline` | def | 33 | 11/12 | The ORIGINAL's live wall-clock over ``test_functions``, UNTRACED like the mutant loop, for sizing an adaptive per-mut... | 1/0/0 |  |
| 6986 | `_PatchProof` | class | 20 | 2/2 | Evidence that the execution lock is held. | 8/0/0 |  |
| 7009 | `_execution_guard` | def | 44 | 11/11 | Hold the process-wide execution lock and yield proof of it. | 3/0/29 |  |
| 7055 | `_held_patch_proof` | def | 17 | 4/4 | Proof for a caller that ALREADY holds the lock — e.g. | 1/0/4 |  |
| 7074 | `ExecutionLockUnavailable` | class | 20 | 2/5 | The execution lock could not be taken, carrying WHY as a named code. | 4/2/0 |  |
| 7088 | `ExecutionLockUnavailable.__init__` | method | 6 | 1/4 |  |  |  |
| 7130 | `parse_lock_owner` | def | 24 | 12/12 | The owning thread id named in an RLock's repr, or 0 when none can be read. | 1/0/5 |  |
| 7156 | `execution_lock_disposition` | def | 52 | 11/11 | Why a bounded acquire of the process-wide execution lock ended as it did. | 2/0/17 |  |
| 7210 | `nested_acquire_disposition` | def | 41 | 7/7 | Whether a thread about to wait for the execution lock would be waiting for ITSELF. | 1/0/13 |  |
| 7253 | `_lock_owner_from_repr` | def | 16 | 3/5 | The execution lock's true owner, read from CPython's own repr. | 5/0/4 |  |
| 7271 | `_note_lock_entry` | def | 5 | 3/3 | Record this thread as owner. | 2/0/0 |  |
| 7278 | `_note_lock_exit` | def | 6 | 4/4 | Drop one level of ownership. | 2/0/0 |  |
| 7286 | `_live_thread_ids` | def | 8 | 1/2 | Ids of threads that currently exist. | 2/0/0 |  |
| 7296 | `_acquire_execution_lock` | def | 43 | 4/11 | Take the execution lock under a bound, or REFUSE with a named reason. | 2/0/4 |  |
| 7341 | `_refuse_nested_measurement` | def | 29 | 11/11 | Raise `MeasurementRefused` when waiting for the lock would be waiting for an upstream joiner. | 2/0/0 |  |
| 7372 | `_serialized` | def | 27 | 11/11 | Serialize a function that mutates process-global interpreter state. | 1/0/1 |  |
| 7401 | `_definition_file` | def | 12 | 4/4 | The file the target's code was DEFINED in (#18): | 2/0/4 |  |
| 7415 | `_prepare_base_globals` | def | 9 | 4/4 | Copy current globals and their authoritative package metadata (#42/#46). | 1/0/8 |  |
| 7429 | `stronger_kill_reason` | def | 14 | 7/7 | The stronger of two kill reasons one test earned (Detective #145, pure — pinned). | 3/0/5 |  |
| 7445 | `value_search_standing` | def | 17 | 6/6 | Whether one mutant's search for a VALUE killer is over (B-classes, ruling 7, pure — pinned). | 6/0/6 |  |
| 7464 | `_ran_test_ids` | def | 11 | 4/4 | The ids of the tests that STARTED against ``result``'s mutant (ruling 7's search record). | 6/0/0 |  |
| 7477 | `_upgrade_killed_record` | def | 6 | 5/5 | Re-credit a crash-killed mutant's record to the value kill a later test made (ruling 7). | 2/0/0 |  |
| 7485 | `killer_scan_standing` | def | 15 | 6/6 | What one mutant's full-matrix scan covered (Detective #145, pure — pinned). | 2/0/2 |  |
| 7502 | `note_scan_cell` | def | 18 | 5/5 | Record one test's cell of a mutant's scan (Detective #145). | 1/0/2 |  |
| 7522 | `kill_relation_standing` | def | 32 | 10/10 | Whether a profile's per-test kill relation may be claimed, and if not, why (Detective #145, pure — pinned). | 5/2/2 |  |
| 7556 | `first_refusal` | def | 13 | 4/4 | The refusal an evaluation reports: | 2/0/4 |  |
| 7571 | `_cap_bytes` | def | 3 | 2/2 | ``megabytes`` as bytes for :func:`~Wesker.memory_guard.bounded_address_space`; | 1/0/0 |  |
| 7576 | `memory_cut_run_standing` | def | 16 | 4/4 | Whether the address-space cap stopped an in-process run of a mutant (W#29, pure — pinned). | 1/0/2 |  |
| 7594 | `_MemoryWatch` | class | 24 | 10/15 | Record whether a ``MemoryError`` was raised while an in-process cap was in force (W#29). | 1/0/0 |  |
| 7601 | `_MemoryWatch.__init__` | method | 7 | 4/6 |  |  |  |
| 7609 | `_MemoryWatch.__enter__` | method | 4 | 3/4 |  |  |  |
| 7614 | `_MemoryWatch.__exit__` | method | 4 | 2/4 |  |  |  |
| 7621 | `evaluate_mutant` | def | 616 | 142/159 | Evaluate a mutant against test functions. | 9/0/73 |  |
| 8244 | `original_control_standing` | def | 27 | 8/8 | Whether one test's failure under a mutant is a DIFFERENCE FROM THE ORIGINAL (#55, pure — pinned). | 3/0/2 |  |
| 8273 | `_shared_arguments` | def | 15 | 7/7 | The test arguments no evaluation could be handed a fresh copy of, named (#55). | 2/0/0 |  |
| 8290 | `_outcome_on_original` | def | 64 | 26/26 | Re-run ``test_fn`` against the ORIGINAL and return its outcome — the attribution control for a test the mutant could ... | 1/0/7 |  |
| 8356 | `_read_patched_binding` | def | 12 | 5/6 | What ``patch_target`` holds under ``func_name`` right now, in the shapes :func:`_unpatch_mutant` writes back (a names... | 1/0/0 |  |
| 8370 | `_is_declared_failure` | def | 36 | 5/5 | True for pytest's ``Failed`` — the outcome pytest raises when a test DECLARES a failure rather than blowing up: | 5/0/8 |  |
| 8408 | `_test_signature_view` | def | 48 | 21/22 | A binding-only view of a test callable, never executed and never mutated (#47). | 6/0/0 |  |
| 8458 | `_test_call_args` | def | 40 | 23/25 | Choose an injected or empty call without executing the test (#47). | 2/0/0 |  |
| 8509 | `StepPlan` | class | 28 | 8/8 | One function profiling pass's deterministic loop budget (W#27). | 9/0/9 |  |
| 8539 | `step_plan_from_env` | def | 13 | 5/5 | The plan a profiling pass runs under: | 3/0/0 |  |
| 8554 | `_step_codes_of` | def | 20 | 7/9 | The code a loop budget counts for a callable (W#27): | 8/0/0 |  |
| 8576 | `_measure_original_steps` | def | 34 | 15/16 | Count the ORIGINAL's loop iterations on every test not yet measured this pass (W#27). | 1/0/0 |  |
| 8612 | `_measure_original_step_in_place` | def | 59 | 24/29 | Count the ORIGINAL's loop iterations on one test, mid-evaluation; | 1/0/0 |  |
| 8673 | `_record_step_observation` | def | 12 | 1/9 | Append one calibration observation as a JSON line (W#27). | 1/0/0 |  |
| 8687 | `_StepArm` | class | 54 | 34/34 | Arm a step budget around ONE test invocation, degrading to an unbounded run (W#27). | 9/0/4 |  |
| 8696 | `_StepArm.__init__` | method | 5 | 5/5 |  |  |  |
| 8702 | `_StepArm.__enter__` | method | 22 | 15/15 |  |  |  |
| 8725 | `_StepArm.__exit__` | method | 4 | 4/4 |  |  |  |
| 8731 | `_StepArm.counted` | method | 2 | 2/2 |  | 6/0/2 |  |
| 8735 | `_StepArm.iterations` | method | 2 | 2/2 |  | 14/14/11 |  |
| 8739 | `_StepArm.stopped` | method | 2 | 2/2 |  | 15/1/8 |  |
| 8743 | `_run_test_with_timeout` | def | 150 | 37/42 | Run a single test function with a hard thread-based timeout. | 7/0/40 |  |
| 8895 | `_elapsed` | def | 2 | 2/2 |  | 46/0/0 |  |
| 8899 | `_mutant_change` | def | 36 | 15/20 | The single changed line, as ``'n >= 10 → n > 10'``. | 7/0/0 |  |
| 8937 | `_mutant_diff` | def | 14 | 5/7 | A minimal ``'- <original>\n+ <mutated>'`` diff of the mutated node. | 7/0/2 |  |
| 8956 | `run_function_sampling` | def | 117 | 1/36 | Inline sampling mode — generate ≤max_per_category mutants per category. | 2/0/0 |  |
| 9090 | `_isolated_wall_s` | def | 15 | 5/5 | The wall one isolated mutant observation runs under, in seconds (W#27). | 3/0/4 |  |
| 9107 | `_isolated_scan` | def | 17 | 3/6 | The relation an isolated full-matrix scan measured, as MutantResult fields (Detective #145). | 2/0/0 |  |
| 9126 | `_isolated_result` | def | 116 | 17/19 | One isolated worker verdict -> a MutantResult with the SAME inputs the in-process path feeds `mutant_disposition` (#1... | 2/0/10 |  |
| 9244 | `_isolated_step_caps` | def | 44 | 19/20 | The per-node loop budgets an isolated worker gets, and what reaching them costs (W#27). | 1/0/0 |  |
| 9290 | `_named_run` | def | 26 | 10/11 | The worker's node ids in the kill vocabulary: | 2/0/0 |  |
| 9318 | `worker_succession` | def | 19 | 4/4 | What becomes of the isolated worker after one mutant (#45, pure — pinned). | 2/0/2 |  |
| 9339 | `_wrapper_cause_of` | def | 25 | 6/6 | The `cause_of` an isolated evaluation consults before a second look (#18). | 3/0/0 |  |
| 9373 | `robust_retry_standing` | def | 26 | 6/6 | Whether a mutant's plain install earns a second look through the import hook (#18, pure — pinned). | 1/0/2 |  |
| 9401 | `robust_adoption_standing` | def | 15 | 4/4 | Whether the hooked evaluation replaces the plain verdict (#18, pure — pinned). | 1/0/2 |  |
| 9418 | `_evaluate_isolated` | def | 170 | 54/67 | Evaluate one mutant in a killable isolated worker, recycling the worker when spent (#19). | 3/0/1 |  |
| 9590 | `next_routing_action` | def | 39 | 8/8 | Decide the next step of an item-incremental widen — the stop/continue rule (#15, pure — pinned). | 2/0/8 |  |
| 9631 | `measurement_entry_disposition` | def | 3 | 2/2 | Refuse recursive profiling before any baseline runs (#28, pure — pinned). | 1/0/3 |  |
| 9644 | `_measurement_boundary` | def | 43 | 24/27 | Guard the entire measurement, including baselines that run before mutant locking (#28). | 2/0/1 |  |
| 9689 | `_note_relation_row` | def | 23 | 1/8 | Keep one scored killed mutant's row of the per-test relation (Detective #145). | 2/0/0 |  |
| 9714 | `_complete_relation_rows` | def | 65 | 1/23 | Scan each killed mutant against the tests the widen put in scope after it was evaluated. | 1/0/0 |  |
| 9782 | `run_function_profiling` | def | 1084 | 233/315 | Profiling mode — generate mutants (exhaustive by default), evaluate with budget. | 2/4/87 |  |
| 10871 | `estimate_universe_size` | def | 15 | 2/2 | Count total possible mutation targets without generating mutants. | 9/2/23 |  |
| 10888 | `coverage_floor` | def | 35 | 13/13 | Provable LOWER BOUND on behavioral-dimension coverage for a greedy run. | 1/0/3 |  |
| 10925 | `greedy_coverage_guarantee` | def | 13 | 1/3 | Coverage floor (see :func:`coverage_floor`) over a function's categories. | 0/2/0 | Detective-only |
| 10943 | `boundary_input_rows` | def | 38 | 14/14 | The argument rows the equivalence probe runs a survivor and its original on (pure — pinned). | 1/0/6 |  |
| 10983 | `_generate_boundary_inputs` | def | 9 | 4/5 | The equivalence probe's argument rows for ``func_node``: | 2/0/0 |  |
| 10994 | `form_b_equivalence` | def | 23 | 6/6 | The Form-B (runtime-wrapper) μ⁻ equivalence verdict over per-boundary-input outcomes (§18 Q3, pure — pinned). | 1/0/10 |  |
| 11019 | `_speculative_call` | def | 35 | 16/17 | One call of an equivalence check on an invented input: | 2/0/2 |  |
| 11056 | `_check_equivalent_wrapper` | def | 83 | 28/44 | Form-B (runtime-wrapper) equivalence — the negative mirror of :func:`check_equivalent` for a μ⁻ perturbation with NO ... | 1/0/0 |  |
| 11141 | `equivalence_probe_standing` | def | 15 | 4/4 | Whether the engine may run a survivor-or-cut mutant itself to look for equivalence (#45, pure — pinned). | 1/0/2 |  |
| 11158 | `check_equivalent` | def | 15 | 3/3 | :func:`_probe_equivalence` with the measuring process bounded to ``mem_limit_mb`` of growth. | 3/0/15 |  |
| 11175 | `_probe_equivalence` | def | 108 | 43/50 | Check if a surviving mutant is semantically equivalent. | 1/0/0 |  |
| 11288 | `converged_coverage_depth` | def | 30 | 8/8 | How much of the mutant universe a converged run measured (W#27, pure — pinned). | 1/0/2 |  |
| 11321 | `run_function_converged` | def | 793 | 208/244 | Multi-pass convergence with integrated equivalence detection. | 5/0/35 |  |

### `Wesker/filter.py` (245 lines; statements 67, covered 100%)

_Monty Hall filtering — exclude irrelevant mutation categories (§6.1)._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 33 | `CategoryPrior` | class | 5 | 3/3 | A mutation category with its expected survival probability. | 5/0/2 |  |
| 40 | `operator_disposition` | def | 26 | 6/6 | What the policy DID to one operator on one target (issue #22). | 1/0/10 |  |
| 68 | `_census_row` | def | 23 | 6/6 | One census entry, built in one place so both branches produce the same shape. | 4/0/8 |  |
| 93 | `filter_categories` | def | 33 | 2/2 | Layer 1: | 5/9/103 |  |
| 128 | `category_census` | def | 64 | 22/22 | What the policy did to EVERY candidate operator on this target (issue #22). | 3/0/8 |  |
| 200 | `prioritize_categories` | def | 46 | 22/22 | Layer 2: | 5/0/11 |  |

### `Wesker/interrupt.py` (644 lines; statements 236, covered 91%)

_Stopping a runaway test thread — the one primitive both timed paths need._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 73 | `Abandoned` | class | 8 | 1/1 | Injected into a timed-out thread to unwind it. | 6/3/28 |  |
| 83 | `MeasurementRefused` | class | 20 | 5/5 | Raised INSTEAD of a blocking wait that could only complete a wait-for cycle (#28). | 5/0/2 |  |
| 99 | `MeasurementRefused.__init__` | method | 4 | 4/4 |  |  |  |
| 105 | `WorkerLost` | class | 22 | 5/5 | A :class:`JoinedWorker`'s thread ended before it signalled its start (W#29). | 2/0/3 |  |
| 122 | `WorkerLost.__init__` | method | 5 | 3/3 |  |  |  |
| 134 | `_run_is_over` | def | 15 | 4/5 | Whether ``thread``'s OS-level run has ended (W#29). | 1/0/0 |  |
| 151 | `_forget_unstarted` | def | 9 | 2/2 | Take a thread whose bootstrap died out of ``threading._limbo`` (W#29). | 1/0/0 |  |
| 162 | `JoinedWorker` | class | 60 | 24/26 | A worker its starter waits on under a bounded join — the start/join edge, recorded (#28). | 6/6/14 |  |
| 174 | `JoinedWorker.__init__` | method | 6 | 6/6 |  |  |  |
| 181 | `JoinedWorker.start` | method | 41 | 17/19 | ``Thread.start()``, except that a bootstrap which ended before it signalled raises :class:`WorkerLost` instead of lea... | 59/40/53 |  |
| 224 | `starter_chain` | def | 20 | 12/12 | Idents of the live threads waiting, through bounded joins, on the CURRENT thread — nearest first. | 3/0/4 |  |
| 246 | `mark_refusal` | def | 19 | 8/8 | Record ``code`` on every :class:`JoinedWorker` from the current thread up to — not including — the thread ``owner_tid... | 3/0/3 |  |
| 272 | `injection_landed` | def | 9 | 2/2 | Whether an async-exception injection took, given how many threads CPython says it marked. | 1/0/2 |  |
| 283 | `abandon` | def | 21 | 8/9 | Best-effort stop of a runaway thread. | 1/0/7 |  |
| 312 | `process_tree_members` | def | 30 | 12/13 | The process ids to stop for a worker parked on ``roots``: | 1/0/9 |  |
| 344 | `child_wait_disposition` | def | 18 | 4/4 | What stopping a worker's child processes achieved (#29, pure — pinned). | 1/0/2 |  |
| 372 | `_is_unreaped_child` | def | 13 | 5/5 | Whether ``value`` is a real ``Popen`` still waiting on its child. | 1/0/4 |  |
| 387 | `_popen_pids` | def | 22 | 11/13 | Process ids of the unreaped ``subprocess.Popen`` objects the thread's own frames hold. | 1/0/5 |  |
| 411 | `_children_map` | def | 40 | 19/31 | ``{parent: | 1/0/2 |  |
| 453 | `release_child_waits` | def | 29 | 17/17 | Stop the child processes ``thread`` is parked on, and say whether the thread then ended (#29). | 1/0/6 |  |
| 484 | `blocked_site` | def | 16 | 12/13 | Where ``thread`` is parked, as ``file:line in function`` for its innermost frame, and the innermost frame OUTSIDE the... | 1/0/0 |  |
| 502 | `_Abandoned` | class | 9 | 6/6 | One worker a bounded join gave up on while it was still running (#29). | 2/1/2 |  |
| 507 | `_Abandoned.__init__` | method | 4 | 4/4 |  |  |  |
| 518 | `note_abandoned` | def | 7 | 2/2 | Record a worker left running past its stop, with the place it is parked (#29). | 1/0/0 |  |
| 527 | `claim_abandoned` | def | 9 | 4/4 | Give ``label`` to every recorded worker that has none yet (#29). | 3/0/4 |  |
| 538 | `abandoned_worker_standing` | def | 15 | 4/4 | Whether the workers left running under one label are still a hazard (#29, pure — pinned). | 1/0/5 |  |
| 555 | `abandoned_standing` | def | 6 | 3/3 | :func:`abandoned_worker_standing` for the workers recorded under ``label``, read now. | 2/0/12 |  |
| 563 | `abandoned_site` | def | 6 | 4/5 | Where the (most recent) worker recorded under ``label`` was parked, or "" when none was. | 3/0/4 |  |
| 571 | `bounded_join` | def | 40 | 17/17 | Wait for ``thread`` at most ``timeout_s`` (``None`` = unbounded) and, on EVERY way out, leave no runaway behind. | 4/6/14 |  |
| 613 | `acquire_unstranded` | def | 32 | 8/8 | Take an RLock so that an injected :class:`Abandoned` cannot strand it (W#29). | 11/0/9 |  |

### `Wesker/isolation.py` (926 lines; statements 357, covered 91%)

_Isolated worker execution — the gateable execution mode (#19)._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 64 | `quarantined_output` | def | 53 | 28/32 | For the length of the block, the measuring process's file descriptors 1 and 2 are a sink (Wesker #52); | 4/0/1 |  |
| 119 | `_restore_descriptors` | def | 7 | 6/6 | Put descriptors 1 and 2 back from the duplicates ``saved`` holds, and close the duplicates. | 2/0/0 |  |
| 128 | `isolated_test_selection` | def | 9 | 8/8 | Select only test identities the isolated collector can verify (#B/#19, pure — pinned). | 2/0/2 |  |
| 139 | `isolated_test_outcome` | def | 22 | 10/10 | Map an isolated pytest run's exit to a typed outcome (#19, pure — pinned). | 3/0/16 |  |
| 164 | `IsolatedRun` | class | 57 | 22/22 | The outcome of one isolated worker execution (#19). | 19/0/11 |  |
| 219 | `IsolatedRun.outcome` | method | 2 | 2/2 |  | 63/66/65 |  |
| 223 | `_terminate_group` | def | 17 | 6/10 | SIGKILL the worker's whole process GROUP and confirm it is reaped. | 4/0/1 |  |
| 242 | `_close_pipes` | def | 12 | 5/5 | Close the parent's ends of a worker's pipes, whatever state the worker is in. | 5/0/0 |  |
| 256 | `run_pytest_node_isolated` | def | 43 | 13/16 | Run exact pytest ``node_ids`` in a killable child process group (#19). | 0/0/6 | tests-only |
| 301 | `isolated_selector_key` | def | 9 | 3/3 | One canonical spelling for a node selector, so the parent and the worker agree on it. | 6/0/0 |  |
| 312 | `mutant_verdict` | def | 22 | 8/8 | Map an isolated worker's pytest OUTCOME to a mutant verdict (#19, pure — pinned). | 2/0/38 |  |
| 336 | `classify_kill_reason` | def | 24 | 6/6 | Name WHY one isolated node failed, in the engine's kill vocabulary (#19, pure — pinned). | 2/0/4 |  |
| 362 | `decided_kill_reason` | def | 16 | 5/5 | The reason that DECIDES a mutant's kill, from the surviving per-node reasons in run order (Detective #145, pure — pin... | 5/0/2 |  |
| 380 | `aggregate_kill_reason` | def | 18 | 8/8 | Combine per-node kill reasons into ONE verdict for the mutant (#19, pure — pinned). | 0/0/2 | tests-only |
| 400 | `run_mutant_isolated` | def | 49 | 12/14 | Evaluate ONE mutant against exact node IDs in a killable worker process (#19). | 0/0/4 | tests-only |
| 451 | `run_baseline_traced_isolated` | def | 46 | 14/17 | Trace the UNMUTATED baseline once in a fresh killable worker (#19). | 3/0/12 |  |
| 499 | `should_recycle` | def | 10 | 2/2 | Whether a persistent isolated worker has done enough mutants to recycle (#19, pure — pinned). | 2/0/11 |  |
| 511 | `execution_mode_standing` | def | 23 | 6/6 | The gateability TIER a profiling result earns from its execution mode (#19, pure — pinned). | 2/0/5 |  |
| 536 | `fast_mode_standing` | def | 32 | 12/12 | Whether the in_process FAST mode may be trusted for a test's SHAPE (#19, pure — pinned). | 3/2/13 |  |
| 570 | `baseline_determinism` | def | 23 | 6/6 | Whether two fresh-state baseline runs agree — the proof-facing nondeterminism check (#19, pure — pinned). | 2/0/12 |  |
| 595 | `hazards_from_names` | def | 22 | 12/12 | Which fast-mode SHAPE hazards a set of referenced names reveals (#19, pure — pinned). | 2/0/5 |  |
| 619 | `scan_source_hazards` | def | 23 | 14/14 | Names the fast-mode SHAPE hazards a test's own source reveals (#19; | 3/2/8 |  |
| 655 | `callable_shape_hazards` | def | 13 | 5/5 | The fast-mode shape facts stamped on a discovered test callable (#19). | 4/2/5 |  |
| 670 | `callable_shape_records` | def | 32 | 19/22 | Preserve shape hazards, affected test ID, execution mode, and provenance (W#19/B01). | 2/0/3 |  |
| 704 | `callable_is_hermetic` | def | 21 | 10/10 | Whether a test callable is in_process-safe (hermetic), RESILIENT to the live-session path. | 2/0/0 |  |
| 727 | `scope_fast_mode_standing` | def | 13 | 5/5 | The fast-mode standing of a WHOLE scoped test set (#19, pure — pinned). | 2/0/6 |  |
| 742 | `entry_disposition` | def | 18 | 4/4 | Whether the isolated worker OBSERVED the mutant being entered (#18, pure — pinned). | 2/0/8 |  |
| 762 | `IsolatedMutantWorker` | class | 165 | 55/67 | A PERSISTENT isolated worker evaluating many mutants in one interpreter (#19). | 9/0/27 |  |
| 776 | `IsolatedMutantWorker.__init__` | method | 42 | 9/12 |  |  |  |
| 820 | `IsolatedMutantWorker.evaluated` | method | 2 | 2/2 |  | 3/0/3 |  |
| 824 | `IsolatedMutantWorker.alive` | method | 2 | 2/2 |  | 6/0/14 |  |
| 827 | `IsolatedMutantWorker.evaluate` | method | 84 | 27/36 | Evaluate ONE mutant on the reused worker. | 4/0/27 |  |
| 912 | `IsolatedMutantWorker._reap` | method | 4 | 4/4 |  | 5/0/0 |  |
| 917 | `IsolatedMutantWorker.close` | method | 10 | 8/8 |  | 23/4/45 |  |

### `Wesker/line_coverage.py` (1063 lines; statements 399, covered 78%)

_Per-test line coverage of a target function — the second completeness axis._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 35 | `_traceable_lines` | def | 31 | 11/13 | Lines the compiled body can attribute an instruction to — ``co_lines`` union. | 1/0/0 |  |
| 68 | `executable_lines` | def | 39 | 16/16 | Every line a function body's code occupies — the line-coverage denominator. | 6/9/14 |  |
| 109 | `memo_reset_standing` | def | 18 | 4/4 | Whether a memoizing wrapper must be emptied before a traced test (#18, pure — pinned). | 2/0/2 |  |
| 129 | `_memo_candidates` | def | 18 | 9/11 | The values of one namespace a memo could live at, class members included (one level). | 1/0/0 |  |
| 149 | `_memo_standing_of` | def | 21 | 14/16 | `memo_reset_standing` for one object: | 1/0/0 |  |
| 172 | `_reset_target_memos` | def | 20 | 12/14 | Empty every memoizing wrapper over code in ``target_files`` before a traced test (#18). | 1/0/1 |  |
| 194 | `_target_matcher` | def | 39 | 20/20 | ``co_filename`` -> the matching TARGET spelling, or None — by file identity. | 3/0/2 |  |
| 255 | `_spawn_audit_hook` | def | 6 | 1/6 |  | 1/0/0 |  |
| 263 | `_install_spawn_hook` | def | 5 | 4/4 |  | 1/0/0 |  |
| 270 | `_trace_one` | def | 42 | 5/10 | Lines within ``exec_lines`` that ``test_fn()`` executes in ``target_file``, and whether the budget CUT this test (the... | 1/0/13 |  |
| 314 | `failing_on_baseline` | def | 41 | 1/14 | Test names whose assertion FAILS on the UNMUTATED function — a test that does not hold on correct code. | 2/0/2 |  |
| 357 | `observation_failure_standing` | def | 27 | 6/6 | What a failed observation of ONE test's trace means for the measurement (W#29, pure — pinned). | 1/0/2 |  |
| 386 | `_trace_one_multi` | def | 237 | 59/93 | Every line ``test_fn()`` executes in ANY of ``target_files``: | 2/0/12 |  |
| 625 | `trace_suite` | def | 208 | 53/54 | Trace the WHOLE suite ONCE: | 1/0/36 |  |
| 835 | `admissible_coverage` | def | 25 | 3/3 | The PROOF view of a coverage map: | 1/0/3 |  |
| 862 | `coverage_from_trace` | def | 53 | 22/32 | One function's view of a :func:`trace_suite` result — the per-function filter. | 1/0/3 |  |
| 917 | `arcs_from_trace` | def | 53 | 21/32 | One function's view of a :func:`trace_suite` ARC result (#17) — the per-function filter. | 1/0/0 |  |
| 972 | `trace_line_coverage` | def | 92 | 33/34 | Map each test id to the target lines it covers, over the UNMUTATED function. | 1/1/6 |  |

### `Wesker/memory_guard.py` (508 lines; statements 183, covered 70%)

_A capacity-aware memory guard for the mutation engine._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 66 | `system_memory_bytes` | def | 7 | 3/5 | Total physical RAM, or a conservative 4 GB fallback when it cannot be read (so the budget is never accidentally unbou... | 3/0/0 |  |
| 75 | `default_budget_bytes` | def | 6 | 3/3 | The sensible, non-intrusive default budget: | 2/0/0 |  |
| 83 | `resolve_budget` | def | 15 | 8/11 | The active budget in bytes, most-specific source winning: | 6/0/0 |  |
| 100 | `process_rss_bytes` | def | 11 | 4/5 | This process's peak resident set size. | 5/0/3 |  |
| 113 | `current_rss_bytes` | def | 29 | 3/8 | This process's INSTANTANEOUS resident set size, or 0 when unobtainable. | 3/0/2 |  |
| 144 | `_darwin_resident_bytes` | def | 30 | 12/15 | `mach_task_basic_info().resident_size` — the only stdlib route to current RSS on macOS. | 1/0/0 |  |
| 176 | `rss_capability` | def | 14 | 3/6 | What this platform can actually MEASURE — named, because a guarantee must not be claimed on a platform that only obse... | 1/0/3 |  |
| 192 | `memory_budget_standing` | def | 29 | 6/6 | Whether THIS RUN has exhausted its memory budget (W#21, pure — pinned). | 1/0/15 |  |
| 223 | `memory_enforcement_standing` | def | 13 | 2/2 | Whether an isolated worker's memory budget is ENFORCED or only observed (W#21, pure — pinned). | 3/0/5 |  |
| 238 | `run_baseline_bytes` | def | 8 | 2/2 | The RSS a run starts from. | 1/0/3 |  |
| 248 | `run_growth_bytes` | def | 8 | 3/3 | RSS growth since a run's baseline, floored at zero. | 1/0/2 |  |
| 258 | `over_budget` | def | 19 | 4/5 | True when THIS RUN has crossed its memory budget and must stop growing. | 1/6/3 |  |
| 279 | `reclaim` | def | 5 | 1/2 | Force a collection to release whatever transient analysis the caller just dropped — the "dump" half of the guard, mad... | 1/0/0 |  |
| 286 | `parallel_budget_bytes` | def | 6 | 1/3 | Total RAM the whole worker fleet may claim — ``system_RAM / 4`` clamped to [256 MB, 8 GB]. | 1/0/0 |  |
| 294 | `available_cores` | def | 3 | 1/2 | Usable CPU count, leaving 2 for the OS + the parent; | 1/0/0 |  |
| 299 | `worker_count` | def | 26 | 1/7 | The PORTABLE memory guarantee: | 0/0/0 | ORPHAN(no refs in prod/Detective/tests) |
| 327 | `apply_address_limit` | def | 19 | 1/11 | Best-effort per-process address-space cap (``RLIMIT_AS``) — a runaway allocation then fails as a catchable ``MemoryEr... | 2/0/0 |  |
| 348 | `speculative_address_cap` | def | 22 | 8/8 | The soft ``RLIMIT_AS`` for a window in which the engine runs a mutant on inputs it invented (#45/#39, pure — pinned); | 1/0/6 |  |
| 372 | `inprocess_cap_standing` | def | 19 | 4/4 | Where the address-space cap of an IN-PROCESS mutant run comes from (W#29, pure — pinned). | 1/0/2 |  |
| 393 | `inprocess_cap_mb` | def | 8 | 7/7 | The growth, in MB, a mutant may demand of THIS process, or None for no cap (W#29). | 2/0/4 |  |
| 403 | `_mapped_bytes` | def | 7 | 5/6 | This process's current virtual size, from ``/proc/self/statm``; | 1/0/0 |  |
| 413 | `bounded_address_space` | def | 32 | 12/16 | Bound how far the MEASURING process may grow for the length of the block; | 3/0/0 |  |
| 447 | `telemetry` | def | 18 | 1/11 | A one-line, commonsense memory report for a CLI footer: | 2/2/0 |  |
| 467 | `purge_caches` | def | 42 | 16/18 | Delete regeneratable analysis cruft under ``project_root`` — the mutation/mcdc reports AND the per-test ``trace_cache... | 2/2/3 |  |

### `Wesker/metrics.py` (704 lines; omitted from coverage by pyproject)

_Wesker — specification metrics engine for badge generation._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 45 | `_load_config` | def | 93 | n/m | Load Wesker config from the calling project's pyproject.toml. | 5/0/0 |  |
| 140 | `_discover_targets` | def | 16 | n/m | Discover all testable Python files under the source directory. | 3/0/0 |  |
| 163 | `_count_functions` | def | 15 | n/m | Count functions and estimate sigma from AST complexity. | 1/0/0 |  |
| 180 | `_compute_sigma` | def | 11 | n/m | Compute sigma from all target files. | 1/0/0 |  |
| 198 | `_count_tests` | def | 10 | n/m | Count total test functions via pytest collection. | 1/0/0 |  |
| 210 | `_count_source_loc` | def | 13 | n/m | Count non-blank, non-comment lines in the configured source directory. | 1/0/0 |  |
| 252 | `_mutate_line` | def | 11 | n/m | Swap a single operator on a specific line via text replacement. | 1/0/0 |  |
| 266 | `_ConditionSite` | class | 17 | n/m | One comparison-operator swap site: | 2/0/0 |  |
| 285 | `mcdc_site_outcome` | def | 16 | n/m | What one MC/DC operator swap's suite run is evidence of (B-classes, pure — pinned). | 2/0/4 |  |
| 303 | `mcdc_standing` | def | 15 | n/m | The MC/DC verdict over ``total`` scored swaps, ``covered`` of them killed (B-classes, pure — pinned). | 2/0/6 |  |
| 320 | `_verify_mcdc_single` | def | 94 | n/m | Verify MC/DC for a single function via text-level operator swaps. | 1/0/3 |  |
| 416 | `_discover_mcdc_targets` | def | 20 | n/m | Auto-discover functions with relational operators for MC/DC verification. | 1/0/0 |  |
| 438 | `_verify_mcdc` | def | 29 | n/m | Verify MC/DC across all target functions. | 3/0/2 |  |
| 474 | `_write_metrics` | def | 9 | n/m | Write to GITHUB_ENV if available, else print. | 1/0/0 |  |
| 485 | `main` | def | 216 | n/m |  | 11/3/13 |  |

### `Wesker/monitoring.py` (1184 lines; statements 614, covered 75%)

_The one owner of ``sys.monitoring`` in the pair (EP-B3), and the deterministic step budget._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 47 | `StepBudgetExceeded` | class | 11 | 2/5 | Raised INTO a monitored frame when its loop iterations pass the budget. | 8/5/2 |  |
| 54 | `StepBudgetExceeded.__init__` | method | 4 | 1/4 |  |  |  |
| 60 | `MonitoringUnavailable` | class | 2 | 1/1 | Every ``sys.monitoring`` tool id is held by another tool, so nothing can be counted this way. | 2/19/6 |  |
| 64 | `MonitoringObservationFailed` | class | 7 | 5/5 | An observation failed; | 4/6/6 |  |
| 67 | `MonitoringObservationFailed.__init__` | method | 4 | 4/4 |  |  |  |
| 73 | `SubscriptionOverlapRefused` | class | 2 | 1/1 | An exclusive subscription (such as a step budget) conflicts with an existing subscription. | 2/0/2 |  |
| 77 | `ActiveSubscriptionsError` | class | 2 | 1/1 | Cannot release monitoring tool while active subscriptions exist. | 1/2/2 |  |
| 81 | `step_cap` | def | 8 | 2/2 | The loop budget a mutant gets where its original made ``original_iterations`` (pure — pinned). | 7/6/4 |  |
| 120 | `armed_wall_ms` | def | 17 | 5/5 | The wall bound a step-budgeted observation runs under (W#27, pure — pinned). | 2/0/7 |  |
| 159 | `harness_slowdown` | def | 23 | 9/9 | How much slower than the reference machine this one runs, and why that number (pure — pinned). | 1/0/6 |  |
| 184 | `liveness_bound_ms` | def | 24 | 8/8 | The wall that bounds LIVENESS of one isolated mutant observation (W#27, pure — pinned). | 2/0/12 |  |
| 210 | `liveness_action` | def | 17 | 6/6 | What a fired liveness wall asks for next (W#27, pure — pinned). | 2/0/6 |  |
| 229 | `parse_compute_budget` | def | 18 | 10/10 | The compute budget a setting names, in reference seconds (W#27, pure — pinned). | 1/0/8 |  |
| 249 | `reference_workload` | def | 12 | 7/7 | The fixed workload the harness is calibrated on: | 1/0/0 |  |
| 266 | `measure_harness_ns` | def | 13 | 8/8 | This machine's median wall time on the reference workload, in ns (impure). | 1/0/1 |  |
| 281 | `machine_slowdown` | def | 12 | 5/5 | The calibrated slowdown of THIS machine, measured once per process (impure). | 10/4/14 |  |
| 295 | `compute_budget_s` | def | 13 | 6/6 | The compute budget in force, from ``WESKER_COMPUTE_BUDGET_S`` (impure). | 2/0/4 |  |
| 310 | `mutant_step_cap` | def | 29 | 10/10 | Whether one mutant observation of a test is step-budgeted, and its cap (W#27, pure — pinned). | 4/0/15 |  |
| 341 | `original_step_observation` | def | 13 | 6/6 | Name what the ORIGINAL's counted run of one test established (W#27, pure — pinned). | 4/0/12 |  |
| 356 | `step_budget_verdict` | def | 10 | 4/4 | What a finished count says against its budget (pure — pinned). | 1/0/4 |  |
| 369 | `StepCount` | class | 10 | 7/7 | The live tally of one budget: | 3/0/0 |  |
| 377 | `StepCount.verdict` | method | 2 | 2/2 |  | 7/160/10 |  |
| 384 | `registered_thread` | def | 9 | 3/3 | Read CPython's existing thread registration without creating a DummyThread. | 3/2/2 |  |
| 405 | `allocate_run_token` | def | 5 | 4/4 | Allocate a fresh monotonically increasing run token. | 4/4/9 |  |
| 412 | `is_run_token_active` | def | 5 | 3/4 | Check if a run token is currently active. | 8/0/2 |  |
| 419 | `retire_run_token` | def | 5 | 3/4 | Retire a run token so late callbacks from abandoned workers are discarded. | 5/6/10 |  |
| 430 | `_ObservationState` | class | 3 | 3/3 |  | 2/0/0 |  |
| 436 | `Subscription` | class | 16 | 12/12 |  | 10/0/2 |  |
| 484 | `_file_info` | def | 12 | 12/12 |  | 2/0/1 |  |
| 498 | `_matches_selectors` | def | 25 | 1/19 |  | 1/0/0 |  |
| 525 | `_extract_nested_codes` | def | 13 | 12/12 | Recursively extract all nested code objects within a code object's constants. | 2/0/0 |  |
| 543 | `tool_id` | def | 24 | 16/16 | This pair's ``sys.monitoring`` tool id, claimed on first use from the free ones. | 1/3/33 |  |
| 569 | `_recompute_mask` | def | 8 | 7/7 | Derive and set the local event bitmask for a code object from active subscriptions. | 4/0/6 |  |
| 579 | `_recompute_global_events` | def | 9 | 8/8 | Derive and set global interpreter events for subscriptions needing process-wide dispatch. | 3/0/0 |  |
| 593 | `_thread_matches` | def | 13 | 5/10 | Admit the owning thread before materializing a monitored frame. | 7/0/0 |  |
| 608 | `_notify` | def | 26 | 1/14 | Deliver one observation with admission and failure owned by the subscription. | 4/0/0 |  |
| 636 | `_dispatch_jump` | def | 21 | 1/18 |  | 1/0/0 |  |
| 659 | `_discovery_pending` | def | 40 | 1/21 | The selector subscriptions that should attach to ``code`` now, decided WITHOUT the lock. | 1/0/1 |  |
| 701 | `_discovery_failed` | def | 20 | 1/5 | Record that discovery itself failed on every live selector subscription (W#29). | 1/0/0 |  |
| 723 | `_selectors_changed` | def | 7 | 3/3 | Invalidate discovery's negative cache; | 3/0/0 |  |
| 732 | `_attach_discovered` | def | 23 | 8/16 | Attach ``pending`` to ``code`` and every code nested in it, under the broker lock. | 1/0/1 |  |
| 757 | `_dispatch_py_start` | def | 35 | 12/26 |  | 1/0/1 |  |
| 794 | `_dispatch_py_return` | def | 20 | 11/19 |  | 1/0/1 |  |
| 816 | `_dispatch_line` | def | 20 | 11/19 |  | 1/0/1 |  |
| 838 | `_dispatch_py_unwind` | def | 20 | 11/19 |  | 1/0/1 |  |
| 860 | `_dispatch_instruction` | def | 21 | 9/19 |  | 1/0/1 |  |
| 886 | `SubscriptionHandle` | class | 35 | 25/26 | An active owned monitoring subscription. | 3/0/1 |  |
| 889 | `SubscriptionHandle.__init__` | method | 4 | 4/4 |  |  |  |
| 895 | `SubscriptionHandle.sub_id` | method | 2 | 2/2 |  | 25/0/2 |  |
| 898 | `SubscriptionHandle.close` | method | 5 | 4/4 | Idempotently close this subscription and update event bitmasks. | 23/4/45 |  |
| 904 | `SubscriptionHandle.check` | method | 9 | 7/8 | Refuse faulty or still-changing evidence at the owning boundary. | 3/8/6 |  |
| 914 | `SubscriptionHandle.__enter__` | method | 2 | 2/2 |  |  |  |
| 917 | `SubscriptionHandle.__exit__` | method | 4 | 4/4 |  |  |  |
| 923 | `subscribe` | def | 160 | 93/96 | Register an owned monitoring subscription across ``codes`` for ``event``. | 8/4/42 |  |
| 1085 | `release_monitoring_tool` | def | 33 | 15/15 | Safely release the claimed sys.monitoring tool ID. | 0/0/10 | tests-only |
| 1124 | `_Budget` | class | 4 | 4/4 |  | 2/0/0 |  |
| 1133 | `is_budget_active` | def | 3 | 2/2 | True iff a step budget is currently open on any thread. | 0/5/1 | Detective-only |
| 1139 | `step_budget` | def | 46 | 14/23 | Count the loop iterations ``codes`` make on THIS thread while the block runs; | 2/5/14 |  |

### `Wesker/mu_minus.py` (466 lines; statements 99, covered 98%)

_μ⁻ Form B at runtime, and the catalog of Def._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 53 | `perturb_yields` | def | 12 | 9/10 | The yielded-sequence perturbation for one yield mode. | 2/0/0 |  |
| 67 | `_like` | def | 4 | 2/2 | ``wrapper`` carrying ``fn``'s name, qualname, module, doc and ``__wrapped__``, so a test that reads them, or ``inspec... | 6/0/0 |  |
| 73 | `_yield_wrapper` | def | 23 | 17/18 |  | 1/0/0 |  |
| 106 | `begin_test` | def | 3 | 2/2 | Mark a test boundary: | 4/0/10 |  |
| 111 | `stale_memory_standing` | def | 19 | 4/4 | Whether a stale wrapper may answer with the previous call's return (#49, pure — pinned). | 1/0/2 |  |
| 132 | `_stale_wrapper` | def | 28 | 18/18 |  | 1/0/0 |  |
| 162 | `_swallow_wrapper` | def | 22 | 14/14 |  | 1/0/0 |  |
| 186 | `form_b` | def | 15 | 8/8 | The Form B perturbation ``mode`` as a decorator ``fn -> perturbed fn``. | 4/1/20 |  |
| 207 | `MuMinusOperator` | class | 20 | 7/7 | One operator of Def. | 39/0/0 |  |

### `Wesker/policy.py` (636 lines; statements 58, covered 100%)

_The versioned mutation policy — what μ_Wesker IS, as one inspectable object._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 242 | `MutationPolicy` | class | 18 | 13/13 | The declared mutation policy: | 4/0/0 |  |
| 257 | `MutationPolicy.to_json` | method | 3 | 2/2 | Canonical serialization — stable key order, no whitespace variance. | 0/2/1 | Detective-only |
| 262 | `_value_alternative_labels` | def | 6 | 2/2 | Dimension labels per constant type, derived from the live table. | 1/0/0 |  |
| 270 | `_boundary_alternative_labels` | def | 8 | 2/2 | Dimension labels per comparison operator, derived from the live table. | 1/0/0 |  |
| 280 | `_categories` | def | 142 | 5/5 | Per-category declared surface, derived from engine tables wherever a table exists; | 1/0/0 |  |
| 424 | `_policy_category_set` | def | 8 | 5/5 | The categories the policy covers. | 1/0/0 |  |
| 434 | `_fingerprint_counts` | def | 13 | 8/8 | The engine's target counts over the fingerprint corpus — the behavioral half of the policy id. | 1/0/0 |  |
| 450 | `mutation_policy` | def | 187 | 8/8 | The mutation policy, id included. | 4/3/17 |  |

### `Wesker/pytest_discovery.py` (408 lines; statements 192, covered 74%)

_pytest-driven test discovery — the robust discovery backend._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 52 | `last_session_manifest` | def | 9 | 2/2 | The manifest of the most recent collection in this context, or None. | 3/0/3 |  |
| 74 | `last_collection_errors` | def | 8 | 2/2 | Node-ids that failed to collect in the most recent collection in this context (empty if none). | 0/1/2 | Detective-only |
| 97 | `current_measurement_scope` | def | 3 | 2/2 | The id of the live measurement session in scope, or None outside one (#26). | 4/0/10 |  |
| 103 | `live_measurement_scope` | def | 14 | 5/5 | Mint a fresh measurement-scope id for the duration of one live pytest session (#26). | 0/0/4 | tests-only |
| 119 | `_build_callables` | def | 123 | 46/81 |  | 1/0/0 |  |
| 244 | `_bind_item` | def | 69 | 34/40 | Resolve a collected pytest function item to a zero-arg in-process callable. | 1/0/0 |  |
| 315 | `collect_pytest_callables` | def | 94 | 35/44 | Collect runnable test callables via pytest's own collection. | 4/0/10 |  |

### `Wesker/pytest_runner.py` (972 lines; statements 340, covered 86%)

_Live-session pytest execution — the runner that makes Wesker a real mutation tester._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 76 | `_ExcCapture` | class | 30 | 15/15 | Records each item's real exception — ``runtestprotocol`` would otherwise bury it in a report and every kill would rea... | 4/0/5 |  |
| 87 | `_ExcCapture.__init__` | method | 2 | 2/2 |  |  |  |
| 91 | `_ExcCapture.pytest_runtest_makereport` | method | 15 | 11/11 |  | 0/0/1 | framework-hook |
| 108 | `_reset_item` | def | 67 | 11/18 | Return a already-run item to a runnable state, so one collection serves every mutant. | 1/0/2 |  |
| 177 | `argument_copy_standing` | def | 27 | 6/6 | Whether ONE test argument may be handed out as a fresh copy (#55, pure — pinned). | 2/0/2 |  |
| 206 | `identity_standing` | def | 20 | 4/4 | Whether a test that gets COPIES of its arguments is the same test (#55, pure — pinned). | 9/0/2 |  |
| 228 | `FreshArguments` | class | 125 | 75/75 | Fresh test arguments for every evaluation (#55). | 8/0/10 |  |
| 246 | `FreshArguments.__init__` | method | 10 | 6/6 |  |  |  |
| 258 | `FreshArguments._params` | method | 3 | 3/3 |  | 10/0/0 |  |
| 262 | `FreshArguments.capture` | method | 41 | 33/33 | Snapshot this item's parameters, once. | 9/8/21 |  |
| 304 | `FreshArguments.refresh` | method | 9 | 7/7 | Replace this item's copyable parameters with a new deep copy of the pristine snapshot. | 6/0/15 |  |
| 314 | `FreshArguments.unmeasured` | method | 4 | 3/3 | True while this item hands out copies that no run of the original has yet been checked on. | 12/13/6 |  |
| 319 | `FreshArguments.measured` | method | 2 | 2/2 |  | 6/25/10 |  |
| 322 | `FreshArguments.use_authored` | method | 6 | 5/5 | Put the AUTHORED objects back into this item's parameters (for the measurement run only). | 2/0/1 |  |
| 329 | `FreshArguments.mark_by_identity` | method | 7 | 5/5 | Settle an item whose copy run FAILED, given whether the authored run passed; | 3/0/2 |  |
| 337 | `FreshArguments.mark_identity_sensitive` | method | 8 | 7/7 | Stop copying this item's arguments: | 2/0/0 |  |
| 346 | `FreshArguments.shared` | method | 7 | 2/2 | The arguments left shared, each named with its standing, sorted. | 6/8/23 |  |
| 355 | `_cheap_failure_repr` | def | 23 | 5/5 | The failure text a MEASUREMENT session's reports carry: | 2/0/4 |  |
| 380 | `_ItemStatus` | class | 12 | 4/4 | pytest's category for the LAST run of one live item (#17) — the wrapper's per-item state. | 1/0/0 |  |
| 390 | `_ItemStatus.__init__` | method | 2 | 2/2 |  |  |  |
| 394 | `_reports_status` | def | 25 | 14/14 | pytest's terminal category for one run of an item, from the reports it produced (#17). | 1/0/5 |  |
| 421 | `_install_cheap_failure_repr` | def | 15 | 4/4 | Point this item's two failure-formatting entry points at :func:`_cheap_failure_repr` (EP-C1). | 3/0/0 |  |
| 438 | `_fresh_arguments_of` | def | 6 | 4/4 | The fresh-arguments holder of one wrapped item, snapshotted now (#55): | 1/0/0 |  |
| 446 | `_settle_first_run` | def | 29 | 3/14 | The reports a wrapped item's run stands on once its FIRST run has been judged (#55). | 1/0/0 |  |
| 477 | `_make_item_callable` | def | 133 | 52/53 | Wrap a LIVE pytest item as a zero-arg callable that raises on failure. | 1/0/0 |  |
| 612 | `session_callables` | def | 4 | 2/2 | Every collected item, as engine-ready zero-arg callables. | 2/0/0 |  |
| 618 | `_CollectionErrorCapture` | class | 20 | 7/7 | Pytest plugin that stashes every failing collection report. | 1/0/0 |  |
| 631 | `_CollectionErrorCapture.__init__` | method | 2 | 2/2 |  |  |  |
| 634 | `_CollectionErrorCapture.pytest_collectreport` | method | 4 | 4/4 |  | 0/0/0 | framework-hook |
| 640 | `crash_standing` | def | 17 | 4/4 | What a crash of ``pytest.main`` means for the measurement it hosted (W#29, pure — pinned). | 1/0/2 |  |
| 659 | `describe_crash` | def | 17 | 4/4 | The sentence a pytest crash earns in ``diagnostic["detail"]`` (W#29, pure — pinned). | 1/0/3 |  |
| 678 | `run_in_session` | def | 287 | 62/91 | Run ``body(callables, session)`` inside a LIVE pytest session. | 4/0/12 |  |

### `Wesker/rates.py` (122 lines; statements 33, covered 97%)

_KNOWABILITY §10's classes and every rate derived from them, each by ONE derivation (B-classes)._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 40 | `rate_pct` | def | 11 | 4/4 | A percentage, or :data:`NONE_SCORED` when its denominator is empty (B-classes, pure — pinned). | 12/0/5 |  |
| 53 | `kill_rate` | def | 9 | 2/2 | The kill rate: | 9/0/5 |  |
| 64 | `pct_text` | def | 3 | 2/2 | A rate as a text surface prints it: | 13/0/2 |  |
| 69 | `kill_rate_text` | def | 18 | 7/7 | The kill-rate line every text surface prints (B-classes, pure — pinned). | 4/0/5 |  |
| 89 | `survivor_class` | def | 22 | 9/9 | K §10's class of one value-survivor record (B-classes, pure — pinned). | 5/0/10 |  |
| 113 | `record_survivor_class` | def | 10 | 4/5 | The class a record carries (``survivor_class``), else :func:`survivor_class` over its fields. | 13/0/0 |  |

### `Wesker/sarif.py` (230 lines; statements 62, covered 95%)

_SARIF 2.1.0 output — the survivors, as a machine's work queue._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 49 | `rule_id` | def | 3 | 2/2 | Stable SARIF rule id for a mutation category. | 2/0/0 |  |
| 63 | `_crash_rule` | def | 20 | 2/2 |  | 1/0/0 |  |
| 85 | `_rule` | def | 23 | 3/3 |  | 1/0/0 |  |
| 110 | `_message` | def | 36 | 15/17 | The line an engineer actually reads. | 1/0/0 |  |
| 148 | `published` | def | 10 | 2/2 | Whether a value-survivor record is an obligation SARIF and the Action publish (B-classes). | 1/0/0 |  |
| 160 | `_location` | def | 12 | 7/7 | File always; | 1/0/0 |  |
| 174 | `_result` | def | 16 | 8/8 |  | 1/1/7 |  |
| 192 | `to_sarif` | def | 39 | 10/11 | Render a codebase-level mutation report as a SARIF 2.1.0 log. | 2/0/2 |  |

### `Wesker/self_profile.py` (224 lines; statements 65, covered 88%)

_A private, unmutatable copy of Wesker, so Wesker can profile Wesker._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 71 | `rewrite_source` | def | 13 | 4/4 | Point a module's intra-package imports at the private copy. | 1/0/0 |  |
| 86 | `_PrivateLoader` | class | 24 | 5/5 | A source loader that rewrites intra-package imports on the way in. | 1/0/0 |  |
| 95 | `_PrivateLoader.path_stats` | method | 12 | 2/2 | Refuse the bytecode cache — ALWAYS compile from rewritten source. | 0/0/0 | framework-hook |
| 108 | `_PrivateLoader.get_data` | method | 2 | 2/2 |  | 1/0/1 | framework-hook |
| 112 | `_PrivateFinder` | class | 38 | 17/18 | Resolve ``_wesker_self[.submodule]`` to the public package's real source files. | 2/0/0 |  |
| 115 | `_PrivateFinder.__init__` | method | 2 | 2/2 |  |  |  |
| 118 | `_PrivateFinder.find_spec` | method | 32 | 14/15 |  | 3/4/0 | framework-hook |
| 152 | `targets_own_package` | def | 23 | 7/7 | True when any target file lives inside ``package_dir`` — i.e. | 1/0/11 |  |
| 177 | `install_finder` | def | 6 | 5/5 | Make ``_wesker_self`` importable. | 1/0/0 |  |
| 185 | `load_private_wesker` | def | 6 | 5/5 | Import and return the private copy of the package. | 1/0/5 |  |
| 193 | `profiler_for_targets` | def | 32 | 1/8 | The ``profile_codebase_live`` these targets should be profiled with. | 4/0/3 |  |

### `Wesker/session_manifest.py` (405 lines; statements 130, covered 98%)

_What pytest ACTUALLY did, recorded by the session that did it (Detective #58)._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 41 | `_digest` | def | 12 | 6/6 | A file's content digest, or "" when it cannot be read. | 3/5/8 |  |
| 56 | `CollectedItem` | class | 7 | 5/5 | One test pytest selected, addressed the way a proof basis must address it. | 3/0/2 |  |
| 65 | `conflicting_module_names` | def | 31 | 2/2 | Module names that do not identify exactly ONE file, sorted (#58, pure — pinned). | 1/0/5 |  |
| 98 | `collection_identity_standing` | def | 31 | 6/6 | What the LIVE collection established about module identity (#58, pure — pinned). | 2/0/9 |  |
| 131 | `manifest_admissibility` | def | 29 | 8/8 | Whether a captured manifest may serve as THIS run's proof basis (#26, pure — pinned). | 2/0/10 |  |
| 163 | `PytestSessionManifest` | class | 74 | 23/23 | The collection regime and its selected items, as the runner reports them. | 5/0/7 |  |
| 188 | `PytestSessionManifest.conflicting_modules` | method | 8 | 2/2 | Module names that do not identify exactly one file, sorted. | 4/0/3 |  |
| 198 | `PytestSessionManifest.regime_digest` | method | 39 | 6/6 | A digest of the pytest EXECUTION REGIME (#63) — the config that determines HOW collected tests run, so a warm verdict... | 15/3/20 |  |
| 239 | `capture_manifest` | def | 167 | 68/70 | Build the manifest from a LIVE `Config`/`Session` and the items it selected. | 6/0/9 |  |

### `Wesker/shards.py` (486 lines; statements 208, covered 73%)

_Sharding the whole-codebase measurement:_

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 48 | `shard_setting` | def | 19 | 11/11 | What a `--shard` argument asks for, as ``(code, index, count)`` (#29, pure — pinned). | 2/0/6 |  |
| 69 | `plan_standing` | def | 22 | 10/10 | Whether a target list can be planned into ``shards`` groups (#29, pure — pinned). | 1/0/8 |  |
| 93 | `partition` | def | 20 | 11/11 | The groups of a plan (#29, pure — pinned). | 4/12/11 |  |
| 115 | `completeness_code` | def | 18 | 8/8 | The refusal a run's cut/unresolved counts earn (#29, pure — pinned). | 3/0/6 |  |
| 135 | `record_standing` | def | 30 | 22/22 | Whether a decoded JSON value is a shard record this code can merge (#29, pure — pinned). | 1/0/14 |  |
| 167 | `_provenance` | def | 7 | 6/6 | ``<field>_missing`` / ``<field>_disagree`` / "" for one provenance field across shards. | 1/1/0 |  |
| 176 | `merge_standing` | def | 53 | 31/31 | Whether a set of shard summaries may be merged, and if not, why (#29, pure — pinned). | 1/0/24 |  |
| 231 | `describe_merge` | def | 58 | 1/38 | The sentence that names a `merge_standing` code's cause and the shards/files it concerns (pure). | 1/0/0 |  |
| 294 | `build_plan` | def | 29 | 1/11 | The plan document for ``targets``: | 2/0/0 |  |
| 325 | `matrix_json` | def | 3 | 1/2 | The GitHub matrix for a plan: | 2/0/0 |  |
| 330 | `shard_record` | def | 26 | 2/2 | What one Action run writes so a merge can verify and sum it. | 2/0/0 |  |
| 358 | `summarize` | def | 15 | 1/4 | The primitive summary `merge_standing` decides on, read from a validated record. | 1/6/0 |  |
| 375 | `_dict_sum` | def | 2 | 2/2 |  | 13/0/0 |  |
| 379 | `merge_reports` | def | 89 | 30/30 | The one report the unsharded run would have written, from the shards' reports (in shard order). | 1/0/4 |  |
| 470 | `read_json` | def | 6 | 1/5 | Decode a JSON file; | 2/0/0 |  |
| 478 | `environment_commit` | def | 9 | 6/7 | The commit a run measures: | 2/0/0 |  |

### `Wesker/subsumption.py` (67 lines; statements 11, covered 100%)

_Empirical mutant redundancy — manage cost by duplication, not by sampling (issue #25)._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 30 | `redundancy_groups` | def | 27 | 8/8 | Mutants the CURRENT suite cannot tell apart, grouped; | 3/0/12 |  |
| 59 | `distinct_obligations` | def | 9 | 2/2 | The honest count of distinct things a reader must act on. | 3/0/6 |  |

### `Wesker/swap_plan.py` (72 lines; statements 12, covered 100%)

_Argument-order questions at one call site:_

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 27 | `swap_pairs` | def | 8 | 2/2 | Every pair of positional-argument indices at a call site, in canonical order (pure — pinned). | 1/0/10 |  |
| 37 | `swap_plan` | def | 24 | 4/4 | (pairs ASKED, count WITHHELD) at one call site under a hard budget (pure — pinned). | 3/0/14 |  |
| 63 | `swap_label` | def | 10 | 4/4 | The dimension label for transposing positional arguments ``i`` and ``j`` (pure — pinned). | 3/0/11 |  |

### `Wesker/tce.py` (254 lines; statements 65, covered 88%)

_Trivial Compiler Equivalence — sound, execution-free detection of equivalent mutants._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 62 | `equivalence_class` | def | 22 | 6/6 | KNOWABILITY §10's class of one equivalence record, read off its warrant (B-classes, pure — pinned). | 5/0/6 |  |
| 91 | `_op_key` | def | 21 | 2/2 | One instruction reduced to what the interpreter will DO with it. | 1/0/0 |  |
| 114 | `_const_key` | def | 40 | 16/20 | A constant reduced to a stable, typed, STRUCTURAL identity — never ``repr()`` (#24). | 3/0/0 |  |
| 156 | `_code_key` | def | 24 | 2/2 | A code object reduced to its behaviour: | 5/0/0 |  |
| 182 | `code_identical` | def | 7 | 2/2 | Whether two code objects are indistinguishable to the interpreter. | 1/0/0 |  |
| 191 | `bytecode_equivalent` | def | 23 | 7/7 | True when two sources compile to indistinguishable code — a PROVEN equivalence. | 1/0/25 |  |
| 216 | `compute_node_key` | def | 13 | 5/7 | Precompute the TCE code key for an AST node (#41). | 2/0/2 |  |
| 231 | `nodes_equivalent` | def | 24 | 7/9 | :func:`bytecode_equivalent` over two AST nodes — the engine-facing adapter. | 2/0/5 |  |

### `Wesker/trace_cache.py` (428 lines; statements 130, covered 95%)

_The session baseline, PERSISTED — because it is a measurement of a constant._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 83 | `_sha` | def | 4 | 2/2 |  | 2/4/0 |  |
| 89 | `test_fingerprint` | def | 72 | 26/28 | A test's identity BY CONTENT — its source AND its parametrization, else its dotted name. | 4/2/7 |  |
| 163 | `targets_fingerprint` | def | 37 | 11/11 | The target files' CANONICAL PATH and CONTENT. | 2/0/11 |  |
| 202 | `_path` | def | 2 | 2/2 |  | 2/8/10 |  |
| 206 | `_load_valid_blob` | def | 30 | 11/13 | Read the trace cache and return its blob ONLY if version / engine / targets / budgets / regime all match — else None ... | 3/0/0 |  |
| 238 | `load` | def | 17 | 6/6 | `{test_fingerprint: | 3/15/3 |  |
| 257 | `save` | def | 54 | 16/18 | Write the baseline. | 2/1/22 |  |
| 321 | `observed_function_reach` | def | 50 | 21/22 | Prior per-TestId reach for ONE function; | 0/2/7 | Detective-only |
| 373 | `load_outcomes` | def | 27 | 5/5 | Outcome facts plus their TestId→content-fingerprint identity from the SECOND pass. | 1/0/5 |  |
| 402 | `load_outcome_status` | def | 21 | 8/8 | Each observed TestId's TYPED baseline outcome (#17), from the same validated blob. | 1/0/0 |  |
| 425 | `_engine_version` | def | 4 | 3/3 |  | 2/1/0 |  |

### `Wesker/trace_evidence.py` (345 lines; statements 81, covered 100%)

_Outcome-qualified per-TestId baseline evidence — the proof ledger (#17)._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 52 | `item_run_status` | def | 40 | 14/14 | pytest's terminal category for ONE run of a live item, read off its phase reports (#17, pure — pinned). | 2/0/10 |  |
| 94 | `baseline_outcome` | def | 37 | 12/12 | The typed baseline outcome of ONE test on the UNMUTATED program (#17, pure — pinned). | 6/4/21 |  |
| 133 | `reach_qualification` | def | 39 | 3/3 | The reach-completeness code of ONE traced test (#17, pure — pinned). | 2/0/13 |  |
| 174 | `trace_admissibility` | def | 64 | 18/18 | Whether a baseline observation may discharge a proof obligation (#17/#20, pure — pinned). | 1/0/33 |  |
| 241 | `TraceEvidence` | class | 44 | 14/14 | One test item's baseline observation, outcome-qualified (#17). | 5/4/0 |  |
| 282 | `TraceEvidence.admissible` | method | 3 | 2/2 | Whether this observation may discharge a statement OR arc obligation. | 6/25/25 |  |
| 287 | `build_trace_ledger` | def | 59 | 15/15 | The per-TestId ledger over every item with observed line coverage (#17). | 2/0/8 |  |

### `Wesker/verification_manifest.py` (43 lines; statements 16, covered 0%)

_Emit the collection's node-ID basis to JSON, for a SUBPROCESS verification run (#58)._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 23 | `pytest_collection_modifyitems` | def | 21 | 0/12 | At collection finish, dump the runner's node-ID basis for the parent to freeze on (#58). | 0/0/0 | framework-hook |

### `Wesker/write_authority.py` (591 lines; statements 228, covered 52%)

_Write authority — where a test run under a mutant may change the filesystem (Detective #105)._

| line | symbol | kind | len | cov | purpose (docstring) | refs prod/Det/tests | flag |
|---|---|---|---|---|---|---|---|
| 63 | `write_authority_disposition` | def | 47 | 13/13 | Whether ONE filesystem effect of a test run lies inside its write authority (#105, pure — pinned). | 1/0/5 |  |
| 112 | `WriteOutsideAuthority` | class | 8 | 1/1 | A test run under a mutant tried to change the filesystem outside its write authority (#105). | 4/0/13 |  |
| 122 | `SpeculativeEffectRefused` | class | 7 | 1/1 | Code the pair ran on an input it INVENTED tried an effect the measuring process cannot undo (W#29). | 4/0/3 |  |
| 180 | `_is_path` | def | 2 | 1/2 |  | 2/0/0 |  |
| 184 | `_optional` | def | 2 | 1/2 |  | 9/0/0 |  |
| 188 | `_open_effect` | def | 18 | 1/13 | The effect of an ``open`` event: | 1/0/0 |  |
| 208 | `_effects` | def | 25 | 1/16 | ``(effect, raw path, dir_fd, follow)`` for each path an audited operation changes. | 1/0/0 |  |
| 235 | `_fd_directory` | def | 15 | 1/9 | The path a directory descriptor names, or None where the platform cannot say. | 1/0/0 |  |
| 252 | `_place` | def | 22 | 1/19 | ``raw`` as an absolute, resolved path; | 1/0/0 |  |
| 279 | `_temp_root` | def | 6 | 6/6 |  | 2/0/0 |  |
| 287 | `_device_roots` | def | 2 | 2/2 |  | 1/0/0 |  |
| 310 | `_contains` | def | 2 | 2/2 |  | 2/0/0 |  |
| 314 | `_created_ancestors` | def | 11 | 1/10 | The freshly created entries that are ``path`` or contain it — a walk of its parents. | 1/0/0 |  |
| 327 | `_concerns` | def | 9 | 1/7 | Whether the hook has anything to do for this audited event. | 1/0/0 |  |
| 338 | `_effect_standing` | def | 32 | 1/7 | The disposition of ONE effect and the path it lands on (`write_authority_disposition`). | 1/0/0 |  |
| 372 | `_settle` | def | 18 | 1/9 | Settle ONE effect and return its disposition: | 2/1/0 |  |
| 392 | `_judge` | def | 11 | 1/8 | Settle each effect of one audited operation. | 1/0/0 |  |
| 405 | `_hook` | def | 17 | 1/14 |  | 15/0/0 |  |
| 424 | `install` | def | 17 | 8/9 | Install the audit hook once per process. | 7/10/4 |  |
| 443 | `current_roots` | def | 3 | 2/2 | The roots declared right now — what an isolated worker this process spawns inherits. | 3/0/0 |  |
| 449 | `declared_roots` | def | 10 | 7/7 | Declare the running session's write roots — its pytest basetemp — for the duration. | 4/13/5 |  |
| 462 | `contain_writes` | class | 57 | 17/19 | Arm the write authority for ONE test run against a mutant; | 6/0/23 |  |
| 487 | `contain_writes.__init__` | method | 19 | 7/9 |  |  |  |
| 507 | `contain_writes.__enter__` | method | 6 | 5/5 |  |  |  |
| 514 | `contain_writes.__exit__` | method | 5 | 4/4 |  |  |  |
| 521 | `contain_speculation` | class | 31 | 12/12 | Refuse the process effects in `_PROCESS_EFFECTS` while code the pair runs on inputs it INVENTED executes; | 3/0/3 |  |
| 539 | `contain_speculation.__init__` | method | 4 | 4/4 |  |  |  |
| 544 | `contain_speculation.__enter__` | method | 4 | 4/4 |  |  |  |
| 549 | `contain_speculation.__exit__` | method | 3 | 3/3 |  |  |  |
| 554 | `session_write_roots` | def | 38 | 8/11 | The write roots a pytest session's regime declares: | 4/0/5 |  |

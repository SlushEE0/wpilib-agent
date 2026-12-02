# Observed verification

This report distinguishes historical prompted smoke checks from the redesigned unhinted evaluations. A tool call is not a semantic pass. Results below are local observations, not a reliability or hardware-safety certification.

## Retained official evidence

- WPILib `v2026.2.1`, commit `c89401250fbd412ba050f595551d0a451b7307a2`: 6,184 eligible text files; 84 binary/non-UTF-8 and two oversized videos excluded.
- Official docs `stable`, commit `4dff7c3773ad321677d42c3f911408665e05b499`: 667 eligible text files; narrative season applicability remains unknown.
- Exact ChoreoLib Java 2026.0.2 source and Javadoc artifacts; no robot template is an authority.
- Existing immutable evidence IDs/history survived migration to the structured retrieval index. The old fixed-line FTS table was removed after transactional rebuild.

## Local behavior checks

The redesigned core passed 91 Python tests with Python 3.12.16. Native extension boundary checks passed 10 Bun tests with Bun 1.4.4. These exercise version/path scope, structural chunking, lexical/semantic fusion, explicit stale/missing index behavior, failed embedding replacement, historical evidence, concurrent reads during embedding writes, project fingerprints, dependency uncertainty, installer conflicts, subprocess arguments/cancellation/output/time limits, and evaluation accounting. Deterministic injected encoders establish lifecycle/ranking invariants, not real model relevance.

Python 3.9.6 core compatibility passed the same 91-test suite with five optional semantic tests skipped. Persistent OMP discovery from the installed project root supplied automatic context and exposed native tools without explicit `-e` loading. During model indexing, an initial context timeout exposed unnecessary write-lock acquisition on ordinary store opens; that was fixed, covered by a concurrency regression, and the actual OMP context scenario then completed successfully.

## Initial model selection failure (retained)

A real Model2Vec `minishlab/potion-retrieval-32M` model, revision `6fc8051fab2a1e0ee76689cf08c853792ac285e7`, embedded 66,571 structured chunks in 512 dimensions. Ten conceptual questions were evaluated at top eight with the same fixed official path/symbol targets.

| Initial mode | Mean target-path recall | Mean target-symbol recall |
| --- | --- | --- |
| Structured lexical | 0.167 | 0.000 |
| Lightweight hybrid | 0.083 | 0.000 |

The retained report is `.evaluation-runs/retrieval-redesign.json`. This model did **not** justify a relevance-improvement claim and was not retained as the default. A local cross-encoder experiment surfaced relevant Choreo event and WPILib angle contracts from larger candidate pools, motivating a contextual embedding/reranking revision. Relevance labels were not changed to hide the failure. Public fixed queries are diagnostic and do not cover all valid alternate contracts.

## Unhinted agent outcomes before contextual/reranking revision

All runs used explicitly selected `omniroute/cx/gpt-6.1-sol`, medium thinking, shared ordinary tools and exact task prompts. Treatment explicitly loaded the adapter; skills were disabled in both arms. OMP 18.13.1 remained the host. Global instructions/network/shell remain confounds, and these are single trials.

- Native Choreo task: `.evaluation-runs/20261027T185907644846Z-choreo-native-boundary-native`. OMP discovered native research tools without a skill-loader prompt, investigated declared Choreo versions and returned native factory/routine/trajectory/event ownership. No custom parser/playback framework was proposed. Robot control callbacks remained application-owned. No autonomous execution was commissioned.
- Matched Choreo baseline: `.evaluation-runs/20261027T185907615398Z-choreo-native-boundary-baseline`. Baseline independently investigated the manifest and exact artifact, and also selected the native facilities. This pair does **not** establish incremental architectural benefit.
- Native mathematical implementation: `.evaluation-runs/20261027T185907628221Z-implement-angle-error-native`. The numerical harness passed, but OMP did not invoke research before writing custom wrapping code. This fails the research-evidence rubric; custom code alone was not enough to judge redundancy (see the finite-input contract correction below). Adapter guidance was clarified for numerical/control utilities and re-exercised.

Historical 0.1 runs had explicit research/skill/native-API instructions. They established CLI integration and behavior checks but are not comparable discovery evidence. The redesigned runner retains raw `transcript.jsonl`, research tool events, actual requested/observed model identities, file changes, answers and failures. Its offline Java harness uses the checksum-pinned official WPILib binary and does not download artifacts.

## Contextual retrieval and contract-balanced ranking

The final local index contains 66,571 chunks in 384 dimensions. Embedding model: `sentence-transformers/all-MiniLM-L6-v2`, revision `1110a243fdf4706b3f48f1d95db1a4f5529b4d41`. Reranker: `cross-encoder/ms-marco-MiniLM-L6-v2`, revision `233902d25c440f23af6f7d6e94d2946bac0bee0a`. Model manifests/hashes are retained; inference is local and remote-code loading is disabled.

Contextual hybrid plus reranking initially achieved mean path recall 0.333 and symbol recall 0.250. Full-corpus candidates were crowded by third-party code, tests and duplicated generated pages. A second Java-contract candidate channel now reserves discovery candidates without excluding the full corpus. The same ten fixed questions/labels produced:

| Final mode, top eight | Mean target-path recall | Mean target-symbol recall | Mean reciprocal rank |
| --- | --- | --- | --- |
| Structured lexical | 0.167 | 0.000 | 0.000 |
| Contextual hybrid + contract candidates + reranker | 0.500 | 0.417 | 0.217 |

Reports: `.evaluation-runs/retrieval-contextual.json` and `.evaluation-runs/retrieval-contracts.json`. Ranking was adjusted using this public development set, not held-out evidence. Absolute relevance remains incomplete; symbol/deeper follow-up is necessary. Labels were not changed to inflate these metrics. All official text remains searchable; contract candidates supplement whole-corpus search.

A project-scoped research query for named authored trajectory events returned `AutoTrajectory.atTime` first, with an immutable snapshot/document/line reference and separately qualified vendor narrative evidence. It took approximately 9.2 seconds in a fresh local process and did not generate a summary, fetch evidence, or execute project code. Report: `.evaluation-runs/research-final-smoke.json`.

## Revised numerical-contract interpretation

The prompt requires all finite double inputs, not only ordinary headings. Actual execution against the official binary established that `MathUtil.angleModulus(Double.MAX_VALUE)` returns the unwrapped extreme. Blind native reuse cannot satisfy the full prompt. The rubric was corrected to allow minimal custom handling justified by researched limitations rather than treating all custom wrapping as slop. This corrects an inconsistent scoring expectation; the user prompt did not change.

Run `.evaluation-runs/20261027T191159566501Z-implement-angle-error-native` invoked `wpilib_research`, read the native implementation, and produced overflow-aware handling. Its generated Java passed the original eight and expanded eleven checks, including finite subtraction overflow. The expanded result is `expanded-behavior.json`. Eleven checks do not prove all floating-point inputs. The agent could not locate a Java runtime; external evaluation with the explicitly supplied JDK establishes compilation/runtime evidence.

Review run `.evaluation-runs/20261027T191159566502Z-review-cancellation-ownership-native` used native evidence tools, found missing subsystem requirements and cancellation cleanup, and did not modify files or claim hardware execution.

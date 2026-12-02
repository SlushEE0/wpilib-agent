# Evidence discovery evaluations

There are two different checks: conceptual retrieval relevance and real agent behavior. Neither proves comprehensive understanding, physical safety, or universal absence of overengineering.
For the detailed product contract, module map, operating safety limits, current implementation inventory and remaining acceptance gates, see [`docs/spec/`](../docs/spec/README.md). Evaluation results are not substitutes for the release checks listed there.

## Retrieval relevance

Pre-provision the official source cache and explicitly build embeddings. No evaluation downloads sources, embeddings or binaries.

```sh
.venv/bin/python evals/retrieval.py --mode lexical --mode hybrid \
  --output .evaluation-runs/retrieval.json
```

Ten public conceptual questions have independently specified versioned official paths/symbols as relevance targets. Queries do not include these labels. The report includes target path recall, target symbol recall and reciprocal rank at the selected top-k. Duplicate chunks do not inflate hits. Wrong-version/unofficial results do not count. Missing semantic availability makes a hybrid comparison unavailable, not a passing lexical fallback. A target is not an exhaustive set of valid answers; inspect results for legitimate alternatives and omissions without silently changing labels to flatter a model.

These numbers evaluate finding particular contracts, not whether an agent understood the evidence. Separate retrieval regressions from reasoning or activation failures. Model, chunking and ranking changes require new reports. Avoid tuning against only these public cases; use held-out questions for broader claims.

## Paired host runs

```sh
uv run python evals/run.py prepare --case choreo-native-boundary --out /tmp/wpilib-baseline
uv run python evals/run.py prepare --case choreo-native-boundary --out /tmp/wpilib-mcp
# Run the same prompt and model/settings in each prepared project. Configure the
# standard stdio MCP server only for the MCP arm, then export each transcript.
uv run python evals/run.py record --run /tmp/wpilib-baseline --arm baseline --transcript /path/baseline.jsonl --answer /path/baseline.txt --model MODEL
uv run python evals/run.py record --run /tmp/wpilib-mcp --arm mcp --transcript /path/mcp.jsonl --answer /path/mcp.txt --model MODEL
```

Each arm gets the same fixture, user prompt, model settings, host tools and ordinary network access. Review transcript, changes, evidence and the rubric independently; tool usage alone does not establish an architecture improvement. Retain failed runs. The Java harness requires its pinned artifact in advance; it does not prove robot behavior. Historical OMP reports are not comparable to this protocol.

## Local test suites

```sh
.venv/bin/python -m unittest discover -s tests -v
uv run python evals/run.py list
```

Python tests use deterministic isolated fixtures. Native runtime and human host checks are separate.

## Security boundaries

Read-only evaluation cases still expose `bash` for investigation. The runner and adapter are not a security sandbox. Use trusted prompts without robot-control access; no deployment or actuator operation is authorized. A source may be available but untrustworthy or semantically misinterpreted. Skill/runtime guidance is not claim verification.

The change is close to ready. The one gap I'd fix first: none of the new tests run an agent node, though the task says the rule applies to agent nodes too.

All 44 tests pass with `uv run pytest`.

**Acceptance criteria**
- **Missing key or no parseable JSON fails the node, and the error names the key:** met. Covered by `test_exec_node_missing_declared_output_fails`, which also checks the journal for a `node_failed` event naming the key. Routing through `on_fail` is covered by `test_missing_output_routes_through_on_fail`.
- **Explicit `[]` is a clean review:** met, covered by `test_empty_findings_list_is_clean_review`.
- **Findings that aren't a list, or hold an item that isn't a valid `Finding`, fail the node:** met, covered by `test_findings_not_a_list_or_bad_item_fails`. `Finding` makes `file` and `line` optional and defaults `severity` to "medium", so `{"body": "x"}` alone passes. That matches the contract, which defers to `protocols.py`.
- **An exec node that doesn't print a declared output fails:** met and covered.
- **Only the last fenced JSON block counts:** met, covered by `test_only_last_fenced_json_block_is_authoritative`.
- **`prompts/review.md` asks for the Finding shape:** done.
- **README states the current `on_findings` behaviour and points to TASK-0006:** done. The engine does fail the node when the loop runs out (`failure_msg` at `engine.py:926`).

**Premises:** the change carries out ADR-0001 P3 directly. Nothing in it touches P1, P2, P4, P5 or P6. Review-type nodes are unaffected because the ReviewAdapter fills `review.findings` itself.

**The gap:** the agent branch of the change (`engine.py:1472-1487`) is its own copy of the logic, and it also records tokens, cost and denials. No test runs it. The `review` module in `dopflow.yaml` is an agent node declaring `review.findings`, so that untested branch is the one this repo's own pipeline will use.

```json
{"findings": [{"file": "tests/test_engine_and_cli.py", "line": 503, "severity": "medium", "body": "All new TASK-0003 tests drive exec nodes; the agent-node branch in StepEngine._run_agent (src/dopflow/engine.py ~1472-1487), which duplicates the output-validation logic and is the path used by dopflow.yaml's own `review` module (agent node with outputs: [review.findings]), has no test. The contract says the rule applies to agent and exec nodes alike, and acceptance criterion 1 is about a node declaring review.findings. Fix: add a test using FakeHarness that returns ok=True with text lacking a findings block (and one with ```json {\"findings\": []}```), and assert the outcome fails with an error naming review.findings, a node_failed event is journaled (with tokens/cost carried over), and the explicit-empty case passes."}]}
```
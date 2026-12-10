"""AI improver (T12): failure clusters -> LLM proposals -> eval-gated, human-applied fixes.

`analyze` clusters an eval report's failures, `propose` asks the LLM for prompt edits
and rule patches and measures each against the labeled set, and `commands` writes
`reports/proposals/<id>.json` and applies one only on `triage improve --apply <id>`.
"""

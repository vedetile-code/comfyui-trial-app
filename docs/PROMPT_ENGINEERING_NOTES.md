# Why the master prompt looks like this

- **Platform switch first.** Lovable cannot host Python/ComfyUI; telling it up front prevents a confident but useless rewrite.
- **Invariants before tasks.** Models "improve" away constraints. Listing them as non-negotiable cuts that drift.
- **Phased with stop points.** One giant ask gets a shallow answer. Each phase has an output contract.
- **Audit before code.** Forces evidence (file, line, exploit) instead of generic advice.
- **Ban vague verbs.** "Improve", "optimize", "robust" get rejected unless tied to a file and a change.
- **Unverified escape hatch.** Permission to say "unverified" reduces invented flags and model tags. Real example: the `:agent` Ollama tags in the original spec do not exist.
- **Humor budget.** One joke per phase keeps tone human without leaking into code or findings.
- **Self-check list.** A cheap, silent pre-answer review catches broken imports and weakened guardrails.

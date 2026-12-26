# Engineering workflow

Keep the current Matt Pocock skills, which are not part of this repository. Adopt techniques where they solve a demonstrated problem.

| Workflow | Decision | When to revisit |
|---|---|---|
| **Andrej Karpathy: [autoresearch](https://github.com/karpathy/autoresearch)** | Use bounded, one-variable OCR experiments with the [existing evaluation harness](../README.md). | Expand the experiment loop when it produces reproducible results that inform an engineering decision. |
| **Andrej Karpathy: [LLM Wiki](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f)** | Defer. Keep measured results in evaluation reports, decisions in ADRs, and domain terms in the glossary. A second summary can drift or overstate what the corpus proves. | Write one cited synthesis page when people repeatedly reconstruct the same decision across several sources. |
| **[gstack](https://github.com/garrytan/gstack)** | Defer installation. Pilot its report-only QA workflow (`qa-only`) against a local or staging build once the admin UI supports sign-in, upload, progress, preview, and download. | Keep it if it finds actionable failures the existing checks miss. Turn confirmed failures into regression tests. |
| **[pstack](https://github.com/cursor/plugins/tree/main/pstack)** | Keep the existing design, TDD, debugging, and review skills. Avoid duplicating their workflows. | Revisit for a teammate using Cursor or when a specific pstack skill fills a documented gap. Use the same repository checks across tools. |

## Run an OCR experiment

1. Write the hypothesis, single change, baseline configuration, target metric, and regression checks before evaluating the candidate.
2. Verify the corpus and model pins. Run the baseline and candidate under the same hardware and settings apart from the proposed change. Record quality and latency for both.
3. Record the commands, measured results, limitations, and keep-or-reject decision, including unsuccessful trials. Check reading-order accuracy together with anchor coverage, so missing content cannot count as an improvement.
4. Before changing a default, reproduce the improvement on separately annotated pages held out from tuning and confirm Arabic fidelity, tables, formulas, blank-page handling, and latency meet the acceptance criteria. Phase 0 findings are evidence for the production adapter; run that adapter's checks before treating them as production validation.

The [first trial](../results/reading-order/layout-deformation.md) investigates the two-column reading-order failure recorded in [ADR 0002](../../docs/adr/0002-phase-0-engine-overlay-choice.md).

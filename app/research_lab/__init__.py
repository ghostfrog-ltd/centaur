"""Research Lab: self-running, lockbox-judged strategy search (research-only).

The lab searches simple long-only bar rules over stored history, judges them
with walk-forward folds plus a multiple-testing-adjusted significance bar, and
tests survivors exactly once on a held-back "lockbox" window the search never
saw. Survivors become *shadow candidates* tracked on data that arrives after
their lockbox test.

Safety boundary: the lab never enables `strategy_variant_definitions`, never
writes `strategy_promotions`, never creates proposals or orders and is not
called from the trading heartbeat. Paper still needs an exact enabled variant
plus manual approval (CONSTRAINTS.md, Paper Authority). See
docs/RESEARCH_TOOLING.md ("Research Lab") and docs/DECISION_LOG.md 2026-11-28.
"""

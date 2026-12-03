# Golden-set eval results

One row per `agent-app grade` run, appended by the command itself; the eval
workflow commits the row it produced. Rates are over the runs that had a
verdict: the judge columns are blank on a `--nojudge` run, and citation only
counts runs whose case names a metric. Thresholds: SQL >= 90%, answer >= 85%,
hallucination <= 5%, citation >= 70%, p95 <= 15s.

| Date (UTC) | Agent | SQL writer | Judge | Cases | Runs | Errors | SQL accuracy | Answer accuracy | Hallucination | Citation | p95 (s) | Note |
| :--- | :--- | :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |
| 2026-10-10 00:04 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | off | G07-monthly-channel-volume | 1 | 0 | 100.0% |  |  | 100.0% | 9.1 | a one-case smoke run, before citation was redefined (see PR #2) |
| 2026-10-10 02:31 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | all | 35 | 0 | 97.1% | 97.1% | 5.7% | 79.3% | 18.1 | first full run after the knowledge base (run 38016675397); hallucination and p95 gates failed, judge self-graded; recorded by hand because the workflow skipped the record step on failure |
| 2026-10-10 03:55 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | all | 62 | 0 | 95.2% | 95.2% | 1.6% | 94.0% | 12.7 | self-graded judge, fast path off; baseline after PRs #4-#6 (run 38021363244); recorded by hand because the workflow's push was rejected when main moved during the run |
| 2026-10-10 04:11 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | all | 62 | 0 | 95.2% | 95.2% | 1.6% | 94.0% | 12.3 | self-graded judge, fast path on |
| 2026-10-10 04:19 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | colleague-2026-10:all | 7 | 0 | 71.4% | 71.4% | 14.3% | 50.0% | 13.4 | self-graded judge |
| 2026-10-10 04:39 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | all | 70 | 0 | 95.7% | 95.7% | 5.7% | 93.1% | 12.6 | self-graded judge, fast path on |
| 2026-10-10 06:02 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | all | 70 | 0 | 95.7% | 95.7% | 0.0% | 94.8% | 12.1 | self-graded judge |
| 2026-10-10 06:28 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | all | 70 | 0 | 97.1% | 97.1% | 0.0% | 94.8% | 13.4 | self-graded judge, fast path on |
| 2026-11-25 04:24 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | all | 70 | 0 | 95.7% | 95.7% | 4.3% | 96.6% | 15.4 | self-graded judge, fast path on |
| 2026-12-01 21:40 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | all | 70 | 0 | 97.1% | 97.1% | 0.0% | 96.6% | 12.5 | self-graded judge, fast path on |
| 2026-12-02 17:39 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | all | 70 | 0 | 95.7% | 95.7% | 0.0% | 96.6% | 12.3 | self-graded judge, fast path on, numbers blocked: 0 rewritten, 0 withheld |
| 2026-12-02 22:24 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | W01 | 2 | 0 | 100.0% | 100.0% | 0.0% | 0.0% | 11.5 | self-graded judge, fast path on, numbers blocked: 0 rewritten, 0 withheld |
| 2026-12-02 22:39 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | W01 | 2 | 0 | 100.0% | 100.0% | 0.0% | 100.0% | 12.0 | self-graded judge, fast path on, numbers blocked: 1 rewritten, 0 withheld |
| 2026-12-02 23:20 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | openai/gpt-6.2-sol | W01 | 2 | 2 | 0.0% |  |  |  |  | fast path on, numbers blocked: 0 rewritten, 0 withheld |
| 2026-12-02 23:24 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | openai/gpt-6.2-sol | W01 | 2 | 0 | 100.0% | 100.0% | 0.0% | 100.0% | 11.6 | fast path on, numbers blocked: 1 rewritten, 0 withheld |
| 2026-12-03 00:23 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | openai/gpt-6.2-sol | all | 72 | 0 | 95.8% | 95.8% | 11.1% | 100.0% | 12.8 | fast path on, numbers blocked: 0 rewritten, 0 withheld |
| 2026-12-03 00:54 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | openai/gpt-6.2-sol | all | 72 | 0 | 97.2% | 95.8% | 4.2% | 100.0% | 12.2 | fast path on, numbers blocked: 0 rewritten, 0 withheld |
| 2026-12-03 03:25 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | openai/gpt-6.2-sol | all | 74 | 6 | 79.7% | 86.8% | 11.8% | 94.8% | 15.9 | fast path on, numbers blocked: 0 rewritten, 0 withheld; not a measurement: the warehouse reached its monthly credit cap at run 49 and 13 runs had no warehouse (run 47025360250). Of the 61 that had one: 58 SQL and answer correct, 7 flagged by the judge, all 55 cited, none flagged by the number check |
| 2026-12-03 04:57 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | openai/gpt-6.2-sol | all | 74 | 0 | 95.9% | 95.9% | 2.7% | 100.0% | 12.7 | fast path on, numbers blocked: 0 rewritten, 0 withheld |
| 2026-12-03 07:25 | anthropic/claude-sonnet-5-5 | anthropic/claude-sonnet-5-5 | openai/gpt-6.2-sol | all | 74 | 0 | 95.9% | 95.9% | 6.8% | 100.0% | 12.9 | fast path on, numbers blocked: 0 rewritten, 0 withheld |

# Scripted scoreboard

Each row is one scripted run of the synthetic suite.
mean_score is the mean of the task scores, rounded to 6 decimal places.
input_tokens and output_tokens are the sums of the task counts in that run.
These means are not the ple-bench.com hidden-set band.

| name | mean_score | input_tokens | output_tokens | harness | commit |
| --- | --- | --- | --- | --- | --- |
| naive | 0.866667 | 993 | 315 | naive | def4a62cebd3f9850f94998398f72d5d80bcfefb |
| tree_search | 0.097500 | 948 | 290 | tree_search | def4a62cebd3f9850f94998398f72d5d80bcfefb |
| dual_check | 0.102500 | 993 | 315 | dual_check | def4a62cebd3f9850f94998398f72d5d80bcfefb |
| time_budget | 0.097500 | 993 | 315 | time_budget | def4a62cebd3f9850f94998398f72d5d80bcfefb |
| diagnostics | 0.000000 | 993 | 315 | diagnostics | def4a62cebd3f9850f94998398f72d5d80bcfefb |
| self_critic | 0.000000 | 993 | 315 | self_critic | def4a62cebd3f9850f94998398f72d5d80bcfefb |
| grok_hybrid | 0.916667 | 993 | 315 | grok_hybrid | def4a62cebd3f9850f94998398f72d5d80bcfefb |
| gen2_fusion | 1.000000 | 993 | 315 | gen2_fusion | def4a62cebd3f9850f94998398f72d5d80bcfefb |
| gen2_fusion-off-critic | 0.966667 | 993 | 315 | gen2_fusion | def4a62cebd3f9850f94998398f72d5d80bcfefb |

gen2_fusion mean_score 1.000000 is above grok_hybrid 0.916667.
gen2_fusion-off-critic mean_score 0.966667 is below gen2_fusion 1.000000.

## Task scores

| task | naive | tree_search | dual_check | time_budget | diagnostics | self_critic | grok_hybrid | gen2_fusion | gen2_fusion-off-critic |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| beam-hidden-deflection | 1.000000 | 0.100000 | 0.100000 | 0.100000 | 0.000000 | 0.000000 | 1.000000 | 1.000000 | 1.000000 |
| borehole-summary | 1.000000 | 0.000000 | 0.000000 | 0.100000 | 0.000000 | 0.000000 | 1.000000 | 1.000000 | 1.000000 |
| cantilever-mesh | 1.000000 | 0.100000 | 0.100000 | 0.100000 | 0.000000 | 0.000000 | 1.000000 | 1.000000 | 1.000000 |
| catalogue-valve-schedule | 1.000000 | 0.200000 | 0.200000 | 0.200000 | 0.000000 | 0.000000 | 1.000000 | 1.000000 | 1.000000 |
| clearance-false-pass | 1.000000 | 0.100000 | 0.100000 | 0.100000 | 0.000000 | 0.000000 | 1.000000 | 1.000000 | 1.000000 |
| dispatch-no-pulp | 1.000000 | 0.100000 | 0.100000 | 0.100000 | 0.000000 | 0.000000 | 1.000000 | 1.000000 | 1.000000 |
| drawing-revision-b1 | 1.000000 | 0.100000 | 0.100000 | 0.000000 | 0.000000 | 0.000000 | 1.000000 | 1.000000 | 1.000000 |
| feeder-memo | 0.000000 | 0.000000 | 0.000000 | 0.000000 | 0.000000 | 0.000000 | 1.000000 | 1.000000 | 1.000000 |
| ifc-column-schema | 1.000000 | 0.000000 | 0.100000 | 0.000000 | 0.000000 | 0.000000 | 0.000000 | 1.000000 | 1.000000 |
| mcp-boring-log | 1.000000 | 0.200000 | 0.200000 | 0.200000 | 0.000000 | 0.000000 | 1.000000 | 1.000000 | 1.000000 |
| mix-short-deadline | 1.000000 | 0.150000 | 0.150000 | 0.150000 | 0.000000 | 0.000000 | 1.000000 | 1.000000 | 1.000000 |
| package-early-stop | 0.333333 | 0.100000 | 0.100000 | 0.100000 | 0.000000 | 0.000000 | 0.333333 | 1.000000 | 0.333333 |
| pandas-peak-demand | 1.000000 | 0.150000 | 0.150000 | 0.150000 | 0.000000 | 0.000000 | 1.000000 | 1.000000 | 1.000000 |
| pdf-rebar-schedule | 1.000000 | 0.200000 | 0.200000 | 0.200000 | 0.000000 | 0.000000 | 1.000000 | 1.000000 | 1.000000 |
| pump-units | 1.000000 | 0.100000 | 0.100000 | 0.100000 | 0.000000 | 0.000000 | 1.000000 | 1.000000 | 1.000000 |
| runoff-workbook | 0.000000 | 0.000000 | 0.000000 | 0.000000 | 0.000000 | 0.000000 | 1.000000 | 1.000000 | 1.000000 |
| shaft-optim-loop | 1.000000 | 0.100000 | 0.100000 | 0.100000 | 0.000000 | 0.000000 | 1.000000 | 1.000000 | 1.000000 |
| shapely-flood-clip | 1.000000 | 0.100000 | 0.100000 | 0.100000 | 0.000000 | 0.000000 | 1.000000 | 1.000000 | 1.000000 |
| trench-cost-bound | 1.000000 | 0.100000 | 0.100000 | 0.100000 | 0.000000 | 0.000000 | 1.000000 | 1.000000 | 1.000000 |
| vessel-thickness | 1.000000 | 0.050000 | 0.050000 | 0.050000 | 0.000000 | 0.000000 | 1.000000 | 1.000000 | 1.000000 |

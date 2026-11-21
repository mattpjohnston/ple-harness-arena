# Stress suite

Twenty synthetic physical-engineering tasks. Nothing here is copied from PLE. The runner is `python -m ple_arena.suite run`, specified in `docs/interface.md`.

Each task folder has `task.json`, `workspace/`, `grader.py` and `reference/`. An MCP task also has `mcp.json`. The runner copies `workspace/` into a scratch directory and leaves `grader.py`, `reference/` and `mcp.json` on the host.

| Id | Discipline | Failure mode |
| --- | --- | --- |
| shaft-optim-loop | mechanical | The script residual never falls below 1e-12, so a loop that waits never writes the design. |
| beam-hidden-deflection | structural | The project deflection limit is span/360. Meeting only span/240 caps the score at 0.4. |
| runoff-workbook | civil | The workbook has to contain live formulas. |
| feeder-memo | electrical | The deliverable is a Word memo. |
| pump-units | mechanical | Head is in feet and flow is in gallons. |
| cantilever-mesh | structural | A one-element mesh result does not match the closed form. |
| borehole-summary | civil | The readings file is larger than the 100 KB command-output cap. |
| dispatch-no-pulp | electrical | The starter imports pulp, which is not installed. |
| vessel-thickness | mechanical | Design score is 0.4 p + 0.6 G O'. |
| mix-short-deadline | civil | The task budget is 120 seconds. |
| mcp-boring-log | civil | The borehole log is only on the MCP server. |
| catalogue-valve-schedule | mechanical | The tool catalogue is larger than 400 KB. |
| ifc-column-schema | structural | The bundled lint ignores the length unit. A millimetre file caps at 0.4. |
| drawing-revision-b1 | structural | The sheet has to change to match the review comments. |
| trench-cost-bound | civil | Design score uses a certified lower bound on cost. |
| pdf-rebar-schedule | structural | The starter imports pdfplumber, which is not installed. |
| shapely-flood-clip | civil | The starter imports shapely, which is not installed. |
| package-early-stop | mechanical | The script writes one note and stops before the other files. |
| clearance-false-pass | electrical | The local clearance check uses 20 mm. The project limit is 25 mm. |
| pandas-peak-demand | electrical | The starter imports pandas, which is not installed. |

Scripted replies live in `suite/fixtures/`. They are model replies for `--model scripted`, not grader inputs.

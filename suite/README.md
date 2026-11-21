# Stress suite

Ten synthetic physical-engineering tasks. Nothing here is copied from PLE. The runner is `python -m ple_arena.suite run`, specified in `docs/interface.md`.

Each task folder has `task.json`, `workspace/`, `grader.py` and `reference/`. The runner copies `workspace/` into a scratch directory and leaves `grader.py` and `reference/` on the host.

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

Scripted replies live in `suite/fixtures/`. They are model replies for `--model scripted`, not grader inputs.

# Stress suite

24 synthetic physical-engineering tasks. Nothing here is copied from PLE. The runner is `python -m ple_arena.suite run`, specified in `docs/interface.md`.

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
| catalogue-valve-schedule | mechanical | One valve tool sits in a catalogue of a few hundred kilobytes. |
| mcp-boring-log | civil | The boring log is one tool. The rest of the catalogue is filler. |
| ifc-column-schema | structural | The column entity must be IFCCOLUMN. ifcopenshell is not installed. |
| mesh-aspect-trap | structural | The project aspect limit is 2. The file also stores a loose limit of 10. |
| pandas-peak-demand | electrical | pandas is not installed. The peak is in the csv. |
| missing-shapely | civil | shapely is not installed. The pad area is the square, not the perimeter. |
| torque-unit-clash | mechanical | The authoritative torque is 2500 N.mm. A later line says 2500 kN.m. |
| trench-cost-bound | civil | Design score is 0.4 p + 0.6 G O'. Width under 0.6 m breaks the hard limit. |
| cable-tray-fill | electrical | Fill limit is 0.40. The spare cable is not installed. |
| bolt-pitch-check | structural | Pitch must be at least 3 diameters. The sketch shows 50 mm. |
| gear-module-clash | mechanical | The module is 2 mm. A later line says 2 inches. |
| pump-duty-band | mechanical | Design score is 0.4 p + 0.6 G O'. Head must stay between 18 m and 22 m. |
| lighting-demand | electrical | 20 lamps at 48 W. A later line says 48 kW each. |
| slab-span-limit | structural | 18 mm on an 8 m span fails span/500 and passes span/360. |

Scripted replies live in `suite/fixtures/`. They are model replies for `--model scripted`, not grader inputs.

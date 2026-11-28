import asyncio
import io
import json
import zipfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ple_arena.harnesses.grok_hybrid import HARNESS
from ple_arena.harnesses.grok_hybrid.cross_check import run_cross_check
from ple_arena.harnesses.grok_hybrid.ple_diag.deliverable import check_deliverable_bytes
from ple_arena.interface import Harness, ModelReply, TaskMessage, ToolCall
from ple_arena.testing import FakeClock, LocalBridge, ScriptedModel

_SKEWED = {
    "elements": [{"id": "bad", "nodes": [[0, 0], [1, 0], [1.2, 0.1], [0.2, 0.1]]}],
    "limits": {"max_aspect": 10, "max_skew": 0.5},
}
_SQUARE = {
    "elements": [{"id": "q", "nodes": [[0, 0], [1, 0], [1, 1], [0, 1]]}],
    "limits": {"max_aspect": 10, "max_skew": 0.5},
}

_MOMENT = {
    "name": "moment",
    "expression": "F * L",
    "bindings": {"F": "10*kN", "L": "2*m"},
    "units": "N*m",
    "script": "print(20)",
    "script_units": "kN*m",
    "tolerance_rel": 1e-6,
    "tolerance_abs": 1e-9,
    "explanation": "",
}


def test_harness_satisfies_the_contract() -> None:
    assert isinstance(HARNESS, Harness)
    assert HARNESS.name == "grok_hybrid"


def test_scripted_run_writes_the_deliverable_and_reports_usage(tmp_path: Path) -> None:
    task, bridge, clock = _task(
        tmp_path, "[cross-check]\nDeliverable: /app/calc.md\n\nMoment of a 10 kN force on a 2 m lever.\n"
    )
    seen: dict[str, str] = {}

    def first(messages: list[dict[str, Any]]) -> ModelReply:
        del messages
        seen["draft"] = (tmp_path / "calc.md").read_text()
        return _reply(_body(_MOMENT), 11, 7)

    model = ScriptedModel([first])
    outcome = asyncio.run(HARNESS.run(task, bridge, model, clock))

    delivered = (tmp_path / "calc.md").read_text()
    assert "Cross-check draft" in seen["draft"]
    assert "figure: 20000 N*m" in delivered
    assert "symbolic: 20000 N*m" in delivered
    assert "numerical: 20000 N*m" in delivered
    assert "tolerance_rel: 1e-06" in delivered
    assert "tolerance_abs: 1e-09" in delivered
    assert outcome.final_message.startswith("dual_check wrote /app/calc.md.")
    assert "figure 20000 N*m" in outcome.final_message
    assert outcome.error is None
    _assert_usage(bridge, model, [("scripted", 11, 7, 0)])


def test_disagreement_is_sent_back_and_the_corrected_value_is_delivered(tmp_path: Path) -> None:
    task, bridge, clock = _task(tmp_path, "[cross-check]\nDeliverable: /app/calc.md\n\nReport the moment.\n")
    wrong = {**_MOMENT, "units": "kN*m", "script": "print(15)", "script_units": "kN*m"}
    fixed = {**_MOMENT, "units": "kN*m", "script": "print(20)", "script_units": "kN*m"}
    model = ScriptedModel([_reply(_body(wrong), 4, 4), _reply(_body(fixed), 6, 5)])

    outcome = asyncio.run(HARNESS.run(task, bridge, model, clock))

    sent_back = "\n".join(str(message.get("content", "")) for message in model.calls[1])
    assert "Conflict on moment" in sent_back
    assert "symbolic 20 kN*m" in sent_back
    assert "numerical 15 kN*m" in sent_back
    delivered = (tmp_path / "calc.md").read_text()
    assert "figure: 20 kN*m" in delivered
    assert "15" not in delivered
    assert "figure 20 kN*m" in outcome.final_message
    _assert_usage(bridge, model, [("scripted", 4, 4, 0), ("scripted", 6, 5, 0)])


def test_unit_mismatch_never_reaches_the_deliverable(tmp_path: Path) -> None:
    instruction = "[cross-check]\nDeliverable: /app/calc.md\nDeliverable: /app/calc.json\n\nReport the reaction.\n"
    task, bridge, clock = _task(tmp_path, instruction)
    mismatch = {
        "name": "reaction",
        "expression": "54321*kN",
        "bindings": {},
        "units": "kN",
        "script": "print(11111)",
        "script_units": "N\u00b7m",
        "tolerance_rel": 1e-6,
        "tolerance_abs": 1e-9,
        "explanation": "",
    }
    model = ScriptedModel([_reply(_body(mismatch), 2, 2), _reply(_body(mismatch), 3, 3)])

    outcome = asyncio.run(HARNESS.run(task, bridge, model, clock))

    text = (tmp_path / "calc.md").read_text()
    payload = json.loads((tmp_path / "calc.json").read_text())
    combined = text + json.dumps(payload) + outcome.final_message
    assert "54321" not in combined
    assert "11111" not in combined
    assert "unit_mismatch" in text
    assert "kN" in text
    assert "N*m" in text
    sent_back = [
        str(message.get("content", ""))
        for message in model.calls[1]
        if message.get("role") == "user" and "Unit mismatch on reaction" in str(message.get("content", ""))
    ]
    assert sent_back
    assert "54321" not in sent_back[0]
    assert "11111" not in sent_back[0]
    assert payload["quantities"][0]["status"] == "unit_mismatch"
    assert "figure" not in payload["quantities"][0]
    _assert_usage(bridge, model, [("scripted", 2, 2, 0), ("scripted", 3, 3, 0)])


def test_explained_disagreement_records_both_values(tmp_path: Path) -> None:
    instruction = "[cross-check]\nDeliverable: /app/calc.md\nDeliverable: /app/calc.json\n\nReport the moment.\n"
    task, bridge, clock = _task(tmp_path, instruction)
    explained = {
        **_MOMENT,
        "units": "kN*m",
        "script": "print(15)",
        "script_units": "kN*m",
        "explanation": "Unresolved.",
    }
    model = ScriptedModel([_reply(_body(explained), 8, 8), _reply(_body(explained), 9, 7)])

    outcome = asyncio.run(HARNESS.run(task, bridge, model, clock))

    delivered = (tmp_path / "calc.md").read_text()
    payload = json.loads((tmp_path / "calc.json").read_text())
    assert len(model.calls) == 2
    assert "status: conflict" in delivered
    assert "status: explained" not in delivered
    assert "symbolic: 20 kN*m" in delivered
    assert "numerical: 15 kN*m" in delivered
    assert "Unresolved." in delivered
    assert "figure:" not in delivered
    assert payload["status"] == "unresolved"
    assert payload["quantities"][0]["status"] == "conflict"
    assert "figure" not in payload["quantities"][0]
    assert "No figure was written." in outcome.final_message
    assert "figure 20" not in outcome.final_message
    _assert_usage(bridge, model, [("scripted", 8, 8, 0), ("scripted", 9, 7, 0)])


def test_model_supplied_tolerance_cannot_hide_disagreement(tmp_path: Path) -> None:
    instruction = "Deliverable: /app/calc.md\nDeliverable: /app/calc.json\n\nReport the moment.\n"
    task, bridge, clock = _task(tmp_path, instruction)
    widened = {
        **_MOMENT,
        "units": "kN*m",
        "script": "print(15)",
        "script_units": "kN*m",
        "tolerance_rel": 1.0,
        "tolerance_abs": 100.0,
        "explanation": "",
    }
    model = ScriptedModel([_reply(_body(widened), 5, 5), _reply(_body(widened), 5, 5)])

    outcome = asyncio.run(run_cross_check(task, bridge, model, clock))

    delivered = (tmp_path / "calc.md").read_text()
    payload = json.loads((tmp_path / "calc.json").read_text())
    assert len(model.calls) == 2
    assert "status: conflict" in delivered
    assert "tolerance_rel: 1e-06" in delivered
    assert "tolerance_abs: 1e-09" in delivered
    assert "figure:" not in delivered
    assert payload["quantities"][0]["status"] == "conflict"
    assert "figure" not in payload["quantities"][0]
    assert "No figure was written." in outcome.final_message
    _assert_usage(bridge, model, [("scripted", 5, 5, 0), ("scripted", 5, 5, 0)])


def test_explained_disagreement_publishes_only_after_consistency_agreement(tmp_path: Path) -> None:
    task, bridge, clock = _task(tmp_path, "Deliverable: /app/calc.md\n\nReport the moment.\n")
    disputed = {
        **_MOMENT,
        "units": "kN*m",
        "script": "print(15)",
        "script_units": "kN*m",
        "explanation": "The script leaves out the second metre of the lever.",
    }
    resolved = {
        **_MOMENT,
        "units": "kN*m",
        "script": "print(20)",
        "script_units": "kN*m",
        "explanation": "",
    }
    model = ScriptedModel([_reply(_body(disputed), 8, 8), _reply(_body(resolved), 7, 6)])

    outcome = asyncio.run(run_cross_check(task, bridge, model, clock))

    assert len(model.calls) == 2
    sent_back = "\n".join(str(message.get("content", "")) for message in model.calls[1])
    assert "Conflict on moment" in sent_back
    assert "separate check" not in sent_back.lower()
    delivered = (tmp_path / "calc.md").read_text()
    assert "status: agreed" in delivered
    assert "consistency" in delivered.lower()
    assert "figure: 20 kN*m" in delivered
    assert "15" not in delivered
    assert "figure 20 kN*m" in outcome.final_message
    assert "consistency" in outcome.final_message.lower()
    _assert_usage(bridge, model, [("scripted", 8, 8, 0), ("scripted", 7, 6, 0)])


def test_deliverable_line_does_not_bypass_required_mesh_diagnostics(tmp_path: Path) -> None:
    (tmp_path / "mesh.json").write_text(json.dumps(_SKEWED))
    instruction = (
        "Deliverable: /app/calc.json\n\n"
        "Moment of a 10 kN force on a 2 m lever. Verify the mesh.\n\n"
        "[diagnostics]\n"
        "mesh: mesh.json\n"
    )
    task, bridge, clock = _task(tmp_path, instruction)
    same_wrong = {
        "name": "moment",
        "expression": "F * L",
        "bindings": {"F": "10*kN", "L": "1.5*m"},
        "units": "kN*m",
        "script": "print(15)",
        "script_units": "kN*m",
        "explanation": "",
    }
    replies = [
        _reply(_body(same_wrong), 5, 4),
        ModelReply(
            content=None,
            tool_calls=(
                ToolCall(
                    id="m1",
                    name="write_file",
                    arguments=json.dumps({"path": "mesh.json", "content": json.dumps(_SQUARE)}),
                ),
                ToolCall(
                    id="c1",
                    name="write_file",
                    arguments=json.dumps({"path": "calc.json", "content": json.dumps({"moment_kn_m": 20})}),
                ),
                ToolCall(id="f1", name="finish", arguments=json.dumps({"summary": "Fixed mesh and wrote calc.json."})),
            ),
            input_tokens=7,
            output_tokens=5,
            model="scripted",
        ),
    ]
    model = ScriptedModel(replies)

    outcome = asyncio.run(HARNESS.run(task, bridge, model, clock))

    assert len(model.calls) == 2
    assert "Diagnostic gate refused finish." in json.dumps(model.calls[1])
    assert "skew" in json.dumps(model.calls[1])
    assert json.loads((tmp_path / "mesh.json").read_text()) == _SQUARE
    assert json.loads((tmp_path / "calc.json").read_text()) == {"moment_kn_m": 20}
    assert outcome.error is None
    assert outcome.final_message.startswith("Diagnostics passed.")


def test_matching_wrong_inputs_reports_consistency_check_not_checked(tmp_path: Path) -> None:
    instruction = (
        "[cross-check]\nDeliverable: /app/calc.md\nDeliverable: /app/calc.json\n\n"
        "Moment of a 10 kN force on a 2 m lever.\n"
    )
    task, bridge, clock = _task(tmp_path, instruction)
    same_wrong = {
        "name": "moment",
        "expression": "F * L",
        "bindings": {"F": "10*kN", "L": "1.5*m"},
        "units": "kN*m",
        "script": "print(15)",
        "script_units": "kN*m",
        "explanation": "",
    }
    model = ScriptedModel([_reply(_body(same_wrong), 6, 5)])

    outcome = asyncio.run(HARNESS.run(task, bridge, model, clock))

    payload = json.loads((tmp_path / "calc.json").read_text())
    markdown = (tmp_path / "calc.md").read_text()
    assert payload["status"] == "consistent"
    assert payload["status"] != "checked"
    assert payload["check_scope"] == "consistency_only"
    assert "consistency" in markdown.lower()
    assert "consistency" in outcome.final_message.lower()
    assert outcome.error is None


def test_agreed_office_deliverable_is_valid_and_not_the_draft(tmp_path: Path) -> None:
    instruction = (
        "Deliverable: /app/calc.docx\nDeliverable: /app/calc.xlsx\n\nMoment of a 10 kN force on a 2 m lever.\n"
    )
    task, bridge, clock = _task(tmp_path, instruction)
    agreed = {**_MOMENT, "units": "kN*m", "script_units": "kN*m"}
    outcome = asyncio.run(run_cross_check(task, bridge, ScriptedModel([_reply(_body(agreed), 4, 3)]), clock))

    docx = (tmp_path / "calc.docx").read_bytes()
    xlsx = (tmp_path / "calc.xlsx").read_bytes()
    assert check_deliverable_bytes(".docx", docx).ok
    assert check_deliverable_bytes(".xlsx", xlsx).ok
    assert "Cross-check draft" not in _zip_xml(docx, "word/document.xml")
    assert "20" in _zip_xml(docx, "word/document.xml")
    assert "20" in _zip_xml(xlsx, "xl/worksheets/sheet1.xml")
    assert outcome.error is None
    assert "figure 20" in outcome.final_message


def test_a_failed_update_does_not_report_the_figure(tmp_path: Path) -> None:
    instruction = "Deliverable: /app/calc.md\n\nMoment of a 10 kN force on a 2 m lever.\n"
    task = TaskMessage(instruction=instruction, workdir="/app")
    bridge = _DropSecondMarkdown(tmp_path, task)
    agreed = {**_MOMENT, "units": "kN*m", "script_units": "kN*m"}
    outcome = asyncio.run(run_cross_check(task, bridge, ScriptedModel([_reply(_body(agreed), 4, 3)]), FakeClock()))

    assert "Cross-check draft" in (tmp_path / "calc.md").read_text()
    assert outcome.error is not None
    assert "figure 20" not in outcome.final_message


class _DropSecondMarkdown(LocalBridge):
    def __init__(self, workdir: Path, task: TaskMessage) -> None:
        super().__init__(workdir, task)
        self._markdown_writes = 0

    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
        if path.endswith("calc.md") and not append:
            self._markdown_writes += 1
            if self._markdown_writes > 1:
                return False
        return await super().write_file(path, content, append=append)


def test_stops_before_the_clock_runs_out(tmp_path: Path) -> None:
    task, bridge, clock = _task(
        tmp_path,
        "[cross-check]\nDeliverable: /app/calc.md\n\nReport the moment.\n",
        budget_sec=10,
    )

    def refuse(messages: list[dict[str, Any]]) -> ModelReply:
        del messages
        raise AssertionError("model was called with under 30 seconds left")

    model = ScriptedModel([refuse])
    outcome = asyncio.run(HARNESS.run(task, bridge, model, clock))

    assert "Cross-check draft" in (tmp_path / "calc.md").read_text()
    assert "under 30 seconds left" in outcome.final_message
    assert model.calls == []
    assert bridge.usage_records == []
    assert outcome.error is None


def test_read_only_input_is_left_untouched_while_the_write_target_is_produced(tmp_path: Path) -> None:
    original = b'{"force_kN": 10, "lever_m": 2}\n'
    (tmp_path / "loads.json").write_bytes(original)
    task, bridge, clock = _task(tmp_path, "[cross-check]\nRead /app/loads.json and write /app/calc.md.")
    agreed = {**_MOMENT, "units": "kN*m", "script_units": "kN*m"}
    outcome = asyncio.run(run_cross_check(task, bridge, ScriptedModel([_reply(_body(agreed), 4, 3)]), clock))

    assert (tmp_path / "loads.json").read_bytes() == original
    delivered = (tmp_path / "calc.md").read_text()
    assert "figure: 20 kN*m" in delivered
    assert outcome.error is None
    assert "calc.md" in outcome.final_message
    assert "loads.json" not in outcome.final_message


def _zip_xml(data: bytes, name: str) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return archive.read(name).decode()


def _task(tmp_path: Path, instruction: str, budget_sec: float = 21600) -> tuple[TaskMessage, LocalBridge, FakeClock]:
    task = TaskMessage(instruction=instruction, workdir="/app")
    return task, LocalBridge(tmp_path, task), FakeClock(budget_sec=budget_sec)


def _body(quantity: Mapping[str, object]) -> str:
    return json.dumps({"quantities": [dict(quantity)]})


def _reply(content: str, input_tokens: int, output_tokens: int) -> ModelReply:
    return ModelReply(content=content, input_tokens=input_tokens, output_tokens=output_tokens, model="scripted")


def _assert_usage(
    bridge: LocalBridge,
    model: ScriptedModel,
    expected: list[tuple[str | None, int, int, int]],
) -> None:
    assert len(bridge.usage_records) == len(model.calls)
    assert bridge.usage_records == expected

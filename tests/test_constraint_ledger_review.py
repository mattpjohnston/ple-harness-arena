import asyncio
import contextlib
import io
import json
import signal
import sys
import time
import warnings
import zipfile
import zlib
from pathlib import Path
from typing import Any

import pytest

from ple_arena.harnesses.constraint_ledger import HARNESS, ConstraintLedgerHarness, gates
from ple_arena.harnesses.constraint_ledger.gates import _math_functions, _timed, evaluate
from ple_arena.harnesses.constraint_ledger.gates import sympy as sympy_gate
from ple_arena.harnesses.constraint_ledger.harness import MAX_TURNS
from ple_arena.harnesses.constraint_ledger.ledger import parse_deliverables, parse_ledger
from ple_arena.harnesses.constraint_ledger.tools import openai_tool, prune_tools
from ple_arena.interface import HttpResult, Limits, McpServer, ModelReply, TaskMessage, ToolCall
from ple_arena.testing import FakeClock, LocalBridge, ScriptedModel

_PAIR = """
Compute sigma = 1000/2.
Use units of MPa.
Tolerance ±0.1 MPa.
Write /app/report.pdf and /app/notes.pdf.
"""
_ONE = """
Compute sigma = 1000/2.
Use units of MPa.
Tolerance ±0.1 MPa.
Write /app/report.pdf.
"""


def pdf_bytes(body: str) -> bytes:
    stream = body.encode("ascii")
    return (
        b"%PDF-1.4\n1 0 obj\n<< /Length "
        + str(len(stream)).encode("ascii")
        + b" >>\nstream\n"
        + stream
        + b"\nendstream\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"
    )


def task_for(instruction: str) -> TaskMessage:
    return TaskMessage(instruction=instruction, limits=Limits(agent_timeout_sec=21600))


def write_call(path: str, content: str) -> ToolCall:
    return ToolCall("w", "write_file", json.dumps({"path": path, "content": content}))


def finish_call() -> ToolCall:
    return ToolCall("f", "finish", "{}")


def scripted(*replies: ModelReply) -> ScriptedModel:
    queued = list(replies) if replies else [ModelReply(content="")]
    last = queued[-1]
    while len(queued) < MAX_TURNS:
        queued.append(last)
    return ScriptedModel(queued)


def xlsx_bytes(text: str, *, marker: bool = True) -> bytes:
    kind = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml" if marker else "text/plain"
    content_types = (
        '<?xml version="1.0"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        f'<Override PartName="/xl/workbook.xml" ContentType="{kind}"/>'
        "</Types>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("xl/workbook.xml", f"<workbook>{text}</workbook>")
    return buf.getvalue()


def docx_bytes() -> bytes:
    content_types = (
        '<?xml version="1.0"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("word/document.xml", "<document><t>hello</t></document>")
    return buf.getvalue()


def corrupt(data: bytes) -> bytes:
    flipped = bytearray(data)
    flipped[len(flipped) // 2] ^= 0xFF
    return bytes(flipped)


def test_equal_objective_overwrite_restores_the_sealed_file(tmp_path: Path) -> None:
    task = task_for(_PAIR)
    bridge = LocalBridge(tmp_path, task)
    kept = pdf_bytes("sigma = 500\nMPa\nobjective: 0.40\nKEEP\n").decode("ascii")
    changed = pdf_bytes("sigma = 500\nMPa\nobjective: 0.40\nOVERWRITE\n").decode("ascii")
    replies = (
        ModelReply(None, (write_call("/app/report.pdf", kept), write_call("/app/notes.pdf", kept))),
        ModelReply(None, (write_call("/app/notes.pdf", changed), finish_call())),
    )
    outcome = asyncio.run(HARNESS.run(task, bridge, scripted(*replies), FakeClock()))
    notes = (tmp_path / "notes.pdf").read_bytes()
    assert b"KEEP" in notes
    assert b"OVERWRITE" not in notes
    assert outcome.error is None
    assert any(line.startswith("checkpoint reject") for line in bridge.logs)


def test_missing_objective_after_seal_restores_the_sealed_file(tmp_path: Path) -> None:
    task = task_for(_ONE)
    bridge = LocalBridge(tmp_path, task)
    sealed = pdf_bytes("sigma = 500\nMPa\nobjective: 0.40\nSEALED\n").decode("ascii")
    bare = pdf_bytes("sigma = 500\nMPa\nNOOBJ\n").decode("ascii")
    replies = (
        ModelReply(None, (write_call("/app/report.pdf", sealed),)),
        ModelReply(None, (write_call("/app/report.pdf", bare), finish_call())),
    )
    outcome = asyncio.run(HARNESS.run(task, bridge, scripted(*replies), FakeClock()))
    data = (tmp_path / "report.pdf").read_bytes()
    assert b"SEALED" in data
    assert b"NOOBJ" not in data
    assert outcome.error is None
    assert "checkpoint reject objective=none" in bridge.logs


def test_failed_rollback_surfaces_an_error(tmp_path: Path) -> None:
    task = task_for(_ONE)
    bridge = _FailRestore(tmp_path, task)
    high = pdf_bytes("sigma = 500\nMPa\nobjective: 0.70\nHIGH\n").decode("ascii")
    low = pdf_bytes("sigma = 500\nMPa\nobjective: 0.20\nLOW\n").decode("ascii")
    replies = (
        ModelReply(None, (write_call("/app/report.pdf", high),)),
        ModelReply(None, (write_call("/app/report.pdf", low), finish_call())),
    )
    outcome = asyncio.run(HARNESS.run(task, bridge, scripted(*replies), FakeClock()))
    assert outcome.error == "rollback failed"


def test_corrupt_containers_fail_their_gates(tmp_path: Path) -> None:
    ten = b"%PDF-%%EOF"
    assert len(ten) == 10
    _assert_gate(tmp_path, "report.pdf", ten, "Write /app/report.pdf.", "pdf")
    _assert_gate(tmp_path, "book.xlsx", corrupt(xlsx_bytes("cell")), "Write /app/book.xlsx.", "xlsx")
    _assert_gate(tmp_path, "memo.docx", corrupt(docx_bytes()), "Write /app/memo.docx.", "docx")
    empty_ifc = b"ISO-10303-21;\nHEADER;\nENDSEC;\nEND-ISO-10303-21;\n"
    _assert_gate(tmp_path, "model.ifc", empty_ifc, "Write /app/model.ifc.", "ifc")
    assert len(empty_ifc) >= 40
    page = pdf_bytes("/Type /Page\n")
    _assert_gate(tmp_path, "report.pdf", page, "Use units of Pa.\nWrite /app/report.pdf.", "units")
    ledger = parse_ledger("Use units of Pa.\n", Limits())
    report = evaluate({"/app/report.pdf": page}, ("/app/report.pdf",), ledger, "Use units of Pa.\n")
    assert report.g == 0
    assert any(item.name == "units" and not item.passed for item in report.verdicts)
    real = evaluate(
        {"/app/report.pdf": pdf_bytes("Pa\n")},
        ("/app/report.pdf",),
        ledger,
        "Use units of Pa.\n",
    )
    assert any(item.name == "units" and item.passed for item in real.verdicts)
    good_ifc = b"ISO-10303-21;\nDATA;\n#1=IFCWALL('x');\nENDSEC;\nEND-ISO-10303-21;\n"
    ifc_report = evaluate({"/app/model.ifc": good_ifc}, ("/app/model.ifc",), parse_ledger("", Limits()), "")
    assert any(item.name == "ifc" and item.passed for item in ifc_report.verdicts)
    book = evaluate({"/app/book.xlsx": xlsx_bytes("cell")}, ("/app/book.xlsx",), parse_ledger("", Limits()), "")
    memo = evaluate({"/app/memo.docx": docx_bytes()}, ("/app/memo.docx",), parse_ledger("", Limits()), "")
    assert any(item.name == "xlsx" and item.passed for item in book.verdicts)
    assert any(item.name == "docx" and item.passed for item in memo.verdicts)


def test_scientific_notation_is_checked_and_bad_syntax_does_not_crash() -> None:
    ledger = parse_ledger("sigma = 1e-3.\nUse units of MPa.\n", Limits())
    instruction = "sigma = 1e-3.\nUse units of MPa.\n"
    wrong = evaluate(
        {"/app/report.pdf": pdf_bytes("sigma = 1\nMPa\n")},
        ("/app/report.pdf",),
        ledger,
        instruction,
    )
    right = evaluate(
        {"/app/report.pdf": pdf_bytes("sigma = 1e-3\nMPa\n")},
        ("/app/report.pdf",),
        ledger,
        instruction,
    )
    assert any(item.name == "sympy" and not item.passed for item in wrong.verdicts)
    assert any(item.name == "sympy" and item.passed for item in right.verdicts)
    broken = evaluate(
        {"/app/report.pdf": pdf_bytes("sigma = 1\n")},
        ("/app/report.pdf",),
        parse_ledger("sigma = (1+.\n", Limits()),
        "sigma = (1+.\n",
    )
    assert any(item.name == "sympy" and not item.passed and item.detail == "malformed" for item in broken.verdicts)


def test_flate_pdf_text_is_visible_to_the_gates(tmp_path: Path) -> None:
    payload = b"sigma = 500\nMPa\nobjective: 0.40\n"
    compressed = zlib.compress(payload)
    data = (
        b"%PDF-1.4\n1 0 obj\n<< /Filter /FlateDecode /Length "
        + str(len(compressed)).encode("ascii")
        + b" >>\nstream\n"
        + compressed
        + b"\nendstream\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"
    )
    assert b"MPa" not in data
    task = task_for(_ONE)
    bridge = LocalBridge(tmp_path, task)
    asyncio.run(bridge.write_file("/app/report.pdf", data))
    outcome = asyncio.run(HARNESS.run(task, bridge, scripted(ModelReply(None, (finish_call(),))), FakeClock()))
    assert outcome.error is None
    assert any(line.startswith("sealed ") for line in bridge.logs)


def test_tool_results_stay_in_later_turns_and_mcp_tools_run(tmp_path: Path) -> None:
    assert MAX_TURNS > 4
    task = TaskMessage(
        instruction="Write /app/note.md.",
        limits=Limits(agent_timeout_sec=21600),
        mcp_servers=(McpServer(name="docs", url="http://mcp.local/rpc"),),
    )
    bridge = _ToolBridge(tmp_path, task)
    model = _Recording(scripted(ModelReply(None, (ToolCall("lookup", "lookup", "{}"),)), ModelReply(content="next")))
    asyncio.run(HARNESS.run(task, bridge, model, FakeClock()))
    assert "tools/call" in bridge.methods
    assert any("found-beam" in json.dumps(call) for call in model.calls[1:])
    plain = TaskMessage(instruction="Write /app/note.md.", limits=Limits(agent_timeout_sec=21600))
    counted = scripted(ModelReply(content="ok"))
    asyncio.run(HARNESS.run(plain, LocalBridge(tmp_path / "b", plain), counted, FakeClock()))
    assert len(counted.calls) > 4


def test_bad_initialize_bytes_do_not_crash_and_sse_keeps_the_version(tmp_path: Path) -> None:
    task = TaskMessage(
        instruction="Write /app/note.md.",
        limits=Limits(agent_timeout_sec=21600),
        mcp_servers=(McpServer(name="docs", url="http://mcp.local/rpc"),),
    )
    broken = _InitBridge(tmp_path, task, b"\xff\xfe\x00 not-json")
    asyncio.run(HARNESS.run(task, broken, scripted(ModelReply(content="ok")), FakeClock()))
    sse = b'data: {"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-03-26"}}\n\n'
    versioned = _InitBridge(tmp_path / "sse", task, sse)
    asyncio.run(HARNESS.run(task, versioned, scripted(ModelReply(content="ok")), FakeClock()))
    assert versioned.listed_version == "2025-03-26"


def test_wheels_skip_links_and_dirs_and_chunk_large_files(tmp_path: Path) -> None:
    source = tmp_path / "wheels"
    source.mkdir()
    (source / "nested.whl").mkdir()
    payload = b"real-wheel"
    (source / "real.whl").write_bytes(payload)
    (source / "link.whl").symlink_to(source / "real.whl")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    task = task_for("Write /app/note.md.")
    bridge = _CountBridge(scratch, task)
    asyncio.run(
        ConstraintLedgerHarness(wheel_source=source).run(task, bridge, scripted(ModelReply(content="ok")), FakeClock())
    )
    assert (scratch / ".wheels" / "real.whl").read_bytes() == payload
    assert bridge.written.count(".wheels/real.whl") == 1
    assert ".wheels/link.whl" not in bridge.written
    assert ".wheels/nested.whl" not in bridge.written
    blocked = LocalBridge(tmp_path / "block", task)
    reply = ModelReply(None, (write_call("/app/.wheels/evil.whl", "nope"),))
    asyncio.run(HARNESS.run(task, blocked, scripted(reply), FakeClock()))
    assert not (tmp_path / "block" / ".wheels" / "evil.whl").exists()
    big_source = tmp_path / "big"
    big_source.mkdir()
    blob = b"w" * 12_000_000
    (big_source / "big.whl").write_bytes(blob)
    big_scratch = tmp_path / "big-scratch"
    big_scratch.mkdir()
    big_bridge = LocalBridge(big_scratch, task)
    asyncio.run(
        ConstraintLedgerHarness(wheel_source=big_source).run(
            task, big_bridge, scripted(ModelReply(content="ok")), FakeClock()
        )
    )
    assert (big_scratch / ".wheels" / "big.whl").read_bytes() == blob


def test_output_paths_ignore_inputs_and_a_note_can_finish(tmp_path: Path) -> None:
    instruction = "Read /app/inputs/beam.csv.\nWrite /app/out/Memo.MD.\n"
    assert parse_deliverables(instruction, "/app") == ("/app/out/Memo.MD",)
    task = TaskMessage(instruction=instruction, limits=Limits(agent_timeout_sec=21600))
    bridge = LocalBridge(tmp_path, task)
    reply = ModelReply(None, (write_call("/app/out/Memo.MD", "hello"), finish_call()))
    outcome = asyncio.run(HARNESS.run(task, bridge, scripted(reply), FakeClock()))
    assert outcome.error is None
    assert (tmp_path / "out" / "Memo.MD").read_text() == "hello"


def test_prune_keeps_small_tools_and_stays_inside_the_budget() -> None:
    huge = openai_tool("verbose", "x" * 490_000, {"type": "object", "properties": {}})
    small = openai_tool("solve", "critical", {"type": "object", "properties": {}})
    kept = prune_tools([huge, small, openai_tool("solve", "duplicate", {"type": "object"})])
    names = [tool["function"]["name"] for tool in kept]
    assert names.count("solve") == 1
    assert "solve" in names
    assert len(json.dumps(kept).encode("utf-8")) <= 500_000
    schema = {"type": "object", "properties": {"blob": {"type": "string", "description": "y" * 600_000}}}
    protected = prune_tools([openai_tool("write_file", "", schema)])
    assert any(tool["function"]["name"] == "write_file" for tool in protected)
    assert len(json.dumps(protected).encode("utf-8")) <= 500_000


def test_restore_must_match_the_saved_bytes(tmp_path: Path) -> None:
    task = task_for(_ONE)
    bridge = _LieRestore(tmp_path, task)
    high = pdf_bytes("sigma = 500\nMPa\nobjective: 0.70\nHIGH\n").decode("ascii")
    low = pdf_bytes("sigma = 500\nMPa\nobjective: 0.20\nLOW\n").decode("ascii")
    replies = (
        ModelReply(None, (write_call("/app/report.pdf", high),)),
        ModelReply(None, (write_call("/app/report.pdf", low), finish_call())),
    )
    outcome = asyncio.run(HARNESS.run(task, bridge, scripted(*replies), FakeClock()))
    assert outcome.error == "rollback failed"
    assert b"LOW" in (tmp_path / "report.pdf").read_bytes()


def test_corrupt_office_packages_score_zero(tmp_path: Path) -> None:
    sheet = _deflated_office("xl/workbook.xml", b"<workbook>cell</workbook>", "spreadsheetml")
    _assert_gate(tmp_path, "book.xlsx", _deflate_error(sheet), "Write /app/book.xlsx.", "xlsx")
    malformed = xlsx_bytes("<workbook><cell>")
    _assert_gate(tmp_path, "bad.xlsx", malformed, "Write /app/bad.xlsx.", "xlsx")
    deck = _deflated_office("ppt/presentation.xml", b"<presentation>slide</presentation>", "presentationml")
    _assert_gate(tmp_path, "deck.pptx", _deflate_error(deck), "Write /app/deck.pptx.", "pptx")
    memo = _deflated_office("word/document.xml", b"<document>hello</document>", "wordprocessingml")
    _assert_gate(tmp_path, "memo.docx", _deflate_error(memo), "Write /app/memo.docx.", "docx")
    intact = evaluate({"/app/book.xlsx": sheet}, ("/app/book.xlsx",), parse_ledger("", Limits()), "")
    assert any(item.name == "xlsx" and item.passed for item in intact.verdicts)
    good = evaluate(
        {"/app/deck.pptx": deck},
        ("/app/deck.pptx",),
        parse_ledger("", Limits()),
        "",
    )
    assert any(item.name == "pptx" and item.passed for item in good.verdicts)


def test_symbolic_equation_is_not_cut_at_the_first_number() -> None:
    instruction = "M = 0.5 * w * L\n"
    ledger = parse_ledger(instruction, Limits())
    report = evaluate(
        {"/app/report.pdf": pdf_bytes("M = 1\n")},
        ("/app/report.pdf",),
        ledger,
        instruction,
    )
    assert any(item.name == "sympy" and item.passed for item in report.verdicts)


def test_bad_write_paths_do_not_crash(tmp_path: Path) -> None:
    task = task_for("Write /app/note.md.")
    scratch = tmp_path / "work"
    scratch.mkdir()
    for path in ("", ".", "/app/a\x00.md", "/app/\ud800.md"):
        bridge = LocalBridge(scratch, task)
        raw = json.dumps({"path": path, "content": "hi"})
        reply = ModelReply(None, (ToolCall("w", "write_file", raw), finish_call()))
        outcome = asyncio.run(HARNESS.run(task, bridge, scripted(reply), FakeClock()))
        assert outcome.error == "G=0; refused done"
        assert scratch.is_dir()


def test_symlink_destinations_are_not_followed(tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("safe")
    scratch = tmp_path / "scratch"
    (scratch / "out").mkdir(parents=True)
    (scratch / "out" / "link.pdf").symlink_to(secret)
    task = task_for("Write /app/out/link.pdf.")
    bridge = LocalBridge(scratch, task)
    reply = ModelReply(None, (write_call("/app/out/link.pdf", "clobber"), finish_call()))
    asyncio.run(HARNESS.run(task, bridge, scripted(reply), FakeClock()))
    assert secret.read_text() == "safe"
    wheels = scratch / ".wheels"
    wheels.mkdir(parents=True)
    (wheels / "demo.whl").symlink_to(secret)
    source = tmp_path / "wheels"
    source.mkdir()
    (source / "demo.whl").write_bytes(b"wheel-bytes")
    asyncio.run(
        ConstraintLedgerHarness(wheel_source=source).run(task, bridge, scripted(ModelReply(content="ok")), FakeClock())
    )
    assert secret.read_text() == "safe"
    assert any(line.startswith("wheel stage failed .wheels/demo.whl") for line in bridge.logs)


def test_objectiveless_task_can_finish_and_bullets_parse(tmp_path: Path) -> None:
    assert parse_deliverables("- Write:\n- /app/note.md\n", "/app") == ("/app/note.md",)
    assert parse_deliverables("Write:\n- /app/note.md\n", "/app") == ("/app/note.md",)
    assert parse_deliverables("* Write:\n  * /app/out/Memo.md\n", "/app") == ("/app/out/Memo.md",)
    instruction = "Read /app/inputs/beam.csv.\n- Write:\n- /app/out/Memo.MD\n"
    assert parse_deliverables(instruction, "/app") == ("/app/out/Memo.MD",)
    task = TaskMessage(instruction="Write /app/note.md.", limits=Limits(agent_timeout_sec=21600))
    bridge = LocalBridge(tmp_path, task)
    replies = (
        ModelReply(None, (write_call("/app/note.md", "hello"),)),
        ModelReply(None, (finish_call(),)),
    )
    outcome = asyncio.run(HARNESS.run(task, bridge, scripted(*replies), FakeClock()))
    assert outcome.error is None
    assert "refused done" not in bridge.logs
    assert (tmp_path / "note.md").read_text() == "hello"


def test_equation_stops_before_trailing_words_and_zero_division_is_a_failure() -> None:
    trailed = "sigma = 1000/2 MPa, then keep going.\n"
    ledger = parse_ledger(trailed, Limits())
    wrong = evaluate(
        {"/app/report.pdf": pdf_bytes("sigma = 1\n")},
        ("/app/report.pdf",),
        ledger,
        trailed,
    )
    assert any(item.name == "sympy" and not item.passed for item in wrong.verdicts)
    scoped = "E_eff=0.5*E\n"
    euler = evaluate(
        {"/app/report.pdf": pdf_bytes("E_eff = 1\n")},
        ("/app/report.pdf",),
        parse_ledger(scoped, Limits()),
        scoped,
    )
    assert any(item.name == "sympy" and item.passed for item in euler.verdicts)
    for bad in ("sigma = 1//0\n", "sigma = 1%0\n"):
        report = evaluate(
            {"/app/report.pdf": pdf_bytes("sigma = 0\n")},
            ("/app/report.pdf",),
            parse_ledger(bad, Limits()),
            bad,
        )
        assert any(item.name == "sympy" and not item.passed and item.detail == "residual" for item in report.verdicts)


def test_parenthesised_equations_keep_the_whole_right_hand_side() -> None:
    assert MAX_TURNS == 32
    nested = "L = 5\nF = 100 * (L / 2)\n"
    good = evaluate(
        {"/app/report.pdf": pdf_bytes("L = 5\nF = 250\n")},
        ("/app/report.pdf",),
        parse_ledger(nested, Limits()),
        nested,
    )
    assert any(item.name == "sympy" and item.passed for item in good.verdicts)
    product = "x = 10 * (2 + 3)\n"
    right = evaluate(
        {"/app/report.pdf": pdf_bytes("x = 50\n")},
        ("/app/report.pdf",),
        parse_ledger(product, Limits()),
        product,
    )
    wrong = evaluate(
        {"/app/report.pdf": pdf_bytes("x = 10\n")},
        ("/app/report.pdf",),
        parse_ledger(product, Limits()),
        product,
    )
    assert any(item.name == "sympy" and item.passed for item in right.verdicts)
    assert any(item.name == "sympy" and not item.passed for item in wrong.verdicts)
    for bad in ("v = 1.2.3.\n", "c = 0.5 *.\n"):
        report = evaluate(
            {"/app/report.pdf": pdf_bytes("v = 1.2\nc = 0.5\n")},
            ("/app/report.pdf",),
            parse_ledger(bad, Limits()),
            bad,
        )
        assert any(item.name == "sympy" and not item.passed and item.detail == "malformed" for item in report.verdicts)


def test_power_implicit_product_and_broken_parens(tmp_path: Path) -> None:
    assert MAX_TURNS == 32
    _assert_sympy("x = 2^3\n", "x = 8\n", passed=True)
    _assert_sympy("x = 2^3\n", "x = 2\n", passed=False)
    _assert_sympy("I = 1/12 * 2 * 3^3\n", "I = 4.5\n", passed=True)
    _assert_sympy("I = 1/12 * 2 * 3^3\n", "I = 0.5\n", passed=False)
    _assert_sympy("x = 10(2+3)\n", "x = 50\n", passed=True)
    _assert_sympy("x = (2+3)(4+5)\n", "x = 45\n", passed=True)
    for bad in ("c = (0.5 *.)\n", "v = (1.2.3)\n", "x = ()\n", "x = (2+3\n", "x = 2*\n"):
        _assert_sympy(bad, "x = 1\n", passed=False, detail="malformed")
    task = task_for("x = (2+3\nWrite /app/report.pdf.")
    bridge = LocalBridge(tmp_path, task)
    reply = ModelReply(None, (write_call("/app/report.pdf", pdf_bytes("x = 5\n").decode("ascii")), finish_call()))
    outcome = asyncio.run(HARNESS.run(task, bridge, scripted(reply), FakeClock()))
    assert outcome.error is not None


def test_known_bindings_evaluate_dependents() -> None:
    _assert_sympy("b=2; h=3; A=b*h\n", "b = 2\nh = 3\nA = 6\n", passed=True)
    _assert_sympy("b=2; h=3; A=b*h\n", "b = 2\nh = 3\nA = 1\n", passed=False)
    _assert_sympy("a=5; b=a\n", "a = 5\nb = 5\n", passed=True)
    _assert_sympy("x=5; y=-x\n", "x = 5\ny = -5\n", passed=True)


def test_unary_minus_is_below_exponent(tmp_path: Path) -> None:
    for instruction in ("x=-2^2\n", "x=-2**2\n"):
        _assert_sympy(instruction, "x = -4\n", passed=True)
        _assert_sympy(instruction, "x = 4\n", passed=False)
    task = task_for("x=-2^2\nWrite /app/report.pdf.")
    right_dir = tmp_path / "right"
    right_dir.mkdir()
    right = LocalBridge(right_dir, task)
    good = ModelReply(None, (write_call("/app/report.pdf", pdf_bytes("x = -4\n").decode("ascii")), finish_call()))
    sealed = asyncio.run(HARNESS.run(right.task, right, scripted(good), FakeClock()))
    assert sealed.error is None
    wrong_dir = tmp_path / "wrong"
    wrong_dir.mkdir()
    wrong = LocalBridge(wrong_dir, right.task)
    bad = ModelReply(None, (write_call("/app/report.pdf", pdf_bytes("x = 4\n").decode("ascii")), finish_call()))
    refused = asyncio.run(HARNESS.run(wrong.task, wrong, scripted(bad), FakeClock()))
    assert refused.error is not None


def test_spaced_units_and_calls_are_not_products() -> None:
    _assert_sympy("L=5 (m)\n", "L = 5\n", passed=True)
    _assert_sympy("L=5 (m)\n", "L = 1\n", passed=False)
    _assert_sympy("m=2; L=5 (m)\n", "m = 2\nL = 5\n", passed=True)
    _assert_sympy("m=2; L=5 (m)\n", "m = 2\nL = 10\n", passed=False)
    _assert_sympy("y=cos(0)\n", "y = 1\n", passed=True)
    _assert_sympy("y=cos(0)\n", "y = 0\n", passed=False)


def test_prose_wrappers_and_attached_units_parse() -> None:
    _assert_sympy("Compute force (F=10*5).\n", "F = 50\n", passed=True)
    _assert_sympy("L=5m.\n", "L = 5\n", passed=True)
    _assert_sympy("sigma=250MPa.\n", "sigma = 250\n", passed=True)
    _assert_sympy("Set x=50:\n", "x = 50\n", passed=True)
    _assert_sympy("v=10 [m/s].\n", "v = 10\n", passed=True)


def test_parser_namespace_is_closed(tmp_path: Path) -> None:
    captured = io.StringIO()
    with contextlib.redirect_stdout(captured):
        _assert_sympy("y=print(99999)\n", "y = 1\n", passed=True, detail="none")
        for name in ("Function", "Symbol", "Poly", "LC", "FourierTransform", "E", "N", "S", "I", "Q", "O"):
            _assert_sympy(f"y={name}(2)\n", "y = 1\n", passed=True, detail="none")
        task = task_for("y=print(99999)\nz=Function(2)\nw=Symbol(2)\np=Poly(2)\nWrite /app/report.pdf.")
        bridge = LocalBridge(tmp_path, task)
        reply = ModelReply(None, (write_call("/app/report.pdf", pdf_bytes("y = 1\n").decode("ascii")), finish_call()))
        outcome = asyncio.run(HARNESS.run(task, bridge, scripted(reply), FakeClock()))
    assert captured.getvalue() == ""
    assert outcome.error is None


def test_unknown_function_stays_symbolic(tmp_path: Path) -> None:
    _assert_sympy("y=f(0)\n", "y = 7\n", passed=True, detail="none")
    _assert_sympy("y=f(0)\n", "y = 0\n", passed=True, detail="none")
    _assert_sympy("T_0=T(0)\n", "T_0 = 3\n", passed=True, detail="none")
    _assert_sympy("T_0=T(0)\n", "T_0 = 0\n", passed=True, detail="none")
    _assert_sympy("y=u(0)+5\n", "y = 9\n", passed=True, detail="none")
    _assert_sympy("y=u(0)+5\n", "y = 5\n", passed=True, detail="none")
    _assert_sympy("y=cos(0)\n", "y = 1\n", passed=True)
    _assert_sympy("y=cos(0)\n", "y = 0\n", passed=False)
    task = task_for("y=f(0)\nWrite /app/report.pdf.")
    bridge = LocalBridge(tmp_path, task)
    reply = ModelReply(None, (write_call("/app/report.pdf", pdf_bytes("y = 7\n").decode("ascii")), finish_call()))
    outcome = asyncio.run(HARNESS.run(task, bridge, scripted(reply), FakeClock()))
    assert outcome.error is None


def _finish(tmp_path: Path, instruction: str, body: str):
    tmp_path.mkdir(parents=True, exist_ok=True)
    task = task_for(instruction)
    bridge = LocalBridge(tmp_path, task)
    reply = ModelReply(None, (write_call("/app/report.pdf", pdf_bytes(body).decode("ascii")), finish_call()))
    return asyncio.run(HARNESS.run(task, bridge, scripted(reply), FakeClock()))


def test_huge_powers_are_residual_and_a_small_power_seals(tmp_path: Path) -> None:
    huge = (
        "x=10.0**400\n",
        "x=2.0**10000\n",
        "x=1e308**2\n",
        "x=10**400/3\n",
        "x=10**5000\n",
        "x=2**100000\n",
        "x=10**400\n",
        "x=2**1024\n",
        "y=exp(1000)\n",
        "x=9**9**9\n",
    )
    for instruction in huge:
        _assert_sympy(instruction, "x = 1\n", passed=False, detail="residual")
    _assert_sympy("x=(2**3)**4\n", "x = 4096\n", passed=True)
    _assert_sympy("x=2**3\n", "x = 8\n", passed=True)
    _assert_sympy("x=2**3\n", "x = 2\n", passed=False)
    assert _finish(tmp_path / "small", "x=2**3\nWrite /app/report.pdf.", "x = 8\n").error is None
    assert _finish(tmp_path / "huge", "x=10.0**400\nWrite /app/report.pdf.", "x = 1\n").error is not None


def test_distinct_unknown_calls_stay_symbolic(tmp_path: Path) -> None:
    symbolic = (
        "y=f(0)-f(1)\n",
        "dT=T(L)-T(0)\n",
        "y=f(2)/f(1)\n",
        "y=P(2)/P(1)\n",
        "y=(y(2)-y(1))/(2-1)\n",
        "y=1/(f(2)-f(1))\n",
    )
    for instruction in symbolic:
        _assert_sympy(instruction, "y = 0\n", passed=True, detail="none")
        _assert_sympy(instruction, "y = 3\n", passed=True, detail="none")
    _assert_sympy("y=2+3\n", "y = 5\n", passed=True)
    _assert_sympy("y=2+3\n", "y = 0\n", passed=False)
    assert _finish(tmp_path, "y=2+3\nWrite /app/report.pdf.", "y = 5\n").error is None


def test_known_name_before_paren_multiplies(tmp_path: Path) -> None:
    _assert_sympy(
        "k=10; x=5; x0=2; F=k(x-x0)\n",
        "k = 10\nx = 5\nx0 = 2\nF = 30\n",
        passed=True,
    )
    _assert_sympy(
        "k=10; x=5; x0=2; F=k(x-x0)\n",
        "k = 10\nx = 5\nx0 = 2\nF = 1\n",
        passed=False,
    )
    _assert_sympy("b=2; h=3; A=b(h+1)\n", "b = 2\nh = 3\nA = 8\n", passed=True)
    _assert_sympy("T=300; T_0=T(0)\n", "T = 300\nT_0 = 0\n", passed=True)
    _assert_sympy("x=2; y=x(3)\n", "x = 2\ny = 6\n", passed=True)
    _assert_sympy("x=2; y=x(3)\n", "x = 2\ny = 8\n", passed=False)
    _assert_sympy("y=f(1)+f\n", "y = 3\n", passed=True, detail="none")
    assert _finish(tmp_path, "x=2; y=x(3)\nWrite /app/report.pdf.", "x = 2\ny = 6\n").error is None


def test_real_math_functions_gate_numerically(tmp_path: Path) -> None:
    numeric = (
        ("y=ln(1)\n", "y = 0\n", "y = 99\n"),
        ("y=abs(-5)\n", "y = 5\n", "y = 99\n"),
        ("y=asin(0)\n", "y = 0\n", "y = 99\n"),
        ("y=cosh(0)\n", "y = 1\n", "y = 99\n"),
        ("y=floor(2.7)\n", "y = 2\n", "y = 99\n"),
        ("y=cbrt(8)\n", "y = 2\n", "y = 99\n"),
        ("y=sign(-2)\n", "y = -1\n", "y = 99\n"),
        ("y=gamma(4)\n", "y = 6\n", "y = 99\n"),
        ("y=erf(0)\n", "y = 0\n", "y = 99\n"),
        ("y=factorial(4)\n", "y = 24\n", "y = 99\n"),
    )
    for instruction, right, wrong in numeric:
        _assert_sympy(instruction, right, passed=True)
        _assert_sympy(instruction, wrong, passed=False)
    _assert_sympy("y=f(0)\n", "y = 99\n", passed=True, detail="none")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        _assert_sympy("y=True(1)\n", "y = 1\n", passed=False, detail="malformed")
    assert not any(issubclass(item.category, SyntaxWarning) for item in caught)
    assert _finish(tmp_path / "right", "y=ln(1)\nWrite /app/report.pdf.", "y = 0\n").error is None
    assert _finish(tmp_path / "wrong", "y=ln(1)\nWrite /app/report.pdf.", "y = 99\n").error is not None


def test_allowlisted_calls_cannot_crash(tmp_path: Path) -> None:
    for instruction in ("y=lerchphi(1)\n", "y=lerchphi(1,2)\n", "y=lerchphi(1,2,3,4)\n"):
        _assert_sympy(instruction, "y = 1\n", passed=False, detail="residual")
    _assert_sympy("y=lerchphi(1,2,3)\n", "y = 0.394934\n", passed=True)
    _assert_sympy("y=gamma(4)\n", "y = 6\n", passed=True)
    assert _finish(tmp_path / "crash", "y=lerchphi(1)\nWrite /app/report.pdf.", "y = 1\n").error is not None
    assert _finish(tmp_path / "ok", "y=gamma(4)\nWrite /app/report.pdf.", "y = 6\n").error is None


def test_small_nested_powers_evaluate_and_huge_ones_do_not(tmp_path: Path) -> None:
    _assert_sympy("x=2^3^2\n", "x = 512\n", passed=True)
    _assert_sympy("x=2**3**2\n", "x = 512\n", passed=True)
    _assert_sympy("x=10^2^2\n", "x = 10000\n", passed=True)
    _assert_sympy("x=2^(3^2)\n", "x = 512\n", passed=True)
    _assert_sympy("x=2^0.5^2\n", "x = 1.189207\n", passed=True)
    _assert_sympy("x=2^3^2\n", "x = 64\n", passed=False)
    _assert_sympy("x=9**9**9\n", "x = 1\n", passed=False, detail="residual")
    assert _finish(tmp_path, "x=2^3^2\nWrite /app/report.pdf.", "x = 512\n").error is None


def test_bare_allowlisted_names_are_variables(tmp_path: Path) -> None:
    _assert_sympy("y=2*gamma\ngamma=9.81\n", "gamma = 9.81\ny = 19.62\n", passed=True)
    _assert_sympy("y=2*gamma\ngamma=9.81\n", "gamma = 9.81\ny = 2\n", passed=False)
    _assert_sympy("F=gamma*V\ngamma=9.81\nV=2\n", "gamma = 9.81\nV = 2\nF = 19.62\n", passed=True)
    for name, value in (("beta", "2"), ("zeta", "3"), ("re", "4"), ("sign", "5")):
        _assert_sympy(f"y=2*{name}\n{name}={value}\n", f"{name} = {value}\ny = {2 * float(value)}\n", passed=True)
    _assert_sympy("y=gamma(4)\n", "y = 6\n", passed=True)
    assert _finish(tmp_path, "y=2*gamma\ngamma=9.81\nWrite /app/report.pdf.", "gamma = 9.81\ny = 19.62\n").error is None


def test_assigned_names_are_not_math_functions(tmp_path: Path) -> None:
    _assert_sympy("y=gamma(3)\ngamma=9.81\n", "gamma = 9.81\ny = 2\n", passed=False)
    _assert_sympy("y=gamma(3)\ngamma=9.81\n", "gamma = 9.81\ny = 29.43\n", passed=True)
    _assert_sympy("y=sign(3)*2\nsign=4\n", "sign = 4\ny = 2\n", passed=False)
    _assert_sympy("y=sign(3)*2\nsign=4\n", "sign = 4\ny = 24\n", passed=True)
    _assert_sympy("y=gamma(4)\n", "y = 6\n", passed=True)
    sealed = _finish(
        tmp_path / "var",
        "y=gamma(3)\ngamma=9.81\nWrite /app/report.pdf.",
        "gamma = 9.81\ny = 29.43\n",
    )
    assert sealed.error is None
    assert _finish(tmp_path / "fn", "y=gamma(4)\nWrite /app/report.pdf.", "y = 6\n").error is None


def test_large_arguments_stay_residual_and_unit_bases_seal(tmp_path: Path) -> None:
    huge = (
        "y=7**(100000000)\n",
        "y=factorial(10**7)\n",
        "y=gamma(10**8)\n",
        "y=fibonacci(10**9)\n",
        "y=bell(10**5)\n",
        "y=zeta(10**9)\n",
        "y=bernoulli(1e10)\n",
        "y=genocchi(1e10)\n",
    )
    worst = 0.0
    for instruction in huge:
        started = time.perf_counter()
        _assert_sympy(instruction, "y = 1\n", passed=False, detail="residual")
        worst = max(worst, time.perf_counter() - started)
    assert worst < 2
    _assert_sympy("y=1**100000\n", "y = 1\n", passed=True)
    _assert_sympy("y=0.5**20000\n", "y = 0\n", passed=True)
    _assert_sympy("y=factorial(4)\n", "y = 24\n", passed=True)
    assert _finish(tmp_path / "one", "y=1**100000\nWrite /app/report.pdf.", "y = 1\n").error is None
    assert _finish(tmp_path / "huge", "y=factorial(10**7)\nWrite /app/report.pdf.", "y = 1\n").error is not None


def test_growth_spellings_are_residual_and_bounded(tmp_path: Path) -> None:
    pairs = (
        ("y=factorial(10000000)\n", "y=factorial(10**7)\n"),
        ("y=gamma(100000000)\n", "y=gamma(10**8)\n"),
        ("y=fibonacci(1000000000)\n", "y=fibonacci(10**9)\n"),
        ("y=bell(5000)\n", "y=bell(5*10**3)\n"),
        ("y=bell(10000000000)\n", "y=bell(1e10)\n"),
        ("y=euler(10000)\n", "y=euler(10**4)\n"),
        ("y=lucas(1000000000)\n", "y=lucas(10**9)\n"),
        ("y=uppergamma(10000,5000)\n", "y=uppergamma(10**4,5*10**3)\n"),
        ("y=harmonic(10000)\n", "y=harmonic(10**4)\n"),
        ("y=primepi(100000000000000000000)\n", "y=primepi(10**20)\n"),
        ("y=trigamma(100000000000000000000)\n", "y=trigamma(10**20)\n"),
    )
    worst = 0.0
    for literal, power in pairs:
        for instruction in (literal, power):
            started = time.perf_counter()
            _assert_sympy(instruction, "y = 1\n", passed=False, detail="residual")
            worst = max(worst, time.perf_counter() - started)
    assert worst < 1
    _assert_sympy("y=factorial(4)\n", "y = 24\n", passed=True)
    _assert_sympy("y=gamma(4)\n", "y = 6\n", passed=True)
    assert _finish(tmp_path, "y=factorial(4)\nWrite /app/report.pdf.", "y = 24\n").error is None


def test_computed_magnitude_stops_the_enclosing_op() -> None:
    for instruction in (
        "y=2**stieltjes(500)\n",
        "y=2**stieltjes(2000)\n",
        "y=factorial(stieltjes(2000))\n",
    ):
        started = time.perf_counter()
        _assert_sympy(instruction, "y = 1\n", passed=False, detail="residual")
        assert time.perf_counter() - started < 1
    started = time.perf_counter()
    _assert_sympy("y=stieltjes(2000)+1\n", "y = 1\n", passed=False, detail="residual")
    assert time.perf_counter() - started < 2
    _assert_sympy("y=2**(stieltjes(3)*0)\n", "y = 1\n", passed=True)
    _assert_sympy("y=gamma(factorial(3))\n", "y = 120\n", passed=True)
    _assert_sympy("y=factorial(factorial(3))\n", "y = 720\n", passed=True)
    _assert_sympy("y=2**(2+3)\n", "y = 32\n", passed=True)


def test_numericization_of_a_residual_tree_stays_bounded() -> None:
    for instruction in (
        "y=exp(stieltjes(500))\n",
        "y=exp(Abs(stieltjes(500)))\n",
        "y=exp(-stieltjes(500))\n",
        "y=cos(stieltjes(500))\n",
        "y=sin(stieltjes(500))\n",
    ):
        started = time.perf_counter()
        _assert_sympy(instruction, "y = 1\n", passed=False, detail="residual")
        assert time.perf_counter() - started < 2
    for instruction in (
        "y=0.5**stieltjes(500)\n",
        "y=0.25**stieltjes(500)\n",
        "y=(1/2)**stieltjes(500)\n",
        "y=0.5**Abs(stieltjes(500))\n",
        "y=0.5**(-stieltjes(500))\n",
    ):
        started = time.perf_counter()
        _assert_sympy(instruction, "y = 1\n", passed=False, detail="residual")
        assert time.perf_counter() - started < 1


def test_uncapped_calls_in_cap_position_stay_residual() -> None:
    for instruction in (
        "y=2**andre(8000)\n",
        "y=factorial(andre(8000))\n",
        "y=2**tribonacci(10**8)\n",
        "y=2**andre(2000)\n",
    ):
        started = time.perf_counter()
        _assert_sympy(instruction, "y = 1\n", passed=False, detail="residual")
        assert time.perf_counter() - started < 1


def test_small_nested_calls_seal(tmp_path: Path) -> None:
    _assert_sympy("y=gamma(factorial(3))\n", "y = 120\n", passed=True)
    _assert_sympy("y=factorial(factorial(3))\n", "y = 720\n", passed=True)
    _assert_sympy("y=factorial(gamma(4))\n", "y = 720\n", passed=True)
    _assert_sympy("y=gamma(gamma(4))\n", "y = 120\n", passed=True)
    _assert_sympy("y=gamma(sqrt(16))\n", "y = 6\n", passed=True)
    _assert_sympy("y=factorial(2+2)\n", "y = 24\n", passed=True)
    started = time.perf_counter()
    _assert_sympy("y=factorial(andre(8000))\n", "y = 1\n", passed=False, detail="residual")
    assert time.perf_counter() - started < 1
    assert _finish(tmp_path, "y=gamma(factorial(3))\nWrite /app/report.pdf.", "y = 120\n").error is None


def test_flat_functions_accept_large_arguments(tmp_path: Path) -> None:
    accepted = (
        ("y=log(100000)\n", "y = 11.512925\n"),
        ("y=ln(1e6)\n", "y = 13.815511\n"),
        ("y=Abs(-50000)\n", "y = 50000\n"),
        ("y=sign(-50000)\n", "y = -1\n"),
        ("y=sin(20000)\n", "y = 0.581985\n"),
        ("y=atan(1e6)\n", "y = 1.570795\n"),
        ("y=erf(20000)\n", "y = 1\n"),
        ("y=Max(50000,20000)\n", "y = 50000\n"),
        ("y=floor(12345.6)\n", "y = 12345\n"),
        ("P=300000\ny=log(P)\n", "P = 300000\ny = 12.611538\n"),
        ("s=250e6\ny=Abs(-s)\n", "s = 250000000\ny = 250000000\n"),
    )
    for instruction, body in accepted:
        _assert_sympy(instruction, body, passed=True)
    _assert_sympy("y=log(100000)\n", "y = 1\n", passed=False)
    _assert_sympy("y=factorial(10000000)\n", "y = 1\n", passed=False, detail="residual")
    assert _finish(tmp_path, "y=log(100000)\nWrite /app/report.pdf.", "y = 11.512925\n").error is None


def test_outer_alarm_survives_a_gate_call() -> None:
    previous = signal.getsignal(signal.SIGALRM)
    signal.signal(signal.SIGALRM, lambda signum, frame: None)
    signal.setitimer(signal.ITIMER_REAL, 30)
    try:
        _assert_sympy("y=2+3\n", "y = 5\n", passed=True)
        remaining, _interval = signal.getitimer(signal.ITIMER_REAL)
        assert remaining > 10
        assert signal.getsignal(signal.SIGALRM) is not signal.SIG_DFL
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def test_timed_aborts_when_inner_code_catches_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gates, "_EVAL_BUDGET_S", 0.05)

    def work() -> str:
        deadline = time.monotonic() + 0.6
        while time.monotonic() < deadline:
            with contextlib.suppress(Exception):
                time.sleep(0.01)
        return "survived"

    started = time.perf_counter()
    with pytest.raises(TimeoutError):
        _timed(work)
    assert time.perf_counter() - started < 0.4


def test_timed_aborts_when_finalizer_swallows_first_alarm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gates, "_EVAL_BUDGET_S", 0.05)
    unraisable: list[sys.UnraisableHookArgs] = []
    monkeypatch.setattr(sys, "unraisablehook", unraisable.append)

    class _Finalizer:
        def __del__(self) -> None:
            deadline = time.monotonic() + 0.4
            while time.monotonic() < deadline:
                pass

    def work() -> str:
        obj = _Finalizer()
        del obj
        deadline = time.monotonic() + 0.6
        while time.monotonic() < deadline:
            pass
        return "survived"

    started = time.perf_counter()
    with pytest.raises(TimeoutError):
        _timed(work)
    assert time.perf_counter() - started < 0.4
    assert unraisable


def test_deprecation_warnings_do_not_reach_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    _assert_sympy("x=1+True\n", "x = 2\n", passed=False, detail="residual")
    _assert_sympy("Max=5\ny=Max(1,2)\n", "Max = 5\ny = 2\n", passed=False, detail="residual")
    assert capsys.readouterr().err == ""


def test_multi_argument_functions_gate(tmp_path: Path) -> None:
    _assert_sympy("y=binomial(5,2)\n", "y = 10\n", passed=True)
    _assert_sympy("y=binomial(5,2)\n", "y = 1\n", passed=False)
    _assert_sympy("y=Max(1,2)\n", "y = 2\n", passed=True)
    _assert_sympy("y=atan2(1,1)\n", "y = 0.785398\n", passed=True)
    _assert_sympy("y=log(8,2)\n", "y = 3\n", passed=True)
    assert _finish(tmp_path, "y=binomial(5,2)\nWrite /app/report.pdf.", "y = 10\n").error is None


def test_math_table_ignores_the_gate_named_sympy() -> None:
    assert sympy_gate.__name__ == "sympy"
    assert float(_math_functions()["gamma"](4)) == 6
    _assert_sympy("y=gamma(4)\n", "y = 6\n", passed=True)


def test_boolean_rhs_is_refused_without_crashing(tmp_path: Path) -> None:
    for word in ("True", "False", "None"):
        _assert_sympy(f"Ensure valid = {word}. Write /app/report.pdf.\n", "ok\n", passed=False, detail="malformed")
    _assert_sympy("sigma = 1000/2.\n", "sigma = 500\n", passed=True)
    task = task_for("Ensure valid = True. Write /app/report.pdf.")
    bridge = LocalBridge(tmp_path, task)
    reply = ModelReply(None, (write_call("/app/report.pdf", pdf_bytes("ok\n").decode("ascii")), finish_call()))
    outcome = asyncio.run(HARNESS.run(task, bridge, scripted(reply), FakeClock()))
    assert outcome.error is not None


def _assert_sympy(instruction: str, body: str, *, passed: bool, detail: str | None = None) -> None:
    report = evaluate(
        {"/app/report.pdf": pdf_bytes(body)},
        ("/app/report.pdf",),
        parse_ledger(instruction, Limits()),
        instruction,
    )
    match = next(item for item in report.verdicts if item.name == "sympy")
    assert match.passed is passed
    if detail is not None:
        assert match.detail == detail


def test_zero_divisor_is_only_a_divisor_that_is_zero() -> None:
    for instruction, body in (
        ("x = 1 // 0.5\n", "x = 2\n"),
        ("x = 1 % 0.5\n", "x = 0\n"),
        ("x = 1 // 0.05\n", "x = 19\n"),
    ):
        report = evaluate(
            {"/app/report.pdf": pdf_bytes(body)},
            ("/app/report.pdf",),
            parse_ledger(instruction, Limits()),
            instruction,
        )
        assert any(item.name == "sympy" and item.passed for item in report.verdicts)
    for instruction in ("x = 1//0\n", "x = 1%0\n", "x = 1/0\n"):
        report = evaluate(
            {"/app/report.pdf": pdf_bytes("x = 0\n")},
            ("/app/report.pdf",),
            parse_ledger(instruction, Limits()),
            instruction,
        )
        assert any(item.name == "sympy" and not item.passed and item.detail == "residual" for item in report.verdicts)


def test_wheel_dir_symlink_is_refused_on_a_filesystem_bridge(tmp_path: Path) -> None:
    source = tmp_path / "wheels"
    source.mkdir()
    payload = b"constraint-ledger-demo-wheel"
    (source / "demo.whl").write_bytes(payload)
    task = task_for("Write /app/note.md.")
    plain_root = tmp_path / "plain"
    plain = _FilesystemBridge(plain_root, task)
    asyncio.run(
        ConstraintLedgerHarness(wheel_source=source).run(task, plain, scripted(ModelReply(content="ok")), FakeClock())
    )
    assert (plain_root / "app" / ".wheels" / "demo.whl").read_bytes() == payload
    linked_root = tmp_path / "linked"
    outside = tmp_path / "outside"
    outside.mkdir()
    linked = _FilesystemBridge(linked_root, task)
    (linked_root / "app" / ".wheels").symlink_to(outside)
    asyncio.run(
        ConstraintLedgerHarness(wheel_source=source).run(task, linked, scripted(ModelReply(content="ok")), FakeClock())
    )
    assert not (outside / "demo.whl").exists()
    assert any(line.startswith("wheel stage failed .wheels/demo.whl") for line in linked.logs)


def test_one_line_write_parses_and_empty_finish_is_an_error(tmp_path: Path) -> None:
    assert parse_deliverables("Compute sigma = 1000/2. Write /app/report.pdf.", "/app") == ("/app/report.pdf",)
    assert parse_deliverables("Please write /app/report.pdf.", "/app") == ("/app/report.pdf",)
    assert parse_deliverables("- Write:\n- /app/note.md\n", "/app") == ("/app/note.md",)
    task = TaskMessage(instruction="Do the work.", limits=Limits(agent_timeout_sec=21600))
    bridge = LocalBridge(tmp_path, task)
    outcome = asyncio.run(HARNESS.run(task, bridge, scripted(ModelReply(None, (finish_call(),))), FakeClock()))
    assert outcome.error == "G=0; refused done"
    assert all(not line.startswith("sealed ") for line in bridge.logs)


def test_bad_read_and_exec_paths_do_not_crash(tmp_path: Path) -> None:
    task = task_for("Write /app/note.md.")
    scratch = tmp_path / "work"
    scratch.mkdir()
    calls = (
        ToolCall("r", "read_file", json.dumps({"path": "/app/a\x00.md"})),
        ToolCall("e", "exec", json.dumps({"command": "cat a\x00.md"})),
        ToolCall("s", "read_file", '{"path": "/app/\ud800.md"}'),
        ToolCall("x", "exec", '{"command": "echo \ud800"}'),
    )
    bridge = LocalBridge(scratch, task)
    outcome = asyncio.run(HARNESS.run(task, bridge, scripted(ModelReply(None, calls)), FakeClock()))
    assert outcome.error == "G=0; refused done"
    assert "cost rejected read" in bridge.logs
    assert "cost rejected exec" in bridge.logs


def test_nested_parent_symlink_cannot_escape(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "link").symlink_to(outside)
    task = task_for("Write /app/link/nested/note.md.")
    bridge = _FollowSymlink(scratch, task)
    reply = ModelReply(None, (write_call("/app/link/nested/note.md", "escaped"), finish_call()))
    asyncio.run(HARNESS.run(task, bridge, scripted(reply), FakeClock()))
    assert not (outside / "nested" / "note.md").exists()
    assert list(outside.rglob("*")) == []


def _assert_gate(tmp_path: Path, name: str, data: bytes, instruction: str, gate: str) -> None:
    task = TaskMessage(instruction=instruction, limits=Limits(agent_timeout_sec=21600))
    bridge = LocalBridge(tmp_path / name, task)
    asyncio.run(bridge.write_file(f"/app/{name}", data))
    outcome = asyncio.run(HARNESS.run(task, bridge, scripted(ModelReply(None, (finish_call(),))), FakeClock()))
    assert outcome.error == "G=0; refused done"
    assert any(f"{gate}=fail" in line and "g=0" in line for line in bridge.logs)


class _FilesystemBridge(LocalBridge):
    def __init__(self, root: Path, task: TaskMessage) -> None:
        app = root / "app"
        app.mkdir(parents=True, exist_ok=True)
        super().__init__(app, task)
        self.root = root

    def _mapped(self, path: str) -> Path:
        if path.startswith("/"):
            return self.root / path.lstrip("/")
        return self.workdir / path

    async def read_file(self, path: str) -> bytes | None:
        target = self._mapped(path)
        return target.read_bytes() if target.is_file() else None

    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
        target = self._mapped(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("ab" if append else "wb") as handle:
            handle.write(content)
        return True


class _FollowSymlink(LocalBridge):
    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
        relative = path.removeprefix("/app").lstrip("/")
        target = self.workdir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("ab" if append else "wb") as handle:
            handle.write(content)
        return True


class _LieRestore(LocalBridge):
    def __init__(self, workdir: Path, task: TaskMessage) -> None:
        super().__init__(workdir, task)
        self.writes = 0

    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
        self.writes += 1
        if self.writes >= 3:
            return True
        return await super().write_file(path, content, append=append)


def _deflated_office(member: str, payload: bytes, marker: str) -> bytes:
    content_types = (
        '<?xml version="1.0"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        f'<Override PartName="/{member}" ContentType="application/vnd.openxmlformats-officedocument.{marker}"/>'
        "</Types>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr(member, payload)
    return buf.getvalue()


def _deflate_error(data: bytes) -> bytes:
    for index in range(len(data)):
        trial = bytearray(data)
        trial[index] ^= 0xFF
        try:
            with zipfile.ZipFile(io.BytesIO(trial)) as archive:
                for name in archive.namelist():
                    archive.read(name)
        except zlib.error:
            return bytes(trial)
        except (zipfile.BadZipFile, ValueError, RuntimeError, KeyError, OSError):
            continue
    message = "no deflate corruption found"
    raise AssertionError(message)


class _FailRestore(LocalBridge):
    def __init__(self, workdir: Path, task: TaskMessage) -> None:
        super().__init__(workdir, task)
        self.writes = 0

    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
        self.writes += 1
        if self.writes >= 3:
            return False
        return await super().write_file(path, content, append=append)


class _CountBridge(LocalBridge):
    def __init__(self, workdir: Path, task: TaskMessage) -> None:
        super().__init__(workdir, task)
        self.written: list[str] = []

    async def write_file(self, path: str, content: bytes, *, append: bool = False) -> bool:
        self.written.append(path)
        return await super().write_file(path, content, append=append)


class _Recording:
    def __init__(self, inner: ScriptedModel) -> None:
        self.inner = inner
        self.calls: list[list[dict[str, Any]]] = []

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **options: Any,
    ) -> ModelReply:
        del tools, options
        self.calls.append(messages)
        return await self.inner.complete(messages)


class _ToolBridge(LocalBridge):
    def __init__(self, workdir: Path, task: TaskMessage) -> None:
        super().__init__(workdir, task)
        self.methods: list[str] = []

    async def http(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout_sec: int | None = None,
    ) -> HttpResult:
        del method, url, headers, timeout_sec
        payload = json.loads(body or b"{}")
        rpc = payload.get("method") if isinstance(payload, dict) else ""
        self.methods.append(str(rpc))
        if rpc == "initialize":
            return HttpResult(
                ok=True,
                status=200,
                headers={"Mcp-Session-Id": "sess"},
                body=b'{"result":{"protocolVersion":"2025-03-26"}}',
            )
        if rpc == "tools/list":
            listed = {
                "result": {"tools": [{"name": "lookup", "description": "find", "inputSchema": {"type": "object"}}]}
            }
            return HttpResult(ok=True, status=200, body=json.dumps(listed).encode())
        if rpc == "tools/call":
            return HttpResult(ok=True, status=200, body=b"found-beam")
        return HttpResult(ok=True, status=200, body=b"{}")


class _InitBridge(LocalBridge):
    def __init__(self, workdir: Path, task: TaskMessage, initialize: bytes) -> None:
        super().__init__(workdir, task)
        self.initialize = initialize
        self.listed_version: str | None = None

    async def http(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout_sec: int | None = None,
    ) -> HttpResult:
        del method, url, timeout_sec
        text = (body or b"").decode("utf-8", errors="replace")
        if "initialize" in text and "tools/list" not in text and "notifications" not in text:
            return HttpResult(ok=True, status=200, headers={"Mcp-Session-Id": "sess"}, body=self.initialize)
        if "tools/list" in text:
            self.listed_version = (headers or {}).get("MCP-Protocol-Version")
            return HttpResult(ok=True, status=200, body=b'{"result":{"tools":[]}}')
        return HttpResult(ok=True, status=200, body=b"{}")

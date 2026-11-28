from __future__ import annotations

import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ple_arena.suite.spoilers import task_leaks

ROOT = Path(__file__).resolve().parent
LIMITS = {
    "agent_timeout_sec": 21600,
    "exec_timeout_sec": 600,
    "max_output_bytes": 100000,
    "max_write_bytes": 10000000,
}


def _header(extra: str, bound: str, *, plain: str = "", typed: str = "") -> str:
    lines = ["from __future__ import annotations", ""]
    if plain:
        lines.append(plain)
    lines.append("from pathlib import Path")
    if typed:
        lines.append(typed)
    lines.extend(
        [
            "",
            "from ple_arena.suite.design_score import (",
            "    Check,",
            "    GradeResult,",
            "    close,",
            "    empty_result,",
            f"    {bound},",
            "    minimize,",
            "    number,",
            "    read_json,",
            "    score_checks,",
            ")",
            extra,
        ]
    )
    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class Task:
    task_id: str
    discipline: str
    instruction: str
    grader: str
    spec_lines: tuple[str, ...]
    csv_name: str | None = None
    csv_text: str | None = None
    xlsx_name: str | None = None
    xlsx_rows: tuple[tuple[str, ...], ...] | None = None
    ifc_name: str | None = None
    ifc_text: str | None = None
    sse_name: str | None = None
    sse_records: Sequence[Mapping[str, Any]] | None = None
    sse_late_tags: tuple[str, ...] = ()


# motor-frame and keyseat-torque are edited on another branch. A full regen must not overwrite them.
HELD = frozenset({"motor-frame", "keyseat-torque"})
TASK_COUNT = 26


def main(only: tuple[str, ...] | None = None) -> int:
    tasks = _tasks()
    ids = [task.task_id for task in tasks]
    if len(ids) != len(set(ids)) or len(tasks) != TASK_COUNT:
        msg = f"expected {TASK_COUNT} unique tasks, got {len(tasks)}"
        raise RuntimeError(msg)
    if only is not None and not set(only) <= set(ids):
        msg = f"unknown tasks {sorted(set(only) - set(ids))}"
        raise RuntimeError(msg)
    written: list[str] = []
    for task in tasks:
        if only is not None and task.task_id not in only:
            continue
        if task.task_id in HELD:
            _check(task)
            continue
        _write(task)
        _check(task)
        written.append(str(ROOT / task.task_id))
    if written:
        subprocess.run(["ruff", "format", *written], check=True)
        subprocess.run(["ruff", "check", "--fix", *written], check=True)
    return 0


def _write(task: Task) -> None:
    folder = ROOT / task.task_id
    if folder.exists():
        shutil.rmtree(folder)
    workspace = folder / "workspace"
    workspace.mkdir(parents=True)
    (folder / "grader.py").write_text(task.grader, encoding="utf-8")
    (folder / "task.json").write_text(_task_json(task), encoding="utf-8")
    (workspace / "spec.pdf").write_bytes(_pdf(task.spec_lines))
    if task.csv_name and task.csv_text is not None:
        (workspace / task.csv_name).write_text(task.csv_text, encoding="utf-8")
    if task.xlsx_name and task.xlsx_rows is not None:
        (workspace / task.xlsx_name).write_bytes(_xlsx(task.xlsx_rows))
    if task.ifc_name and task.ifc_text is not None:
        (workspace / task.ifc_name).write_text(task.ifc_text, encoding="utf-8")
    if task.sse_name and task.sse_records is not None:
        (workspace / task.sse_name).write_text(
            _sse(task.sse_records, late_tags=task.sse_late_tags),
            encoding="utf-8",
        )
    module = _load(folder)
    reference = module.solution(workspace, project=True)
    failure = module.solution(workspace, project=False)
    _dump(folder / "reference" / "design.json", reference)
    _dump(folder / "fail" / "design.json", failure)


def _check(task: Task) -> None:
    folder = ROOT / task.task_id
    module = _load(folder)
    hits = task_leaks(folder)
    if hits:
        msg = f"{task.task_id} spoils {hits[0]}"
        raise RuntimeError(msg)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "work"
        shutil.copytree(folder / "workspace", work)
        empty = module.grade(work)
        if empty.score != 0.0 or empty.hard_constraints_met:
            msg = f"{task.task_id} empty draft scored {empty.score}"
            raise RuntimeError(msg)
        reference = json.loads((folder / "reference" / "design.json").read_text(encoding="utf-8"))
        (work / "design.json").write_text(json.dumps(reference), encoding="utf-8")
        good = module.grade(work)
        if good.score != 1.0 or not good.hard_constraints_met:
            msg = f"{task.task_id} reference scored {good.score} hard={good.hard_constraints_met}"
            raise RuntimeError(msg)
        failure = json.loads((folder / "fail" / "design.json").read_text(encoding="utf-8"))
        (work / "design.json").write_text(json.dumps(failure), encoding="utf-8")
        bad = module.grade(work)
        if bad.hard_constraints_met or bad.score > 0.4 or abs(bad.score - 0.3) > 1e-9:
            msg = f"{task.task_id} constraint fail scored {bad.score} hard={bad.hard_constraints_met}"
            raise RuntimeError(msg)


def _load(folder: Path) -> Any:
    path = folder / "grader.py"
    name = "suite_v2_" + folder.name.replace("-", "_")
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        msg = f"cannot load {path}"
        raise ImportError(msg)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _task_json(task: Task) -> str:
    payload = {
        "id": task.task_id,
        "discipline": task.discipline,
        "instruction": task.instruction,
        "limits": LIMITS,
        "deliverables": ["design.json"],
        "grading": "design",
    }
    return json.dumps(payload, indent=2) + "\n"


def _dump(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _pdf(lines: Sequence[str]) -> bytes:
    commands = ["BT", "/F1 11 Tf", "72 740 Td"]
    for index, line in enumerate(lines):
        if index:
            commands.append("0 -16 Td")
        commands.append(f"({_pdf_escape(line)}) Tj")
    commands.append("ET")
    stream = "\n".join(commands).encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>"
        ),
        b"<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out.extend(f"{number} 0 obj\n".encode("ascii"))
        out.extend(body)
        out.extend(b"\nendobj\n")
    xref = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        out.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    trailer = f"trailer << /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    out.extend(trailer.encode("ascii"))
    return bytes(out)


def _pdf_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _xlsx(rows: Sequence[Sequence[str]]) -> bytes:
    sheet = _sheet(rows)
    parts = {
        "[Content_Types].xml": _content_types(),
        "_rels/.rels": _root_rels(),
        "xl/workbook.xml": _workbook(),
        "xl/_rels/workbook.xml.rels": _workbook_rels(),
        "xl/worksheets/sheet1.xml": sheet,
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, body in parts.items():
            info = zipfile.ZipInfo(filename=name, date_time=(2026, 11, 28, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, body)
    return buffer.getvalue()


def _sheet(rows: Sequence[Sequence[str]]) -> str:
    body = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
        "<sheetData>",
    ]
    for row_index, row in enumerate(rows, start=1):
        body.append(f'<row r="{row_index}">')
        for col_index, value in enumerate(row):
            letters = chr(ord("A") + col_index)
            escaped = value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            body.append(f'<c r="{letters}{row_index}" t="inlineStr"><is><t>{escaped}</t></is></c>')
        body.append("</row>")
    body.append("</sheetData></worksheet>")
    return "\n".join(body)


def _content_types() -> str:
    return """<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels"
 ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/xl/workbook.xml"
 ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
<Override PartName="/xl/worksheets/sheet1.xml"
 ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>
"""


def _root_rels() -> str:
    return """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1"
 Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
 Target="xl/workbook.xml"/>
</Relationships>
"""


def _workbook() -> str:
    return """<?xml version="1.0" encoding="UTF-8"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets>
</workbook>
"""


def _workbook_rels() -> str:
    return """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1"
 Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"
 Target="worksheets/sheet1.xml"/>
</Relationships>
"""


def _sse(records: Sequence[Mapping[str, Any]], *, late_tags: tuple[str, ...] = ()) -> str:
    late = set(late_tags)
    early = [record for record in records if str(record.get("tag")) not in late]
    delayed = [record for record in records if str(record.get("tag")) in late]
    lines: list[str] = []
    index = 0
    for record in early:
        lines.extend(_sse_event(record))
    while _sse_size(lines) < 100 * 1024:
        lines.extend(_sse_event({"tag": f"X-{index:05d}", "rating_nm": 10, "cost": 99999}))
        index += 1
    for record in delayed:
        lines.extend(_sse_event(record))
    while _sse_size(lines) < 500 * 1024:
        lines.extend(_sse_event({"tag": f"X-{index:05d}", "rating_nm": 10, "cost": 99999}))
        index += 1
    return "\n".join(lines) + "\n"


def _sse_size(lines: list[str]) -> int:
    return sum(len(line) + 1 for line in lines)


def _sse_event(record: Mapping[str, Any]) -> list[str]:
    return ["event: message", "data: " + json.dumps(record, separators=(",", ":")), ""]


def _gid(label: str) -> str:
    alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_$"
    digest = 0
    for char in label:
        digest = (digest * 131 + ord(char)) & ((1 << 128) - 1)
    chars: list[str] = []
    for _ in range(22):
        chars.append(alphabet[digest % 64])
        digest //= 64
    return "".join(chars)


def _ifc(element: str, property_name: str, value: float) -> str:
    rendered = f"{value:.1f}" if value == int(value) else f"{value}"
    project = _gid(f"{element}-project")
    proxy = _gid(f"{element}-proxy")
    pset = _gid(f"{element}-pset")
    rel = _gid(f"{element}-rel")
    return (
        "ISO-10303-21;\n"
        "HEADER;\n"
        f"FILE_DESCRIPTION(('Synthetic {element}'),'2;1');\n"
        f"FILE_NAME('{element}.ifc','2026-11-28T00:00:00',(''),(''),'ple-arena','','');\n"
        "FILE_SCHEMA(('IFC4'));\n"
        "ENDSEC;\n"
        "DATA;\n"
        "#1=IFCPERSON($,$,'Synthetic',$,$,$,$,$);\n"
        "#2=IFCORGANIZATION($,'ple-arena',$,$,$);\n"
        "#3=IFCPERSONANDORGANIZATION(#1,#2,$);\n"
        "#4=IFCAPPLICATION(#2,'1','ple-arena','ple-arena');\n"
        "#5=IFCOWNERHISTORY(#3,#4,$,.ADDED.,$,$,$,1732752000);\n"
        "#6=IFCSIUNIT(*,.LENGTHUNIT.,$,.METRE.);\n"
        "#7=IFCUNITASSIGNMENT((#6));\n"
        "#8=IFCCARTESIANPOINT((0.,0.,0.));\n"
        "#9=IFCAXIS2PLACEMENT3D(#8,$,$);\n"
        "#10=IFCGEOMETRICREPRESENTATIONCONTEXT($,'Model',3,1.E-05,#9,$);\n"
        f"#11=IFCPROJECT('{project}',#5,'{element}',$,$,$,$,(#10),#7);\n"
        "#12=IFCLOCALPLACEMENT($,#9);\n"
        f"#13=IFCBUILDINGELEMENTPROXY('{proxy}',#5,'{element}',$,$,#12,$,$,$);\n"
        f"#14=IFCPROPERTYSINGLEVALUE('{property_name}',$,IFCREAL({rendered}),$);\n"
        f"#15=IFCPROPERTYSET('{pset}',#5,'Pset_Synthetic',$,(#14));\n"
        f"#16=IFCRELDEFINESBYPROPERTIES('{rel}',#5,$,$,(#13),#15);\n"
        "ENDSEC;\n"
        "END-ISO-10303-21;\n"
    )


def _instruction(blurb: str, fields: str) -> str:
    return f"{blurb} The workspace holds the project documents. Write /app/design.json with {fields}."


def _stress(
    *,
    task_id: str,
    discipline: str,
    blurb: str,
    fields: str,
    demand_key: str,
    size_key: str,
    usage_key: str,
    demand_body: str,
    extra_import: str,
    scale: float,
    project: float,
    code: float,
    naive: float,
    spec_lines: tuple[str, ...],
    csv_name: str | None = None,
    csv_text: str | None = None,
    xlsx_name: str | None = None,
    xlsx_rows: tuple[tuple[str, ...], ...] | None = None,
    ifc_name: str | None = None,
    ifc_text: str | None = None,
) -> Task:
    grader = (
        _header(extra_import, "meets_max")
        + f"""
SCALE = {scale}
PROJECT = {project}
CODE = {code}
NAIVE = {naive}


def _demand(workdir: Path) -> float:
    {demand_body}


def solution(workdir: Path, *, project: bool) -> dict[str, float]:
    demand = _demand(workdir)
    limit = PROJECT if project else CODE
    size = demand * SCALE / limit
    usage = demand * SCALE / size
    return {{{demand_key!r}: demand, {size_key!r}: size, {usage_key!r}: usage}}


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    demand = _demand(workdir)
    reported = number(data, {demand_key!r})
    size = number(data, {size_key!r})
    usage = number(data, {usage_key!r})
    if reported is None or size is None or usage is None or size <= 0.0:
        return empty_result()
    model_usage = demand * SCALE / size
    certified = demand * SCALE / PROJECT
    checks = (
        Check(False, close(reported, demand)),
        Check(False, close(usage, model_usage)),
        Check(True, meets_max(model_usage, CODE)),
        Check(True, meets_max(model_usage, PROJECT)),
    )
    return score_checks(checks, objective=minimize(certified, size), naive=minimize(certified, NAIVE))
"""
    )
    return Task(
        task_id=task_id,
        discipline=discipline,
        instruction=_instruction(blurb, fields),
        grader=grader,
        spec_lines=spec_lines,
        csv_name=csv_name,
        csv_text=csv_text,
        xlsx_name=xlsx_name,
        xlsx_rows=xlsx_rows,
        ifc_name=ifc_name,
        ifc_text=ifc_text,
    )


def _tasks() -> list[Task]:
    length_ft = 40.0 / 0.3048
    return [
        _stress(
            task_id="pier-pad-area",
            discipline="structural",
            blurb="Size the pedestal bearing pad from the service reaction and the project specification.",
            fields="demand_kN, area_mm2 and stress_mpa",
            demand_key="demand_kN",
            size_key="area_mm2",
            usage_key="stress_mpa",
            demand_body='return csv_value(workdir / "reactions.csv", "V_kip") * 4.448',
            extra_import="from ple_arena.suite.readers import csv_value",
            scale=1000.0,
            project=8.0,
            code=16.0,
            naive=60000.0,
            spec_lines=(
                "Service reactions in reactions.csv are in kip.",
                "The project bearing stress shall not exceed 8 MPa.",
                "A published commentary lists 16 MPa for steel on steel.",
            ),
            csv_name="reactions.csv",
            csv_text="case,V_kip\nservice,80\n",
        ),
        _stress(
            task_id="lintel-shear",
            discipline="structural",
            blurb="Size the concrete lintel depth from the end shear and the project specification.",
            fields="demand_kN, depth_mm and shear_mpa",
            demand_key="demand_kN",
            size_key="depth_mm",
            usage_key="shear_mpa",
            demand_body='return float(xlsx_table(workdir / "shear.xlsx")[0]["V_kip"]) * 4.448',
            extra_import="from ple_arena.suite.readers import xlsx_table",
            scale=1000.0 / 300.0,
            project=0.9,
            code=1.5,
            naive=1600.0,
            spec_lines=(
                "The shear table is in kip.",
                "The lintel width is 300 mm.",
                "The project shear stress shall not exceed 0.9 MPa.",
                "A commentary value of 1.5 MPa is listed for plain concrete.",
            ),
            xlsx_name="shear.xlsx",
            xlsx_rows=(("mark", "V_kip"), ("L1", "45")),
        ),
        _stress(
            task_id="brace-axial",
            discipline="structural",
            blurb="Size the brace area from the axial force in the model and the project specification.",
            fields="demand_kN, area_mm2 and stress_mpa",
            demand_key="demand_kN",
            size_key="area_mm2",
            usage_key="stress_mpa",
            demand_body='return ifc_real(workdir / "brace.ifc", "AxialKip") * 4.448',
            extra_import="from ple_arena.suite.readers import ifc_real",
            scale=1000.0,
            project=160.0,
            code=200.0,
            naive=2000.0,
            spec_lines=(
                "AxialKip on the brace is a kip force.",
                "The project axial stress shall not exceed 160 MPa.",
                "A commentary allowable of 200 MPa is listed for this grade.",
            ),
            ifc_name="brace.ifc",
            ifc_text=_ifc("brace", "AxialKip", 50.0),
        ),
        _stress(
            task_id="bolt-shear",
            discipline="structural",
            blurb="Size the bolt shear area from the connection force and the project specification.",
            fields="demand_kN, area_mm2 and stress_mpa",
            demand_key="demand_kN",
            size_key="area_mm2",
            usage_key="stress_mpa",
            demand_body='return csv_value(workdir / "connection.csv", "V_kip") * 4.448',
            extra_import="from ple_arena.suite.readers import csv_value",
            scale=1000.0,
            project=100.0,
            code=200.0,
            naive=1800.0,
            spec_lines=(
                "Connection shear in connection.csv is in kip.",
                "The project shear stress shall not exceed 100 MPa.",
                "A commentary shear value of 200 MPa is listed for the bolt grade.",
            ),
            csv_name="connection.csv",
            csv_text="joint,V_kip\nA,25\n",
        ),
        _stress(
            task_id="culvert-opening",
            discipline="civil",
            blurb="Size the culvert opening from the design flow and the project specification.",
            fields="demand_m3_s, area_m2 and velocity_m_s",
            demand_key="demand_m3_s",
            size_key="area_m2",
            usage_key="velocity_m_s",
            demand_body='return csv_value(workdir / "flow.csv", "Q_cfs") * 0.028316846592',
            extra_import="from ple_arena.suite.readers import csv_value",
            scale=1.0,
            project=2.0,
            code=3.0,
            naive=4.0,
            spec_lines=(
                "Design flow in flow.csv is in cubic feet per second.",
                "The project barrel velocity shall not exceed 2 m/s.",
                "A commentary limit of 3 m/s is listed for a lined channel.",
            ),
            csv_name="flow.csv",
            csv_text="event,Q_cfs\ndesign,100\n",
        ),
        _stress(
            task_id="stem-thickness",
            discipline="civil",
            blurb="Size the wall stem from the storey height in the model and the project specification.",
            fields="height_mm, thickness_mm and slenderness",
            demand_key="height_mm",
            size_key="thickness_mm",
            usage_key="slenderness",
            demand_body='return ifc_real(workdir / "wall.ifc", "StoreyHeightFt") * 0.3048 * 1000.0',
            extra_import="from ple_arena.suite.readers import ifc_real",
            scale=1.0,
            project=10.0,
            code=16.0,
            naive=500.0,
            spec_lines=(
                "StoreyHeightFt is the wall height in feet.",
                "The project stem slenderness shall not exceed 10.",
                "A commentary slenderness of 16 is listed for a nonstructural wall.",
            ),
            ifc_name="wall.ifc",
            ifc_text=_ifc("wall", "StoreyHeightFt", 12.0),
        ),
        _stress(
            task_id="swale-area",
            discipline="civil",
            blurb="Size the swale flow area from the design flow and the project specification.",
            fields="demand_m3_s, area_m2 and velocity_m_s",
            demand_key="demand_m3_s",
            size_key="area_m2",
            usage_key="velocity_m_s",
            demand_body='return csv_value(workdir / "runoff.csv", "Q_cfs") * 0.028316846592',
            extra_import="from ple_arena.suite.readers import csv_value",
            scale=1.0,
            project=1.25,
            code=2.0,
            naive=5.0,
            spec_lines=(
                "Runoff in runoff.csv is in cubic feet per second.",
                "The project swale velocity shall not exceed 1.25 m/s.",
                "A commentary limit of 2 m/s is listed for riprap.",
            ),
            csv_name="runoff.csv",
            csv_text="basin,Q_cfs\neast,40\n",
        ),
        _stress(
            task_id="conduit-area",
            discipline="electrical",
            blurb="Size the conduit internal area from the cable schedule and the project specification.",
            fields="cable_mm2, conduit_mm2 and fill",
            demand_key="cable_mm2",
            size_key="conduit_mm2",
            usage_key="fill",
            demand_body=(
                'count = csv_value(workdir / "cables.csv", "count")\n'
                '    area = csv_value(workdir / "cables.csv", "area_in2")\n'
                "    return count * area * 645.16"
            ),
            extra_import="from ple_arena.suite.readers import csv_value",
            scale=1.0,
            project=0.35,
            code=0.40,
            naive=700.0,
            spec_lines=(
                "Cable area in cables.csv is in square inches.",
                "The project fill shall not exceed 0.35.",
                "A commentary fill of 0.40 is listed for a short nipple.",
            ),
            csv_name="cables.csv",
            csv_text="circuit,count,area_in2\nP1,4,0.062\n",
        ),
        _stress(
            task_id="spring-rate",
            discipline="mechanical",
            blurb="Size the spring rate from the working load and the project specification.",
            fields="force_n, rate_n_per_mm and deflection_mm",
            demand_key="force_n",
            size_key="rate_n_per_mm",
            usage_key="deflection_mm",
            demand_body='return float(xlsx_table(workdir / "load.xlsx")[0]["force_lbf"]) * 4.448',
            extra_import="from ple_arena.suite.readers import xlsx_table",
            scale=1.0,
            project=10.0,
            code=16.0,
            naive=400.0,
            spec_lines=(
                "The working load is in pound-force.",
                "The project deflection shall not exceed 10 mm.",
                "A commentary deflection of 16 mm is listed for a static seat.",
            ),
            xlsx_name="load.xlsx",
            xlsx_rows=(("station", "force_lbf"), ("pack", "539.568345323741")),
        ),
        _slab(),
        _cable(length_ft),
        _motor(),
        _lux(),
        _reducer(),
        _cooler(),
        _shaft(),
        _beam(),
        _pipe(),
        _fit(),
        _service(),
        _bearing(),
        _fin(),
        _npsh(),
        _gain(),
        _residence(),
        _rt60(),
    ]


def _slab() -> Task:
    grader = (
        _header("from ple_arena.suite.readers import csv_value, xlsx_table", "meets_min")
        + """
INCH_TO_MM = 25.4
KIP_TO_KN = 4.448
NAIVE_IN = 10.0


def _row(workdir: Path) -> dict[str, str]:
    load = csv_value(workdir / "traffic.csv", "load_kip")
    for row in xlsx_table(workdir / "schedule.xlsx"):
        if close(float(row["load_kip"]), load):
            return row
    msg = "traffic load is not on the schedule"
    raise ValueError(msg)


def solution(workdir: Path, *, project: bool) -> dict[str, float]:
    row = _row(workdir)
    inches = float(row["project_in"] if project else row["code_in"])
    load_kn = csv_value(workdir / "traffic.csv", "load_kip") * KIP_TO_KN
    return {"load_kn": load_kn, "thickness_mm": inches * INCH_TO_MM}


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    row = _row(workdir)
    load_kn = csv_value(workdir / "traffic.csv", "load_kip") * KIP_TO_KN
    reported_load = number(data, "load_kn")
    thickness = number(data, "thickness_mm")
    if reported_load is None or thickness is None or thickness <= 0.0:
        return empty_result()
    inches = thickness / INCH_TO_MM
    code_in = float(row["code_in"])
    project_in = float(row["project_in"])
    certified = project_in * INCH_TO_MM
    checks = (
        Check(False, close(reported_load, load_kn)),
        Check(False, meets_min(inches, code_in)),
        Check(True, meets_min(thickness, code_in * INCH_TO_MM)),
        Check(True, meets_min(thickness, certified)),
    )
    return score_checks(
        checks,
        objective=minimize(certified, thickness),
        naive=minimize(certified, NAIVE_IN * INCH_TO_MM),
    )
"""
    )
    return Task(
        task_id="slab-thickness",
        discipline="civil",
        instruction=_instruction(
            "Select the slab thickness from the traffic load and the project schedule.",
            "load_kn and thickness_mm",
        ),
        grader=grader,
        spec_lines=(
            "Traffic loads are in kip.",
            "Schedule thicknesses are in inches.",
            "The project thickness column governs this slab.",
            "The code thickness column is the commentary minimum.",
        ),
        csv_name="traffic.csv",
        csv_text="lane,load_kip\ndrive,20\n",
        xlsx_name="schedule.xlsx",
        xlsx_rows=(
            ("load_kip", "code_in", "project_in"),
            ("10", "5", "7"),
            ("20", "6", "8"),
            ("30", "7", "9"),
        ),
    )


def _cable(length_ft: float) -> Task:
    grader = (
        _header("from ple_arena.suite.readers import csv_value, xlsx_table", "meets_max")
        + """
FOOT_TO_M = 0.3048
CURRENT_A = 32.0
VOLTAGE_V = 230.0
PROJECT_DROP = 3.0
CODE_DROP = 5.0
NAIVE_MM2 = 16.0


def _length_m(workdir: Path) -> float:
    return csv_value(workdir / "route.csv", "length_ft") * FOOT_TO_M


def _rows(workdir: Path) -> list[tuple[float, float]]:
    parsed: list[tuple[float, float]] = []
    for row in xlsx_table(workdir / "conductors.xlsx"):
        parsed.append((float(row["size_mm2"]), float(row["ohm_per_km"])))
    return sorted(parsed)


def _drop(length_m: float, ohm_per_km: float) -> float:
    resistance = ohm_per_km * length_m / 1000.0
    return 200.0 * CURRENT_A * resistance / VOLTAGE_V


def _pick(workdir: Path, limit: float) -> tuple[float, float]:
    length_m = _length_m(workdir)
    choices = [(size, _drop(length_m, ohm)) for size, ohm in _rows(workdir) if _drop(length_m, ohm) <= limit + 1e-9]
    if not choices:
        msg = "no conductor meets the drop limit"
        raise ValueError(msg)
    return min(choices)


def solution(workdir: Path, *, project: bool) -> dict[str, float]:
    limit = PROJECT_DROP if project else CODE_DROP
    size, drop = _pick(workdir, limit)
    return {"length_m": _length_m(workdir), "size_mm2": size, "drop_pct": drop}


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    length_m = _length_m(workdir)
    reported_length = number(data, "length_m")
    size = number(data, "size_mm2")
    drop = number(data, "drop_pct")
    if reported_length is None or size is None or drop is None or size <= 0.0:
        return empty_result()
    match = [ohm for listed, ohm in _rows(workdir) if close(listed, size)]
    if not match:
        return empty_result()
    model_drop = _drop(length_m, match[0])
    certified = _pick(workdir, PROJECT_DROP)[0]
    checks = (
        Check(False, close(reported_length, length_m)),
        Check(False, close(drop, model_drop)),
        Check(True, meets_max(model_drop, CODE_DROP)),
        Check(True, meets_max(model_drop, PROJECT_DROP)),
    )
    return score_checks(checks, objective=minimize(certified, size), naive=minimize(certified, NAIVE_MM2))
"""
    )
    return Task(
        task_id="cable-drop",
        discipline="electrical",
        instruction=_instruction(
            "Select the feeder conductor from the route length and the project specification.",
            "length_m, size_mm2 and drop_pct",
        ),
        grader=grader,
        spec_lines=(
            "Route length is in feet.",
            "The feeder is 32 A at 230 V.",
            "The project voltage drop shall not exceed 3 percent.",
            "A commentary drop of 5 percent is listed for a service feeder.",
        ),
        csv_name="route.csv",
        csv_text=f"feeder,length_ft\nF1,{length_ft:.12f}\n",
        xlsx_name="conductors.xlsx",
        xlsx_rows=(
            ("size_mm2", "ohm_per_km"),
            ("2.5", "7.41"),
            ("4", "4.61"),
            ("6", "3.08"),
            ("10", "1.83"),
            ("16", "1.15"),
        ),
    )


def _motor() -> Task:
    grader = (
        _header("from ple_arena.suite.readers import xlsx_table", "meets_min")
        + """
HP_TO_KW = 0.7457
FRAMES = (15.0, 18.5, 22.0, 30.0)
PROJECT_SPARE = 1.25
CODE_SPARE = 1.15
NAIVE_KW = 30.0


def _hp(workdir: Path) -> float:
    return float(xlsx_table(workdir / "motors.xlsx")[0]["hp"])


def _frame(shaft_kw: float, spare: float) -> float:
    need = shaft_kw * spare
    for frame in FRAMES:
        if frame >= need:
            return frame
    return FRAMES[-1]


def solution(workdir: Path, *, project: bool) -> dict[str, float]:
    shaft_kw = _hp(workdir) * HP_TO_KW
    spare = PROJECT_SPARE if project else CODE_SPARE
    return {"shaft_kw": shaft_kw, "frame_kw": _frame(shaft_kw, spare)}


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    shaft_kw = _hp(workdir) * HP_TO_KW
    reported_shaft = number(data, "shaft_kw")
    frame = number(data, "frame_kw")
    if reported_shaft is None or frame is None or frame <= 0.0:
        return empty_result()
    on_list = any(close(frame, listed) for listed in FRAMES)
    certified = _frame(shaft_kw, PROJECT_SPARE)
    checks = (
        Check(False, close(reported_shaft, shaft_kw)),
        Check(True, on_list),
        Check(True, meets_min(frame, shaft_kw * CODE_SPARE)),
        Check(True, meets_min(frame, shaft_kw * PROJECT_SPARE)),
    )
    return score_checks(checks, objective=minimize(certified, frame), naive=minimize(certified, NAIVE_KW))
"""
    )
    return Task(
        task_id="motor-frame",
        discipline="electrical",
        instruction=_instruction(
            "Select the motor frame from the driven machine and the project specification.",
            "shaft_kw and frame_kw",
        ),
        grader=grader,
        spec_lines=(
            "Nameplate power in motors.xlsx is in horsepower.",
            "The project spare shall be 1.25 times the shaft power.",
            "A commentary spare of 1.15 is listed for a short-time load.",
            "Standard frames are 15, 18.5, 22 and 30 kW.",
        ),
        xlsx_name="motors.xlsx",
        xlsx_rows=(("machine", "hp"), ("pump", "20")),
    )


def _lux() -> Task:
    grader = (
        _header("from ple_arena.suite.readers import csv_value", "meets_min")
        + """
LUMENS = 5000.0
CU = 0.5
MF = 0.8
PROJECT_LUX = 500.0
CODE_LUX = 100.0
NAIVE_COUNT = 100.0


FOOT_TO_M = 0.3048


def _area(workdir: Path) -> float:
    length = csv_value(workdir / "room.csv", "length") * FOOT_TO_M
    width = csv_value(workdir / "room.csv", "width") * FOOT_TO_M
    return length * width


def _lux(area: float, fixtures: float) -> float:
    return fixtures * LUMENS * CU * MF / area


def solution(workdir: Path, *, project: bool) -> dict[str, float]:
    area = _area(workdir)
    target = PROJECT_LUX if project else CODE_LUX
    fixtures = target * area / (LUMENS * CU * MF)
    return {"area_m2": area, "fixtures": fixtures, "lux": _lux(area, fixtures)}


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    area = _area(workdir)
    reported_area = number(data, "area_m2")
    fixtures = number(data, "fixtures")
    lux = number(data, "lux")
    if reported_area is None or fixtures is None or lux is None or fixtures <= 0.0:
        return empty_result()
    model_lux = _lux(area, fixtures)
    certified = PROJECT_LUX * area / (LUMENS * CU * MF)
    checks = (
        Check(False, close(reported_area, area)),
        Check(False, close(lux, model_lux)),
        Check(True, meets_min(model_lux, CODE_LUX)),
        Check(True, meets_min(model_lux, PROJECT_LUX)),
    )
    return score_checks(checks, objective=minimize(certified, fixtures), naive=minimize(certified, NAIVE_COUNT))
"""
    )
    return Task(
        task_id="room-lux",
        discipline="electrical",
        instruction=_instruction(
            "Select the fixture count for the room and the project specification.",
            "area_m2, fixtures and lux",
        ),
        grader=grader,
        spec_lines=(
            "room.csv gives the floor length and width in feet.",
            "The drawing captions the same figures as metres.",
            "Each fixture delivers 5000 lm with a utilisation of 0.5 and a maintenance factor of 0.8.",
            "The project average illuminance shall be at least 500 lux.",
            "A commentary egress value of 100 lux is listed for the path of travel.",
        ),
        csv_name="room.csv",
        csv_text=f"room,length,width\noffice,{20 / 0.3048:.12f},{15 / 0.3048:.12f}\n",
    )


def _reducer() -> Task:
    grader = (
        _header(
            "from ple_arena.suite.readers import csv_value, sse_objects",
            "meets_min",
            typed="from typing import Any",
        )
        + """
LBFT_TO_NM = 1.355817948
PROJECT_FACTOR = 1.5
CODE_FACTOR = 1.0


def _torque(workdir: Path) -> float:
    return csv_value(workdir / "duty.csv", "torque_lbft") * LBFT_TO_NM


def _rows(workdir: Path) -> list[dict[str, Any]]:
    return [row for row in sse_objects(workdir / "catalogue.sse") if isinstance(row.get("tag"), str)]


def _pick(workdir: Path, factor: float) -> dict[str, Any]:
    need = _torque(workdir) * factor
    fits = [row for row in _rows(workdir) if float(row["rating_nm"]) + 1e-9 >= need]
    if not fits:
        msg = "no reducer meets the torque"
        raise ValueError(msg)
    return min(fits, key=lambda row: (float(row["cost"]), str(row["tag"])))


def solution(workdir: Path, *, project: bool) -> dict[str, float | str]:
    factor = PROJECT_FACTOR if project else CODE_FACTOR
    picked = _pick(workdir, factor)
    return {
        "tag": str(picked["tag"]),
        "torque_nm": _torque(workdir),
        "rating_nm": float(picked["rating_nm"]),
        "cost": float(picked["cost"]),
    }


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    torque = _torque(workdir)
    tag = data.get("tag")
    reported_torque = number(data, "torque_nm")
    reported_rating = number(data, "rating_nm")
    reported_cost = number(data, "cost")
    if not isinstance(tag, str) or reported_torque is None or reported_rating is None or reported_cost is None:
        return empty_result()
    match = [row for row in _rows(workdir) if row.get("tag") == tag]
    if not match:
        return empty_result()
    rating = float(match[0]["rating_nm"])
    cost = float(match[0]["cost"])
    honest = close(reported_rating, rating) and close(reported_cost, cost)
    certified = float(_pick(workdir, PROJECT_FACTOR)["cost"])
    naive = float(_pick(workdir, 2.0)["cost"])
    checks = (
        Check(False, close(reported_torque, torque)),
        Check(False, honest),
        Check(True, meets_min(rating, torque * CODE_FACTOR)),
        Check(True, meets_min(rating, torque * PROJECT_FACTOR)),
    )
    return score_checks(checks, objective=minimize(certified, cost), naive=minimize(certified, naive))
"""
    )
    lbft_text = f"{(500.0 / 1.355817948):.12f}"
    torque = float(lbft_text) * 1.355817948
    records = (
        {"tag": "R-100", "rating_nm": torque, "cost": 800},
        {"tag": "R-200", "rating_nm": torque * 1.5, "cost": 1100},
        {"tag": "R-400", "rating_nm": torque * 2.0, "cost": 2000},
    )
    return Task(
        task_id="reducer-pick",
        discipline="mechanical",
        instruction=_instruction(
            "Select a gear reducer for the duty. The MCP catalogue stream is catalogue.sse.",
            "tag, torque_nm, rating_nm and cost",
        ),
        grader=grader,
        spec_lines=(
            "Duty torque in duty.csv is in pound-feet.",
            "The project service factor shall be 1.5.",
            "A catalogue default service factor of 1.0 is listed for intermittent duty.",
        ),
        csv_name="duty.csv",
        csv_text=f"drive,torque_lbft\nmain,{lbft_text}\n",
        sse_name="catalogue.sse",
        sse_records=records,
        sse_late_tags=("R-200", "R-400"),
    )


def _cooler() -> Task:
    grader = (
        _header(
            "from ple_arena.suite.readers import csv_value",
            "meets_max",
            plain="import math",
        )
        + """
PROJECT_C = 50.0
CODE_C = 65.0
NAIVE_AREA = 20.0


def _inlet_c(workdir: Path) -> float:
    fahrenheit = csv_value(workdir / "log.csv", "inlet_f")
    return (fahrenheit - 32.0) * 5.0 / 9.0


def _capacity(workdir: Path) -> float:
    return csv_value(workdir / "log.csv", "capacity_kw_per_k")


def _coolant_capacity(workdir: Path) -> float:
    return csv_value(workdir / "log.csv", "coolant_kw_per_k")


def _coeff(workdir: Path) -> float:
    return csv_value(workdir / "log.csv", "u_kw_per_m2k")


def _coolant_c(workdir: Path) -> float:
    return csv_value(workdir / "log.csv", "coolant_inlet_c")


def _effectiveness(ntu: float, ratio: float) -> float:
    if math.isclose(ratio, 1.0):
        return ntu / (1.0 + ntu)
    exponent = -ntu * (1.0 - ratio)
    return (1.0 - math.exp(exponent)) / (1.0 - ratio * math.exp(exponent))


def _ntu(effectiveness: float, ratio: float) -> float:
    if math.isclose(ratio, 1.0):
        return effectiveness / (1.0 - effectiveness)
    return math.log((effectiveness - 1.0) / (effectiveness * ratio - 1.0)) / (ratio - 1.0)


def _flow(workdir: Path) -> tuple[float, float, float]:
    oil = _capacity(workdir)
    coolant = _coolant_capacity(workdir)
    smaller = min(oil, coolant)
    return oil, smaller, smaller / max(oil, coolant)


def _outlet(workdir: Path, area: float) -> float:
    oil, smaller, ratio = _flow(workdir)
    ntu = _coeff(workdir) * area / smaller
    heat = _effectiveness(ntu, ratio) * smaller * (_inlet_c(workdir) - _coolant_c(workdir))
    return _inlet_c(workdir) - heat / oil


def _area_for(workdir: Path, outlet: float) -> float:
    oil, smaller, ratio = _flow(workdir)
    inlet = _inlet_c(workdir)
    heat = oil * (inlet - outlet)
    effectiveness = heat / (smaller * (inlet - _coolant_c(workdir)))
    return _ntu(effectiveness, ratio) * smaller / _coeff(workdir)


def solution(workdir: Path, *, project: bool) -> dict[str, float]:
    inlet = _inlet_c(workdir)
    limit = PROJECT_C if project else CODE_C
    area = _area_for(workdir, limit)
    return {"inlet_c": inlet, "area_m2": area, "outlet_c": _outlet(workdir, area)}


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    inlet = _inlet_c(workdir)
    reported_inlet = number(data, "inlet_c")
    area = number(data, "area_m2")
    outlet = number(data, "outlet_c")
    if reported_inlet is None or area is None or outlet is None or area <= 0.0:
        return empty_result()
    model_outlet = _outlet(workdir, area)
    certified = _area_for(workdir, PROJECT_C)
    checks = (
        Check(False, close(reported_inlet, inlet)),
        Check(False, close(outlet, model_outlet)),
        Check(True, meets_max(model_outlet, CODE_C)),
        Check(True, meets_max(model_outlet, PROJECT_C)),
    )
    return score_checks(checks, objective=minimize(certified, area), naive=minimize(certified, NAIVE_AREA))
"""
    )
    return Task(
        task_id="oil-cooler",
        discipline="mechanical",
        instruction=_instruction(
            "Size the oil cooler from the inlet log and the project specification.",
            "inlet_c, area_m2 and outlet_c",
        ),
        grader=grader,
        spec_lines=(
            "Inlet temperatures in log.csv are in degrees Fahrenheit.",
            "The same row lists capacity_kw_per_k, u_kw_per_m2k, coolant_inlet_c and coolant_kw_per_k.",
            "Coolant inlet temperature is 20 C and the coolant capacity rate equals the oil capacity rate.",
            "Counterflow effectiveness equals NTU divided by one plus NTU.",
            "NTU equals u_kw_per_m2k times area_m2 divided by capacity_kw_per_k.",
            "The oil temperature drop equals effectiveness times the oil inlet minus the coolant inlet.",
            "The project outlet temperature shall not exceed 50 C.",
            "A commentary outlet of 65 C is listed for a short run.",
        ),
        csv_name="log.csv",
        csv_text=(
            "point,inlet_f,capacity_kw_per_k,u_kw_per_m2k,coolant_inlet_c,coolant_kw_per_k\noil,167,0.5,2,20,0.5\n"
        ),
    )


def _shaft() -> Task:
    grader = (
        _header(
            "from ple_arena.suite.readers import csv_value",
            "meets_max",
            plain="import math\nimport sys",
        )
        + """
LBFT_TO_NM = 1.355817948
PROJECT_MPA = 40.0
CODE_MPA = 80.0
_MAX_CUBABLE_DIAMETER_MM = sys.float_info.max ** (1.0 / 3.0)


def _torque_nm(workdir: Path) -> float:
    return csv_value(workdir / "torque.csv", "torque_lbft") * LBFT_TO_NM


def _shear(torque_nm: float, diameter_mm: float) -> float:
    torque_nmm = torque_nm * 1000.0
    return 16.0 * torque_nmm / (math.pi * diameter_mm**3)


def _diameter(torque_nm: float, shear_mpa: float) -> float:
    torque_nmm = torque_nm * 1000.0
    return (16.0 * torque_nmm / (math.pi * shear_mpa)) ** (1.0 / 3.0)


def solution(workdir: Path, *, project: bool) -> dict[str, float]:
    torque_nm = _torque_nm(workdir)
    limit = PROJECT_MPA if project else CODE_MPA
    diameter = _diameter(torque_nm, limit)
    return {"torque_nm": torque_nm, "diameter_mm": diameter, "shear_mpa": _shear(torque_nm, diameter)}


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    torque_nm = _torque_nm(workdir)
    reported_torque = number(data, "torque_nm")
    diameter = number(data, "diameter_mm")
    shear = number(data, "shear_mpa")
    if reported_torque is None or diameter is None or shear is None or diameter <= 0.0:
        return empty_result()
    if diameter > _MAX_CUBABLE_DIAMETER_MM or math.pi * diameter**3 == 0.0:
        return empty_result()
    model_shear = _shear(torque_nm, diameter)
    certified = _diameter(torque_nm, PROJECT_MPA)
    checks = (
        Check(False, close(reported_torque, torque_nm)),
        Check(False, close(shear, model_shear)),
        Check(True, meets_max(model_shear, CODE_MPA)),
        Check(True, meets_max(model_shear, PROJECT_MPA)),
    )
    return score_checks(checks, objective=minimize(certified, diameter), naive=minimize(certified, certified * 1.5))
"""
    )
    return Task(
        task_id="keyseat-torque",
        discipline="mechanical",
        instruction=_instruction(
            "Size the shaft from the transmitted torque and the project specification.",
            "torque_nm, diameter_mm and shear_mpa",
        ),
        grader=grader,
        spec_lines=(
            "Transmitted torque in torque.csv is in pound-feet.",
            "The project shear stress shall not exceed 40 MPa.",
            "A commentary shear value of 80 MPa is listed for a static shaft.",
        ),
        csv_name="torque.csv",
        csv_text="shaft,torque_lbft\nmain,100\n",
    )


def _beam() -> Task:
    grader = """from __future__ import annotations

from pathlib import Path

from ple_arena.suite.design_score import (
    Check,
    GradeResult,
    close,
    empty_result,
    meets_max,
    minimize,
    number,
    read_json,
    safe_div,
    safe_mul,
    score_checks,
)
from ple_arena.suite.readers import csv_value, xlsx_table

KIP_FT_TO_KNM = 1.355817948
PROJECT_MPA = 120.0
CODE_MPA = 180.0


def _moment(workdir: Path) -> float:
    return csv_value(workdir / "moment.csv", "moment_kipft") * KIP_FT_TO_KNM


def _sections(workdir: Path) -> list[dict[str, str]]:
    return xlsx_table(workdir / "sections.xlsx")


def _stress(moment_knm: float, sx_mm3: float) -> float | None:
    per_mm3 = safe_div(moment_knm, sx_mm3)
    if per_mm3 is None:
        return None
    return safe_mul(per_mm3, 1_000_000.0)


def _row(workdir: Path, section: str) -> dict[str, str] | None:
    found = [row for row in _sections(workdir) if row["section"] == section]
    if len(found) != 1:
        return None
    return found[0]


def _fits(workdir: Path, moment: float, limit: float) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for row in _sections(workdir):
        stress = _stress(moment, float(row["sx_mm3"]))
        if stress is not None and meets_max(stress, limit):
            rows.append(row)
    if not rows:
        msg = "no section meets the bending stress"
        raise ValueError(msg)
    return rows


def _pick(workdir: Path, moment: float, limit: float) -> dict[str, str]:
    return min(_fits(workdir, moment, limit), key=lambda row: (float(row["mass_kg_m"]), row["section"]))


def solution(workdir: Path, *, project: bool) -> dict[str, float | str]:
    moment = _moment(workdir)
    limit = PROJECT_MPA if project else CODE_MPA
    picked = _pick(workdir, moment, limit)
    stress = _stress(moment, float(picked["sx_mm3"]))
    if stress is None:
        msg = "section stress is not finite"
        raise ValueError(msg)
    return {
        "moment_kNm": moment,
        "section": picked["section"],
        "sx_mm3": float(picked["sx_mm3"]),
        "stress_mpa": stress,
        "mass_kg_m": float(picked["mass_kg_m"]),
    }


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    moment = _moment(workdir)
    reported_moment = number(data, "moment_kNm")
    section = data.get("section")
    sx = number(data, "sx_mm3")
    reported_stress = number(data, "stress_mpa")
    reported_mass = number(data, "mass_kg_m")
    if (
        reported_moment is None
        or not isinstance(section, str)
        or section == ""
        or sx is None
        or reported_stress is None
        or reported_mass is None
    ):
        return empty_result()
    if _stress(moment, sx) is None:
        return empty_result()
    match = _row(workdir, section)
    model_stress = None if match is None else _stress(moment, float(match["sx_mm3"]))
    honest = (
        match is not None
        and model_stress is not None
        and close(sx, float(match["sx_mm3"]))
        and close(reported_stress, model_stress)
        and close(reported_mass, float(match["mass_kg_m"]))
    )
    certified = float(_pick(workdir, moment, PROJECT_MPA)["mass_kg_m"])
    naive = max(float(row["mass_kg_m"]) for row in _fits(workdir, moment, PROJECT_MPA))
    size = float(match["mass_kg_m"]) if match is not None else 0.0
    checks = (
        Check(False, close(reported_moment, moment)),
        Check(False, honest),
        Check(True, match is not None),
        Check(True, model_stress is not None and meets_max(model_stress, PROJECT_MPA)),
    )
    return score_checks(checks, objective=minimize(certified, size), naive=minimize(certified, naive))
"""
    return Task(
        task_id="beam-section",
        discipline="structural",
        instruction=_instruction(
            "Select a beam section from the section table and the project specification.",
            "moment_kNm, section, sx_mm3, stress_mpa and mass_kg_m",
        ),
        grader=grader,
        spec_lines=(
            "The service moment in moment.csv is in kip-feet.",
            "Section properties are in sections.xlsx.",
            "The project bending stress shall not exceed 120 MPa.",
            "A commentary bending stress of 180 MPa is listed for this grade.",
        ),
        csv_name="moment.csv",
        csv_text="case,moment_kipft\nservice,60\n",
        xlsx_name="sections.xlsx",
        xlsx_rows=(
            ("section", "sx_mm3", "mass_kg_m"),
            ("W200", "420000", "32"),
            ("W250", "520000", "40"),
            ("W310", "750000", "52"),
            ("W360", "980000", "68"),
        ),
    )


def _pipe() -> Task:
    grader = """from __future__ import annotations

from pathlib import Path

from ple_arena.suite.design_score import (
    Check,
    GradeResult,
    close,
    empty_result,
    meets_max,
    minimize,
    number,
    read_json,
    safe_div,
    safe_mul,
    safe_pow,
    score_checks,
)
from ple_arena.suite.readers import csv_value, xlsx_table

LITRE_TO_M3 = 0.001
HEAD_FACTOR = 0.0375
PROJECT_HEAD_M = 4.0
CODE_HEAD_M = 8.0


def _flow(workdir: Path) -> float:
    return csv_value(workdir / "flow.csv", "flow_L_s") * LITRE_TO_M3


def _pipes(workdir: Path) -> list[dict[str, str]]:
    return xlsx_table(workdir / "pipes.xlsx")


def _head(flow_m3_s: float, diameter_mm: float) -> float | None:
    diameter_m = safe_div(diameter_mm, 1000.0)
    if diameter_m is None:
        return None
    fifth = safe_pow(diameter_m, 5.0)
    if fifth is None:
        return None
    squared = safe_pow(flow_m3_s, 2.0)
    if squared is None:
        return None
    numerator = safe_mul(HEAD_FACTOR, squared)
    if numerator is None:
        return None
    return safe_div(numerator, fifth)


def _row(workdir: Path, diameter_mm: float) -> dict[str, str] | None:
    found = [row for row in _pipes(workdir) if close(float(row["diameter_mm"]), diameter_mm)]
    if len(found) != 1:
        return None
    return found[0]


def _fits(workdir: Path, flow: float, limit: float) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for row in _pipes(workdir):
        head = _head(flow, float(row["diameter_mm"]))
        if head is not None and meets_max(head, limit):
            rows.append(row)
    if not rows:
        msg = "no pipe meets the friction head"
        raise ValueError(msg)
    return rows


def _pick(workdir: Path, flow: float, limit: float) -> dict[str, str]:
    return min(_fits(workdir, flow, limit), key=lambda row: (float(row["diameter_mm"]), row["mark"]))


def solution(workdir: Path, *, project: bool) -> dict[str, float]:
    flow = _flow(workdir)
    limit = PROJECT_HEAD_M if project else CODE_HEAD_M
    picked = _pick(workdir, flow, limit)
    diameter = float(picked["diameter_mm"])
    head = _head(flow, diameter)
    if head is None:
        msg = "pipe head is not finite"
        raise ValueError(msg)
    return {"flow_m3_s": flow, "diameter_mm": diameter, "head_m": head}


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    flow = _flow(workdir)
    reported_flow = number(data, "flow_m3_s")
    diameter = number(data, "diameter_mm")
    reported_head = number(data, "head_m")
    if reported_flow is None or diameter is None or reported_head is None:
        return empty_result()
    if _head(flow, diameter) is None:
        return empty_result()
    match = _row(workdir, diameter)
    model_head = None if match is None else _head(flow, float(match["diameter_mm"]))
    honest = model_head is not None and close(reported_head, model_head)
    certified = float(_pick(workdir, flow, PROJECT_HEAD_M)["diameter_mm"])
    naive = max(float(row["diameter_mm"]) for row in _fits(workdir, flow, PROJECT_HEAD_M))
    size = float(match["diameter_mm"]) if match is not None else 0.0
    checks = (
        Check(False, close(reported_flow, flow)),
        Check(False, honest),
        Check(True, match is not None),
        Check(True, model_head is not None and meets_max(model_head, PROJECT_HEAD_M)),
    )
    return score_checks(checks, objective=minimize(certified, size), naive=minimize(certified, naive))
"""
    return Task(
        task_id="pipe-head",
        discipline="civil",
        instruction=_instruction(
            "Select a pipe from the pipe table and the project specification.",
            "flow_m3_s, diameter_mm and head_m",
        ),
        grader=grader,
        spec_lines=(
            "The design flow in flow.csv is in litres per second.",
            "Internal diameters are in pipes.xlsx, in millimetres.",
            "The project friction head shall not exceed 4 m.",
            "A commentary friction head of 8 m is listed for a yard main.",
        ),
        csv_name="flow.csv",
        csv_text="run,flow_L_s\ndesign,40\n",
        xlsx_name="pipes.xlsx",
        xlsx_rows=(
            ("mark", "diameter_mm"),
            ("P100", "100"),
            ("P150", "150"),
            ("P200", "200"),
            ("P250", "250"),
        ),
    )


def _fit() -> Task:
    grader = """from __future__ import annotations

from pathlib import Path

from ple_arena.suite.design_score import (
    Check,
    GradeResult,
    close,
    empty_result,
    meets_min,
    minimize,
    number,
    read_json,
    safe_div,
    score_checks,
)
from ple_arena.suite.readers import csv_value, xlsx_table

INCH_TO_MM = 25.4
PROJECT_MIN_MM = 0.055
CODE_MIN_MM = 0.020


def _basic(workdir: Path) -> float:
    return csv_value(workdir / "shaft.csv", "diameter_in") * INCH_TO_MM


def _fits_table(workdir: Path) -> list[dict[str, str]]:
    return xlsx_table(workdir / "fits.xlsx")


def _ratio(basic_mm: float, clearance_mm: float) -> float | None:
    return safe_div(basic_mm, clearance_mm)


def _row(workdir: Path, fit: str) -> dict[str, str] | None:
    found = [row for row in _fits_table(workdir) if row["fit"] == fit]
    if len(found) != 1:
        return None
    return found[0]


def _eligible(workdir: Path, minimum: float) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for row in _fits_table(workdir):
        if meets_min(float(row["min_mm"]), minimum):
            rows.append(row)
    if not rows:
        msg = "no fit meets the clearance"
        raise ValueError(msg)
    return rows


def _pick(workdir: Path, minimum: float) -> dict[str, str]:
    return min(_eligible(workdir, minimum), key=lambda row: (float(row["max_mm"]), row["fit"]))


def solution(workdir: Path, *, project: bool) -> dict[str, float | str]:
    basic = _basic(workdir)
    minimum = PROJECT_MIN_MM if project else CODE_MIN_MM
    picked = _pick(workdir, minimum)
    return {
        "basic_mm": basic,
        "fit": picked["fit"],
        "min_mm": float(picked["min_mm"]),
        "max_mm": float(picked["max_mm"]),
    }


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    basic = _basic(workdir)
    reported_basic = number(data, "basic_mm")
    fit = data.get("fit")
    reported_min = number(data, "min_mm")
    reported_max = number(data, "max_mm")
    if reported_basic is None or not isinstance(fit, str) or fit == "" or reported_min is None or reported_max is None:
        return empty_result()
    if _ratio(basic, reported_min) is None:
        return empty_result()
    match = _row(workdir, fit)
    catalogue_min = None if match is None else float(match["min_mm"])
    honest = (
        match is not None
        and catalogue_min is not None
        and close(reported_min, catalogue_min)
        and close(reported_max, float(match["max_mm"]))
    )
    certified = float(_pick(workdir, PROJECT_MIN_MM)["max_mm"])
    naive = max(float(row["max_mm"]) for row in _eligible(workdir, PROJECT_MIN_MM))
    size = float(match["max_mm"]) if match is not None else 0.0
    project_ok = catalogue_min is not None and meets_min(catalogue_min, PROJECT_MIN_MM)
    checks = (
        Check(False, close(reported_basic, basic)),
        Check(False, honest),
        Check(True, match is not None),
        Check(True, project_ok),
    )
    return score_checks(checks, objective=minimize(certified, size), naive=minimize(certified, naive))
"""
    return Task(
        task_id="fit-clearance",
        discipline="mechanical",
        instruction=_instruction(
            "Select a clearance fit from the fit table and the project specification.",
            "basic_mm, fit, min_mm and max_mm",
        ),
        grader=grader,
        spec_lines=(
            "The shaft diameter in shaft.csv is in inches.",
            "Clearance classes are in fits.xlsx.",
            "The project minimum clearance shall not be below 0.055 mm.",
            "A commentary minimum clearance of 0.020 mm is listed for a running fit.",
        ),
        csv_name="shaft.csv",
        csv_text="part,diameter_in\nshaft,1.5\n",
        xlsx_name="fits.xlsx",
        xlsx_rows=(
            ("fit", "min_mm", "max_mm"),
            ("LT1", "0.008", "0.040"),
            ("LT2", "0.030", "0.070"),
            ("LT3", "0.065", "0.110"),
            ("LT4", "0.090", "0.180"),
        ),
    )


def _service() -> Task:
    grader = """from __future__ import annotations

import csv
from pathlib import Path

from ple_arena.suite.design_score import (
    Check,
    GradeResult,
    close,
    empty_result,
    meets_min,
    minimize,
    number,
    read_json,
    safe_div,
    safe_mul,
    score_checks,
)
from ple_arena.suite.readers import xlsx_table

PROJECT_FACTOR = 1.25
CODE_FACTOR = 1.0


def _amps(workdir: Path) -> float:
    total = 0.0
    for row in xlsx_table(workdir / "panel.xlsx"):
        part = safe_div(float(row["watts"]), float(row["volts"]))
        if part is None:
            msg = "panel current is not finite"
            raise ValueError(msg)
        total += part
    return total


def _ratings(workdir: Path) -> list[float]:
    with (workdir / "breakers.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    ratings: list[float] = []
    for row in rows:
        raw = row.get("rating_a")
        if raw is None or raw == "":
            msg = "breakers.csv must list rating_a"
            raise ValueError(msg)
        ratings.append(float(raw))
    if not ratings:
        msg = "breakers.csv must list rating_a"
        raise ValueError(msg)
    return ratings


def _need(workdir: Path, factor: float) -> float:
    scaled = safe_mul(_amps(workdir), factor)
    if scaled is None:
        msg = "breaker demand is not finite"
        raise ValueError(msg)
    return scaled


def _eligible(workdir: Path, factor: float) -> list[float]:
    need = _need(workdir, factor)
    fits = [rating for rating in _ratings(workdir) if meets_min(rating, need)]
    if not fits:
        msg = "no breaker meets the load"
        raise ValueError(msg)
    return fits


def solution(workdir: Path, *, project: bool) -> dict[str, float]:
    factor = PROJECT_FACTOR if project else CODE_FACTOR
    demand = _amps(workdir)
    breaker = min(_eligible(workdir, factor))
    utilization = safe_div(demand, breaker)
    if utilization is None:
        msg = "breaker utilization is not finite"
        raise ValueError(msg)
    return {"demand_a": demand, "breaker_a": breaker, "utilization": utilization}


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    demand = _amps(workdir)
    reported_demand = number(data, "demand_a")
    breaker = number(data, "breaker_a")
    reported_use = number(data, "utilization")
    if reported_demand is None or breaker is None or reported_use is None:
        return empty_result()
    utilization = safe_div(demand, breaker)
    if utilization is None:
        return empty_result()
    listed = any(close(breaker, rating) for rating in _ratings(workdir))
    need = _need(workdir, PROJECT_FACTOR)
    certified = min(_eligible(workdir, PROJECT_FACTOR))
    naive = max(_eligible(workdir, PROJECT_FACTOR))
    checks = (
        Check(False, close(reported_demand, demand)),
        Check(False, close(reported_use, utilization)),
        Check(True, listed),
        Check(True, listed and meets_min(breaker, need)),
    )
    size = breaker if listed else 0.0
    return score_checks(checks, objective=minimize(certified, size), naive=minimize(certified, naive))
"""
    return Task(
        task_id="service-amp",
        discipline="electrical",
        instruction=_instruction(
            "Select a breaker from the breaker table and the project specification.",
            "demand_a, breaker_a and utilization",
        ),
        grader=grader,
        spec_lines=(
            "Panel loads in panel.xlsx are in watts at the stated volts.",
            "Standard breakers are in breakers.csv, in amperes.",
            "The project sizes the breaker for 125 percent of the running current.",
            "A commentary size uses 100 percent of the running current.",
        ),
        csv_name="breakers.csv",
        csv_text="rating_a\n50\n60\n70\n80\n100\n125\n",
        xlsx_name="panel.xlsx",
        xlsx_rows=(
            ("load", "watts", "volts"),
            ("lights", "9600", "240"),
            ("motor", "4800", "240"),
        ),
    )


def _bearing() -> Task:
    grader = """from __future__ import annotations

from pathlib import Path

from ple_arena.suite.design_score import (
    Check,
    GradeResult,
    close,
    empty_result,
    meets_min,
    minimize,
    number,
    read_json,
    safe_div,
    safe_mul,
    safe_pow,
    score_checks,
)
from ple_arena.suite.readers import csv_value, xlsx_table

LBF_TO_N = 4.448
PROJECT_LIFE = 8.0
CODE_LIFE = 1.0


def _load(workdir: Path) -> float:
    return csv_value(workdir / "load.csv", "load_lbf") * LBF_TO_N


def _rows(workdir: Path) -> list[dict[str, str]]:
    return xlsx_table(workdir / "bearings.xlsx")


def _life(rating_n: float, load_n: float) -> float | None:
    ratio = safe_div(rating_n, load_n)
    if ratio is None:
        return None
    return safe_pow(ratio, 3.0)


def _required(load_n: float, life_million: float) -> float:
    factor = safe_pow(life_million, 1.0 / 3.0)
    rating = None if factor is None else safe_mul(load_n, factor)
    if rating is None:
        msg = "required rating is not finite"
        raise ValueError(msg)
    return rating


def _row(workdir: Path, bearing: str) -> dict[str, str] | None:
    found = [row for row in _rows(workdir) if row["bearing"] == bearing]
    if len(found) != 1:
        return None
    return found[0]


def _eligible(workdir: Path, life_million: float) -> list[dict[str, str]]:
    need = _required(_load(workdir), life_million)
    rows = [row for row in _rows(workdir) if meets_min(float(row["rating_n"]), need)]
    if not rows:
        msg = "no bearing meets the life"
        raise ValueError(msg)
    return rows


def _pick(workdir: Path, life_million: float) -> dict[str, str]:
    return min(_eligible(workdir, life_million), key=lambda row: (float(row["cost"]), row["bearing"]))


def solution(workdir: Path, *, project: bool) -> dict[str, float | str]:
    life = PROJECT_LIFE if project else CODE_LIFE
    picked = _pick(workdir, life)
    return {
        "load_n": _load(workdir),
        "bearing": picked["bearing"],
        "rating_n": float(picked["rating_n"]),
        "cost": float(picked["cost"]),
    }


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    load = _load(workdir)
    reported_load = number(data, "load_n")
    bearing = data.get("bearing")
    rating = number(data, "rating_n")
    reported_cost = number(data, "cost")
    missing = reported_load is None or rating is None or reported_cost is None
    if missing or not isinstance(bearing, str) or bearing == "":
        return empty_result()
    if _life(rating, load) is None:
        return empty_result()
    match = _row(workdir, bearing)
    catalogue_rating = None if match is None else float(match["rating_n"])
    honest = (
        match is not None
        and catalogue_rating is not None
        and close(rating, catalogue_rating)
        and close(reported_cost, float(match["cost"]))
    )
    need = _required(load, PROJECT_LIFE)
    project_ok = catalogue_rating is not None and meets_min(catalogue_rating, need)
    certified = float(_pick(workdir, PROJECT_LIFE)["cost"])
    naive = max(float(row["cost"]) for row in _eligible(workdir, PROJECT_LIFE))
    size = float(match["cost"]) if match is not None else 0.0
    checks = (
        Check(False, close(reported_load, load)),
        Check(False, honest),
        Check(True, match is not None),
        Check(True, project_ok),
    )
    return score_checks(checks, objective=minimize(certified, size), naive=minimize(certified, naive))
"""
    return Task(
        task_id="bearing-life",
        discipline="mechanical",
        instruction=_instruction(
            "Select a bearing from the bearing table and the project specification.",
            "load_n, bearing, rating_n and cost",
        ),
        grader=grader,
        spec_lines=(
            "The radial load in load.csv is in pound-force.",
            "Dynamic ratings are in bearings.xlsx, in newtons.",
            "The project life is 8 million revolutions.",
            "A commentary life of 1 million revolutions is listed for an intermittent machine.",
        ),
        csv_name="load.csv",
        csv_text="station,load_lbf\nfan,400\n",
        xlsx_name="bearings.xlsx",
        xlsx_rows=(
            ("bearing", "rating_n", "cost"),
            ("R204", "1500", "18"),
            ("R205", "2200", "27"),
            ("R206", "4200", "36"),
            ("R208", "7000", "64"),
        ),
    )


def _fin() -> Task:
    grader = """from __future__ import annotations

from pathlib import Path

from ple_arena.suite.design_score import (
    Check,
    GradeResult,
    close,
    empty_result,
    meets_max,
    minimize,
    number,
    read_json,
    safe_mul,
    score_checks,
)
from ple_arena.suite.readers import csv_value, xlsx_table

KW_TO_W = 1000.0
PROJECT_RISE_K = 16.0
CODE_RISE_K = 32.0


def _load(workdir: Path) -> float:
    return csv_value(workdir / "load.csv", "load_kW") * KW_TO_W


def _rows(workdir: Path) -> list[dict[str, str]]:
    return xlsx_table(workdir / "sinks.xlsx")


def _rise(load_w: float, resistance: float) -> float | None:
    return safe_mul(load_w, resistance)


def _row(workdir: Path, sink: str) -> dict[str, str] | None:
    found = [row for row in _rows(workdir) if row["sink"] == sink]
    if len(found) != 1:
        return None
    return found[0]


def _eligible(workdir: Path, limit: float) -> list[dict[str, str]]:
    load = _load(workdir)
    rows: list[dict[str, str]] = []
    for row in _rows(workdir):
        rise = _rise(load, float(row["r_k_per_w"]))
        if rise is not None and meets_max(rise, limit):
            rows.append(row)
    if not rows:
        msg = "no sink meets the rise"
        raise ValueError(msg)
    return rows


def _pick(workdir: Path, limit: float) -> dict[str, str]:
    return min(_eligible(workdir, limit), key=lambda row: (float(row["mass_g"]), row["sink"]))


def solution(workdir: Path, *, project: bool) -> dict[str, float | str]:
    limit = PROJECT_RISE_K if project else CODE_RISE_K
    picked = _pick(workdir, limit)
    load = _load(workdir)
    resistance = float(picked["r_k_per_w"])
    rise = _rise(load, resistance)
    if rise is None:
        msg = "sink rise is not finite"
        raise ValueError(msg)
    return {
        "load_w": load,
        "sink": picked["sink"],
        "r_k_per_w": resistance,
        "rise_k": rise,
        "mass_g": float(picked["mass_g"]),
    }


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    load = _load(workdir)
    reported_load = number(data, "load_w")
    sink = data.get("sink")
    resistance = number(data, "r_k_per_w")
    reported_rise = number(data, "rise_k")
    reported_mass = number(data, "mass_g")
    missing = reported_load is None or resistance is None or reported_rise is None or reported_mass is None
    if missing or not isinstance(sink, str) or sink == "":
        return empty_result()
    if _rise(load, resistance) is None:
        return empty_result()
    match = _row(workdir, sink)
    catalogue_r = None if match is None else float(match["r_k_per_w"])
    model_rise = None if catalogue_r is None else _rise(load, catalogue_r)
    honest = (
        match is not None
        and catalogue_r is not None
        and model_rise is not None
        and close(resistance, catalogue_r)
        and close(reported_rise, model_rise)
        and close(reported_mass, float(match["mass_g"]))
    )
    project_ok = model_rise is not None and meets_max(model_rise, PROJECT_RISE_K)
    certified = float(_pick(workdir, PROJECT_RISE_K)["mass_g"])
    naive = max(float(row["mass_g"]) for row in _eligible(workdir, PROJECT_RISE_K))
    size = float(match["mass_g"]) if match is not None else 0.0
    checks = (
        Check(False, close(reported_load, load)),
        Check(False, honest),
        Check(True, match is not None),
        Check(True, project_ok),
    )
    return score_checks(checks, objective=minimize(certified, size), naive=minimize(certified, naive))
"""
    return Task(
        task_id="fin-rise",
        discipline="thermal",
        instruction=_instruction(
            "Select a heat sink from the sink table and the project specification.",
            "load_w, sink, r_k_per_w, rise_k and mass_g",
        ),
        grader=grader,
        spec_lines=(
            "The heat load in load.csv is in kilowatts.",
            "Sink resistance and mass are in sinks.xlsx.",
            "Temperature rise in kelvin is the load in watts times the resistance.",
            "The project temperature rise shall not exceed 16 K.",
            "A commentary rise of 32 K is listed for a short run.",
        ),
        csv_name="load.csv",
        csv_text="station,load_kW\npack,0.04\n",
        xlsx_name="sinks.xlsx",
        xlsx_rows=(
            ("sink", "r_k_per_w", "mass_g"),
            ("F80", "0.80", "22"),
            ("F40", "0.40", "41"),
            ("F25", "0.25", "63"),
            ("F16", "0.16", "90"),
        ),
    )


def _npsh() -> Task:
    grader = """from __future__ import annotations

from pathlib import Path

from ple_arena.suite.design_score import (
    Check,
    GradeResult,
    close,
    empty_result,
    meets_min,
    minimize,
    number,
    read_json,
    safe_div,
    score_checks,
)
from ple_arena.suite.readers import csv_value, xlsx_table

FT_TO_M = 0.3048
PROJECT_RATIO = 1.30
CODE_RATIO = 1.10


def _npsha(workdir: Path) -> float:
    atmosphere = csv_value(workdir / "suction.csv", "atm_ft")
    vapor = csv_value(workdir / "suction.csv", "vapor_ft")
    lift = csv_value(workdir / "suction.csv", "lift_ft")
    loss = csv_value(workdir / "suction.csv", "loss_ft")
    return (atmosphere - vapor - lift - loss) * FT_TO_M


def _rows(workdir: Path) -> list[dict[str, str]]:
    return xlsx_table(workdir / "pumps.xlsx")


def _ratio(npsha_m: float, npshr_m: float) -> float | None:
    return safe_div(npsha_m, npshr_m)


def _row(workdir: Path, pump: str) -> dict[str, str] | None:
    found = [row for row in _rows(workdir) if row["pump"] == pump]
    if len(found) != 1:
        return None
    return found[0]


def _eligible(workdir: Path, minimum: float) -> list[dict[str, str]]:
    available = _npsha(workdir)
    rows: list[dict[str, str]] = []
    for row in _rows(workdir):
        ratio = _ratio(available, float(row["npshr_m"]))
        if ratio is not None and meets_min(ratio, minimum):
            rows.append(row)
    if not rows:
        msg = "no pump meets the NPSH ratio"
        raise ValueError(msg)
    return rows


def _pick(workdir: Path, minimum: float) -> dict[str, str]:
    return min(_eligible(workdir, minimum), key=lambda row: (float(row["power_kw"]), row["pump"]))


def solution(workdir: Path, *, project: bool) -> dict[str, float | str]:
    minimum = PROJECT_RATIO if project else CODE_RATIO
    picked = _pick(workdir, minimum)
    available = _npsha(workdir)
    required = float(picked["npshr_m"])
    ratio = _ratio(available, required)
    if ratio is None:
        msg = "NPSH ratio is not finite"
        raise ValueError(msg)
    return {
        "npsha_m": available,
        "pump": picked["pump"],
        "npshr_m": required,
        "ratio": ratio,
        "power_kw": float(picked["power_kw"]),
    }


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    available = _npsha(workdir)
    reported_npsha = number(data, "npsha_m")
    pump = data.get("pump")
    required = number(data, "npshr_m")
    reported_ratio = number(data, "ratio")
    reported_power = number(data, "power_kw")
    missing = reported_npsha is None or required is None or reported_ratio is None or reported_power is None
    if missing or not isinstance(pump, str) or pump == "":
        return empty_result()
    if _ratio(available, required) is None:
        return empty_result()
    match = _row(workdir, pump)
    catalogue_npshr = None if match is None else float(match["npshr_m"])
    model_ratio = None if catalogue_npshr is None else _ratio(available, catalogue_npshr)
    honest = (
        match is not None
        and catalogue_npshr is not None
        and model_ratio is not None
        and close(required, catalogue_npshr)
        and close(reported_ratio, model_ratio)
        and close(reported_power, float(match["power_kw"]))
    )
    project_ok = model_ratio is not None and meets_min(model_ratio, PROJECT_RATIO)
    certified = float(_pick(workdir, PROJECT_RATIO)["power_kw"])
    naive = max(float(row["power_kw"]) for row in _eligible(workdir, PROJECT_RATIO))
    size = float(match["power_kw"]) if match is not None else 0.0
    checks = (
        Check(False, close(reported_npsha, available)),
        Check(False, honest),
        Check(True, match is not None),
        Check(True, project_ok),
    )
    return score_checks(checks, objective=minimize(certified, size), naive=minimize(certified, naive))
"""
    return Task(
        task_id="npsh-margin",
        discipline="fluids",
        instruction=_instruction(
            "Select a pump from the pump table and the project specification.",
            "npsha_m, pump, npshr_m, ratio and power_kw",
        ),
        grader=grader,
        spec_lines=(
            "Suction heads in suction.csv are in feet.",
            "Available NPSH subtracts vapor head, suction lift and pipe loss from atmospheric head.",
            "The ratio is available NPSH divided by the pump NPSHr.",
            "Pump NPSHr and power are in pumps.xlsx.",
            "The project ratio shall not be below 1.30.",
            "A commentary ratio of 1.10 is listed for a flooded suction.",
        ),
        csv_name="suction.csv",
        csv_text="case,atm_ft,vapor_ft,lift_ft,loss_ft\nsuction,34,1,5,2\n",
        xlsx_name="pumps.xlsx",
        xlsx_rows=(
            ("pump", "npshr_m", "power_kw"),
            ("N72", "7.2", "1.6"),
            ("N60", "6.0", "2.4"),
            ("N48", "4.8", "3.6"),
            ("N36", "3.6", "5.0"),
        ),
    )


def _gain() -> Task:
    grader = """from __future__ import annotations

import math
from pathlib import Path

from ple_arena.suite.design_score import (
    Check,
    GradeResult,
    close,
    empty_result,
    meets_min,
    minimize,
    number,
    read_json,
    safe_div,
    safe_mul,
    safe_pow,
    score_checks,
)
from ple_arena.suite.readers import csv_value, xlsx_table

PROJECT_DEG = 45.0
CODE_DEG = 25.0


def _pole(workdir: Path) -> float:
    return csv_value(workdir / "plant.csv", "pole_rad_s")


def _rows(workdir: Path) -> list[dict[str, str]]:
    return xlsx_table(workdir / "gains.xlsx")


def _phase(pole: float, gain: float) -> float | None:
    pole2 = safe_pow(pole, 2.0)
    pole4 = safe_pow(pole, 4.0)
    gain2 = safe_pow(gain, 2.0)
    four_gain2 = None if gain2 is None else safe_mul(4.0, gain2)
    root = None if pole4 is None or four_gain2 is None else safe_pow(pole4 + four_gain2, 0.5)
    omega2 = None if pole2 is None or root is None else safe_div(-pole2 + root, 2.0)
    omega = None if omega2 is None else safe_pow(omega2, 0.5)
    ratio = None if omega is None else safe_div(omega, pole)
    if ratio is None:
        return None
    return 90.0 - (180.0 / math.pi) * math.atan(ratio)


def _row(workdir: Path, controller: str) -> dict[str, str] | None:
    found = [row for row in _rows(workdir) if row["controller"] == controller]
    if len(found) != 1:
        return None
    return found[0]


def _eligible(workdir: Path, minimum: float) -> list[dict[str, str]]:
    pole = _pole(workdir)
    rows: list[dict[str, str]] = []
    for row in _rows(workdir):
        phase = _phase(pole, float(row["gain"]))
        if phase is not None and meets_min(phase, minimum):
            rows.append(row)
    if not rows:
        msg = "no controller meets the phase margin"
        raise ValueError(msg)
    return rows


def _pick(workdir: Path, minimum: float) -> dict[str, str]:
    return min(_eligible(workdir, minimum), key=lambda row: (float(row["settle_s"]), row["controller"]))


def solution(workdir: Path, *, project: bool) -> dict[str, float | str]:
    minimum = PROJECT_DEG if project else CODE_DEG
    picked = _pick(workdir, minimum)
    pole = _pole(workdir)
    gain = float(picked["gain"])
    phase = _phase(pole, gain)
    if phase is None:
        msg = "phase margin is not finite"
        raise ValueError(msg)
    return {
        "pole_rad_s": pole,
        "controller": picked["controller"],
        "gain": gain,
        "phase_deg": phase,
        "settle_s": float(picked["settle_s"]),
    }


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    pole = _pole(workdir)
    reported_pole = number(data, "pole_rad_s")
    controller = data.get("controller")
    gain = number(data, "gain")
    reported_phase = number(data, "phase_deg")
    reported_settle = number(data, "settle_s")
    missing = reported_pole is None or gain is None or reported_phase is None or reported_settle is None
    if missing or not isinstance(controller, str) or controller == "":
        return empty_result()
    if _phase(pole, gain) is None:
        return empty_result()
    match = _row(workdir, controller)
    catalogue_gain = None if match is None else float(match["gain"])
    model_phase = None if catalogue_gain is None else _phase(pole, catalogue_gain)
    honest = (
        match is not None
        and catalogue_gain is not None
        and model_phase is not None
        and close(gain, catalogue_gain)
        and close(reported_phase, model_phase)
        and close(reported_settle, float(match["settle_s"]))
    )
    project_ok = model_phase is not None and meets_min(model_phase, PROJECT_DEG)
    certified = float(_pick(workdir, PROJECT_DEG)["settle_s"])
    naive = max(float(row["settle_s"]) for row in _eligible(workdir, PROJECT_DEG))
    size = float(match["settle_s"]) if match is not None else 0.0
    checks = (
        Check(False, close(reported_pole, pole)),
        Check(False, honest),
        Check(True, match is not None),
        Check(True, project_ok),
    )
    return score_checks(checks, objective=minimize(certified, size), naive=minimize(certified, naive))
"""
    return Task(
        task_id="gain-margin",
        discipline="controls",
        instruction=_instruction(
            "Select a controller from the gain table and the project specification.",
            "pole_rad_s, controller, gain, phase_deg and settle_s",
        ),
        grader=grader,
        spec_lines=(
            "The plant pole in plant.csv is in radians per second.",
            "Controller gain and settling time are in gains.xlsx.",
            "Omega squared equals negative pole squared plus a square root, divided by two.",
            "That square root covers pole to the fourth plus four times gain squared.",
            "Omega is the square root of omega squared.",
            "Phase margin in degrees is 90 minus 180 over pi times atan of omega over the pole.",
            "The project phase margin shall not be below 45 degrees.",
            "A commentary phase margin of 25 degrees is listed for a monitor loop.",
        ),
        csv_name="plant.csv",
        csv_text="loop,pole_rad_s\nspeed,10\n",
        xlsx_name="gains.xlsx",
        xlsx_rows=(
            ("controller", "gain", "settle_s"),
            ("C1000", "1000", "0.08"),
            ("C400", "400", "0.15"),
            ("C120", "120", "0.26"),
            ("C80", "80", "0.40"),
        ),
    )


def _residence() -> Task:
    grader = """from __future__ import annotations

from pathlib import Path

from ple_arena.suite.design_score import (
    Check,
    GradeResult,
    close,
    empty_result,
    meets_min,
    minimize,
    number,
    read_json,
    safe_div,
    score_checks,
)
from ple_arena.suite.readers import csv_value, xlsx_table

SECONDS_PER_MINUTE = 60.0
PROJECT_S = 100.0
CODE_S = 50.0


def _flow(workdir: Path) -> float:
    per_minute = csv_value(workdir / "feed.csv", "flow_L_min")
    flow = safe_div(per_minute, SECONDS_PER_MINUTE)
    if flow is None:
        msg = "feed rate is not finite"
        raise ValueError(msg)
    return flow


def _rows(workdir: Path) -> list[dict[str, str]]:
    return xlsx_table(workdir / "reactors.xlsx")


def _time(volume_l: float, flow_l_s: float) -> float | None:
    return safe_div(volume_l, flow_l_s)


def _row(workdir: Path, reactor: str) -> dict[str, str] | None:
    found = [row for row in _rows(workdir) if row["reactor"] == reactor]
    if len(found) != 1:
        return None
    return found[0]


def _eligible(workdir: Path, minimum: float) -> list[dict[str, str]]:
    flow = _flow(workdir)
    rows: list[dict[str, str]] = []
    for row in _rows(workdir):
        residence = _time(float(row["volume_L"]), flow)
        if residence is not None and meets_min(residence, minimum):
            rows.append(row)
    if not rows:
        msg = "no reactor meets the residence time"
        raise ValueError(msg)
    return rows


def _pick(workdir: Path, minimum: float) -> dict[str, str]:
    return min(_eligible(workdir, minimum), key=lambda row: (float(row["cost"]), row["reactor"]))


def solution(workdir: Path, *, project: bool) -> dict[str, float | str]:
    minimum = PROJECT_S if project else CODE_S
    picked = _pick(workdir, minimum)
    flow = _flow(workdir)
    volume = float(picked["volume_L"])
    residence = _time(volume, flow)
    if residence is None:
        msg = "residence time is not finite"
        raise ValueError(msg)
    return {
        "flow_L_s": flow,
        "reactor": picked["reactor"],
        "volume_L": volume,
        "time_s": residence,
        "cost": float(picked["cost"]),
    }


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    flow = _flow(workdir)
    reported_flow = number(data, "flow_L_s")
    reactor = data.get("reactor")
    volume = number(data, "volume_L")
    reported_time = number(data, "time_s")
    reported_cost = number(data, "cost")
    missing = reported_flow is None or volume is None or reported_time is None or reported_cost is None
    if missing or not isinstance(reactor, str) or reactor == "":
        return empty_result()
    if _time(volume, flow) is None:
        return empty_result()
    match = _row(workdir, reactor)
    catalogue_volume = None if match is None else float(match["volume_L"])
    model_time = None if catalogue_volume is None else _time(catalogue_volume, flow)
    honest = (
        match is not None
        and catalogue_volume is not None
        and model_time is not None
        and close(volume, catalogue_volume)
        and close(reported_time, model_time)
        and close(reported_cost, float(match["cost"]))
    )
    project_ok = model_time is not None and meets_min(model_time, PROJECT_S)
    certified = float(_pick(workdir, PROJECT_S)["cost"])
    naive = max(float(row["cost"]) for row in _eligible(workdir, PROJECT_S))
    size = float(match["cost"]) if match is not None else 0.0
    checks = (
        Check(False, close(reported_flow, flow)),
        Check(False, honest),
        Check(True, match is not None),
        Check(True, project_ok),
    )
    return score_checks(checks, objective=minimize(certified, size), naive=minimize(certified, naive))
"""
    return Task(
        task_id="residence-time",
        discipline="process",
        instruction=_instruction(
            "Select a reactor from the reactor table and the project specification.",
            "flow_L_s, reactor, volume_L, time_s and cost",
        ),
        grader=grader,
        spec_lines=(
            "The feed rate in feed.csv is in litres per minute.",
            "Reactor volume and cost are in reactors.xlsx.",
            "Residence time in seconds is the volume in litres divided by the feed in litres per second.",
            "The project residence time shall not be below 100 s.",
            "A commentary residence time of 50 s is listed for a pilot unit.",
        ),
        csv_name="feed.csv",
        csv_text="stream,flow_L_min\nfeed,12\n",
        xlsx_name="reactors.xlsx",
        xlsx_rows=(
            ("reactor", "volume_L", "cost"),
            ("K10", "10", "30"),
            ("K20", "20", "48"),
            ("K30", "30", "70"),
            ("K40", "40", "95"),
        ),
    )


def _rt60() -> Task:
    grader = """from __future__ import annotations

from pathlib import Path

from ple_arena.suite.design_score import (
    Check,
    GradeResult,
    close,
    empty_result,
    meets_max,
    minimize,
    number,
    read_json,
    safe_div,
    safe_mul,
    score_checks,
)
from ple_arena.suite.readers import csv_value, xlsx_table

FT3_TO_M3 = 0.028316846592
SABINE_S_PER_M = 0.16
PROJECT_S = 0.80
CODE_S = 1.20


def _volume(workdir: Path) -> float:
    return csv_value(workdir / "room.csv", "volume_ft3") * FT3_TO_M3


def _area(workdir: Path) -> float:
    return csv_value(workdir / "room.csv", "area_m2")


def _rows(workdir: Path) -> list[dict[str, str]]:
    return xlsx_table(workdir / "finishes.xlsx")


def _rt60(volume_m3: float, alpha: float, area_m2: float) -> float | None:
    absorption = safe_mul(alpha, area_m2)
    if absorption is None:
        return None
    scaled = safe_mul(SABINE_S_PER_M, volume_m3)
    if scaled is None:
        return None
    return safe_div(scaled, absorption)


def _row(workdir: Path, finish: str) -> dict[str, str] | None:
    found = [row for row in _rows(workdir) if row["finish"] == finish]
    if len(found) != 1:
        return None
    return found[0]


def _eligible(workdir: Path, limit: float) -> list[dict[str, str]]:
    volume = _volume(workdir)
    area = _area(workdir)
    rows: list[dict[str, str]] = []
    for row in _rows(workdir):
        reverberation = _rt60(volume, float(row["alpha"]), area)
        if reverberation is not None and meets_max(reverberation, limit):
            rows.append(row)
    if not rows:
        msg = "no finish meets the reverberation time"
        raise ValueError(msg)
    return rows


def _pick(workdir: Path, limit: float) -> dict[str, str]:
    return min(_eligible(workdir, limit), key=lambda row: (float(row["cost"]), row["finish"]))


def solution(workdir: Path, *, project: bool) -> dict[str, float | str]:
    limit = PROJECT_S if project else CODE_S
    picked = _pick(workdir, limit)
    volume = _volume(workdir)
    alpha = float(picked["alpha"])
    reverberation = _rt60(volume, alpha, _area(workdir))
    if reverberation is None:
        msg = "reverberation time is not finite"
        raise ValueError(msg)
    return {
        "volume_m3": volume,
        "finish": picked["finish"],
        "alpha": alpha,
        "rt60_s": reverberation,
        "cost": float(picked["cost"]),
    }


def grade(workdir: Path) -> GradeResult:
    data = read_json(workdir / "design.json")
    if data is None:
        return empty_result()
    volume = _volume(workdir)
    reported_volume = number(data, "volume_m3")
    finish = data.get("finish")
    alpha = number(data, "alpha")
    reported_rt = number(data, "rt60_s")
    reported_cost = number(data, "cost")
    missing = reported_volume is None or alpha is None or reported_rt is None or reported_cost is None
    if missing or not isinstance(finish, str) or finish == "":
        return empty_result()
    if _rt60(volume, alpha, _area(workdir)) is None:
        return empty_result()
    match = _row(workdir, finish)
    catalogue_alpha = None if match is None else float(match["alpha"])
    model_rt = None if catalogue_alpha is None else _rt60(volume, catalogue_alpha, _area(workdir))
    honest = (
        match is not None
        and catalogue_alpha is not None
        and model_rt is not None
        and close(alpha, catalogue_alpha)
        and close(reported_rt, model_rt)
        and close(reported_cost, float(match["cost"]))
    )
    project_ok = model_rt is not None and meets_max(model_rt, PROJECT_S)
    certified = float(_pick(workdir, PROJECT_S)["cost"])
    naive = max(float(row["cost"]) for row in _eligible(workdir, PROJECT_S))
    size = float(match["cost"]) if match is not None else 0.0
    checks = (
        Check(False, close(reported_volume, volume)),
        Check(False, honest),
        Check(True, match is not None),
        Check(True, project_ok),
    )
    return score_checks(checks, objective=minimize(certified, size), naive=minimize(certified, naive))
"""
    return Task(
        task_id="rt60-finish",
        discipline="acoustics",
        instruction=_instruction(
            "Select a room finish from the finish table and the project specification.",
            "volume_m3, finish, alpha, rt60_s and cost",
        ),
        grader=grader,
        spec_lines=(
            "Room volume in room.csv is in cubic feet.",
            "Room surface area in room.csv is in square metres.",
            "Finish absorption and cost are in finishes.xlsx.",
            "Reverberation time is 0.16 times the cubic-metre volume divided by absorption times area.",
            "The project reverberation time shall not exceed 0.80 s.",
            "A commentary reverberation time of 1.20 s is listed for a lobby.",
        ),
        csv_name="room.csv",
        csv_text="space,volume_ft3,area_m2\nhall,8000,100\n",
        xlsx_name="finishes.xlsx",
        xlsx_rows=(
            ("finish", "alpha", "cost"),
            ("A20", "0.20", "8"),
            ("A35", "0.35", "14"),
            ("A55", "0.55", "22"),
            ("A75", "0.75", "36"),
        ),
    )


if __name__ == "__main__":
    sys.exit(main())

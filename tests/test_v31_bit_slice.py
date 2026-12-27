import re
import subprocess

import pytest

from rtl_studio.checker.drc import DrcChecker, DrcSeverity
from rtl_studio.core.bit_slice import (
    BitSliceCoverage, BitSliceRange, apply_bit_slice_connection, audit_project_bit_slices,
    extract_endpoint_slice, parse_bit_slice,
)
from rtl_studio.core.models import ModuleDefinition, PortInfo, ProjectSettings, WidthMapping
from rtl_studio.core.project import Project
from rtl_studio.generator.wrapper_gen import GenerationOptions, WrapperGenerator
from rtl_studio.parser.slang_parser import parse_files


@pytest.mark.parametrize(("expr", "high", "low", "hdl"), [
    ("[7:0]", 7, 0, "[7:0]"), ("7:0", 7, 0, "[7:0]"),
    ("[3]", 3, 3, "[3]"), ("3", 3, 3, "[3]"), (" [ 5 : 5 ] ", 5, 5, "[5]"),
])
def test_parse_slice(expr, high, low, hdl):
    selection = parse_bit_slice(expr)
    assert selection == BitSliceRange(high, low)
    assert selection.width == high - low + 1
    assert selection.as_sv() == hdl
    assert selection.bits() == set(range(low, high + 1))
    assert BitSliceRange.from_dict(selection.to_dict()) == selection
    assert selection.overlaps(BitSliceRange(high + 1, high))
    assert not selection.overlaps(BitSliceRange(high + 2, high + 1))


@pytest.mark.parametrize("expr", ["[1:2]", "[-1]", "[3:-1]", "[3:0", "[a:0]", "", "4]", "3+:2"])
def test_invalid_slice_syntax(expr):
    with pytest.raises(ValueError):
        parse_bit_slice(expr)


@pytest.fixture
def project():
    project = Project()
    project.modules["receiver"] = ModuleDefinition("receiver", ports=[PortInfo("word", "input", 16)])
    project.add_instance("receiver", "u_sink")
    for name, width in [("low", 8), ("high", 8), ("wide", 16)]:
        project.add_top_port(name, "input", width=width)
    return project


def _bind(project, source, dst_slice=None, **kwargs):
    return apply_bit_slice_connection(
        project, src_endpoint=f"TOP:{source}", dst_endpoint="u_sink.word", dst_slice=dst_slice, **kwargs,
    )


def _slice_findings(project):
    return {finding.rule_id: finding for finding in DrcChecker.run(project).findings if finding.rule_id.startswith("SLICE_")}


def test_disjoint_drivers_have_clean_coverage(project):
    del project.top_ports["wide"]
    _bind(project, "low", "[7:0]")
    _bind(project, "high", "[15:8]")
    result = audit_project_bit_slices(project)["u_sink.word"]
    assert result.covered_ranges == [BitSliceRange(15, 0)]
    assert not result.gap_ranges and not result.overlap_ranges and not result.issues
    assert BitSliceCoverage.from_dict(result.to_dict()) == result
    project.refresh_connection_states()
    report = DrcChecker.run(project)
    assert report.error_count == report.warning_count == 0


def test_overlapping_slices_report_only_bit_overlap_for_driver_conflict(project):
    _bind(project, "low", "[7:0]")
    _bind(project, "high", "[11:4]")
    result = audit_project_bit_slices(project)["u_sink.word"]
    assert result.overlap_ranges == [BitSliceRange(7, 4)]
    report = DrcChecker.run(project)
    errors = [finding for finding in report.findings if finding.severity == DrcSeverity.ERROR]
    assert [finding.rule_id for finding in errors] == ["SLICE_OVERLAP"]
    assert "[7:4]" in errors[0].description


def test_whole_port_driver_and_slice_overlap(project):
    project.connection_engine.connect("TOP:wide", "u_sink.word")
    _bind(project, "low", "[7:0]")
    report = DrcChecker.run(project)
    assert [finding.rule_id for finding in report.findings if finding.severity == DrcSeverity.ERROR] == ["SLICE_OVERLAP"]
    assert audit_project_bit_slices(project)["u_sink.word"].overlap_ranges == [BitSliceRange(7, 0)]


def test_out_of_range_on_both_ends(project):
    _bind(project, "wide", "[16:9]", src_slice="[17:10]")
    findings = [finding for finding in DrcChecker.run(project).findings if finding.rule_id == "SLICE_OUT_OF_RANGE"]
    assert {finding.endpoint for finding in findings} == {"TOP:wide", "u_sink.word"}
    assert all(finding.severity == DrcSeverity.ERROR and finding.net == "wide" for finding in findings)


def test_source_destination_slice_width_mismatch(project):
    _bind(project, "wide", "[7:0]", src_slice="[7:4]")
    result = _slice_findings(project)["SLICE_WIDTH_MISMATCH"]
    assert result.severity == DrcSeverity.ERROR
    assert result.endpoint == "u_sink.word"
    assert "4 bits" in result.description and "8 bits" in result.description


def test_explicit_extension_uses_effective_widths(project):
    _bind(project, "wide", "[7:0]", src_slice="[11:8]")
    conn = next(iter(project.connections.values()))
    conn.width_mapping = WidthMapping.EXTEND_SIGN
    project.refresh_connection_states()
    assert "SLICE_WIDTH_MISMATCH" not in _slice_findings(project)
    code = WrapperGenerator.generate(project, GenerationOptions(emit_header=False))
    assert "{{4{wide[11]}}, wide[11:8]}" in code


def test_partial_gap_warns_and_supports_waiver_and_explicit_tie(project):
    _bind(project, "low", "[7:0]")
    result = _slice_findings(project)["SLICE_PARTIAL_GAP"]
    assert result.severity == DrcSeverity.WARNING
    assert "[15:8]" in result.description
    project.add_waiver("SLICE_PARTIAL_GAP", "u_sink", "word", "Upper byte reserved")
    assert _slice_findings(project)["SLICE_PARTIAL_GAP"].severity == DrcSeverity.WAIVED
    code = WrapperGenerator.generate(project, GenerationOptions(emit_header=False))
    assert "{8'b0, low}" in code
    project.tie_offs["u_sink.word[15:8]"] = "8'hA5"
    assert not _slice_findings(project)
    code = WrapperGenerator.generate(project, GenerationOptions(emit_header=False))
    assert "assign u_sink_word_tie = 8'hA5;" in code
    assert "{u_sink_word_tie, low}" in code


def test_structured_and_legacy_extraction(project):
    mapping = {"driver": "TOP:wide", "sinks": ["u_sink.word"],
               "width_mapping": {"mode": "slice", "msb": 7, "lsb": 4}, "dst_slice": "[3:0]"}
    assert extract_endpoint_slice(mapping, 0) == BitSliceRange(7, 4)
    assert extract_endpoint_slice(mapping, "u_sink.word") == BitSliceRange(3, 0)
    conn = project.connection_engine.connect("TOP:wide", "u_sink.word")
    conn.width_mapping = WidthMapping.PART_SELECT
    conn.mapping_msb, conn.mapping_lsb = 14, -1
    assert extract_endpoint_slice(conn, conn.source) == BitSliceRange(14, -1)
    assert _slice_findings(project)["SLICE_OUT_OF_RANGE"].endpoint == "TOP:wide"


def test_slice_connections_update_and_round_trip(project, tmp_path):
    net = _bind(project, "wide", "[7:0]", src_slice="[15:8]", net_name="part_a")
    assert _bind(project, "wide", "[7:0]", src_slice="[7:0]") is net
    _bind(project, "wide", "[15:8]", src_slice="[15:8]", net_name="part_b")
    assert len(project.connections) == 2
    assert [net.net_name for net in project.nets.values()] == ["part_a", "part_b"]
    assert project.undo() == "Connect bit slices"
    assert len(project.connections) == 1
    assert project.redo() == "Connect bit slices"
    path = project.save(tmp_path / "slice-project.json")
    restored = Project.load(path)
    first, second = restored.nets.values()
    assert extract_endpoint_slice(first, 0, project=restored) == BitSliceRange(7, 0)
    assert extract_endpoint_slice(second, "u_sink.word", project=restored) == BitSliceRange(15, 8)
    assert not _slice_findings(restored)
    code = WrapperGenerator.generate(restored, GenerationOptions(emit_header=False))
    assert ".word ({wide[15:8], wide[7:0]})" in code


def test_single_net_can_write_two_slices_of_one_destination(project):
    net = _bind(project, "wide", "[15:8]", src_slice="[7:0]")
    assert _bind(project, "wide", "[7:0]", src_slice="[15:8]") is net
    assert net.sinks == ["u_sink.word"]
    assert not _slice_findings(project)
    code = WrapperGenerator.generate(project, GenerationOptions(emit_header=False))
    assert ".word ({wide[7:0], wide[15:8]})" in code


def _write_rtl(tmp_path, filename, source):
    path = tmp_path / filename
    path.write_text(source, encoding="utf-8")
    return path


@pytest.mark.parametrize("language", ["sv", "verilog"])
def test_fanout_and_assembly_pass_wall_and_simulate_exact_bits(tmp_path, language):
    rtl = [
        _write_rtl(tmp_path, "irq_source.v", """
module irq_source(input wire [31:0] raw_irq, output wire [31:0] irq_vec);
    assign irq_vec = raw_irq;
endmodule
"""),
        _write_rtl(tmp_path, "irq_sink.v", """
module irq_sink(input wire [7:0] irq_a, input wire [7:0] irq_b, input wire en, output wire [16:0] irq_result);
    assign irq_result = {en, irq_b, irq_a};
endmodule
"""),
        _write_rtl(tmp_path, "aggregator.v", """
module aggregator(input wire [15:0] word, output wire [15:0] result);
    assign result = word;
endmodule
"""),
    ]
    project = Project(settings=ProjectSettings(top_module_name="slice_wrapper", wrapper_language=language))
    project.modules = parse_files(rtl).modules
    for module, instance in [("irq_source", "u_irq"), ("irq_sink", "u_sink"), ("aggregator", "u_agg")]:
        project.add_instance(module, instance)
    for name, width in [("raw_irq", 32), ("net_lo", 8), ("net_hi", 8)]:
        project.add_top_port(name, "input", width=width)
    for name, width in [("irq_result", 17), ("assembled", 16)]:
        project.add_top_port(name, "output", width=width)
    engine = project.connection_engine
    engine.connect("TOP:raw_irq", "u_irq.raw_irq")
    engine.connect("u_sink.irq_result", "TOP:irq_result")
    engine.connect("u_agg.result", "TOP:assembled")
    for port, selection in [("irq_a", "[7:0]"), ("irq_b", "[15:8]"), ("en", "[3]")]:
        apply_bit_slice_connection(
            project, src_endpoint="u_irq.irq_vec", dst_endpoint=f"u_sink.{port}", src_slice=selection,
            net_name="middle_irq" if language == "verilog" and port == "irq_b" else None,
        )
    for source, selection in [("net_lo", "[7:0]"), ("net_hi", "[15:8]")]:
        apply_bit_slice_connection(project, src_endpoint=f"TOP:{source}", dst_endpoint="u_agg.word", dst_slice=selection)
    report = DrcChecker.run(project)
    assert report.error_count == report.warning_count == 0, report.format_table()
    wrapper = WrapperGenerator.generate(project, GenerationOptions(language=language, emit_header=False))
    assert re.search(r"\.irq_vec\s+\((?:irq_vec|middle_irq)\)", wrapper)
    assert re.search(r"\.irq_a\s+\(irq_vec\[7:0\]\)", wrapper)
    middle = "middle_irq" if language == "verilog" else "irq_vec"
    assert re.search(rf"\.irq_b\s+\({middle}\[15:8\]\)", wrapper)
    assert re.search(r"\.en\s+\(irq_vec\[3\]\)", wrapper)
    assert re.search(r"\.word\s+\(\{net_hi, net_lo\}\)", wrapper)
    wrapper_path = _write_rtl(tmp_path, f"slice_wrapper.{language if language == 'sv' else 'v'}", wrapper)
    sources = [path.name for path in [*rtl, wrapper_path]]
    lint_args = ["--language", "1364-2001"] if language == "verilog" else []
    lint = subprocess.run(
        ["verilator", "--lint-only", "-Wall", *lint_args, "--top-module", "slice_wrapper", *sources],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert lint.returncode == 0, lint.stdout + lint.stderr
    assert "%Warning" not in lint.stdout + lint.stderr

    tb = _write_rtl(tmp_path, "tb.sv", """
module tb;
    logic [31:0] raw_irq;
    logic [7:0] net_lo, net_hi;
    wire [16:0] irq_result;
    wire [15:0] assembled;
    slice_wrapper dut (.*);
    initial begin
        raw_irq = 32'hCAFE_B23D;
        net_lo = 8'hA5;
        net_hi = 8'h7C;
        #1;
        if (irq_result !== 17'h1B23D || assembled !== 16'h7CA5) $fatal(1, "First sample failed");
        raw_irq = 32'hFFFF_61C2;
        net_lo = 8'hF0;
        net_hi = 8'h13;
        #1;
        if (irq_result !== 17'h061C2 || assembled !== 16'h13F0) $fatal(1, "Second sample failed");
        $finish;
    end
endmodule
""")
    build = subprocess.run(
        ["verilator", "--binary", "--timing", "-Wall", "--top-module", "tb", *sources, tb.name],
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
    )
    assert build.returncode == 0, build.stdout + build.stderr
    simulation = subprocess.run([tmp_path / "obj_dir" / "Vtb"], capture_output=True, text=True, timeout=15)
    assert simulation.returncode == 0, simulation.stdout + simulation.stderr

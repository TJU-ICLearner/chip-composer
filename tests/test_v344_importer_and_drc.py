from collections import Counter

import pytest

from rtl_studio.checker.drc import DrcChecker, DrcSeverity
from rtl_studio.core.bit_slice import BitSliceRange, connection_slices
from rtl_studio.core.models import ConcatBinding, ConcatTerm, ConnectionStatus
from rtl_studio.core.project import Project
from rtl_studio.generator.verilator import run_verilator_lint
from rtl_studio.generator.wrapper_gen import DrcBlockedError, GenerationOptions, WrapperGenerator
from rtl_studio.parser.reverse_import import reverse_import_top


def import_wrapper(tmp_path, ip_text, wrapper_text, *, extension="v"):
    ip = tmp_path / f"ip.{extension}"
    wrapper = tmp_path / f"top.{extension}"
    ip.write_text(ip_text, encoding="utf-8")
    wrapper.write_text(wrapper_text, encoding="utf-8")
    return reverse_import_top([ip, wrapper], "top")


def assert_verilator(project, code, language):
    result = run_verilator_lint(
        project, code, language=language,
        extra_args=("+1364-2001ext+v",) if language == "verilog" else (),
    )
    assert result.available, result.message
    assert result.passed, result.stderr


def test_output_lvalue_concat_decomposes_msb_to_lsb(tmp_path):
    project, report = import_wrapper(tmp_path, """
        module producer(input [4:0] a, output [4:0] q);
            assign q = a;
        endmodule
        module consumer(input [1:0] hi, mid, input lo, output [4:0] z);
            assign z = {hi, mid, lo};
        endmodule
    """, """
        module top(input [4:0] a, output [4:0] z);
            wire [1:0] hi;
            wire [2:5] lanes;
            wire lo;
            producer u_src (.a(a), .q({hi, lanes[3 +: 2], lo}));
            consumer u_dst (.hi(hi), .mid(lanes[3:4]), .lo(lo), .z(z));
        endmodule
    """)
    assert report.lossless and not report.unmapped_expressions
    assert not project.partial_import
    edges = [conn for conn in project.connections.values() if conn.source == "u_src.q"]
    assert {conn.destination: connection_slices(conn) for conn in edges} == {
        "u_dst.hi": (BitSliceRange(4, 3), None),
        "u_dst.mid": (BitSliceRange(2, 1), None),
        "u_dst.lo": (BitSliceRange(0, 0), None),
    }
    assert all(conn.status == ConnectionStatus.OK for conn in edges)
    assert not DrcChecker.run(project).findings
    assert_verilator(project, WrapperGenerator.generate(project), "verilog")


@pytest.mark.parametrize("language", ["verilog", "sv"])
def test_input_concat_preserves_inverted_operands(tmp_path, language):
    project, report = import_wrapper(tmp_path, """
        module producer(input a, output q);
            assign q = ~a;
        endmodule
        module consumer(input [3:0] d, output [3:0] z);
            assign z = d;
        endmodule
    """, """
        module top(input a, sig_b, output sig_n, output [3:0] z);
            producer u_src (.a(a), .q(sig_n));
            consumer u_dst (.d({~sig_n, sig_b, !sig_b, sig_n}), .z(z));
        endmodule
    """)
    assert report.lossless and report.imported_concats == 1
    expected = (
        ConcatTerm("u_src.q", invert=True), ConcatTerm("TOP:sig_b"),
        ConcatTerm("TOP:sig_b", invert=True), ConcatTerm("u_src.q"),
    )
    assert project.concats["u_dst.d"].terms == expected
    loaded = Project.from_dict(project.to_dict())
    assert loaded.concats["u_dst.d"].terms == expected
    assert ConcatBinding.from_dict({"target": "u_dst.d", "sources": ["TOP:sig_b"]}).terms == (
        ConcatTerm("TOP:sig_b"),
    )
    assert not DrcChecker.run(loaded).findings
    code = WrapperGenerator.generate(loaded, GenerationOptions(language=language))
    assert "{~sig_n, sig_b, ~sig_b, sig_n}" in code
    assert_verilator(loaded, code, language)


@pytest.mark.parametrize("header", ["always @(posedge clk)", "always_ff @(posedge clk)", "always_comb", "always_latch"])
def test_source_glue_covers_inline_assign_and_procedural_bindings(tmp_path, header):
    project, report = import_wrapper(tmp_path, """
        module producer(input a, output src_or, src_xor, src_proc, busy1, busy2);
            assign {src_or, src_xor, src_proc, busy1, busy2} = {5{a}};
        endmodule
        module consumer(input req, decoded, captured, output [2:0] out);
            assign out = {req, decoded, captured};
        endmodule
    """, f"""
        module top(input clk, a, b, output [2:0] y, output other);
            wire src_or, src_xor, src_proc, busy1, busy2;
            wire stage1 = src_xor ^ b;
            wire stage2 = stage1 ^ a;
            wire decoded;
            assign decoded = stage2;
            wire busy = busy1 | busy2;
            wire keep_busy = busy;
            logic captured;
            {header} {('if (clk) ' if header == 'always_latch' else '')}captured = src_proc;
            producer u_src (.a(a), .src_or(src_or), .src_xor(src_xor), .src_proc(src_proc),
                            .busy1(busy1), .busy2(busy2));
            consumer u_dst (.req(src_or | b), .decoded(decoded), .captured(captured), .out(y));
            assign other = a ^ b;
        endmodule
    """, extension="sv")
    assert not report.warnings
    assert project.partial_import and not report.lossless
    assert project.source_glue_inputs == {
        "u_dst.req": "expr: src_or | b",
        "u_dst.decoded": "assign: stage2",
        "u_dst.captured": "procedural: captured",
        "TOP:other": "assign: other",
    }
    assert project.source_glue_outputs == {
        "u_src.src_or": "expr: src_or | b",
        "u_src.src_xor": "assign: stage1",
        "u_src.src_proc": "procedural: captured",
        "u_src.busy1": "assign: busy",
        "u_src.busy2": "assign: busy",
    }
    restored = Project.from_dict(project.to_dict())
    assert restored.partial_import and restored.unmapped_sites == project.unmapped_sites
    assert restored.source_glue_inputs == project.source_glue_inputs
    assert restored.source_glue_outputs == project.source_glue_outputs
    assert not any(f.rule_id in {"UNCONNECTED_INPUT", "FLOATING_OUTPUT"} for f in DrcChecker.run(restored).findings)
    assert "// NOTE: Clean structural wrapper preview/export omits handwritten procedural/combinational glue" in (
        WrapperGenerator.preview(project)
    )


def test_real_unconnected_floating_and_bit_slice_gap_still_reported(tmp_path):
    project, _ = import_wrapper(tmp_path, """
        module producer(input [3:0] a, output [3:0] q, output unused);
            assign q = a;
            assign unused = a[0];
        endmodule
        module consumer(input [3:0] d, input req, output [3:0] out);
            assign out = req ? d : 4'b0000;
        endmodule
    """, """
        module top(input [3:0] a, output [3:0] y);
            wire [3:0] partial_bus;
            wire low_used;
            producer u_src (.a(a), .q({partial_bus[3:1], low_used}), .unused());
            consumer u_dst (.d(partial_bus), .req(), .out(y));
        endmodule
    """)
    findings = DrcChecker.run(project).findings
    assert Counter((f.rule_id, f.severity, f.endpoint) for f in findings) == Counter({
        ("UNCONNECTED_INPUT", DrcSeverity.ERROR, "u_dst.req"): 1,
        ("FLOATING_OUTPUT", DrcSeverity.WARNING, "u_src.unused"): 1,
        ("SLICE_PARTIAL_GAP", DrcSeverity.WARNING, "u_dst.d"): 1,
    })
    assert "[0]" in next(f.description for f in findings if f.rule_id == "SLICE_PARTIAL_GAP")


def test_blocked_preview_and_forced_wrapper_banners(tmp_path):
    project, _ = import_wrapper(tmp_path, """
        module consumer(input a, b);
        endmodule
    """, """
        module top(input a, b);
            consumer u_dst (.a(a ^ b), .b());
        endmodule
    """)
    options = GenerationOptions(emit_header=False, include_drc_status=False)
    with pytest.raises(DrcBlockedError):
        WrapperGenerator.save(project, tmp_path / "blocked.v", options)
    assert not (tmp_path / "blocked.v").exists()
    preview = WrapperGenerator.preview(project, options)
    assert preview.startswith("// Chip Composer\n")
    assert "// DRC STATUS : NOT PASSED - 1 error(s) remain - PREVIEW ONLY (GENERATION BLOCKED)" in preview
    assert "FORCE GENERATED WRAPPER" not in preview
    assert (
        "// NOTE: Clean structural wrapper preview/export omits handwritten procedural/combinational glue from original RTL."
        in preview
    )
    forced = WrapperGenerator.save(
        project, tmp_path / "forced.v", GenerationOptions(force=True),
    ).read_text(encoding="utf-8")
    assert "// DRC STATUS : NOT PASSED - 1 error(s) remain - FORCE GENERATED WRAPPER" in forced
    assert "PREVIEW ONLY" not in forced


def test_dead_alias_stays_floating_while_transitive_alias_into_glue_is_tracked(tmp_path):
    project, report = import_wrapper(tmp_path, """
        module producer(input a, output used_via_alias, output dead_out);
            assign used_via_alias = a;
            assign dead_out = ~a;
        endmodule
        module consumer(input d, output y);
            assign y = d;
        endmodule
    """, """
        module top(input a, b, output y);
            wire raw_used, alias_used, glued, raw_dead, dead_alias;
            producer u_src (.a(a), .used_via_alias(raw_used), .dead_out(raw_dead));
            assign alias_used = raw_used;
            assign glued = alias_used ^ b;
            assign dead_alias = raw_dead;
            consumer u_dst (.d(glued), .y(y));
        endmodule
    """)
    assert project.partial_import and not report.lossless
    assert project.source_glue_inputs == {"u_dst.d": "assign: glued"}
    assert project.source_glue_outputs == {"u_src.used_via_alias": "assign: glued"}
    findings = DrcChecker.run(project).findings
    assert any(
        f.rule_id == "FLOATING_OUTPUT" and f.severity == DrcSeverity.WARNING and f.endpoint == "u_src.dead_out"
        for f in findings
    )
    assert not any(f.endpoint == "u_src.used_via_alias" for f in findings)
    assert not any(f.rule_id == "UNCONNECTED_INPUT" for f in findings)


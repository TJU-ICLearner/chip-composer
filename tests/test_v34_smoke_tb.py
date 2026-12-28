import json
import re
from pathlib import Path

import pytest

from rtl_studio.core.models import PortDirection, ProjectSettings
from rtl_studio.core.project import Project
from rtl_studio.generator import smoke_tb
from rtl_studio.generator.smoke_tb import SmokeTbOptions, generate_smoke_tb, run_smoke_simulation, write_smoke_tb
from rtl_studio.server.yaml_spec import load_stitch_yaml


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
ASIC = EXAMPLES / "v33_full_asic_demo" / "asic_chip_top.chip.yaml"
CORE = EXAMPLES / "v30_chip_composer_demo" / "chip_core_top.chip.yaml"
SUBSYSTEM = EXAMPLES / "subsys_demo" / "peri_subsys_top.stitch.yaml"


@pytest.mark.parametrize(("spec", "clocks", "resets", "inputs", "outputs"), [
    (ASIC, ["clk_sys", "clk_peri"], ["rst_sys_n", "rst_peri_n"], ["ext_irq"], ["dma_irq", "uart_tx"]),
    (CORE, ["clk_core", "clk_peri"], ["rst_core_n", "rst_peri_n"], [], ["dma_irq", "uart_tx"]),
    (
        SUBSYSTEM, ["clk_in"], ["arst_n"], ["paddr", "psel", "penable", "pwrite", "pwdata", "uart_rx", "spi_miso"],
        ["prdata", "pready", "pslverr", "uart_tx", "uart_irq", "spi_sclk", "spi_mosi", "spi_cs_n", "dma_irq"],
    ),
])
def test_generate_smoke_tb_for_reference_projects(spec, clocks, resets, inputs, outputs):
    project = load_stitch_yaml(spec).project
    files = generate_smoke_tb(project)
    assert files.tb_module == f"tb_{project.settings.top_module_name}"
    assert files.clocks_driven == clocks
    assert files.resets_driven == [{"name": name, "polarity": "active_low"} for name in resets]
    assert files.inputs_driven == inputs
    assert files.outputs_monitored == outputs
    for index, name in enumerate(clocks):
        assert f"forever #{5 + 2 * index}ns {name} = ~{name};" in files.tb_sv_text
    for name in resets:
        assignments = re.findall(rf"^\s+{name} = (1'b[01]);$", files.tb_sv_text, re.MULTILINE)
        assert assignments == ["1'b1", "1'b0", "1'b1"]
    for name in outputs:
        assert f"$isunknown({name})" in files.tb_sv_text
        assert f'SMOKE_CHECK {name}=%h' in files.tb_sv_text
    if spec == SUBSYSTEM:
        assert "tri0 [3:0] gpio_io;" in files.tb_sv_text
        assert ".gpio_io(gpio_io)" in files.tb_sv_text
    assert json.loads(json.dumps(files.to_dict())) == files.to_dict()


def _rising_edges(vcd: str, clock: str) -> list[int]:
    match = re.search(rf"\$var \w+ 1 (\S+) {clock} \$end", vcd)
    assert match, f"Missing VCD clock: {clock}"
    clock_id = match[1]
    edges = []
    tick = 0
    for line in vcd.splitlines():
        if line.startswith("#"):
            tick = int(line[1:])
        elif line == f"1{clock_id}":
            edges.append(tick)
    return edges


def test_real_asic_smoke_simulation(tmp_path):
    project = load_stitch_yaml(ASIC).project
    options = SmokeTbOptions(clock_periods_ns={"clk_peri": 17}, trace_vcd=True)
    result = run_smoke_simulation(project, work_dir=tmp_path, options=options)
    assert result.passed, (result.summary, result.stdout, result.stderr)
    assert result.exit_code == 0
    assert result.cycles_run == 40
    assert result.clocks_driven == ["clk_sys", "clk_peri"]
    assert result.resets_driven == ["rst_sys_n", "rst_peri_n"]
    assert result.outputs_checked == 2
    assert "SMOKE_CHECK dma_irq=" in result.stdout
    assert "SMOKE_CHECK uart_tx=" in result.stdout
    assert result.duration_ms > 0
    assert json.loads(json.dumps(result.to_dict())) == result.to_dict()
    assert Path(result.tb_path).is_relative_to(tmp_path)
    assert Path(result.tb_path).is_file()
    trace = Path(result.vcd_path).read_text(encoding="utf-8")
    for name, period_ps in (("clk_sys", 10_000), ("clk_peri", 17_000)):
        edges = _rising_edges(trace, name)
        assert len(edges) >= options.cycles
        assert {later - earlier for earlier, later in zip(edges, edges[1:])} == {period_ps}


def test_real_peripheral_subsystem_smoke_simulation():
    project = load_stitch_yaml(SUBSYSTEM).project
    result = run_smoke_simulation(project)
    assert result.passed, (result.summary, result.stdout, result.stderr)
    assert result.exit_code == 0
    assert result.clocks_driven == ["clk_in"]
    assert result.resets_driven == ["arst_n"]
    assert result.outputs_checked == 9
    assert result.tb_path is None and result.vcd_path is None


def test_real_smoke_with_active_high_reset_wide_bus_and_explicit_wrapper(tmp_path):
    wrapper = tmp_path / "wide_top.sv"
    source = """\
module wide_top (
    input logic clk,
    input logic reset,
    input logic [5:101] data_in,
    output logic [5:101] data_out
);
    always_ff @(posedge clk) begin
        if (reset) data_out <= '0;
        else data_out <= data_in;
    end
endmodule
"""
    wrapper.write_text(source, encoding="utf-8")
    settings = ProjectSettings(top_module_name="wide_top", rtl_files=[str(wrapper)], wrapper_language="sv")
    project = Project(settings=settings)
    project.add_top_port("clk", PortDirection.INPUT)
    project.add_top_port("reset", PortDirection.INPUT)
    project.add_top_port("data_in", PortDirection.INPUT, width=97, range="[5:101]")
    project.add_top_port("data_out", PortDirection.OUTPUT, width=97, range="[5:101]")
    options = SmokeTbOptions(cycles=2, reset_cycles=3, check_unknowns=False)

    files = generate_smoke_tb(project, options)
    assert files.resets_driven == [{"name": "reset", "polarity": "active_high"}]
    assert re.findall(r"^\s+reset = (1'b[01]);$", files.tb_sv_text, re.MULTILINE) == ["1'b0", "1'b1", "1'b0"]
    assert "logic [96:0] data_in" in files.tb_sv_text
    assert "$isunknown" not in files.tb_sv_text
    assert json.loads(json.dumps(options.to_dict())) == options.to_dict()

    result = run_smoke_simulation(project, wrapper_path=wrapper, options=options)
    assert result.passed, (result.summary, result.stdout, result.stderr)
    assert result.exit_code == 0
    assert result.cycles_run == 2
    value = re.search(r"^SMOKE_CHECK data_out=([0-9a-f]+)$", result.stdout, re.MULTILINE)
    assert value and int(value[1], 16) == 2 * ((2**97 - 1) // 3) + 1
    assert wrapper.read_text(encoding="utf-8") == source


def test_write_smoke_tb_does_not_touch_example(tmp_path):
    project = load_stitch_yaml(ASIC).project
    before = {path: path.stat().st_mtime_ns for path in ASIC.parent.rglob("*")}
    files = generate_smoke_tb(project)
    paths = write_smoke_tb(project, tmp_path)
    assert paths == {
        "tb_sv": tmp_path / "tb_asic_chip_top.sv", "cpp_main": tmp_path / "tb_asic_chip_top_main.cpp",
    }
    assert paths["tb_sv"].read_text(encoding="utf-8") == files.tb_sv_text
    assert paths["cpp_main"].read_text(encoding="utf-8") == files.cpp_main_text
    assert before == {path: path.stat().st_mtime_ns for path in ASIC.parent.rglob("*")}


def test_missing_verilator_returns_failure(tmp_path, monkeypatch):
    project = load_stitch_yaml(ASIC).project
    monkeypatch.setattr(smoke_tb.shutil, "which", lambda name: None)
    result = run_smoke_simulation(project, work_dir=tmp_path)
    assert not result.passed
    assert result.exit_code == -1
    assert result.summary == "Verilator not found in PATH"
    assert not list(tmp_path.iterdir())

"""Package pin assignment, pad model and pad wrapper integration checks."""

import csv
import json
import subprocess
from collections import Counter
from io import StringIO
from pathlib import Path

import pytest

from rtl_studio.core.io_pad_ring import (
    IoPadEntry,
    IoPadRingConfig,
    IoPadRingReport,
    auto_generate_pad_ring,
    validate_pad_ring,
)
from rtl_studio.core.models import ProjectSettings
from rtl_studio.core.project import Project
from rtl_studio.generator.pad_wrapper import (
    generate_pad_cell_models,
    generate_pad_wrapper,
    generate_pinout_csv,
    generate_pinout_markdown,
    write_pad_ring_pack,
)
from rtl_studio.server.yaml_spec import load_spec

DEMO_DIR = Path(__file__).resolve().parents[1] / "examples" / "v33_full_asic_demo"


@pytest.fixture(scope="module")
def demo_project():
    return load_spec(DEMO_DIR / "asic_chip_top.chip.yaml").project


def _lint(tmp_path, *files, top=None):
    options = ["--top-module", top] if top else []
    result = subprocess.run(
        ["verilator", "--lint-only", "-Wall", *options, *map(str, files)],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        timeout=30,
    )
    diagnostics = result.stdout + result.stderr
    assert result.returncode == 0, diagnostics
    assert "%Warning" not in diagnostics, diagnostics


def test_auto_pad_ring_places_all_demo_pins(demo_project):
    config = auto_generate_pad_ring(demo_project)
    report = validate_pad_ring(demo_project, config)
    assert report == validate_pad_ring(demo_project)
    assert report.package_name == "QFN48"
    assert not report.issues
    assert report.summary["errors"] == report.summary["warnings"] == 0
    assert report.summary["signal_pads"] == 10
    assert report.summary["power_pads"] == report.summary["ground_pads"] == 4
    assert [pad.pin_number for pad in config.entries] == list(range(1, 19))
    assert set(report.sides) == {"NORTH", "SOUTH", "EAST", "WEST"}
    by_side = {
        side: {entry.port_name for entry in entries if entry.port_name is not None}
        for side, entries in report.sides.items()
    }
    assert by_side == {
        "NORTH": {"clk_sys", "clk_peri", "rst_sys_n", "rst_peri_n"},
        "WEST": {f"ext_irq[{bit}]" for bit in range(4)},
        "EAST": {"dma_irq", "uart_tx"},
        "SOUTH": set(),
    }
    for entries in report.sides.values():
        assert {entry.io_type for entry in entries} >= {"PWR", "GND"}
        assert [entry.pin_number for entry in entries] == sorted(entry.pin_number for entry in entries)


def test_validation_catches_conflicts_and_specific_missing_bits(demo_project):
    config = IoPadRingConfig(entries=[
        IoPadEntry("PAD_UNKNOWN", "no_port", "EAST", 10, "OUT"),
        IoPadEntry("PAD_IRQ", "ext_irq[4]", "WEST", 3, "IN"),
        IoPadEntry("PAD_IRQ", "ext_irq[0]", "WEST", 2, "IN"),
        IoPadEntry("PAD_TX", "uart_tx", "EAST", 3, "IN"),
    ])
    report = validate_pad_ring(demo_project, config)
    assert [entry.pin_number for entry in report.sides["WEST"]] == [2, 3]
    errors = [issue for issue in report.issues if issue.severity == "ERROR"]
    assert Counter(issue.code for issue in errors) == {
        "PAD_DUPLICATE_PIN": 1, "PAD_DUPLICATE_NAME": 1, "PAD_UNKNOWN_PORT": 2, "PAD_DIRECTION_MISMATCH": 1,
        "PAD_MISSING_TIMING_PAD": 4,
    }
    assert next(issue for issue in errors if issue.code == "PAD_DUPLICATE_PIN").pin_number == 3
    assert next(issue for issue in errors if issue.code == "PAD_DIRECTION_MISMATCH").pad_name == "PAD_TX"
    assert {issue.message for issue in errors if issue.code == "PAD_MISSING_TIMING_PAD"} == {
        f"No pad assigned to {port}." for port in ("clk_sys", "clk_peri", "rst_sys_n", "rst_peri_n")
    }
    with pytest.raises(ValueError, match="PAD_MISSING_TIMING_PAD"):
        generate_pad_wrapper(demo_project, config)
    warnings = [issue for issue in report.issues if issue.severity == "WARNING"]
    assert sum(issue.code == "PAD_MISSING_POWER" for issue in warnings) == 2
    irq_coverage = next(issue for issue in warnings if "ext_irq" in issue.message)
    assert irq_coverage.code == "PAD_UNMAPPED_PORT"
    assert all(f"ext_irq[{index}]" in irq_coverage.message for index in (1, 2, 3))
    assert "ext_irq[0]" not in irq_coverage.message


def test_two_physical_pads_cannot_drive_the_same_core_input(demo_project):
    config = auto_generate_pad_ring(demo_project)
    config.entries.append(IoPadEntry("PAD_CLK_SECOND", "clk_sys[0]", "SOUTH", 19, "IN"))
    report = validate_pad_ring(demo_project, config)
    assert [(issue.code, issue.pad_name) for issue in report.issues] == [("PAD_DUPLICATE_PIN", "PAD_CLK_SECOND")]
    with pytest.raises(ValueError, match="PAD_DUPLICATE_PIN"):
        generate_pad_wrapper(demo_project, config)


def test_pinout_exports_and_json_round_trip(demo_project):
    config = auto_generate_pad_ring(demo_project, package_name="TQFP64", include_power_pads=False)
    clock = next(entry for entry in config.entries if entry.port_name == "clk_sys")
    clock.pad_cell = "PDIDGZ"
    clock.drive_ma = 8
    clock.pull = "up"
    clock.power_domain = "PD_AON"
    clock.alt_funcs = ["GPIO0", "UART0_TX", "ALT|3"]
    config.entries.reverse()
    report = validate_pad_ring(demo_project, config)
    assert report.summary["warnings"] == 2
    assert all(issue.code == "PAD_MISSING_POWER" for issue in report.issues)

    for value in (clock, config, report, *report.issues):
        encoded = json.loads(json.dumps(value.to_dict()))
        assert type(value).from_dict(encoded) == value
    assert IoPadEntry.from_dict({
        "pad_name": "PAD_GPIO", "port_name": "gpio", "side": "SOUTH", "pin_number": 1, "io_type": "INOUT",
    }).pad_cell == "ASIC_PAD_INOUT"

    csv_text = generate_pinout_csv(config)
    rows = list(csv.DictReader(StringIO(csv_text)))
    assert csv_text == generate_pinout_csv(report)
    assert list(rows[0]) == [
        "pin_number", "side", "pad_name", "port_name", "io_type", "pad_cell", "drive_ma", "pull", "power_domain",
        "alt_funcs",
    ]
    assert [int(row["pin_number"]) for row in rows] == list(range(1, 11))
    clock_row = next(row for row in rows if row["port_name"] == "clk_sys")
    assert clock_row["pad_cell"] == "PDIDGZ"
    assert clock_row["drive_ma"] == "8" and clock_row["pull"] == "up" and clock_row["power_domain"] == "PD_AON"
    assert clock_row["alt_funcs"] == "GPIO0;UART0_TX;ALT|3"

    markdown = generate_pinout_markdown(report)
    assert markdown.startswith("# TQFP64 Pinout\n")
    assert "| NORTH | PAD_CLK_SYS | clk_sys | IN | PDIDGZ | 8 | up | PD_AON | GPIO0;UART0_TX;ALT&#124;3 |" in markdown
    wrapper, exported_csv, exported_report = generate_pad_wrapper(demo_project, config, top_wrapper_name="tqfp64_top")
    assert "module tqfp64_top" in wrapper
    assert "PDIDGZ PAD_CLK_SYS (.PAD(pad_clk_sys), .CORE(core_clk_sys));" in wrapper
    assert exported_csv == csv_text
    assert exported_report == report


def test_demo_pad_pack_passes_verilator_wall(demo_project, tmp_path):
    paths = write_pad_ring_pack(demo_project, tmp_path / "pad_pack")
    assert {path.name for path in paths.values()} == {
        "asic_chip_top_pad_top.sv", "asic_io_pads.sv", "asic_chip_top_pinout.csv", "asic_chip_top_pinout.md",
    }
    wrapper, csv_text, report = generate_pad_wrapper(demo_project)
    assert paths["wrapper"].read_text() == wrapper
    assert paths["pad_cells"].read_text() == generate_pad_cell_models()
    assert paths["pinout_csv"].read_text() == csv_text
    assert paths["pinout_md"].read_text() == generate_pinout_markdown(report)
    assert "asic_chip_top u_core (" in wrapper
    assert ".ext_irq({core_ext_irq_3, core_ext_irq_2, core_ext_irq_1, core_ext_irq_0})" in wrapper
    for side in report.sides:
        assert f"// {side} pins" in wrapper
    _lint(tmp_path, paths["pad_cells"])
    _lint(tmp_path, *demo_project.ordered_rtl_files(), DEMO_DIR / "asic_chip_top.sv", paths["pad_cells"],
          paths["wrapper"], top="asic_chip_top_pad_top")


def test_bidir_analog_and_offset_vector_pads_pass_verilator_wall(tmp_path):
    project = Project(settings=ProjectSettings(top_module_name="gpio_core"))
    project.add_top_port("enable", "INPUT")
    project.add_top_port("gpio", "INOUT", width=2, range="[5:4]")
    project.add_top_port("sense", "OUTPUT", width=2, range="[5:4]")
    config = auto_generate_pad_ring(project)
    analog = next(entry for entry in config.entries if entry.port_name == "gpio[4]")
    analog.io_type = "ANALOG"
    analog.pad_cell = "ASIC_PAD_ANA"
    paths = write_pad_ring_pack(project, tmp_path, config)
    core = tmp_path / "gpio_core.sv"
    core.write_text("""\
module gpio_core (input wire enable, inout wire [5:4] gpio, output wire [5:4] sense);
  assign gpio = enable ? 2'b01 : 2'bzz;
  assign sense = gpio;
endmodule
""", encoding="utf-8")
    report = validate_pad_ring(project, config)
    assert not report.issues
    assert {entry.port_name for entry in report.sides["SOUTH"]} == {None, "gpio[5]", "gpio[4]"}
    wrapper = paths["wrapper"].read_text()
    assert "ASIC_PAD_ANA PAD_GPIO_4 (.PAD(pad_gpio_4));" in wrapper
    assert ".gpio({pad_gpio_5, pad_gpio_4})" in wrapper
    _lint(tmp_path, core, paths["pad_cells"], paths["wrapper"], top="gpio_core_pad_top")

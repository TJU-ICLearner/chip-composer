"""Generate and run a connectivity smoke test for a project wrapper."""

import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from pathlib import Path

from rtl_studio.checker.clock_reset_tree import build_clock_reset_trees
from rtl_studio.core.models import PortDirection, TopPort
from rtl_studio.core.project import Project
from rtl_studio.core.sv_interface import parse_interface_port

from .verilator import _STRICT_WARNINGS, _output_text
from .wrapper_gen import GenerationOptions, WrapperGenerator, _range, _top_name, normalize_output_path


_SMOKE_PASS = re.compile(r"^SMOKE_PASS cycles=(\d+) outputs=(\d+)$", re.MULTILINE)


@dataclass
class SmokeTbOptions:
    cycles: int = 40
    reset_cycles: int = 5
    clock_periods_ns: dict[str, int] = field(default_factory=dict)
    check_unknowns: bool = True
    trace_vcd: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class SmokeTbFiles:
    tb_sv_text: str
    cpp_main_text: str
    top_module: str
    tb_module: str
    clocks_driven: list[str]
    resets_driven: list[dict[str, str]]
    inputs_driven: list[str]
    outputs_monitored: list[str]

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class SmokeSimResult:
    passed: bool
    exit_code: int
    top_module: str
    cycles_run: int
    clocks_driven: list[str]
    resets_driven: list[str]
    outputs_checked: int
    summary: str
    stdout: str
    stderr: str
    tb_path: str | None = None
    vcd_path: str | None = None
    duration_ms: int = 0
    simulated_source_mode: str | None = None
    simulated_source_sha256: str | None = None
    simulated_source_path: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class SmokeSource:
    path: Path
    content: bytes
    mode: str
    sha256: str


def _clock_periods(clocks: list[str], options: SmokeTbOptions) -> dict[str, int]:
    for name, period in options.clock_periods_ns.items():
        if name not in clocks:
            raise ValueError(f"Clock period specified for a non-clock port: {name}")
        if type(period) is not int or period < 1:
            raise ValueError(f"Clock period for {name} must be a positive integer in ns")
    periods = dict(options.clock_periods_ns)
    next_default = 10
    for name in clocks:
        if name not in periods:
            while next_default in periods.values():
                next_default += 4
            periods[name] = next_default
            next_default += 4
    return {name: periods[name] for name in clocks}


def _signal_declaration(port: TopPort) -> str:
    name = port.port_name
    if interface := parse_interface_port(port):
        return f"    {interface[0]} {name}();"
    kind = {
        PortDirection.INPUT: "logic",
        PortDirection.OUTPUT: "wire",
        PortDirection.INOUT: "tri0",  # Weak pull-down when the DUT releases the line.
    }[port.direction]
    # Packed connections align by bit position regardless of the DUT's bounds.
    parts = [kind, "signed" if port.signed else "", _range(port.width), name]
    return "    " + " ".join(part for part in parts if part) + ";"


def _stimulus(port: TopPort, cycle: str) -> str:
    # Complementary patterns exercise every bit. Both values are nonzero on buses.
    if port.width == 1:
        return f"~{cycle}[0]"
    mask = (1 << port.width) - 1
    alternating = mask // 3
    return f"{cycle}[0] ? {port.width}'h{mask ^ alternating:x} : {port.width}'h{alternating:x}"


def _render_sv(top, tb, ports, periods, resets, inputs, outputs, options):
    prefix = "smoke_"
    while any(port.port_name.startswith(prefix) for port in ports):
        prefix += "_"
    dut = f"{prefix}dut"
    cycle = f"{prefix}cycle"
    step_ns = max(periods.values(), default=10)
    deasserted = {reset["name"]: int(reset["polarity"] == "active_low") for reset in resets}

    lines = [
        f"// Connectivity smoke test for {top}.",
        f"module {tb};",
        "    timeunit 1ns;",
        "    timeprecision 1ps;",
        "",
        *(_signal_declaration(port) for port in ports),
        "",
    ]
    if ports:
        connections = ",\n".join(f"        .{port.port_name}({port.port_name})" for port in ports)
        lines.extend([f"    {top} {dut} (", connections, "    );"])
    else:
        lines.append(f"    {top} {dut} ();")
    for name, period in periods.items():
        half_period = f"{period * 500}ps" if period % 2 else f"{period // 2}ns"
        lines.extend([
            "",
            "    initial begin",
            f"        {name} = 1'b0;",
            f"        forever #{half_period} {name} = ~{name};",
            "    end",
        ])

    lines.extend(["", "    initial begin"])
    lines.extend(f"        {name} = 1'b{value};" for name, value in deasserted.items())
    lines.extend(f"        {port.port_name} = '0;" for port in inputs)
    if options.trace_vcd:
        lines.extend([f'        $dumpfile("{tb}.vcd");', f"        $dumpvars(0, {dut});"])
    lines.extend([
        "        // Offset stimulus and sampling from every clock edge.",
        "        #1ps;",
        *(f"        {name} = 1'b{1 - value};" for name, value in deasserted.items()),
    ])
    if reset_time := options.reset_cycles * step_ns:
        lines.append(f"        #{reset_time}ns;")
    else:
        lines.append("        #1ps;")
    lines.extend(f"        {name} = 1'b{value};" for name, value in deasserted.items())
    lines.append("        #1ps;")
    cycles = f"32'd{options.cycles}"
    lines.append(f"        for (int unsigned {cycle} = 0; {cycle} < {cycles}; {cycle}++) begin")
    lines.extend(f"            {port.port_name} = {_stimulus(port, cycle)};" for port in inputs)
    lines.append(f"            #{step_ns}ns;")
    if options.check_unknowns:
        for port in outputs:
            name = port.port_name
            lines.extend([
                f"            if ($isunknown({name}))",
                f'                $fatal(1, "SMOKE_CHECK {name} has X/Z in cycle %0d", {cycle} + 1);',
            ])
    lines.append("        end")
    for port in outputs:
        lines.append(f'        $display("SMOKE_CHECK {port.port_name}=%h", {port.port_name});')
    lines.extend([
        f'        $display("SMOKE_PASS cycles=%0d outputs=%0d", {cycles}, {len(outputs)});',
        "        $finish;",
        "    end",
        "endmodule",
        "",
    ])
    return "\n".join(lines)


def _render_cpp(top: str, tb: str) -> str:
    return f'''// Build with Verilator --cc --exe --build --timing --top-module {tb} --prefix V{top}.
// Add --trace when the testbench writes a VCD.
#include "V{top}.h"
#include "verilated.h"

int main(int argc, char** argv) {{
    VerilatedContext context;
    context.commandArgs(argc, argv);
    context.traceEverOn(true);
    V{top} model{{&context}};

    while (!context.gotFinish()) {{
        model.eval();
        if (context.gotFinish() || !model.eventsPending()) {{
            break;
        }}
        context.time(model.nextTimeSlot());
    }}

    model.final();
    return context.gotFinish() ? 0 : 1;
}}
'''


def generate_smoke_tb(project: Project, options: SmokeTbOptions | None = None) -> SmokeTbFiles:
    """Generate a portable SV test sequence and a Verilator timing driver."""
    options = options or SmokeTbOptions()
    if type(options.cycles) is not int or not 1 <= options.cycles < 2**32:
        raise ValueError("Smoke test cycles must be a positive 32-bit count")
    if type(options.reset_cycles) is not int or options.reset_cycles < 0:
        raise ValueError("Reset cycles must be a nonnegative integer")
    top = _top_name(project)
    tb = f"tb_{top}"
    ports = sorted(project.top_ports.values(), key=lambda port: port.order)
    trees = build_clock_reset_trees(project)
    clocks = {node.port_name for node in trees.clock_trees if node.kind == "top_port"}
    reset_polarities = {node.port_name: node.polarity for node in trees.reset_trees if node.kind == "top_port"}
    clocks_driven, resets, inputs, outputs = [], [], [], []
    for port in ports:
        name = port.port_name
        if parse_interface_port(port):
            continue
        if not port.type_ok:
            raise ValueError(f"Cannot generate smoke test for unresolved port width: {name}")
        if port.direction == PortDirection.OUTPUT:
            outputs.append(port)
        elif port.direction == PortDirection.INPUT:
            if name in reset_polarities:
                polarity = reset_polarities[name]
                if polarity not in {"active_low", "active_high"}:
                    raise ValueError(f"Cannot determine polarity for top-level reset: {name}")
                resets.append({"name": name, "polarity": polarity})
            elif name in clocks:
                clocks_driven.append(name)
            else:
                inputs.append(port)

    periods = _clock_periods(clocks_driven, options)
    return SmokeTbFiles(
        tb_sv_text=_render_sv(top, tb, ports, periods, resets, inputs, outputs, options),
        cpp_main_text=_render_cpp(top, tb),
        top_module=top,
        tb_module=tb,
        clocks_driven=clocks_driven,
        resets_driven=resets,
        inputs_driven=[port.port_name for port in inputs],
        outputs_monitored=[port.port_name for port in outputs],
    )


def _write_files(files: SmokeTbFiles, directory: Path) -> dict[str, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    sv = directory / f"{files.tb_module}.sv"
    cpp = directory / f"{files.tb_module}_main.cpp"
    sv.write_text(files.tb_sv_text, encoding="utf-8")
    cpp.write_text(files.cpp_main_text, encoding="utf-8")
    return {"tb_sv": sv, "cpp_main": cpp}


def write_smoke_tb(
    project: Project, output_dir: str | Path, options: SmokeTbOptions | None = None,
) -> dict[str, Path]:
    """Write the smoke files and return their paths under ``tb_sv`` and ``cpp_main``."""
    return _write_files(generate_smoke_tb(project, options), Path(output_dir))


def _run(command: list[str], directory: Path, deadline: float) -> subprocess.CompletedProcess:
    timeout = max(0, deadline - time.monotonic())
    with subprocess.Popen(
        command, cwd=directory, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, errors="replace", start_new_session=os.name == "posix",
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as error:
            if os.name == "posix":
                # The Verilator build starts make and compiler subprocesses.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                process.kill()
            stdout, stderr = process.communicate()
            error.output, error.stderr = stdout, stderr
            raise
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def _build_command(executable, project, files, paths, wrapper, options, *, original=None):
    ordered = [Path(path).resolve() for path in project.ordered_rtl_files()]
    sources = list(dict.fromkeys(
        wrapper if path == original else path for path in ordered if path.suffix.lower() in {".sv", ".v"}
    ))
    if wrapper not in sources:
        sources.append(wrapper)
    includes = dict.fromkeys([
        *(Path(path).resolve() for path in project.settings.include_paths),
        *([original.parent] if original is not None else []),
        *(path.parent for path in [*ordered, wrapper]),
    ])
    return [
        executable, "--cc", "--exe", "--build", "--timing", "--assert", "-j", "2",
        "--top-module", files.tb_module, "--prefix", f"V{files.top_module}",
        "--timescale", "1ns/1ps",
        "-Wno-DECLFILENAME", "-Wno-TIMESCALEMOD", "-Wno-fatal",
        *(f"-Werror-{warning}" for warning in _STRICT_WARNINGS),
        *(["--trace"] if options.trace_vcd else []),
        *(f"-I{path}" for path in includes),
        *(f"+define+{define.removeprefix('-D')}" for define in project.settings.defines),
        *map(str, sources), str(paths["tb_sv"]), str(paths["cpp_main"]),
    ]


def run_smoke_simulation(
    project: Project, *, work_dir: str | Path | None = None, wrapper_path: str | Path | None = None,
    source: SmokeSource | None = None, options: SmokeTbOptions | None = None, timeout_sec: int = 60,
) -> SmokeSimResult:
    """Build and run a temporary Verilator model.

    An explicit work directory retains the generated testbench files and any
    trace in a per-run subdirectory. Otherwise only a requested VCD is retained.
    X/Z detection in the SV testbench requires a four-state simulator.
    """
    started = time.monotonic()
    result = SmokeSimResult(
        passed=False, exit_code=-1, top_module=project.settings.top_module_name, cycles_run=0,
        clocks_driven=[], resets_driven=[], outputs_checked=0, summary="", stdout="", stderr="",
    )
    options = options or SmokeTbOptions()
    phase = "setup"
    try:
        original = Path(project.original_rtl).resolve() if project.original_rtl else None
        if source is not None:
            original = source.path.resolve()
            if source.mode not in {"original_exact", "surgical_patch"} or sha256(source.content).hexdigest() != source.sha256:
                raise ValueError("The reviewed RTL does not match its source provenance")
            result.simulated_source_mode = source.mode
            result.simulated_source_sha256 = source.sha256
            result.simulated_source_path = str(original)
        elif original is not None and wrapper_path is None:
            raise ValueError("Original-backed smoke simulation requires reviewed RTL bytes")
        executable = shutil.which("verilator")
        if not executable:
            result.summary = "Verilator not found in PATH"
            return result
        files = generate_smoke_tb(project, options)
        result.clocks_driven = files.clocks_driven
        result.resets_driven = [reset["name"] for reset in files.resets_driven]
        artifacts = None
        if work_dir is not None:
            work_dir = Path(work_dir).resolve()
            work_dir.mkdir(parents=True, exist_ok=True)
            artifacts = Path(tempfile.mkdtemp(prefix=f"{files.tb_module}-", dir=work_dir))
            result.tb_path = str(_write_files(files, artifacts)["tb_sv"])

        with tempfile.TemporaryDirectory(prefix="rtl-studio-smoke-") as temporary:
            directory = Path(temporary).resolve()
            paths = _write_files(files, directory)
            if source is not None:
                wrapper = directory / (original.stem + (".sv" if original.suffix.lower() == ".svh" else ".v"
                                                       if original.suffix.lower() == ".vh" else original.suffix))
                wrapper.write_bytes(source.content)
            elif wrapper_path is None:
                generation = GenerationOptions.from_project(project)
                generation.emit_header = False
                wrapper = normalize_output_path(directory / files.top_module, generation.language)
                wrapper.write_text(WrapperGenerator.generate(project, generation), encoding="utf-8")
                result.simulated_source_mode = "clean_wrapper"
                result.simulated_source_sha256 = sha256(wrapper.read_bytes()).hexdigest()
            else:
                wrapper = Path(wrapper_path).resolve(strict=True)
                result.simulated_source_mode = "explicit_wrapper"
                result.simulated_source_sha256 = sha256(wrapper.read_bytes()).hexdigest()
                result.simulated_source_path = str(wrapper)

            deadline = started + timeout_sec
            phase = "build"
            build = _run(_build_command(executable, project, files, paths, wrapper, options, original=original),
                         directory, deadline)
            result.stdout, result.stderr = build.stdout, build.stderr
            result.exit_code = build.returncode
            if build.returncode:
                result.summary = f"Verilator build failed (exit {build.returncode})"
                return result

            phase = "simulation"
            run = _run([str(directory / "obj_dir" / f"V{files.top_module}")], directory, deadline)
            result.stdout += run.stdout
            result.stderr += run.stderr
            result.exit_code = run.returncode
            trace = directory / f"{files.tb_module}.vcd"
            if options.trace_vcd and trace.is_file():
                if artifacts is None:
                    artifacts = Path(tempfile.mkdtemp(prefix="rtl-studio-smoke-trace-"))
                result.vcd_path = str(shutil.copyfile(trace, artifacts / trace.name))

            completion = _SMOKE_PASS.findall(run.stdout)
            if len(completion) == 1:
                result.cycles_run, result.outputs_checked = map(int, completion[0])
            if run.returncode:
                result.summary = f"Verilator simulation failed (exit {run.returncode})"
            elif (result.cycles_run, result.outputs_checked) != (options.cycles, len(files.outputs_monitored)):
                result.summary = "Verilator simulation ended before completing the smoke checks"
            elif options.trace_vcd and result.vcd_path is None:
                result.summary = "Verilator simulation completed without the requested VCD trace"
            else:
                result.passed = True
                result.summary = f"Smoke simulation passed ({result.cycles_run} cycles, {result.outputs_checked} outputs)"
    except subprocess.TimeoutExpired as error:
        result.exit_code = -1
        result.stdout += _output_text(error.stdout)
        result.stderr += _output_text(error.stderr)
        result.summary = f"Verilator {phase} timed out after {timeout_sec} seconds"
    except (OSError, ValueError) as error:
        result.exit_code = -1
        result.summary = f"Smoke simulation {phase} failed: {error}"
    finally:
        result.duration_ms = int((time.monotonic() - started) * 1000)
    return result

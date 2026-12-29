"""Plan and apply a synchronizer insertion to a single crossing endpoint."""

import os
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from itertools import count
from pathlib import Path
from tempfile import NamedTemporaryFile

from rtl_studio.checker.cdc import ResetDomainInfo, _clock_source_name, _project_attrs, analyze_domains
from rtl_studio.core.bit_slice import apply_bit_slice_connection, connection_slices, has_pin_slice_binding
from rtl_studio.core.connection_engine import ConnectionIndex
from rtl_studio.core.models import (
    ModuleParseStatus, NetType, PortDirection, WidthMapping, make_inst_ref, parse_endpoint_ref,
)
from rtl_studio.core.naming import classify_timing, endpoint_drives, is_valid_identifier, sanitize_identifier
from rtl_studio.parser.slang_parser import parse_files


_RTL = {
    "2ff_sync": ("chip_sync_2ff", """\
(* chip_cdc = "2ff_sync" *)
module chip_sync_2ff #(
    parameter int DATA_W = 1
) (
    (* chip_role = "clock" *) input logic dst_clk,
    (* chip_role = "reset" *) input logic dst_rst_n,
    (* chip_clk = "async", chip_rst = "none" *) input logic [DATA_W-1:0] din,
    (* chip_clk = "dst_clk", chip_rstn = "dst_rst_n" *) output logic [DATA_W-1:0] dout
);
    // For stable control bits. A changing bus needs a handshake or FIFO.
    (* async_reg = "true" *) logic [DATA_W-1:0] meta_q;
    always_ff @(posedge dst_clk or negedge dst_rst_n) begin
        if (!dst_rst_n) begin
            meta_q <= '0;
            dout <= '0;
        end else begin
            meta_q <= din;
            dout <= meta_q;
        end
    end
endmodule
"""),
    "async_fifo": ("chip_async_fifo", """\
(* chip_cdc = "async_fifo" *)
module chip_async_fifo #(
    parameter int DATA_W = 8,
    parameter int DEPTH = 8
) (
    (* chip_role = "clock", chip_clk = "wr_clk", chip_rstn = "wr_rst_n" *) input logic wr_clk,
    (* chip_role = "reset", chip_clk = "wr_clk", chip_rstn = "wr_rst_n" *) input logic wr_rst_n,
    (* chip_clk = "wr_clk", chip_rstn = "wr_rst_n" *) input logic wr_valid,
    (* chip_clk = "wr_clk", chip_rstn = "wr_rst_n" *) output logic wr_ready,
    (* chip_clk = "wr_clk", chip_rstn = "wr_rst_n" *) input logic [DATA_W-1:0] wr_data,
    (* chip_role = "clock", chip_clk = "rd_clk", chip_rstn = "rd_rst_n" *) input logic rd_clk,
    (* chip_role = "reset", chip_clk = "rd_clk", chip_rstn = "rd_rst_n" *) input logic rd_rst_n,
    (* chip_clk = "rd_clk", chip_rstn = "rd_rst_n" *) output logic rd_valid,
    (* chip_clk = "rd_clk", chip_rstn = "rd_rst_n" *) input logic rd_ready,
    (* chip_clk = "rd_clk", chip_rstn = "rd_rst_n" *) output logic [DATA_W-1:0] rd_data
);
    // DEPTH must be a power of two, at least two. Reset both sides to flush.
    localparam int ADDR_W = $clog2(DEPTH);
    localparam int PTR_W = ADDR_W + 1;
    localparam logic [PTR_W-1:0] FULL_MASK = PTR_W'(3) << (PTR_W - 2);

    logic [DATA_W-1:0] mem [0:DEPTH-1];
    logic [DATA_W-1:0] last_read_q;
    logic [PTR_W-1:0] wr_bin_q, rd_bin_q, wr_gray_q, rd_gray_q;
    logic [PTR_W-1:0] wr_bin_next, rd_bin_next, wr_gray_next, rd_gray_next;
    (* async_reg = "true" *) logic [PTR_W-1:0] rd_meta_q, rd_in_wr_q, wr_meta_q, wr_in_rd_q;
    logic full_q, empty_q, push, pop;

    assign wr_ready = !full_q;
    assign rd_valid = !empty_q;
    assign push = wr_valid && wr_ready;
    assign pop = rd_valid && rd_ready;
    assign rd_data = rd_valid ? mem[rd_bin_q[ADDR_W-1:0]] : last_read_q;
    assign wr_bin_next = wr_bin_q + PTR_W'(push);
    assign rd_bin_next = rd_bin_q + PTR_W'(pop);
    assign wr_gray_next = (wr_bin_next >> 1) ^ wr_bin_next;
    assign rd_gray_next = (rd_bin_next >> 1) ^ rd_bin_next;

    always_ff @(posedge wr_clk) begin
        if (push) mem[wr_bin_q[ADDR_W-1:0]] <= wr_data;
    end

    always_ff @(posedge wr_clk or negedge wr_rst_n) begin
        if (!wr_rst_n) begin
            wr_bin_q <= '0;
            wr_gray_q <= '0;
            rd_meta_q <= '0;
            rd_in_wr_q <= '0;
            full_q <= 1'b1;
        end else begin
            wr_bin_q <= wr_bin_next;
            wr_gray_q <= wr_gray_next;
            rd_meta_q <= rd_gray_q;
            rd_in_wr_q <= rd_meta_q;
            full_q <= wr_gray_next == (rd_in_wr_q ^ FULL_MASK);
        end
    end

    always_ff @(posedge rd_clk or negedge rd_rst_n) begin
        if (!rd_rst_n) begin
            rd_bin_q <= '0;
            rd_gray_q <= '0;
            wr_meta_q <= '0;
            wr_in_rd_q <= '0;
            empty_q <= 1'b1;
            last_read_q <= '0;
        end else begin
            rd_bin_q <= rd_bin_next;
            rd_gray_q <= rd_gray_next;
            wr_meta_q <= wr_gray_q;
            wr_in_rd_q <= wr_meta_q;
            empty_q <= rd_gray_next == wr_in_rd_q;
            if (pop) last_read_q <= rd_data;
        end
    end
endmodule
"""),
    "reset_sync": ("chip_reset_sync", """\
(* chip_cdc = "reset_sync" *)
module chip_reset_sync (
    (* chip_role = "clock" *) input logic dst_clk,
    (* chip_clk = "async", chip_rst = "none" *) input logic async_rst_n,
    (* chip_clk = "dst_clk", chip_rstn = "sync_rst_n" *) output logic sync_rst_n
);
    (* async_reg = "true" *) logic released_q;
    always_ff @(posedge dst_clk or negedge async_rst_n) begin
        if (!async_rst_n) begin
            released_q <= 1'b0;
            sync_rst_n <= 1'b0;
        end else begin
            released_q <= 1'b1;
            sync_rst_n <= released_q;
        end
    end
endmodule
"""),
    "handshake": ("chip_sync_handshake", """\
(* chip_cdc = "handshake" *)
module chip_sync_handshake #(
    parameter int DATA_W = 1
) (
    (* chip_role = "clock" *) input logic src_clk,
    (* chip_role = "reset" *) input logic src_rst_n,
    (* chip_role = "clock" *) input logic dst_clk,
    (* chip_role = "reset" *) input logic dst_rst_n,
    (* chip_clk = "src_clk", chip_rstn = "src_rst_n" *) input logic [DATA_W-1:0] src_data,
    (* chip_clk = "dst_clk", chip_rstn = "dst_rst_n" *) output logic [DATA_W-1:0] dst_data
);
    // One coherent sample per request/acknowledge cycle. Hold a pulse or
    // value until it can be sampled during an idle cycle.
    logic [DATA_W-1:0] held_data_q;
    logic req_q, ack_q;
    (* async_reg = "true" *) logic ack_meta_q, ack_src_q, req_meta_q, req_dst_q;

    always_ff @(posedge src_clk or negedge src_rst_n) begin
        if (!src_rst_n) begin
            held_data_q <= '0;
            req_q <= 1'b0;
            ack_meta_q <= 1'b0;
            ack_src_q <= 1'b0;
        end else begin
            ack_meta_q <= ack_q;
            ack_src_q <= ack_meta_q;
            if (req_q && ack_src_q) begin
                req_q <= 1'b0;
            end else if (!req_q && !ack_src_q) begin
                held_data_q <= src_data;
                req_q <= 1'b1;
            end
        end
    end

    always_ff @(posedge dst_clk or negedge dst_rst_n) begin
        if (!dst_rst_n) begin
            dst_data <= '0;
            ack_q <= 1'b0;
            req_meta_q <= 1'b0;
            req_dst_q <= 1'b0;
        end else begin
            req_meta_q <= req_q;
            req_dst_q <= req_meta_q;
            if (req_dst_q && !ack_q) dst_data <= held_data_q;
            ack_q <= req_dst_q;
        end
    end
endmodule
"""),
}


@dataclass
class SyncInsertResult:
    instance_name: str
    module_name: str
    sync_kind: str
    rtl_path: Path
    split_net_in: str
    split_net_out: str
    wired_clocks: dict[str, str]
    wired_resets: dict[str, str]
    width: int
    remaining_unplanned_cdc: int
    remaining_unplanned_rdc: int
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        result = {**asdict(self), "rtl_path": str(self.rtl_path)}
        if not self.warnings:
            del result["warnings"]
        return result


@dataclass(frozen=True)
class _Ports:
    data_in: str
    data_out: str
    src_clk: str | None = None
    src_rst: str | None = None
    dst_clk: str | None = None
    dst_rst: str | None = None
    src_reset_high: bool = False
    dst_reset_high: bool = False


_PORTS = {
    "2ff_sync": _Ports("din", "dout", dst_clk="dst_clk", dst_rst="dst_rst_n"),
    "async_fifo": _Ports("wr_data", "rd_data", "wr_clk", "wr_rst_n", "rd_clk", "rd_rst_n"),
    "reset_sync": _Ports("async_rst_n", "sync_rst_n", dst_clk="dst_clk"),
    "handshake": _Ports("src_data", "dst_data", "src_clk", "src_rst_n", "dst_clk", "dst_rst_n"),
}


@dataclass(frozen=True)
class _Wire:
    driver: str
    net_name: str
    invert: bool = False


@dataclass(frozen=True)
class _Split:
    net_id: str
    net_name: str
    source: str
    target: str
    original_connection: str | None
    instance_name: str
    module_name: str
    sync_kind: str
    output_net: str
    width: int
    ports: _Ports
    parameters: dict[str, str]
    clocks: dict[str, _Wire]
    resets: dict[str, _Wire]
    tie_offs: dict[str, str]
    floating: tuple[str, ...]
    warnings: tuple[str, ...]

    def preview(self) -> dict:
        return {
            "instance_name": self.instance_name,
            "module_name": self.module_name,
            "sync_kind": self.sync_kind,
            "net_name": self.net_name,
            "src_endpoint": self.source,
            "dst_endpoint": self.target,
            "split_net_in": self.net_name,
            "split_net_out": self.output_net,
            "width": self.width,
            "data_in": self.ports.data_in,
            "data_out": self.ports.data_out,
            "parameter_overrides": self.parameters,
            "wired_clocks": {pin: wire.net_name for pin, wire in self.clocks.items()},
            "wired_resets": {pin: wire.net_name for pin, wire in self.resets.items()},
            "inverted_timing_pins": [pin for pin, wire in (self.clocks | self.resets).items() if wire.invert],
            "tie_offs": self.tie_offs,
            "floating_outputs": list(self.floating),
            "warnings": list(self.warnings),
        }


def _write_source(path: Path, source: str) -> bool:
    """Create an RTL file, allowing reuse of an identical existing file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
        try:
            temporary.write_text(source, encoding="utf-8")
            os.link(temporary, path)
            return True
        except FileExistsError:
            # Another insertion may have published the same cached source.
            pass
        finally:
            temporary.unlink()
    if path.read_text(encoding="utf-8") != source:
        raise ValueError(f"Existing RTL differs from the generated synchronizer: {path}")
    return False


def _verilog_template(source: str, sync_kind: str) -> str:
    source = (source.replace("parameter int ", "parameter integer ")
              .replace("localparam int ", "localparam integer ")
              .replace("always_ff", "always"))
    source = source.replace("input logic", "input wire")
    output_type = "wire" if sync_kind == "async_fifo" else "reg"
    source = source.replace("output logic", f"output {output_type}")
    source = source.replace("logic ", "reg ").replace("<= '0;", "<= 0;")
    if sync_kind != "async_fifo":
        return source
    source = source.replace("localparam integer ADDR_W = $clog2(DEPTH);", """function integer addr_width;
        input integer depth;
        integer remaining;
        begin
            remaining = depth - 1;
            for (addr_width = 0; remaining > 0; addr_width = addr_width + 1)
                remaining = remaining >> 1;
        end
    endfunction
    localparam integer ADDR_W = addr_width(DEPTH);""")
    return (source.replace("localparam reg [PTR_W-1:0] FULL_MASK = PTR_W'(3)", "localparam [PTR_W-1:0] FULL_MASK = 3")
            .replace("    reg [PTR_W-1:0] wr_bin_next", "    wire [PTR_W-1:0] wr_bin_next")
            .replace("    reg full_q, empty_q, push, pop;", "    reg full_q, empty_q;\n    wire push, pop;")
            .replace("PTR_W'(push)", "{{(PTR_W-1){1'b0}}, push}")
            .replace("PTR_W'(pop)", "{{(PTR_W-1){1'b0}}, pop}"))


def generate_synchronizer_rtl(
    sync_kind: str, output_dir: Path | None = None, *, language: str = "systemverilog",
) -> tuple[str, str, Path | None]:
    """Return the module name, source, and optional written RTL path."""
    if sync_kind not in _RTL:
        raise ValueError(f"Unknown synchronizer kind: {sync_kind!r}")
    name, source = _RTL[sync_kind]
    extension = "sv"
    if language == "verilog":
        source, extension = _verilog_template(source, sync_kind), "v"
    path = Path(output_dir) / f"{name}.{extension}" if output_dir is not None else None
    if path is not None:
        _write_source(path, source)
    return name, source, path


def _unique_name(project, base, *, reserved=None):
    if not is_valid_identifier(base):
        base = sanitize_identifier(base)
    if base != reserved and project._scope_name_available(base):
        return base
    for suffix in count(2):
        name = f"{base}_{suffix}"
        if name != reserved and project._scope_name_available(name):
            return name


def _crossing_target(report, net, target):
    candidates = {
        crossing.target_endpoint for crossing in report.cdc_crossings
        if crossing.net_id == net.net_id and crossing.classification == "unplanned"
    } | {
        crossing.dst_endpoint for crossing in report.rdc_crossings
        if crossing.net_id == net.net_id and crossing.classification == "unplanned"
    }
    # Follow the net's sink order when more than one sink needs attention.
    if target is None:
        target = next((sink for sink in net.sinks if sink in candidates), None)
    if target not in candidates or target not in net.sinks:
        raise ValueError(f"No direct unplanned crossing on {net.net_name!r} to {target or 'any sink'}")
    return target


def _wire_for_pin(project, index, ref):
    port = index.ports.get(ref)
    if port is None:
        return None
    if endpoint_drives(ref, port):
        driver, invert = ref, False
    elif len(index.incoming.get(ref, ())) == 1:
        connection, = index.incoming[ref]
        if connection.width_mapping != WidthMapping.FULL:
            return None
        driver, invert = connection.source, connection.invert
    elif len(index.sink_nets.get(ref, ())) == 1:
        net, = index.sink_nets[ref]
        driver, invert = net.driver, False
    elif (binding := project.concats.get(ref)) is not None and len(binding.sources) == 1:
        driver, = binding.sources
        invert = False
    else:
        return None
    root = index.ports.get(driver)
    if root is None or root.width != 1 or not endpoint_drives(driver, root):
        return None
    net = index.driver_nets.get(driver)
    return _Wire(driver, net.net_name if net else root.port_name, invert)


def _timing_wire(project, index, report, attrs, endpoint, kind):
    _, owner, port_name = parse_endpoint_ref(endpoint)
    is_clock = kind == "clock"
    domains = report.port_clock_domains if is_clock else report.port_reset_domains
    domain = domains.get(endpoint)
    if domain is None or domain in ("none", "async", "static", "combinational"):
        return None
    attr = attrs.get(port_name)
    local_pin = getattr(attr, kind, None)
    if local_pin:
        return _wire_for_pin(project, index, make_inst_ref(owner, local_pin))

    # In the absence of a data-pin attribute the checker can infer timing from
    # an instance's single domain. Reuse its resolved timing pins in that case.
    references = {getattr(attr, kind) for attr in attrs.values()}
    wires = set()
    for ref, port in index.ports.items():
        if parse_endpoint_ref(ref)[1] != owner or domains.get(ref) != domain:
            continue
        timing = classify_timing(port.port_name)
        pin_attr = attrs.get(port.port_name)
        if (port.port_name in references or getattr(pin_attr, "role", None) == kind
                or (timing and timing.kind == kind)):
            if wire := _wire_for_pin(project, index, ref):
                wires.add(wire)
    if len(wires) == 1:
        return wires.pop()
    if wires:
        # The report groups clocks by root. Local inversions can still make
        # that root ambiguous when an instance has multiple clock pins.
        return None

    label = domain if is_clock else domain.name
    for ref, port in index.ports.items():
        if domains.get(ref) != domain or port.width != 1 or not endpoint_drives(ref, port):
            continue
        root_name = _clock_source_name(port.port_name) if is_clock else port.port_name
        if label in (ref, root_name):
            wires.add(_wire_for_pin(project, index, ref))
    return wires.pop() if len(wires) == 1 else None


def _custom_ports(module, attrs):
    pins = {port.port_name: port for port in module.ports}
    timing = {name for attr in attrs.values() for name in (attr.clock, attr.reset)}
    timing.update(name for name, attr in attrs.items() if attr.role in ("clock", "reset"))
    known_pairs = {(ports.data_in, ports.data_out) for ports in _PORTS.values()}
    pairs = [(din, dout) for din, dout in known_pairs if din in pins and dout in pins]
    if not pairs:
        inputs = [pin for pin in pins if pins[pin].direction == PortDirection.INPUT
                  and pin not in timing and classify_timing(pin) is None]
        outputs = [pin for pin in pins if pins[pin].direction == PortDirection.OUTPUT and pin not in timing]
        if len(inputs) == len(outputs) == 1:
            pairs = [(inputs[0], outputs[0])]
    if len(pairs) != 1:
        raise ValueError(f"Cannot identify one data input and output on {module.module_name!r}")
    (din, dout), = pairs
    src, dst = attrs.get(din), attrs.get(dout)
    if not dst or not dst.clock:
        raise ValueError(f"Annotate {module.module_name}.{dout} with its destination clock")

    def reset_pin(attr):
        pin = getattr(attr, "reset", None)
        return pin if pin not in ("none", din, dout) else None

    return _Ports(din, dout, getattr(src, "clock", None), reset_pin(src), dst.clock, reset_pin(dst),
                  getattr(src, "reset_polarity", None) == "active_high", dst.reset_polarity == "active_high")


def _timing_bindings(project, index, report, attrs, source, target, ports):
    clocks, resets, ties = {}, {}, {}
    for endpoint, clk_pin, rst_pin, active_high in (
        (source, ports.src_clk, ports.src_rst, ports.src_reset_high),
        (target, ports.dst_clk, ports.dst_rst, ports.dst_reset_high),
    ):
        _, owner, _ = parse_endpoint_ref(endpoint)
        instance = project.instances.get(owner)
        module_attrs = attrs.get(instance.module_name) if instance else None
        annotations = module_attrs.ports if module_attrs else {}
        if clk_pin:
            clock = _timing_wire(project, index, report, annotations, endpoint, "clock")
            if clock is None:
                raise ValueError(f"Cannot resolve the clock for {endpoint}")
            if clocks.setdefault(clk_pin, clock) != clock:
                raise ValueError(f"Synchronizer pin {clk_pin!r} would need two clocks")
        if rst_pin:
            domain = report.port_reset_domains.get(endpoint)
            if domain == "none":
                inactive = "1'b0" if active_high else "1'b1"
                if rst_pin in resets or ties.setdefault(rst_pin, inactive) != inactive:
                    raise ValueError(f"Synchronizer pin {rst_pin!r} would need two resets")
                continue
            reset = _timing_wire(project, index, report, annotations, endpoint, "reset")
            if reset is None or not isinstance(domain, ResetDomainInfo):
                raise ValueError(f"Cannot resolve the reset for {endpoint}")
            # The report expresses polarity at the root, accounting for any
            # inversion between the root and the original timing pin.
            reset = _Wire(reset.driver, reset.net_name, active_high != (domain.polarity == "active_high"))
            if rst_pin in ties or resets.setdefault(rst_pin, reset) != reset:
                raise ValueError(f"Synchronizer pin {rst_pin!r} would need two resets")
    return clocks, resets, ties


def _make_plan(
    project, *, net_name, dst_endpoint, sync_kind, custom_module, instance_name, independent_bits, gray_coded, language,
):
    net = next((net for net in project.nets.values() if net.net_name == net_name), None)
    if net is None:
        raise ValueError(f"Unknown net: {net_name!r}")
    if net.net_type != NetType.NORMAL or net.driver is None or net.width is None or net.width < 1:
        raise ValueError(f"Net {net_name!r} must have a single driver and a resolved width")

    report = analyze_domains(project)
    target = _crossing_target(report, net, dst_endpoint)
    index = ConnectionIndex(project)
    incoming = index.incoming.get(target, ())
    if any(conn.net_id != net.net_id or conn.source != net.driver for conn in incoming) or len(incoming) > 1:
        raise ValueError(f"{target} does not have a single direct connection on {net_name!r}")
    original = incoming[0].conn_id if incoming else None
    attrs = _project_attrs(project)
    parameters = {}
    warnings = ()
    if custom_module is not None:
        module = project.modules.get(custom_module)
        annotation = attrs.get(custom_module)
        if module is None or annotation is None or not annotation.cdc_kind:
            raise ValueError(f"Register custom module {custom_module!r} with a valid chip_cdc attribute")
        ports = _custom_ports(module, annotation.ports)
        module_name, sync_kind = module.module_name, "custom"
        fifo_controls = annotation.cdc_kind == "async_fifo"
        parameter = next((p for p in module.parameters if p.name == "DATA_W" and p.overridable), None)
        if parameter and (net.width > 1 or parameter.value_int != net.width):
            parameters["DATA_W"] = str(net.width)
        elif any(port.width != net.width for port in module.ports if port.port_name in (ports.data_in, ports.data_out)):
            raise ValueError(f"{module_name} has no data ports of width {net.width} or overridable DATA_W")
    else:
        module_name, source, _ = generate_synchronizer_rtl(sync_kind, language=language)
        if sync_kind == "2ff_sync" and net.width > 1 and not (independent_bits or gray_coded):
            warnings = (
                f"{net_name} is a {net.width}-bit bus. A bitwise 2-FF synchronizer can sample incoherent words. "
                "Use a handshake or async_fifo for coherent data.",
            )
        module = project.modules.get(module_name)
        if module and (not module.source_file or not Path(module.source_file).is_file()
                       or Path(module.source_file).read_text(encoding="utf-8") != source):
            raise ValueError(f"Module {module_name!r} already exists with different RTL")
        ports = _PORTS[sync_kind]
        fifo_controls = sync_kind == "async_fifo"
        if sync_kind == "reset_sync" and net.width != 1:
            raise ValueError("A reset synchronizer requires a one-bit active-low reset signal")
        if sync_kind != "reset_sync" and (net.width > 1 or fifo_controls):
            parameters["DATA_W"] = str(net.width)

    if instance_name is not None:
        project._require_name(instance_name)
    else:
        instance_name = _unique_name(project, f"u_sync_{net_name}")
    output_net = _unique_name(project, f"{net_name}_sync", reserved=instance_name)
    clocks, resets, ties = _timing_bindings(project, index, report, attrs, net.driver, target, ports)
    floating = ()
    if fifo_controls:
        # A single data edge carries no flow control. Sample while there is
        # room and drain automatically. The preview exposes both tie-offs.
        ties.update(wr_valid="1'b1", rd_ready="1'b1")
        floating = ("wr_ready", "rd_valid")
    if sync_kind in ("handshake", "async_fifo") and ties.keys() & {ports.src_rst, ports.dst_rst}:
        raise ValueError(f"{sync_kind} requires a connected reset on both sides")

    if custom_module is not None:
        expected_inputs = {ports.data_in, *clocks, *resets, *ties}
        expected_outputs = {ports.data_out, *floating}
        if (expected_inputs != {p.port_name for p in module.ports if p.direction == PortDirection.INPUT}
                or expected_outputs != {p.port_name for p in module.ports if p.direction == PortDirection.OUTPUT}
                or any(p.direction == PortDirection.INOUT for p in module.ports)):
            raise ValueError(f"Cannot automatically wire all ports on custom module {module_name!r}")
    return _Split(net.net_id, net_name, net.driver, target, original, instance_name, module_name,
                  sync_kind, output_net, net.width, ports, parameters, clocks, resets, ties, floating, warnings)


def plan_insert_synchronizer(
    project, *, net_name: str, dst_endpoint: str | None = None, sync_kind: str = "2ff_sync",
    custom_module: str | None = None, instance_name: str | None = None,
    independent_bits: bool = False, gray_coded: bool = False, language: str = "systemverilog",
) -> dict:
    """Preview the split and wiring for one unplanned crossing without editing the project.

    Custom modules must be registered and have a chip_cdc marker and annotated
    data ports. The destination clock and the optional reset pins are taken
    from those annotations.
    """
    return _make_plan(project, net_name=net_name, dst_endpoint=dst_endpoint, sync_kind=sync_kind,
                      custom_module=custom_module, instance_name=instance_name,
                      independent_bits=independent_bits, gray_coded=gray_coded, language=language).preview()


def _cache_dir(source):
    # The checker and project serialization both consume file-backed module
    # metadata. Keep a versioned source available across save and reopen.
    base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    return base / "rtl-studio" / "synchronizers" / sha256(source.encode()).hexdigest()[:16]


def _apply_split(project, plan):
    engine = project.connection_engine
    name = plan.instance_name
    instance = project.add_instance(plan.module_name, name, plan.parameters)
    din = make_inst_ref(name, plan.ports.data_in)
    dout = make_inst_ref(name, plan.ports.data_out)
    if any(project.get_endpoint(ref) is None or project.get_endpoint(ref).width != plan.width for ref in (din, dout)):
        raise ValueError(f"{instance.module_name} did not elaborate with data width {plan.width}")

    index = ConnectionIndex(project)
    index.driver_nets[plan.source] = project.nets[plan.net_id]
    engine.connect(plan.source, din, index=index)
    original = project.connections.pop(plan.original_connection, None)
    project.nets[plan.net_id].sinks.remove(plan.target)
    # Preserve the sink's existing mapping and polarity downstream of the
    # synchronizer. Other sinks and their connections stay on the original net.
    if original is not None and has_pin_slice_binding(original):
        src, dst = connection_slices(original)
        net = apply_bit_slice_connection(project, src_endpoint=dout, dst_endpoint=plan.target,
                                         src_slice=src.as_sv() if src else None, dst_slice=dst.as_sv() if dst else None,
                                         net_name=plan.output_net)
        outgoing = next(conn for conn in project.connections.values() if conn.net_id == net.net_id)
        outgoing.width_mapping = original.width_mapping
        outgoing.mapping_msb, outgoing.mapping_lsb = original.mapping_msb, original.mapping_lsb
        outgoing.mapping_custom, outgoing.invert = original.mapping_custom, original.invert
    else:
        outgoing = engine.connect(
            dout, plan.target,
            original.width_mapping if original else WidthMapping.FULL,
            original.mapping_msb if original else None,
            original.mapping_lsb if original else None,
            original.mapping_custom if original else "",
            invert=original.invert if original else False,
        )
        engine.rename_net(outgoing.net_id, plan.output_net)
    for pin, wire in (plan.clocks | plan.resets).items():
        engine.connect(wire.driver, make_inst_ref(name, pin), invert=wire.invert)
    for pin, value in plan.tie_offs.items():
        engine.set_tie_off(make_inst_ref(name, pin), value)
    project.floating_outputs.update(make_inst_ref(name, pin) for pin in plan.floating)

    report = analyze_domains(project)
    cdc = [crossing for crossing in report.cdc_crossings if crossing.classification == "unplanned"]
    rdc = [crossing for crossing in report.rdc_crossings if crossing.classification == "unplanned"]
    boundaries = {(plan.source, din), (dout, plan.target), (plan.source, plan.target)}
    if any((c.source_endpoint, c.target_endpoint) in boundaries for c in cdc) or any(
        (c.src_endpoint, c.dst_endpoint) in boundaries for c in rdc
    ):
        raise ValueError(f"{plan.module_name} leaves an unplanned crossing on the split path to {plan.target}")
    return len(cdc), len(rdc)


def insert_synchronizer(
    project, *, net_name: str, dst_endpoint: str | None = None, sync_kind: str = "2ff_sync",
    custom_module: str | None = None, instance_name: str | None = None,
    independent_bits: bool = False, gray_coded: bool = False, language: str = "systemverilog",
    rtl_output_dir: str | Path | None = None,
) -> SyncInsertResult:
    """Split one crossing and commit its wiring as a single undo step.

    Use reset_sync with active-low reset signals. The FIFO's single-edge
    insertion samples while space is available and drains automatically.
    Generated RTL stays in the source catalog for redo.
    """
    plan = _make_plan(project, net_name=net_name, dst_endpoint=dst_endpoint, sync_kind=sync_kind,
                      custom_module=custom_module, instance_name=instance_name,
                      independent_bits=independent_bits, gray_coded=gray_coded, language=language)
    existing = project.modules.get(plan.module_name)
    previous_files = project.settings.rtl_files
    path = Path(existing.source_file).resolve() if existing else None
    written = False
    fingerprints = {}
    try:
        if custom_module is None and (path is None or rtl_output_dir is not None):
            _, source, _ = generate_synchronizer_rtl(sync_kind, language=language)
            directory = Path(rtl_output_dir).resolve() if rtl_output_dir is not None else _cache_dir(source)
            extension = "v" if language == "verilog" else "sv"
            path = directory / f"{plan.module_name}.{extension}"
            written = _write_source(path, source)
        if existing is None:
            parsed = parse_files([path])
            module = parsed.modules.get(plan.module_name)
            if module is None or module.parse_status != ModuleParseStatus.OK:
                raise ValueError(f"Could not parse {plan.module_name}: {'; '.join(parsed.diagnostics)}")
            fingerprints = parsed.file_fingerprints
            project.modules[plan.module_name] = module
        else:
            module = existing
        # Explicit project file lists take precedence over the module catalog.
        files = project.ordered_rtl_files()
        if module.source_file not in files:
            project.settings.rtl_files = [*files, module.source_file]
        with project.transaction(f"Insert {plan.module_name} on {net_name}"):
            cdc, rdc = _apply_split(project, plan)
    except BaseException:
        project.settings.rtl_files = previous_files
        if existing is None:
            project.modules.pop(plan.module_name, None)
        if written and rtl_output_dir is not None:
            path.unlink(missing_ok=True)
        raise
    project.source_fingerprints.update(fingerprints)

    return SyncInsertResult(
        plan.instance_name, plan.module_name, plan.sync_kind, path, plan.net_name, plan.output_net,
        {pin: wire.net_name for pin, wire in plan.clocks.items()},
        {pin: wire.net_name for pin, wire in plan.resets.items()}, plan.width, cdc, rdc, list(plan.warnings),
    )

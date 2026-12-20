# fabric-timing

Generate a Liberty file and companion SDC for each process corner of a registered macro. OpenSTA measures setup, hold, clock-to-output and output transition. The SDC supplies minimum propagation delays by output edge. Load both files when checking hold.

**No bitstream is required.** For an unconfigured fabric, [sample registered routes](docs/programmable.md). To time a specific configuration, use a configured netlist or [set the static mux controls](docs/static_modes.md). The tool does not decode bitstreams.

## What you need

| Goal | Requirements |
|---|---|
| Run the bundled examples | Python 3.11 or newer, uv and standalone OpenSTA 3.1. The source checkout includes the [design inputs and libraries](examples/input_sources.md). |
| Run every test | Also put Verilator 5 or newer, `make` and `g++` on `PATH` for the configuration simulation. |
| Characterize your own fabric | Supply mapped gate-level Verilog, the top name, clock inputs and matching Liberty libraries in ns and pF for each corner. For a hierarchical top, include the [mapped tile netlists](docs/tiles.md). |
| Sample programmable paths | Identify the rising-edge register cell, its data, output and clock pins, and any control ties. The tool discovers endpoints and selects routes. |
| Characterize a [parent with hard macros](docs/hierarchical.md) | Supply the mapped parent and one child Liberty and optional trusted minimum-delay SDC per instance and corner. |
| Include wire delays | Supply matching top and/or tile SPEFs. Omitted levels use ideal wires with receiver loads. |

## How the model is generated

1. The tool assembles the mapped design and any supplied parasitics. It traces each register to its clock input and measures clock arrival and slew with OpenSTA.
2. The default structural flow measures active registered paths. In sampling mode, the tool measures direct register wires separately and isolates selected programmable paths. An independent search also checks unsampled mux choices for hold and early output timing.
3. For each corner, the tool sweeps clock slew, data slew and output load. It writes the Liberty and SDC, links the views in OpenSTA and verifies the minimum delay assignments.

For a [hierarchical release](docs/hierarchical.md), the tool applies each child's SDC after every link, includes the child's internal clock insertion and measures the parent at its external pins. It then repeats the sweeps on the newly exported parent and checks the results before publishing.

Sampled setup and maximum output delays cover the selected routes. Check [route coverage](docs/programmable.md#inspect-coverage-before-use) against the placed design. Combinational bypass paths are excluded from sampled timing.

## Run a small example

From the directory containing `pyproject.toml`, put `sta` on `PATH` or set `STA` to its absolute path. The CLI also accepts `--sta /path/to/sta`. Choose a new or empty output directory for each run.

~~~bash
uv sync --locked
"${STA:-sta}" -version
uv run fabric-timing examples/array/array_project.json -o out/array
cat out/array/reports/readback.txt
~~~

The array example should report one linked view and six verified minimum assignments. Look in `out/array/typ` for `fabric_interface.lib` and `fabric_interface.sdc`. The project describes three registered tiles and synthetic wiring. To start directly from mapped Verilog without a project file or SPEFs, run

~~~bash
uv run fabric-timing --netlist examples/array/fabric.v --top fabric --clock clk \
    --lib examples/libraries/sg13cmos5l_stdcell_typ_1p20V_25C.lib \
    --tile-dir examples/array --no-spef -o out/quick
~~~

For a flat design omit `--tile-dir`. Repeat `--clock` or `--lib` for additional clock inputs or libraries at the same PVT. The direct command generates one view called `nominal` unless named with `-c`. Use JSON for multiple corners, forwarded clocks or named modes. JSON paths resolve relative to the project file. The tool looks for `--sta`, `STA`, the optional project setting `sta`, then `sta` on `PATH`.

## Choose how to measure programmable paths

With a configured netlist or a known mux setting, start with the structural flow. It checks for active input-to-output paths that a registered model cannot represent. For an unconfigured fabric, use [registered route sampling](docs/programmable.md) to trace first registers and their clock domains from connectivity. This estimates the selected register paths. It reports possible combinational bypasses separately and excludes them from both timing files.

~~~python
from fabric_timing import Characterizer, Project

project = Project.load("examples/programmable/programmable_project.json")
Characterizer(project).generate("out/sampled")
~~~

The example needs only a mapped netlist and one of the shared libraries. The package discovers the endpoints, chooses paths and writes the supporting reports. You can optionally supply tile netlists and original SPEFs. Check the actual routes of each placed design before relying on sampled timing.

For configurable endpoint filters, see [choose late samples](docs/programmable.md#choose-late-samples). Only use [local coverage](docs/programmable.md#limit-placement-explicitly) when the user design can enforce the declared region. Check `reports/<corner>/coverage.json.gz` for excluded clock inputs and register choices. For the historical OWAS experiment, [compare the two selection policies](docs/owas.md#compare-endpoint-selection).

## Choose the available parasitics

Use the original, matching extractions. The generic flow leaves source files unchanged. It never applies an example's clock correction to a different design.

| Available files | How to run |
|---|---|
| Mapped Verilog and Liberty only | Omit SPEF entries. Use `--no-spef` to ignore even configured or discoverable extractions. |
| Top extraction only | Add `--spef FILE`. With tile discovery add `--no-tile-spef` or set `fabric.tile_rc` to `null` in JSON. |
| Tile extractions only | Supply `--tile-dir DIR` without `--spef`. Discovered tiles use available nominal extractions by default. |
| Both | Supply `--spef FILE --tile-dir DIR`. Add `--require-tile-spef` to reject missing tile extractions. |

Missing optional RC means **ideal wires**, retaining cell delays and receiver loads. Use those runs for estimates. The manifest records `views.<corner>.details.parasitics` with `ideal`, `partial` or `all_supplied` coverage and the source at each level. File coverage alone cannot establish that every net is annotated. Review `unannotated_drivers` on structural runs. An explicitly named missing file fails unless extraction is disabled. See [tile assembly](docs/tiles.md) for directory conventions, bus handling and RC overrides.

## More examples

~~~bash
uv run fabric-timing examples/rows/rows_project.json -o out/rows
uv run python -m examples.hierarchical.build_parent -o out/system
uv run fabric-timing examples/programmable/programmable_project.json -o out/programmable
uv run fabric-timing examples/local/local_project.json -o out/local
uv run fabric-timing examples/selectable/selectable_project.json --mode buffered_clock -o out/my-clock
uv run fabric-timing examples/owas/owas_project.json --adapter examples/owas -j 6 -o out/owas
~~~

Omitting `-c` selects every JSON corner. Each point starts a fresh OpenSTA process. The full OWAS example runs hundreds of these processes. A release appears after all selected views link and the SDC assignments pass readback.

Use `-j` to limit concurrent OpenSTA measurements. The minimum search runs serially by default. For large programmable fabrics, `-j 4 --search-jobs 2` allows four OpenSTA measurements and two search processes at the same time. See [parallel search and memory use](docs/programmable.md#parallel-search-and-memory-use) before increasing either limit.

| Example | Input | What to inspect |
|---|---|---|
| [array](examples/array/array_project.json) | Three identical registered tiles with synthetic parent and tile RC | Automatic bus assembly and capacitive loads |
| [rows](examples/rows/rows_project.json) | Two independent clock roots, a forwarded clock, an inverted input data path and a static reset | Per-clock arcs and internal clock latency tables in three PVT views |
| [hierarchical](examples/hierarchical/build_parent.py) | The rows macro inside a parent with clock buffers and a register on its forwarded clock | Child and parent Liberty/SDC pairs, clock contributions and full-grid readback for all three corners |
| [selectable](examples/selectable/selectable_project.json) | Independent clock and data muxes on one register | Setup, hold and clock insertion as the selected paths change |
| [programmable](examples/programmable/programmable_project.json) | Two register clocks and a possible combinational bypass | Automatic endpoint selection, separate clock arcs and excluded outputs |
| [local](examples/local/local_project.json) | Three register tiles sharing two clocks | [Limit placement](docs/programmable.md#limit-placement-explicitly), inspect dropped data relationships and keep both clock trees |
| [OWAS](examples/owas/owas_project.json) | Original nominal tile SPEFs, recovered gate connectivity and selected physical routes | Revision 3, 2,979 registers, 895 programmable routes, 166 tiles |

The installed wheel contains only [fabric_timing](src/fabric_timing/). The [OWAS adapter and inputs](docs/owas.md) are an example of a layout-specific provider. See [input sources and checksums](examples/input_sources.md) for provenance and the optional configuration test.

## Select a configuration

Choose one static configuration per release. The structural provider passes the resolved levels to OpenSTA with `set_case_analysis` for both data and clock measurements. Use `--mode` to select a named preset or `--case` to supply individual static input values.

~~~bash
uv run fabric-timing examples/rows/rows_project.json --case rst_n=1 -c typ -o out/rows-enabled
~~~

For a worked example with independent data and clock muxes, see [measured mode differences](docs/static_modes.md). The mode is fixed in the measured tables. Use the same configuration in the parent and keep each mode's Liberty and SDC together.

## Python API

~~~python
from pathlib import Path
from fabric_timing import Characterizer, Project

project = Project.load("examples/array/array_project.json")
runner = Characterizer(project, jobs=3)
release = runner.generate(Path("out/api-array"), corners=("typ",))
~~~

In code, `Fabric`, `Grid`, `Corner` and `Project` also accept constructor arguments. An in-memory measurement is available through `runner.measure(corner, work, reports)`. Supply separate, dedicated work and report directories. It returns a `Model` with named `Pin` objects and arcs grouped by source clock. For a routed FABulous directory, [Assembly.discover](docs/tiles.md) locates the tile files used by a given top netlist.

For programmatic discovery, pass `tile_dir=Path("examples/array")` to `Fabric` alongside the top name, netlist and clocks. Set `tile_rc=None` to skip automatic tile extraction or `require_tile_spef=True` to require a matching file for each discovered type. `Project.load(path, use_spef=False)` disables top and tile parasitics across every corner.

## Input contract

Use one of the JSON examples as a starting point. Supply physical quantities in **ns and pF**. These are also the required Liberty units. The first PDK library supplies operating voltage, temperature, process and thresholds. Supply matching libraries for all leaf cells. Do not mix PVT views within a corner.

| Key | Meaning |
|---|---|
| `fabric.top`, `fabric.netlist` | Module name and path to structural gate-level Verilog |
| `fabric.tiles` | Optional map from module type to `{"netlist": "...", "spef": "..."}`. Instances and widths come from the parent. Omit for a directly linkable netlist. |
| `fabric.tile_dir` | Discover the used tile types from this directory instead of supplying `fabric.tiles`. Optional `tile_rc` defaults to `"nom"`. |
| `use_spef` | Defaults to true. False ignores all SPEF paths, including corner overrides. |
| `fabric.spef` | Optional parent or flat extraction. Without RC the corresponding wires are ideal. |
| `fabric.clocks` | Clock input names. Actual paths determine which clock relates to each data pin. |
| `fabric.forwarded` | Map of positive-unate forwarded outputs to input clock names |
| `fabric.resets` | Map asynchronous inputs to their release edge, `rise` or `fall`, for recovery and removal checks |
| [`fabric.mixed_resets`](docs/hierarchical.md#pin-roles) | Map a control with both asynchronous and synchronous uses to its reset release edge. Retain the measured setup, hold, recovery and removal checks per clock. |
| `fabric.feedthroughs` | Enable active combinational data paths across ports in a structural design. Defaults to false. |
| `fabric.static` | Explicit untimed pins. List bus bits separately. Loads are retained. |
| `fabric.case_analysis` | Fixed levels on declared static inputs. Supply integers 0 or 1. |
| `modes.<name>` | Named map of additional static levels. Select one name through `--mode` or `Project.load(path, mode=...)`. |
| `fabric.area`, `fabric.power` | Optional area in µm² and a two-element list of supply and ground names |
| `corners.<name>.libraries` | Ordered Liberty paths at this PVT. Optional `aliases` map names in the STA flow. |
| [`corners.<name>.macros`](docs/hierarchical.md) | Child instance paths mapped to `liberty`, optional `sdc`, `cell` and `view`. Generation executes the supplied Tcl scripts. Use trusted inputs only. |
| `corners.<name>.spef`, `tile_spefs` | Override parent RC or a map of per-type SPEF paths for a particular view |
| `corners.<name>.margin_ns` | Explicit data allowance. Defaults to zero. Added to setup, hold and late delay, subtracted from early delay. |
| `grid.clock`, `grid.data`, `grid.loads` | Independent increasing axes starting at zero, with at least two points each |
| [`sampling`](docs/programmable.md) | Optional first-register route sampling. Specify the register type, pin roles, control ties and target path count. `sampling.endpoints` chooses late samples. `sampling.coverage` defaults to all reachable registers. |
| `period_ns`, `max_transition_ns` | Reference period for timing queries and the electrical target for every pin |
| `pulse` | Defaults to true. Characterizes high and low checks per input clock. Requires local pulse constraints. |
| `clock_tree` | Defaults to true for projects with child macros and false otherwise. Use `--clock-tree` to enable per-input insertion tables and a post-CTS report. |

For a different physical methodology, implement `Provider.measure(context) -> Model`. The provider owns input preparation and sampling. The core validates the model, computes output load limits, writes both views and checks the linked SDC. Pass the object to `Characterizer(project, provider)`. For CLI use, explicitly select a trusted Python package directory with `--adapter`. Its `__init__.py` must export a no-argument `Provider`. `fabric.source` holds application-specific named file or directory paths. Loading JSON alone never imports an adapter.

Use absolute imports from the package root in an adapter. For example, the OWAS provider delegates measurements to `fabric_timing.RouteMeasurement`. Put an `__init__.py` in each package directory. The CLI discovers the outermost package and makes its parent importable while loading the provider, so you can run it from another working directory. External providers that support tile overrides declare `supports_tile_spefs = True`. Providers that can omit extraction declare the optional source keys as a `parasitic_inputs` tuple. Unsupported requests fail before measurements start.

## Interpretation and limits

- The standard flow handles rising-edge registered data and non-inverting forwarded clock outputs. It supports a flat netlist or [one structural level of routed tiles](docs/tiles.md), including repeated tile types and packed buses. Synthesize RTL before use. Constrain mux modes and static controls, or use a configured netlist. This flow does not infer a bitstream from the fabric.
- In the default structural flow, active input arcs come from separate rising and falling start transitions to a capture domain. Output arcs use launch domain and output polarity. Declare [reset releases and active data feedthroughs](docs/hierarchical.md#pin-roles) explicitly. Unresolved data pins, undeclared bypasses, falling-edge FFs and missing polarities fail generation. Inouts, transparent latch paths, generated clock relationships and unconfigured cyclic logic require a dedicated model.
- Boundaries assume independent data inputs and output loads. Each OpenSTA point pairs a data slew with an output load. Use a dedicated output buffer when forwarding a clock or exposing a feedthrough that also drives a capture path. The flow rejects shared final drivers found on internal clock paths and measured input capture paths. Check other load interactions on the expanded design.
- Setup and hold tables are indexed by data slew then clock slew. Output tables are indexed by clock slew then load. Each SDC minimum is the earliest sampled value across both axes for that arc and polarity. A single scalar can be pessimistic at larger loads. Keep post-CTS clocks propagated. No global derates or clock uncertainty are added.
- Per-output capacitance is the first interpolated crossing of the requested slew target over all rows, arcs and edges, capped by the largest characterized load. A zero-load violation is an error. Recharacterize near an important crossing for finer resolution. A 1.2 ns table can interpolate 0.886 ns while the 0.8 ns design limit still flags it.
- Inspect unannotated drivers in the manifest and confirm that all retained paths have the intended RC. Review [clock measurements and OpenSTA reporting caveats](docs/pulse.md), especially for clock pins that also have forwarding arcs. Minimum pulse widths are digital timing checks. Analog duty-cycle quality and electromigration require separate analysis.

## Load generated views

~~~tcl
define_corners slow typ fast
foreach c {slow typ fast} {
    read_liberty -corner $c [file join $root $c row_array_interface.lib]
}
# Load the matching cell libraries, parent netlist and constraints, and link.
set FABRIC_INSTANCE u_array
source [file join $root apply_corners.tcl]
set_propagated_clock [all_clocks]
~~~

Use the corners actually present in your run. For custom names, set `FABRIC_CORNER_MAP` to a Tcl dictionary such as `{wc slow bc fast}`. With one unnamed default scene, source its specific SDC directly. Apply the per-instance assignments again after relinking. Keep the SDC in the same time units as the emitted Liberty. Each release's `manifest.json` records the view metadata and hashes. The raw per-pin tables are in `reports/<corner>/model.json.gz`.

For a [clock ladder](docs/pulse.md#clock-ladders-and-polarity), supply the actual physical clock ports. The flow traces their wired paths in either direction. Enable `--clock-tree` to describe internal insertion to parent CTS. The data arcs already include this delay. With one propagated analysis corner, source `<corner>/report_clock_arrivals.tcl` to check [arrival spread at the internal sinks](docs/pulse.md#check-the-parent-after-cts).

## Tests

See the [development guide](docs/development.md) for the module map, style rules, test inputs and how to refresh the virtual environment after moving the checkout.

~~~bash
uv run pytest -q -rs
uv run mypy
uv run ruff check .
uv run ruff format --check .
uv build --wheel
~~~

Strict mypy covers the core, examples and tests. Ruff checks annotations, NumPy-style docstrings and absolute imports. The wheel includes a `py.typed` marker so type checkers can also use the annotations in client projects.

The suite covers invalid inputs, structural and extracted arrays, a real routed FABulous tile, a generated 18-clock fixture, pulse and insertion readback, static modes and configuration writes. Check the pytest summary for skips. Missing tools can leave integration tests unrun even when pytest exits successfully. For Python-only checks, use `uv run pytest -q tests/unit`.

The [OWAS example](docs/owas.md) reuses the historical 895 routes to reproduce R3. Its [full release verification](docs/readback.md) checks all data pins and forwarded clocks separately from the test suite.

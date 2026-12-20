# Sampling registered paths in a programmable fabric

Use this flow when a mapped design can connect a data pin to different
registers depending on the configuration. It finds reachable registers,
traces their input clocks and measures a sample of data paths in OpenSTA.
A separate search estimates hold requirements and early output delays
over the modeled graph. You can start without a bitstream, precomputed
tile graphs, route lists or endpoint files.

**Scope matters.** A bypass from a data input to a data output has no
register on the path. Sampling excludes those paths. The generated
Liberty and SDC carry a scope warning. The default structural flow
rejects an active bypass. When the mux settings are known, start with
[a static mode](static_modes.md) or a configured netlist. An active
combinational interface needs separate timing arcs.

## Try two clocks

The [project](../examples/programmable/programmable_project.json) points
to [one mapped module](../examples/programmable/sampled.v) and the shared
typical library. No SPEF is needed. From the repository root, run

~~~bash
uv run fabric-timing examples/programmable/programmable_project.json -o out/programmable
~~~

Both `north` and `south` can capture `d` and launch `q`. Their clock
trees have different numbers of buffers. The tool writes two related
clocks on each data pin, a rise and fall insertion table for each clock
and four minimum delay assignments. The selector `bypass` also permits
`d` to reach `q` directly. The manifest lists `q` under
`views.typ.details.excluded_feedthrough_outputs`.

## Use the API for a different fabric

Load a [structural project](tiles.md) and add a `Sampling` policy.
The following example uses the included array. Replace its project
path and cell settings when adapting it to another design.

~~~python
from dataclasses import replace
from fabric_timing import Characterizer, Project, RegisterCell, Sampling

base = Project.load("examples/array/array_project.json")
register = RegisterCell("sg13cmos5l_dfrbpq_1", data="D", output="Q", clock="CLK")
policy = Sampling(register, paths_per_pin=2, ties={"RESET_B": 1})
project = replace(base, sampling=policy, clock_tree=True)
Characterizer(project, jobs=3).generate("out/sampled-array")
~~~

For a direct CLI run with the default D, Q and CLK pin names, add
`--sample-register CELL --register-tie RESET_B=1 --paths-per-pin 2` to
the [mapped netlist command](../README.md). Omit the tie for a register
without a reset. Use JSON or Python for other pin names.

1. Supply mapped structural Verilog, flat or with one level of tiles,
   and matching ns/pF Liberty views. The [tile guide](tiles.md) explains
   discovery and optional top and tile SPEFs. Missing extraction levels
   use ideal wiring with receiver loads. An invalid supplied file fails.
2. Declare the actual clock input names in `fabric.clocks`. For 18 row
   clocks, set `clocks=tuple(f"Tile_X0Y{y}_UserCLK" for y in range(18))`
   on the fabric and enable `clock_tree=True` on the project. Each
   register must trace to one non-inverting root. A data pin can have
   several related clocks. No row or tile name is inferred from geometry.
3. Identify the common rising-edge register cell and its scalar pins.
   Tie additional register controls to their functional levels on the
   sampled copies. List untimed macro pins in `fabric.static`. Static
   labels alone do not select a mux path. Sampling rejects case analysis.
   Use `register.ignored_cells` only for types known to be outside the
   functional search, such as inactive configuration storage.
4. Choose a clock slew, data slew and load grid that spans the parent
   design. Margins default to zero. Set a per-corner allowance only if
   justified by validation of that design.

## Choose late samples

The generic sampler follows the shortest gate sequence to each chosen
register. It keeps one predecessor per net. Increasing `paths_per_pin`
can add different registers but does not enumerate alternative paths to
the same register or establish an upper bound.

Set these optional keys under `sampling.endpoints`. They affect ports
with multiple reachable registers. A single physical endpoint retains
its original treatment even on a different tile type.

| Setting | Meaning |
|---|---|
| `eligible_tile_types` | List of register tile module names to sample. Empty accepts all. The eligible set must still represent every clock permitted by the coverage policy. |
| `prefer_distinct_tiles` | Among endpoints tied at the same gate depth, prefer a tile instance not yet selected for that pin. The default is false. |
| `exclude_capture_nets` | Avoid named internal nets when selecting input-to-register paths. This leaves launch samples and the independent minimum search unchanged. |

For example, `["logic:*_EN", "logic:*_SR"]` matches local control nets
inside instances of module `logic`. An unqualified pattern also matches
flat net names. Only `*` and `?` are wildcards. Brackets in `enable[2]`
select the literal bus bit. Check the names in your mapped view.
Anonymous recovered nets need an explicit correspondence to the original
roles. An unmatched pattern, unknown type, missing owner or excluded
clock with no remaining sample fails the run. The tool never silently
substitutes an unrequested register type.

Tile identity comes from the assembly's instance and alias maps. No
flattened-name prefix is required. Flat designs without tile metadata
can still use ordinary sampling and unqualified net patterns. For an
external graph, pass `TileMetadata` to `RouteSelector(settings, metadata)`
and call `select(graph, found)` with the result of `graph.discover`.
The selector returns the allowed candidate sets, sampled routes, fixed
pins and an audit report. For custom measurement providers, carry those
candidates into `RouteCircuit` and set `local=True` for local scopes.

## Limit placement explicitly

The default `sampling.coverage.mode` is `all_reachable`. Each reachable
physical clock gets a sample even when all row clocks share a parent.
This preserves the parent arrival at the actual macro clock pin. The
full search still includes registers excluded by sampling preferences.

Use `local` only when user designs restrict their first capture register
and last launch register to a declared area. The [local project](../examples/local/local_project.json)
has two north tiles, one south tile and a boundary at row zero. Run

~~~bash
uv run fabric-timing examples/local/local_project.json -o out/local
gzip -dc out/local/reports/typ/coverage.json.gz | python -m json.tool
~~~

Both data pins can physically reach both clocks. Local coverage retains
only `north` for their data arcs. OpenSTA verifies two output minimum
assignments. Both clock insertion tables remain available to parent CTS.
Remove `sampling.coverage` to restore the four assignments. Use a new
output directory for every run. Equivalent Python settings are

~~~python
from fabric_timing import Coverage, EndpointPolicy, RegisterCell, Sampling

sampling = Sampling(
    register=RegisterCell("sg13cmos5l_dfrbpq_1"),
    ties={"RESET_B": 1},
    endpoints=EndpointPolicy(eligible_tile_types=("row",), prefer_distinct_tiles=True),
    coverage=Coverage(
        mode="local",
        max_row_distance=1,
        max_column_distance=1,
        tile_coordinates={"left": (0, 0), "right": (1, 0), "far": (1, 4)},
        pin_coordinates={"d": (0, 0), "q": (1, 0)},
    ),
)
~~~

Coordinates are `[column, row]` in tile units. At least one distance
limit is required. Both limits are inclusive and an omitted axis is
unrestricted. With `max_row_distance` set to zero, only the anchor row
is allowed. One way to read coordinates for many instances is
`"coordinate_pattern": "X(?P<x>[0-9]+)Y(?P<y>[0-9]+)"`. Explicit
`tile_coordinates` entries override the expression. A port with one
tile contact inherits its position. Use `pin_coordinates` for ambiguous
or missing contacts and for the actual contact of a multi-row tile.
Use physical register locations appropriate to the tile granularity.
A single coordinate per tile cannot distinguish two register locations
within a supertile.

The optional `allowed_tile_types` under `coverage` restricts **legal
placement** in addition to distance. It can remove early paths and entire
pin/clock pairs. This differs from `eligible_tile_types` which only
selects representative samples. A region with no legal register for a
programmable pin is rejected. Local mode keeps original singleton pins,
clock trees, physical loads and interconnect. The early search starts with
the permitted register set for each pin and clock. Pins with identical
sets share that work. A large number of distinct regions can increase
runtime.

A region constrains endpoints only. Wires can leave the region or take a
longer detour. The generator does not place user logic, constrain a router
or verify the actual design. Use the structural flow without `sampling`
for a configured netlist or a known [static mode](static_modes.md).
Check routed paths against the assumed placements and timing separately.

## Missing SPEF records on internal outputs

An extractor can omit an unloaded cell output, for example the unused
output of an inverter that loads a clock. The sampled flow accepts a
missing record when the entire flattened net has exactly one cell output,
no receivers and no macro port. The inverter's input capacitance still
loads the clock. A supplied SPEF record is used whenever present.

For each corner, `views.<corner>.details.selected_ideal_nets` in
`manifest.json` lists all selected nets modeled with ideal wires.
`driver_only_ideal_nets` is the subset that meets the unloaded-output
rule. Do not add these counts together. A wired net in a supplied view
still requires extraction. Intentionally omitted views keep their
[ideal-wire behavior](tiles.md#connectivity-and-rc).

## Inspect coverage before use

The tool follows combinational connectivity up to the first register
on each side. It samples distinct nearby endpoints in order of gate
count. The default target is two per pin, with at least one route for
every clock in the declared scope even if that exceeds the target. A pin wired directly
to one register is measured with its actual interconnect on the boundary.
It needs no estimate for unseen mux choices. Multiple paths to the same
register can have different delays, so a unique endpoint alone does not
qualify a path for this treatment.

OpenSTA first propagates each clock through the retained clock network.
Each isolated data path then uses the arrival and slew measured at its
own register. The path copy retains the wire parasitics and other receiver
loads on its nets. Output loads must be independent. If a sampled path
passes through another macro output, the tool rejects it because the
other output's external load would also affect the delay.

For the isolated routes, each grid point starts a fresh OpenSTA process.
The tool loads the netlist and SPEF once and sets both the early and late
clock latency and slew before requesting any paths. Copies of the same
physical register share a clock definition. Two different registers keep
separate definitions even when they share a row or a clock input.

| Path | Min check | Max check |
|---|---|---|
| Input to register | Hold with the late capture clock | Setup with the early capture clock |
| Register to output | Early arrival with the early launch clock | Late arrival with the late launch clock |

The tool checks the reported clock arrival and slew on every path. It
also checks that both modes report both external edges for each route.
The data and load settings stay fixed throughout the process. Each worker
buffers the report for both modes. For large route sets, reduce `-j` to
limit the number of reports held in memory at once.

### Parallel search and memory use

The minimum search runs in the calling process by default. To run it in
parallel, set `--search-jobs N` or pass `search_jobs=N` to `Characterizer`
with N greater than one.
This limit is independent of the OpenSTA sweep limit (`-j` or `jobs`).
For example, `jobs=4, search_jobs=2` can run four measurements alongside
two search processes. Each extra worker needs memory for its own traversal.

Workers inherit the graph before the first OpenSTA sweep thread starts.
Each worker restores its own termination signal handling. All workers
must finish initialization before the first query can run. If a worker
waits 30 seconds for its peers, startup fails. On macOS, on systems without
`fork`, in daemon processes and when other threads are running, the search
stays serial and reports why.

The sweep checks that register clock times agree across loads and keeps one
map per clock slew. Parallel search queues at most two queries per worker
and merges the results in serial order. After computing the bounds, the
tool releases the search graph before writing reports and reducing tables.

### Read the timing results

For each clock and data edge, setup and late output timing use the
largest measured requirement or delay across the samples. For hold and
early output timing, the tool compares the sampled result with the
independent graph search. It keeps the larger hold requirement or the
earlier output arrival. The SDC uses a single minimum per output edge
and related clock across the sweep.

For each corner inspect the following files under `reports/<corner>/`.

| Report | What to check |
|---|---|
| `coverage.json.gz` | Placement assumptions, resolved exclusions, retained and dropped clocks, allowed registers and sampled endpoints for every data port |
| `selection.json.gz` | First reachable registers, their clock roots and fixed pin connections |
| `route_paths.json.gz` | Sampled pins, registers and ordered gate connections, excluding fixed wires |
| `register_latencies.csv.gz` | Measured clock arrival and slew at each register |
| `minimum_paths.csv.gz` | Registers limiting hold or earliest output arrival |
| `model.json.gz` | Per-clock tables and details of exclusions and ideal wires |

In a local run `selection.json.gz` retains the complete physical candidates.
In `coverage.json.gz`, `allowed_indices` for restricted pins uses the same
zero-based index into sorted register names. `register_clocks` in the
selection file supplies the names. `register_tiles` and
`resolved_tile_coordinates` trace a chosen register back to its tile
and position when those maps were requested. The manifest includes per-corner counts
under `details.endpoint_coverage`. Both count fields for pin/clock pairs
refer only to multi-register ports. Inspect `minimum_paths.csv.gz` for
the limiting early registers even when selected late paths look plausible.

The late tables apply to sampled paths. The minimum search includes
unsampled mux choices and retains the stricter result. Structural
reachability alone cannot prove a path is enabled by a legal bitstream.
After place and route, compare the actual register, clock and ordered
connections with the samples. Time uncovered or bypass paths on the
configured design. The [OWAS replay](owas.md) keeps a historical route
set for a separate reproducibility check.

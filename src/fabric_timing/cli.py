"""Run characterization from JSON and an optional trusted Python adapter.

Configuration paths are relative to the project file. The adapter is a
separate CLI argument so loading a configuration never imports Python code.
"""

import argparse
import importlib
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from fabric_timing.characterizer import Characterizer
from fabric_timing.configuration.case_analysis import CaseAnalysis
from fabric_timing.configuration.inputs import resolve_sta
from fabric_timing.configuration.macro_view import Macro
from fabric_timing.configuration.register_cell import RegisterCell
from fabric_timing.configuration.route_settings import Sampling
from fabric_timing.configuration.settings import Corner, Fabric, Project
from fabric_timing.measurement.context import Provider


def _provider(folder: Path) -> Provider:
    """Load a trusted adapter using its absolute Python package name.

    Parameters
    ----------
    folder : Path
        Directory exporting a zero-argument Provider factory.

    Returns
    -------
    Provider
        Measurement provider created by the selected package.

    Raises
    ------
    ImportError
        If another package with the same name shadows the requested path.
    TypeError
        If the package does not provide the measurement interface.
    """
    init = (folder / "__init__.py").resolve(strict=True)
    # Walk regular packages so sibling imports work from any working directory.
    root = init.parent.parent
    while (root / "__init__.py").is_file() and root != root.parent:
        root = root.parent
    package = ".".join(init.parent.relative_to(root).parts)
    sys.path.insert(0, str(root))
    try:
        module = importlib.import_module(package)
        if not module.__file__ or Path(module.__file__).resolve() != init:
            raise ImportError(f"Package {package!r} shadows the adapter at {init}")
        factory = getattr(module, "Provider", None)
        if not callable(factory):
            raise TypeError(f"Expected a Provider factory in {init}")
        provider = factory()
        if not isinstance(provider, Provider):
            raise TypeError(f"Expected a provider with a measure method in {init}")
        return provider
    finally:
        sys.path.remove(str(root))


def _pin_roles(entries: list[list[str]] | None) -> dict[str, str]:
    """Keep repeated pin options distinct and reject duplicate declarations.

    Parameters
    ----------
    entries : list of list of str or None
        Pin paired with its deasserting edge or source clock.

    Returns
    -------
    dict
        Declared pin roles for the structural fabric.
    """
    roles: dict[str, str] = {}
    for pin, value in entries or ():
        if pin in roles:
            raise ValueError(f"Duplicate pin declaration for {pin}")
        roles[pin] = value
    return roles


def _direct_project(args: argparse.Namespace) -> Project:
    """Build a single-corner project directly from structural design files.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed command with a mapped top netlist and technology libraries.

    Returns
    -------
    Project
        Validated settings shared by the structural provider and writers.

    Raises
    ------
    ValueError
        If mandatory inputs are absent or options select conflicting flows.
    """
    if not args.top or not args.clock or not args.lib:
        raise ValueError("--netlist requires --top, at least one --clock and at least one --lib")
    if args.adapter or args.mode:
        raise ValueError("--adapter and --mode require a JSON project")
    if args.corners and len(args.corners) != 1:
        raise ValueError("Use a JSON project to supply distinct libraries for multiple corners")
    if args.no_spef and (args.spef or args.require_tile_spef or args.tile_rc):
        raise ValueError("--no-spef conflicts with explicit extraction options")
    if args.no_tile_spef and (args.tile_rc or args.require_tile_spef):
        raise ValueError("--no-tile-spef conflicts with explicit tile extraction options")
    if (args.tile_rc or args.require_tile_spef or args.no_tile_spef) and not args.tile_dir:
        raise ValueError("Tile discovery options require --tile-dir")
    if (args.register_tie or args.paths_per_pin is not None) and not args.sample_register:
        raise ValueError("Route sampling options require --sample-register")
    sampling = None
    if args.sample_register:
        sampling = Sampling(
            RegisterCell(args.sample_register),
            2 if args.paths_per_pin is None else args.paths_per_pin,
            CaseAnalysis.parse(args.register_tie),
        )
    cases = CaseAnalysis.parse(args.case)
    # The direct form has no static-pin declaration in JSON. Naming a case
    # explicitly also identifies it as a static input.
    fabric = Fabric(
        args.top,
        tuple(args.clock),
        netlist=args.netlist,
        spef=args.spef,
        tile_dir=args.tile_dir,
        tile_rc=None if args.no_spef or args.no_tile_spef else (args.tile_rc or "nom"),
        require_tile_spef=args.require_tile_spef,
        static=tuple(dict.fromkeys([*(args.static or []), *cases])),
        case_analysis=cases,
        resets=_pin_roles(args.reset),
        mixed_resets=_pin_roles(args.mixed_reset),
        forwarded=_pin_roles(args.forwarded),
        feedthroughs=args.feedthroughs,
    )
    name = args.corners[0] if args.corners else "nominal"
    macros = {}
    for instance, library, script in args.macro or ():
        if instance in macros:
            raise ValueError(f"Duplicate child instance {instance}")
        macros[instance] = Macro(Path(library), None if script == "-" else Path(script))
    corner = Corner(name, tuple(args.lib), macros=macros)
    return Project(
        fabric,
        (corner,),
        resolve_sta(args.sta),
        clock_tree=True if args.clock_tree else None,
        pulse=not args.no_pulse,
        use_spef=not args.no_spef,
        sampling=sampling,
    )


def _project(args: argparse.Namespace) -> Project:
    """Select the direct or JSON entry point without silently ignoring options.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed CLI options.

    Returns
    -------
    Project
        Resolved project with the requested static and RC settings.
    """
    if args.netlist:
        return _direct_project(args)
    if any(
        (
            args.top,
            args.clock,
            args.lib,
            args.macro,
            args.reset,
            args.mixed_reset,
            args.forwarded,
            args.feedthroughs,
            args.spef,
            args.tile_dir,
            args.tile_rc,
            args.require_tile_spef,
            args.no_tile_spef,
            args.static,
            args.no_pulse,
            args.sample_register,
            args.paths_per_pin is not None,
            args.register_tie,
        )
    ):
        raise ValueError("Direct design options require --netlist. Set them in JSON for a project")
    if args.mode and len(args.mode) > 1:
        raise ValueError("Choose one --mode per release")
    project = Project.load(
        args.project,
        sta=args.sta,
        mode=args.mode[0] if args.mode else None,
        cases=CaseAnalysis.parse(args.case),
        use_spef=False if args.no_spef else None,
    )
    return replace(project, clock_tree=True) if args.clock_tree else project


def main(argv: Sequence[str] | None = None) -> int:
    """Generate timing files and print the published release directory.

    Parameters
    ----------
    argv : sequence of str or None, optional
        CLI arguments without the executable name. Defaults to sys.argv[1:].

    Returns
    -------
    int
        Zero on success. Argument and generation errors exit through argparse.
    """
    parser = argparse.ArgumentParser(
        description="Generate measured Liberty and minimum-delay SDC views."
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "project", nargs="?", type=Path, help="JSON configuration with file-relative paths"
    )
    source.add_argument("--netlist", type=Path, help="Mapped Verilog for a single corner")
    parser.add_argument(
        "--no-spef", action="store_true", help="Ignore SPEFs and measure with ideal wires"
    )
    parser.add_argument(
        "--clock-tree", action="store_true", help="Emit per-input clock insertion tables"
    )
    direct = parser.add_argument_group("single-corner options for --netlist")
    direct.add_argument("--top", help="Top module and generated macro name")
    direct.add_argument("--clock", action="append", help="Input clock pin, repeat for more")
    direct.add_argument(
        "--lib", type=Path, action="append", help="Cell Liberty at this PVT, repeat for more"
    )
    direct.add_argument("--spef", type=Path, help="Flat or parent SPEF")
    direct.add_argument(
        "--macro",
        nargs=3,
        metavar=("INSTANCE", "LIBERTY", "SDC"),
        action="append",
        help="Hard child and trusted companion Tcl, repeat for more. Use - for Liberty only.",
    )
    direct.add_argument("--tile-dir", type=Path, help="Directory of mapped tile views")
    direct.add_argument("--tile-rc", help="Extraction name for discovered tiles (default nom)")
    direct.add_argument(
        "--require-tile-spef", action="store_true", help="Require RC for every discovered type"
    )
    direct.add_argument(
        "--no-tile-spef", action="store_true", help="Discover tile netlists only, keeping parent RC"
    )
    direct.add_argument(
        "--sample-register",
        metavar="CELL",
        help="Opt into sampled registered paths only. Active combinational bypasses are excluded.",
    )
    direct.add_argument("--paths-per-pin", type=int, help="Nearby endpoint count, default 2")
    direct.add_argument(
        "--register-tie",
        action="append",
        default=[],
        metavar="PIN=VALUE",
        help="Tie a control on isolated register copies",
    )
    direct.add_argument("--static", action="append", help="Untimed pin, repeat for more")
    direct.add_argument(
        "--reset",
        nargs=2,
        metavar=("PIN", "EDGE"),
        action="append",
        help="Asynchronous reset and release edge (rise or fall), repeat for more",
    )
    direct.add_argument(
        "--mixed-reset",
        nargs=2,
        metavar=("PIN", "EDGE"),
        action="append",
        help="Reset with additional synchronous checks and release edge (rise or fall)",
    )
    direct.add_argument(
        "--forwarded",
        nargs=2,
        metavar=("OUTPUT", "CLOCK"),
        action="append",
        help="Non-inverting forwarded clock output and source pin, repeat for more",
    )
    direct.add_argument(
        "--feedthroughs", action="store_true", help="Measure combinational data paths across ports"
    )
    direct.add_argument("--no-pulse", action="store_true", help="Skip minimum pulse measurements")
    parser.add_argument("-o", "--output", type=Path, required=True, help="New or empty destination")
    parser.add_argument(
        "-c", "--corner", action="append", dest="corners", help="Select a view, repeat for more"
    )
    parser.add_argument("-j", "--jobs", type=int, default=4, help="Parallel sweep workers")
    parser.add_argument(
        "--search-jobs",
        type=int,
        default=1,
        help="Forked minimum-search processes, 1 searches serially",
    )
    parser.add_argument(
        "--mode", action="append", help="Select one named static configuration from the project"
    )
    parser.add_argument(
        "--case",
        action="append",
        default=[],
        metavar="PIN=VALUE",
        help="Hold a declared static input at 0 or 1, repeat for more inputs",
    )
    parser.add_argument("--sta", type=Path, help="Override the OpenSTA executable")
    parser.add_argument(
        "--adapter", type=Path, help="Run a trusted Python provider package in this directory"
    )
    args = parser.parse_args(argv)
    try:
        project = _project(args)
        provider = _provider(args.adapter) if args.adapter else None
        api = Characterizer(project, provider, jobs=args.jobs, search_jobs=args.search_jobs)
        result = api.generate(args.output, corners=tuple(args.corners) if args.corners else None)
    except (ImportError, ValueError, KeyError, TypeError, RuntimeError, OSError) as exc:
        parser.error(str(exc))
    print(result)
    return 0

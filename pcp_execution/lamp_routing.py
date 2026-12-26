"""Legacy fixture bindings. New boards call pcp_execution.routing with a BoardProfile."""
from dataclasses import replace
from functools import partial
from .lamp_layout import EXAMPLE
from .routing import mark, obstacles as _obstacles, parallel_exclusions as _exclusions, pathfind, route as _route, segments, terminals

obstacles = partial(_obstacles, profile=EXAMPLE)
parallel_exclusions = partial(_exclusions, profile=EXAMPLE)


def route(pads, holes, strategy, **kwargs):
    nets = {p["net"] for p in pads.values()}
    subset = replace(EXAMPLE, plane=EXAMPLE.plane if EXAMPLE.plane in nets else None,
                     net_widths_mm={k:v for k,v in EXAMPLE.net_widths_mm.items() if k in nets},
                     priority={k:v for k,v in EXAMPLE.priority.items() if set(v) <= pads.keys()},
                     avoid_parallel=[pair for pair in EXAMPLE.avoid_parallel if set(pair) <= nets],
                     optimization={}, paths={}, loops=[], separate=[])
    return _route(pads, holes, strategy, subset, **kwargs)

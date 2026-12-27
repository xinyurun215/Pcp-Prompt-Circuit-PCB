"""Validated board-specific decisions shared by placement, routing, and local search."""
from dataclasses import asdict, dataclass, field
from math import dist, isfinite

from pcp_requirements.order import fingerprint
from .pin_review import require


def check_mounting_holes(size, holes):
    w, h = size
    for i, (x, y, d) in enumerate(holes):
        require(all(type(v) in (int,float) and isfinite(v) for v in (x,y,d))
                and 0 < d/2 < min(x, w-x, y, h-y), "invalid mounting hole or outside outline")
        require(all(dist((x,y),(a,b)) > (d+other)/2 for a,b,other in holes[:i]),
                "overlapping mounting holes")


@dataclass(frozen=True)
class BoardProfile:
    size_mm: list
    plane: str | None
    fixed: dict = field(default_factory=dict)
    overhang: dict = field(default_factory=dict)
    measure: dict = field(default_factory=dict)
    loops: list = field(default_factory=list)
    separate: list = field(default_factory=list)
    weights: dict = field(default_factory=lambda: dict(estimated_mm=1, congestion=10, blocked_pads=8))
    zones: dict = field(default_factory=dict)
    widths_mm: list = field(default_factory=lambda: [.2,.25,.3])
    net_widths_mm: dict = field(default_factory=dict)
    priority: dict = field(default_factory=dict)
    avoid_parallel: list = field(default_factory=list)
    parallel_metric: str = "unguarded_parallel"
    paths: dict = field(default_factory=dict)
    gap_mm: float = .1524
    hole_gap_mm: float = .3
    sensitive_gap_mm: float = .85
    via_mm: list = field(default_factory=lambda: [.3,.6])
    edge_mm: float = .5
    pour_inset_mm: float = .45
    optimization: dict = field(default_factory=dict)
    copper_layers: int = 2
    usb_channels: list = field(default_factory=list)
    anchors: list = field(default_factory=list)
    keepouts: list = field(default_factory=list)
    mounting_holes_mm: list = field(default_factory=list)
    thickness_mm: float | None = None
    outer_copper_oz: float | None = None

    def __post_init__(self):
        w,h = self.size_mm
        drill,diameter = self.via_mm
        require(all(type(x) in (int,float) and isfinite(x) and x > 0 for x in
                    [w,h,drill,diameter,self.gap_mm,self.hole_gap_mm,self.sensitive_gap_mm,
                     self.edge_mm,self.pour_inset_mm]) and drill < diameter
                and min(w,h) > 2*max(self.edge_mm+diameter/2,self.pour_inset_mm), "invalid board geometry")
        require(self.plane is None or isinstance(self.plane,str) and self.plane.strip(), "invalid plane")
        require(type(self.copper_layers) is int and self.copper_layers in range(2,33,2)
                and (self.copper_layers == 2 or self.plane), "invalid copper stack")
        require(all(0 <= a < c <= w and 0 <= b < d <= h for a,b,c,d in self.keepouts),
                "invalid placement keepout")
        check_mounting_holes(self.size_mm, self.mounting_holes_mm)
        require(all(v is None or type(v) in (int,float) and isfinite(v) and v > 0
                    for v in (self.thickness_mm,self.outer_copper_oz)), "invalid board process")
        for widths in [self.widths_mm,*self.net_widths_mm.values()]:
            require(widths and all(isfinite(x) and x > 0 for x in widths), "invalid trace widths")
        require(all(len(set(pair)) == len(pair) == 2 for pair in self.avoid_parallel), "invalid pair")
        require(self.overhang.keys() <= self.fixed.keys() and
                set(self.overhang.values()) <= {"bottom","top","left","right"}, "invalid overhang")
        for x,y,a in self.fixed.values():
            require(0 <= x <= w and 0 <= y <= h and a in (0,90,180,270), "invalid fixed placement")
        require(all(0 <= x <= w and 0 <= y <= h for x,y in self.zones.values()), "zone outside board")
        metrics = {"estimated_mm","congestion","blocked_pads","bypass_mm","loop_mm2","separation_mm"}
        require(self.weights and self.weights.keys() <= metrics and
                all(isfinite(v) for v in self.weights.values()), "invalid weights")
        names = ["board_width","board_height","smd_pad_gap_min","track_width_min","track_gap_min",
                 "pad_track_gap_min","per_net",self.parallel_metric,*self.measure,*self.paths]
        require(len(names) == len(set(names)), "conflicting measurement names")

    @property
    def digest(self):
        data = asdict(self)
        # Preserve frozen two-layer approvals when optional constraints are absent.
        for key, default in (("copper_layers",2),("usb_channels",[]),("anchors",[]),("keepouts",[]),
                             ("mounting_holes_mm",[]),("thickness_mm",None),("outer_copper_oz",None)):
            if data[key] == default:
                del data[key]
        return fingerprint(data)

    @property
    def mounting_cutouts(self):
        return [(x,y,d/2) for x,y,d in self.mounting_holes_mm]

    @property
    def plane_layers(self):
        if not self.plane:
            return []
        return [2] if self.copper_layers == 2 else list(range(15,13+self.copper_layers))

    def bind(self, binding):
        require(binding.get("board",self.digest) == self.digest, "changed board profile")
        return dict(binding,board=self.digest)

    def widths(self, net):
        return self.net_widths_mm.get(net,self.widths_mm)

    def paired(self, a, b):
        return any({a,b} == set(pair) for pair in self.avoid_parallel)

    def validate_nets(self, pins):
        nets = set(pins.values())
        if self.usb_channels:
            require(len(self.usb_channels) == 2 and all(len(c) == 5 and set(c) <= pins.keys()
                    for c in self.usb_channels), "USB channel pins")
            channels = set()
            for channel in self.usb_channels:
                for segment in (channel[:3],channel[3:]):
                    net = pins[segment[0]]
                    require({k for k,n in pins.items() if n == net} == set(segment)
                            and self.widths(net) == [.3], "USB pin mapping or width")
                    channels.add(net)
            require(len(channels) == 4 and self.gap_mm <= .2, "USB channel geometry")
        configured = set(self.net_widths_mm) | set(self.priority)
        if self.plane:
            configured.add(self.plane)
        for pair in self.avoid_parallel:
            configured.update(pair)
        require(configured <= nets, "unknown configured net")
        for net, order in self.priority.items():
            require(order and net != self.plane and len(set(order)) == len(order)
                    and all(pins.get(pin) == net for pin in order), "invalid priority pins")
        for net, start, end in self.paths.values():
            require(start != end and pins.get(start) == pins.get(end) == net, "invalid path endpoints")
        for loop in self.loops:
            require(len(loop) >= 2 and set(loop) <= pins.keys(), "invalid loop")
        for a,b in self.separate:
            require(a != b and all(any(p.startswith(k+".") for p in pins) for k in (a,b)), "unknown separation pair")
        if self.optimization:
            o = self.optimization
            require(o["target"] in o["local"] and set(o["local"]) <= nets and self.plane not in o["local"]
                    and len(set(o["local"])) == len(o["local"]), "invalid optimization scope")
            if ref := o.get("movable"):
                affected = {v for k,v in pins.items() if k.startswith(ref+".") and not v.startswith("NC_")}
                require(ref not in self.fixed and affected and affected <= set(o["local"]),
                        "fixed or nonlocal movement")
                if o.get("anchor"):
                    require(o["anchor"] in pins, "unknown optimization anchor")

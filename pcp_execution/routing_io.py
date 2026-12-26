"""Trusted host call for a fresh, authorized copy of a placement."""

from hashlib import sha256

from pcp_requirements.order import fingerprint
from .pin_review import require
from .usb4105 import MIL


def routing_call(approval, source, route, replay, project, pcb):
    require(approval["source_pcb"] == sha256(source).hexdigest() == route["binding"]["pcb"],
            "stale PCB")
    require(approval["project"] == project and approval["pcb"] == pcb and
            project and project != approval["parent_project"] and pcb, "wrong copy")
    require(not route["failed"] and fingerprint(route) == fingerprint(replay), "unverified route")
    require(approval.get("route_sha256") == fingerprint(route), "unapproved route")
    lines = [[net, layer, *(round(x/MIL, 4) for x in coords)] for net, layer, *coords in route["lines"]]
    vias = [[net, *(round(x/MIL, 4) for x in coords)] for net, *coords in route["vias"]]
    pour = None
    if route.get("plane"):
        width,height = route["size_mm"]
        inset = route["pour_inset_mm"]
        require(0 < 2*inset < min(width,height), "invalid copper inset")
        pour = [route["plane"],inset/MIL,(width-inset)/MIL,(height-inset)/MIL]
    layers = route.get("plane_layers", [2] if pour else [])
    require(layers == ([] if not pour else [2]) or
            (pour and len(layers) in range(2,31,2) and layers == list(range(15,15+len(layers)))),
            "invalid plane layers")
    return WRITE, dict(project=project, pcb=pcb, lines=lines, vias=vias, pour=pour, plane_layers=layers)


WRITE = """
const a=__CLI__.args,L=eda.pcb_PrimitiveLine,V=eda.pcb_PrimitiveVia,F=eda.pcb_PrimitivePour;
if((await eda.dmt_Project.getCurrentProjectInfo())?.uuid!==a.project ||
   (await eda.dmt_Pcb.getCurrentPcbInfo())?.uuid!==a.pcb)throw Error('target');
for(const api of [L,V,F])if((await api.getAll()).length)throw Error('already routed');
if(await eda.pcb_Layer.getTheNumberOfCopperLayers()!==2+a.plane_layers.filter(i=>i!==2).length)throw Error('stack');
for(const v of a.vias)if(!await V.create(...v))throw Error('via');
for(const l of a.lines)if(!await L.create(...l))throw Error('line');
if(a.pour){
 const [net,x,w,h]=a.pour;
 const polygon=eda.pcb_MathPolygon.createPolygon([x,x,'L',w,x,w,h,x,h,x,x]);
 for(const id of a.plane_layers)if(!await F.create(net,id,polygon))throw Error('plane');
 await F.rebuildAllCopperRegions();
}
return {lines:(await L.getAll()).length,vias:(await V.getAll()).length,saved:await eda.pcb_Document.save()};
"""

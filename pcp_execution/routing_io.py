"""Trusted host call for a fresh, authorized copy of the two-layer lamp placement."""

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
    lines = [[net, layer, *(round(x/MIL, 4) for x in coords)] for net, layer, *coords in route["lines"]]
    vias = [[net, *(round(x/MIL, 4) for x in coords)] for net, *coords in route["vias"]]
    return WRITE, dict(project=project, pcb=pcb, lines=lines, vias=vias)


WRITE = """
const a=__CLI__.args,L=eda.pcb_PrimitiveLine,V=eda.pcb_PrimitiveVia,F=eda.pcb_PrimitivePour;
if((await eda.dmt_Project.getCurrentProjectInfo())?.uuid!==a.project ||
   (await eda.dmt_Pcb.getCurrentPcbInfo())?.uuid!==a.pcb)throw Error('target');
for(const api of [L,V,F])if((await api.getAll()).length)throw Error('already routed');
for(const v of a.vias)if(!await V.create(...v))throw Error('via');
for(const l of a.lines)if(!await L.create(...l))throw Error('line');
const x=.45/.0254,w=39.55/.0254,h=29.55/.0254;
const polygon=eda.pcb_MathPolygon.createPolygon([x,x,'L',w,x,w,h,x,h,x,x]);
if(!await F.create('GND',2,polygon))throw Error('plane');
await F.rebuildAllCopperRegions();
return {lines:(await L.getAll()).length,vias:(await V.getAll()).length,saved:await eda.pcb_Document.save()};
"""

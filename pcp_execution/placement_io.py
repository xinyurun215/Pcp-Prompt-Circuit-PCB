"""Build the host-only placement call for a separately approved, empty lamp PCB."""

from hashlib import sha256
import json
from math import dist

from pcp_requirements.order import fingerprint
from .lamp_layout import center, gap, inside
from .pin_review import require


def label_positions(boxes, width, height):
    used = list(boxes.values())
    result = {}
    for ref, rect in sorted(boxes.items()):
        x, y = center(rect)
        w, h = len(ref)*.44, .66
        options = []
        for step in range(6):
            d = .32 + step*.35
            for offset in (0, -.6, .6, -1.2, 1.2):
                for u, v in [(x+offset, rect[3]+d+h), (x+offset, rect[1]-d-h),
                             (rect[0]-d-w, y+offset), (rect[2]+d+w, y+offset)]:
                    label = (u-w, v-h, u+w, v+h)
                    if inside(label, width, height) and min(gap(label, other) for other in used) > .19:
                        options.append((dist((u,v), (x,y)), u, v, label))
        require(options, "no free label position " + ref)
        _, u, v, label = min(options)
        result[ref] = [u/.0254, v/.0254]
        used.append(label)
    return result


def placement_call(approval, layout_bytes, netlist_bytes, replay, pcb):
    """Approval and target PCB come from the trusted host, never from a candidate."""
    require(sha256(layout_bytes).hexdigest() == approval["layout_sha256"], "unapproved layout")
    layout = json.loads(layout_bytes)
    require(fingerprint(replay) == fingerprint(layout), "changed layout inputs")
    require(sha256(netlist_bytes).hexdigest() == approval["netlist_sha256"] == layout["netlist_sha256"],
            "stale netlist")
    netlist = json.loads(netlist_bytes)
    require(netlist["projectId"] == approval["project"] and pcb, "wrong project")
    chosen = layout["candidates"][approval["candidate"]]
    require(chosen["status"] == "PLACEMENT_FEASIBLE" and not chosen["violations"], "placement rejected")
    labels = label_positions(chosen["boxes"], layout["width"], layout["height"])
    rows = []
    for uid, row in netlist["components"].items():
        props = row["props"]
        ref = props["Designator"]
        x, y, angle = chosen["positions"][ref]
        rows.append(dict(ref=ref, x=x/.0254, y=y/.0254, angle=angle, unique=uid, device=props["Device"],
                         label=labels[ref], pins={k:v["net"] for k,v in row["pinInfoMap"].items()}))
    return WRITE, dict(project=approval["project"], uid=pcb, sch=False, rows=rows,
                       w=layout["width"]/.0254, h=layout["height"]/.0254)


WRITE = """const a=__CLI__.args;
if((await eda.dmt_Project.getCurrentProjectInfo())?.uuid!==a.project || (a.sch?await eda.dmt_Schematic.getCurrentSchematicPageInfo():await eda.dmt_Pcb.getCurrentPcbInfo())?.uuid!==a.uid) return {error:'target'};

const C=eda.pcb_PrimitiveComponent,P=eda.pcb_PrimitivePolyline,T=eda.pcb_PrimitiveAttribute;
for(const api of [C,P,eda.pcb_PrimitiveLine,eda.pcb_PrimitiveVia])if((await api.getAll()).length)return {error:'not empty'};
let stage='outline',ids={};
try{
 const w=a.w,h=a.h;
 const shape=eda.pcb_MathPolygon.createPolygon([0,0,'L',w,0,w,h,0,h,0,0]);
 const board=await P.create('',11,shape,4,true);
 if(!board)throw Error('outline');
 for(const r of a.rows){
  stage=r.ref;
  const c=await C.create({uuid:r.device,libraryUuid:a.project},1,r.x,r.y,r.angle,false);
  const id=c.getState_PrimitiveId();
  ids[r.ref]=id;
  if(!await C.modify(id,{designator:r.ref,uniqueId:r.unique}))throw Error('modify');
  const pads=await C.getAllPinsByPrimitiveId(id);
  if(pads.length!==Object.keys(r.pins).length)throw Error('count');
  for (const pad of pads){
    const n=pad.getState_PadNumber(),net=r.pins[n];
    stage=r.ref+'.'+n;
    if(net===undefined)throw Error('mapping');
    if(net)await pad.setState_Net(net).done();
  }
 }
 stage='silk';
 const attrs=await T.getAll();
 let count=0;
 for (const t of attrs){
  if(t.getState_Key()!=='Designator')continue;
  const r=a.rows.find(r=>ids[r.ref]===t.getState_ParentPrimitiveId());
  if(!r)continue;
  if(await T.modify(t.getState_PrimitiveId(),{x:r.label[0],y:r.label[1],fontSize:32,lineWidth:5,alignMode:5,rotation:0}))count++;
 }
 stage='save';
 return {ids,count,board:board.getState_PrimitiveId(),saved:await eda.pcb_Document.save()};
}catch(e){return {error:stage+':'+String(e),ids};}
"""

"""Build the host-only placement call for a separately approved, empty PCB."""

from hashlib import sha256
import json
from math import dist

from pcp_requirements.order import fingerprint
from .layout import center, gap, inside
from .pin_review import require
from .usb4105 import MIL


def physical_stack(source, document, profile, stack):
    """Prepare a copy using the editor's expanded layer records after a layer count change."""
    from .agent_runtime import encode
    copper = [1,*[k for k in profile.plane_layers if k != 2],2]
    dielectric = list(range(361,360+len(copper)))
    require(len(stack["copper_mm"]) == len(copper) and len(stack["dielectric_mm"]) == len(dielectric)
            and all(v > 0 for v in stack["copper_mm"]+stack["dielectric_mm"]), "stack thickness")
    thickness = dict(zip(copper,stack["copper_mm"])) | dict(zip(dielectric,stack["dielectric_mm"]))
    order = {k:1001+i for i,k in enumerate([n for pair in zip(dielectric,copper[1:]) for n in pair][:-1])}
    lines = source.decode().splitlines(keepends=True)
    start, = [i for i,v in enumerate(lines) if v.startswith('{"type":"DOCHEAD"') and '"docType":"PCB"' in v]
    require(not any(v.startswith('{"type":"DOCHEAD"') for v in lines[start+1:]), "unexpected PCB scope")

    def physical(line):
        return line.startswith('{"type":"LAYER_PHYS"') or (
            line.startswith('{"type":"LAYER"') and '"SUBSTRATE"' in line)

    ticket = max(json.loads(v.split("||")[0]).get("ticket",0) for v in lines[start:] if v.strip())
    records, seen = [], set()
    for line in document.splitlines():
        if not physical(line):
            continue
        head, value = map(json.loads,line.removesuffix("|").split("||"))
        ticket += 1
        head["ticket"] = ticket
        kind, layer = json.loads(head["id"])
        require((kind,layer) not in seen, "duplicate layer")
        seen.add((kind,layer))
        if kind == "LAYER_PHYS":
            if layer in thickness:
                value["thickness"] = round(thickness[layer]/MIL,3)
            if layer in dielectric:
                material, er = stack["materials"][dielectric.index(layer)]
                value.update(material=material,permittivity=er)
            if layer in (5,6):
                value.update(thickness=stack["mask_mil"][1],permittivity=stack["mask_er"])
            value["zIndex"] = order.get(layer,value["zIndex"])
        records.append(encode(head).decode()+"||"+encode(value).decode()+"|\n")
    require({k for tag,k in seen if tag == "LAYER"} == set(dielectric) and
            all(("LAYER_PHYS",k) in seen for k in thickness), "missing physical layer")
    first = next(i for i in range(start,len(lines)) if lines[i].startswith('{"type":"LAYER_PHYS"'))
    return "".join(lines[:start]+[v for v in lines[start:first] if not physical(v)]+records+
                   [v for v in lines[first:] if not physical(v)]).encode()


def check_stack(state, profile, stack):
    layers = state["stack"]["layers"]
    require(state["count"] == profile.copper_layers and state["stack"]["unit"] == "mil", "stack count")
    copper = [1,*[k for k in profile.plane_layers if k != 2],2]
    for kind,ids,key in [("copper",copper,"copper_mm"),
                         ("dielectric",list(range(361,360+len(copper))),"dielectric_mm")]:
        items = [r for r in layers if r["kind"] == kind]
        require([v["layerId"] for v in items] == ids and len(items) == len(stack[key])
                and all(abs(v["thickness"]*MIL-mm) < .00002 for v,mm in zip(items,stack[key])),
                "stack mismatch "+kind)
    require([[v["material"],v["permittivity"]] for v in items] == stack["materials"], "stack material")


def label_positions(boxes, width, height):
    used = list(boxes.values())
    result = {}
    for ref, rect in sorted(boxes.items()):
        x, y = center(rect)
        w, h = len(ref)*.44, .66
        options = []
        def consider(u, v):
            label = (u-w, v-h, u+w, v+h)
            if inside(label, width, height) and all(gap(label, other) > .19 for other in used):
                options.append((dist((u,v), (x,y)), u, v, label))

        for step in range(6):
            d = .32 + step*.35
            for offset in (0, -.6, .6, -1.2, 1.2):
                for u, v in [(x+offset, rect[3]+d+h), (x+offset, rect[1]-d-h),
                             (rect[0]-d-w, y+offset), (rect[2]+d+w, y+offset)]:
                    consider(u,v)
        if not options:
            # In a dense cluster, search the free edges of neighbouring boxes.
            xs, ys = {x}, {y}
            for left,bottom,right,top in used:
                xs.update((left-w-.2, right+w+.2))
                ys.update((bottom-h-.2, top+h+.2))
            for u in xs:
                for v in ys:
                    consider(u,v)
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
    parent = approval.get("parent_project", approval["project"])
    require(netlist["projectId"] == parent and approval["project"] and pcb and pcb == approval.get("pcb")
            and ("parent_project" not in approval or approval["project"] != parent),
            "wrong project or PCB")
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
    layers = layout.get("copper_layers",approval.get("copper_layers",2))
    require(type(layers) is int and layers in range(2,33,2) and
            approval.get("copper_layers",layers) == layers, "invalid copper stack")
    return WRITE, dict(project=approval["project"], uid=pcb, sch=False, rows=rows, copper_layers=layers,
                       w=layout["width"]/.0254, h=layout["height"]/.0254)


WRITE = """const a=__CLI__.args;
if((await eda.dmt_Project.getCurrentProjectInfo())?.uuid!==a.project || (a.sch?await eda.dmt_Schematic.getCurrentSchematicPageInfo():await eda.dmt_Pcb.getCurrentPcbInfo())?.uuid!==a.uid) return {error:'target'};

const C=eda.pcb_PrimitiveComponent,P=eda.pcb_PrimitivePolyline,T=eda.pcb_PrimitiveAttribute;
for(const api of [C,P,eda.pcb_PrimitiveLine,eda.pcb_PrimitiveVia])if((await api.getAll()).length)return {error:'not empty'};
let stage='outline',ids={};
try{
 const layers=eda.pcb_Layer;
 if(await layers.getTheNumberOfCopperLayers()!==a.copper_layers){
  if(!await layers.setTheNumberOfCopperLayers(a.copper_layers) ||
     await layers.getTheNumberOfCopperLayers()!==a.copper_layers)throw Error('stack');
 }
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

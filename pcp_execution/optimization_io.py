"""Apply a replayed local trial only on an authorized independent P3 copy."""

from hashlib import sha256
from copy import copy

from pcp_requirements.order import fingerprint
from .lamp_optimization import LOCAL, FEEDBACK, SENSE, score
from .pin_review import require
from .placement_io import label_positions
from .route_review import review_copy
from .usb4105 import MIL


def optimization_call(approval, source, trials, choice, replay, project, pcb):
    require(approval["source_pcb"] == sha256(source).hexdigest() == trials.binding["parent_pcb"]
            and project and project == approval["project"] != approval["parent_project"]
            and pcb and pcb == approval["pcb"], "stale or wrong copy")
    require(fingerprint(choice) == fingerprint(replay) == approval["choice"]
            and choice["score"] and not choice["route"]["failed"], "unverified selection")
    position, nets = choice["position"], choice["order"]
    require(SENSE in nets and set(nets) <= set(LOCAL), "nonlocal change")
    move = None
    if position:
        require(approval["move_R10"] and FEEDBACK in nets, "movement not approved")
        placed = trials.board.positioned(dict(trials.positions, R10=position))
        labels = label_positions({k:v[0] for k,v in placed.items()},40,30)
        move = dict(position=position,label=labels["R10"])
    lines = [[n,l,*(round(x/MIL,4) for x in coords)]
             for n,l,*coords in choice["route"]["lines"] if n in nets]
    return WRITE, dict(project=project,pcb=pcb,nets=nets,move=move,lines=lines)


def review_optimization(trials, choice, placement, qualified, rules, sources, project, folder, args,
                        *, cut=False):
    """Check the whole board against the replay, including the unedited P3 copper."""
    task = copy(trials.task)
    task.binding = trials.binding
    position = choice["position"]
    check = None
    if position:
        require(args["move"]["position"] == position, "wrong placement")
        check, task.pads = trials.placement(position)
    else:
        require(args["move"] is None, "unexpected move")
    route = dict(choice["route"], binding=task.binding)
    lines = [[n,l,*(round(x/MIL,4) for x in coords)] for n,l,*coords in route["lines"]
             if not cut or n != SENSE]
    vias = [[n,*(round(x/MIL,4) for x in coords)] for n,*coords in route["vias"]]
    result = review_copy(task, placement, qualified, rules, sources, project, folder,
                         dict(args,lines=lines,vias=vias),route,move=args["move"],placement_check=check)
    baseline = trials.check["copper"]["measurements"]
    actual = result["copper"]["measurements"]
    if result["status"] == "ROUTING_PASS":
        require(not cut and route["vias"] == trials.parent["vias"], "unexpected holes or undetected cut")
        q = choice["quality"]
        require(score(q,trials.base) == choice["score"] and choice["score"] < score(trials.base,trials.base),
                "no improvement")
        for net,before in baseline["per_net"].items():
            after = actual["per_net"][net]
            length = q["mm"].get(net,before["length"])
            require(abs(after["length"]-length) < .001 and after["off_plane"] <= before["off_plane"]+.001,
                    "changed length or return path: " + net)
        require(abs(actual["U1.8_C2.1_path"]-baseline["U1.8_C2.1_path"]) < .001, "changed bypass")
    result["retain_parent"] = result["status"] != "ROUTING_PASS" or cut
    return result


WRITE = """
const a=__CLI__.args,L=eda.pcb_PrimitiveLine,C=eda.pcb_PrimitiveComponent,A=eda.pcb_PrimitiveAttribute;
if((await eda.dmt_Project.getCurrentProjectInfo())?.uuid!==a.project ||
   (await eda.dmt_Pcb.getCurrentPcbInfo())?.uuid!==a.pcb)throw Error('target');
for(const net of a.nets){
 const old=await L.getAll(net);
 if(!old.length || !await L.delete(old))throw Error('rip up');
}
if(a.move){
 const c=(await C.getAll()).filter(c=>c.getState_Designator()==='R10');
 if(c.length!==1)throw Error('R10');
 const id=c[0].getState_PrimitiveId(),[x,y,rotation]=a.move.position;
 if(!await C.modify(id,{x:x/.0254,y:y/.0254,rotation}))throw Error('move');
 const tag=(await A.getAll()).filter(t=>t.getState_ParentPrimitiveId()===id && t.getState_Key()==='Designator');
 if(tag.length!==1 || !await A.modify(tag[0].getState_PrimitiveId(),
    {x:a.move.label[0],y:a.move.label[1],rotation:0,alignMode:5}))throw Error('label');
}
for(const l of a.lines)if(!await L.create(...l))throw Error('line');
await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
return {lines:(await L.getAll()).length,saved:await eda.pcb_Document.save()};
"""

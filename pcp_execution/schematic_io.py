"""Create a host-approved schematic plan using physical pins and library geometry."""
from collections import defaultdict
from hashlib import sha256
import json
from math import isfinite

from pcp_requirements.order import fingerprint
from .design import identity
from .pin_review import require


def schematic_only_plan(design, report, libraries, symbols, sections, *, formal_plan, authorization):
    """A host may assign individually reviewed blockers to later non-circuit modules."""
    require(authorization["scope"] == "schematic_only" and authorization["release"] is False
            and authorization["design_sha256"] == report["design_sha256"] == sha256(design).hexdigest()
            and authorization["review_sha256"] == fingerprint(report)
            and fingerprint(formal_plan) == report["plan_sha256"] and formal_plan["executable"],
            "stale schematic authorization")
    controller = report["controller"]
    require(report["status"] == "HOLD" and report["release"] is False and report["design_blockers"]
            and not any((report["errors"], report["pending"], report["clarification"], report["unmapped"],
                         report["submission_issues"], report.get("unsupported"), report.get("dc_pending"),
                         "polarity_unverified" in report, controller["errors"], controller["pending"]))
            and set(controller["sources"]) == set(libraries)
            and all(lib["state"] == "matched" for lib in libraries.values()), "unresolved circuit checks")
    later = {m["id"] for m in formal_plan["modules"] if m["kind"] in ("integration","firmware")}
    deferred = authorization["deferred"]
    require(set(deferred) == {fingerprint(b) for b in report["design_blockers"]}
            and all(b["kind"] == "design" for b in report["design_blockers"])
            and all(ids and set(ids) <= later for ids in deferred.values()), "unreviewed blocker")
    return dict(_plan(design,report,libraries,symbols,sections), schematic_only=fingerprint(authorization))


def drawing_plan(design, report, libraries, symbols, sections):
    require(report["status"] == "DESIGN_PASS" and report["checks_passed"] and
            report["design_sha256"] == sha256(design).hexdigest(), "unapproved design")
    return _plan(design,report,libraries,symbols,sections)


def _plan(design, report, libraries, symbols, sections):
    """Sections contain presentation only. Electrical connections come from the audited design."""
    parts = {p["ref"]:p for p in json.loads(design)["parts"]}
    require(set(libraries) == set(parts) == set(report["library_checked"]), "component set mismatch")
    nets, batches, labels, placed = defaultdict(list), [], [], set()
    for section in sections:
        batch = []
        labels.extend(section["labels"])
        for ref, positions in section["positions"].items():
            require(ref in parts and ref not in placed, "unexpected designator " + ref)
            placed.add(ref)
            lib, part = libraries[ref], parts[ref]
            d = lib["component"]
            require(lib["state"] == "matched" and identity(part) == identity(d), "wrong device " + ref)
            groups = defaultdict(dict)
            for pin in lib["pins"]:
                groups[pin["part"]][pin["number"]] = pin["name"]
            require(len(groups) == len(positions), "subpart count " + ref)
            remaining = {p["number"]:p for p in part["pins"]}
            for sub, (x,y) in zip(sorted(groups), positions):
                require(isfinite(x) and isfinite(y), "invalid position")
                uid = d["symbol"]["uuid"]
                geom = symbols[uid][sub]
                require(geom["uuid"] == uid and len(geom["pins"]) == len(groups[sub]), "symbol " + ref)
                wires = {}
                for p in geom["pins"]:
                    n = p["pinNumber"]
                    require(n in remaining and n in groups[sub] and groups[sub][n] == remaining[n]["name"]
                            and p["rotation"] in (0,90,180,270), "symbol pin " + ref + "." + n)
                    net = remaining.pop(n)["net"]
                    wires[n] = [p["rotation"],net]
                    nets[net].append(ref+"."+n)
                batch.append(dict(ref=ref,sub=sub,x=x,y=y,pins=wires,
                                  dev=dict(uuid=d["uuid"],libraryUuid=d["libraryUuid"])))
            require(not remaining, "missing physical pin " + ref)
        batches.append(batch)
    require(placed == parts.keys(), "missing designator")
    nc = sorted(key for key in nets if key.startswith("NC_"))
    require(all(len(nets[n]) == 1 if n in nc else len(nets[n]) > 1 for n in nets), "invalid connectivity")
    return dict(design_sha256=report["design_sha256"], plan_sha256=report["plan_sha256"],
                review_sha256=fingerprint(report), nets=dict(nets), isolated_nc=nc,
                batches=batches, labels=labels)


def write_calls(plan, approval):
    require(approval["drawing_sha256"] == fingerprint(plan) and all(
        plan[k] == approval[k] for k in ("design_sha256","plan_sha256","review_sha256")), "stale drawing")
    if "schematic_only" in plan:
        require(approval.get("release") is False and
                plan["schematic_only"] == fingerprint(approval.get("authorization")), "wrong schematic scope")
    return [(BATCH,dict(ops=items)) for items in plan["batches"]] + [(LABELS,dict(labels=plan["labels"]))]


BATCH = """
const C=eda.sch_PrimitiveComponent,W=eda.sch_PrimitiveWire;
const rows=[];
for(const r of a.ops){
 const c=await C.create(r.dev,r.x,r.y,r.sub||undefined,0,false,true,true);
 const id=c.getState_PrimitiveId();
 const u=await C.modify(id,{designator:r.ref});
 const ps=await C.getAllPinsByPrimitiveId(id);
 if(u.getState_Designator()!==r.ref||ps.length!==Object.keys(r.pins).length)return {error:r.ref};
 const row={ref:r.ref,sub:u.getState_SubPartName(),id,pins:[]};
 for(const p of ps){
  const n=p.getState_PinNumber(),x=p.getState_X(),y=p.getState_Y();
  if(!Object.hasOwn(r.pins,n))return {error:r.ref+'.'+n};
  const [rot,net]=r.pins[n];
  if(net.startsWith('NC_')){
   await p.setState_NoConnected(true).done();
   row.pins.push([n,'NC']);continue;
  }
  const [dx,dy]=({0:[60,0],90:[0,35],180:[-60,0],270:[0,-35]})[rot];
  const w=await W.create([x,y,x+dx,y+dy],net);
  row.pins.push([n,x,y,net,w.getState_PrimitiveId()]);
 }
 rows.push(row);
}
return {rows};
"""

LABELS = """
for(const [x,y,label,size] of a.labels)
 await eda.sch_PrimitiveText.create(x,y,label,0,'#235574',null,size,true);
return true;
"""

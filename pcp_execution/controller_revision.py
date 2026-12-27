"""Controller revisions use host pin assignments and independent component ratings."""
from dataclasses import replace
import re
from math import isclose
from pathlib import Path
from shutil import copyfile

from pcp_planning.__main__ import read_json
from pcp_requirements.order import fingerprint
from . import controller
from .design import DesignTask, SYSTEM, identity
from .documents import sha
from .eda_library import LABEL
from .pin_review import require
from .registry import Tool, obj


def references(folder):
    profiles = {}
    if folder is not None:
        for path in Path(folder).glob("*.json"):
            row = read_json(path)
            code = row["component"]["lcsc_id"]
            require(code not in profiles and sha(path.read_bytes()) == path.stem, "invalid reference")
            model = dict(code=code, kind=row["kind"], pins=row["pins"])
            source = dict(component=row["component"], reference=path.stem)
            controller.evidence(row["component"], model, source, path.parent)
            profiles[code] = dict(row, reference=path.stem)
    return profiles


def targets(reports, models):
    """Separate actionable screens from missing measurements and documentation."""
    refs, issues = set(), []
    for report in reports:
        result = report.get("controller", {})
        errors = report["errors"]
        issues.extend(errors)
        for error in errors:
            refs.update(r for r in models if error.startswith((r+" ", r+".")))
        if result.get("power", {}).get("ic_only_margin_W", 0) < 0:
            issues.append("negative package margin")
        if "dropout" in result.get("pending", {}):
            issues.append("uncharacterized dropout")
    if any(s.startswith(("ldo ", "negative package", "uncharacterized dropout")) for s in issues):
        refs.update(r for r,m in models.items() if m["kind"] == "ldo")
    refs.update({r for r,m in models.items() if m.get("local_to", "").partition(".")[0] in refs})
    return sorted(refs), sorted(issues)


def changes(parent, design, models, refs):
    before = {p["ref"]:p for p in parent["parts"]}
    after = {p["ref"]:p for p in design["parts"]}
    modules = {k for ref in refs for k in before[ref]["modules"]}
    delta = dict(added=sorted(after.keys()-before.keys()), removed=sorted(before.keys()-after.keys()),
                 replaced=[], rewired=[])
    for ref in delta["removed"]:
        require(ref in refs and models[ref]["kind"] in ("capacitor", "resistor"), "candidate_mismatch")
    for ref in delta["added"]:
        require(set(after[ref]["modules"]) <= modules, "candidate_mismatch")
    for ref in sorted(before.keys() & after.keys()):
        old, new = before[ref], after[ref]
        require(sorted(old["modules"]) == sorted(new["modules"]), "candidate_mismatch")
        if identity(old) != identity(new) or old["value"] != new["value"]:
            require(ref in refs and models[ref]["kind"] in ("ldo", "capacitor", "resistor"),
                    "candidate_mismatch")
            delta["replaced"].append(ref)
        if {p["number"]:p["net"] for p in old["pins"]} != {p["number"]:p["net"] for p in new["pins"]}:
            require(not refs or ref in refs, "candidate_mismatch")
            delta["rewired"].append(ref)
    return delta


def added_passive(part, kind, models, parts, reports):
    """Map a new passive to unambiguous roles on existing active terminals."""
    require(kind in ("capacitor", "resistor"), "candidate_mismatch")
    nodes = {}
    for name, item in models.items():
        if item["kind"] in ("capacitor", "resistor"):
            continue
        for pin in parts[name]["pins"]:
            role = item["pins"].get(pin["number"])
            nodes.setdefault(pin["net"], set()).add(role)
    pins = {}
    for pin in part["pins"]:
        roles = nodes.get(pin["net"], set())
        require(len(roles) == 1 and None not in roles, "invalid_wiring")
        pins[pin["number"]] = next(iter(roles))
    model = dict(kind=kind, code=part["lcsc_id"], pins=pins)
    if kind == "capacitor":
        value = controller.magnitude(controller.passive_value(part).split("/")[0], "F")
        missing = {target for report in reports for target,row in
                   report.get("controller", {}).get("pin_bypass", {}).items()
                   if any(isclose(value,v) for v in row["missing_F"])}
        if len(missing) == 1 and set(pins.values()) == {"supply", "gnd"}:
            model["local_to"] = next(iter(missing))
        else:
            local = [r+"."+n for r,m in models.items() if m["kind"] == "ldo"
                       for n,role in m["pins"].items() if {role,"gnd"} == set(pins.values())]
            if len(local) == 1:
                model["local_to"] = local[0]
    return model


def rebind(spec, design, delta, profiles, reports):
    """Never derive an active pin function or limit from the proposed net labels."""
    old = spec["models"]
    models, sources = dict(old), dict(spec["sources"])
    parts = {p["ref"]:p for p in design["parts"]}
    for ref in delta["removed"]:
        del models[ref]
    for ref in delta["replaced"] + delta["added"]:
        part = parts[ref]
        code = part["lcsc_id"]
        previous = old.get(ref)
        if previous and previous["code"] == code:
            continue
        profile = profiles.get(code)
        template = next((m for m in old.values() if m["code"] == code), None)
        if profile:
            require(profile["component"] == identity(part), "candidate_mismatch")
            kind = profile["kind"]
            sources[code] = dict(component=identity(part), reference=profile["reference"])
        elif template:
            kind = template["kind"]
        else:
            # Unknown pinout: do not borrow the previous device's electrical model.
            models.pop(ref, None)
            continue
        if previous:
            require(kind == previous["kind"], "candidate_mismatch")
            model = models[ref] = dict(models[ref], code=code)
            if kind == "ldo":
                model["pins"] = (profile or template)["pins"]
                for report in reports:
                    attrs = report.get("controller", {}).get("sources", {}).get(ref, {}).get("attributes")
                    if attrs and profile:
                        require(profile["attributes"]["output_V"] == attrs["output_V"], "candidate_mismatch")
                for cap, item in list(models.items()):
                    owner, _, number = item.get("local_to", "").partition(".")
                    if owner == ref:
                        role = previous["pins"][number]
                        pins = [n for n,r in model["pins"].items() if r == role]
                        require(len(pins) == 1, "candidate_mismatch")
                        models[cap] = dict(item, local_to=ref+"."+pins[0])
        else:
            models[ref] = added_passive(part, kind, models, parts, reports)
    return dict(spec, design=fingerprint(design), models=models, sources=sources)


def save_evidence(dest, source, extra, specs):
    dest.mkdir()
    for spec in specs:
        for model in spec["models"].values():
            code = model["code"]
            item = spec["sources"].get(code, {})
            digest = item.get("reference", "")
            if re.fullmatch("[a-f0-9]{64}", digest):
                name = digest+".json"
                root = extra if extra and (extra/name).is_file() else source
                if (dest/name).exists() or not (root/name).is_file():
                    continue
                copyfile(root/name, dest/name)
                if sha((dest/name).read_bytes()) != digest:
                    continue
                doc = read_json(dest/name).get("document", "")
                if re.fullmatch("[a-f0-9]{64}", doc) and (root/(doc+".pdf")).is_file():
                    copyfile(root/(doc+".pdf"), dest/(doc+".pdf"))
            elif "catalog_sha256" in item and re.fullmatch(r"C[0-9]+", code):
                name = code+".bin"
                if (source/name).is_file() and not (dest/name).exists():
                    copyfile(source/name, dest/name)


class ControllerRepair(DesignTask):
    long_submission = True
    system = SYSTEM + """
现在根据独立审核修订父稿。按风险自行选择改线、查库换料或增减无源件。只改 editable 内相关器件，
空列表只可纠正接线。新件仅限相关模块。保留其余物料、值、模块和网络，复用原库序号。
profiles 是宿主提供的备选手册转录，并非已查库记录，优先比较有依据的方案，仍需调用库工具核对。
按实际脚号连接，局部电容由宿主依用途重新绑定。不得沿用旧器件参数、改变输出电压、负载、工况或要求。
单器件负余量是筛查风险，不能套用示例板热阻。尽量消除可改进的风险，缺证仍在 blockers 标明。
用 submit_design 提交完整候选，精简说明。只缺证且无法修订用 stop_revision。需要改变用户要求用 request_clarification。"""

    def __init__(self, folder, model, parent, reports, specs, refs, profiles, cli, budget):
        super().__init__(folder, model=model, cli=cli, budget=budget)
        self.contract.update(parent=parent, editable=refs, profiles=profiles, models=specs[0]["models"],
                             controller=reports[0].get("controller"),
                             reviews=[dict(hash=fingerprint(r), errors=r["errors"],
                                           conditions=s["conditions"], power=r.get("controller", {}).get("power"),
                                           pending=r.get("controller", {}).get("pending"))
                                      for r,s in zip(reports,specs)])
        submit = self.registry.tools["submit_design"]

        def checked(task, args, memory):
            result = submit.handler(task, args, memory)
            self.delta = changes(parent, args, specs[0]["models"], refs)
            self.specs = [rebind(s, args, self.delta, profiles, reports) for s in specs]
            return result

        self.registry.tools["submit_design"] = replace(submit, handler=checked)
        for name, field, status in (("request_clarification","question","needs_clarification"),
                                    ("stop_revision","reason","HOLD")):
            schema = obj(**{field:LABEL})
            self.registry.register(Tool(name, "需要澄清需求" if field=="question" else "缺证无法继续",
                                        schema, schema, lambda t,a,m,s=status: (a,s),
                                        "submit", lambda t,m: True, "model", terminal=(status,)))

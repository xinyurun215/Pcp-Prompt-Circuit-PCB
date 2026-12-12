"""Offline lamp slice. No authority to create approvals."""
import json
import os
import re
from hashlib import sha256
from time import time_ns

from pcp_planning.__main__ import read_json
from pcp_requirements.order import fingerprint
from .service import execute

SPEC, CHECK = 'threshold_spec', 'boundary_check'


def write(path, data):
    tmp = path.with_suffix('.tmp')
    with tmp.open('w', encoding='utf8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def specification(report):
    module = next(m for m in report['modules'] if m['id'] == SPEC)
    states, limits, context = {}, set(), []
    for row in module['acceptance']:
        when, then = row['when'], row['then']
        if when == '检查环境光阈值':
            limit = int(re.fullmatch(r'阈值为 ([0-9]+) lx', then)[1])
        elif when.startswith('环境光'):
            relation, value = re.fullmatch(r'环境光(低于|等于|高于) ([0-9]+) lx', when).groups()
            limits.add(int(value))
            states[relation] = re.fullmatch(r'板载白色 LED (亮|灭)', then)[1]
        else:
            context.append(then)
    if limits != {limit} or set(states) != {'低于','等于','高于'}:
        raise ValueError('inconsistent threshold contract')
    return dict(schema='lamp.threshold.v1', plan=fingerprint(report), threshold_lx=limit,
                states=states, context=context)


def evaluate(data, cases):
    spec = json.loads(data)
    limit = spec['threshold_lx']
    rows = []
    for lux, expected in cases:
        relation = '低于' if lux < limit else '高于' if lux > limit else '等于'
        actual = spec['states'][relation]
        rows.append(dict(lx=lux, expected=expected, actual=actual, passed=actual == expected))
    return dict(schema='lamp.check.v1', spec_sha256=sha256(data).hexdigest(), rows=rows)


def run(folder, *, order, requirements, candidate, current_review, approval,
        report, preview, checklist, resume=False, emit=write):
    folder.mkdir(parents=True, exist_ok=True)
    paths = {SPEC: folder/'threshold.json', CHECK: folder/'results.json'}
    events = []

    def event(action, key, data):
        events.append(dict(ns=time_ns(), action=action, task=key,
                           sha256=sha256(data).hexdigest() if data is not None else None))

    def perform(key):
        path = paths[key]
        path.unlink(missing_ok=True)
        if key == SPEC:
            output = specification(report)
        else:
            data = paths[SPEC].read_bytes()
            event('read', key, data)
            if data != verified[SPEC]:
                return False
            output = evaluate(data, cases)
        emit(path, output)
        event('reported_success', key, None)
        return True

    verified = {}

    def verify(key):
        try:
            data = paths[key].read_bytes()
            if key == SPEC:
                expected = specification(report)
            else:
                expected = evaluate(verified[SPEC], cases)
                if not all(row['passed'] for row in expected['rows']):
                    return False
            if fingerprint(json.loads(data)) != fingerprint(expected):
                raise ValueError('unexpected content')
            verified[key] = data
            event('verified', key, data)
            return True
        except (OSError, ValueError, TypeError, KeyError):
            event('invalid_or_missing', key, None)
            return False

    # The approval binds both source files via the two candidate descriptions.
    modules = {m['id']: m for m in candidate['modules']}
    cases = [(int(x), state) for x,state in re.findall(r'(\d+)(亮|灭)', checklist[2])]
    if (set(modules) != {SPEC, CHECK} or report.get('batches') != [[SPEC], [CHECK]]
            or not modules[SPEC]['description'].endswith('preview='+fingerprint(preview))
            or not modules[CHECK]['description'].endswith('checks='+fingerprint(checklist))
            or len(cases) != 3):
        return dict(status='rejected', blockers=[dict(code='lamp_scope_mismatch')], calls=[], events=[])
    result = execute(order, requirements, candidate, current_review=current_review,
                     approval=approval, report=report, checkpoint=folder/'checkpoint.json',
                     executor=perform, verify=verify, resume=resume)
    return dict(result, events=events)

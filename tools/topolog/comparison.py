"""Read-only comparison of two saved GNS3 collections."""
from dataclasses import dataclass
from difflib import unified_diff
from html import escape
import json
from pathlib import Path
import re

from .resultdir import node_dir, project_dir, read_summary, records
from .security import safe_path


@dataclass
class Change:
    category: str
    item: str
    before: str
    after: str
    before_source: Path | None = None
    after_source: Path | None = None
    comparable: bool = True
    detail: str = ''


def by_id(items, field):
    return {item[field]: item for item in items if item.get(field)}


def evidence(root, filename):
    path = safe_path(root, filename) if filename else None
    return path if path and path.is_file() else None


def topology(root):
    source = evidence(root, 'topology.json')
    if source is None:
        return None, None
    try:
        data = json.loads(source.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return None, source
    if not isinstance(data, dict) or not all(isinstance(data.get(key), list) for key in ('nodes', 'links')):
        return None, source
    return data, source


def links(topology_data, nodes):
    entries = {}
    for link in topology_data['links']:
        ends = link.get('nodes', [])
        if len(ends) != 2 or any(not end.get('node_id') for end in ends):
            continue
        def endpoint(end):
            return end['node_id'], str(end.get('adapter_number', '')), str(end.get('port_number', ''))
        key = tuple(sorted(endpoint(end) for end in ends))
        names = []
        for end in sorted(ends, key=endpoint):
            node_id, adapter, port = endpoint(end)
            label = (end.get('label') or {}).get('text') or '/'.join((adapter, port))
            names.append('{} {}'.format(nodes.get(node_id, {}).get('name') or node_id, label))
        label = ' ↔ '.join(names)
        state = '연결 일시 중단' if link.get('suspend') else '연결됨'
        link_type = link.get('link_type')
        entries[key] = (label, '{} · {}'.format(state, link_type) if link_type else state)
    return entries


def compare_topology(before_root, after_root, before_topology, after_topology):
    before, before_source = topology(before_root)
    after, after_source = topology(after_root)
    sources = before_source or before_topology, after_source or after_topology
    if before is None or after is None:
        return [Change('토폴로지', '장비·링크', '기록 있음' if before else '토폴로지 기록 없음',
                       '기록 있음' if after else '토폴로지 기록 없음', *sources, comparable=False)]

    found = []
    before_nodes = by_id(before['nodes'], 'node_id')
    after_nodes = by_id(after['nodes'], 'node_id')
    for node_id in sorted(before_nodes.keys() | after_nodes.keys()):
        old = before_nodes.get(node_id)
        new = after_nodes.get(node_id)
        def label(node):
            return '{} · {}'.format(node.get('name', node_id), node.get('node_type', '')) if node else '없음'
        if label(old) != label(new):
            found.append(Change('장비', (new or old).get('name', node_id), label(old), label(new), *sources))
        elif old and new and old.get('node_type') == 'ethernet_switch':
            old_ports = (old.get('properties') or {}).get('ports_mapping')
            new_ports = (new.get('properties') or {}).get('ports_mapping')
            if old_ports != new_ports:
                found.append(Change('장비 설정', label(new), as_text(old_ports), as_text(new_ports), *sources,
                                    comparable=old_ports is not None and new_ports is not None))
    old_links, new_links = links(before, before_nodes), links(after, after_nodes)
    for key in sorted(old_links.keys() | new_links.keys()):
        old = old_links.get(key)
        new = new_links.get(key)
        old_state = old[1] if old else '없음'
        new_state = new[1] if new else '없음'
        if old_state != new_state:
            found.append(Change('링크', (new or old)[0], old_state, new_state, *sources))
    return found


CONFIG_COMMANDS = (
    ('running-config', 'show running-config'),
    ('startup-config/VPCS', None),
)
CONFIG_HEADER = re.compile(r'Building configuration\.\.\.|Current configuration\s*:\s*\d+\s+bytes', re.I)


def config(root, node, command):
    if command:
        record = next((item for item in reversed(node.get('commands', [])) if item.get('command') == command), {})
    else:
        record = node.get('startup_configuration') or {}
    if record.get('status') != 'collected' or record.get('cli_error'):
        return None, None
    source = evidence(root, record.get('file'))
    if source is None:
        return None, None
    lines = source.read_text(encoding='utf-8-sig', errors='replace').splitlines()
    if command:
        if lines and lines[0].strip() == command:
            lines.pop(0)
        if lines and re.fullmatch(r'[^\s#>]+[#>]', lines[-1].strip()):
            lines.pop()
        lines = [line for line in lines if not CONFIG_HEADER.fullmatch(line.strip())]
    lines = [line.rstrip() for line in lines]
    return lines, source


def as_text(value):
    if value is None:
        return '기록 없음'
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def checks(node):
    found = {}
    for item in node.get('automatic_checks', []) + node.get('checks', []):
        rule = item.get('criterion')
        if not rule:
            continue
        key = as_text(rule)
        found[key] = item
    return found


def check_observation(item, root):
    if not item:
        return '해당 항목 없음', None, False
    status = item.get('status')
    label = {'passed': '통과', 'failed': '실패', 'inconclusive': '판정 보류',
             'unverified': '미확인'}.get(status, status or '기록 없음')
    source = evidence(root, item.get('evidence'))
    observed = item.get('observed')
    if item.get('criterion', {}).get('kind') == 'ping' and isinstance(observed, dict):
        rate = observed.get('success_percent')
        observed = '{}% 응답'.format(rate) if rate is not None else None
    if observed is not None:
        label += ' · ' + as_text(observed)
    return label, source, status in ('passed', 'failed') and source is not None


def compare_node(before_root, after_root, before, after):
    name = after.get('name') or before.get('name') or after['node_id']
    found = []
    for label, command in CONFIG_COMMANDS:
        old, old_file = config(before_root, before, command)
        new, new_file = config(after_root, after, command)
        if old is None or new is None:
            expected = command and any(node.get('platform') in ('ios', 'asa') for node in (before, after))
            if expected or old is not None or new is not None:
                found.append(Change('장비 설정', name + ' · ' + label, '확보' if old is not None else '근거 없음',
                                    '확보' if new is not None else '근거 없음', old_file, new_file, comparable=False))
        elif old != new:
            delta = '\n'.join(unified_diff(old, new, fromfile='변경 전', tofile='변경 후', lineterm=''))
            found.append(Change('장비 설정', name + ' · ' + label, '변경 전 설정', '변경 후 설정',
                                old_file, new_file, detail=delta))
    previous, current = checks(before), checks(after)
    for key in sorted(previous.keys() | current.keys()):
        old, old_file, old_ok = check_observation(previous.get(key), before_root)
        new, new_file, new_ok = check_observation(current.get(key), after_root)
        if old_ok and new_ok and old == new:
            continue
        rule = (current.get(key) or previous[key])['criterion']
        scope = ' · '.join(str(rule[field]) for field in ('kind', 'interface', 'target', 'peer', 'vlan')
                           if rule.get(field) is not None)
        found.append(Change('검증', name + ' · ' + scope, old, new, old_file, new_file, comparable=old_ok and new_ok))
    return found


def compare_project(old_root, new_root, old, new):
    if not old or not new:
        return [Change('프로젝트', '수집 대상', '기록 있음' if old else '선택 결과에 없음',
                       '기록 있음' if new else '선택 결과에 없음', comparable=False)]
    old_result, new_result = evidence(old_root, 'result.json'), evidence(new_root, 'result.json')
    changes = compare_topology(old_root, new_root, old_result, new_result)
    before_nodes, after_nodes = by_id(old.get('nodes', []), 'node_id'), by_id(new.get('nodes', []), 'node_id')
    for node_id in sorted(before_nodes.keys() | after_nodes.keys()):
        before, after = before_nodes.get(node_id), after_nodes.get(node_id)
        if before is None or after is None:
            name = (after or before).get('name') or node_id
            changes.append(Change('장비 수집', name, before.get('collection', '기록 있음') if before else '기록 없음',
                                  after.get('collection', '기록 있음') if after else '기록 없음',
                                  old_result, new_result, comparable=False))
            continue
        changes.extend(compare_node(safe_path(old_root, node_dir(before)), safe_path(new_root, node_dir(after)), before, after))
    return changes


def original(source):
    return ' <a href="{}">원본 열기</a>'.format(escape(source.as_uri(), quote=True)) if source else ''


def render(before, after, grouped):
    rows = []
    for name, changes in grouped:
        changed = sum(change.comparable for change in changes)
        heading = '{} · 변경 {}건 · 비교 불가 {}건'.format(escape(name), changed, len(changes) - changed)
        rows.append('<details open><summary>{}</summary>'.format(heading))
        if changes:
            rows.append('<table><thead><tr><th>구분</th><th>항목</th><th>변경 전</th><th>변경 후</th></tr></thead><tbody>')
            for change in changes:
                status = '변경' if change.comparable else '비교 불가'
                extra = '<details><summary>설정 차이</summary><pre>{}</pre></details>'.format(escape(change.detail)) if change.detail else ''
                rows.append('<tr><td>{}<br>{}</td><th scope="row">{}{}</th><td>{}{}</td><td>{}{}</td></tr>'.format(
                    escape(change.category), status, escape(change.item), extra, escape(change.before),
                    original(change.before_source), escape(change.after), original(change.after_source)))
            rows.append('</tbody></table>')
        else:
            rows.append('<p>비교 가능한 항목에서 변경을 발견하지 못했습니다.</p>')
        rows.append('</details>')
    return _page(before, after, rows)


def _page(before, after, rows):
    header = """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>TopoLog 수집 결과 비교</title><style>
body { font: 16px/1.55 system-ui, sans-serif; color: #203249; background: #f4f6f8; margin: 0 }
main { max-width: 1120px; margin: auto; padding: 24px }
details { background: white; border: 1px solid #d9e0e5; border-radius: 6px; padding: 12px; margin: 10px 0 }
summary { cursor: pointer; font-weight: 600 }
table { width: 100%; border-collapse: collapse; overflow-wrap: anywhere; margin-top: 12px }
td, th { text-align: left; padding: .6rem; border-bottom: 1px solid #d9e0e5; vertical-align: top }
thead th, pre { background: #e6eef4 }
pre { overflow: auto; max-width: 65ch; padding: 8px }
a { color: #075471; white-space: nowrap }
small { overflow-wrap: anywhere }
</style></head><body><main><h1>수집 결과 비교</h1>"""
    sources = '<p><small>변경 전 {}{}<br>변경 후 {}{}</small></p>'.format(
        escape(str(before)), original(evidence(before, 'index.html')),
        escape(str(after)), original(evidence(after, 'index.html')))
    note = '<p>두 결과에 유효한 근거가 있는 항목만 변경으로 표시합니다.</p>'
    return '\n'.join([header, sources, note, *rows, '</main></body></html>'])


def compare(before_folder, after_folder, output, cancel=None):
    before, old_report = read_summary(before_folder)
    after, new_report = read_summary(after_folder)
    before, after = before.resolve(), after.resolve()
    output = Path(output).resolve()
    if before == after:
        raise ValueError('서로 다른 결과 폴더를 선택하세요.')
    if any(output.is_relative_to(folder) for folder in (before, after)):
        raise ValueError('비교 보고서는 선택한 결과 폴더 밖에 저장하세요.')
    old = by_id(old_report['projects'], 'project_id')
    new = by_id(new_report['projects'], 'project_id')
    grouped = []
    for pid in sorted(old.keys() | new.keys(), key=lambda pid: ((new.get(pid) or old[pid]).get('name') or pid, pid)):
        if cancel and cancel.is_set():
            raise InterruptedError('Comparison cancelled')
        previous, current = old.get(pid), new.get(pid)
        name = (current or previous).get('name') or pid
        old_dir = safe_path(records(before), project_dir(previous)) if previous else None
        new_dir = safe_path(records(after), project_dir(current)) if current else None
        grouped.append((name, compare_project(old_dir, new_dir, previous, current)))
    if not grouped:
        raise ValueError('비교할 프로젝트 기록이 없습니다.')
    html = render(before, after, grouped)
    if cancel and cancel.is_set():
        raise InterruptedError('Comparison cancelled')
    output.mkdir(parents=True, exist_ok=False)
    path = output / 'index.html'
    path.write_text(html, encoding='utf-8')
    return path

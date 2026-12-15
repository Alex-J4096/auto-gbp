"""Compare replay decisions with explicitly reviewed human event annotations."""
from __future__ import annotations

import argparse
from collections import Counter, deque
import json
import math
from pathlib import Path

import numpy as np

from .common import SCHEMA, finite_positive, load

ACTIONS = {'tap', 'hold-down', 'hold-up', 'hold-move', 'handoff-up', 'flick', 'tail-flick'}


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def validate_annotations(document):
    if document.get('schema_version') != SCHEMA or document.get('reviewed') is not True:
        raise ValueError('标注必须 schema_version=1 且 reviewed=true；不要把算法预测直接当作真值')
    if document.get('time_basis') != 'time_ms':
        raise ValueError('第一版测评只接受观察线/控制器时间 time_ms')
    start, end = document['start_ms'], document['end_ms']
    if not finite(start) or not finite(end) or not 0 <= start < end:
        raise ValueError('标注区间必须满足 0 <= start_ms < end_ms')
    actions = document['actions']
    if not actions or len(actions) != len(set(actions)) or not set(actions) <= ACTIONS:
        raise ValueError('actions 必须为支持的、不重复的动作列表')
    identities = set()
    for event in document['events']:
        if not isinstance(event.get('id'), str) or not event['id'] or event['id'] in identities:
            raise ValueError('每个标注事件须有唯一非空字符串 id')
        identities.add(event['id'])
        if (event.get('action') not in actions or not finite(event.get('time_ms'))
                or not start <= event['time_ms'] <= end or not finite(event.get('lane'))
                or not 0 <= event['lane'] <= 6):
            raise ValueError(f'标注事件无效: {event}')
        if 'hold_id' in event and (not isinstance(event['hold_id'], str) or not event['hold_id']):
            raise ValueError('hold_id 必须为非空字符串')


def match_events(expected, predicted, tolerance_ms, lane_tolerance):
    """Maximum cardinality one-to-one matching; nearer candidates visited first.

    Augmenting paths prevent a greedy early match from hiding another valid hit.
    This does not claim a globally minimum total timing-error assignment.
    """
    edges = []
    for event in expected:
        candidates = [i for i, p in enumerate(predicted)
                      if p['action'] == event['action']
                      and abs(p['lane'] - event['lane']) <= lane_tolerance
                      and abs(p['time_ms'] - event['time_ms']) <= tolerance_ms]
        edges.append(sorted(candidates, key=lambda i: (abs(predicted[i]['time_ms']-event['time_ms']), i)))
    owner = {}
    for root in range(len(expected)):
        pending, seen, parent = deque([root]), set(), {}
        finish = None
        while pending and finish is None:
            e = pending.popleft()
            for p in edges[e]:
                if p in seen:
                    continue
                seen.add(p)
                parent[p] = e
                if p not in owner:
                    finish = p
                    break
                pending.append(owner[p])
        if finish is not None:
            reverse = {e: p for p, e in owner.items()}
            p = finish
            while True:
                e = parent[p]
                old = reverse.get(e)
                owner[p] = e
                if old is None:
                    break
                p = old
    return sorted((e, p) for p, e in owner.items())


def evaluate(document, predictions, tolerance_ms=30, lane_tolerance=.35):
    validate_annotations(document)
    expected = sorted(document['events'], key=lambda e: (e['time_ms'], e['id']))
    predicted = [p for p in predictions if p.get('action') in document['actions']
                 and document['start_ms'] <= p['time_ms'] <= document['end_ms']]
    for event in predicted:
        if (not finite(event.get('time_ms')) or not finite(event.get('lane'))
                or not 0 <= event['lane'] <= 6 or not isinstance(event.get('token'), str)):
            raise ValueError(f'预测事件格式无效: {event}')
    pairs = match_events(expected, predicted, tolerance_ms, lane_tolerance)
    matched_expected, matched_predicted = {e for e, _ in pairs}, {p for _, p in pairs}
    details = [dict(expected=expected[e], predicted=predicted[p],
                    error_ms=predicted[p]['time_ms']-expected[e]['time_ms']) for e, p in pairs]
    missing = [e for i, e in enumerate(expected) if i not in matched_expected]
    extra = [p for i, p in enumerate(predicted) if i not in matched_predicted]
    timing = [d['error_ms'] for d in details]
    # Identity is evaluated only from matched events carrying an annotated hold_id.
    # Keyboard handoff generation suffixes belong to the same slide identity.
    groups, tokens = {}, {}
    for item in details:
        label = item['expected'].get('hold_id')
        if label:
            token = item['predicted']['token']
            if token.startswith('S') and token.count(':') >= 2:
                token = token.rsplit(':', 1)[0]
            groups.setdefault(label, set()).add(token)
            tokens.setdefault(token, set()).add(label)
    counts = Counter(p['action'] for p in predicted)
    per_action = {}
    for action in document['actions']:
        tp = sum(d['expected']['action'] == action for d in details)
        n = sum(e['action'] == action for e in expected)
        per_action[action] = dict(expected=n, predicted=counts[action], matched=tp,
                                  missing=n-tp, extra=counts[action]-tp)
    tp, n, m = len(pairs), len(expected), len(predicted)
    return dict(schema_version=SCHEMA, tolerance_ms=tolerance_ms, lane_tolerance=lane_tolerance,
                time_basis='time_ms', interval_ms=[document['start_ms'], document['end_ms']],
                expected=n, predicted=m, matched=tp, missing_count=len(missing), extra_count=len(extra),
                precision=tp/m if m else None, recall=tp/n if n else None,
                f1=2*tp/(n+m) if n+m else None,
                timing_ms=dict(median_signed=float(np.median(timing)),
                               p95_absolute=float(np.percentile(np.abs(timing), 95))) if timing else None,
                identity_splits={k: sorted(v) for k, v in groups.items() if len(v) > 1},
                identity_merges={k: sorted(v) for k, v in tokens.items() if len(v) > 1},
                identity_labeled_matches=sum('hold_id' in d['expected'] for d in details),
                per_action=per_action, matches=details, missing=missing, extra=extra)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('replay', type=Path, help='replay结果目录')
    parser.add_argument('annotations', type=Path)
    parser.add_argument('--output', required=True, type=Path, help='新建报告JSON，已有文件不会覆盖')
    parser.add_argument('--tolerance-ms', type=finite_positive, default=30)
    parser.add_argument('--lane-tolerance', type=finite_positive, default=.35)
    options = parser.parse_args(argv)
    summary, annotations = load(options.replay/'summary.json'), load(options.annotations)
    validate_annotations(annotations)
    if summary.get('schema_version') != SCHEMA or not summary.get('complete'):
        parser.error('回放未完成或版本不受支持；请完整回放后再测评')
    if Path(annotations['recording']).resolve() != Path(summary['recording']).resolve():
        parser.error('标注和回放属于不同录制目录')
    if (annotations['start_ms'] < summary['first_ms']
            or annotations['end_ms'] > summary['last_ms']):
        parser.error('标注范围超出回放覆盖区间')
    with (options.replay/'events.jsonl').open(encoding='utf-8') as stream:
        predictions = [json.loads(line) for line in stream]
    report = evaluate(annotations, predictions, options.tolerance_ms, options.lane_tolerance)
    report.update(recording=summary['recording'], detector=summary['detector'],
                  replay=str(options.replay.resolve()), annotations=str(options.annotations.resolve()))
    options.output.parent.mkdir(parents=True, exist_ok=True)
    with options.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write('\n')
    print(f"matched={report['matched']} missing={report['missing_count']} extra={report['extra_count']} "
          f"identity_splits={len(report['identity_splits'])} identity_merges={len(report['identity_merges'])}")
    print(f'报告: {options.output.resolve()}')


if __name__ == '__main__':
    main()

"""Read local Hub task metadata and JSONL usage events. No daemon or network."""
import argparse
import json
import os
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

FIELDS = {
    'turn.completed': ('input_tokens', 'output_tokens', 'cached_input_tokens',
                       'cache_write_input_tokens', 'reasoning_output_tokens'),
    'result': ('inputTokens', 'outputTokens', 'cacheReadTokens',
               'cacheWriteTokens', 'reasoningTokens'),
}
COLUMNS = ('input', 'output', 'cache_read', 'cache_write', 'reasoning')


def read_usage(path):
    totals = Counter()
    try:
        with path.open(encoding='utf-8', errors='replace') as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(event, dict) or not isinstance(event.get('usage'), dict):
                    continue
                kind = event.get('type')
                if not isinstance(kind, str) or kind not in FIELDS:
                    continue
                values = {key: value for key, field in zip(COLUMNS, FIELDS[kind])
                          if type(value := event['usage'].get(field)) is int and value >= 0}
                if 'input' in values and 'output' in values:
                    totals.update(values)
    except OSError:
        return None
    return dict(totals) or None


def report(root, agent=None, details=False):
    uri = (root / 'tasks.db').resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        tasks = db.execute("SELECT id, json_extract(data, '$.agent'), state "
                           "FROM tasks ORDER BY created").fetchall()
    groups = defaultdict(Counter)
    rows = []
    for ident, name, state in tasks:
        if agent is not None and name != agent:
            continue
        usage = None
        if re.fullmatch('[0-9a-f]{32}', ident):
            usage = read_usage(root / 'logs' / ident / 'stdout.log')
        group = groups[name]
        group['tasks'] += 1
        group['covered'] += int(usage is not None)
        if usage is not None:
            group.update(usage)
        if details:
            rows.append(dict(id=ident, agent=name, state=state, usage=usage))
    result = {'agents': {name: dict(counts) for name, counts in groups.items()}}
    if details:
        result['tasks'] = rows
    return result


def main():
    parser = argparse.ArgumentParser(description='只读统计 Hub 日志中的 Token 用量')
    parser.add_argument('--data-dir', type=Path, default=os.getenv('AGENT_HUB_DATA_DIR',
                                                                  Path.home() / '.agent-hub'))
    parser.add_argument('--agent', help='仅统计指定执行器')
    parser.add_argument('--details', action='store_true', help='附逐任务明细')
    parser.add_argument('--json', action='store_true', help='输出 JSON')
    args = parser.parse_args()
    try:
        result = report(args.data_dir.expanduser(), args.agent, args.details)
    except (OSError, sqlite3.Error) as exc:
        parser.error(f'无法读取 Hub 数据库 ({exc})，请检查 --data-dir')
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    print('执行器\t覆盖/任务\t输入\t输出\t缓存读\t缓存写\t推理')
    for name, counts in result['agents'].items():
        print(name, f"{counts['covered']}/{counts['tasks']}",
              *(counts.get(k, '-') for k in COLUMNS), sep='\t')
    if not result['agents']:
        print('无匹配任务')
    if args.details:
        print('任务 ID\t执行器\t状态\t输入\t输出\t缓存读\t缓存写\t推理')
        for row in result['tasks']:
            print(row['id'], row['agent'], row['state'],
                  *((row['usage'] or {}).get(k, '-') for k in COLUMNS), sep='\t')
    print('仅统计可识别的记录。- 表示缺少数据。各列可能重叠，请勿相加或换算为订阅额度。')


if __name__ == '__main__':
    main()

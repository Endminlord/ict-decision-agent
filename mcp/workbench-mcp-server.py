#!/usr/bin/env python3
'''工作台 MCP 服务：通过标准 streamable-http 暴露工作台只读状态、Git 摘要与离线演示。'''
import json
import os
import re
import subprocess
import time
from pathlib import Path

from fastmcp import FastMCP

PROJECT = Path(os.environ.get('WORKBENCH_DIR', '/home/endmin/project-ict')).expanduser()
PORT = int(os.environ.get('PORT', '8791'))
HOST = os.environ.get('HOST', '127.0.0.1')
_STATUS_ID = re.compile(r'[0-9]+[.][0-9]+')
_STATUS_TITLE = '双击就能打开的桌面软件'

mcp = FastMCP('workbench')


def _status_bucket(cell: str) -> str:
    if cell.startswith('**✅') or cell.startswith('✅'):
        return 'done'
    if '🟨' in cell or '🚧' in cell:
        return 'partial'
    if '⬜' in cell:
        return 'todo'
    return 'unclassified'


def _count_status_rows(text: str) -> dict:
    counts = {'done': 0, 'partial': 0, 'todo': 0, 'unclassified': 0}
    rows = 0
    for line in text.splitlines():
        if not line.startswith('| '):
            continue
        parts = [cell.strip() for cell in line.strip().strip('|').split('|')]
        if len(parts) < 4:
            continue
        if not (_STATUS_ID.fullmatch(parts[0]) or parts[1] == _STATUS_TITLE):
            continue
        rows += 1
        counts[_status_bucket(parts[3])] += 1
    if rows == 0:
        raise ValueError('No recognized task-status rows found in TASK_PLAN_STATUS.md')
    counts['status_rows'] = rows
    return counts


def _tail(value, line_count: int = 3, char_limit: int = 800) -> list:
    if isinstance(value, bytes):
        value = value.decode('utf-8', errors='replace')
    if not value:
        return []
    return [line[-char_limit:] for line in str(value).strip().splitlines()[-line_count:]]


def _extract_json_object(text: str):
    decoder = json.JSONDecoder()
    candidates = []
    for start, char in enumerate(text):
        if char != '{':
            continue
        try:
            value, end = decoder.raw_decode(text, start)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(value, dict):
            candidates.append((end, value))
    return max(candidates, key=lambda item: item[0])[1] if candidates else None


@mcp.tool
def workbench_task_status() -> dict:
    '''Count only numbered task rows and the actual-status column in the status table.'''
    path = PROJECT / 'TASK_PLAN_STATUS.md'
    text = path.read_text(encoding='utf-8', errors='replace')
    st = path.stat()
    counts = _count_status_rows(text)
    return {
        'file': str(path),
        'bytes': st.st_size,
        'mtime': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(st.st_mtime)),
        **counts,
    }


@mcp.tool
def workbench_recent_commits(limit: int = 5) -> list:
    '''Return recent workbench commits; limit must be an integer from 1 through 20.'''
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 20:
        raise ValueError('limit must be an integer from 1 through 20')
    try:
        out = subprocess.run(
            ['git', '-C', str(PROJECT), 'log', f'-{limit}', '--oneline'],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=30,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError('git log timed out after 30 seconds') from exc
    except OSError as exc:
        raise RuntimeError(f'could not start git: {exc}') from exc
    if out.returncode != 0:
        detail = (out.stderr or out.stdout or 'git returned a non-zero status').strip()[-1000:]
        raise RuntimeError(f'git log failed (exit {out.returncode}): {detail}')
    return out.stdout.strip().splitlines()[:limit]


@mcp.tool
def workbench_run_demo() -> dict:
    '''Run the offline demo with structured output and bounded failure reporting.'''
    started = time.monotonic()
    try:
        out = subprocess.run(
            ['python3', 'run.py', '--demo', '--json'], cwd=str(PROJECT),
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=300,
        )
    except subprocess.TimeoutExpired as exc:
        return {
            'rc': None,
            'seconds': round(time.monotonic() - started, 2),
            'timed_out': True,
            'error': 'demo timed out after 300 seconds',
            'stdout_tail': _tail(exc.stdout),
            'stderr_tail': _tail(exc.stderr),
        }
    except OSError as exc:
        return {
            'rc': None,
            'seconds': round(time.monotonic() - started, 2),
            'timed_out': False,
            'error': f'could not start demo: {exc}',
            'stdout_tail': [],
            'stderr_tail': [],
        }

    result = {
        'rc': out.returncode,
        'seconds': round(time.monotonic() - started, 2),
        'timed_out': False,
        'stdout_tail': _tail(out.stdout),
        'stderr_tail': _tail(out.stderr),
    }
    data = _extract_json_object(out.stdout)
    if data is None:
        result['parse_error'] = 'no JSON object found in demo stdout'
    else:
        for key in ('model_calls', 'model_mode', 'domains', 'stored', 'memory_recorded'):
            if key in data:
                result[key] = data[key]
    return result


if __name__ == '__main__':
    mcp.run(transport='http', host=HOST, port=PORT, path='/mcp')

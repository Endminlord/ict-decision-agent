import importlib.util
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / 'workbench-mcp-server.py'
spec = importlib.util.spec_from_file_location('workbench_mcp_server', SOURCE)
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)


class StatusCountingTests(unittest.TestCase):
    def test_counts_only_task_rows_and_actual_status_column(self):
        text = '''Legend: ✅ done, 🟨 partial, ⬜ todo
Narrative contains ✅ and ⬜ but is not a task row.
| ID | Task | Target | Actual | Evidence |
| --- | --- | --- | --- | --- |
| 1.1 | alpha | planned | ✅ | notes mention ⬜ |
| 1.2 | beta | planned | 🚧 partial | notes mention ✅ |
| 1.3 | gamma | planned | ⬜ todo | notes mention 🟨 |
| summary | not counted | target | ⬜ | — |
| legacy | 双击就能打开的桌面软件 | target | **✅ shipped** | details |
'''
        counts = server._count_status_rows(text)
        self.assertEqual(counts, {'done': 2, 'partial': 1, 'todo': 1, 'unclassified': 0, 'status_rows': 4})

    def test_rejects_document_without_recognized_task_rows(self):
        with self.assertRaises(ValueError):
            server._count_status_rows('just prose with ✅ symbols')


class GitToolTests(unittest.TestCase):
    def test_rejects_invalid_limit_instead_of_silently_clamping(self):
        for value in (0, 21, True, 2.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                server.workbench_recent_commits.fn(value)

    def test_reports_git_failure(self):
        failed = subprocess.CompletedProcess(args=[], returncode=128, stdout='', stderr='not a repository')
        with patch.object(server.subprocess, 'run', return_value=failed):
            with self.assertRaisesRegex(RuntimeError, 'git log failed'):
                server.workbench_recent_commits.fn(5)

    def test_returns_limited_commits(self):
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout='a first\nb second\nc third\n', stderr='')
        with patch.object(server.subprocess, 'run', return_value=completed) as run:
            self.assertEqual(server.workbench_recent_commits.fn(2), ['a first', 'b second'])
            self.assertEqual(run.call_args.kwargs['timeout'], 30)


class DemoToolTests(unittest.TestCase):
    def test_parses_structured_output_after_logs(self):
        output = 'demo started\nnoise {not json}\n' + json.dumps({'model_calls': 2, 'model_mode': 'offline', 'domains': ['code']}) + '\n'
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout=output, stderr='')
        with patch.object(server.subprocess, 'run', return_value=completed) as run:
            result = server.workbench_run_demo.fn()
        self.assertEqual(result['model_calls'], 2)
        self.assertEqual(result['model_mode'], 'offline')
        self.assertFalse(result['timed_out'])
        self.assertIn('--json', run.call_args.args[0])

    def test_reports_timeout_and_partial_output(self):
        timeout = subprocess.TimeoutExpired(cmd='demo', timeout=300, output='partial output', stderr=b'warning')
        with patch.object(server.subprocess, 'run', side_effect=timeout):
            result = server.workbench_run_demo.fn()
        self.assertTrue(result['timed_out'])
        self.assertIsNone(result['rc'])
        self.assertEqual(result['stdout_tail'], ['partial output'])
        self.assertEqual(result['stderr_tail'], ['warning'])

    def test_reports_non_json_output_without_crashing(self):
        completed = subprocess.CompletedProcess(args=[], returncode=1, stdout='plain failure', stderr='bad')
        with patch.object(server.subprocess, 'run', return_value=completed):
            result = server.workbench_run_demo.fn()
        self.assertEqual(result['rc'], 1)
        self.assertEqual(result['parse_error'], 'no JSON object found in demo stdout')


if __name__ == '__main__':
    unittest.main()

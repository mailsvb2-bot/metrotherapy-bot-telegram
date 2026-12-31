from __future__ import annotations

import copy
import subprocess
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from scripts import e2e_release_gate as gate
from scripts import recover_live_release_queue as queue


class LiveQueueRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.git('init', '-b', 'main')
        self.git('config', 'user.email', 'test@example.test')
        self.git('config', 'user.name', 'test')
        self.material_old = self.commit('old material', 'old')
        self.audit = self.commit('[deploy-failure-result] old', None)
        self.false_audit = self.commit('[deploy-failure-result] changes code', 'new')
        self.candidate = self.commit('new material', 'newer')
        self.tip = self.commit('[deploy-failure-result] current', None)
        self.workflow = 'live-messenger-e2e.yml'
        self.group = 'live-messenger-candidate-v1'
        self.current_id = 100
        self.old_ids = [10, 11, 12, 13, 14, 15, 16]
        self.runs = {10: self.make_run(10, self.audit, 'queued'), 11: self.make_run(11, self.audit, 'pending', 'schedule'),
                     12: self.make_run(12, self.audit, 'in_progress'), 13: self.make_run(13, self.material_old, 'pending'),
                     14: self.make_run(14, self.false_audit, 'pending'), 15: self.make_run(15, self.audit, 'queued'),
                     16: self.make_run(16, self.audit, 'queued'), 100: self.make_run(100, self.candidate, 'pending')}
        self.jobs = {10: [self.job(10, self.audit)], 11: [], 12: [self.job(12, self.audit)], 13: [], 14: [],
                     15: [self.job(15, self.audit, runner=42)], 16: [self.job(16, self.audit, steps=[{'name':'Checkout'}])], 100: []}
        self.cancelled = []
        self.calls = []
        self.main_ref = self.tip
        self.fail_group = False
        self.assigned_on_recheck = False
        self.old_checks = 0

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.root), *args], text=True, stderr=subprocess.DEVNULL).strip()

    def commit(self, message, data):
        if data is not None:
            (self.root / 'file').write_text(data)
            self.git('add', 'file')
        self.git('commit', '--allow-empty', '-m', message)
        return self.git('rev-parse', 'HEAD')

    def make_run(self, run_id, sha, status, event='push'):
        return dict(id=run_id, head_sha=sha, status=status, event=event, head_branch='main',
                    path='.github/workflows/'+self.workflow, head_repository={'full_name': gate.REPO}, run_attempt=1)

    def job(self, run_id, sha, runner=0, steps=None):
        return dict(run_id=run_id, head_sha=sha, status='queued', conclusion=None, runner_id=runner,
                    runner_name='active' if runner else '', steps=steps or [])

    def fetch(self, path):
        self.calls.append(path)
        route = urlsplit(path).path
        if route.endswith('/git/ref/heads/main'):
            return {'ref':'refs/heads/main','object':{'type':'commit','sha':self.main_ref}}
        if 'workflows/mobile-device-live-e2e.yml/runs' in route:
            return {'total_count':0,'workflow_runs':[]}
        if 'workflows/' in route:
            return {'total_count':1,'workflow_runs':[copy.deepcopy(self.runs[self.current_id])]}
        if '/concurrency_groups/' in route:
            ids = [i for i in self.old_ids if i not in self.cancelled] + [self.current_id]
            return {'group_name':self.group,'total_count':len(ids)+int(self.fail_group),
                    'group_members':[{'run_id':i} for i in ids]}
        if route.endswith('/jobs'):
            rid = int(route.split('/')[-2]); jobs=copy.deepcopy(self.jobs[rid])
            if rid == 10:
                self.old_checks += 1
                if self.assigned_on_recheck and self.old_checks > 1:
                    jobs[0]['runner_id']=42
            return {'total_count': len(jobs), 'jobs':jobs}
        if '/runs/' in route:
            return copy.deepcopy(self.runs[int(route.split('/')[-1])])
        raise AssertionError(path)

    def test_only_old_never_started_audit_and_material_jobs_are_cancelled(self):
        self.assertEqual(queue.recover(self.tip,self.root,fetch=self.fetch,cancel=self.cancelled.append),
                         [(self.workflow,10),(self.workflow,11),(self.workflow,13),(self.workflow,14)])
        self.assertEqual(self.cancelled,[10,11,13,14])

    def test_dry_run_never_cancels(self):
        self.assertEqual(queue.recover(self.tip,self.root,fetch=self.fetch), [(self.workflow,10),(self.workflow,11),(self.workflow,13),(self.workflow,14)])
        self.assertEqual(self.cancelled,[])

    def test_no_current_material_push_means_no_queue_access(self):
        self.runs[self.current_id]['head_sha']=self.tip
        self.assertEqual(queue.recover(self.tip,self.root,fetch=self.fetch,cancel=self.cancelled.append),[])
        self.assertFalse(any('concurrency_groups' in p for p in self.calls))

    def test_never_cancels_a_runner_assigned_after_initial_read(self):
        self.assigned_on_recheck=True
        self.assertEqual(queue.recover(self.tip,self.root,fetch=self.fetch,cancel=self.cancelled.append),[(self.workflow,11),(self.workflow,13),(self.workflow,14)])

    def test_fail_closed_if_main_advanced_or_group_incomplete(self):
        self.main_ref='0'*40
        with self.assertRaisesRegex(gate.LiveReleaseBlocked,'recovery_main_advanced'):
            queue.recover(self.tip,self.root,fetch=self.fetch,cancel=self.cancelled.append)
        self.main_ref=self.tip; self.fail_group=True
        with self.assertRaisesRegex(gate.LiveReleaseBlocked,'queue_members_incomplete'):
            queue.recover(self.tip,self.root,fetch=self.fetch,cancel=self.cancelled.append)
        self.assertEqual(self.cancelled,[])

    def test_preserves_current_run_when_mislabeled_as_old(self):
        self.old_ids.append(100)
        with self.assertRaisesRegex(gate.LiveReleaseBlocked,'queue_current_member_missing'):
            queue.recover(self.tip,self.root,fetch=self.fetch,cancel=self.cancelled.append)
        self.assertEqual(self.cancelled,[])

    def test_cancel_requires_dedicated_token_before_any_post(self):
        from unittest.mock import patch

        with patch.dict("os.environ", {"METRO_GITHUB_QUEUE_TOKEN": ""}, clear=False), \
                patch.object(queue.urllib.request, "build_opener") as transport:
            with self.assertRaisesRegex(gate.LiveReleaseBlocked, "queue_actions_token_required"):
                queue._cancel(10)
            transport.assert_not_called()

    def test_safe_queue_http_diagnostic_retains_phase_without_provider_data(self):
        import io
        import urllib.error
        from unittest.mock import patch

        path = queue._ROOT + "/actions/concurrency_groups/test?ahead_of_run=100"
        err = urllib.error.HTTPError("https://api.github.com/secret-query", 403,
                                     "secret-provider-message", {}, io.BytesIO(b"secret-body"))
        with patch.object(queue.urllib.request, "build_opener") as transport:
            transport.return_value.open.side_effect = err
            with self.assertRaises(gate.LiveReleaseBlocked) as caught:
                queue._get(path)
            self.assertEqual(str(caught.exception), "queue_api_unavailable phase=queue_order http_status=403")
            self.assertNotIn("secret", str(caught.exception))
            self.assertEqual(transport.return_value.open.call_count, 1)

    def test_safe_queue_transport_diagnostic_retains_phase_without_retry(self):
        from unittest.mock import patch

        path = queue._ROOT + "/actions/runs/10/jobs?per_page=100"
        with patch.object(queue.urllib.request, "build_opener") as transport:
            transport.return_value.open.side_effect = OSError("private host details")
            with self.assertRaises(gate.LiveReleaseBlocked) as caught:
                queue._get(path)
            self.assertEqual(str(caught.exception), "queue_api_unavailable phase=run_jobs")
            self.assertEqual(transport.return_value.open.call_count, 1)

    def test_fork_and_wrong_workflow_cannot_be_cancelled(self):
        self.runs[10]["head_repository"]["full_name"] = "fork/metrotherapy"
        self.runs[11]["path"] = ".github/workflows/CI.yml"
        self.assertEqual(queue.recover(self.tip, self.root, fetch=self.fetch, cancel=self.cancelled.append), [(self.workflow,13),(self.workflow,14)])

    def test_keeps_a_newer_material_even_if_same_tree_audit_subject(self):
        self.runs[10]["head_sha"] = self.tip
        self.jobs[10] = [self.job(10, self.tip)]
        self.assertEqual(queue.recover(self.tip, self.root, fetch=self.fetch, cancel=self.cancelled.append), [(self.workflow, 11), (self.workflow, 13), (self.workflow, 14)])

    def test_exact_old_material_job_waiting_without_runner_is_released(self):
        self.runs[13]["status"] = "queued"
        self.jobs[13] = [self.job(13, self.material_old)]
        reports = []
        selected = queue.recover(self.tip, self.root, fetch=self.fetch, cancel=self.cancelled.append, report=reports.append)
        self.assertIn((self.workflow, 13), selected)
        self.assertIn(13, self.cancelled)
        self.assertTrue(any("run_id=13 classification=superseded_material" in line for line in reports))
        self.assertTrue(any("run_id=12 classification=protected" in line for line in reports))

    def test_material_rerun_or_assigned_runner_is_protected(self):
        self.runs[13]["run_attempt"] = 2
        self.runs[14]["status"] = "queued"
        self.jobs[14] = [self.job(14, self.false_audit, runner=42)]
        selected = queue.recover(self.tip, self.root, fetch=self.fetch, cancel=self.cancelled.append)
        self.assertEqual(selected, [(self.workflow, 10), (self.workflow, 11)])

    def test_material_manual_dispatch_or_completed_step_is_protected(self):
        self.runs[13]["event"] = "workflow_dispatch"
        self.runs[14]["status"] = "queued"
        self.jobs[14] = [self.job(14, self.false_audit, steps=[{"name": "Checkout"}])]
        self.assertEqual(queue.recover(self.tip, self.root, fetch=self.fetch, cancel=self.cancelled.append),
                         [(self.workflow, 10), (self.workflow, 11)])

    def test_gate_workflow_keeps_exact_release_proof(self):
        workflow = (Path(__file__).resolve().parents[1]/'.github/workflows/production-deploy-recovery.yml').read_text()
        self.assertIn('actions: write',workflow)
        self.assertIn('python3 -m scripts.recover_live_release_queue',workflow)
        self.assertIn('python scripts/e2e_release_gate.py --sha "$candidate" --expected-main-tip "$MAIN_TIP"',workflow)
        self.assertIn('persist-credentials: false',workflow)


if __name__ == '__main__':
    unittest.main()

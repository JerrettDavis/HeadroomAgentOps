import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agentops.automation import AutoReview
from agentops.launch import Launcher
from agentops.cli import DEFAULTS
from agentops.evidence import Evidence


class AutomationTests(unittest.TestCase):
    def test_compact_status_preserves_summary_without_bulk_history(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, _ = self.setup_auto(directory)
            attention = [{'state': 'review_reused'} for _ in range(120)] + [
                {'state': 'review_followup_required'}, {'state': 'retry_wait'}, {}]
            auto.data.update(review_notes={'2': {'reason': 'retained history'}},
                             attention=attention, eligible=7, last_poll=123)
            auto.error = 'retained error'
            full = auto.status()
            compact = auto.status(compact=True)
            self.assertEqual(compact, {**{k: v for k, v in full.items()
                                         if k not in ('review_notes', 'attention')},
                                       'attention_counts': {'holds': 3, 'reused': 120}})
            self.assertEqual(full['attention'], attention)
            self.assertEqual(auto.status(), full)

    def cached_unchanged_head(self, directory, approval=False):
        from agentops.model import digest
        auto, launcher = self.setup_auto(directory)
        evidence = Evidence(Path(directory) / 'evidence')
        previous = {'number': 2, 'head_sha': 'a', 'base_ref': 'main', 'base_sha': 'base',
                    'head_repo': 'o/r', 'updated_at': 'old', 'files': [], 'comments': []}
        body = 'Saved review; qualification remains held.'
        current = {**previous, 'updated_at': 'new', 'comments': [{'id': 1, 'body': body}]}
        proof = {'number': 2, 'head_sha': 'a', 'reviewed_pr_evidence': evidence.put(previous),
                 'own_discussion_entries': [{'kind': 'comment', 'id': 1, 'body_hash': digest(body)}],
                 'actions': [{'kind': 'review', 'event': 'APPROVE' if approval else 'COMMENT'}]}
        prior = [{'id': 'source', 'created': 1, 'state': 'needs_followup', 'head_sha': 'a',
                  'main_sha': 'old-main', 'result': {**proof, 'evidence_record': evidence.put(proof)}}]
        launcher.github.pull.return_value = current
        launcher.github.review_threads.return_value = []
        self.assertFalse(auto.material_update(current, prior, 'old-main')['material'])
        return auto, launcher, evidence, current, prior

    def test_source_receipt_is_rebound_without_discussion_fetch_after_main_only_update(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher, evidence, current, prior = self.cached_unchanged_head(directory)
            decision = auto.material_update(current, prior, 'new-main')
            self.assertFalse(decision['material'])
            self.assertEqual(decision['main_sha'], 'new-main')
            self.assertEqual(evidence.get(decision['current_inventory']['sha256']), current)
            self.assertEqual(auto.data['review_notes']['2']['main_sha'], 'new-main')
            launcher.github.pull.assert_called_once_with(2, discussion_only=True)

    def test_main_only_source_receipt_cannot_hide_unpublished_approval_without_proof_main(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher, evidence, current, prior = self.cached_unchanged_head(directory, approval=True)
            decision = auto.material_update(current, prior, 'new-main')
            self.assertTrue(decision['material'])
            self.assertEqual(decision['reason'], 'unpublished_approval_requires_qualification')

    def test_main_only_source_receipt_cannot_hide_newer_local_analysis(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher, evidence, current, prior = self.cached_unchanged_head(directory)
            proof = {key: value for key, value in prior[0]['result'].items() if key != 'evidence_record'}
            proof['findings'] = [{'severity': 'important', 'description': 'New local evidence'}]
            prior.append({**prior[0], 'id': 'newer', 'created': 2,
                          'result': {**proof, 'evidence_record': evidence.put(proof)}})
            decision = auto.material_update(current, prior, 'new-main')
            self.assertEqual(decision['source_job'], 'newer')

    def test_main_only_source_receipt_cannot_hide_changed_thread_state(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher, evidence, current, prior = self.cached_unchanged_head(directory)
            launcher.github.review_threads.return_value = [{'id': 'new-devin-thread', 'isResolved': False,
                'comments': [{'author': {'login': 'devin-ai-integration'}}]}]
            decision = auto.material_update(current, prior, 'new-main')
            self.assertTrue(decision['material'])
            self.assertEqual(decision['reason'], 'review_context_changed')

    def test_own_qualification_comment_does_not_requeue_an_unpublished_approval(self):
        from agentops.model import digest
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            evidence = Evidence(Path(directory) / 'evidence')
            previous = {'number':2,'head_sha':'a','base_ref':'main','base_sha':'base',
                        'head_repo':'o/r','updated_at':'old','files':[],'comments':[]}
            body = 'Approval remains pending CI qualification.'
            own = {'kind':'comment','id':1,'body_hash':digest(body)}
            proof = {'number':2,'head_sha':'a','main_sha':'m'*40,
                     'reviewed_pr_evidence':evidence.put(previous),'own_discussion_entries':[own],
                     'actions':[{'kind':'review','event':'APPROVE'}],
                     'publication':{'sent':[{'id':1}]}}
            prior = [{'id':'analysis','head_sha':'a','main_sha':'m'*40,'state':'needs_followup',
                      'result':{**proof,'evidence_record':evidence.put(proof)}}]
            current = {**previous,'updated_at':'new','comments':[{'id':1,'body':body}]}
            launcher.github.pull.return_value = current
            decision = auto.material_update(current,prior,'m'*40)
            self.assertFalse(decision['material'])
            self.assertEqual(decision['reason'],'unchanged_reviewed_head')
            self.assertFalse(auto.material_update(current,prior,'m'*40)['material'])
            launcher.github.pull.assert_called_once_with(2,discussion_only=True)

    def test_slow_inventory_does_not_duplicate_a_review_queued_during_poll(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'new_prs': True})
            auto.data.update(initialized=True, seen={})
            launcher.github.snapshot.return_value = self.snapshot((2, 'a', False, 'user'))
            launcher.ledger.jobs.side_effect = [[], [{'repo':'o/r','number':2,'head_sha':'a',
                'main_sha':'m'*40,'state':'queued','stale':False,'run_id':'manual'}]]
            launcher.ledger.get_run.return_value = {'stopped':False,'config':{}}
            auto.tick()
            launcher.launch.assert_not_called()
            self.assertEqual(auto.status()['eligible'], 0)

    def test_context_only_read_cannot_supply_changed_head_file_coverage(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            evidence = Evidence(Path(directory) / 'evidence')
            previous = {'number': 2, 'head_sha': 'old', 'base_ref': 'main', 'head_repo': 'o/fork',
                        'updated_at': 'old', 'body': 'same',
                        'files': [{'filename': 'a.py', 'status': 'modified',
                                   'patch': '@@ -1 +1 @@\n-a()\n+b()'}]}
            proof = {'number': 2, 'head_sha': 'old', 'reviewed_pr_evidence': evidence.put(previous)}
            prior = [{'id': 'analysis', 'state': 'stale', 'head_sha': 'old',
                      'result': {'evidence_record': evidence.put(proof)}}]
            current = {**previous, 'head_sha': 'new', 'updated_at': 'new'}
            context = {k:v for k,v in current.items() if k != 'files'}
            launcher.github.pull.side_effect = [context, current]
            decision = auto.material_update(current, prior, 'm' * 40)
            self.assertFalse(decision['material'])
            self.assertEqual(launcher.github.pull.call_count, 2)
            self.assertEqual(launcher.github.pull.call_args_list[0].kwargs, {'discussion_only': True})
            self.assertEqual(launcher.github.pull.call_args_list[1].kwargs, {})

    def test_main_invalidated_unstarted_job_keeps_current_head_eligible(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'updated_prs': True})
            auto.data.update(initialized=True, seen={'2': {'head': 'a', 'pending': None}})
            launcher.github.snapshot.return_value = self.snapshot((2, 'a', False, 'user'))
            launcher.github.snapshot.return_value['prs'][0]['review_decision'] = 'CHANGES_REQUESTED'
            launcher.ledger.jobs.return_value = [{'repo':'o/r','number':2,'head_sha':'a',
                'main_sha':'old-main','state':'stale','stale':True,'run_id':'invalidated','result':None}]
            launcher.ledger.get_run.return_value = {'stopped':False,'config':{}}
            auto.tick()
            launcher.launch.assert_called_once()

    def test_equivalent_update_cannot_hide_an_unpublished_approval(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            evidence = Evidence(Path(directory) / 'evidence')
            previous = {'number': 2, 'head_sha': 'old', 'files': []}
            proof = {'number': 2, 'head_sha': 'old', 'reviewed_pr_evidence': evidence.put(previous),
                     'actions': [{'kind': 'review', 'event': 'APPROVE', 'body': 'Validated.'}]}
            prior = [{'id': 'analysis', 'state': 'stale', 'head_sha': 'old',
                      'result': {'evidence_record': evidence.put(proof)}}]
            launcher.github.pull.return_value = {**previous, 'head_sha': 'new'}
            decision = auto.material_update({'number': 2, 'head_sha': 'new'}, prior, 'm' * 40)
            self.assertTrue(decision['material'])
            self.assertEqual(decision['reason'], 'unpublished_approval_requires_qualification')

    def test_new_proof_on_unchanged_head_requires_review(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            evidence = Evidence(Path(directory) / 'evidence')
            previous = {'number': 2, 'head_sha': 'a', 'base_ref': 'main',
                        'head_repo': 'o/fork', 'updated_at': 'old', 'body': 'Proof missing', 'files': []}
            proof = {'number': 2, 'head_sha': 'a', 'main_sha': 'm' * 40,
                     'actions': [{'kind': 'review', 'event': 'APPROVE'}],
                     'reviewed_pr_evidence': evidence.put(previous)}
            prior = [{'id': 'analysis', 'state': 'stale', 'head_sha': 'a',
                      'result': {'evidence_record': evidence.put(proof)}}]
            current = {**previous, 'updated_at': 'new', 'body': 'Live behavior proof attached'}
            launcher.github.pull.return_value = current
            decision = auto.material_update(current, prior, 'm' * 40)
            self.assertTrue(decision['material'])
            self.assertEqual(decision['reason'], 'review_context_changed')
            launcher.github.pull.assert_called_once_with(2, discussion_only=True)

    def test_completed_changes_request_does_not_hide_new_proof(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'updated_prs': True})
            auto.data.update(initialized=True, seen={'2': {'head': 'a', 'pending': None, 'updated_at': 'old'}})
            snap = self.snapshot((2, 'a', False, 'user'))
            snap['prs'][0].update(updated_at='new', review_decision='CHANGES_REQUESTED')
            launcher.github.snapshot.return_value = snap
            launcher.ledger.jobs.return_value = [{'id': 'analysis', 'repo': 'o/r', 'number': 2,
                'head_sha': 'a', 'main_sha': 'm' * 40, 'state': 'needs_followup', 'stale': False,
                'run_id': 'prior', 'result': {}}]
            auto.material_update = Mock(return_value={'material': True, 'reason': 'review_context_changed'})
            auto.tick()
            launcher.launch.assert_called_once()

    def test_proof_update_is_queued_while_another_run_is_busy(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'updated_prs': True})
            auto.data.update(initialized=True, seen={'2': {'head': 'a', 'pending': None, 'updated_at': 'old'}})
            snap = self.snapshot((2, 'a', False, 'user'))
            snap['prs'][0].update(updated_at='new', review_decision='CHANGES_REQUESTED')
            launcher.github.snapshot.return_value = snap
            launcher.ledger.jobs.return_value = [{'id': 'analysis', 'repo': 'o/r', 'number': 2,
                'head_sha': 'a', 'main_sha': 'm' * 40, 'state': 'needs_followup', 'stale': False,
                'run_id': 'prior', 'result': {}}]
            auto.material_update = Mock(return_value={'material': True, 'reason': 'review_context_changed'})
            launcher.status.return_value = {'other': {'running': True}}
            auto.tick()
            launcher.launch.assert_called_once()
            launcher.status.return_value = {}
            auto.tick()
            launcher.launch.assert_called_once()

    def test_proof_added_during_active_review_is_revisited_after_completion(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'updated_prs': True})
            auto.data.update(initialized=True, seen={'2': {'head': 'a', 'pending': None, 'updated_at': 'old'}})
            snap = self.snapshot((2, 'a', False, 'user'))
            snap['prs'][0].update(updated_at='new', review_decision='CHANGES_REQUESTED')
            launcher.github.snapshot.return_value = snap
            job = {'id': 'analysis', 'repo': 'o/r', 'number': 2,
                   'head_sha': 'a', 'main_sha': 'm' * 40, 'state': 'running', 'stale': False,
                   'run_id': 'prior', 'result': {}}
            launcher.ledger.jobs.return_value = [job]
            launcher.ledger.get_run.return_value = {'stopped': False, 'config': {}}
            auto.material_update = Mock(return_value={'material': True, 'reason': 'review_context_changed'})
            auto.tick()
            launcher.launch.assert_not_called()
            job['state'] = 'needs_followup'
            auto.tick()
            launcher.launch.assert_called_once()

    def test_equivalent_head_update_skips_worker_and_persists_notes(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'updated_prs': True})
            source = {'number': 1, 'head_sha': 'old', 'base_sha': 'base',
                      'files': [{'filename': 'a.py', 'status': 'modified',
                                 'patch': '@@ -1 +1 @@\n-a()\n+b()'}]}
            evidence = Evidence(Path(directory) / 'evidence')
            proof = {'number': 1, 'head_sha': 'old',
                     'reviewed_pr_evidence': evidence.put(source)}
            launcher.ledger.jobs.return_value = [{'id': 'prior', 'repo': 'o/r',
                'number': 1, 'head_sha': 'old', 'state': 'stale',
                'result': {'evidence_record': evidence.put(proof)}}]
            launcher.github.snapshot.return_value = self.snapshot((1, 'old', False, 'user'))
            auto.tick()
            launcher.github.snapshot.return_value = self.snapshot((1, 'new', False, 'user'))
            launcher.github.pull.return_value = {**source, 'head_sha': 'new'}
            auto.tick()
            launcher.launch.assert_not_called()
            notes = auto.status()['review_notes']['1']
            self.assertEqual(notes['reason'], 'equivalent_contribution')
            self.assertEqual(notes['source_job'], 'prior')
            self.assertEqual(AutoReview(launcher).status()['review_notes']['1'], notes)
            launcher.github.pull.return_value = {**source, 'head_sha': 'new',
                'files': [{**source['files'][0], 'patch': '@@ -8 +8 @@\n-a()\n+b()'}]}
            launcher.github.review_base_content.side_effect = lambda value, file: (
                'a()\n' if value['head_sha'] == 'old' else 'header\n' * 7 + 'a()\n')
            decision = auto.material_update(launcher.github.snapshot.return_value['prs'][0],
                                           launcher.ledger.jobs.return_value, 'm' * 40)
            self.assertFalse(decision['material'])
            launcher.github.pull.return_value = {**source, 'head_sha': 'new', 'base_ref': 'release'}
            decision = auto.material_update(launcher.github.snapshot.return_value['prs'][0],
                                           launcher.ledger.jobs.return_value, 'm' * 40)
            self.assertTrue(decision['material'])

    def test_material_update_still_launches(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'updated_prs': True})
            launcher.github.snapshot.return_value = self.snapshot((1, 'old', False, 'user'))
            auto.tick()
            launcher.github.snapshot.return_value = self.snapshot((1, 'new', False, 'user'))
            auto.tick()
            launcher.launch.assert_called_once()

    def test_published_changes_request_rechecks_updated_head_after_inventory_reset(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'updated_prs': True})
            snapshot = self.snapshot((2, 'old', False, 'user'))
            snapshot['prs'][0]['review_decision'] = 'CHANGES_REQUESTED'
            launcher.github.snapshot.return_value = snapshot
            prior = {'id': 'review', 'repo': 'o/r', 'number': 2, 'head_sha': 'old',
                     'main_sha': snapshot['main_sha'], 'state': 'needs_followup',
                     'result': {'publication': {'decision': 'REQUEST_CHANGES'}}}
            launcher.ledger.jobs.return_value = [prior]
            auto.material_update = Mock(return_value={'material': False})
            auto.tick()
            launcher.launch.assert_not_called()

            auto.data['seen'] = {}
            snapshot['prs'][0]['head_sha'] = 'new'
            auto.tick()
            launcher.launch.assert_called_once()
            auto.material_update.assert_not_called()

            launcher.ledger.jobs.return_value = [prior, {**prior, 'id': 'queued',
                'head_sha': 'new', 'state': 'queued', 'result': None}]
            auto.tick()
            launcher.launch.assert_called_once()

    def test_slow_reconciliation_does_not_block_inventory_or_new_pr_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'new_prs': True})
            launcher.github.snapshot.return_value = self.snapshot()
            entered, release = threading.Event(), threading.Event()
            def slow_refresh(*args, **kwargs):
                entered.set()
                release.wait(5)
                return {'errors': [], 'resume_runs': []}
            launcher.refresh_reviews.side_effect = slow_refresh
            try:
                auto.tick(background=True)
                self.assertTrue(entered.wait(1))
                self.assertIsNotNone(auto.status()['last_poll'])
                launcher.github.snapshot.return_value = self.snapshot((2, 'a', False, 'user'))
                auto.tick(background=True)
                launcher.launch.assert_called_once()
                self.assertTrue(auto.status()['reconciling'])
            finally:
                release.set()
                auto.refresh_thread.join(5)

    def test_review_refresh_is_periodic_and_runs_before_new_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'new_prs': True})
            launcher.github.snapshot.return_value = self.snapshot()
            launcher.refresh_reviews.return_value = {'errors': [], 'resume_runs': ['existing']}
            launcher.resume_reviews.return_value = []
            with patch('agentops.automation.time.time', return_value=1000):
                auto.tick()
                auto.tick()
            launcher.refresh_reviews.assert_called_once()
            launcher.resume_reviews.assert_called_once_with(['existing'], non_draft_only=True)
            with patch('agentops.automation.time.time', return_value=1301):
                auto.tick()
            self.assertEqual(launcher.refresh_reviews.call_count, 2)

    def test_failed_exact_revision_backs_off_without_blocking_new_heads_or_other_prs(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'new_prs': True, 'updated_prs': True})
            launcher.github.snapshot.return_value = self.snapshot((2, 'a', False, 'user'), (3, 'b', False, 'user'))
            for pr in launcher.github.snapshot.return_value['prs']:
                pr['review_decision'] = 'REVIEW_REQUIRED'
            launcher.ledger.jobs.return_value = [{'repo': 'o/r', 'number': 2, 'head_sha': 'a',
                'main_sha': 'm'*40, 'state': 'failed', 'created': 990, 'result': {'reason': 'Invalid worker result'}}]
            with patch('agentops.automation.time.time', return_value=1000):
                auto.tick()
            self.assertEqual(launcher.preview.call_args.args[0]['prs'], '3')
            self.assertEqual(auto.status()['attention'][0]['state'], 'retry_wait')
            launcher.launch.reset_mock()
            launcher.preview.reset_mock()
            launcher.github.snapshot.return_value['prs'] = launcher.github.snapshot.return_value['prs'][:1]
            with patch('agentops.automation.time.time', return_value=1400):
                auto.tick()
            launcher.launch.assert_called_once()
            launcher.launch.reset_mock()
            launcher.github.snapshot.return_value['prs'][0]['head_sha'] = 'changed'
            with patch('agentops.automation.time.time', return_value=1001):
                auto.tick()
            launcher.launch.assert_called_once()

    def setup_auto(self, directory):
        launcher = Mock()
        launcher.root = Path(directory)
        launcher.config = {'repo': 'o/r', 'exclude_authors': ['owner']}
        launcher.status.return_value = {}
        launcher.ledger.jobs.return_value = []
        launcher.refresh_reviews.return_value = {'errors': []}
        launcher.preview.side_effect = lambda request: {'preview_id': 'receipt', 'prs': [
            p for p in launcher.github.snapshot.return_value['prs']
            if str(p['number']) in request['prs'].split()]}
        launcher.launch.return_value = {'run_id': 'run', 'selected': [2]}
        return AutoReview(launcher), launcher

    def snapshot(self, *prs, complete=True):
        return {'repo': 'o/r', 'main_sha': 'm'*40, 'complete': complete, 'prs': [
            {'number': n, 'head_sha': head, 'draft': draft, 'author': author,
             'title': f'PR {n}', 'updated_at': '2026-11-13'}
            for n, head, draft, author in prs]}

    def test_requested_review_backlog_is_dispatched_without_required_decision(self):
        for initialized in (False, True):
            with self.subTest(initialized=initialized), tempfile.TemporaryDirectory() as directory:
                auto, launcher = self.setup_auto(directory)
                auto.configure({'new_prs': True})
                snapshot = self.snapshot((2, 'a', False, 'user'))
                snapshot['prs'][0].update(review_decision=None, review_request_count=1)
                if initialized:
                    auto.data.update(initialized=True, seen={'2': {'head': 'a', 'pending': None,
                        'updated_at': snapshot['prs'][0]['updated_at']}})
                launcher.github.snapshot.return_value = snapshot
                auto.tick()
                launcher.launch.assert_called_once()

    def test_approved_requested_review_backlog_does_not_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'new_prs': True})
            snapshot = self.snapshot((2, 'a', False, 'user'))
            snapshot['prs'][0].update(review_decision='APPROVED', review_request_count=1)
            launcher.github.snapshot.return_value = snapshot
            auto.tick()
            launcher.launch.assert_not_called()

    def test_required_review_reuse_keeps_unresolved_hold_visible(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'updated_prs': True})
            snapshot = self.snapshot((2, 'a', False, 'user'))
            snapshot['prs'][0]['review_decision'] = 'REVIEW_REQUIRED'
            launcher.github.snapshot.return_value = snapshot
            launcher.ledger.jobs.return_value = [{'id': 'analysis', 'repo': 'o/r', 'number': 2,
                'head_sha': 'a', 'main_sha': 'old-main', 'state': 'needs_followup', 'stale': False,
                'run_id': 'prior', 'result': {'outcome': 'held', 'qualification_limits': ['Repair needed']}}]
            launcher.ledger.get_run.return_value = {'stopped': False, 'config': {}}
            auto.material_update = Mock(return_value={'material': False, 'reason': 'unchanged_reviewed_head',
                                                     'source_job': 'analysis'})
            auto.tick()
            hold = auto.status()['attention'][0]
            self.assertEqual(hold['state'], 'review_followup_required')
            self.assertEqual(hold['reasons'], ['Repair needed'])
            launcher.launch.assert_not_called()

    def test_new_updated_draft_and_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'new_prs': True, 'updated_prs': False, 'non_draft_only': True})
            launcher.github.snapshot.return_value = self.snapshot((1, 'a', False, 'user'))
            auto.tick()
            launcher.launch.assert_not_called()
            launcher.github.snapshot.return_value = self.snapshot(
                (1, 'b', False, 'user'), (2, 'c', True, 'user'), (3, 'd', False, 'OWNER'))
            auto.tick()
            launcher.launch.assert_not_called()
            launcher.github.snapshot.return_value['prs'][1]['draft'] = False
            auto.tick()
            self.assertEqual(launcher.preview.call_args.args[0], {
                'source': 'batch', 'prs': '2', 'non_draft_only': True, 'require_decision': True})
            launcher.launch.assert_called_once()
            restarted = AutoReview(launcher)
            restarted.tick()
            launcher.launch.assert_called_once()
            self.assertTrue(restarted.status()['settings']['new_prs'])

    def test_updates_ignore_comments_and_incomplete_inventory(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'new_prs': False, 'updated_prs': True, 'non_draft_only': False})
            launcher.github.snapshot.return_value = self.snapshot((1, 'a', False, 'user'))
            auto.tick()
            auto.tick()
            launcher.launch.assert_not_called()
            launcher.github.snapshot.return_value = self.snapshot((1, 'b', False, 'user'), complete=False)
            with self.assertRaises(ValueError):
                auto.tick()
            launcher.launch.assert_not_called()
            launcher.github.snapshot.return_value['complete'] = True
            auto.tick()
            launcher.launch.assert_called_once()

    def test_invalid_toggle_and_new_pr_is_queued_while_coordinator_is_busy(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            with self.assertRaises(ValueError):
                auto.configure({'new_prs': 'true'})
            auto.configure({'new_prs': True})
            launcher.github.snapshot.return_value = self.snapshot()
            auto.tick()
            launcher.github.snapshot.return_value = self.snapshot((2, 'a', False, 'user'))
            launcher.status.return_value = {'manual': {'running': True}}
            auto.tick()
            launcher.launch.assert_called_once()
            launcher.status.return_value = {}
            auto.tick()
            launcher.launch.assert_called_once()

    def test_ledger_prevents_duplicate_after_dispatch_save_crash(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'new_prs': True})
            launcher.github.snapshot.return_value = self.snapshot()
            auto.tick()
            launcher.github.snapshot.return_value = self.snapshot((2, 'a', False, 'user'))
            launcher.ledger.jobs.return_value = [{'repo': 'o/r', 'number': 2, 'head_sha': 'a'}]
            AutoReview(launcher).tick()
            launcher.launch.assert_not_called()

    def test_required_backlog_is_not_hidden_by_comment_only_or_stale_jobs(self):
        for state in ('held', 'stale', 'needs_followup'):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as directory:
                auto, launcher = self.setup_auto(directory)
                auto.configure({'new_prs': True, 'updated_prs': True})
                launcher.github.snapshot.return_value = self.snapshot((2, 'a', False, 'user'))
                launcher.github.snapshot.return_value['prs'][0]['review_decision'] = 'REVIEW_REQUIRED'
                launcher.ledger.jobs.return_value = [{'repo': 'o/r', 'number': 2, 'head_sha': 'a',
                    'main_sha': 'm'*40, 'state': state, 'stale': state=='stale',
                    'result': {'require_decision': False}}]
                auto.tick()
                launcher.launch.assert_called_once()
                self.assertTrue(launcher.preview.call_args.args[0]['require_decision'])

    def test_current_required_attempt_does_not_hot_loop_but_remains_visible(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'new_prs': True, 'updated_prs': True})
            launcher.github.snapshot.return_value = self.snapshot((2, 'a', False, 'user'))
            launcher.github.snapshot.return_value['prs'][0]['review_decision'] = 'REVIEW_REQUIRED'
            launcher.ledger.jobs.return_value = [{'repo':'o/r','number':2,'head_sha':'a',
                'main_sha':'m'*40,'state':'held','stale':False,
                'result':{'require_decision':True, 'qualification_limits':['Proof missing']}}]
            auto.tick()
            auto.tick()
            launcher.launch.assert_not_called()
            self.assertEqual(auto.status()['attention'][0]['number'], 2)

    def test_old_main_approval_gets_current_target_review_instead_of_indefinite_hold(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'new_prs': True, 'updated_prs': True})
            launcher.github.snapshot.return_value = self.snapshot((2, 'a', False, 'user'))
            launcher.github.snapshot.return_value['prs'][0]['review_decision'] = 'CHANGES_REQUESTED'
            launcher.ledger.jobs.return_value = [{'id': 'review', 'repo': 'o/r', 'number': 2,
                'head_sha': 'a', 'main_sha': 'old-main', 'state': 'held', 'run_id': 'old',
                'result': {'outcome': 'ready', 'actions': [{'kind': 'review', 'event': 'APPROVE'}]}}]
            launcher.ledger.get_run.return_value = {'stopped': False, 'config': {'publish': True}}
            auto.tick()
            launcher.launch.assert_called_once()
            hold=auto.status()['attention'][0]
            self.assertEqual(hold['state'], 'target_qualification_required')
            self.assertEqual(hold['source_job'], 'review')
            self.assertIn('main changed', hold['reasons'][0])

    def test_old_main_dependabot_repair_hold_gets_current_target_review(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'new_prs': True, 'updated_prs': True})
            snapshot = self.snapshot((2, 'a', False, 'dependabot[bot]'))
            snapshot['prs'][0]['review_decision'] = 'REVIEW_REQUIRED'
            launcher.github.snapshot.return_value = snapshot
            launcher.ledger.jobs.return_value = [{'id': 'repair', 'repo': 'o/r', 'number': 2,
                'head_sha': 'a', 'main_sha': 'old-main', 'state': 'needs_followup', 'run_id': 'old',
                'result': {'outcome': 'held', 'qualification_limits': ['Repair execution was held'],
                           'actions': [{'kind': 'review', 'event': 'COMMENT'}]}}]
            launcher.ledger.get_run.return_value = {'stopped': False, 'config': {'publish': True}}
            auto.material_update = Mock(return_value={'material': False, 'reason': 'unchanged_reviewed_head',
                                                     'source_job': 'repair'})
            auto.tick()
            launcher.launch.assert_called_once()
            auto.material_update.assert_not_called()
            self.assertEqual(auto.status()['attention'][0]['state'], 'target_qualification_required')

    def test_same_main_dependabot_repair_hold_does_not_repeat_sessions(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'new_prs': True, 'updated_prs': True})
            snapshot = self.snapshot((2, 'a', False, 'dependabot[bot]'))
            snapshot['prs'][0]['review_decision'] = 'REVIEW_REQUIRED'
            launcher.github.snapshot.return_value = snapshot
            launcher.ledger.jobs.return_value = [{'id': 'repair', 'repo': 'o/r', 'number': 2,
                'head_sha': 'a', 'main_sha': 'm' * 40, 'state': 'needs_followup', 'run_id': 'current',
                'result': {'outcome': 'held', 'require_decision': True,
                           'qualification_limits': ['Repair execution was held'],
                           'actions': [{'kind': 'review', 'event': 'COMMENT'}]}}]
            launcher.ledger.get_run.return_value = {'stopped': False, 'config': {'publish': True}}
            auto.tick()
            auto.tick()
            launcher.launch.assert_not_called()
            self.assertEqual(auto.status()['attention'][0]['reasons'], ['Repair execution was held'])

    def test_new_current_main_analysis_supersedes_old_approval_hold(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'new_prs': True, 'updated_prs': True})
            launcher.github.snapshot.return_value = self.snapshot((2, 'a', False, 'user'))
            launcher.github.snapshot.return_value['prs'][0]['review_decision'] = 'CHANGES_REQUESTED'
            launcher.ledger.jobs.return_value = [
                {'id': 'old', 'repo': 'o/r', 'number': 2, 'head_sha': 'a', 'main_sha': 'old-main',
                 'created': 1, 'state': 'held', 'run_id': 'old',
                 'result': {'outcome': 'ready', 'actions': [{'kind': 'review', 'event': 'APPROVE'}]}},
                {'id': 'new', 'repo': 'o/r', 'number': 2, 'head_sha': 'a', 'main_sha': 'm' * 40,
                 'created': 2, 'state': 'needs_followup', 'run_id': 'new',
                 'result': {'outcome': 'needs_followup', 'actions': [{'kind': 'review', 'event': 'REQUEST_CHANGES'}]}}]
            launcher.ledger.get_run.return_value = {'stopped': False, 'config': {'publish': True}}
            auto.tick()
            self.assertFalse(any(h['state'] == 'target_qualification_required' for h in auto.status()['attention']))
            launcher.launch.assert_not_called()

    def test_unpublished_current_main_approval_keeps_qualification_hold_visible(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'updated_prs': True})
            launcher.github.snapshot.return_value = self.snapshot((2, 'a', False, 'user'))
            launcher.github.snapshot.return_value['prs'][0]['review_decision'] = 'CHANGES_REQUESTED'
            launcher.ledger.jobs.return_value = [{'id': 'review', 'repo': 'o/r', 'number': 2,
                'head_sha': 'a', 'main_sha': 'm' * 40, 'state': 'held', 'run_id': 'current',
                'result': {'outcome': 'needs_followup', 'qualification_limits': ['Hosted CI failed'],
                           'actions': [{'kind': 'review', 'event': 'APPROVE'}]}}]
            launcher.ledger.get_run.return_value = {'stopped': False, 'config': {'publish': True}}
            auto.tick()
            hold=auto.status()['attention'][0]
            self.assertEqual(hold['state'], 'publication_qualification_required')
            self.assertEqual(hold['reasons'], ['Hosted CI failed'])
            launcher.launch.assert_not_called()

    def test_stopped_unstarted_mandatory_plan_is_not_a_completed_attempt(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'updated_prs': True})
            launcher.github.snapshot.return_value = self.snapshot((2,'a',False,'user'))
            launcher.github.snapshot.return_value['prs'][0]['review_decision'] = 'REVIEW_REQUIRED'
            launcher.ledger.jobs.return_value = [{'repo':'o/r','number':2,'head_sha':'a',
                'main_sha':'m'*40,'state':'queued','run_id':'old','result':None}]
            launcher.ledger.get_run.return_value = {'stopped':True,'config':{'require_decision':True}}
            auto.tick()
            launcher.launch.assert_called_once()

    def test_stopped_unstarted_plan_cannot_hide_unreviewed_changed_head(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'updated_prs': True})
            auto.data.update(initialized=True, seen={'2': {'head': 'a', 'pending': None}})
            launcher.github.snapshot.return_value = self.snapshot((2, 'a', False, 'user'))
            launcher.github.snapshot.return_value['prs'][0]['review_decision'] = 'CHANGES_REQUESTED'
            launcher.ledger.jobs.return_value = [{'repo': 'o/r', 'number': 2, 'head_sha': 'a',
                'main_sha': 'm' * 40, 'state': 'queued', 'run_id': 'stopped', 'result': None}]
            launcher.ledger.get_run.return_value = {'stopped': True, 'config': {}}
            auto.tick()
            launcher.launch.assert_called_once()

    def test_skip_cache_is_bound_to_target_and_inventory_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            pr = {**self.snapshot((2, 'a', False, 'user'))['prs'][0],
                  'base_sha': 'b' * 40, 'base_ref': 'main', 'head_repo': 'o/fork'}
            identity = {key: pr.get(key) for key in
                        ('number', 'head_sha', 'base_sha', 'base_ref', 'head_repo', 'updated_at')}
            record = {'material': False, 'reason': 'equivalent_contribution',
                      'inventory_identity': identity, 'main_sha': 'm' * 40, 'source_job': 'prior'}
            evidence = Evidence(Path(directory) / 'evidence')
            auto.data['review_notes'] = {'2': {**record, 'evidence': evidence.put(record)}}
            self.assertFalse(auto.material_update(pr, [], 'm' * 40)['material'])
            self.assertTrue(auto.material_update({**pr, 'base_ref': 'release'}, [], 'm' * 40)['material'])

    def test_stopped_duplicate_of_analysed_head_reuses_without_full_pr_ingestion(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            evidence = Evidence(Path(directory) / 'evidence')
            pr = {**self.snapshot((2, 'a', False, 'user'))['prs'][0],
                  'base_ref': 'main', 'head_repo': 'o/fork', 'files': []}
            proof = {'number': 2, 'head_sha': 'a', 'reviewed_pr_evidence': evidence.put(pr)}
            prior = [{'id': 'analysis', 'state': 'stale', 'head_sha': 'a',
                      'result': {'evidence_record': evidence.put(proof)}}]
            decision = auto.material_update(pr, prior, 'm' * 40)
            self.assertFalse(decision['material'])
            self.assertEqual(decision['reason'], 'unchanged_reviewed_head')
            launcher.github.pull.assert_not_called()

    def test_real_launcher_persists_plan_and_restart_does_not_spawn_twice(self):
        with tempfile.TemporaryDirectory() as directory:
            github = Mock()
            launcher = Launcher(Path(directory) / 'ledger.sqlite3', {**DEFAULTS, 'repo': 'o/r'}, github)
            auto = AutoReview(launcher)
            auto.configure({'new_prs': True, 'updated_prs': True})
            github.snapshot.return_value = self.snapshot()
            auto.tick()
            github.snapshot.return_value = self.snapshot((2, 'a'*40, False, 'user'))
            with patch('agentops.launch.subprocess.Popen') as spawn:
                spawn.return_value.poll.return_value = 0
                auto.tick()
                jobs = launcher.ledger.jobs(auto.status()['last_run'])
                self.assertEqual([(j['number'], j['head_sha']) for j in jobs], [(2, 'a'*40)])
                restarted = AutoReview(Launcher(Path(directory) / 'ledger.sqlite3',
                                                {**DEFAULTS, 'repo': 'o/r'}, github))
                restarted.tick()
                spawn.assert_called_once()

    def test_updated_only_reviews_newly_observed_pr_after_head_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'updated_prs': True})
            launcher.github.snapshot.return_value = self.snapshot()
            auto.tick()
            launcher.github.snapshot.return_value = self.snapshot((2, 'a', False, 'user'))
            auto.tick()
            launcher.launch.assert_not_called()
            launcher.github.snapshot.return_value = self.snapshot((2, 'b', False, 'user'))
            auto.tick()
            launcher.launch.assert_called_once()

    def test_failed_spawn_retries_same_plan_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            github = Mock()
            config = {**DEFAULTS, 'repo': 'o/r'}
            path = Path(directory) / 'ledger.sqlite3'
            auto = AutoReview(Launcher(path, config, github))
            auto.configure({'new_prs': True})
            github.snapshot.return_value = self.snapshot()
            auto.tick()
            github.snapshot.return_value = self.snapshot((2, 'a'*40, False, 'user'))
            with patch('agentops.launch.subprocess.Popen', side_effect=OSError('cannot start')):
                with self.assertRaises(ValueError):
                    auto.tick()
            run_id = auto.data['retry_launch']['run_id']
            restarted = AutoReview(Launcher(path, config, github))
            with patch('agentops.launch.subprocess.Popen') as spawn:
                spawn.return_value.poll.return_value = None
                restarted.tick()
                spawn.assert_called_once()
                self.assertIn(run_id, spawn.call_args.args[0])
            self.assertIsNone(restarted.data['retry_launch'])
            self.assertEqual(len(restarted.launcher.ledger.jobs()), 1)

    def test_failed_spawn_draft_conversion_cancels_plan_and_waits_for_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            github = Mock()
            path = Path(directory) / 'ledger.sqlite3'
            auto = AutoReview(Launcher(path, {**DEFAULTS, 'repo': 'o/r'}, github))
            auto.configure({'new_prs': True})
            github.snapshot.return_value = self.snapshot()
            auto.tick()
            github.snapshot.return_value = self.snapshot((2, 'a'*40, False, 'user'))
            with patch('agentops.launch.subprocess.Popen', side_effect=OSError('cannot start')):
                with self.assertRaises(ValueError):
                    auto.tick()
            run_id = auto.data['retry_launch']['run_id']
            github.snapshot.return_value['prs'][0]['draft'] = True
            with patch('agentops.launch.subprocess.Popen') as spawn:
                auto.tick()
                spawn.assert_not_called()
                self.assertTrue(auto.launcher.ledger.get_run(run_id)['stopped'])
                github.snapshot.return_value['prs'][0]['draft'] = False
                auto.tick()
                spawn.assert_called_once()

    def test_toggle_can_be_disabled_during_slow_inventory(self):
        with tempfile.TemporaryDirectory() as directory:
            auto, launcher = self.setup_auto(directory)
            auto.configure({'new_prs': True})
            entered, release = threading.Event(), threading.Event()
            def slow_snapshot(**kwargs):
                entered.set()
                release.wait(3)
                return self.snapshot()
            launcher.github.snapshot.side_effect = slow_snapshot
            worker = threading.Thread(target=auto.tick)
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                self.assertFalse(auto.configure({'new_prs': False})['settings']['new_prs'])
            finally:
                release.set()
                worker.join(5)
            self.assertFalse(worker.is_alive())
            launcher.launch.assert_not_called()

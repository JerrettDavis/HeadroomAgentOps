import tempfile
import unittest
import threading
from unittest.mock import patch
from pathlib import Path

from agentops.ledger import Ledger
from agentops.policy import gate, terminal_ci_refresh
from agentops.publisher import Publisher, publication_lock
from agentops.github import RejectedWrite


HEAD, MAIN = 'b' * 40, 'a' * 40


def pr():
    return {'number': 1, 'state': 'open', 'head_sha': HEAD, 'head_ref': 'fix',
            'head_repo': 'o/r', 'author': 'author', 'draft': False, 'mergeable': 'MERGEABLE',
            'discussion_hash': 'discussion', 'checks_hash': 'checks',
            'expected_workflows': ['.github/workflows/ci.yml'], 'expected_workflows_verified': True,
            'workflow_manifest_hash': 'manifest',
            'files': [{'filename': 'headroom/a.py'}], 'threads': [],
            'comments': [], 'reviews': [], 'review_comments': [],
            'workflows': [{'id': 1, 'head_sha': HEAD, 'status': 'completed', 'conclusion': 'success',
                           'path': '.github/workflows/ci.yml'}],
            'checks': [{'id': 2, 'head_sha': HEAD, 'status': 'completed', 'conclusion': 'success'}],
            'statuses': []}


def result():
    return {'outcome': 'ready', 'coverage': {'files': ['headroom/a.py'], 'threads': []},
            'source_review': {'manifest_hash': 'manifest', 'verdict': 'clear', 'rationale': 'Screened sources.',
                              'evidence': ['source:ci.yml']},
            'evidence': [{'kind': 'test', 'status': 'passed', 'command': 'pytest', 'description': 'actual tests'}],
            'findings': [], 'actions': []}


class FakeGitHub:
    repo = 'o/r'
    def __init__(self):
        self.current = pr()
        self.main = MAIN
        self.posts = []
        self.lose_response = False

    def main_sha(self):
        return self.main

    def pull(self, number):
        return self.current

    def review_threads(self, number, expected_head=None):
        if expected_head is not None and self.current['head_sha'] != expected_head:
            raise ValueError('PR changed during thread collection')
        return self.current.get('threads', [])

    def authenticated_user(self):
        return {'login': 'maintainer', 'id': 100}

    def request(self, method, endpoint, payload=None):
        if method == 'POST':
            self.posts.append(payload)
            item = {'body': payload['body'], 'id': len(self.posts), 'user': {'login': 'maintainer'}}
            if endpoint.endswith('/reviews'):
                item['state'] = {'APPROVE': 'APPROVED', 'COMMENT': 'COMMENTED',
                                 'REQUEST_CHANGES': 'CHANGES_REQUESTED'}[payload['event']]
                self.current['reviews'].append(item)
            else:
                self.current['comments'].append(item)
            if self.lose_response:
                self.lose_response = False
                raise RuntimeError('connection lost after accepted write')
            return {'id': len(self.posts)}
        raise AssertionError((method, endpoint))


class PolicyTests(unittest.TestCase):
    def test_unresolved_devin_threads_block_even_with_full_coverage_and_no_findings(self):
        for author in ('devin-ai-integration', 'devin-ai-integration[bot]', 'app/devin-ai-integration'):
            for outdated in (False, True):
                with self.subTest(author=author, outdated=outdated):
                    current = pr()
                    current['threads'] = [{'id': 'devin-thread', 'isResolved': False,
                        'isOutdated': outdated, 'comments': [{'id': 'comment', 'author': {'login': author}}]}]
                    reviewed = result()
                    reviewed['coverage']['threads'] = ['devin-thread']
                    reviewed['thread_resolutions'] = [{'thread_id': 'devin-thread', 'reason': 'fixed'}]
                    self.assertIn('Unresolved Devin review thread: devin-thread',
                                  gate(current, current, MAIN, MAIN, reviewed, []))

    def test_resolved_devin_thread_and_unresolved_human_thread_do_not_create_devin_hold(self):
        current = pr()
        current['threads'] = [
            {'id': 'resolved', 'isResolved': True, 'comments': [
                {'id': 'node', 'databaseId': 42, 'author': {'login': 'devin-ai-integration'}}]},
            {'id': 'human', 'isResolved': False, 'comments': [
                {'id': 'other', 'author': {'login': 'contributor'}}]}]
        current['review_comments'] = [{'id': 42, 'user': {'login': 'devin-ai-integration[bot]'}}]
        reviewed = result()
        reviewed['coverage']['threads'] = ['resolved', 'human']
        self.assertEqual(gate(current, current, MAIN, MAIN, reviewed, []), [])

    def test_devin_reply_in_unresolved_human_thread_blocks(self):
        current = pr()
        current['threads'] = [{'id': 'mixed', 'isResolved': False, 'comments': [
            {'author': {'login': 'contributor'}}, {'author': 'devin-ai-integration'}]}]
        reviewed = result()
        reviewed['coverage']['threads'] = ['mixed']
        self.assertIn('Unresolved Devin review thread: mixed', gate(current, current, MAIN, MAIN, reviewed, []))

    def test_devin_inline_comment_without_resolution_metadata_blocks(self):
        current = pr()
        current['review_comments'] = [{'id': 43, 'user': {'login': 'devin-ai-integration[bot]'}}]
        self.assertIn('Devin review comment resolution is unverified: 43',
                      gate(current, current, MAIN, MAIN, result(), []))

    def test_new_green_ci_can_be_refreshed_mechanically_without_relabeling_discussion(self):
        old = {**pr(), 'checks_hash': 'old-checks'}
        current = pr()
        refresh = terminal_ci_refresh(old, current, MAIN)
        self.assertIsNotNone(refresh)
        qualified = {**result(), 'ci_refresh': refresh}
        self.assertEqual(gate(old, current, MAIN, MAIN, qualified, []), [])
        current = {**current, 'discussion_hash': 'new-comment'}
        self.assertTrue(gate(old, current, MAIN, MAIN, qualified, []))

    def test_new_failed_ci_is_not_automatically_baseline_qualified(self):
        old = {**pr(), 'checks_hash': 'old-checks'}
        current = pr()
        current['workflows'][0]['conclusion'] = 'failure'
        self.assertIsNone(terminal_ci_refresh(old, current, MAIN))

    def test_approval_requires_source_review_of_exact_manifest(self):
        incomplete = {**result(), 'source_review': {'manifest_hash': 'old', 'verdict': 'clear'}}
        self.assertTrue(gate(pr(), pr(), MAIN, MAIN, incomplete, []))
    def test_one_successful_run_cannot_hide_missing_expected_workflow(self):
        current = {**pr(), 'expected_workflows': ['.github/workflows/ci.yml', '.github/workflows/security.yml']}
        self.assertTrue(gate(current, current, MAIN, MAIN, result(), []))
        current = {**pr(), 'expected_workflows_verified': False}
        self.assertTrue(gate(current, current, MAIN, MAIN, result(), []))
    def test_unchanged_full_coverage_and_green_workflows_pass(self):
        self.assertEqual(gate(pr(), pr(), MAIN, MAIN, result(), []), [])

    def test_reviewing_additional_context_files_does_not_invalidate_changed_file_coverage(self):
        reviewed = result()
        reviewed['coverage']['files'].append('.github/workflows/ci.yml')
        self.assertEqual(gate(pr(), pr(), MAIN, MAIN, reviewed, []), [])

    def test_stale_head_main_and_discussion_block_qualification(self):
        for field in ('head_sha', 'discussion_hash', 'checks_hash'):
            current = {**pr(), field: 'changed'}
            self.assertTrue(gate(pr(), current, MAIN, MAIN, result(), []))
        self.assertTrue(gate(pr(), pr(), MAIN, 'c' * 40, result(), []))

    def test_missing_files_threads_or_workflows_cannot_qualify(self):
        for change in ({'files': [{'filename': 'headroom/new.py'}]},
                       {'threads': [{'id': 'unread', 'isResolved': False}]},
                       {'workflows': []}, {'mergeable': 'UNKNOWN'}):
            self.assertTrue(gate(pr(), {**pr(), **change}, MAIN, MAIN, result(), []))

    def test_explicit_holds_and_security_notices_persist(self):
        self.assertTrue(gate({**pr(), 'number': 873}, {**pr(), 'number': 873},
                             MAIN, MAIN, result(), []))
        self.assertTrue(gate(pr(), pr(), MAIN, MAIN, result(),
                             [{'kind': 'security', 'body': 'immutable image proof missing'}]))

    def test_failed_checks_require_exact_baseline_exception(self):
        current = pr()
        current['checks'] = [{'id': 2, 'head_sha': HEAD, 'status': 'completed', 'conclusion': 'failure'}]
        self.assertTrue(gate(current, current, MAIN, MAIN, result(), []))
        exception = {'kind': 'baseline', 'provenance': {
            'head_sha': HEAD, 'main_sha': MAIN, 'checks_hash': 'checks',
            'verified': True, 'artifact_sha256': 'f' * 64, 'check_ids': [2]}}
        self.assertEqual(gate(current, current, MAIN, MAIN, result(), [exception]), [])
        exception['provenance']['main_sha'] = 'c' * 40
        self.assertTrue(gate(current, current, MAIN, MAIN, result(), [exception]))


class PublisherTests(unittest.TestCase):
    def test_unverified_final_thread_fetch_cannot_approve(self):
        def unavailable(*args, **kwargs):
            raise RuntimeError('Thread API unavailable')
        self.gh.review_threads = unavailable
        review = {**result(), 'actions': [{'kind': 'review', 'event': 'APPROVE', 'body': 'Qualified.'}]}
        response = self.publisher.publish(self.job, pr(), review)
        self.assertEqual(self.gh.posts, [])
        self.assertIn('Current review thread resolution could not be verified', response['held'][0]['reasons'])

    def test_unresolved_devin_thread_does_not_prevent_screened_fix_validation(self):
        current = {**pr(), 'threads': [{'id': 'devin-thread', 'isResolved': False,
                   'comments': [{'author': {'login': 'devin-ai-integration'}}]}]}
        self.gh.current = current
        calls = []
        publisher = Publisher(self.gh, self.ledger, ci_handler=lambda *args: calls.append(args) or {'accepted': True})
        response = publisher.publish(self.job, current, {**result(),
            'actions': [{'kind': 'ci', 'workflow_id': 1, 'event': 'RERUN'}]})
        self.assertEqual(len(calls), 1)
        self.assertEqual(response['held'], [])

    def test_thread_reopened_after_full_details_is_checked_at_write_boundary(self):
        current = {**pr(), 'threads': [{'id': 'devin-thread', 'isResolved': True,
                   'comments': [{'author': {'login': 'devin-ai-integration'}}]}]}
        self.gh.current = current
        self.gh.review_threads = lambda number, expected_head=None: [
            {**current['threads'][0], 'isResolved': False}]
        review = {**result(), 'coverage': {'files': ['headroom/a.py'], 'threads': ['devin-thread']},
                  'actions': [{'kind': 'review', 'event': 'APPROVE', 'body': 'Qualified.'}]}
        response = self.publisher.publish(self.job, current, review)
        self.assertEqual(self.gh.posts, [])
        self.assertIn('Unresolved Devin review thread: devin-thread', response['held'][0]['reasons'])

    def test_prepared_resolved_thread_is_refetched_before_approval(self):
        prepared = {**pr(), 'updated_at': 'unchanged', 'threads': [
            {'id': 'devin-thread', 'isResolved': True,
             'comments': [{'author': {'login': 'devin-ai-integration'}}]}]}
        self.gh.current = {**prepared, 'threads': [
            {**prepared['threads'][0], 'isResolved': False}]}
        request = self.gh.request
        self.gh.request = lambda method, endpoint, payload=None: (
            {'head': {'sha': HEAD}, 'updated_at': 'unchanged'} if method == 'GET'
            else request(method, endpoint, payload))
        review = {**result(), 'coverage': {'files': ['headroom/a.py'], 'threads': ['devin-thread']},
                  'actions': [{'kind': 'review', 'event': 'APPROVE', 'body': 'Qualified.'}]}
        response = self.publisher.publish(self.job, prepared, review, current=prepared)
        self.assertEqual(self.gh.posts, [])
        self.assertIn('Unresolved Devin review thread: devin-thread', response['held'][0]['reasons'])

    def test_fresh_review_can_approve_after_github_thread_is_resolved(self):
        current = {**pr(), 'threads': [{'id': 'devin-thread', 'isResolved': True,
                   'comments': [{'author': {'login': 'devin-ai-integration'}}]}]}
        self.gh.current = current
        review = {**result(), 'coverage': {'files': ['headroom/a.py'], 'threads': ['devin-thread']},
                  'actions': [{'kind': 'review', 'event': 'APPROVE', 'body': 'Verified fixed and resolved.'}]}
        response = self.publisher.publish(self.job, current, review)
        self.assertEqual(response.get('decision'), 'APPROVE')
        self.assertEqual(len(self.gh.posts), 1)

    def test_concurrent_publisher_waits_for_owner_instead_of_failing_review(self):
        started, acquired = threading.Event(), threading.Event()
        errors = []
        def contender():
            started.set()
            try:
                with publication_lock(self.ledger.path):
                    acquired.set()
            except Exception as exc:
                errors.append(exc)
        with publication_lock(self.ledger.path):
            thread = threading.Thread(target=contender)
            thread.start()
            self.assertTrue(started.wait(1))
            self.assertFalse(acquired.wait(.1))
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(acquired.is_set())

    def test_ci_and_push_require_explicit_exact_source_review(self):
        for kind in ('ci', 'push'):
            calls = []
            handler = lambda *args: calls.append(args) or {'ok': True}
            publisher = Publisher(self.gh, self.ledger, candidate_handler=handler, ci_handler=handler)
            source = {**pr(), 'workflow_manifest_hash': 'manifest'}
            self.gh.current = source
            response = publisher.publish(self.job, source, {**result(), 'source_review': {}, 'actions': [{'kind': kind}]})
            self.assertTrue(response['held'])
            self.assertEqual(calls, [])

    def test_exact_source_review_can_authorize_maintainer_ci(self):
        calls = []
        handler = lambda *args: calls.append(args) or {'accepted': True}
        self.gh.current = {**pr(), 'workflow_manifest_hash': 'manifest'}
        source_review = {'manifest_hash': 'manifest', 'verdict': 'clear',
                         'rationale': 'Reviewed immutable action inputs.', 'evidence': ['source:ci.yml']}
        response = Publisher(self.gh, self.ledger, ci_handler=handler).publish(self.job, self.gh.current,
            {**result(), 'source_review': source_review, 'actions': [{'kind': 'ci', 'workflow_id': 1, 'event': 'RERUN'}]})
        self.assertEqual(len(calls), 1)
        self.assertEqual(response['held'], [])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ledger = Ledger(Path(self.temp.name) / 'ledger.db')
        snapshot = self.ledger.save_snapshot({'repo': 'o/r', 'main_sha': MAIN, 'prs': []})
        run = self.ledger.create_run(snapshot, {})
        self.job_id = self.ledger.enqueue(run, pr(), MAIN)
        self.job = self.ledger.claim('publisher', 1)
        self.gh = FakeGitHub()
        self.publisher = Publisher(self.gh, self.ledger)

    def test_duplicate_comment_is_posted_once(self):
        action = {'kind': 'comment', 'body': 'Constructive finding.'}
        self.publisher.publish(self.job, pr(), {**result(), 'actions': [action]})
        self.publisher.publish(self.job, pr(), {**result(), 'actions': [action]})
        self.assertEqual(len(self.gh.posts), 1)

    def test_dependabot_explicit_change_request_is_never_published(self):
        self.gh.current['author'] = 'dependabot[bot]'
        response = self.publisher.publish(self.job, self.gh.current, {**result(), 'actions': [
            {'kind': 'review', 'event': 'REQUEST_CHANGES', 'body': 'Fix this defect'}]})
        self.assertEqual(self.gh.posts, [])
        self.assertTrue(any('Dependabot' in reason for held in response['held']
                            for reason in held['reasons']))

    def test_internal_qualification_hold_does_not_post_empty_determination(self):
        review = {**result(), 'outcome': 'held', 'publication_qualification': 'held',
                  'qualification_limits': ['Local runtime qualification missing'],
                  'determination_required': True}
        response = self.publisher.publish(self.job, pr(), review)
        self.assertEqual(self.gh.posts, [])
        self.assertEqual(response['sent'], [])

    def test_required_decision_does_not_complete_with_another_comment(self):
        review={**result(),'outcome':'held','publication_qualification':'held',
                'require_decision':True,'determination_required':True,
                'actions':[{'kind':'review','event':'COMMENT','body':'Still pending'}]}
        response=self.publisher.publish(self.job,pr(),review)
        self.assertEqual(self.gh.posts[0]['event'], 'COMMENT')
        self.assertTrue(response['held'])
        self.assertNotIn('decision',response)

    def test_blocked_automatic_approval_stays_internal(self):
        self.gh.main = 'c' * 40
        review = {**result(), 'require_decision': True,
                  'determination_required': True,
                  'actions': [{'kind': 'review', 'event': 'APPROVE', 'body': 'Tests passed; no defects found.'}]}
        report = self.publisher.publish(self.job, pr(), review)
        self.assertTrue(report['held'])
        self.assertEqual(report['sent'], [])
        self.assertNotIn('decision', report)
        self.assertIn('upstream main changed', str(report['held']))
        self.gh.current['discussion_hash'] = 'new author proof'
        self.publisher.publish(self.job, pr(), review)
        self.assertEqual(self.gh.posts, [])

    def test_required_decision_does_not_repeat_known_findings(self):
        finding = {'severity': 'important', 'path': 'a.py', 'line': 5,
                   'description': 'Already recorded blocker.', 'evidence': 'Unchanged evidence.'}
        self.gh.current['comments'] = [{'body': finding['description']}]
        review = {**result(), 'outcome': 'held', 'require_decision': True,
                  'determination_required': True, 'findings': [finding],
                  'actions': [{'kind': 'review', 'event': 'REQUEST_CHANGES',
                               'body': 'Already recorded blocker.'}]}
        response = self.publisher.publish(self.job, pr(), review)
        self.assertEqual(self.gh.posts, [])
        self.assertTrue(response['held'])

    def test_substantive_update_can_reference_a_known_finding(self):
        finding = {'severity': 'important', 'path': 'a.py', 'line': 5,
                   'description': 'Already recorded blocker.', 'novel': False,
                   'evidence': 'Unchanged evidence.'}
        self.gh.current['comments'] = [{'body': finding['description']}]
        body = 'Already recorded blocker. New reproduction: the saved review loses its archive after restart.'
        review = {**result(), 'outcome': 'held', 'findings': [finding],
                  'actions': [{'kind': 'review', 'event': 'COMMENT', 'body': body}]}
        self.publisher.publish(self.job, pr(), review)
        self.assertEqual(len(self.gh.posts), 1)
        self.assertIn(body, self.gh.posts[0]['body'])

    def test_required_decision_does_not_repeat_existing_wrapped_finding(self):
        body = 'Existing blocker remains: Already recorded blocker.'
        self.gh.current['comments'] = [{'body': body + '\n\n<!-- headroom-agentops:prior-action -->'}]
        finding = {'severity': 'important', 'path': 'a.py', 'line': 5,
                   'description': 'Already recorded blocker.', 'novel': False,
                   'evidence': 'Unchanged evidence.'}
        review = {**result(), 'outcome': 'held', 'require_decision': True,
                  'determination_required': True, 'findings': [finding],
                  'actions': [{'kind': 'review', 'event': 'REQUEST_CHANGES', 'body': body}]}
        response = self.publisher.publish(self.job, pr(), review)
        self.assertEqual(self.gh.posts, [])
        self.assertTrue(response['held'])

    def test_new_unreviewed_notice_blocks_publication_after_worker_completion(self):
        self.ledger.notice('o/r', 'learning', 'New relevant evidence', {'source': 'another worker'}, [1])
        review = {**result(), 'reviewed_notice_ids': [],
                  'actions': [{'kind': 'comment', 'body': 'Finding based on older evidence.'}]}
        report = self.publisher.publish(self.job, pr(), review)
        self.assertEqual(self.gh.posts, [])
        self.assertTrue(report['held'])

    def test_reused_ci_intent_is_not_executed_after_observed_ci_state_changes(self):
        calls = []
        publisher = Publisher(self.gh, self.ledger, ci_handler=lambda *args: calls.append(args) or {})
        review = {**result(), 'reviewed_checks_hash': 'earlier-state',
                  'actions': [{'kind': 'ci', 'workflow_id': 1, 'event': 'RERUN'}]}
        report = publisher.publish(self.job, pr(), review)
        self.assertEqual(calls, [])
        self.assertTrue(report['held'])

    def test_candidate_handler_receives_current_archive_and_raw_discussion(self):
        self.gh.current = {**pr(), 'discussion_hash_version': 2}
        original = {**self.gh.current}
        captured = []
        def publish_candidate(job, current, action):
            captured.append((job, current))
            return {'candidate_sha': action['candidate_sha']}
        publisher = Publisher(self.gh, self.ledger, candidate_handler=publish_candidate)
        review = {**result(), 'candidate_archive': {'sha256': 'new-archive'},
                  'actions': [{'kind': 'comment', 'body': 'Safe fix context.'},
                              {'kind': 'push', 'candidate_sha': 'c' * 40}]}
        with patch('agentops.publisher.fingerprint', return_value='filtered-discussion'):
            publisher.publish(self.job, original, review)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0][0]['result']['candidate_archive'], {'sha256': 'new-archive'})
        self.assertEqual(captured[0][1]['discussion_hash'], 'discussion')

    def test_skipped_expected_workflow_cannot_qualify_approval(self):
        self.gh.current = pr()
        self.gh.current['workflows'][0]['conclusion'] = 'skipped'
        review = {**result(), 'actions': [{'kind': 'review', 'event': 'APPROVE', 'body': 'Reviewed.'}]}
        report = self.publisher.publish(self.job, self.gh.current, review)
        self.assertEqual(self.gh.posts, [])
        self.assertTrue(report['held'])

    def test_actionable_findings_are_posted_even_when_worker_omits_action_intents(self):
        review = {**result(), 'outcome': 'needs_followup', 'actions': [], 'findings': [
            {'severity': 'important', 'path': 'a.py', 'line': 5,
             'description': 'Index the reply before interpolation.', 'evidence': 'Local PowerShell reproduction.'}]}
        self.publisher.publish(self.job, pr(), review)
        self.assertEqual(len(self.gh.posts), 1)
        self.assertIn('Index the reply before interpolation.', self.gh.posts[0]['body'])
        self.publisher.publish(self.job, pr(), review)
        self.assertEqual(len(self.gh.posts), 1)

    def test_known_unchanged_findings_are_not_reposted_by_fallback(self):
        review = {**result(), 'actions': [], 'findings': [
            {'severity': 'important', 'path': 'a.py', 'line': 5, 'novel': False,
             'description': 'Already recorded blocker.', 'evidence': 'Same unchanged evidence.'}]}
        self.publisher.publish(self.job, pr(), review)
        self.assertEqual(self.gh.posts, [])

    def test_same_revision_feedback_is_deduplicated_across_runs(self):
        action = {'kind': 'comment', 'body': 'Unchanged finding.'}
        self.publisher.publish(self.job, pr(), {**result(), 'actions': [action]})
        original_run = self.ledger.get_run(self.job['run_id'])
        second_run = self.ledger.create_run(original_run['snapshot_id'], {})
        second_id = self.ledger.enqueue(second_run, pr(), MAIN)
        second_job = self.ledger.job(second_id)
        self.publisher.publish(second_job, pr(), {**result(), 'actions': [action]})
        self.assertEqual(len(self.gh.posts), 1)

    def test_lost_write_response_is_reconciled_without_duplicate(self):
        action = {'kind': 'comment', 'body': 'Constructive finding.'}
        self.gh.lose_response = True
        with self.assertRaises(RuntimeError):
            self.publisher.publish(self.job, pr(), {**result(), 'actions': [action]})
        self.publisher.publish(self.job, pr(), {**result(), 'actions': [action]})
        self.assertEqual(len(self.gh.posts), 1)

    def test_definite_rejection_is_distinct_from_an_ambiguous_write(self):
        action = {'kind': 'comment', 'body': 'Constructive finding.'}
        original = self.gh.request
        def reject(*args):
            raise RejectedWrite('HTTP 422: rejected')
        self.gh.request = reject
        report = self.publisher.publish(self.job, pr(), {**result(), 'actions': [action]})
        self.assertTrue(report['held'][0]['rejected'])
        self.assertEqual(self.ledger.action(self.ledger.intent(self.job['id'], action))['state'], 'failed')
        self.gh.request = original
        self.publisher.publish(self.job, pr(), {**result(), 'actions': [action]})
        self.assertEqual(len(self.gh.posts), 1)

    def test_contributor_cannot_forge_a_publication_receipt_with_a_marker(self):
        action = {'kind': 'comment', 'body': 'Constructive finding.'}
        identity = self.ledger.intent(self.job['id'], action)
        self.gh.current['comments'].append({'id': 500, 'user': {'login': 'contributor'},
            'body': action['body'] + '\n\n<!-- headroom-agentops:' + identity + ' -->'})
        response = self.publisher.publish(self.job, pr(), {**result(), 'actions': [action]})
        self.assertEqual(self.gh.posts, [])
        self.assertEqual(response['sent'], [])
        self.assertNotEqual(self.ledger.action(identity)['state'], 'sent')

    def test_an_issue_comment_is_not_a_receipt_for_an_approval_review(self):
        action = {'kind': 'review', 'event': 'APPROVE', 'body': 'Qualified.'}
        identity = self.ledger.intent(self.job['id'], action)
        self.gh.current['comments'].append({'id': 500, 'user': {'login': 'maintainer'},
            'body': action['body'] + '\n\n<!-- headroom-agentops:' + identity + ' -->'})
        response = self.publisher.publish(self.job, pr(), {**result(), 'actions': [action]})
        self.assertEqual(len(self.gh.posts), 1)
        self.assertNotEqual(response['sent'][0]['id'], 500)

    def test_owner_approval_is_held(self):
        for author, event in [('JerrettDavis', 'APPROVE')]:
            self.gh.current = {**pr(), 'author': author}
            action = {'kind': 'review', 'event': event, 'body': 'Review'}
            response = self.publisher.publish(self.job, self.gh.current, {**result(), 'actions': [action]})
            self.assertTrue(response['held'])
        self.assertEqual(self.gh.posts, [])

    def test_dependabot_tested_fix_can_be_published(self):
        self.gh.current = {**pr(), 'author':'dependabot[bot]'}
        calls = []
        publisher = Publisher(self.gh, self.ledger,
                              candidate_handler=lambda *args: calls.append(args) or {'id': 'fixed'})
        response = publisher.publish(self.job,self.gh.current,{**result(), 'actions':[
            {'kind':'push', 'candidate_sha':'c'*40}]})
        self.assertEqual(len(response['sent']),1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.gh.posts, [])

    def test_stale_pr_cannot_receive_even_informational_feedback(self):
        self.gh.current = {**pr(), 'head_sha': 'c' * 40}
        response = self.publisher.publish(self.job, pr(), {**result(), 'actions': [{'kind': 'comment', 'body': 'old'}]})
        self.assertTrue(response['held'])
        self.assertEqual(self.gh.posts, [])

    def test_merge_is_never_a_supported_action(self):
        response = self.publisher.publish(self.job, pr(), {**result(), 'actions': [{'kind': 'merge'}]})
        self.assertTrue(response['held'])
        self.assertEqual(self.gh.posts, [])

    def test_posting_comment_never_qualifies_unreviewed_concurrent_changes(self):
        old_request = self.gh.request
        def changed(method, endpoint, payload=None):
            response = old_request(method, endpoint, payload)
            self.gh.current = {**self.gh.current, 'discussion_hash': 'new-author-comment', 'checks_hash': 'new-checks'}
            return response
        self.gh.request = changed
        response = self.publisher.publish(self.job, pr(), {**result(), 'actions': [
            {'kind': 'comment', 'body': 'finding'},
            {'kind': 'review', 'event': 'APPROVE', 'body': 'approval'}]})
        self.assertEqual(len(self.gh.posts), 1)
        self.assertTrue(response['held'])

    def test_incomplete_result_or_new_notice_cannot_approve(self):
        for outcome, qualified in [('needs_followup', 'needs_followup'), ('ready', 'needs_followup')]:
            response = self.publisher.publish(self.job, pr(), {**result(), 'outcome': outcome,
                'publication_qualification': qualified, 'actions': [
                    {'kind': 'review', 'event': 'APPROVE', 'body': outcome + qualified}]})
            self.assertTrue(response['held'])
        self.assertEqual(self.gh.posts, [])


if __name__ == '__main__':
    unittest.main()

"""Coordinator-only GitHub writes with durable intents and reconciliation."""

import contextlib
import os
import re
import time
import errno
from pathlib import Path

from .policy import gate, revision_gate
from .redaction import redact
from .discussion import fingerprint, devin_review_holds
from .model import digest
from .github import RejectedWrite, read_pull
from .disposition import determination, has_determination


@contextlib.contextmanager
def publication_lock(path):
    """An OS lock is released on crash; no stale timestamp grants write ownership."""
    lock_path = Path(str(path) + '.publisher.lock')
    with lock_path.open('a+b') as stream:
        stream.seek(0, os.SEEK_END)
        if not stream.tell():
            stream.write(b'0')
            stream.flush()
        stream.seek(0)
        if os.name == 'nt':
            import msvcrt
            while True:
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    time.sleep(.1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == 'nt':
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)


class Publisher:
    def __init__(self, github, ledger, candidate_handler=None, ci_handler=None):
        self.github, self.ledger = github, ledger
        self.candidate_handler, self.ci_handler = candidate_handler, ci_handler

    @staticmethod
    def _find_receipt(current, marker, action, actor):
        field = 'comments' if action['kind'] == 'comment' else 'reviews'
        expected = redact(action['body']) + '\n\n' + marker
        expected_state = {'APPROVE': 'APPROVED', 'COMMENT': 'COMMENTED',
                          'REQUEST_CHANGES': 'CHANGES_REQUESTED'}.get(action.get('event'))
        for item in current.get(field, []):
            owner = (item.get('user') or {}).get('login')
            if (item.get('body') == expected and owner == actor and
                    (field != 'reviews' or expected_state and item.get('state') == expected_state)):
                return {'id': item.get('id'), 'url': item.get('html_url'), 'reconciled': True}
        return None

    def publish(self, job, original, result, current=None):
        with publication_lock(self.ledger.path):
            return self._publish(job, original, result, current)

    def _publish(self, job, original, result, prepared_current=None):
        report = {'sent': [], 'held': [], 'own_discussion_entries': list(result.get('own_discussion_entries', []))}
        def remember(action, identity, receipt):
            if action['kind'] not in ('comment', 'review') or not receipt.get('id'):
                return
            entry = {'kind': action['kind'], 'id': receipt['id'], 'body_hash':
                     digest(redact(action['body']) + '\n\n<!-- headroom-agentops:' + identity + ' -->')}
            if action['kind'] == 'review':
                entry['state'] = {'APPROVE': 'APPROVED', 'COMMENT': 'COMMENTED',
                                  'REQUEST_CHANGES': 'CHANGES_REQUESTED'}[action['event']]
                if action['event'] in ('APPROVE','REQUEST_CHANGES'):
                    report['decision']=action['event']
            if entry not in report['own_discussion_entries']:
                report['own_discussion_entries'].append(entry)
        actions = list(result.get('actions', []))
        findings = result.get('findings', [])
        normalize = lambda value: re.sub(r'\s+', ' ', redact(value)).strip().lower()
        public_body = lambda value: normalize(re.sub(r'<!--\s*headroom-agentops:[^>]*-->', '', value))
        known_bodies = set()
        if actions or findings or result.get('determination_required'):
            live = prepared_current or read_pull(self.github, job['number'])
            known_bodies = {public_body(item.get('body') or '')
                            for field in ('comments', 'reviews', 'review_comments')
                            for item in live.get(field, [])}
        if findings:
            live = prepared_current or read_pull(self.github, job['number'])
            known = normalize('\n'.join(item.get('body') or ''
                                       for field in ('comments', 'reviews', 'review_comments')
                                       for item in live.get(field, [])))
            fresh_findings = [f for f in findings if f.get('novel', True) is not False
                              and normalize(f['description']) not in known]
            if not fresh_findings:
                # A required decision is an internal obligation, not permission
                # to repeat findings that the discussion already contains.
                actor = self.github.authenticated_user()['login']
                repeated_bodies = {normalize(f['description']) for f in findings}
                repeated_bodies.add(normalize(determination(result, live['author'], actor)['body']))
                actions = [a for a in actions if a['kind'] not in ('comment', 'review')
                           or a.get('event') == 'APPROVE'
                           or normalize(a.get('body', '')) not in repeated_bodies]
            determination_result = {**result, 'findings': fresh_findings}
        else:
            determination_result = result
        if result.get('determination_required') and not any(a['kind'] == 'review' for a in actions):
            live = prepared_current or read_pull(self.github,job['number'])
            actor = self.github.authenticated_user()['login']
            if not has_determination(live, result, actor):
                proposed=determination(determination_result, live['author'], actor)
                if proposed.get('event') == 'APPROVE' and findings:
                    pass  # Filtering old findings cannot qualify a new approval.
                elif proposed.get('event') != 'COMMENT' or determination_result.get('findings'):
                    actions.append(proposed)
        actions = [action for action in actions
                   if action['kind'] not in ('comment', 'review')
                   or action.get('event') == 'APPROVE'
                   or public_body(action.get('body', '')) not in known_bodies
                   or self.ledger.action(self.ledger.intent(job['id'], action))['state'] in ('sent', 'sending')]
        if result.get('require_decision') and not any(a['kind']=='review' and a.get('event') in
                                                    ('APPROVE','REQUEST_CHANGES') for a in actions):
            report['held'].append({'action':'final_review','reasons':['A qualified approval or concrete changes request is still required']})
        if not actions and result.get('findings') and not result.get('require_decision'):
            current = read_pull(self.github,job['number'])
            existing = '\n'.join(item.get('body') or '' for field in ('comments', 'reviews', 'review_comments')
                                  for item in current.get(field, []))
            normalize = lambda value: re.sub(r'\s+', ' ', redact(value)).strip().lower()
            known = normalize(existing)
            findings = [f for f in result['findings'] if f.get('novel', True) is not False
                        and normalize(f['description']) not in known]
            if findings:
                lines = [f'Review findings for `{job["head_sha"]}` against upstream main `{job["main_sha"]}`.']
                for finding in findings:
                    location = finding['path'] + (':' + str(finding['line']) if finding['line'] > 0 else '')
                    lines.append(f'**{finding["severity"].title()} — `{location}`**\n\n'
                                 f'{finding["description"]}\n\nEvidence: {finding["evidence"]}')
                actions = [{'kind': 'comment', 'body': '\n\n'.join(lines)}]
        for action in actions:
            identity = self.ledger.intent(job['id'], action)
            recorded = self.ledger.action(identity)
            if recorded['state'] == 'sent':
                report['sent'].append(recorded['receipt'])
                remember(action, identity, recorded['receipt'])
                continue
            approving = action['kind'] == 'review' and action.get('event') == 'APPROVE'
            # Resolving/reopening a review thread need not change the REST PR timestamp.
            # Approval always consumes newly collected discussion and resolution state.
            current = read_pull(self.github,job['number']) if approving else prepared_current or read_pull(self.github,job['number'])
            if prepared_current is not None and not approving:
                # Prepared details are collected immediately by the mechanical settler.
                # Recheck the mutable PR before consuming them for one write.
                raw = self.github.request('GET', f'repos/{job["repo"]}/pulls/{job["number"]}')
                if (raw['head']['sha'] != current['head_sha'] or
                        raw['updated_at'] != current['updated_at']):
                    current = read_pull(self.github,job['number'])
            prepared_current = None
            raw_current = current
            checked_original = original
            if original.get('discussion_hash_version') == current.get('discussion_hash_version') == 2:
                current = {**current, 'discussion_hash': fingerprint(current, report['own_discussion_entries'])}
                checked_original = {**original, 'discussion_hash': fingerprint(original, report['own_discussion_entries'])}
            live_main = self.github.main_sha()
            marker = f'<!-- headroom-agentops:{identity} -->'
            if action['kind'] in ('comment', 'review'):
                actor = self.github.authenticated_user()['login']
                receipt = self._find_receipt(current, marker, action, actor)
                if receipt:
                    self.ledger.action_state(identity, 'sent', receipt)
                    report['sent'].append(receipt)
                    remember(action, identity, receipt)
                    continue
            if recorded['state'] == 'sending':
                if action['kind'] == 'push' and hasattr(self.candidate_handler, 'reconcile'):
                    receipt = self.candidate_handler.reconcile(job, current, action)
                    if receipt:
                        self.ledger.action_state(identity, 'sent', receipt)
                        report['sent'].append(receipt)
                        continue
                if action['kind'] == 'ci' and hasattr(self.ci_handler, 'reconcile'):
                    receipt = self.ci_handler.reconcile(job, current, action, recorded['receipt'])
                    if receipt:
                        self.ledger.action_state(identity, 'sent', receipt)
                        report['sent'].append(receipt)
                        continue
                # An absent marker immediately after a lost response is not proof of failure.
                report['held'].append({'action': identity, 'reasons': ['Ambiguous prior write; reconciliation required']})
                continue
            reasons = revision_gate(checked_original, current, job['main_sha'], live_main)
            notices = self.ledger.notices(job['repo'], job['number'])
            if ('reviewed_notice_ids' in result and
                    {n['id'] for n in notices} - set(result['reviewed_notice_ids'])):
                reasons.append('New shared evidence requires review before publication')
            kind = action['kind']
            if kind not in ('comment', 'review', 'push', 'ci'):
                reasons.append('Unsupported action; merging is never authorized')
            if kind == 'review':
                event = action.get('event')
                if event not in ('COMMENT', 'APPROVE', 'REQUEST_CHANGES'):
                    reasons.append('Unsupported review event')
                if event == 'REQUEST_CHANGES' and current['author'].lower() in ('dependabot[bot]', 'dependabot'):
                    reasons.append('Dependabot PRs require maintainer fixes, never change requests')
                if event == 'APPROVE':
                    if (result.get('outcome') != 'ready' or
                            result.get('publication_qualification', result.get('outcome')) != 'ready'):
                        reasons.append('Approval requires centrally qualified readiness')
                    reasons.extend(gate(checked_original, current, job['main_sha'], live_main, result, notices))
                    if current['author'].lower() == 'jerrettdavis':
                        reasons.append('Owner PR requires independent human review')
                    if current['author'].lower() == actor.lower():
                        reasons.append('Authenticated maintainer cannot approve their own PR')
            if kind in ('push', 'ci'):
                if (kind == 'ci' and 'reviewed_checks_hash' in result and
                        result['reviewed_checks_hash'] != current.get('checks_hash')):
                    reasons.append('CI evidence changed since the execution request')
                source_review = result.get('source_review', {})
                if (source_review.get('manifest_hash') != current.get('workflow_manifest_hash') or
                        not current.get('workflow_manifest_hash') or source_review.get('verdict') != 'clear' or
                        not source_review.get('rationale', '').strip() or not source_review.get('evidence')):
                    reasons.append('Execution/publication requires explicit exact-source provenance review')
                if result.get('publication_qualification') in ('stale', 'needs_followup', 'failed', 'cancelled'):
                    reasons.append('Evidence needs follow-up before code or CI publication')
                if any(n['kind'] in ('security', 'policy') for n in notices):
                    reasons.append('Active execution/publication hold')
                if kind == 'push' and not self.candidate_handler:
                    reasons.append('Candidate publisher is not configured')
                if kind == 'ci' and not self.ci_handler:
                    reasons.append('Screened CI publisher is not configured')
            if approving and not reasons:
                try:
                    # Full detail collection can be slow. Recheck threads at the write
                    # boundary, after CI/source and all other remote qualification reads.
                    threads = self.github.review_threads(job['number'], expected_head=job['head_sha'])
                    thread_reasons = devin_review_holds({**current, 'threads': threads})
                except (ValueError, RuntimeError, KeyError, TypeError, AttributeError, OSError):
                    reasons.append('Current review thread resolution could not be verified')
                else:
                    reasons.extend(thread_reasons)
                    if threads != current.get('threads', []):
                        reasons.append('Review threads changed before approval')
            if reasons:
                receipt = {'action': identity, 'reasons': list(dict.fromkeys(reasons))}
                self.ledger.action_state(identity, 'held', receipt)
                report['held'].append(receipt)
                continue
            before = None
            if kind == 'ci':
                run = next((r for r in current.get('workflows', []) if r['id'] == action.get('workflow_id')), {})
                before = {'run_attempt': run.get('run_attempt', 1), 'status': run.get('status')}
            self.ledger.action_state(identity, 'sending', before)
            try:
                if kind == 'comment':
                    receipt = self.github.request('POST', f'repos/{job["repo"]}/issues/{job["number"]}/comments',
                                                  {'body': redact(action['body']) + '\n\n' + marker})
                elif kind == 'review':
                    receipt = self.github.request('POST', f'repos/{job["repo"]}/pulls/{job["number"]}/reviews',
                                                  {'body': redact(action['body']) + '\n\n' + marker,
                                                   'event': action['event'], 'commit_id': job['head_sha']})
                elif kind == 'push':
                    receipt = self.candidate_handler({**self.ledger.job(job['id']), 'result': result}, raw_current, action)
                else:
                    receipt = self.ci_handler(job, current, action)
            except RejectedWrite as exc:
                receipt = {'action': identity, 'reasons': [str(exc)], 'rejected': True}
                self.ledger.action_state(identity, 'failed', receipt)
                report['held'].append(receipt)
                continue
            self.ledger.action_state(identity, 'sent', receipt)
            report['sent'].append(receipt)
            remember(action, identity, receipt)
            # Never relabel newly fetched evidence as worker-reviewed after our own write.
            if kind == 'push':
                report['held'].append({'action': identity, 'reasons': ['Published candidate requires fresh exact-head qualification']})
                break
        return report

"""Local, read-only reporting over a consistent ledger snapshot."""

import json
import hashlib
import math
import re
import sqlite3
import time
from collections import Counter, defaultdict
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .redaction import redact


def decode(value):
    return json.loads(value) if value else {}


def number(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def normalize_usage(raw):
    if 'modelMetrics' not in raw:
        return raw
    usage = {}
    aliases = {'inputTokens': 'input_tokens', 'outputTokens': 'output_tokens',
               'cacheReadTokens': 'cached_input_tokens', 'cacheWriteTokens': 'cache_creation_input_tokens',
               'reasoningTokens': 'reasoning_output_tokens'}
    for model in raw['modelMetrics'].values():
        for source, target in aliases.items():
            value = number(model.get('usage', {}).get(source))
            if value is not None:
                usage[target] = usage.get(target, 0) + value
    credits = number(raw.get('totalNanoAiu'))
    if credits is not None:
        usage['ai_credits'] = credits / 1_000_000_000
    return usage


def check_status(pr):
    latest = {}
    for kind, rows in (('check', pr.get('checks') or []), ('status', pr.get('statuses') or [])):
        for row in rows:
            key = (kind, row.get('context', row.get('name')), (row.get('app') or {}).get('id'))
            if key not in latest or row.get('id', 0) > latest[key].get('id', 0):
                latest[key] = row
    conclusions = [r.get('conclusion') or r.get('state') or r.get('status') for r in latest.values()]
    if not conclusions:
        return 'unknown'
    if any(c in ('failure', 'failed', 'error', 'timed_out', 'cancelled', 'action_required', 'startup_failure') for c in conclusions):
        return 'failed'
    if any(c in (None, 'pending', 'in_progress', 'queued', 'waiting', 'requested') for c in conclusions):
        return 'pending'
    if all(c in ('skipped', 'neutral') for c in conclusions):
        return 'skipped'
    return 'passed' if all(c in ('success', 'skipped', 'neutral') for c in conclusions) else 'unknown'


def usage_totals(jobs, attempts):
    usage = {'input_tokens': 0, 'output_tokens': 0, 'cached_input_tokens': 0,
             'cache_creation_input_tokens': 0, 'reasoning_output_tokens': 0,
             'cost_usd': 0, 'reported_attempts': 0, 'cost_reported_attempts': 0,
             'ai_credits': 0, 'credits_reported_attempts': 0,
             'unknown_attempts': 0, 'reused_attempts': 0}
    # Terminal attempts are durable even after retries. The current result is a
    # fallback only: reclassification/reuse must not double count model spend.
    executions = {(a['job_id'], a['attempt']): decode(a['result']).get('execution', {}) for a in attempts}
    for job in jobs:
        if job['attempt']:
            executions.setdefault((job['id'], job['attempt']),
                                  {} if job['state'] in ('running', 'queued') else decode(job['result']).get('execution', {}))
    for execution in executions.values():
        if execution.get('reused'):
            usage['reused_attempts'] += 1
            continue
        measured = execution.get('usage')
        if not isinstance(measured, dict) or not measured:
            usage['unknown_attempts'] += 1
            continue
        measured = normalize_usage(measured)
        if not any(number(measured.get(key)) is not None for key in ('input_tokens', 'output_tokens')):
            usage['unknown_attempts'] += 1
            continue
        usage['reported_attempts'] += 1
        for key in ('input_tokens', 'output_tokens', 'cached_input_tokens',
                    'cache_creation_input_tokens', 'reasoning_output_tokens'):
            # Claude uses cache_read_input_tokens; do not count both aliases.
            value = measured.get(key, measured.get('cache_read_input_tokens') if key == 'cached_input_tokens' else None)
            usage[key] += number(value) or 0
        cost = number(measured.get('cost_usd'))
        if cost is not None:
            usage['cost_usd'] += cost
            usage['cost_reported_attempts'] += 1
        credits = number(measured.get('ai_credits'))
        if credits is not None:
            usage['ai_credits'] += credits
            usage['credits_reported_attempts'] += 1
    return usage


def report(path, run_id=None, compact=False):
    """Never initialize/migrate the ledger, contact GitHub, or inspect auth files."""
    path = Path(path).resolve()
    db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        db.execute('BEGIN')
        runs = [dict(r) for r in db.execute(
            'SELECT r.id,r.created,r.stopped,s.repo,(SELECT count(*) FROM jobs j WHERE j.run_id=r.id) AS total FROM runs r '
            'JOIN snapshots s ON s.id=r.snapshot_id ORDER BY r.created DESC')]
        if run_id not in (None, 'all') and not any(r['id'] == run_id for r in runs):
            raise KeyError('Unknown run')
        selected = run_id or 'all'
        all_view = selected == 'all'
        inputs_query = 'SELECT r.id,r.config,s.data FROM runs r JOIN snapshots s ON s.id=r.snapshot_id'
        run_inputs = {r['id']: {'snapshot': decode(r['data']), 'config': decode(r['config'])}
                      for r in db.execute(inputs_query if all_view else inputs_query + ' WHERE r.id=?',
                                          () if all_view else (selected,))}
        if all_view:
            jobs = [dict(r) for r in db.execute('SELECT * FROM jobs ORDER BY created,id')]
            attempts = [dict(r) for r in db.execute('SELECT * FROM job_attempts')]
            actions = [dict(r) for r in db.execute('SELECT * FROM actions ORDER BY updated DESC')]
        else:
            jobs = [dict(r) for r in db.execute('SELECT * FROM jobs WHERE run_id=? ORDER BY created,id', (selected,))]
            attempts = [dict(r) for r in db.execute(
                'SELECT a.* FROM job_attempts a JOIN jobs j ON j.id=a.job_id WHERE j.run_id=?', (selected,))]
            actions = [dict(r) for r in db.execute(
                'SELECT a.* FROM actions a JOIN jobs j ON j.id=a.job_id WHERE j.run_id=? ORDER BY a.updated DESC', (selected,))]
        snapshot = run_inputs.get(runs[0]['id'] if all_view and runs else selected, {}).get('snapshot', {})
    finally:
        db.close()
    now = time.time()
    usage = usage_totals(jobs, attempts)
    attempts_by_job = defaultdict(list)
    attempts_by_run = defaultdict(list)
    jobs_by_run = defaultdict(list)
    by_id = {j['id']: j for j in jobs}
    for attempt in attempts:
        attempts_by_job[attempt['job_id']].append(attempt)
        attempts_by_run[by_id[attempt['job_id']]['run_id']].append(attempt)
    for job in jobs:
        jobs_by_run[job['run_id']].append(job)
    public_jobs = []
    prs = {identity: {p['number']: p for p in record['snapshot'].get('prs', [])}
           for identity, record in run_inputs.items()}
    run_created = {r['id']: r['created'] for r in runs}
    latest_ids = {}
    if compact and all_view:
        for job in jobs:
            latest_ids[(job['repo'], job['number'])] = job['id']
    for job in jobs:
        result = {} if job['state'] in ('running', 'queued') else decode(job['result'])
        public_jobs.append({key: job[key] for key in
                            ('id', 'run_id', 'number', 'repo', 'head_sha', 'main_sha', 'state', 'stale', 'attempt', 'created', 'heartbeat')})
        public_jobs[-1].update(summary=result.get('summary', result.get('reason', result.get('error', ''))),
                               result=result, heartbeat_age_seconds=round(now - job['heartbeat']) if job['heartbeat'] else None)
        pr = prs.get(job['run_id'], {}).get(job['number'], {})
        if compact:
            public_jobs[-1]['detail_revision'] = hashlib.sha256((job['result'] or '').encode()).hexdigest()
            pr = {k: v for k, v in pr.items() if k in
                  ('number', 'title', 'url', 'author', 'head_ref', 'base_ref', 'draft',
                   'mergeable', 'merge_state', 'review_decision')}
            public_jobs[-1]['result'] = {k: v for k, v in result.items() if k in
                                         ('evidence_record', 'stopped_before_dispatch', 'reason')}
            if 'evidence_record' in result:
                public_jobs[-1]['result']['evidence_record'] = bool(result['evidence_record'])
        config = run_inputs[job['run_id']]['config']
        handle = decode(job['handle'])
        public_jobs[-1].update(pr=pr, run_created=run_created[job['run_id']],
                               pr_key=f"{job['repo']}#{job['number']}", session_id=handle.get('session_id'),
                               agent=config.get('harness'), model=config.get('model'),
                               started_at=handle.get('started_at'),
                               execution=result.get('execution', {}))
        public_jobs[-1]['usage'] = normalize_usage(result.get('execution', {}).get('usage') or {})
        public_jobs[-1]['attempts'] = [
            {'attempt': a['attempt'], 'state': a['state'], 'finished': a['finished'],
             'session_id': decode(a['handle']).get('session_id'),
             'execution': decode(a['result']).get('execution', {}),
             'usage': normalize_usage(decode(a['result']).get('execution', {}).get('usage') or {})}
            for a in attempts_by_job[job['id']]]
        observed = (saved_pr(path.parent, handle.get('session_id'))
                    if not compact or not all_view or latest_ids[(job['repo'], job['number'])] == job['id']
                    else {})
        public_jobs[-1]['observed'] = {k: observed.get(k) for k in
                                     ('head_sha', 'checks', 'statuses', 'workflows', 'mergeable', 'merge_state', 'review_decision')}
        public_jobs[-1]['ci'] = check_status(observed) if observed.get('head_sha') == job['head_sha'] else 'unknown'
        if compact:
            public_jobs[-1]['observed'] = {k: observed.get(k) for k in
                                          ('head_sha', 'mergeable', 'merge_state', 'review_decision')}
            public_jobs[-1].pop('execution', None)
            public_jobs[-1].pop('attempts', None)
    public_actions = []
    for action in actions:
        data, receipt = decode(action['data']), decode(action['receipt'])
        if data.get('kind') not in ('comment', 'review'):
            continue
        job = by_id[action['job_id']]
        public_actions.append({'id': action['id'], 'job_id': job['id'], 'run_id': job['run_id'],
                               'run_created': run_created[job['run_id']], 'head_sha': job['head_sha'],
                               'number': job['number'], 'repo': job['repo'],
                               'state': action['state'], 'kind': data['kind'], 'body': data.get('body', ''),
                               'updated': action['updated'], 'url': receipt.get('html_url'),
                               'reasons': receipt.get('reasons', [])})
    posted_comments = sum(a['state'] == 'sent' for a in public_actions)
    if compact:
        action_versions = defaultdict(list)
        for action in public_actions:
            action_versions[action['job_id']].append(action)
        for job in public_jobs:
            job['detail_revision'] = hashlib.sha256(json.dumps(
                [job['detail_revision'], action_versions[job['id']]], sort_keys=True).encode()).hexdigest()
        public_actions = public_actions[:6]
    job_count = len(public_jobs)
    if all_view:
        grouped = {}
        for job in public_jobs:
            grouped.setdefault((job['repo'], job['number']), []).append(job)
        public_jobs = []
        for records in grouped.values():
            records.sort(key=lambda j: (j['created'], j['id']), reverse=True)
            latest = {**records[0], 'sessions': records,
                      'session_count': len({j['run_id'] for j in records})}
            if compact:
                latest['detail_revision'] = hashlib.sha256(''.join(
                    record['detail_revision'] for record in records).encode()).hexdigest()
                latest['has_prior_analysis'] = any(j['result'].get('evidence_record') for j in records)
                latest['sessions'] = [{k: v for k, v in record.items() if k in
                                       ('id', 'run_id', 'run_created', 'created', 'head_sha', 'state',
                                        'attempt', 'session_id', 'result', 'agent', 'model', 'number',
                                        'repo', 'heartbeat_age_seconds', 'started_at', 'usage', 'ci',
                                        'main_sha', 'summary', 'stale', 'heartbeat')}
                                      for record in records if record['id'] == latest['id'] or record['state'] == 'running']
            public_jobs.append(latest)
        public_jobs.sort(key=lambda j: (j['created'], j['id']), reverse=True)
    session_usage = [{'run_id': run['id'], 'created': run['created'], 'repo': run['repo'],
                      'usage': usage_totals(jobs_by_run[run['id']], attempts_by_run[run['id']])}
                     for run in runs if all_view or run['id'] == selected]
    states = dict(Counter(j['state'] for j in public_jobs))
    return {'generated': now, 'collected_at': snapshot.get('collected_at'), 'runs': runs,
            'selected_run': selected, 'jobs': public_jobs, 'job_count': job_count,
            'actions': public_actions, 'posted_comments': posted_comments,
            'usage': usage, 'session_usage': session_usage,
            'active_prs': len({(j['repo'], j['number']) for j in jobs if j['state'] == 'running'}),
            'states': states, 'total': len(public_jobs),
            'finished': sum(j['state'] not in ('queued', 'running') for j in public_jobs),
            'stale': sum(bool(j['stale']) for j in public_jobs)}



def artifact(root, identity):
    if not isinstance(identity, str) or not re.fullmatch('[a-f0-9]{64}', identity):
        raise ValueError('Invalid evidence hash')
    target = root / 'evidence' / (identity + '.json')
    if target.is_symlink() or not target.resolve().is_relative_to(root.resolve()):
        raise ValueError('Evidence outside state directory')
    raw = target.read_bytes()
    if hashlib.sha256(raw).hexdigest() != identity:
        raise ValueError('Evidence hash mismatch')
    return json.loads(raw)


def saved_pr(root, session, raw=False):
    if not isinstance(session, str) or not re.fullmatch('[a-f0-9-]{36}', session):
        return {}
    target = root / 'jobs' / session / 'input' / 'packet.json'
    try:
        if target.is_symlink() or not target.resolve().is_relative_to(root.resolve()):
            return {}
        packet = json.loads(target.read_text(encoding='utf8'))
        record = artifact(root, packet['raw_api_evidence' if raw else 'evidence']['sha256'])
        return record.get('pr', record)
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def detail(path, job_id, diffs=False, all_sessions=False):
    path = Path(path).resolve()
    db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    try:
        db.execute('BEGIN')
        row = db.execute('SELECT j.*,r.created AS run_created FROM jobs j JOIN runs r ON r.id=j.run_id WHERE j.id=?',
                         (job_id,)).fetchone()
        if not row:
            raise KeyError('Unknown job')
        job = dict(row)
        records = [dict(r) for r in db.execute(
            'SELECT j.*,r.created AS run_created FROM jobs j JOIN runs r ON r.id=j.run_id '
            'WHERE j.repo=? AND j.number=? ORDER BY j.created DESC,j.id DESC',
            (job['repo'], job['number']))] if all_sessions else []
        actions = []
        for row in db.execute(
                'SELECT a.*,j.run_id,j.head_sha,j.number,j.repo,r.created AS run_created '
                'FROM actions a JOIN jobs j ON j.id=a.job_id JOIN runs r ON r.id=j.run_id '
                'WHERE j.repo=? AND j.number=? AND (? OR j.run_id=?) ORDER BY a.updated DESC',
                (job['repo'], job['number'], all_sessions, job['run_id'])):
            data, receipt = decode(row['data']), decode(row['receipt'])
            if data.get('kind') in ('comment', 'review'):
                actions.append({**{k: row[k] for k in ('id', 'job_id', 'run_id', 'run_created',
                                                     'head_sha', 'number', 'repo', 'state', 'updated')},
                                'kind': data['kind'], 'body': data.get('body', ''),
                                'url': receipt.get('html_url'), 'reasons': receipt.get('reasons', [])})
    finally:
        db.close()
    response = job_detail(path, job, diffs)
    response['actions'] = actions
    if all_sessions:
        response['sessions'] = [dict(job_detail(path, record, diffs),
            job_id=record['id'], run_id=record['run_id'], run_created=record['run_created'],
            head_sha=record['head_sha'], state=record['state'], stale=record['stale'])
            for record in records]
    return response


def job_detail(path, job, diffs):
    pr = saved_pr(path.parent, decode(job['handle']).get('session_id'))
    result = {} if job['state'] in ('running', 'queued') else decode(job['result'])
    db = sqlite3.connect(Path(path).as_uri() + '?mode=ro', uri=True)
    try:
        db.row_factory = sqlite3.Row
        attempts = [dict(row) for row in db.execute('SELECT * FROM job_attempts WHERE job_id=?', (job['id'],))]
        config = decode(db.execute('SELECT config FROM runs WHERE id=?', (job['run_id'],)).fetchone()[0])
        if not pr:
            snapshot = decode(db.execute('SELECT s.data FROM runs r JOIN snapshots s ON s.id=r.snapshot_id '
                                         'WHERE r.id=?', (job['run_id'],)).fetchone()[0])
            pr = next((p for p in snapshot.get('prs', [])
                       if p.get('number') == job['number'] and p.get('head_sha') == job['head_sha']), {})
    finally:
        db.close()
    response = {'pr': pr, 'result': result, 'files': pr.get('files', []),
                **{k: job[k] for k in ('id', 'run_id', 'run_created', 'head_sha', 'main_sha', 'state',
                                     'stale', 'attempt', 'created', 'number', 'repo')},
                'session_id': decode(job['handle']).get('session_id'),
                'started_at': decode(job['handle']).get('started_at'),
                'agent': config.get('harness'), 'model': config.get('model'),
                'usage': normalize_usage(result.get('execution', {}).get('usage') or {}),
                'ci': check_status(pr) if pr.get('head_sha') == job['head_sha'] else 'unknown',
                'summary': result.get('summary', result.get('reason', result.get('error', ''))),
                'observed': {k: pr.get(k) for k in ('head_sha', 'checks', 'statuses', 'workflows',
                                                 'mergeable', 'merge_state', 'review_decision')},
                'execution': result.get('execution', {}),
                'attempts': [{'attempt': a['attempt'], 'state': a['state'], 'finished': a['finished'],
                              'session_id': decode(a['handle']).get('session_id'),
                              'execution': decode(a['result']).get('execution', {}),
                              'usage': normalize_usage(decode(a['result']).get('execution', {}).get('usage') or {})}
                             for a in attempts]}
    if diffs:
        # Compact model-facing evidence intentionally strips patches. The raw
        # artifact retains them without refetching a potentially newer PR head.
        raw = saved_pr(path.parent, decode(job['handle']).get('session_id'), raw=True)
        if (raw.get('number') == job['number'] and raw.get('head_sha') == job['head_sha']
                and isinstance(raw.get('files'), list)):
            response['files'] = raw['files']
        elif any('patch' not in file for file in response['files']):
            response['pr_diff_error'] = 'Saved PR patch evidence is unavailable or does not match this reviewed commit.'
        try:
            response['candidate_diff'] = candidate_diff(path.parent, result, job)
        except Exception:
            response['diff_error'] = 'Candidate diff unavailable. The exported bundle may require an unavailable base revision.'
        session = decode(job['handle']).get('session_id')
        if isinstance(session, str) and re.fullmatch('[a-f0-9-]{36}', session):
            patch = path.parent / 'jobs' / session / 'output' / 'uncommitted.patch'
            if patch.is_file() and not patch.is_symlink() and patch.resolve().is_relative_to(path.parent):
                response['uncommitted_diff'] = patch.read_text(encoding='utf8', errors='replace')
    return response


def candidate_diff(root, result, job):
    archive = result.get('candidate_archive')
    if not archive:
        return None
    return archived_diff(str(root), archive['sha256'], job['head_sha'], job['repo'])


@lru_cache(maxsize=32)
def archived_diff(root, identity, expected_head, repository):
    import base64
    import os
    import subprocess
    import tempfile
    record = artifact(Path(root), identity)
    if record.get('head_sha') != expected_head:
        raise ValueError('Candidate head mismatch')
    head, candidate = record['head_sha'], record['candidate_sha']
    if not all(re.fullmatch('[a-f0-9]{40}', s) for s in (head, candidate)):
        raise ValueError('Invalid candidate revision')
    # Import objects only into a disposable bare repository; never check out or
    # execute candidate code, filters, textconv, hooks, or external diff drivers.
    with tempfile.TemporaryDirectory(prefix='agentops-diff-') as directory:
        bundle = Path(directory) / 'candidate.bundle'
        bundle.write_bytes(base64.b64decode(record['bundle_base64'], validate=True))
        repo = Path(directory) / 'objects.git'
        def git(*args):
            env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
            env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0')
            completed = subprocess.run(['git', '-c', f'core.hooksPath={os.devnull}', *args],
                                       capture_output=True, timeout=60, check=True, env=env,
                                       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            return completed.stdout.decode('utf8', errors='replace')
        git('init', '--bare', str(repo))
        if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository):
            raise ValueError('Invalid repository')
        # Incremental bundles omit the base commit. Read it from GitHub only
        # when the user opens diffs; all imported objects stay disposable.
        git('-C', str(repo), 'fetch', '--depth=1', '--no-tags',
            f'https://github.com/{repository}.git', head)
        git('-C', str(repo), 'fetch', '--no-tags', str(bundle), 'refs/heads/agentops-candidate')
        return git('-C', str(repo), 'diff', '--no-ext-diff', '--no-textconv', '--no-color', head, candidate)


def make_server(path, host='127.0.0.1', port=8765, config=None, usage_reader=None, usage_identity_reader=None,
                priority_monitor=None, stack_service=None, benchmark_service=None, maintenance_service=None):
    if host not in ('127.0.0.1', 'localhost', '::1'):
        raise ValueError('The panel binds to loopback only')
    page = Path(__file__).with_name('panel.html')
    assets = {
        '/ui/api.js': (page.parent / 'ui' / 'api.js', 'text/javascript; charset=utf-8'),
        '/ui/loading.js': (page.parent / 'ui' / 'loading.js', 'text/javascript; charset=utf-8'),
        '/ui/feedback.js': (page.parent / 'ui' / 'feedback.js', 'text/javascript; charset=utf-8'),
        '/ui/feedback.css': (page.parent / 'ui' / 'feedback.css', 'text/css; charset=utf-8'),
        '/ui/maintenance.js': (page.parent / 'ui' / 'maintenance.js', 'text/javascript; charset=utf-8'),
        '/ui/maintenance.css': (page.parent / 'ui' / 'maintenance.css', 'text/css; charset=utf-8'),
        '/ui/benchmark-measured.js': (page.parent / 'ui' / 'benchmark-measured.js', 'text/javascript; charset=utf-8'),
        '/ui/benchmark-sources.js': (page.parent / 'ui' / 'benchmark-sources.js', 'text/javascript; charset=utf-8'),
        '/ui/benchmark-studio.js': (page.parent / 'ui' / 'benchmark-studio.js', 'text/javascript; charset=utf-8'),
        '/ui/benchmarking.js': (page.parent / 'ui' / 'benchmarking.js', 'text/javascript; charset=utf-8'),
        '/ui/benchmarking.css': (page.parent / 'ui' / 'benchmarking.css', 'text/css; charset=utf-8'),
        '/ui/marked.js': (page.parent / 'ui' / 'marked.js', 'text/javascript; charset=utf-8'),
        '/ui/purify.js': (page.parent / 'ui' / 'purify.js', 'text/javascript; charset=utf-8'),
        '/ui/markdown.js': (page.parent / 'ui' / 'markdown.js', 'text/javascript; charset=utf-8'),
        '/ui/merge-priority.js': (page.parent / 'ui' / 'merge-priority.js', 'text/javascript; charset=utf-8'),
        '/ui/stacking.js': (page.parent / 'ui' / 'stacking.js', 'text/javascript; charset=utf-8'),
        '/brand/icon.svg': (page.parent / 'brand' / 'icon.svg', 'image/svg+xml'),
        '/brand/icon.ico': (page.parent / 'brand' / 'icon.ico', 'image/x-icon'),
        '/favicon.ico': (page.parent / 'brand' / 'icon.ico', 'image/x-icon'),
        '/brand/icon-180.png': (page.parent / 'brand' / 'icon-180.png', 'image/png'),
        '/brand/icon-192.png': (page.parent / 'brand' / 'icon-192.png', 'image/png'),
        '/brand/icon-512.png': (page.parent / 'brand' / 'icon-512.png', 'image/png'),
    }
    import secrets
    from .launch import Launcher
    from .cli import DEFAULTS
    launcher = Launcher(path, config or DEFAULTS)
    from .maintenance_service import MaintenanceService
    maintenance = maintenance_service or MaintenanceService(path, launcher.config, launcher.github)
    from .merge_priority import PriorityMonitor, collect_priority
    comparisons = {}
    priority = priority_monitor or PriorityMonitor(lambda: collect_priority(launcher.github, comparisons))
    from .stack_service import StackService
    stack_holder = [stack_service]
    import threading
    stack_lock = threading.Lock()
    benchmark_holder = [benchmark_service]
    benchmark_lock = threading.Lock()
    from .benchmark_sources import Sources
    benchmark_sources = Sources(launcher.github)
    from .benchmark_models import Models
    benchmark_models = Models()
    def benchmarks():
        from .benchmark_service import BenchmarkService
        with benchmark_lock:
            if benchmark_holder[0] is None:
                benchmark_holder[0] = BenchmarkService(path)
            return benchmark_holder[0]
    def stacks():
        with stack_lock:
            if stack_holder[0] is None:
                stack_holder[0] = StackService(path, launcher.config, launcher.github)
            return stack_holder[0]
    from .automation import AutoReview
    launcher.resume_saved_runs()
    automation = AutoReview(launcher)
    from .allowance_monitor import AllowanceMonitor
    from .provider_usage import authentication_fingerprint, read_usage
    allowances = AllowanceMonitor(path, launcher.config, reader=usage_reader or read_usage,
                                  identity_reader=usage_identity_reader or authentication_fingerprint)
    token = secrets.token_urlsafe(32)

    import gzip
    from .panel_snapshot import ReportSnapshot

    def compact_body(run_id=None):
        return redact(json.dumps(report(path, run_id, compact=True), ensure_ascii=False,
                                 separators=(',', ':'))).encode()

    report_snapshot = None
    full_report_holder = [None]
    full_report_access = [0]
    full_report_lock = threading.Lock()

    def ledger_revision():
        files = (Path(path), Path(str(path) + '-wal'))
        revision = []
        for file in files:
            try:
                stat = file.stat()
                revision.append((stat.st_mtime_ns, stat.st_size))
            except FileNotFoundError:
                revision.append(None)
        return tuple(revision)

    def full_report_snapshot():
        with full_report_lock:
            if full_report_holder[0] is not None and time.monotonic() - full_report_access[0] > 30:
                full_report_holder[0].close()
                full_report_holder[0] = None
            full_report_access[0] = time.monotonic()
            if full_report_holder[0] is None:
                full_report_holder[0] = ReportSnapshot(
                    lambda: gzip.compress(redact(json.dumps(report(path), ensure_ascii=False)).encode(),
                                          compresslevel=1), revision=ledger_revision,
                    active=lambda: time.monotonic() - full_report_access[0] <= 30)
            return full_report_holder[0]

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            origin = self.headers.get('Origin')
            host = self.headers.get('Host', '')
            try:
                valid_host = urlsplit('//' + host).hostname in ('127.0.0.1', 'localhost', '::1')
            except ValueError:
                valid_host = False
            if (not valid_host or origin != 'http://' + host or
                    not secrets.compare_digest(self.headers.get('X-Launch-Token', ''), token)):
                self.send_error(403, 'Same-origin launch token required')
                return
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 65536:
                    raise ValueError('Invalid request size')
                payload = json.loads(self.rfile.read(size))
                if not isinstance(payload, dict):
                    raise ValueError('JSON object required')
                if self.path == '/api/preview':
                    result = launcher.preview(payload)
                elif self.path == '/api/launch':
                    result = launcher.launch(payload)
                elif self.path == '/api/automation':
                    result = automation.configure(payload)
                elif self.path.startswith('/api/maintenance/'):
                    result = maintenance.dispatch(self.path.rsplit('/', 1)[-1], payload)
                elif self.path == '/api/allowances':
                    result = allowances.configure(payload)
                elif self.path == '/api/stacks/prepare':
                    result = stacks().prepare(payload)
                elif self.path == '/api/stacks/publish':
                    result = stacks().publish(payload)
                elif self.path == '/api/stacks/refresh':
                    result = stacks().refresh(payload)
                elif self.path == '/api/benchmarks':
                    result = benchmarks().submit(payload)
                elif self.path == '/api/benchmarks/cancel':
                    result = benchmarks().cancel(payload)
                elif self.path == '/api/benchmarks/studio/draft':
                    from .benchmark_studio import Studio
                    result = Studio(benchmarks()).save_draft(payload)
                elif self.path == '/api/benchmarks/studio/preview':
                    from .benchmark_studio import preview
                    result = preview(payload)
                elif self.path == '/api/benchmarks/measured/draft':
                    from .benchmark_studio import Studio
                    result = Studio(benchmarks()).measured_draft(payload)
                elif self.path == '/api/benchmarks/measured/designs':
                    from .benchmark_studio import Studio
                    result = Studio(benchmarks()).measured_library(payload)
                elif self.path == '/api/benchmarks/measured/preview':
                    from .benchmark_experiments import preview
                    result = preview(payload)
                elif self.path == '/api/benchmarks/measured/preflight':
                    from .benchmark_experiments import preflight
                    result = preflight(payload, benchmarks())
                elif self.path == '/api/benchmarks/measured/capabilities':
                    from .benchmark_experiments import capabilities
                    result = capabilities(payload, benchmarks())
                elif self.path == '/api/benchmarks/measured/models':
                    if not isinstance(payload, dict) or set(payload) != {'provider'}:
                        raise ValueError('Choose a provider for model discovery')
                    result = benchmark_models.list(payload['provider'])
                elif self.path == '/api/benchmarks/measured/recovery-preview':
                    from .benchmark_groups import prepare_recovery
                    from .benchmark_experiments import preview
                    plan = prepare_recovery(payload, benchmarks())
                    result = {**preview(plan['design']), 'ready': True, 'resolved': plan['resolved'],
                              'lane': plan['lane'], 'charges': plan['charges'],
                              'checks': [{'id': 'recovery', 'ready': True,
                                          'description': 'Verified completed cells are preserved; unresolved remote executions are collected before any replacement request.'}]}
                elif self.path == '/api/benchmarks/studio/sources':
                    if not isinstance(payload, dict) or set(payload) - {'repository', 'query', 'page', 'kind'}:
                        raise ValueError('Unknown source search settings')
                    result = benchmark_sources.search(payload.get('repository', launcher.config.get('repo', '')),
                                                      payload.get('query', ''), payload.get('page', 1), payload.get('kind', 'commits'))
                elif self.path == '/api/benchmarks/studio/artifacts':
                    if not isinstance(payload, dict) or set(payload) - {'repository', 'sha', 'page'}:
                        raise ValueError('Unknown artifact search settings')
                    result = benchmark_sources.artifacts(payload.get('repository', launcher.config.get('repo', '')),
                                                         payload.get('sha'), payload.get('page', 1))
                else:
                    self.send_error(404)
                    return
                status = 200
            except (ValueError, TypeError, KeyError) as error:
                status, result = 400, {'error': str(error)}
            except Exception:
                status, result = 503, {'error': ('Benchmark operation unavailable. Refresh saved run status before retrying.'
                                               if self.path.startswith('/api/benchmarks') else
                                               'Maintenance unavailable. Saved operation receipts are retained; refresh before retrying.'
                                                if self.path.startswith('/api/maintenance/') else
                                               'Stack operation unavailable. Refresh saved stack status before retrying.'
                                                if self.path.startswith('/api/stacks/') else
                                                'Review launch unavailable. Check GitHub authentication and the panel configuration, then preview again.')}
            body = redact(json.dumps(result)).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            try:
                allowed = urlsplit('//' + self.headers.get('Host', '')).hostname in ('127.0.0.1', 'localhost', '::1')
            except ValueError:
                allowed = False
            if not allowed:
                self.send_error(403, 'Loopback host required')
                return
            url = urlsplit(self.path)
            status, content_type = 200, 'application/json; charset=utf-8'
            compressed = False
            cache_control, etag = 'no-store', None
            encodings = {}
            for item in self.headers.get('Accept-Encoding', '').split(','):
                name, *parameters = item.strip().split(';')
                quality = 1.0
                for parameter in parameters:
                    if parameter.strip().startswith('q='):
                        try:
                            quality = float(parameter.strip()[2:])
                        except ValueError:
                            quality = 0
                encodings[name.lower()] = quality
            accepts_gzip = encodings.get('gzip', encodings.get('*', 0)) > 0
            if url.path == '/':
                body, content_type = page.read_bytes(), 'text/html; charset=utf-8'
            elif url.path in assets:
                resource, content_type = assets[url.path]
                body = resource.read_bytes()
                cache_control = 'private, no-cache'
                etag = 'W/"' + hashlib.sha256(body).hexdigest() + '"'
                candidates = [value.strip().removeprefix('W/') for value in
                              self.headers.get('If-None-Match', '').split(',')]
                if etag.removeprefix('W/') in candidates or '*' in candidates:
                    status, body = 304, b''
            elif url.path == '/api/launcher':
                body = json.dumps({'token': token, 'repo': launcher.config['repo'],
                                   'harness': launcher.config['harness'],
                                   'model': launcher.config['model'],
                                   'concurrency': launcher.config['concurrency'],
                                   'publish': launcher.config['publish'],
                                   'automation': automation.status(compact=True) if parse_qs(url.query).get('compact') == ['1'] else automation.status(),
                                   'processes': launcher.status()}).encode()
            elif url.path == '/api/merge-priority':
                body = redact(json.dumps(priority.status(), ensure_ascii=False)).encode()
            elif url.path == '/api/maintenance':
                result = maintenance.status()
                if parse_qs(url.query).get('summary') == ['1']:
                    result = {k: result.get(k) for k in ('alert', 'settings', 'fresh')}
                body = redact(json.dumps(result, ensure_ascii=False)).encode()
            elif url.path == '/api/maintenance/source':
                if not secrets.compare_digest(self.headers.get('X-Launch-Token', ''), token):
                    status, body = 403, b'{"error":"Dashboard token required for source evidence."}'
                else:
                    try:
                        key = parse_qs(url.query).get('key', [''])[0]
                        body = redact(json.dumps(maintenance.source_review(key), ensure_ascii=False)).encode()
                    except (ValueError, KeyError):
                        status, body = 400, b'{"error":"Source candidate unavailable. Refresh the incident."}'
            elif url.path == '/api/benchmarks':
                try:
                    body = redact(json.dumps(benchmarks().status(), ensure_ascii=False, allow_nan=False)).encode()
                except (ValueError, OSError):
                    status, body = 503, b'{"error":"Benchmark status unavailable. Saved evidence is retained."}'
            elif url.path == '/api/benchmarks/studio':
                if not secrets.compare_digest(self.headers.get('X-Launch-Token', ''), token):
                    status, body = 403, b'{"error":"Dashboard token required for Studio."}'
                else:
                    from .benchmark_studio import Studio
                    try:
                        query = parse_qs(url.query)
                        studio = Studio(benchmarks())
                        result = studio.result(query['job'][0]) if 'job' in query else studio.source(query['source'][0]) if 'source' in query else studio.state()
                        if 'job' not in query and 'source' not in query:
                            result['default_repository'] = launcher.config.get('repo', '')
                        body = redact(json.dumps(result, ensure_ascii=False, allow_nan=False)).encode()
                    except (ValueError, KeyError, OSError, TypeError):
                        status, body = 400, b'{"error":"Studio data unavailable. Refresh saved jobs and try again."}'
            elif url.path == '/api/benchmarks/measured':
                if not secrets.compare_digest(self.headers.get('X-Launch-Token', ''), token):
                    status, body = 403, b'{"error":"Dashboard token required for measured experiments."}'
                else:
                    from .benchmark_studio import Studio
                    try:
                        query = parse_qs(url.query)
                        studio = Studio(benchmarks())
                        result = (studio.group_result(query['group'][0]) if 'group' in query else
                                  studio.group_plan(query['recover'][0]) if 'recover' in query else studio.measured_state())
                        body = redact(json.dumps(result, ensure_ascii=False, allow_nan=False)).encode()
                    except (ValueError, KeyError, OSError, TypeError):
                        status, body = 400, b'{"error":"Measured experiment evidence unavailable. Refresh saved groups and check their progress."}'
            elif url.path == '/api/benchmark-files':
                if not secrets.compare_digest(self.headers.get('X-Launch-Token', ''), token):
                    status, body = 403, b'{"error":"Dashboard token required for file browsing."}'
                else:
                    from .benchmark_files import list_files
                    try:
                        query = parse_qs(url.query)
                        body = json.dumps(list_files(query.get('path', [''])[0], query.get('kind', ['json'])[0]), ensure_ascii=False).encode()
                    except ValueError:
                        status, body = 400, b'{"error":"Directory unavailable. Choose another location."}'
            elif url.path == '/api/stacks':
                result = stack_holder[0].status() if stack_holder[0] else StackService.peek(path, launcher.config)
                body = redact(json.dumps(result, ensure_ascii=False)).encode()
            elif url.path == '/api/allowances':
                try:
                    body = json.dumps(allowances.status(refresh=True), allow_nan=False).encode()
                except (sqlite3.Error, ValueError, OSError):
                    status, body = 503, b'{"error":"Provider allowance status unavailable. New reviews wait while enforcement is enabled."}'
            elif url.path == '/api/report':
                try:
                    query = parse_qs(url.query)
                    run_id = query.get('run', [None])[0]
                    if query.get('compact') == ['1']:
                        if run_id in (None, 'all') and query.get('fresh') != ['1']:
                            body = report_snapshot.get()
                            compressed = True
                        else:
                            body = compact_body(run_id)
                    elif run_id in (None, 'all') and query.get('fresh') != ['1']:
                        body = full_report_snapshot().get()
                        compressed = True
                    else:
                        body = redact(json.dumps(report(path, run_id), ensure_ascii=False)).encode()
                    if compressed and not accepts_gzip:
                        body = gzip.decompress(body)
                        compressed = False
                except KeyError:
                    status, body = 404, b'{"error":"Unknown run"}'
                except (sqlite3.Error, ValueError, OSError):
                    status, body = 503, b'{"error":"Ledger unavailable. Check the state directory and ledger schema, then refresh."}'
            elif url.path == '/api/job':
                try:
                    query = parse_qs(url.query)
                    body = redact(json.dumps(detail(path, query.get('id', [''])[0], query.get('diffs') == ['1'], all_sessions=query.get('all') == ['1']), ensure_ascii=False)).encode()
                except KeyError:
                    status, body = 404, b'{"error":"Unknown job"}'
                except Exception:
                    status, body = 503, b'{"error":"Saved PR evidence or candidate diff unavailable"}'
            else:
                status, body = 404, b'{"error":"Not found"}'
            if (not compressed and status != 304 and accepts_gzip and len(body) > 1024
                    and url.path != '/api/launcher'):
                body = gzip.compress(body, compresslevel=1)
                compressed = True
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            if status != 304:
                self.send_header('Content-Length', str(len(body)))
            if compressed:
                self.send_header('Content-Encoding', 'gzip')
            self.send_header('Vary', 'Accept-Encoding')
            self.send_header('Cache-Control', cache_control)
            if etag:
                self.send_header('ETag', etag)
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' https:; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    # IPv4 is deliberate; localhost resolves to the same loopback listener.
    class PanelServer(ThreadingHTTPServer):
        def server_close(self):
            if report_snapshot is not None:
                report_snapshot.close()
            if full_report_holder[0] is not None:
                full_report_holder[0].close()
            super().server_close()

    if host == '::1':
        import socket
        class IPv6Server(PanelServer):
            address_family = socket.AF_INET6
        server = IPv6Server((host, port), Handler)
    else:
        server = PanelServer((host, port), Handler)
    server.automation = automation
    server.maintenance = maintenance
    report_snapshot = ReportSnapshot(lambda: gzip.compress(compact_body(), compresslevel=1),
                                     revision=ledger_revision)
    return server


def serve(path, host='127.0.0.1', port=8765, config=None):
    with make_server(path, host, port, config) as server:
        from .tray import start_tray
        start_tray(host, server.server_port)
        import threading
        watcher = threading.Thread(target=server.automation.run, daemon=True, name='auto-review')
        watcher.start()
        maintenance_watcher = threading.Thread(target=server.maintenance.run, daemon=True, name='maintenance-monitor')
        maintenance_watcher.start()
        print(f'Reviewer panel: http://{host}:{server.server_port} (Ctrl+C to stop)', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.automation.stop.set()
            server.maintenance.close()

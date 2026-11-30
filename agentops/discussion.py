"""Meaningful discussion identity, with narrow causal-publication exclusions."""

from .model import digest


def devin_review_holds(pr):
    """GitHub resolution state, not worker findings, controls Devin approval holds."""
    def is_devin(comment):
        author = comment.get('author') or comment.get('user') or {}
        login = author.get('login', '') if isinstance(author, dict) else author
        return str(login).strip().lower().removeprefix('app/').removesuffix('[bot]') in (
            'devin-ai-integration', 'devin-ai')

    def identities(comment):
        return {str(comment[key]) for key in ('id', 'databaseId') if comment.get(key) is not None}

    inline = [comment for comment in pr.get('review_comments', []) if is_devin(comment)]
    devin_ids = set().union(*(identities(comment) for comment in inline)) if inline else set()
    represented = set()
    reasons = []
    for thread in pr.get('threads', []):
        comments = thread.get('comments', [])
        ids = set().union(*(identities(comment) for comment in comments)) if comments else set()
        represented.update(ids)
        if thread.get('isResolved') is not True and (
                any(is_devin(comment) for comment in comments) or ids & devin_ids):
            reasons.append('Unresolved Devin review thread: ' + str(thread.get('id', 'unknown')))
    for comment in inline:
        if not identities(comment) & represented:
            reasons.append('Devin review comment resolution is unverified: ' + str(comment.get('id', 'unknown')))
    return reasons


def fingerprint(pr, omitted=()):
    known = {(entry['kind'], entry['id']): entry for entry in omitted}
    def actor(item):
        author = item.get('author') or item.get('user') or {}
        return author.get('login', 'ghost') if isinstance(author, dict) else author
    def normalize(item):
        return {**{key: item[key] for key in ('id', 'body', 'state', 'commit_id', 'path', 'line',
                    'original_line', 'diff_hunk', 'in_reply_to_id') if key in item}, 'author': actor(item)}
    def keep(item, kind):
        entry = known.get((kind, item.get('id')))
        if not entry or entry['body_hash'] != digest(item.get('body') or ''):
            return True
        return kind == 'review' and item.get('state') != entry.get('state')
    value = {'title': pr.get('title') or '', 'body': pr.get('body') or '',
             'comments': [normalize(c) for c in pr.get('comments', []) if keep(c, 'comment')],
             'reviews': [normalize(r) for r in pr.get('reviews', []) if keep(r, 'review')],
             'review_comments': [normalize(c) for c in pr.get('review_comments', [])],
             'threads': [{**{k: t[k] for k in ('id', 'isResolved', 'isOutdated', 'path', 'line') if k in t},
                          'comments': [normalize(c) for c in t.get('comments', [])]}
                         for t in pr.get('threads', [])]}
    return digest(value)

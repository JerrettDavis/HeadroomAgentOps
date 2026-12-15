import threading
import unittest

from agentops.panel_snapshot import ReportSnapshot


class ReportSnapshotTests(unittest.TestCase):
    def test_inactive_reader_does_not_rebuild_until_requested_again(self):
        paused, resumed = threading.Event(), threading.Event()
        state = {'active': True, 'revision': 1, 'builds': 0}

        def active():
            if not state['active']:
                paused.set()
            return state['active']

        def revision():
            if state['builds'] >= 2:
                resumed.set()
            return state['revision']

        def build():
            state['builds'] += 1
            return str(state['builds']).encode()

        snapshot = ReportSnapshot(build, interval=0.01, revision=revision, active=active)
        self.addCleanup(snapshot.close)
        self.assertEqual(snapshot.get(), b'1')
        state['active'] = False
        self.assertTrue(paused.wait(2))
        state['revision'] = 2
        self.assertEqual(state['builds'], 1)
        state['active'] = True
        self.assertTrue(resumed.wait(2))
        self.assertEqual(snapshot.get(), b'2')

    def test_unchanged_ledger_reuses_bytes_and_changes_or_age_rebuild(self):
        observed, rebuilt = threading.Event(), threading.Event()
        state = {'revision': 1, 'clock': 0, 'checks': 0, 'builds': 0, 'expected': 2}

        def revision():
            state['checks'] += 1
            if state['checks'] >= 4:
                observed.set()
            if state['builds'] >= state['expected']:
                rebuilt.set()
            return state['revision']

        def build():
            state['builds'] += 1
            return str(state['builds']).encode()

        snapshot = ReportSnapshot(build, interval=0.01, revision=revision,
                                  max_age=30, clock=lambda: state['clock'])
        self.addCleanup(snapshot.close)
        self.assertEqual(snapshot.get(), b'1')
        self.assertTrue(observed.wait(2))
        self.assertEqual(state['builds'], 1)
        state['revision'] = 2
        self.assertTrue(rebuilt.wait(2))
        self.assertEqual(snapshot.get(), b'2')
        state['expected'] = 3
        rebuilt.clear()
        state['clock'] = 31
        self.assertTrue(rebuilt.wait(2))
        self.assertEqual(snapshot.get(), b'3')

    def test_reads_remain_available_during_refresh_and_failures_are_visible(self):
        entered, release = threading.Event(), threading.Event()
        calls = []

        def build():
            calls.append(1)
            if len(calls) > 1:
                entered.set()
                release.wait(5)
                raise ValueError('invalid ledger')
            return b'first'

        snapshot = ReportSnapshot(build, interval=0.01)
        self.addCleanup(snapshot.close)
        self.addCleanup(release.set)
        self.assertEqual(snapshot.get(), b'first')
        self.assertTrue(entered.wait(2))
        self.assertEqual(snapshot.get(), b'first')
        release.set()
        self.assertTrue(snapshot.failed.wait(2))
        with self.assertRaises(ValueError):
            snapshot.get()

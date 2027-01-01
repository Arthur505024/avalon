"""Two writers of goals at the same moment: both answers are true afterwards (nothing written by one is lost under the other)."""
import _util  # noqa: F401  replaces HOME first
import fcntl, hashlib, os, threading, types, unittest
from unittest.mock import patch

import goals
import goals_files
import goals_talk
import test_goals_talk as T

MILE = {'name': 'A', 'short': 'a', 'state': 'next', 'needs': []}


class LostUpdate(T.GoalCase):
    def meanwhile(self, first, second):
        """Run `second` in another thread when `first` has read and is about to write. first goes on once second is done, or waits for the lock."""
        main, out, jobs, go_on, real = threading.current_thread(), {}, [], threading.Event(), goals.cs._lock

        def flock(f, how):
            if threading.current_thread() is not main:
                try:
                    return fcntl.flock(f, how | fcntl.LOCK_NB)
                except BlockingIOError:
                    go_on.set()
            return fcntl.flock(f, how)

        def other():
            try:
                out['second'] = second()
            finally:
                go_on.set()

        def lock():
            if threading.current_thread() is main and not jobs:
                jobs.append(threading.Thread(target=other, daemon=True))
                jobs[0].start()
                self.assertTrue(go_on.wait(60))
            return real()
        with patch.object(goals.cs, '_lock', lock), patch.object(goals, 'fcntl', types.SimpleNamespace(flock=flock, LOCK_EX=fcntl.LOCK_EX)):
            out['first'] = first()
            jobs[0].join(60)
        return out['first'], out['second']

    def test_two_milestones_added_at_once_both_exist(self):
        post = lambda n: self.call('POST', f'/api/v1/goals/{self.gid}/milestones', {**MILE, 'name': n})  # noqa: E731
        a, b = self.meanwhile(lambda: post('A'), lambda: post('B'))
        self.assertEqual((a[0], b[0]), (201, 201))
        self.assertEqual([m['name'] for m in goals.milestones_of(self.gid)], ['A', 'B'])
        self.assertEqual((a[1]['index'], b[1]['index']), (0, 1))

    def test_switching_off_survives_a_settings_change(self):
        self.meanwhile(lambda: goals.patch_settings(self.gid, {'purpose': 'Sail by July'}, 'arthur', 'sooner'),
                       lambda: goals.set_switch(self.gid, False, 'arthur', 'stop now'))
        g = goals.read(self.gid)['goal']
        self.assertEqual((g['on'], g['purpose'], goals.switch_state(g)['reason']), (False, 'Sail by July', 'owner'))

    def test_two_goals_opened_at_once_do_not_share_an_id(self):
        post = lambda s: self.call('POST', '/api/v1/goals', {'sentence': s})  # noqa: E731
        a, b = self.meanwhile(lambda: post('學會游泳'), lambda: post('學會烤麵包'))      # no latin letters: both ids start as "goal"
        self.assertEqual((a[0], b[0]), (201, 201))
        self.assertNotEqual(a[1]['id'], b[1]['id'])
        self.assertLessEqual({'學會游泳', '學會烤麵包'}, {g['purpose'] for g in goals.list_goals()})

    def test_the_first_two_goals_of_an_install(self):
        with patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(self.tmp, 'new')}):
            a, b = self.meanwhile(lambda: goals.create('Swim', 'arthur'), lambda: goals.create('Swim', 'arthur'))
            self.assertEqual((a['id'], b['id'], len(goals.list_goals())), ('swim', 'swim-2', 2))

    def test_two_changes_of_the_switch_for_all_goals_are_both_noted(self):
        n = len(goals.all_switch()['log'])
        self.meanwhile(lambda: goals.set_all(True, 'arthur', 'moved', tz='Europe/London'), lambda: goals.set_all(False, 'arthur', 'stop now'))
        now = goals.all_switch()
        self.assertEqual((now['on'], now['tz'], [x['why'] for x in now['log'][n:]]), (False, 'Europe/London', ['moved', 'stop now']))

    def test_two_files_uploaded_at_once_are_both_listed(self):
        with patch.dict(os.environ, {'AVALON_GOAL_DATA': self.tmp + '/data'}):
            self.meanwhile(lambda: goals_files.add(self.gid, 'A.md', b'a', 'arthur'), lambda: goals_files.add(self.gid, 'B.md', b'b', 'arthur'))
            self.assertEqual([f['name'] for f in goals_files.manifest(self.gid)['files']], ['A.md', 'B.md'])

    def test_a_first_talk_survives_a_settings_change(self):
        self.meanwhile(lambda: goals.patch_settings(self.gid, {'purpose': 'Sail by July'}, 'arthur', 'sooner'), lambda: goals_talk.start(self.gid, 'arthur'))
        g = goals.read(self.gid)['goal']
        self.assertEqual((g['conversation'], g['purpose']), ('talked', 'Sail by July'))

    def test_linking_a_folder_hashes_without_the_lock_and_keeps_an_upload_made_meanwhile(self):
        notes, real, held = os.path.join(self.tmp, 'notes'), goals_files._sha, []
        os.makedirs(notes)
        with open(os.path.join(notes, 'n.md'), 'w') as f:
            f.write('note')

        def sha(path):
            held.append(getattr(goals._held, 'on', False))
            goals_files.add(self.gid, 'up.md', b'up', 'arthur')
            return real(path)
        with patch.dict(os.environ, {'AVALON_GOAL_DATA': self.tmp + '/data'}), patch.object(goals_files, '_sha', sha):
            goals_files.link(self.gid, notes, 'arthur')
        self.assertEqual(held, [False])                 # hashed once, and nobody had to wait for it
        self.assertEqual([f['name'] for f in goals_files.manifest(self.gid)['files']], ['up.md', 'n.md'])

    def test_a_file_changed_within_the_same_second_while_linking_is_hashed_again(self):
        notes, real = os.path.join(self.tmp, 'notes'), goals._serial
        os.makedirs(notes)

        def put(text, ns):
            with open(p := os.path.join(notes, 'n.md'), 'w') as f:
                f.write(text)
            os.utime(p, ns=(ns, ns))

        def serial(fn):                                 # link has hashed the files and is about to take the lock
            put('new!', 1_800_000_000 * 10**9 + 2)
            return real(fn)
        put('old!', 1_800_000_000 * 10**9 + 1)
        with patch.object(goals, '_serial', serial):
            goals_files.link(self.gid, notes, 'arthur')
        self.assertEqual([f['sha256'] for f in goals_files.manifest(self.gid)['files']], [hashlib.sha256(b'new!').hexdigest()])


if __name__ == '__main__':
    unittest.main()

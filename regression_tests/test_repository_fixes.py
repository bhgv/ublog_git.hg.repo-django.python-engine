"""Isolated regression checks; run with Python 3 without the legacy Django stack."""
import ast
import errno
import fcntl
import io
import os
import re
from contextlib import contextmanager, nullcontext
from pathlib import Path
import subprocess
import tempfile
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]


def load_fragment(filename, names, namespace):
    tree = ast.parse((ROOT / filename).read_text())
    nodes = [node for node in tree.body if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name in names]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), filename, 'exec'), namespace)
    return namespace


class Missing(Exception):
    pass


class Rows:
    def __init__(self):
        self.rows = []

    def get(self, **kwargs):
        matches = [r for r in self.rows if all(str(getattr(r, k)) == str(v) for k, v in kwargs.items())]
        if not matches:
            raise Missing()
        if len(matches) != 1:
            raise RuntimeError('Duplicate rows')
        return matches[0]

    def create(self, **kwargs):
        row = types.SimpleNamespace(save=lambda: None, **kwargs)
        self.rows.append(row)
        return row


class FakeRepo:
    def __init__(self, path):
        self.path = path
        self.name = Path(path).name

    def __str__(self):
        return '<Repo at %r>' % self.path


class RegistryTests(unittest.TestCase):
    def setUp(self):
        import fcntl
        import os
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.rows = Rows()
        model = types.SimpleNamespace(objects=self.rows, DoesNotExist=Missing, MultipleObjectsReturned=ValueError)
        self.ns = load_fragment('my_klaus/repo.py', {'RepoManager', 'get_repo_list', 'fresh_repo_list', 'repo_lock',
                                                    'repo_directory_name'},
            dict(os=os, fcntl=fcntl, contextmanager=contextmanager, repo_home=self.temp.name, FancyRepo=FakeRepo,
                 re=re, repo_name_pattern=r'[\w.\-_]+', NotGitRepository=ValueError,
                 models=types.SimpleNamespace(Repo=model), Http404=LookupError))
        self.manager = self.ns['RepoManager']

    def make_repo(self, name):
        (Path(self.temp.name) / name / '.git').mkdir(parents=True)

    def test_first_scan_includes_new_repo_and_one_db_row(self):
        self.make_repo('flashVM')
        self.assertEqual(['flashVM'], [r.name for r in self.manager.all_repos()])
        self.assertEqual(1, len(self.rows.rows))

    def test_rescan_has_no_duplicate_rows(self):
        self.make_repo('FlashVM')
        self.manager.all_repos()
        self.manager.all_repos()
        self.assertEqual(1, len(self.rows.rows))

    def test_new_repo_is_visible_without_worker_restart(self):
        self.manager.all_repos()
        self.make_repo('FlashVM')
        self.assertEqual('FlashVM', self.manager.get_repo('FlashVM').name)

    def test_names_preserve_case(self):
        for name in ('flashVM', 'FlashVM'):
            self.make_repo(name)
        self.assertEqual({'flashVM', 'FlashVM'}, {r.name for r in self.manager.all_repos()})

    def test_missing_is_404(self):
        with self.assertRaisesRegex(LookupError, 'missing'):
            self.manager.get_repo('missing')

    def test_db_errors_are_not_silenced(self):
        self.make_repo('FlashVM')
        def fail(**kwargs):
            raise RuntimeError('database unavailable')
        self.rows.get = fail
        with self.assertRaisesRegex(RuntimeError, 'database unavailable'):
            self.manager.all_repos()


class CreationTests(unittest.TestCase):
    def setUp(self):
        import os
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.calls = []
        self.git = types.SimpleNamespace(
            init=lambda **kw: self.calls.append(('init', kw)),
            clone=lambda value, **kw: self.calls.append(('clone', value, kw)))
        self.ns = load_fragment('my_klaus/views_comment.py', {'clone_repo'},
                       dict(os=os, settings=types.SimpleNamespace(REPO_HOME=self.temp.name),
                       git=self.git, sh=types.SimpleNamespace(ErrorReturnCode=RuntimeError),
                       csrf_exempt=lambda func: func, login_required=lambda func: func,
                       repo_lock=lambda name: nullcontext(),
                       fresh_repo_list=lambda: self.calls.append(('refresh',)),
                       HttpResponseBadRequest=lambda msg: (400, msg),
                       HttpResponseRedirect=lambda url: (302, url),
                       post_redirect=lambda request: '/git/'))

    def create(self, value):
        return self.ns['clone_repo'](types.SimpleNamespace(POST={'repo_url': value}))

    def test_creation_keeps_name_and_cwd(self):
        import os
        cwd = os.getcwd()
        self.assertEqual(302, self.create('FlashVM')[0])
        self.assertTrue((Path(self.temp.name) / 'FlashVM').is_dir())
        self.assertEqual([('init', {'_cwd': str(Path(self.temp.name) / 'FlashVM')}), ('refresh',)], self.calls)
        self.assertEqual(cwd, os.getcwd())

    def test_existing_repository_is_rejected(self):
        self.create('FlashVM')
        self.assertEqual(400, self.create('FlashVM')[0])

    def test_clone_failure_does_not_create_repository(self):
        def fail(*args, **kwargs):
            raise RuntimeError('clone failed')
        self.git.clone = fail
        self.assertEqual(400, self.create('https://example.test/FlashVM.git')[0])
        self.assertEqual([], list(Path(self.temp.name).iterdir()))

    def test_clone_success_registers_once(self):
        self.assertEqual(302, self.create('https://example.test/FlashVM.git')[0])
        self.assertEqual(('refresh',), self.calls[-1])
        self.assertEqual(2, len(self.calls))

    def test_invalid_names(self):
        for value in ('', '.', '..', '--bare'):
            self.assertEqual(400, self.create(value)[0])


class ShortStream:
    def __init__(self, data):
        self.stream = io.BytesIO(data)
    def read(self, size):
        return self.stream.read(min(size, 1))


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        import socket
        ns = load_fragment('my_dulwich/protocol.py', {'Protocol'},
                           dict(socket=socket, HangupException=EOFError, GitProtocolError=ValueError))
        # Exercise the real method without unrelated constructor dependencies.
        self.method = ns['Protocol'].read_pkt_line
        self.limited = load_fragment('my_dulwich/web.py', {'_LengthLimitedFile'}, {})['_LengthLimitedFile']

    def read(self, data):
        stream = ShortStream(data)
        obj = types.SimpleNamespace(read=stream.read, _readahead=None, report_activity=None)
        return self.method(obj)

    def test_fragmented_packet(self):
        self.assertEqual(b'hello', self.read(b'0009hello'))

    def test_flush(self):
        self.assertIsNone(self.read(b'0000'))

    def test_empty_input(self):
        with self.assertRaises(EOFError):
            self.read(b'')

    def test_truncated_and_invalid_packets(self):
        for data in (b'00', b'zzzz', b'0001', b'0009he'):
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.read(data)

    def test_length_limit_counts_actual_bytes(self):
        limited = self.limited(ShortStream(b'abcdef'), 4)
        self.assertEqual(b'abcd', b''.join(limited.read(4) for _ in range(4)))
        self.assertEqual(b'', limited.read(4))


class CheckoutTests(unittest.TestCase):
    def make_handler(self, advertise=False, bare=False, update=True):
        class Parent:
            def handle(self):
                if not self.advertise_refs and update:
                    self._apply_pack([(b'old', b'new', b'refs/heads/master')])
            def _apply_pack(self, refs):
                return [(b'unpack', b'ok'), (refs[0][2], b'ok')]
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.updates = []
        ns = load_fragment('my_klaus/my_dulwich_handlers.py', {'my_ReceivePackHandler'},
                           dict(ReceivePackHandler=Parent, ZERO_SHA=b'0'*40, os=os,
                                fcntl=fcntl, update_worktree=self.updates.append))
        handler = ns['my_ReceivePackHandler']()
        handler.advertise_refs = advertise
        handler.repo = types.SimpleNamespace(bare=bare, path=temp.name, controldir=lambda: temp.name,
                                             refs=types.SimpleNamespace(
            get_symrefs=lambda: {b'HEAD': b'refs/heads/master'}))
        return handler

    def test_advertisement_does_not_checkout(self):
        self.make_handler(advertise=True).handle()
        self.assertEqual([], self.updates)

    def test_no_update_does_not_checkout(self):
        self.make_handler(update=False).handle()
        self.assertEqual([], self.updates)

    def test_bare_does_not_checkout(self):
        self.make_handler(bare=True).handle()
        self.assertEqual([], self.updates)

    def test_head_update_checks_out(self):
        handler = self.make_handler()
        handler.handle()
        self.assertEqual([handler.repo.path], self.updates)

    def test_only_updated_head_requires_checkout(self):
        handler = self.make_handler()
        for ref, sha, expected in [(b'refs/heads/main', b'new', False),
                                   (b'refs/heads/master', b'0'*40, False),
                                   (b'refs/heads/master', b'new', True)]:
            handler._apply_pack([(b'old', sha, ref)])
            self.assertEqual(expected, handler._checkout_needed)

    def test_checkout_removes_old_paths_and_preserves_untracked_files(self):
        checkout = load_fragment('my_klaus/my_dulwich_handlers.py', {'update_worktree'},
                                 dict(subprocess=subprocess))['update_worktree']
        with tempfile.TemporaryDirectory() as worktree:
            def git(*args):
                return subprocess.check_output(['git', *args], cwd=worktree).strip()

            root = Path(worktree)
            git('init', '-q')
            (root / 'old.txt').write_text('tracked\n')
            git('add', 'old.txt')
            git('-c', 'user.name=Test', '-c', 'user.email=test@example.test', 'commit', '-qm', 'old')
            old_head = git('rev-parse', 'HEAD')
            git('mv', 'old.txt', 'new.txt')
            git('-c', 'user.name=Test', '-c', 'user.email=test@example.test', 'commit', '-qm', 'rename')
            new_head = git('rev-parse', 'HEAD')
            git('reset', '--hard', old_head)
            (root / 'server-data').write_text('local only\n')
            git('update-ref', 'HEAD', new_head)
            checkout(worktree)
            self.assertFalse((root / 'old.txt').exists())
            self.assertEqual('tracked\n', (root / 'new.txt').read_text())
            self.assertEqual('local only\n', (root / 'server-data').read_text())
            self.assertEqual(new_head, git('rev-parse', 'HEAD'))


class ThinPackTests(unittest.TestCase):
    def test_disconnect_removes_incomplete_pack(self):
        class Copier:
            def __init__(self, read_all, read_some, file, delta_iter):
                file.write(b'pack data received so far')

            def verify(self):
                raise EOFError('client disconnected')

        ns = load_fragment('my_dulwich/object_store.py', {'DiskObjectStore'},
                           dict(PackBasedObjectStore=object, tempfile=tempfile, os=os, errno=errno,
                                PackIndexer=lambda *args, **kwargs: None, PackStreamCopier=Copier))
        with tempfile.TemporaryDirectory() as directory:
            store = types.SimpleNamespace(path=directory, get_raw=None)
            with self.assertRaisesRegex(EOFError, 'client disconnected'):
                ns['DiskObjectStore'].add_thin_pack(store, None, None)
            self.assertEqual([], list(Path(directory).iterdir()))


if __name__ == '__main__':
    unittest.main()

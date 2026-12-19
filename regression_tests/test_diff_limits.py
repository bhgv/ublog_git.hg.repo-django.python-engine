"""Diff limits tested with real Git blob metadata and isolated rendering."""
import ast
import difflib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class Blob:
    def __init__(self, data):
        self.data = data
    @classmethod
    def from_string(cls, data):
        return cls(data)
    def splitlines(self):
        return self.data.splitlines(True)


class Store:
    def __init__(self):
        self.changes = []
        self.blobs = {}
        self.loaded = []
    def tree_changes(self, source, target):
        return iter(self.changes)
    def __getitem__(self, sha):
        self.loaded.append(sha)
        return self.blobs[sha]


class Base:
    def __getitem__(self, sha):
        return types.SimpleNamespace(tree=b'parent-tree')


class DiffLimitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        subprocess.check_call(['git', 'init', '-q', self.temp.name])
        tree = ast.parse((ROOT / 'my_klaus/repo.py').read_text())
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'FancyRepo')
        settings = types.SimpleNamespace()
        ns = dict(Repo=Base, settings=settings, subprocess=subprocess, os=os,
                  RepoException=RuntimeError, Blob=Blob,
                  S_ISGITLINK=lambda mode: mode == 0o160000,
                  decode_from_git=lambda value: value.decode('utf-8'))
        diff_tree = ast.parse((ROOT / 'my_klaus/diff.py').read_text())
        render = next(n for n in diff_tree.body if isinstance(n, ast.FunctionDef) and n.name == 'render_diff')
        ns.update(SequenceMatcher=difflib.SequenceMatcher, e=lambda value: value)
        exec(compile(ast.Module(body=[render, cls], type_ignores=[]), 'diff-test', 'exec'), ns)
        self.repo = ns['FancyRepo']()
        self.repo.path = self.temp.name
        self.repo.object_store = Store()
        self.settings = settings
        self.commit = types.SimpleNamespace(parents=[b'1'*40], tree=b'new-tree')
        utils = types.ModuleType('my_klaus.utils')
        utils.guess_is_binary = lambda blob: b'\0' in blob.data
        modules = patch.dict(sys.modules, {'my_klaus.utils': utils})
        modules.start()
        self.addCleanup(modules.stop)

    def blob(self, data):
        sha = subprocess.check_output(['git', 'hash-object', '-w', '--stdin'],
                                      input=data, cwd=self.temp.name).strip()
        self.repo.object_store.blobs[sha] = Blob(data)
        return sha

    def change(self, old=None, new=None, name=b'file.txt', mode=0o100644):
        oldsha = self.blob(old) if old is not None else None
        newsha = self.blob(new) if new is not None else None
        self.repo.object_store.changes.append(((name if oldsha else None, name if newsha else None),
            (mode if oldsha else None, mode if newsha else None), (oldsha, newsha)))
        return oldsha, newsha

    def test_small_diff_and_counts(self):
        self.change(b'old\n', b'new\n')
        summary, files = self.repo.commit_diff(self.commit)
        self.assertEqual((1, 1), (summary['nadditions'], summary['ndeletions']))
        self.assertFalse(summary['partial'])
        self.assertTrue(files[0]['chunks'])

    def test_large_blob_not_loaded(self):
        oldsha, newsha = self.change(b'old\n', b'x' * 131073)
        summary, files = self.repo.commit_diff(self.commit)
        self.assertEqual([], self.repo.object_store.loaded)
        self.assertIn('too large', files[0]['skip_reason'])
        self.assertTrue(summary['partial'])

    def test_total_byte_budget(self):
        self.settings.KLAUS_DIFF_MAX_TOTAL_BYTES = 8
        self.change(None, b'12345\n', b'a')
        self.change(None, b'12345\n', b'b')
        summary, files = self.repo.commit_diff(self.commit)
        self.assertEqual(1, summary['nskipped'])
        self.assertIn('Total', files[1]['skip_reason'])
        self.assertEqual(1, len(self.repo.object_store.loaded))

    def test_file_count_budget(self):
        self.settings.KLAUS_DIFF_MAX_FILES = 1
        self.change(None, b'a\n', b'a')
        self.change(None, b'b\n', b'b')
        summary, files = self.repo.commit_diff(self.commit)
        self.assertEqual(2, summary['nfiles'])
        self.assertEqual('Diff file limit reached.', files[1]['skip_reason'])
        self.assertEqual(1, len(self.repo.object_store.loaded))

    def test_line_count_limit(self):
        self.change(None, b'x\n' * 2001)
        summary, files = self.repo.commit_diff(self.commit)
        self.assertIn('too many lines', files[0]['skip_reason'])

    def test_long_line_limit(self):
        self.change(b'old\n', b'x' * 4097)
        summary, files = self.repo.commit_diff(self.commit)
        self.assertIn('too long', files[0]['skip_reason'])

    def test_complexity_limit(self):
        self.change(b'old\n' * 501, b'new\n' * 501)
        summary, files = self.repo.commit_diff(self.commit)
        self.assertIn('complexity', files[0]['skip_reason'])

    def test_total_complexity_limit(self):
        self.settings.KLAUS_DIFF_MAX_TOTAL_WORK = 1
        self.change(b'a\n', b'b\n', b'a')
        self.change(b'c\n', b'd\n', b'b')
        summary, files = self.repo.commit_diff(self.commit)
        self.assertEqual(1, summary['nskipped'])

    def test_deleted_file_links_to_parent(self):
        self.settings.KLAUS_DIFF_MAX_FILE_BYTES = 1
        self.change(b'old\n', None)
        summary, files = self.repo.commit_diff(self.commit)
        self.assertTrue(files[0]['download_old'])
        self.assertFalse(files[0]['download_new'])
        self.assertEqual('1'*40, files[0]['old_rev'])

    def test_root_commit_has_no_previous_download(self):
        self.commit.parents = []
        self.change(None, b'new\n')
        summary, files = self.repo.commit_diff(self.commit)
        self.assertFalse(files[0]['download_old'])
        self.assertTrue(files[0]['download_new'])

    def test_binary_file_skipped(self):
        self.change(None, b'\0binary')
        summary, files = self.repo.commit_diff(self.commit)
        self.assertTrue(files[0]['is_binary'])
        self.assertTrue(summary['partial'])

    def test_submodule_not_loaded(self):
        self.change(None, b'not a real blob', mode=0o160000)
        summary, files = self.repo.commit_diff(self.commit)
        self.assertEqual([], self.repo.object_store.loaded)
        self.assertFalse(files[0]['download_new'])

    def test_missing_blob_does_not_reuse_previous_file(self):
        self.change(None, b'ok\n', b'a')
        self.repo.object_store.changes.append(((None, b'missing'), (None, 0o100644), (None, b'f'*40)))
        summary, files = self.repo.commit_diff(self.commit)
        self.assertEqual('File contents unavailable.', files[1]['skip_reason'])


class RawDownloadTests(unittest.TestCase):
    def make_view(self, download):
        source = (ROOT / 'my_klaus/views.py').read_text()
        fragment = source[source.index('class RawView('):source.index('class CommitView(')]
        class Response(dict):
            def __init__(self, content):
                self.content = content
        ns = dict(BlobViewMixin=type('Mixin', (), {}),
                  BaseRepoView=type('Base', (), {}), HttpResponse=Response)
        exec(compile(fragment, 'raw-view', 'exec'), ns)
        view = ns['RawView']()
        view.request = types.SimpleNamespace(GET={'download': download})
        view.get_context_data = lambda: {'blob_or_tree': types.SimpleNamespace(chunked=[b'file'])}
        return view

    def test_download_is_attachment(self):
        response = self.make_view('1').dispatch()
        self.assertEqual('attachment', response['Content-Disposition'])
        self.assertEqual('application/octet-stream', response['Content-Type'])

    def test_existing_raw_behavior_preserved(self):
        response = self.make_view('0').dispatch()
        self.assertEqual([b'file'], response.content)
        self.assertNotIn('Content-Disposition', response)


if __name__ == '__main__':
    unittest.main()

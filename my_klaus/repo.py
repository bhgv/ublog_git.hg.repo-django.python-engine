import fcntl
import os
import io
import re
import stat
import subprocess
from contextlib import contextmanager
from datetime import datetime

from my_django.conf import settings
from my_django.http import Http404
from my_dulwich.objects import S_ISGITLINK
from my_dulwich.object_store import tree_lookup_path
from my_dulwich.objects import Blob
from my_dulwich.errors import NotGitRepository, NotTreeError
import my_dulwich, my_dulwich.patch
from my_dulwich.repo import Repo

from my_klaus.utils import parent_directory, encode_for_git, decode_from_git
from my_klaus.diff import render_diff

from my_klaus import models, self_repo_name


class FancyRepo(Repo):
    """A wrapper around Dulwich's Repo that adds some helper methods."""
    # TODO: factor out stuff into dulwich
    @property
    def name(self):
        """Get repository name from path.

        1. /x/y.git -> /x/y  and  /x/y/.git/ -> /x/y//
        2. /x/y/ -> /x/y
        3. /x/y -> y
        """
        return repo_directory_name(self.path)

    def deletion_version(self):
        """Identify a deletable directory even if its database ID is reused."""
        if (self.name == self_repo_name or os.path.islink(self.path)
                or os.path.dirname(os.path.realpath(self.path)) != os.path.realpath(repo_home)
                or not os.path.isdir(os.path.join(self.path, '.git'))):
            return None
        try:
            identity = os.stat(self.path)
        except OSError:
            return None
        return '%s:%s:%r' % (identity.st_dev, identity.st_ino, identity.st_ctime)

    def get_last_updated_at(self):
        """Get datetime of last commit to this repository."""
        #import pdb;pdb.set_trace()
        refs = [self[ref_hash] for ref_hash in self.get_refs().values()
                if ref_hash in self.object_store]
        refs.sort(key=lambda obj:getattr(obj, 'commit_time', float('-inf')),
                  reverse=True)
        for ref in refs:
            # Find the latest ref that has a commit_time; tags do not
            # have a commit time
            if hasattr(ref, "commit_time"):
                last_update_time = datetime.fromtimestamp(ref.commit_time)
                return last_update_time
        return None

    @property
    def cloneurl(self):
        """Retrieve the gitweb notion of the public clone URL of this repo."""
        f = self.get_named_file('cloneurl')
        if f is not None:
            return f.read()
        c = self.get_config()
        try:
            return c.get(b'gitweb', b'url')
        except KeyError:
            return None

    def get_description(self):
        """Like Dulwich's `get_description`, but returns None if the file
        contains Git's default text "Unnamed repository[...]".
        """
        description = super(FancyRepo, self).get_description()
        if description:
            if not description.startswith(b"Unnamed repository;"):
                return description

    def get_commit(self, rev):
        """Get commit object identified by `rev` (SHA or branch or tag name)."""
        for prefix in ['refs/heads/', 'refs/tags/', '']:
            key = prefix + rev
            try:
                obj = self[encode_for_git(key)]
                if isinstance(obj, my_dulwich.objects.Tag):
                    obj = self[obj.object[1]]
                return obj
            except KeyError:
                pass
        raise KeyError(rev)

    def get_default_branch(self):
        """Tries to guess the default repo branch name."""
        for candidate in ['master', 'trunk', 'default', 'gh-pages']:
            try:
                self.get_commit(candidate)
                return candidate
            except KeyError:
                pass
        try:
            return self.get_branch_names()[0]
        except IndexError:
            return None

    def get_ref_names_ordered_by_last_commit(self, prefix, exclude=None):
        """Return a list of ref names that begin with `prefix`, ordered by the
        time they have been committed to last.
        """
        def get_commit_time(refname):
            obj = self[refs[refname]]
            if isinstance(obj, my_dulwich.objects.Tag):
                return obj.tag_time
            return obj.commit_time

        refs = self.refs.as_dict(encode_for_git(prefix))
        if exclude:
            refs.pop(prefix + exclude, None)
        sorted_names = sorted(refs.keys(), key=get_commit_time, reverse=True)
        return [decode_from_git(ref) for ref in sorted_names]

    def get_branch_names(self, exclude=None):
        """Return a list of branch names of this repo, ordered by the time they
        have been committed to last.
        """
        return self.get_ref_names_ordered_by_last_commit('refs/heads', exclude)

    def get_tag_names(self):
        """Return a list of tag names of this repo, ordered by creation time."""
        return self.get_ref_names_ordered_by_last_commit('refs/tags')

    def get_tag_and_branch_shas(self):
        """Return a list of SHAs of all tags and branches."""
        tag_shas = self.refs.as_dict(b'refs/tags/').values()
        branch_shas = self.refs.as_dict(b'refs/heads/').values()
        return set(tag_shas) | set(branch_shas)

    def history(self, commit, path=None, max_commits=None, skip=0):
        """Return a list of all commits that affected `path`, starting at branch
        or commit `commit`. `skip` can be used for pagination, `max_commits`
        to limit the number of commits returned.

        Similar to `git log [branch/commit] [--skip skip] [-n max_commits]`.
        """
        # XXX The pure-Python/dulwich code is very slow compared to `git log`
        #     at the time of this writing (mid-2012).
        #     For instance, `git log .tx` in the Django root directory takes
        #     about 0.15s on my machine whereas the history() method needs 5s.
        #     Therefore we use `git log` here until dulwich gets faster.
        #     For the pure-Python implementation, see the 'purepy-hist' branch.

        cmd = ['git', 'log', '--format=%H']
        if skip:
            cmd.append('--skip=%d' % skip)
        if max_commits:
            cmd.append('--max-count=%d' % max_commits)
        cmd.append(decode_from_git(commit.id))
        if path:
            cmd.extend(['--', path])

        output = subprocess.check_output(cmd, cwd=os.path.abspath(self.path))
        sha1_sums = output.strip().split(b'\n')
        return [self[sha1] for sha1 in sha1_sums]

    def blame(self, commit, path):
        """Return a 'git blame' list for the file at `path`: For each line in
        the file, the list contains the commit that last changed that line.
        """
        # XXX see comment in `.history()`
        cmd = ['git', 'blame', '-ls', '--root', decode_from_git(commit.id), '--', path]
        output = subprocess.check_output(cmd, cwd=os.path.abspath(self.path))
        sha1_sums = [line[:40] for line in output.strip().split(b'\n')]
        return [None if self[sha1] is None else decode_from_git(self[sha1].id) for sha1 in sha1_sums]

    def get_blob_or_tree(self, commit, path):
        """Return the Git tree or blob object for `path` at `commit`."""
        if isinstance(path, str):
            path = path.encode()
        try:
            (mode, oid) = tree_lookup_path(self.__getitem__, commit.tree, path)
        except NotTreeError:
            # Some part of the path was a file where a folder was expected.
            # Example: path="/path/to/foo.txt" but "to" is a file in "/path".
            raise KeyError
        return self[oid]

    def listdir(self, commit, path):
        """Return a list of directories and files in given directory."""
        submodules, dirs, files = [], [], []
        for entry in self.get_blob_or_tree(commit, path).items():
            name, entry = entry.path, entry.in_path(encode_for_git(path))
            if S_ISGITLINK(entry.mode):
                submodules.append(
                    (name.lower(), name, entry.path, entry.sha))
            elif stat.S_ISDIR(entry.mode):
                dirs.append((name.lower(), name.decode(), entry.path.decode()))
            else:
                files.append((name.lower(), name.decode(), entry.path.decode()))
        files.sort()
        dirs.sort()
        if path:
            dirs.insert(0, (None, '..', parent_directory(path)))
        #import pdb;pdb.set_trace()
        return {'submodules': submodules, 'dirs' : dirs, 'files' : files}

    def _diff_object_sizes(self, changes):
        """Read blob sizes with Git before loading their contents into Python."""
        shas = sorted(set(sha for paths, modes, hashes in changes
                          for sha in hashes if sha))
        if not shas:
            return {}
        process = subprocess.Popen(['git', 'cat-file', '--batch-check'],
                                   cwd=os.path.abspath(self.path),
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE)
        output, error = process.communicate(b'\n'.join(shas) + b'\n')
        if process.returncode:
            raise RepoException('Unable to inspect Git object sizes')
        sizes = {}
        for line in output.splitlines():
            fields = line.split()
            if len(fields) == 3 and fields[1] == b'blob':
                sizes[fields[0]] = int(fields[2])
        return sizes

    def commit_diff(self, commit):
        """Render bounded diffs; retain file links for changes over the limits."""
        from my_klaus.utils import guess_is_binary

        max_bytes = getattr(settings, 'KLAUS_DIFF_MAX_FILE_BYTES', 128 * 1024)
        max_total = getattr(settings, 'KLAUS_DIFF_MAX_TOTAL_BYTES', 1024 * 1024)
        max_files = getattr(settings, 'KLAUS_DIFF_MAX_FILES', 100)
        max_lines = getattr(settings, 'KLAUS_DIFF_MAX_LINES', 2000)
        max_line_bytes = getattr(settings, 'KLAUS_DIFF_MAX_LINE_BYTES', 4096)
        max_work = getattr(settings, 'KLAUS_DIFF_MAX_WORK', 250000)
        max_total_work = getattr(settings, 'KLAUS_DIFF_MAX_TOTAL_WORK', 1000000)
        parent_tree = self[commit.parents[0]].tree if commit.parents else None
        changes = list(self.object_store.tree_changes(parent_tree, commit.tree))
        sizes = self._diff_object_sizes(changes[:max_files])
        summary = {'nfiles': len(changes), 'nadditions': 0, 'ndeletions': 0,
                   'nskipped': 0, 'partial': False}
        file_changes = []
        total_bytes = total_work = 0

        for index, (paths, modes, hashes) in enumerate(changes):
            oldpath, newpath = paths
            oldmode, newmode = modes
            oldsha, newsha = hashes
            change = {'is_binary': False, 'chunks': None,
                      'old_filename': decode_from_git(oldpath) if oldpath else '/dev/null',
                      'new_filename': decode_from_git(newpath) if newpath else '/dev/null',
                      'old_rev': decode_from_git(commit.parents[0]) if commit.parents else None,
                      'download_old': bool(oldpath and oldmode and not S_ISGITLINK(oldmode)),
                      'download_new': bool(newpath and newmode and not S_ISGITLINK(newmode)),
                      'skip_reason': None}
            file_changes.append(change)
            reason = None
            if index >= max_files:
                reason = 'Diff file limit reached.'
            elif any(mode and S_ISGITLINK(mode) for mode in modes):
                reason = 'Submodule change; inline diff unavailable.'
            elif any(sha and sha not in sizes for sha in hashes):
                reason = 'File contents unavailable.'
            else:
                old_size = sizes.get(oldsha, 0)
                new_size = sizes.get(newsha, 0)
                if max(old_size, new_size) > max_bytes:
                    reason = 'File is too large for an inline diff.'
                elif total_bytes + old_size + new_size > max_total:
                    reason = 'Total diff size limit reached.'
                else:
                    total_bytes += old_size + new_size
                    oldblob = self.object_store[oldsha] if oldsha else Blob.from_string(b'')
                    newblob = self.object_store[newsha] if newsha else Blob.from_string(b'')
                    if guess_is_binary(oldblob) or guess_is_binary(newblob):
                        change['is_binary'] = True
                        reason = 'Binary diff not shown.'
                    else:
                        old_lines, new_lines = oldblob.splitlines(), newblob.splitlines()
                        work = len(old_lines) * len(new_lines)
                        if max(len(old_lines), len(new_lines)) > max_lines:
                            reason = 'File has too many lines for an inline diff.'
                        elif any(len(line) > max_line_bytes for line in old_lines + new_lines):
                            reason = 'File has lines too long for an inline diff.'
                        elif work > max_work or total_work + work > max_total_work:
                            reason = 'Diff complexity limit reached.'
                        else:
                            total_work += work
                            additions, deletions, chunks = render_diff(old_lines, new_lines)
                            change.update(chunks=chunks, additions=additions, deletions=deletions)
                            summary['nadditions'] += additions
                            summary['ndeletions'] += deletions
            if reason:
                change['skip_reason'] = reason
                summary['nskipped'] += 1
                summary['partial'] = True
        return summary, file_changes

    def raw_commit_diff(self, commit):
        if commit.parents:
            parent_tree = self[commit.parents[0]].tree
        else:
            parent_tree = None
        bytesio = io.BytesIO()
        my_dulwich.patch.write_tree_diff(bytesio, self.object_store, parent_tree, commit.tree)
        return bytesio.getvalue()
class RepoException(Exception):
    pass

class RepoManager(object):
    _repos = []

    @classmethod
    def all_repos(cls):
        fresh_repo_list()
        return cls._repos

    @classmethod
    def add_repo(cls, path):
        fpath = FancyRepo(path)
        try:
            repo = models.Repo.objects.get(url=fpath)
        except models.Repo.DoesNotExist:
            try:
                repo = models.Repo.objects.get(name=fpath.name)
                repo.url = fpath
                repo.save()
            except models.Repo.DoesNotExist:
                repo = models.Repo.objects.create(name=fpath.name, url=fpath)
        return fpath

    @classmethod
    def get_repo(cls, repo_name):
        for r in cls.all_repos():
            if r.name == repo_name:
                return r

        raise Http404("No such repository %s" % repo_name)

repo_home = settings.REPO_HOME
repo_name_pattern = r'[\w.\-_]+'


def repo_directory_name(path):
    return os.path.basename(path.rstrip(os.sep)).replace('.git', '')


@contextmanager
def repo_lock(name):
    with open(os.path.join(repo_home, '.%s.lock' % name), 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def get_repo_list(path):
    dir_list = os.listdir(path)
    for one in dir_list:
        repo_path = path + os.sep + one
        if os.path.isdir(repo_path) and os.path.isdir(repo_path + os.sep + '.git'):
            yield repo_path

def fresh_repo_list():
    # Build a complete snapshot before publishing it. Each worker refreshes
    # from disk rather than relying on another worker's in-memory registry.
    with repo_lock('registry'):
        paths = {}
        for path in get_repo_list(repo_home):
            name = repo_directory_name(path)
            if re.match(repo_name_pattern + r'\Z', name):
                paths.setdefault(name, []).append(path)
        repos = []
        for candidates in paths.values():
            if len(candidates) != 1:
                continue
            try:
                repos.append(RepoManager.add_repo(candidates[0]))
            except (NotGitRepository, models.Repo.MultipleObjectsReturned):
                # The administrator can inspect these entries in Git Tools.
                continue
        RepoManager._repos = repos

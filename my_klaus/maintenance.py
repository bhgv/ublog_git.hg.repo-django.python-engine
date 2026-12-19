import errno
import fcntl
import os
import re
import subprocess
import sys
import time

from my_dulwich.errors import NotGitRepository
from my_klaus import self_repo_name
from my_klaus.models import Repo
from my_klaus.my_dulwich_handlers import update_worktree
from my_klaus.repo import (FancyRepo, get_repo_list, repo_directory_name, repo_home, repo_lock,
                           repo_name_pattern)


def maintenance_targets():
    directories = {name for name in os.listdir(repo_home)
                   if os.path.isdir(os.path.join(repo_home, name)) or
                   os.path.islink(os.path.join(repo_home, name))}
    listed_names = {repo_directory_name(name) for name in directories}
    return sorted(directories | (set(Repo.objects.values_list('name', flat=True)) - listed_names))


def git_output(path, *args):
    return subprocess.check_output(['git', '-C', path, '--git-dir=.git', '--work-tree=.'] + list(args),
                                   stderr=subprocess.STDOUT)


def raw_changes(output):
    entries = iter(output.rstrip(b'\0').split(b'\0')) if output else iter(())
    for metadata, path in zip(entries, entries):
        old_mode, new_mode, old_id, new_id, status = metadata.strip().lstrip(b':').split()
        yield status, path, (old_mode, old_id), (new_mode, new_id)


def repair_worktree(path):
    changes = list(raw_changes(git_output(path, 'diff', '--cached', '--raw', '--no-abbrev',
                                          '--no-renames', '-z', 'HEAD', '--')))
    if not changes:
        return 'Worktree index already matches HEAD.'
    if any(status != b'A' for status, _, _, _ in changes):
        return 'Index contains staged changes. Manual review required.'
    pending = {(name, entry) for _, name, _, entry in changes}
    deleted = git_output(path, 'log', '--all', '--diff-filter=D', '--no-renames',
                         '--raw', '--no-abbrev', '--format=', '-z', '--')
    pending.difference_update((name, entry) for _, name, entry, _ in raw_changes(deleted))
    if pending:
        return 'Some indexed files could contain unpublished work. Manual review required.'
    git_output(path, 'update-index', '-q', '--refresh')
    update_worktree(path)
    return 'Removed %d obsolete indexed paths from the worktree.' % len(changes)


def reconcile_missing(name, path, repair):
    rows = list(Repo.objects.filter(name=name))
    if not rows:
        return ['Directory no longer exists.']
    # Accept both the original literal path and the registry's stored representation.
    paths = (path, path + '.git')
    urls = {value for local in paths for value in (local, '<Repo at %r>' % local)}
    if (len(rows) != 1 or rows[0].url not in urls
            or any(os.path.lexists(local) for local in paths)):
        return ['Database entry has an ambiguous or external path. Manual review required.']
    if repair:
        rows[0].delete()
        return ['Removed the database entry and its comments.']
    return ['Orphaned database entry. Repository directory is missing.']


def inspect_repository(name, action, username):
    if name in ('', '.', '..') or os.path.basename(name) != name or '\0' in name:
        return ['Invalid repository name.']
    basename = name.encode(sys.getfilesystemencoding()) if isinstance(name, unicode) else name
    path = os.path.join(repo_home, basename)
    if (repo_directory_name(name) == self_repo_name or os.path.islink(path)
            or os.path.islink(os.path.join(path, '.git'))):
        return ['System repository or symbolic link. Managed separately.']
    if name.startswith('.delete-'):
        return ['Staging directory from an earlier deletion. Inspect its contents manually.']

    with repo_lock('write'):
        with repo_lock('registry'):
            if not os.path.lexists(path):
                return reconcile_missing(name, path, action == 'registry')
            if not os.path.isdir(path):
                return ['The path exists and is not a directory. Manual review required.']
            git_dir = os.path.join(path, '.git')
            if not os.path.isdir(git_dir):
                if not os.listdir(path):
                    if action == 'registry':
                        os.rmdir(path)
                        return ['Removed the empty directory.'] + reconcile_missing(name, path, True)
                    return ['Empty directory without Git metadata.']
                return ['Directory contains files but has no supported .git directory. Manual review required.']

            try:
                repo = FancyRepo(path)
                repo.close()
            except NotGitRepository:
                return ['Damaged Git metadata. Restore from a backup or a verified clone.']
            if not re.match(repo_name_pattern + r'\Z', repo.name):
                return ['The directory name cannot be used in a Git web URL. Manual review required.']
            if sum(repo_directory_name(candidate) == repo.name for candidate in get_repo_list(repo_home)) > 1:
                return ['Several directories resolve to the same web name. Manual review required.']
            rows = list(Repo.objects.filter(name=repo.name))
            if len(rows) > 1:
                return ['Several database entries use this name. Manual review required.']

            result = []
            if not rows:
                if action == 'registry':
                    Repo.objects.create(name=repo.name, url=repo, users_owner=username,
                                        users_read=username, users_write=username)
                    result.append('Registered the repository as private to the administrator.')
                else:
                    result.append('Repository is missing from the database.')
            elif rows[0].url != str(repo):
                if action == 'registry':
                    Repo.objects.filter(pk=rows[0].pk).update(url=str(repo))
                    result.append('Repaired the database path and kept the existing permissions.')
                else:
                    result.append('Database path differs from the current repository directory.')
            if action == 'registry':
                return result or ['Database entry matches the repository.']

        with open(os.path.join(git_dir, 'worktree-update.lock'), 'a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except IOError as error:
                if error.errno in (errno.EACCES, errno.EAGAIN):
                    return result + ['A push or another maintenance action is in progress. Try again later.']
                raise
            objects = os.path.join(git_dir, 'objects')
            cutoff = time.time() - 3600
            stale = []
            if not os.path.islink(objects):
                for entry in os.listdir(objects):
                    candidate = os.path.join(objects, entry)
                    if (entry.startswith('tmp_pack_') and os.path.isfile(candidate)
                            and not os.path.islink(candidate) and os.path.getmtime(candidate) < cutoff):
                        stale.append(candidate)
            size = sum(os.path.getsize(candidate) for candidate in stale)
            if action == 'cleanup':
                for candidate in stale:
                    os.unlink(candidate)
            result.append('%d old temporary pack files (%d bytes)%s.' %
                          (len(stale), size, ' removed' if action == 'cleanup' else ' found'))
            try:
                git_output(path, 'fsck', '--connectivity-only', '--no-dangling')
                if git_output(path, 'for-each-ref', '--count=1'):
                    if not os.path.lexists(os.path.join(git_dir, 'index')):
                        if action == 'cleanup':
                            git_output(path, 'read-tree', 'HEAD')
                            result.append('Rebuilt the missing index from HEAD.')
                        else:
                            result.append('The worktree index is missing.')
                    elif action == 'cleanup':
                        result.append(repair_worktree(path))
                    else:
                        changed = git_output(path, 'diff', '--cached', '--name-only', '-z', 'HEAD', '--')
                        if changed:
                            result.append('%d indexed paths differ from HEAD.' % changed.count(b'\0'))
                untracked = git_output(path, 'ls-files', '--others', '--exclude-standard', '-z')
            except subprocess.CalledProcessError as error:
                detail = (error.output or b'').decode('utf-8', 'replace')[-2000:]
                return result + ['Git reported an error. Manual review required.', detail]
            if untracked:
                result.append('%d untracked files. Review before deleting.' % untracked.count(b'\0'))
            if action == 'scan':
                result.append('Git connectivity check passed.')
        return result

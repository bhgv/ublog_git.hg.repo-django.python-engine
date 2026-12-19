import logging
import os
import re
import stat
import subprocess

from my_klaus import self_repo_name
from my_klaus.repo import repo_home, repo_lock, repo_name_pattern


STAGING_PREFIX = '.delete-'
STAGING_PATTERN = re.compile(r'\.delete-[a-zA-Z0-9_]{6,32}\Z')
MARKER = 'deleted-repository.txt'
PAYLOAD = 'repository'
logger = logging.getLogger(__name__)


def record_staged_deletion(path, repo_name):
    marker = os.path.join(path, MARKER)
    fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(repo_name.encode('utf-8'))


def staged_repo_name(path):
    """Only trust markers in private directories created by repository deletion."""
    try:
        directory = os.lstat(path)
        if (not stat.S_ISDIR(directory.st_mode) or stat.S_IMODE(directory.st_mode) != 0o700
                or directory.st_uid != os.geteuid()):
            return None
        marker = os.path.join(path, MARKER)
        info = os.lstat(marker)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != directory.st_uid
                or stat.S_IMODE(info.st_mode) != 0o600):
            return None
        with open(marker, 'rb') as stream:
            name = stream.read(1024).decode('utf-8')
    except (IOError, OSError, UnicodeError):
        return None
    if name != self_repo_name and re.match(repo_name_pattern + r'\Z', name):
        return name


def staged_deletions(root=repo_home):
    if not os.path.isdir(root):
        return
    for entry in sorted(os.listdir(root)):
        path = os.path.join(root, entry)
        if not STAGING_PATTERN.match(entry) or os.path.islink(path) or not os.path.isdir(path):
            continue
        try:
            size = int(subprocess.check_output(['du', '-skx', '--', path],
                                               stderr=subprocess.STDOUT).split()[0]) * 1024
        except (OSError, ValueError, IndexError, subprocess.CalledProcessError):
            size = None
        yield dict(directory=entry, name=staged_repo_name(path), bytes=size)


def finish_staged_deletion(entry, root=repo_home):
    if not entry or not STAGING_PATTERN.match(entry):
        raise ValueError('Invalid staging directory.')
    path = os.path.join(root, entry)

    with repo_lock('deletion-cleanup'):
        if not os.path.lexists(path):
            return True
        if not staged_repo_name(path) or set(os.listdir(path)) - {MARKER, PAYLOAD}:
            raise ValueError('This directory is not a verified repository deletion.')

        payload = os.path.join(path, PAYLOAD)
        if os.path.lexists(payload):
            if os.path.islink(payload) or not os.path.isdir(payload) or os.path.ismount(payload):
                raise ValueError('Unexpected staged repository path.')
            # Keep deleting ordinary files even if the filesystem holds some packs open.
            remove = subprocess.Popen(['rm', '-rf', '--one-file-system', '--', payload],
                                      stderr=subprocess.PIPE)
            _, errors = remove.communicate()
            if remove.returncode:
                logger.warning('Could not finish deleting %s: %s', entry, errors.splitlines()[0:1])
                return False
        os.unlink(os.path.join(path, MARKER))
        os.rmdir(path)
        return True

import os
import re
import shutil
import tempfile

from my_django.conf import settings
from my_django.db import models, transaction
from my_django.http import Http404
from my_django.contrib.auth.models import User
from my_mercurial import error, hg, ui

from django_hg.models import HgRepository, RepositoryUser
from my_klaus.repo import repo_lock, repo_name_pattern
from my_klaus.staged_deletions import PAYLOAD, STAGING_PREFIX, finish_staged_deletion, record_staged_deletion


def roots():
    return settings.DJANGO_HG_REPOSITORIES_DIR


def valid_name(name):
    return name not in ('.', '..', '.self') and not name.startswith((STAGING_PREFIX, '.hg-create-')) and bool(
        re.match(repo_name_pattern + r'\Z', name))


def repository_paths():
    paths = {}
    for visibility, root in roots().items():
        if not os.path.isdir(root):
            continue
        for name in os.listdir(root):
            path = os.path.join(root, name)
            metadata = os.path.join(path, '.hg')
            if (valid_name(name) and not os.path.islink(path) and not os.path.islink(metadata)
                    and os.path.isdir(metadata)):
                paths.setdefault(name, []).append((visibility, path))
    return paths


def discover():
    registered = {record.name: record for record in HgRepository.objects.all()}
    paths = repository_paths()
    repositories, problems = [], []
    for name in sorted(paths):
        candidates = paths[name]
        if len(candidates) != 1:
            problems.append((name, 'This name exists in more than one Hg root.'))
            continue
        visibility, path = candidates[0]
        record = registered.get(name)
        if record is None:
            record = HgRepository(name=name, anonymous_access=visibility == 'public')
            problems.append((name, 'Found on disk. Settings have not been saved in the database.'))
        elif record.repo_path != path:
            problems.append((name, 'The path saved in the database differs from the path on disk.'))
        record.repo_path = path
        record.storage = visibility
        repositories.append(record)
    for name in sorted(set(registered) - set(paths)):
        problems.append((name, 'Database entry has no repository under the Hg roots.'))
    return repositories, problems


def get_repository(name):
    candidates = repository_paths().get(name, [])
    if len(candidates) != 1:
        raise Http404
    visibility, path = candidates[0]
    try:
        record = HgRepository.objects.get(name=name)
    except HgRepository.DoesNotExist:
        record = HgRepository(name=name, anonymous_access=visibility == 'public')
    record.repo_path = path
    record.storage = visibility
    return record


def open_repository(record):
    mercurial_ui = ui.ui()
    mercurial_ui.setconfig('ui', 'interactive', 'off')
    try:
        return hg.repository(mercurial_ui, record.repo_path.encode('utf-8'))
    except (error.RepoError, error.RevlogError, OSError, IOError):
        raise Http404('Mercurial repository unavailable.')


def active_user(user):
    return (user.is_authenticated() and user.is_active
            and not getattr(getattr(user, 'cicero_profile', None), 'is_banned', False))


def allowed(record, user, level):
    if level == 1 and record.anonymous_access:
        return True
    if not active_user(user):
        return False
    if user.is_superuser:
        return True
    return record.pk is not None and record.repositoryuser_set.filter(
        user=user, permission__gte=level).exists()


def save_settings(record, data):
    users = {}
    for field, permission in (('readers', 1), ('writers', 3), ('owners', 7)):
        for username in data.get(field, '').splitlines():
            username = username.strip()
            if username:
                users[username] = permission
    accounts = dict((user.username, user) for user in User.objects.filter(username__in=users))
    if set(users) - set(accounts):
        raise ValueError('Enter existing usernames, one per line.')
    if record.pk is not None and record.owners().exists() and 7 not in users.values():
        raise ValueError('Keep at least one repository owner.')
    record.anonymous_access = 'public' in data
    record.summary = data.get('summary', '')[:255]
    record.repo_url = record.get_absolute_url()
    with transaction.commit_on_success():
        models.Model.save(record)
        record.repositoryuser_set.all().delete()
        for username, permission in users.items():
            record.repositoryuser_set.create(user=accounts[username], permission=permission)


def create_repository(name, user):
    if not valid_name(name) or len(name) > 50:
        raise ValueError('Use a repository name with letters, digits, dots, hyphens or underscores.')
    if name == 'all':
        raise ValueError('This repository name is reserved.')
    with repo_lock('hg'):
        if any(os.path.lexists(os.path.join(root, name)) for root in roots().values()):
            raise ValueError('A directory already uses this repository name.')
        if HgRepository.objects.filter(name=name).exists():
            raise ValueError('A database entry already uses this repository name.')
        root = roots()['private']
        if not os.path.isdir(root):
            os.makedirs(root)
        path = os.path.join(root, name)
        temporary = tempfile.mkdtemp(prefix='.hg-create-', dir=root)
        try:
            hg.repository(ui.ui(), temporary.encode('utf-8'), create=True)
            os.rename(temporary, path)
        except Exception:
            shutil.rmtree(temporary)
            raise
        record = HgRepository(name=name, repo_path=path, anonymous_access=False)
        try:
            save_settings(record, {'owners': user.username})
        except Exception:
            shutil.rmtree(path)
            raise
        return record


def directory_version(record):
    identity = os.lstat(record.repo_path)
    return '%s:%s:%r' % (identity.st_dev, identity.st_ino, identity.st_ctime)


def remove_repository(record):
    root = roots()[record.storage]
    directory = tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=root)
    payload = os.path.join(directory, PAYLOAD)
    try:
        os.rename(record.repo_path, payload)
    except OSError:
        os.rmdir(directory)
        raise
    try:
        if record.pk is not None:
            with transaction.commit_on_success():
                models.Model.delete(record)
    except Exception:
        os.rename(payload, record.repo_path)
        os.rmdir(directory)
        raise
    record_staged_deletion(directory, record.name)
    return finish_staged_deletion(os.path.basename(directory), root)

import errno
import os
import subprocess
from my_django.conf import settings

self_repo_name = '.self'

REPO_HOME = settings.REPO_HOME + '/' + self_repo_name
PROJECT_ROOT = settings.PROJECT_ROOT


def self_repo_owner():
    if os.path.isdir(os.path.join(REPO_HOME, '.git')):
        return None
    from my_django.db import connection
    from my_django.contrib.auth.models import User
    database = settings.DATABASES['default']
    if database['ENGINE'].endswith('.sqlite3') and not os.path.isfile(database['NAME']):
        return None
    if User._meta.db_table not in connection.introspection.table_names():
        return None
    admins = list(User.objects.filter(is_superuser=True, is_active=True).order_by('pk')[:1])
    return admins[0] if admins else None



def initialize_self_repo(owner):
    if not os.path.exists(os.path.join(PROJECT_ROOT, '.git')):
        subprocess.check_call(['git', 'init'], cwd=PROJECT_ROOT)
        subprocess.check_call(['git', 'add', '-f', 'db/.noremove', 'repo/git/.noremove',
                               'repo/hg/.noremove'], cwd=PROJECT_ROOT)
        subprocess.check_call(['git', 'add', '.'], cwd=PROJECT_ROOT)
        subprocess.check_call(['git', '-c', 'user.name=' + owner.username, '-c',
                               'user.email=' + (owner.email or 'admin@localhost'),
                               'commit', '-m', 'Initial project commit'], cwd=PROJECT_ROOT)

    try:
        os.symlink(PROJECT_ROOT, REPO_HOME)
    except OSError as error:
        if error.errno != errno.EEXIST or os.path.realpath(REPO_HOME) != os.path.realpath(PROJECT_ROOT):
            raise

    from my_klaus.models import Repo
    Repo.objects.get_or_create(name=self_repo_name, defaults=dict(
        url=REPO_HOME, users_owner=owner.username, users_read=owner.username,
        users_write=owner.username))


owner = self_repo_owner()
if owner is not None:
    initialize_self_repo(owner)

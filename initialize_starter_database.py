"""Create a fresh SQLite database and load the starter forum sections."""
import errno
import os
import tempfile


def load_starter_data():
    from my_django.core import serializers
    from my_django.db import transaction

    fixture = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           'cicero', 'fixtures', 'starter_forums.json')
    with open(fixture, 'rb') as source, transaction.commit_on_success():
        for record in serializers.deserialize('json', source):
            record.save()


def ensure_starter_database():
    from my_django.conf import settings

    database = settings.DATABASES['default']
    path = database['NAME']
    if (not database['ENGINE'].endswith('.sqlite3') or not path
            or path == ':memory:' or os.path.lexists(path)):
        return

    from my_django.core.management import call_command
    from my_django.db import connections

    directory = os.path.dirname(os.path.abspath(path))
    if not os.path.isdir(directory):
        try:
            os.makedirs(directory)
        except OSError as error:
            if error.errno != errno.EEXIST or not os.path.isdir(directory):
                raise

    connection = connections['default']
    fd, temporary = tempfile.mkstemp(prefix='.starter-db-', dir=directory)
    os.close(fd)
    try:
        # Build privately so concurrent workers can only see the finished file.
        connection.settings_dict['NAME'] = temporary
        try:
            call_command('syncdb', interactive=False, load_initial_data=False, verbosity=0)
            load_starter_data()
        finally:
            connection.close()
            connection.settings_dict['NAME'] = path

        try:
            os.link(temporary, path)
        except OSError as error:
            if error.errno != errno.EEXIST:
                raise
    finally:
        os.unlink(temporary)

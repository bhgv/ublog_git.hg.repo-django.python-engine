#!/usr/bin/env python

import sys

from my_django.core.management import execute_manager, setup_environ
try:
    import settings # Assumed to be in the same directory.
except ImportError:
    import sys
    sys.stderr.write("Error: Can't find the file 'settings.py' in the directory containing %r. It appears you've customized things.\nYou'll have to run django-admin.py, passing it your settings module.\n(If the file settings.py does indeed exist, it's causing an ImportError somehow.)\n" % __file__)
    sys.exit(1)

if __name__ == "__main__":
    if sys.argv[1:2] in (['runserver'], ['createsuperuser']):
        from initialize_starter_database import ensure_starter_database
        setup_environ(settings, original_settings_path=settings.__name__)
        ensure_starter_database()
    execute_manager(settings)

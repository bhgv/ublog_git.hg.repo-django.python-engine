import base64
import binascii

from my_django.contrib.auth import authenticate
from my_django.http import HttpResponse, HttpResponseBadRequest, HttpResponseForbidden, HttpResponseNotAllowed
from my_mercurial import error, util, wireproto
from my_mercurial.hgweb.protocol import HGTYPE, webproto

from django_hg.repositories import allowed, get_repository, open_repository
from my_klaus.repo import repo_lock


WRITE_COMMANDS = ('unbundle', 'pushkey')


class WireRequest(object):
    def __init__(self, request):
        self.form = {key.encode('utf-8'): [value.encode('utf-8') for value in values]
                     for key, values in request.GET.lists()}
        self.env = request.META
        self.read = request.read

    def drain(self):
        for chunk in iter(lambda: self.read(65536), b''):
            pass


class MercurialTransport(webproto):
    def redirect(self):
        # Repository output is collected from its UI, without changing process stdout.
        pass


def authenticate_basic(request):
    if not request.is_secure():
        return None
    parts = request.META.get('HTTP_AUTHORIZATION', '').split()
    if len(parts) != 2 or parts[0].lower() != 'basic':
        return None
    try:
        username, password = base64.b64decode(parts[1]).split(':', 1)
        return authenticate(username=username.decode('utf-8'), password=password.decode('utf-8'))
    except (ValueError, UnicodeError, binascii.Error):
        return None


def wire_response(request, record, command):
    if command not in wireproto.commands:
        return HttpResponseBadRequest('Unknown Mercurial command.')
    writing = command in WRITE_COMMANDS
    if writing and request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    if writing and not request.is_secure():
        return HttpResponseForbidden('Use HTTPS to push to Mercurial.')

    user = request.user if not writing else None
    permission = 3 if writing else 1
    if user is None or not allowed(record, user, permission):
        user = authenticate_basic(request)
        if user is None or not allowed(record, user, permission):
            response = HttpResponse('Mercurial authentication required.', status=401)
            response['WWW-Authenticate'] = 'Basic realm="Mercurial"'
            return response

    wire_request = WireRequest(request)
    transport = MercurialTransport(wire_request)
    try:
        if writing:
            with repo_lock('hg'):
                record = get_repository(record.name)
                if not allowed(record, user, permission):
                    return HttpResponseForbidden('Write permission required.')
                repository = open_repository(record)
                repository.ui.pushbuffer()
                try:
                    result = wireproto.dispatch(repository, transport, command)
                finally:
                    output = repository.ui.popbuffer()
            if isinstance(result, wireproto.pushres):
                return HttpResponse('%d\n%s' % (result.res, output), content_type=HGTYPE)
            if isinstance(result, wireproto.pusherr):
                wire_request.drain()
                return HttpResponse('0\n%s\n' % result.res, content_type=HGTYPE)
        else:
            result = wireproto.dispatch(open_repository(record), transport, command)
        if isinstance(result, wireproto.streamres):
            result = result.gen
        return HttpResponse(result, content_type=HGTYPE)
    except (KeyError, ValueError, IOError, error.RepoError, error.RevlogError, util.Abort):
        return HttpResponseBadRequest('Mercurial command failed.')

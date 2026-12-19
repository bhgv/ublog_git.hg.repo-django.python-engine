import os
import tempfile
from logging import getLogger

#from my_django.http import HttpResponse
from my_django.http import HttpResponseNotAllowed, HttpResponseNotModified, HttpResponse, HttpResponseRedirect, HttpResponseForbidden, HttpResponseBadRequest, Http404

from my_django.contrib.auth.forms import AuthenticationForm
from my_django.core.urlresolvers import reverse
from my_django.db import transaction
from my_django.shortcuts import get_object_or_404

from my_django.views.decorators.csrf import csrf_exempt, csrf_protect
from my_django.views.decorators.http import require_POST
from my_sh import sh
from my_sh.sh.contrib import git
from my_klaus.models import Repo, Comment
from my_django.conf import settings
from my_klaus import self_repo_name
from my_klaus.repo import RepoManager, fresh_repo_list, repo_lock
from my_klaus.staged_deletions import (PAYLOAD, STAGING_PREFIX, finish_staged_deletion,
                                      record_staged_deletion)

logger = getLogger(__name__)


def post_redirect(request):
    return request.POST.get('redirect', request.META.get('HTTP_REFERER', '/'))


def login_required(func):
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated():
            return HttpResponse(u'You should login first!')
        return func(request, *args, **kwargs)
    return wrapper


#    if request.user.is_authenticated():
#        usernm = request.user.username
#        return HttpResponse("You already logged %s." % (usernm,))
#    else:
#        if request.method == 'POST': # If the form has been submitted...
#            #form = LoginForm(request.POST) # A form bound to the POST data
#            #if form.is_valid(): # All validation rules pass
#            
#            from my_django.contrib.auth import authenticate, login
#            
#            user = authenticate(username=usernm, password=passwd)
#            if user is not None:
#                if user.is_active:
#                    # Redirect to a success page.
#                    login(request, user)
                    #return HttpResponse(u'ok')
                    #return HttpResponseRedirect(reverse('scipio_login') + '?redirect=' + request.path)
                    #print post_redirect(request)
#                    return HttpResponseRedirect(post_redirect(request))



@csrf_exempt
@login_required
def post_comment(request):
    data = request.POST
    path = data['path']
    repo_url = data['repo_url']
    repo = Repo.objects.get(url=repo_url)
    line = data['line']
    text = data['text']
    rev = data['rev']
    Comment.objects.create(repo = repo,file_path=path,rev=rev,line=line,content=text)
    #return HttpResponse('ok')
    return HttpResponseRedirect(post_redirect(request))


@csrf_exempt
@login_required
def clone_repo(request):
    data = request.POST
    repo_url = data['repo_url']
    repo_home = settings.REPO_HOME
    # A single directory name creates a repository; other inputs clone one.
    is_local_name = (repo_url not in ('', '.', '..') and
                     '/' not in repo_url and '\\' not in repo_url and
                     ':' not in repo_url and not repo_url.startswith('-'))
    with repo_lock('write'):
        if is_local_name:
            repo_path = os.path.join(repo_home, repo_url)
            if os.path.exists(repo_path):
                return HttpResponseBadRequest('Repository already exists')
            os.mkdir(repo_path)
            git.init(_cwd=repo_path)
        else:
            if not repo_url or repo_url.startswith('-') or repo_url in ('.', '..'):
                return HttpResponseBadRequest('Invalid repository name or URL')
            try:
                git.clone(repo_url, _cwd=repo_home)
            except sh.ErrorReturnCode:
                return HttpResponseBadRequest('Clone failed; check URL and access')
        fresh_repo_list()
    #return HttpResponse('ok')
    return HttpResponseRedirect(post_redirect(request))


@require_POST
@csrf_protect
def update_settings(request, repo):
    git_repo = RepoManager.get_repo(repo)
    with repo_lock('registry'):
        repo_obj = get_object_or_404(Repo, url=git_repo)
        if not repo_obj.can_manage(request.user, allow_moderator=True):
            return HttpResponseForbidden('Only repository managers can update Git settings.')
        repo_obj.users_owner = '\n'.join(request.POST['perm_owners'].splitlines())
        repo_obj.users_read = '\n'.join(request.POST['perm_readers'].splitlines())
        repo_obj.users_write = '\n'.join(request.POST['perm_writers'].splitlines())
        repo_obj.save()
    return HttpResponseRedirect(reverse('klaus:settings', kwargs={'repo': repo}))


@require_POST
@csrf_protect
def delete_repo(request, repo):
    if not request.user.is_authenticated() or repo == self_repo_name:
        return HttpResponseForbidden('This repository cannot be deleted.')

    with repo_lock('write'):
        git_repo = RepoManager.get_repo(repo)
        with repo_lock('registry'):
            repo_obj = get_object_or_404(Repo, url=git_repo)
            if not repo_obj.can_manage(request.user):
                return HttpResponseForbidden('Only the owner or an administrator can delete this Git.')
            version = git_repo.deletion_version()
            if version is None:
                return HttpResponseForbidden('This repository cannot be deleted.')
            if (request.POST.get('repo_id') != str(repo_obj.pk)
                    or request.POST.get('deletion_version') != version):
                return HttpResponseBadRequest('The repository has changed. Open Settings again to confirm deletion.')

            staging_dir = tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=settings.REPO_HOME)
            staged_repo = os.path.join(staging_dir, PAYLOAD)
            try:
                os.rename(git_repo.path, staged_repo)
            except OSError:
                os.rmdir(staging_dir)
                raise
            try:
                with transaction.commit_on_success():
                    repo_obj.delete()
            except Exception:
                os.rename(staged_repo, git_repo.path)
                os.rmdir(staging_dir)
                raise

    try:
        record_staged_deletion(staging_dir, repo)
        if finish_staged_deletion(os.path.basename(staging_dir)):
            return HttpResponseRedirect(reverse('klaus:git-list'))
        logger.warning('Files remain after removing Git repository %s in %s', repo, staging_dir)
    except (IOError, OSError, ValueError):
        logger.exception('Could not remove staged Git repository %s', staging_dir)
    return HttpResponse('The repository was removed from the list. An administrator can review remaining files in Git Tools.', status=202)

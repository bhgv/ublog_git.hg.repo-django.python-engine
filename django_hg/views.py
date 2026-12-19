# -*- coding: utf-8 -*-
import difflib
import logging
import os
from datetime import datetime

from my_django.core.urlresolvers import reverse
from my_django.http import (Http404, HttpResponse, HttpResponseBadRequest,
                            HttpResponseForbidden, HttpResponseNotAllowed, HttpResponseRedirect)
from my_django.shortcuts import render
from my_django.views.decorators.csrf import csrf_protect
from my_django.views.decorators.http import require_POST
from my_mercurial import error, util

from cicero.views import _get_left_side_cont
from django_hg.repositories import (active_user, allowed, create_repository, directory_version,
                                    discover, get_repository, open_repository, remove_repository,
                                    roots, save_settings)
from django_hg.wire import wire_response
from my_klaus.repo import repo_lock
from my_klaus.staged_deletions import finish_staged_deletion, staged_deletions

logger = logging.getLogger(__name__)
PAGE_SIZE = 30
MAX_PREVIEW = 128 * 1024


def display(request, template, **context):
    context['groups'] = _get_left_side_cont()
    return render(request, 'django_hg/' + template + '.html', context)


def can_use_tools(user):
    return user.is_superuser and active_user(user)


def text(value):
    return value.decode('utf-8', 'replace') if isinstance(value, str) else value


def commit_info(context):
    return dict(rev=context.rev(), node=context.hex(), author=text(context.user()),
                message=text(context.description()), date=datetime.fromtimestamp(context.date()[0]))


@csrf_protect
def repo_list(request):
    entries, _ = discover()
    repositories = []
    for record in entries:
        if not allowed(record, request.user, 1):
            continue
        try:
            repository = open_repository(record)
            if len(repository):
                record.last_commit = commit_info(repository['tip'])
        except (Http404, error.LookupError, error.RevlogError):
            record.unavailable = True
        repositories.append(record)
    if 'by-last-update' in request.GET:
        repositories.sort(key=lambda r: r.last_commit['date'] if hasattr(r, 'last_commit') else datetime.min,
                          reverse=True)
    return display(request, 'repo_list', repositories=repositories,
                   can_add=active_user(request.user), can_use_tools=can_use_tools(request.user))


@require_POST
@csrf_protect
def add_repository(request):
    if not active_user(request.user):
        return HttpResponseForbidden('Sign in to add a Mercurial repository.')
    try:
        record = create_repository(request.POST.get('name', '').strip(), request.user)
    except (ValueError, OSError, IOError, error.RepoError, util.Abort) as exception:
        logger.info('Hg repository creation failed: %s', exception)
        return HttpResponseBadRequest(str(exception) if isinstance(exception, ValueError)
                                      else 'Could not create the Mercurial repository.')
    return HttpResponseRedirect(record.get_absolute_url())


@csrf_protect
def repository_settings(request, name):
    if request.method not in ('GET', 'HEAD', 'POST'):
        return HttpResponseNotAllowed(['GET', 'HEAD', 'POST'])
    with repo_lock('hg'):
        record = get_repository(name)
        if not allowed(record, request.user, 7):
            return HttpResponseForbidden('Only owners and administrators can manage this repository.')
        version = directory_version(record)
        if request.method == 'POST':
            if request.POST.get('version') != version:
                return HttpResponseBadRequest('The repository has changed. Open Settings again.')
            if request.POST.get('action') == 'delete':
                try:
                    complete = remove_repository(record)
                except (IOError, OSError, ValueError):
                    logger.exception('Could not complete Hg deletion for %r', name)
                    return HttpResponse('The deletion could not finish. Check Hg Tools or the server log.', status=500)
                if not complete:
                    return HttpResponse('The repository was unlisted. Retry cleanup in Hg Tools.', status=202)
                return HttpResponseRedirect(reverse('hg-list'))
            if request.POST.get('action') != 'update':
                return HttpResponseBadRequest('Unknown settings action.')
            try:
                save_settings(record, request.POST)
            except ValueError as exception:
                return HttpResponseBadRequest(str(exception))
            return HttpResponseRedirect(reverse('hg-settings', kwargs={'name': name}))
        members = {1: [], 3: [], 7: []}
        if record.pk is not None:
            for member in record.repositoryuser_set.select_related('user').order_by('user__username'):
                members[member.permission].append(member.user.username)
        else:
            members[7].append(request.user.username)
    return display(request, 'settings', repository=record, version=version,
                   readers='\n'.join(members[1]), writers='\n'.join(members[3]), owners='\n'.join(members[7]))


def file_context(context, path):
    if not path or path not in context:
        raise Http404
    return context.filectx(path)


def tree_entries(context, path):
    result = {}
    for name in context.manifest():
        if not name.startswith(path):
            continue
        child, separator, _ = name[len(path):].partition('/')
        result[child] = (path + child + separator, bool(separator))
    return [dict(name=text(child), path=text(result[child][0]), directory=result[child][1])
            for child in sorted(result, key=lambda child: (not result[child][1], child.lower()))]


def history_page(request, repository, context, path, repository_wide=False):
    try:
        page = max(1, int(request.GET.get('page', 1)))
    except (ValueError, OverflowError):
        page = 1
    query = request.GET.get('q', '').strip()[:200]
    commits = []
    start = len(repository) - 1 if repository_wide else context.rev()
    if start < 0:
        positions = ()
    elif repository_wide:
        positions = xrange(start, -1, -1)
    else:
        positions = [start] + sorted(repository.changelog.ancestors(start), reverse=True)
    count = 0
    for rev in positions:
        current = repository[rev]
        if path and path not in current.files():
            continue
        if query and query.lower() not in text(current.description() + '\n' + current.user()).lower():
            continue
        count += 1
        if count <= (page - 1) * PAGE_SIZE:
            continue
        commits.append(commit_info(current))
        if len(commits) > PAGE_SIZE:
            break
    return dict(commits=commits[:PAGE_SIZE], previous=page - 1 if page > 1 else None,
                next_page=page + 1 if len(commits) > PAGE_SIZE else None, query=query)


def changeset(context, file_path=None):
    parent = context.p1()
    files = [file_path] if file_path else context.files()
    budget = 1024 * 1024
    changes = []
    for index, name in enumerate(files):
        old = parent.filectx(name) if name in parent else None
        new = context.filectx(name) if name in context else None
        change = dict(path=text(name), old=old is not None, new=new is not None)
        changes.append(change)
        total = sum(file.size() for file in (old, new) if file is not None)
        if index >= 100 or total > MAX_PREVIEW or total > budget:
            change['notice'] = 'Diff exceeds the preview limit.'
            continue
        budget -= total
        before, after = [file.data() if file is not None else '' for file in (old, new)]
        if '\x00' in before or '\x00' in after:
            change['notice'] = 'Binary file.'
            continue
        old_lines, new_lines = before.splitlines(), after.splitlines()
        if len(old_lines) + len(new_lines) > 2000 or len(old_lines) * len(new_lines) > 250000:
            change['notice'] = 'Diff exceeds the preview limit.'
            continue
        change['diff'] = '\n'.join(difflib.unified_diff(text(before).splitlines(), text(after).splitlines(),
                                                      fromfile=text(name), tofile=text(name), lineterm=''))
    return dict(commit=commit_info(context), changes=changes, parent=parent.hex())


def repo(request, name, action='overview', rev='tip', path=''):
    record = get_repository(name)
    if 'cmd' in request.GET:
        if action != 'overview' or path:
            raise Http404
        return wire_response(request, record, request.GET['cmd'])
    if not allowed(record, request.user, 1):
        return HttpResponseForbidden('You do not have read access to this Mercurial repository.')
    repository = open_repository(record)
    context = dict(repository=record, can_manage=allowed(record, request.user, 7),
                   clone_url=request.build_absolute_uri(record.get_absolute_url()),
                   empty=not len(repository), action=action, path=path)
    if not len(repository):
        if action not in ('overview', 'browse', 'changesets', 'history') or rev != 'tip' or path:
            raise Http404
        return display(request, 'repository', **context)
    try:
        revision = repository[rev.encode('utf-8')]
        requested_path = path.encode('utf-8')
        context.update(rev=revision.hex(), branch=text(revision.branch()),
                       branches=[(text(branch), repository[nodes[-1]].hex())
                                 for branch, nodes in sorted(repository.branchmap().items()) if nodes])
        if action in ('raw', 'binary') or (action in ('browse', 'show') and
                                            ('download' in request.GET or 'raw' in request.GET)):
            data = file_context(revision, requested_path).data()
            response = HttpResponse(data, content_type='application/octet-stream')
            response['Content-Disposition'] = 'attachment'
            response['X-Content-Type-Options'] = 'nosniff'
            return response
        if action in ('overview', 'browse', 'tree', 'show'):
            if requested_path and requested_path in revision:
                file = file_context(revision, requested_path)
                context.update(file=True, size=file.size())
                if file.size() <= MAX_PREVIEW:
                    value = file.data()
                    if '\x00' not in value:
                        context.update(preview=text(value), preview_available=True)
            else:
                prefix = requested_path.rstrip('/') + '/' if requested_path else ''
                entries = tree_entries(revision, prefix)
                if not entries and requested_path:
                    raise Http404
                context.update(entries=entries, directory=True,
                               parent_dir=text(prefix.rstrip('/').rpartition('/')[0]))
                if action == 'overview':
                    context.update(history_page(request, repository, revision, '', repository_wide=rev == 'tip'))
        elif action == 'history' or (action == 'changesets' and rev == 'tip') or action == 'log':
            context.update(history_page(request, repository, revision, requested_path, repository_wide=rev == 'tip'))
        elif action in ('commit', 'changesets', 'diff'):
            context.update(changeset(revision, requested_path or None))
        else:
            raise Http404
    except (error.LookupError, error.RepoError, error.RevlogError, KeyError, ValueError):
        raise Http404('Mercurial revision or file not found.')
    return display(request, 'repository', **context)


@csrf_protect
def tools(request):
    if not can_use_tools(request.user):
        return HttpResponseForbidden('Mercurial Tools requires an administrator.')
    cleanup_message = None
    if request.method == 'POST':
        root = roots().get(request.POST.get('storage'))
        if request.POST.get('action') != 'finish_deletion' or not root:
            return HttpResponseBadRequest('Unknown Mercurial maintenance action.')
        try:
            complete = finish_staged_deletion(request.POST.get('name'), root)
            cleanup_message = 'Remaining files removed.' if complete else 'Some files are still held open.'
        except (IOError, OSError, ValueError):
            cleanup_message = 'Cleanup could not finish. Only verified deletions can be retried.'
    elif request.method not in ('GET', 'HEAD'):
        return HttpResponseNotAllowed(['GET', 'HEAD', 'POST'])
    records, problems = discover()
    checks = []
    for record in records:
        try:
            repository = open_repository(record)
            count = len(repository)
            if count:
                repository['tip'].manifest()
            checks.append((record.name, '%d changesets. Repository opens.' % count))
        except (Http404, error.RevlogError, error.LookupError, OSError, IOError):
            checks.append((record.name, 'Repository could not be opened or read.'))
    deletions = []
    for storage, root in roots().items():
        for entry in staged_deletions(root):
            entry['storage'] = storage
            deletions.append(entry)
    return display(request, 'tools', checks=checks, problems=problems,
                   deletions=deletions, cleanup_message=cleanup_message)

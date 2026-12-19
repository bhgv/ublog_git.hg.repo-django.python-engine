# -*- coding: utf-8 -*-
import os
import stat
import json
import logging
from subprocess import CalledProcessError

from my_django.conf import settings
from my_django.http import HttpResponse, HttpResponseForbidden
from my_django.shortcuts import get_object_or_404
from my_django.views.decorators.csrf import csrf_protect
from my_django.views.generic import TemplateView

from my_dulwich.objects import Blob
import my_dulwich.web

from my_klaus import markup, utils
from my_klaus.maintenance import inspect_repository, maintenance_targets
from my_klaus.highlighting import highlight_or_render

from my_klaus.utils import parent_directory, subpaths, guess_is_binary, guess_is_image
from my_klaus.repo import RepoManager, RepoException
from my_klaus.staged_deletions import finish_staged_deletion, staged_deletions
from my_klaus.models import Comment, Repo

logger = logging.getLogger(__name__)


def can_use_git_tools(user):
    if not (user.is_authenticated() and user.is_active and user.is_superuser):
        return False
    profile = getattr(user, 'cicero_profile', None)
    return not (profile and profile.is_banned)


class KlausContextMixin(object):
    def get_context_data(self, **ctx):
        context = super(KlausContextMixin, self).get_context_data(**ctx)
        context['KLAUS_SITE_NAME'] = getattr(
            settings, 'KLAUS_SITE_NAME', 'Git Repos')
        context['KLAUS_VERSION'] = utils.KLAUS_VERSION
        return context


class KlausTemplateView(KlausContextMixin, TemplateView):
    pass


class RepoListView(KlausTemplateView):
    """Shows a list of all repos and can be sorted by last update. """

    template_name = 'klaus/repo_list.html'
    view_name = 'git-list'

    def get_context_data(self, **ctx):
        context = super(RepoListView, self).get_context_data(**ctx)

        if 'by-last-update' in self.request.GET:
            sort_key = lambda repo: repo.get_last_updated_at()
            reverse = True
        else:
            sort_key = lambda repo: repo.name
            reverse = False

        repos = sorted(RepoManager.all_repos(), key=sort_key,
                                  reverse=reverse)
        repos2 = []
        for repo in repos:
            try:
                repo_obj = Repo.objects.get(url=repo)
            except Repo.DoesNotExist:
                continue
            if repo_obj.can_read(self.request.user):
                repos2.append(repo)
        
        context['repos'] = repos2
        context['can_use_git_tools'] = can_use_git_tools(self.request.user)
        return context


class ToolsView(KlausTemplateView):
    template_name = 'klaus/tools.html'

    def dispatch(self, request, *args, **kwargs):
        if not can_use_git_tools(request.user):
            return HttpResponseForbidden('Git Tools requires an administrator.')
        return super(ToolsView, self).dispatch(request, *args, **kwargs)

    def get_context_data(self, **context):
        context = super(ToolsView, self).get_context_data(**context)
        context['targets'] = maintenance_targets()
        context['staged_deletions'] = list(staged_deletions())
        return context

    def post(self, request, *args, **kwargs):
        action, name = request.POST.get('action'), request.POST.get('name')
        if action == 'finish_deletion':
            try:
                complete = finish_staged_deletion(name)
                message = ('Remaining files removed.' if complete else
                           'Some files are still held open or could not be removed. You can retry cleanup.')
            except ValueError:
                message = 'Cleanup is only available for verified repository deletions.'
            except (IOError, OSError):
                logger.exception('Could not finish repository deletion %r', name)
                message = 'Cleanup could not finish. Check the server log for details.'
            context = self.get_context_data()
            context['cleanup_message'] = message
            return self.render_to_response(context)
        if action not in ('scan', 'cleanup', 'registry') or not name:
            return HttpResponse('Unknown maintenance action or repository.', status=400)
        try:
            messages = inspect_repository(name, action, request.user.username)
        except CalledProcessError as error:
            messages = ['Git reported an error. Review the repository before retrying.',
                        error.output.decode('utf-8', 'replace')[-2000:] if error.output else '']
        except (ValueError, OSError, IOError):
            logger.exception('Git maintenance failed for %r', name)
            messages = ['Maintenance stopped for this entry. Check the server log for details.']
        return HttpResponse(json.dumps(messages), content_type='application/json')


class BaseRepoView(KlausTemplateView):
    """
    Base for all views with a repo context.

    The arguments `repo`, `rev`, `path` (see `dispatch_request`) define the
    repository, branch/commit and directory/file context, respectively --
    that is, they specify what (and in what state) is being displayed in all the
    derived views.

    For example: The 'history' view is the `git log` equivalent, i.e. if `path`
    is "/foo/bar", only commits related to "/foo/bar" are displayed, and if
    `rev` is "master", the history of the "master" branch is displayed.
    """

    view_name = None
    "required by templates"

    def get_context_data(self, **ctx):
        context = super(BaseRepoView, self).get_context_data(**ctx)
        repo = RepoManager.get_repo(self.kwargs['repo'])
        repo_obj = get_object_or_404(Repo, url=repo)
        user = self.request.user
        is_owner = repo_obj.can_manage(user, allow_moderator=True)
        is_may_read = is_owner or repo_obj.can_read(user)

        path = self.kwargs.get('path', '')
        context.update(view=self.view_name, repo=repo, repo_url=repo, repo_obj=repo_obj,
                       path=path, is_may_read=is_may_read, is_owner=is_owner,
                       is_settings=False)
        if not is_may_read:
            return context

        rev = self.kwargs.get('rev')
        if rev is None:
            rev = repo.get_default_branch()
            if rev is None:
                if self.view_name in ('history', 'settings') and not path:
                    return context
                raise RepoException("Empty repository")
        try:
            commit = repo.get_commit(rev)
        except KeyError:
            raise RepoException("No such commit %r" % rev)

        try:
            blob_or_tree = repo.get_blob_or_tree(commit, path.encode())
        except KeyError:
            raise RepoException("File not found")
        context.update({
            'rev': rev,
            'commit': commit,
            'branches': repo.get_branch_names(exclude=rev),
            'tags': repo.get_tag_names(),
            'blob_or_tree': blob_or_tree,
            'subpaths': list(subpaths(path)) if path else None,
        })
        context['csid'] = context['commit'].id.decode()
        return context


class TreeViewMixin(object):
    """
    Implements the logic required for displaying the current directory in the
    sidebar

    """
    def get_context_data(self, **ctx):
        context = super(TreeViewMixin, self).get_context_data(**ctx)
        if 'commit' in context:
            context['root_tree'] = self.listdir(context)
        return context

    def listdir(self, context):
        """Return a list of directories and files in the current path of the selected commit."""
        root_directory = context['path'] or ''
        root_directory = self.get_root_directory(root_directory, context['blob_or_tree'])
        return context['repo'].listdir(
            context['commit'],
            root_directory
        )

    def get_root_directory(self, root_directory, blob_or_tree):
        if isinstance(blob_or_tree, Blob):
            # 'path' is a file (not folder) name
            root_directory = parent_directory(root_directory)
        return root_directory


class HistoryView(TreeViewMixin, BaseRepoView):
    """
    Show commits of a branch + path, just like `git log`. With
    pagination.
    """

    template_name = 'klaus/history.html'
    view_name = 'history'

    def get_context_data(self, **ctx):
        context = super(HistoryView, self).get_context_data(**ctx)
        if 'commit' not in context:
            return context
        page = context['page'] = int(self.request.GET.get('page', 0))

        if page:
            history_length = 30
            skip = (page - 1) * 30 + 10
            if page > 7:
                context['previous_pages'] = [0, 1, 2, None] + range(page)[-3:]
            else:
                context['previous_pages'] = range(page)
        else:
            history_length = 10
            skip = 0

        h = context['repo'].history

        history = context['repo'].history(
            context['commit'],
            context['path'],
            history_length + 1,
            skip
        )
        if len(history) == history_length + 1:
            # At least one more commit for next page left
            more_commits = True
            # We don't want show the additional commit on this page
            history.pop()
        else:
            more_commits = False

        context.update({
            'history': history,
            'more_commits': more_commits,
        })
        #import pdb;pdb.set_trace()
        return context


class BlobViewMixin(object):
    def get_context_data(self, **ctx):
        context = super(BlobViewMixin, self).get_context_data(**ctx)
        context['filename'] = os.path.basename(context['path'])
        return context


class BlobView(BlobViewMixin, TreeViewMixin, BaseRepoView):
    """ Shows a file rendered using ``pygmentize`` """

    template_name = 'klaus/view_blob.html'
    view_name = 'blob'

    def get_context_data(self, **ctx):
        context = super(BlobView, self).get_context_data(**ctx)
        if not context['is_may_read']:
            return context

        if not isinstance(context['blob_or_tree'], Blob):
            raise RepoException("Not a blob")

        binary = guess_is_binary(context['blob_or_tree'])
        too_large = sum(map(len, context['blob_or_tree'].chunked)) > 100 * 1024
        if binary:
            context.update({
                'is_markup': False,
                'is_binary': True,
                'is_image': False,
            })
            if guess_is_image(context['filename']):
                context.update({
                    'is_image': True,
                })
        elif too_large:
            context.update({
                'too_large': True,
                'is_markup': False,
                'is_binary': False,
            })
        else:
            render_markup = 'markup' not in self.request.GET
            rendered_code = highlight_or_render(
                context['blob_or_tree'].data,
                context['filename'],
                render_markup
            )
            comment_list = Comment.objects.filter(repo=context['repo_obj'],file_path=context['path'])
            context.update({
                'too_large': False,
                'is_markup': markup.can_render(context['filename']),
                'render_markup': render_markup,
                'rendered_code': rendered_code,
                'is_binary': False,
                "comment_list":comment_list
            })
        return context


class RawView(BlobViewMixin, BaseRepoView):
    """
    Shows a single file in raw for (as if it were a normal filesystem file
    served through a static file server)
    """
    view_name = 'raw'

    def dispatch(self, *args, **kwargs):
        self.kwargs = kwargs
        context = self.get_context_data()
        if 'blob_or_tree' not in context:
            return HttpResponseForbidden('This repository is private.')
        response = HttpResponse(context['blob_or_tree'].chunked)
        if self.request.GET.get('download') == '1':
            response['Content-Type'] = 'application/octet-stream'
            response['Content-Disposition'] = 'attachment'
        return response


class CommitView(BaseRepoView):
    template_name = 'klaus/view_commit.html'
    view_name = 'commit'

    def get_context_data(self, **ctx):
        context = super(CommitView, self).get_context_data(**ctx)
        if not context['is_may_read']:
            return context
        commit = context['commit']
        repo = context['repo']
        summary, file_changes = repo.commit_diff(commit)
        context['summary'] = summary
        context['file_changes'] = file_changes
        return context


class SettingsView(BaseRepoView):
    template_name = 'klaus/view_settings.html'
    view_name = 'settings'

    def get(self, request, *args, **kwargs):
        context = self.get_context_data(**kwargs)
        if not context['is_owner']:
            return HttpResponseForbidden('Only repository managers can open Git settings.')
        return self.render_to_response(context)

    def get_context_data(self, **ctx):
        context = super(SettingsView, self).get_context_data(**ctx)
        repo_obj = context['repo_obj']
        context.update(perm_owners=repo_obj.users_owner, perm_readers=repo_obj.users_read,
                       perm_writers=repo_obj.users_write, is_settings=True)
        if repo_obj.can_manage(self.request.user):
            context['deletion_version'] = context['repo'].deletion_version()
        return context


repo_list = RepoListView.as_view()
tools = csrf_protect(ToolsView.as_view())
history = HistoryView.as_view()
commit = CommitView.as_view()
blob = BlobView.as_view()
raw = RawView.as_view()
settings = csrf_protect(SettingsView.as_view())

from my_django.conf.urls.defaults import url

from django_hg import views
from my_klaus.repo import repo_name_pattern

name = r'(?P<name>' + repo_name_pattern + r')'
action = r'(?P<action>[a-zA-Z0-9]+)'
revision = r'(?P<rev>[^/]+)'

urlpatterns = [
    url(r'^$', views.repo_list, name='hg-list'),
    url(r'^all/$', views.repo_list, name='hg-list-all'),
    url(r'^_maintenance/add/$', views.add_repository, name='hg-add'),
    url(r'^_maintenance/tools/$', views.tools, name='hg-tools'),
    url(r'^' + name + '/settings/$', views.repository_settings, name='hg-settings'),
    url(r'^' + name + '/' + action + '/' + revision + r'/(?P<path>.+)$',
        views.repo, name='hg-repo-action-rev-path'),
    url(r'^' + name + '/' + action + '/' + revision + '/$', views.repo, name='hg-repo-action-rev'),
    url(r'^' + name + '/' + action + '/$', views.repo, name='hg-repo-action'),
    url(r'^' + name + '/$', views.repo, name='hg-repo'),
]

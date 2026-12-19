from my_django.db import models


class Repo(models.Model):
    name = models.CharField(max_length=200)
    url = models.CharField(max_length=200)
    users_owner = models.CharField(max_length=50)
    users_read = models.CharField(max_length=700)
    users_write = models.CharField(max_length=700)

    def __unicode__(self):
        name = self.name if self.name and self.name.strip() else u'Unnamed repository'
        if self.pk is None:
            return name
        return u'%s (#%s)' % (name, self.pk)

    def can_manage(self, user, allow_moderator=False):
        if not user.is_authenticated() or not user.is_active:
            return False
        profile = getattr(user, 'cicero_profile', None)
        if profile and profile.is_banned:
            return False
        return (user.is_superuser or user.username in self.users_owner.splitlines()
                or bool(allow_moderator and profile and profile.moderator))

    def can_read(self, user):
        if not (self.users_read or self.users_write) or self.can_manage(user, allow_moderator=True):
            return True
        if not user.is_authenticated() or not user.is_active:
            return False
        profile = getattr(user, 'cicero_profile', None)
        readers = self.users_read.splitlines() + self.users_write.splitlines()
        return not (profile and profile.is_banned) and user.username in readers


class Comment(models.Model):
    repo = models.ForeignKey(Repo, on_delete=models.CASCADE)
    rev = models.CharField(max_length=200)#tag
    file_path = models.CharField(max_length=200)#tag
    line = models.IntegerField()
    content = models.CharField(max_length=200)
    

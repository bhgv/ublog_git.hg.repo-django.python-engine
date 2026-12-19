import fcntl
import logging
import os
import subprocess

from my_dulwich.server import ReceivePackHandler
from my_dulwich.protocol import ZERO_SHA

logger = logging.getLogger(__name__)


def update_worktree(path):
    # Receive-pack has already moved HEAD. Use the previous index as the
    # baseline so Git removes deleted paths and checks for local edits.
    previous_tree = subprocess.check_output(['git', 'write-tree'], cwd=path).strip()
    subprocess.check_call(['git', 'read-tree', '-m', '-u', previous_tree, 'HEAD'], cwd=path)


class my_ReceivePackHandler(ReceivePackHandler):
    """Receive objects and refresh the worktree after updating its HEAD."""

    def _apply_pack(self, refs):
        status = super(my_ReceivePackHandler, self)._apply_pack(refs)
        head_ref = self.repo.refs.get_symrefs().get(b'HEAD')
        successful = dict(status)
        self._checkout_needed = (successful.get(b'unpack') == b'ok' and any(
            ref == head_ref and sha != ZERO_SHA and
            successful.get(ref) == b'ok' for oldsha, sha, ref in refs))
        return status

    def handle(self):
        self._checkout_needed = False
        if self.advertise_refs or self.repo.bare:
            return super(my_ReceivePackHandler, self).handle()

        with open(os.path.join(self.repo.controldir(), 'worktree-update.lock'), 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                super(my_ReceivePackHandler, self).handle()
            finally:
                if self._checkout_needed:
                    try:
                        update_worktree(self.repo.path)
                    except (OSError, subprocess.CalledProcessError):
                        # The refs were accepted even if checkout cannot proceed.
                        logger.exception('Worktree checkout failed for %s', self.repo.path)

"""兼容别名（deprecated）：``shepherd.flow.story_owner`` 即 :mod:`shepherd.flow.issue_owner`。"""

import sys

from . import issue_owner as _impl

sys.modules[__name__] = _impl

"""兼容别名（deprecated）：``shepherd.tools.story_delete`` 即 :mod:`shepherd.tools.issue_delete`。"""

import sys

from . import issue_delete as _impl

sys.modules[__name__] = _impl

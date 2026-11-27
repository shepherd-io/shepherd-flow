"""兼容别名（deprecated）：``shepherd.tools.story_archive`` 即 :mod:`shepherd.tools.issue_archive`。"""

import sys

from . import issue_archive as _impl

sys.modules[__name__] = _impl

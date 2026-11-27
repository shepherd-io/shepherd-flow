"""兼容别名（deprecated）：``shepherd.tools.story_approval`` 即 :mod:`shepherd.tools.issue_approval`。"""

import sys

from . import issue_approval as _impl

sys.modules[__name__] = _impl

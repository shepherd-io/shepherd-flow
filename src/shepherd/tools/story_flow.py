"""兼容别名（deprecated）：``shepherd.tools.story_flow`` 即 :mod:`shepherd.tools.issue_flow`。"""

import sys

from . import issue_flow as _impl

sys.modules[__name__] = _impl

"""兼容别名（deprecated）：``shepherd.cron.story_carrier`` 即 :mod:`shepherd.cron.issue_carrier`。"""

import sys

from . import issue_carrier as _impl

sys.modules[__name__] = _impl

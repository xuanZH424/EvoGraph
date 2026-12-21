import sys
from typing import TYPE_CHECKING

from evograph.integrations.harbor import agents as _implementation

if TYPE_CHECKING:
    from evograph.integrations.harbor.agents import (
        LearningClaudeCode as LearningClaudeCode,
    )

sys.modules[__name__] = _implementation

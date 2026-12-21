import sys
from typing import TYPE_CHECKING

from evograph.integrations.harbor import solver_agent as _implementation

if TYPE_CHECKING:
    from evograph.integrations.harbor.solver_agent import (
        EvoGraphClaudeCode as EvoGraphClaudeCode,
    )

sys.modules[__name__] = _implementation

import sys
from typing import TYPE_CHECKING

from evograph.integrations.harbor import npm_agent as _implementation

if TYPE_CHECKING:
    from evograph.integrations.harbor.npm_agent import (
        PREREQUISITES as PREREQUISITES,
    )
    from evograph.integrations.harbor.npm_agent import (
        NpmClaudeCode as NpmClaudeCode,
    )

sys.modules[__name__] = _implementation

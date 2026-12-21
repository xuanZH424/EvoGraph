import sys
from typing import TYPE_CHECKING

from evograph.integrations.harbor import vanilla_agent as _implementation

if TYPE_CHECKING:
    from evograph.integrations.harbor.vanilla_agent import (
        IsolatedClaudeCode as IsolatedClaudeCode,
    )
    from evograph.integrations.harbor.vanilla_agent import (
        VanillaRuntime as VanillaRuntime,
    )

sys.modules[__name__] = _implementation

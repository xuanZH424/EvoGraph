import sys
from typing import TYPE_CHECKING

from evograph.integrations.harbor import isolation as _implementation

if TYPE_CHECKING:
    from evograph.integrations.harbor.isolation import (
        GuardedDockerEnvironment as GuardedDockerEnvironment,
    )
    from evograph.integrations.harbor.isolation import (
        IsolationError as IsolationError,
    )
    from evograph.integrations.harbor.isolation import (
        LeakagePolicy as LeakagePolicy,
    )
    from evograph.integrations.harbor.isolation import (
        PhaseIsolation as PhaseIsolation,
    )
    from evograph.integrations.harbor.isolation import (
        firewall_script as firewall_script,
    )
    from evograph.integrations.harbor.isolation import (
        validate_hardening as validate_hardening,
    )

sys.modules[__name__] = _implementation

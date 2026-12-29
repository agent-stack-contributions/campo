"""Surface merged but undeployed work and flag bundled release risk per target.

Read-only inventory. The pure ``build_report`` groups and labels facts the
caller already has; the ``main`` CLI gathers them from a local git checkout
(running refs given by the operator, merged commits and ancestry via git)
instead of expecting every deployment to build its own inventory service.

It never deploys, never opens a release, and never assumes a clean
comparison when provenance is unknown. Inventory alone must never trigger
deployment; ``deploy_triggered`` is always ``False``.

A pending set is *bundled* when one release for a target would quietly ship
work from more than one owner, or a shared dependency, configuration, or
migration change alongside other work.

Helpers live in ``undeployed_report``, the builder in ``undeployed_build``,
git collection in ``undeployed_git`` and the CLI in ``undeployed_cli``;
this module keeps the public names importable here.
"""

from control_plane.delivery.undeployed_build import build_report as build_report
from control_plane.delivery.undeployed_build import render_report as render_report
from control_plane.delivery.undeployed_cli import main as main
from control_plane.delivery.undeployed_report import EFFECTS as EFFECTS
from control_plane.delivery.undeployed_report import (
    INTENTIONAL_HOLD as INTENTIONAL_HOLD,
)
from control_plane.delivery.undeployed_report import PENDING as PENDING
from control_plane.delivery.undeployed_report import RISKY_EFFECTS as RISKY_EFFECTS
from control_plane.delivery.undeployed_report import UNKNOWN_OWNER as UNKNOWN_OWNER
from control_plane.delivery.undeployed_report import (
    UNKNOWN_PROVENANCE as UNKNOWN_PROVENANCE,
)
from control_plane.delivery.undeployed_report import UP_TO_DATE as UP_TO_DATE

if __name__ == "__main__":
    raise SystemExit(main())

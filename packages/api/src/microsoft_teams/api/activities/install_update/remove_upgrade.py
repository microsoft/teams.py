"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

from typing import Literal

from ...models import ActivityBase, CustomBaseModel


class InstalledRemoveUpgradeActivity(ActivityBase, CustomBaseModel):
    """Sent when an app upgrade removes the bot from an existing installation."""

    type: Literal["installationUpdate"] = "installationUpdate"

    action: Literal["remove-upgrade"] = "remove-upgrade"
    """Install update action"""

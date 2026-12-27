"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

from typing import Literal

from ...models import ActivityBase, CustomBaseModel


class InstalledAddUpgradeActivity(ActivityBase, CustomBaseModel):
    """Sent when an app upgrade adds the bot to an existing installation."""

    type: Literal["installationUpdate"] = "installationUpdate"

    action: Literal["add-upgrade"] = "add-upgrade"
    """Install update action"""

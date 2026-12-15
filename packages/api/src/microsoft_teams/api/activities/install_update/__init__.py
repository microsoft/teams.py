"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

from typing import Annotated, Union

from pydantic import Field

from .add import InstalledActivity
from .add_upgrade import InstalledAddUpgradeActivity
from .remove import UninstalledActivity
from .remove_upgrade import InstalledRemoveUpgradeActivity
from .upgrade import InstalledUpgradeActivity

InstallUpdateActivity = Annotated[
    Union[
        InstalledActivity,
        UninstalledActivity,
        InstalledUpgradeActivity,
        InstalledAddUpgradeActivity,
        InstalledRemoveUpgradeActivity,
    ],
    Field(discriminator="action"),
]

__all__ = [
    "InstalledActivity",
    "UninstalledActivity",
    "InstalledUpgradeActivity",
    "InstalledAddUpgradeActivity",
    "InstalledRemoveUpgradeActivity",
    "InstallUpdateActivity",
]

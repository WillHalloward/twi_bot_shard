"""/set_admin_role is offered to administrators unless a server decides otherwise."""

import discord


def test_default_permission_is_administrator() -> None:
    from cogs.settings import SettingsCog

    assert SettingsCog.set_admin_role.default_permissions == discord.Permissions(
        administrator=True
    )
    # Servers control access through Discord's own settings; a check in the code
    # would block roles they have allowed there.
    assert SettingsCog.set_admin_role.checks == []

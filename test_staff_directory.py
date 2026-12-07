"""Tests for the staff directory layout and paging."""
import unittest

import bot


class FakeMember:
    def __init__(self, uid: int, name: str, is_bot: bool = False) -> None:
        self.id = uid
        self.display_name = name
        self.bot = is_bot
        self.mention = f"<@{uid}>"


class FakeRole:
    def __init__(self, rid: int, name: str, members: list[FakeMember]) -> None:
        self.id = rid
        self.name = name
        self.members = members
        self.mention = f"<@&{rid}>"


class FakeGuild:
    name = "Test Server"
    icon = None

    def __init__(self, roles: dict[int, FakeRole], members: dict[int, FakeMember]) -> None:
        self._roles = roles
        self._members = members

    def get_role(self, rid: int):
        return self._roles.get(rid)

    def get_member(self, uid: int):
        return self._members.get(uid)


class StaffDirectoryLayoutTests(unittest.TestCase):
    def _guild(self, n_members: int = 2) -> tuple[FakeGuild, FakeRole]:
        members = [FakeMember(100 + i, f"Member {i:02d}") for i in range(n_members)]
        role = FakeRole(10, "Staff", members)
        guild = FakeGuild({10: role}, {m.id: m for m in members})
        return guild, role

    def _cfg(self, sections: list[dict] | None = None) -> dict:
        cfg = dict(bot.DEFAULT_GUILD_CONFIG)
        cfg["staffdir_sections"] = list(sections or [])
        return cfg

    def test_empty_directory_has_one_embed_with_help(self) -> None:
        guild, _ = self._guild()
        pages = bot.build_staff_directory(guild, self._cfg())
        self.assertEqual(len(pages), 1)
        self.assertIn("No sections yet", pages[0].description)

    def test_section_uses_heading_and_inline_members(self) -> None:
        guild, role = self._guild(2)
        cfg = self._cfg([{"role_id": role.id, "description": "The team",
                          "member_ids": []}])
        pages = bot.build_staff_directory(guild, cfg)
        desc = pages[0].description
        self.assertIn("## <@&10>", desc)
        self.assertIn("The team", desc)
        self.assertIn("@Member 00 • @Member 01", desc)
        self.assertNotIn("<@100>", desc)
        self.assertEqual(pages[0].fields, [])

    def test_member_overflow_is_summarised(self) -> None:
        guild, role = self._guild(25)
        sec = {"role_id": role.id, "description": "", "member_ids": []}
        value = bot._staffdir_section_block(guild, sec, limit=150)
        self.assertIn("… +", value)
        self.assertIn("more", value)
        self.assertNotIn("@Member 24", value)

    def test_long_directory_splits_into_readable_cards(self) -> None:
        guild, role = self._guild(3)
        sections = [{"role_id": role.id, "description": "x" * 400,
                     "member_ids": []} for _ in range(12)]
        pages = bot.build_staff_directory(guild, self._cfg(sections))
        self.assertGreater(len(pages), 1)
        self.assertTrue(all(len(p.description) <= 4096 for p in pages))
        self.assertTrue(any(" of " in (p.footer.text or "") for p in pages))

    def test_never_exceeds_embed_limit(self) -> None:
        guild, role = self._guild(3)
        sections = [{"role_id": role.id, "description": "x" * 500,
                     "member_ids": []} for _ in range(25)]
        pages = bot.build_staff_directory(guild, self._cfg(sections))
        self.assertLessEqual(len(pages), bot.STAFFDIR_MAX_EMBEDS)

    def test_auto_refresh_is_off_by_default(self) -> None:
        self.assertFalse(bot.DEFAULT_GUILD_CONFIG["staffdir_auto"])


if __name__ == "__main__":
    unittest.main()

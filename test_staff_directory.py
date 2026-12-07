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

    def test_section_lists_one_member_per_line(self) -> None:
        guild, role = self._guild(2)
        cfg = self._cfg(sections=[{"role_id": role.id, "description": "The team",
                                   "member_ids": []}])
        pages = bot.build_staff_directory(guild, cfg)
        value = pages[0].fields[0].value
        self.assertIn("<@&10>", value)
        self.assertIn("The team", value)
        self.assertIn("• <@100>\n• <@101>", value)

    def test_member_overflow_is_summarised(self) -> None:
        guild, role = self._guild(bot.STAFFDIR_MAX_MEMBERS + 5)
        cfg = self._cfg(sections=[{"role_id": role.id, "description": "",
                                   "member_ids": []}])
        value = bot.build_staff_directory(guild, cfg)[0].fields[0].value
        self.assertIn("… +5 more", value)
        self.assertEqual(value.count("• <@"), bot.STAFFDIR_MAX_MEMBERS)

    def test_many_sections_are_split_across_cards(self) -> None:
        guild, _ = self._guild(1)
        sections = [{"role_id": 10 + i, "description": f"Team {i}", "member_ids": []}
                    for i in range(12)]
        cfg = self._cfg(sections=sections)
        pages = bot.build_staff_directory(guild, cfg)
        self.assertGreater(len(pages), 1)
        self.assertTrue(all(len(p.fields) <= bot.STAFFDIR_MAX_PAGE_FIELDS for p in pages))
        self.assertTrue(any(" of " in (p.footer.text or "") for p in pages))

    def test_auto_refresh_is_off_by_default(self) -> None:
        self.assertFalse(bot.DEFAULT_GUILD_CONFIG["staffdir_auto"])


if __name__ == "__main__":
    unittest.main()

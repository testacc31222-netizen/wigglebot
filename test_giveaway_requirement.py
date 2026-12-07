"""Tests for giveaway invite requirements + invite credit tracking."""
import unittest

import bot


class FakeMember:
    def __init__(self, uid: int, is_bot: bool = False) -> None:
        self.id = uid
        self.bot = is_bot


class FakeGuild:
    def __init__(self, members: list[FakeMember]) -> None:
        self.id = 424242
        self._members = {m.id: m for m in members}

    def get_member(self, uid: int):
        return self._members.get(uid)


class InviteCreditTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = {gid: dict(m) for gid, m in bot.invite_credit.items()}
        self._save = bot._save_invite_credit
        bot.invite_credit.clear()
        bot._save_invite_credit = lambda: None

    def tearDown(self) -> None:
        bot.invite_credit.clear()
        bot.invite_credit.update(self._saved)
        bot._save_invite_credit = self._save

    def test_counts_only_current_human_invitees(self) -> None:
        guild = FakeGuild([FakeMember(1), FakeMember(2), FakeMember(3)])
        bot.credit_invite(guild.id, 2, 1, "abc")
        bot.credit_invite(guild.id, 3, 1, "abc")
        bot.credit_invite(guild.id, 4, 1, "abc")  # left the server
        bot.credit_invite(guild.id, 5, 1, "abc")  # bot account
        guild._members[5] = FakeMember(5, is_bot=True)
        self.assertEqual(bot.invite_count(guild, 1), 2)

    def test_other_inviters_are_separate(self) -> None:
        guild = FakeGuild([FakeMember(1), FakeMember(2), FakeMember(3), FakeMember(9)])
        bot.credit_invite(guild.id, 2, 1, "abc")
        bot.credit_invite(guild.id, 3, 9, "xyz")
        self.assertEqual(bot.invite_count(guild, 1), 1)
        self.assertEqual(bot.invite_count(guild, 9), 1)


class GiveawayEmbedTests(unittest.TestCase):
    def _giveaway(self, req: int) -> dict:
        return {
            "id": "abc123", "guild": "1", "channel": 1, "message": 1,
            "prize": "Nitro", "winners_n": 1, "ends_at": 0, "host": "1",
            "entrants": [], "status": "active", "winners": [], "req_invites": req,
        }

    def test_requirement_field_is_shown(self) -> None:
        em = bot.gw_embed(self._giveaway(2))
        field = next((f for f in em.fields if "Requirement" in f.name), None)
        self.assertIsNotNone(field)
        self.assertIn("2", field.value)

    def test_no_requirement_field_when_disabled(self) -> None:
        em = bot.gw_embed(self._giveaway(0))
        self.assertFalse(any("Requirement" in f.name for f in em.fields))


if __name__ == "__main__":
    unittest.main()

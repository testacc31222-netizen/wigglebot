import unittest
from types import SimpleNamespace as NS

import bot


class TicketTests(unittest.TestCase):
    def tearDown(self):
        bot.ticket_data.pop("999991", None)

    def test_store_initialises(self):
        store = bot._ticket_store(999991)
        self.assertEqual(store["seq"], 0)
        self.assertEqual(store["tickets"], {})

    def test_find_ticket_by_channel(self):
        store = bot._ticket_store(999991)
        store["tickets"]["0001"] = {"channel_id": 555, "status": "open"}
        found = bot._find_ticket(999991, 555)
        self.assertIsNotNone(found)
        self.assertEqual(found[0], "0001")
        self.assertIsNone(bot._find_ticket(999991, 556))

    def test_staff_check(self):
        cfg = {"ticket_staff_role_id": 42}
        owner = NS(id=next(iter(bot.OWNER_IDS)) if bot.OWNER_IDS else 1,
                   guild_permissions=NS(administrator=False, manage_guild=False),
                   roles=[])
        self.assertTrue(bot._ticket_is_staff(owner, cfg))
        admin = NS(id=2, guild_permissions=NS(administrator=True, manage_guild=False), roles=[])
        self.assertTrue(bot._ticket_is_staff(admin, cfg))
        staff = NS(id=3, guild_permissions=NS(administrator=False, manage_guild=False),
                   roles=[NS(id=42)])
        self.assertTrue(bot._ticket_is_staff(staff, cfg))
        member = NS(id=4, guild_permissions=NS(administrator=False, manage_guild=False),
                    roles=[NS(id=7)])
        self.assertFalse(bot._ticket_is_staff(member, cfg))

    def test_ticket_commands_registered(self):
        names = {c.name for c in bot.bot.commands}
        for name in ("ticket", "ticketsetup", "ticketpanel", "ticketclose",
                     "ticketlist", "ticketadd", "ticketjoin"):
            self.assertIn(name, names)

    def _member(self, uid, admin=False, roles=None):
        return NS(id=uid, bot=False,
                  guild_permissions=NS(administrator=admin, manage_guild=False),
                  roles=roles or [])

    def test_invitees_priority_ahead_of_staff_role_cap(self):
        bot.OWNER_IDS.add(200)
        try:
            opener = self._member(1)
            owner = self._member(100)
            bot_owner = self._member(200)
            admin = self._member(300, admin=True)
            staff_role = NS(id=42, members=[self._member(1000 + i) for i in range(60)])
            members = [opener, owner, bot_owner, admin] + staff_role.members
            guild = NS(
                id=999992, owner_id=100, members=members,
                get_member=lambda uid: next(
                    (m for m in members if m.id == uid), None),
                get_role=lambda rid: staff_role if rid == 42 else None)
            cfg = {"ticket_staff_role_id": 42}

            invitees = bot._ticket_invitees(guild, cfg, opener, staff_role)
            ids = [m.id for m in invitees]

            self.assertEqual(ids[:4], [1, 100, 200, 300])
            self.assertEqual(len(ids), 4 + 50)  # staff-role tail capped at 50
            self.assertIn(1049, ids)
            self.assertNotIn(1059, ids)
            self.assertTrue({100, 200, 300} <= bot._ticket_priority_ids(guild, opener))
        finally:
            bot.OWNER_IDS.discard(200)

    def test_invitees_skip_bots_and_dedupe(self):
        opener = self._member(1)
        owner = self._member(100)
        a_bot = NS(id=555, bot=True,
                   guild_permissions=NS(administrator=True, manage_guild=False),
                   roles=[])
        staff_role = NS(id=42, members=[owner, a_bot, opener])
        members = [opener, owner, a_bot]
        guild = NS(
            id=999993, owner_id=100, members=members,
            get_member=lambda uid: next(
                (m for m in members if m.id == uid), None),
            get_role=lambda rid: staff_role if rid == 42 else None)
        invitees = bot._ticket_invitees(guild, {"ticket_staff_role_id": 42},
                                        opener, staff_role)
        self.assertEqual([m.id for m in invitees], [1, 100])


if __name__ == "__main__":
    unittest.main()

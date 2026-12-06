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
                     "ticketlist", "ticketadd"):
            self.assertIn(name, names)


if __name__ == "__main__":
    unittest.main()

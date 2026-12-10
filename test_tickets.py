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
                     "ticketlist", "ticketadd", "ticketjoin", "ticketfix"):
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

            # Only opener + server owner are priority now. Bot owners (200) and
            # admins (300) are NOT auto-added — they got pinged on every ticket.
            self.assertEqual(ids[:2], [1, 100])
            self.assertNotIn(200, ids)
            self.assertNotIn(300, ids)
            self.assertEqual(len(ids), 2 + 50)  # staff-role tail capped at 50
            self.assertIn(1049, ids)
            self.assertNotIn(1059, ids)
            self.assertEqual(bot._ticket_priority_ids(guild, opener), {1, 100})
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

    def test_support_ping_only_pings_staff_support_role(self):
        support = NS(id=1580366184774111414, mention="<@&1580366184774111414>")
        guild = NS(get_role=lambda rid: support if rid == 1580366184774111414 else None)
        content, allowed = bot._ticket_support_ping(
            guild, {"ticket_staff_role_id": 1580366184774111414})
        self.assertEqual(content, "<@&1580366184774111414>")
        self.assertFalse(allowed.everyone)
        self.assertFalse(allowed.users)
        self.assertIn(1580366184774111414, allowed.roles)

    def test_support_ping_silent_without_support_role(self):
        guild = NS(get_role=lambda rid: None)
        content, allowed = bot._ticket_support_ping(guild, {"ticket_staff_role_id": 42})
        self.assertEqual(content, "")
        self.assertFalse(allowed.everyone)
        self.assertFalse(allowed.users)
        self.assertFalse(allowed.roles)

    # ---- anti-spam: one open ticket per member + cooldown ----

    def test_ticket_cooldown_default_is_60s(self):
        self.assertEqual(bot.DEFAULT_GUILD_CONFIG["ticket_cooldown_seconds"], 60)

    def test_open_block_one_open_ticket_at_a_time(self):
        import time as _time
        store = bot._ticket_store(999991)
        store["tickets"]["0001"] = {"channel_id": 555, "owner_id": 777,
                                    "status": "open", "created": _time.time(),
                                    "closed": None}
        kid = self._member(777)
        cfg = {"ticket_cooldown_seconds": 60, "ticket_staff_role_id": 42}
        block = bot._ticket_open_block(999991, kid, cfg)
        self.assertIn("already have an open ticket", block)
        self.assertIn("#0001", block)
        self.assertIn("<#555>", block)
        # Someone else opening their first ticket is not blocked by this.
        self.assertIsNone(bot._ticket_open_block(999991, self._member(778), cfg))

    def test_open_block_cooldown_after_close(self):
        import time as _time
        store = bot._ticket_store(999991)
        kid = self._member(777)
        cfg = {"ticket_cooldown_seconds": 60, "ticket_staff_role_id": 42}
        store["tickets"]["0002"] = {"channel_id": 556, "owner_id": 777,
                                    "status": "closed",
                                    "created": _time.time() - 600,
                                    "closed": _time.time() - 10}
        block = bot._ticket_open_block(999991, kid, cfg)
        self.assertIn("Slow down", block)
        # Long after the cooldown, opening is fine again.
        store["tickets"]["0002"]["closed"] = _time.time() - 3600
        self.assertIsNone(bot._ticket_open_block(999991, kid, cfg))

    def test_open_block_exempts_staff(self):
        import time as _time
        store = bot._ticket_store(999991)
        store["tickets"]["0003"] = {"channel_id": 557, "owner_id": 779,
                                    "status": "closed",
                                    "created": _time.time() - 5,
                                    "closed": _time.time() - 1}
        admin = self._member(779, admin=True)
        cfg = {"ticket_cooldown_seconds": 60, "ticket_staff_role_id": 42}
        self.assertIsNone(bot._ticket_open_block(999991, admin, cfg))

    # ---- ticketsetup target parsing (picker mentions or pasted IDs) ----

    TICKET_CH = 1579237355024416952
    STAFF_ROLE = 1580366184774111414
    LOG_CH = 1579241135019130880

    def _target_ctx(self, picker_chans=(), picker_roles=()):
        channels = {
            self.TICKET_CH: NS(id=self.TICKET_CH, mention=f"<#{self.TICKET_CH}>"),
            self.LOG_CH: NS(id=self.LOG_CH, mention=f"<#{self.LOG_CH}>"),
        }
        roles = {self.STAFF_ROLE: NS(id=self.STAFF_ROLE, mention=f"<@&{self.STAFF_ROLE}>")}
        guild = NS(get_channel=lambda cid: channels.get(cid),
                   get_role=lambda rid: roles.get(rid))
        ctx = NS(guild=guild,
                 message=NS(channel_mentions=list(picker_chans),
                            role_mentions=list(picker_roles)))
        return ctx, channels, roles

    def test_ticketsetup_targets_explicit_raw_ids(self):
        ctx, channels, roles = self._target_ctx()  # empty picker mentions, like pasted text
        args = f"<#{self.TICKET_CH}> <@&{self.STAFF_ROLE}> <#{self.LOG_CH}>"
        chans, found_roles, unresolved = bot._parse_ticketsetup_targets(ctx, args)
        self.assertEqual([c.id for c in chans], [self.TICKET_CH, self.LOG_CH])
        self.assertEqual([r.id for r in found_roles], [self.STAFF_ROLE])
        self.assertEqual(unresolved, [])

    def test_ticketsetup_targets_bare_ids_in_order(self):
        ctx, channels, roles = self._target_ctx()
        args = f"{self.TICKET_CH} {self.STAFF_ROLE} {self.LOG_CH}"
        chans, found_roles, unresolved = bot._parse_ticketsetup_targets(ctx, args)
        self.assertEqual([c.id for c in chans], [self.TICKET_CH, self.LOG_CH])
        self.assertEqual([r.id for r in found_roles], [self.STAFF_ROLE])
        self.assertEqual(unresolved, [])

    def test_ticketsetup_targets_picker_mentions_still_work(self):
        _, channels, roles = self._target_ctx()
        ctx, _, _ = self._target_ctx(
            picker_chans=[channels[self.TICKET_CH], channels[self.LOG_CH]],
            picker_roles=[roles[self.STAFF_ROLE]])
        chans, found_roles, unresolved = bot._parse_ticketsetup_targets(ctx, "")
        self.assertEqual([c.id for c in chans], [self.TICKET_CH, self.LOG_CH])
        self.assertEqual([r.id for r in found_roles], [self.STAFF_ROLE])
        self.assertEqual(unresolved, [])
        # Typed duplicates of picker mentions must not double up.
        chans, found_roles, _ = bot._parse_ticketsetup_targets(
            ctx, f"<#{self.TICKET_CH}> <@&{self.STAFF_ROLE}>")
        self.assertEqual([c.id for c in chans], [self.TICKET_CH, self.LOG_CH])
        self.assertEqual([r.id for r in found_roles], [self.STAFF_ROLE])

    def test_ticketsetup_targets_unknown_ids_unresolved(self):
        ctx, channels, roles = self._target_ctx()
        chans, found_roles, unresolved = bot._parse_ticketsetup_targets(
            ctx, f"<#999999999999999999> <@&{self.STAFF_ROLE}>")
        self.assertEqual(chans, [])
        self.assertEqual([r.id for r in found_roles], [self.STAFF_ROLE])
        self.assertEqual(unresolved, [999999999999999999])


class _FakePermChannel:
    def __init__(self, cid, synced=False, parent=None):
        self.id = cid
        self.permissions_synced = synced
        self.parent = parent
        self.calls = []

    async def set_permissions(self, role, **kwargs):
        self.calls.append((getattr(role, "id", None), kwargs))


class _FakeThread:
    def __init__(self, parent):
        self.parent = parent
        self.parent_id = parent.id
        self.edits = []

    async def edit(self, **kwargs):
        self.edits.append(kwargs)


class TicketAccessTests(unittest.IsolatedAsyncioTestCase):
    OPENER_ROLE = 1551097539804008585
    SUPPORT_ROLE = 1580366184774111414

    def _setup(self, synced=False):
        everyone = NS(id=111)
        support = NS(id=self.SUPPORT_ROLE)
        opener = NS(id=self.OPENER_ROLE)
        roles = {self.SUPPORT_ROLE: support, self.OPENER_ROLE: opener}
        category = _FakePermChannel(222)
        parent = _FakePermChannel(333, synced=synced,
                                  parent=category if synced else None)
        guild = NS(id=999994, default_role=everyone,
                   get_role=lambda rid: roles.get(int(rid)),
                   get_channel=lambda cid: parent if int(cid) == 333 else category)
        thread = _FakeThread(parent)
        cfg = {"ticket_staff_role_id": self.SUPPORT_ROLE,
               "ticket_opener_role_id": self.OPENER_ROLE}
        return guild, thread, parent, category, cfg

    async def test_access_grants_thread_send_not_channel_send(self):
        guild, thread, parent, category, cfg = self._setup()
        result = await bot._ensure_ticket_thread_access(
            guild, thread, cfg, parent_channel=parent)
        granted = {cid for cid, _ in parent.calls}
        self.assertEqual(granted, {111, self.SUPPORT_ROLE, self.OPENER_ROLE})
        for _, kwargs in parent.calls:
            self.assertTrue(kwargs.get("send_messages_in_threads"))
            self.assertTrue(kwargs.get("view_channel"))
            self.assertTrue(kwargs.get("read_message_history"))
            self.assertNotIn("send_messages", kwargs)  # panel channel stays read-only
        self.assertEqual(result["errors"], [])
        self.assertEqual(thread.edits, [{"locked": False, "archived": False}])

    async def test_access_also_grants_synced_category(self):
        guild, thread, parent, category, cfg = self._setup(synced=True)
        await bot._ensure_ticket_thread_access(guild, thread, cfg,
                                               parent_channel=parent)
        self.assertTrue(parent.calls)
        self.assertTrue(category.calls)
        for _, kwargs in category.calls:
            self.assertTrue(kwargs.get("send_messages_in_threads"))

    async def test_access_grants_category_even_when_not_synced(self):
        guild, thread, parent, category, cfg = self._setup(synced=False)
        parent.parent = category  # a category exists, channel not synced to it
        result = await bot._ensure_ticket_thread_access(
            guild, thread, cfg, parent_channel=parent)
        self.assertTrue(parent.calls)
        self.assertTrue(category.calls)
        for _, kwargs in category.calls:
            self.assertTrue(kwargs.get("send_messages_in_threads"))
        self.assertEqual(result["errors"], [])

    async def test_access_collects_errors_when_grant_fails(self):
        guild, thread, parent, category, cfg = self._setup()

        async def boom(role, **kwargs):
            raise Exception("Missing Access")
        parent.set_permissions = boom
        result = await bot._ensure_ticket_thread_access(
            guild, thread, cfg, parent_channel=parent)
        self.assertTrue(result["errors"])
        self.assertEqual(result["roles"], [])
        self.assertEqual(thread.edits, [{"locked": False, "archived": False}])

    async def test_access_flags_grant_that_did_not_stick(self):
        guild, thread, parent, category, cfg = self._setup()
        parent.overwrites_for = lambda role: NS(send_messages_in_threads=None)
        result = await bot._ensure_ticket_thread_access(
            guild, thread, cfg, parent_channel=parent)
        self.assertTrue(any("did not stick" in e for e in result["errors"]))
        self.assertEqual(result["roles"], [])


if __name__ == "__main__":
    unittest.main()

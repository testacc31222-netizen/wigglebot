"""End-to-end creator flow with fake Discord objects (no gateway, no network)."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import creator
import ui


class Perms:
    administrator = False
    manage_guild = False
    manage_messages = True


class FakeMember:
    def __init__(self, uid, name="Creator", staff=False):
        self.id = uid
        self.name = name
        self.display_name = name
        self.nick = None
        self.global_name = name
        self.mention = f"<@{uid}>"
        self.bot = False
        self.roles = []
        self.guild_permissions = Perms() if staff else SimpleNamespace(
            administrator=False, manage_guild=False, manage_messages=False)
        self.dms = []

    async def send(self, text):
        self.dms.append(text)


class FakeMessage:
    _seq = 100

    def __init__(self, channel, author, content=""):
        FakeMessage._seq += 1
        self.id = FakeMessage._seq
        self.channel = channel
        self.guild = channel.guild
        self.author = author
        self.content = content
        self.reactions = []
        self.replies = []
        self.edits = 0
        self.view = None
        self.embed = None
        self.deleted = False
        channel.messages[self.id] = self

    async def add_reaction(self, emoji):
        self.reactions.append(emoji)

    async def remove_reaction(self, emoji, user):
        if emoji in self.reactions:
            self.reactions.remove(emoji)

    async def reply(self, text=None, mention_author=False, allowed_mentions=None):
        self.replies.append(text)
        return FakeMessage(self.channel, self.guild.me, text or "")

    async def delete(self):
        self.deleted = True

    async def edit(self, view=None, embed=None):
        self.edits += 1
        self.view = view
        if embed is not None:
            self.embed = embed


class FakeChannel:
    def __init__(self, guild, name):
        self.guild = guild
        self.name = name
        self.id = abs(hash(name)) % 10_000_000
        self.sent = []
        self.messages = {}

    async def send(self, content=None, embed=None, view=None, allowed_mentions=None):
        msg = FakeMessage(self, self.guild.me, content or "")
        msg.embed = embed
        msg.view = view
        self.sent.append(msg)
        self.messages[msg.id] = msg
        return msg

    async def fetch_message(self, mid):
        return self.messages[int(mid)]


class FakeThread(FakeChannel):
    def __init__(self, guild, parent, name="forum-post"):
        super().__init__(guild, name)
        self.parent_id = parent.id


class FakeGuild:
    def __init__(self):
        self.id = 42
        self.name = "Test Guild"
        self.me = FakeMember(999, "Wigglesworth")
        self.roles = []
        self.members = {}
        self.channels = {}
        self.threads = {}
        for name in ("submissions", "review", "approved"):
            self.channels[name] = FakeChannel(self, name)

    def get_channel(self, cid):
        return next((c for c in self.channels.values() if c.id == int(cid)), None)

    def get_thread(self, tid):
        return self.threads.get(int(tid))

    def get_role(self, rid):
        return next((r for r in self.roles if r.id == rid), None)

    def get_member(self, uid):
        return self.members.get(int(uid))


class FlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        creator.DATA_FILE = Path(self.tmp.name) / "creator.json"
        creator.DATA = {}
        self.bm = SimpleNamespace(DATA_DIR=Path(self.tmp.name), ui=ui, OWNER_IDS=set(), PREFIX=".")
        creator.bm = self.bm
        self.guild = FakeGuild()
        self.member = FakeMember(7, "VidMaker")
        self.staff = FakeMember(8, "Mod", staff=True)
        self.member.guild = self.guild
        self.staff.guild = self.guild
        self.guild.members = {7: self.member, 8: self.staff}
        g = creator.gdata(self.guild.id)
        g["settings"].update({
            "submissions_channel": self.guild.channels["submissions"].id,
            "review_channel": self.guild.channels["review"].id,
            "approved_channel": self.guild.channels["approved"].id,
            "min_seconds": 60,
        })
        creator.save()

        mapping = {"submissions_channel": "submissions", "review_channel": "review",
                   "approved_channel": "approved"}

        async def fake_channel(guild, key):
            return guild.channels.get(mapping.get(key, key))
        self._orig_channel = creator._channel
        creator._channel = fake_channel

    def tearDown(self):
        creator._channel = self._orig_channel
        self.tmp.cleanup()

    def checks(self, verdict="approve"):
        return {
            "platform": "youtube", "url": "https://www.youtube.com/watch?v=abc123",
            "original_url": "https://youtu.be/abc123", "title": "Wigglesworth gameplay",
            "author": "VidMaker", "thumbnail": "", "duration_s": 400, "views": 1500,
            "public": True, "channel_match": True, "verified": True,
            "reasons": [] if verdict == "approve" else ["Staff look needed."],
            "warnings": [], "verdict": verdict,
        }

    async def test_auto_approved_video_awards_credits_and_posts(self):
        async def fake_inspect(url, creator_doc, settings, session=None):
            return self.checks("approve")
        orig = creator.inspect_video
        creator.inspect_video = fake_inspect
        try:
            msg = FakeMessage(self.guild.channels["submissions"], self.member, "https://youtu.be/abc123")
            res = await creator.process_submission(self.guild, self.member, msg.content, msg)
        finally:
            creator.inspect_video = orig
        self.assertTrue(res["auto"])
        g = creator.gdata(self.guild.id)
        sub = g["submissions"][res["id"]]
        self.assertEqual(sub["status"], "approved")
        self.assertEqual(sub["credits"], 85)  # 50 base + 10 long + 25 weekly mission
        self.assertEqual(creator.credits(g, self.member.id), 85)
        self.assertEqual(len(self.guild.channels["approved"].sent), 1)
        showcase = self.guild.channels["approved"].sent[0]
        self.assertIsNone(showcase.embed)
        self.assertIn("https://www.youtube.com/watch?v=abc123", showcase.content)
        self.assertIn("+85 credits", showcase.content)
        self.assertIn("✅", msg.reactions)
        # saved to disk
        saved = json.loads(creator.DATA_FILE.read_text(encoding="utf-8"))
        self.assertEqual(saved["guilds"]["42"]["submissions"][res["id"]]["status"], "approved")

    async def test_approve_rolls_back_when_save_fails(self):
        g = creator.gdata(self.guild.id)
        sub = {"id": "VC-TEST01", "user_id": str(self.member.id),
               "status": "needs_review", "title": "TikTok vid", "platform": "tiktok",
               "url": "https://www.tiktok.com/@x/video/1",
               "checks": {"duration_s": None}, "reasons": []}
        g["submissions"][sub["id"]] = sub
        orig_save = creator.save
        creator.save = lambda: False
        try:
            res = await creator.approve_submission(self.guild, sub, self.staff,
                                                   source="button")
        finally:
            creator.save = orig_save
        self.assertFalse(res["ok"])
        self.assertEqual(creator.credits(g, self.member.id), 0)
        self.assertNotIn("credits", sub)
        self.assertEqual(sub["status"], "needs_review")
        self.assertIn("could not be saved", " ".join(sub["reasons"]))
        self.assertEqual(len(self.guild.channels["approved"].sent), 0)

    async def test_auto_approve_save_failure_reviews_without_checkmark(self):
        async def fake_inspect(url, creator_doc, settings, session=None):
            return self.checks("approve")
        orig_inspect = creator.inspect_video
        orig_save = creator.save
        creator.inspect_video = fake_inspect
        creator.save = lambda: False
        try:
            msg = FakeMessage(self.guild.channels["submissions"], self.member,
                              "https://youtu.be/abc123")
            res = await creator.process_submission(self.guild, self.member,
                                                   msg.content, msg)
        finally:
            creator.inspect_video = orig_inspect
            creator.save = orig_save
        self.assertFalse(res["auto"])
        self.assertNotIn("✅", msg.reactions)
        self.assertIn("🕵️", msg.reactions)
        g = creator.gdata(self.guild.id)
        sub = g["submissions"][res["id"]]
        self.assertEqual(sub["status"], "needs_review")
        self.assertEqual(creator.credits(g, self.member.id), 0)
        self.assertEqual(len(self.guild.channels["review"].sent), 1)
        self.assertEqual(len(self.guild.channels["approved"].sent), 0)

    async def test_forum_post_is_processed_as_a_submission(self):
        forum = self.guild.channels["submissions"]
        thread = FakeThread(self.guild, forum)
        self.guild.threads[thread.id] = thread

        async def fake_inspect(url, creator_doc, settings, session=None):
            return self.checks("approve")
        orig = creator.inspect_video
        creator.inspect_video = fake_inspect
        try:
            msg = FakeMessage(thread, self.member, "https://youtu.be/abc123")
            consumed = await creator.handle_message(msg)
        finally:
            creator.inspect_video = orig

        self.assertTrue(consumed)
        g = creator.gdata(self.guild.id)
        self.assertEqual(len(g["submissions"]), 1)
        sub = next(iter(g["submissions"].values()))
        self.assertEqual(sub["submission_channel_id"], thread.id)
        self.assertEqual(sub["status"], "approved")
        self.assertIn("✅", msg.reactions)

    async def test_unclear_video_goes_to_review_channel(self):
        async def fake_inspect(url, creator_doc, settings, session=None):
            return self.checks("review")
        orig = creator.inspect_video
        creator.inspect_video = fake_inspect
        try:
            msg = FakeMessage(self.guild.channels["submissions"], self.member, "https://youtu.be/abc123")
            res = await creator.process_submission(self.guild, self.member, msg.content, msg)
        finally:
            creator.inspect_video = orig
        self.assertFalse(res["auto"])
        g = creator.gdata(self.guild.id)
        sub = g["submissions"][res["id"]]
        self.assertEqual(sub["status"], "needs_review")
        self.assertEqual(creator.credits(g, self.member.id), 0)
        review = self.guild.channels["review"].sent
        self.assertEqual(len(review), 1)
        self.assertIsNotNone(review[0].view)
        field_text = "\n".join(f.value for f in review[0].embed.fields)
        self.assertIn("Staff look needed", field_text)
        self.assertEqual(g["by_review_message"][str(review[0].id)], res["id"])

        # Staff approves from the review card.
        ok = await creator.approve_submission(self.guild, sub, self.staff, source="button")
        self.assertTrue(ok["ok"])
        self.assertEqual(sub["status"], "approved")
        self.assertEqual(creator.credits(g, self.member.id), 85)
        self.assertEqual(len(self.guild.channels["approved"].sent), 1)

    async def test_redeem_deducts_credits_and_queues_fulfillment(self):
        g = creator.gdata(self.guild.id)
        creator.add_credits(g, self.member.id, 500, "test grant")
        creator.save()
        res = await creator.redeem(self.guild, self.member, "cash")
        self.assertTrue(res["ok"])
        g = creator.gdata(self.guild.id)
        self.assertEqual(creator.credits(g, self.member.id), 250)
        queued = self.guild.channels["review"].sent
        self.assertEqual(len(queued), 1)
        red_id = res["id"]
        self.assertEqual(g["redemptions"][red_id]["status"], "requested")
        self.assertEqual(g["by_redeem_message"][str(queued[0].id)], red_id)
        self.assertEqual(g["redemptions"][red_id]["remaining_after"], 250)
        self.assertTrue(g["redemptions"][red_id]["owner_notified"])

    async def test_purchase_pings_the_owner_with_details(self):
        self.bm.OWNER_IDS = {self.staff.id}
        g = creator.gdata(self.guild.id)
        creator.add_credits(g, self.member.id, 500, "test grant")
        creator.save()
        res = await creator.redeem(self.guild, self.member, "1")
        self.assertTrue(res["ok"])
        card = self.guild.channels["review"].sent[-1]
        self.assertIn(f"<@{self.staff.id}>", card.content)
        self.assertIn(self.member.mention, card.content)
        self.assertIn("New purchase", card.embed.title)
        self.assertIn("250 credits", card.embed.description)
        self.assertIn("Balance left", card.embed.description)
        self.assertEqual(res["balance"], 250)

    async def test_orders_can_be_delivered_or_refunded_without_buttons(self):
        g = creator.gdata(self.guild.id)
        creator.add_credits(g, self.member.id, 500, "test grant")
        creator.save()
        first = await creator.redeem(self.guild, self.member, "cash")
        red = creator.find_redemption(g, first["id"])
        done = await creator.fulfill_redemption(self.guild, g, red, self.staff)
        self.assertTrue(done["ok"])
        self.assertEqual(red["status"], "fulfilled")
        again = await creator.fulfill_redemption(self.guild, g, red, self.staff)
        self.assertFalse(again["ok"])

        second = await creator.redeem(self.guild, self.member, "cash")
        red2 = creator.find_redemption(g, second["id"])
        back = await creator.refund_redemption(self.guild, g, red2, self.staff)
        self.assertTrue(back["ok"])
        self.assertEqual(red2["status"], "refunded")
        self.assertEqual(creator.credits(g, self.member.id), 250)

    async def test_monthly_allowance_queues_once_and_pings_owner(self):
        self.bm.OWNER_IDS = {self.staff.id}
        g = creator.gdata(self.guild.id)
        creator.add_credits(g, self.member.id, 10, "test")
        creator.save()
        first = creator.queue_allowances(self.guild, g, "2026-11")
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["user_id"], str(self.member.id))
        self.assertEqual(first[0]["gold"], 500)
        await creator.notify_allowances(self.guild, g, first)
        card = self.guild.channels["review"].sent[-1]
        self.assertIn(f"<@{self.staff.id}>", card.content)
        self.assertIn("500 Gold", card.embed.description)
        self.assertEqual(creator.queue_allowances(self.guild, g, "2026-11"), [])
        self.assertTrue(creator.mark_allowance_paid(g, self.member.id, by=self.staff.id,
                                                    month="2026-11"))
        self.assertEqual(g["allowances"][str(self.member.id)]["status"], "paid")

    async def test_progress_and_shop_embeds_render(self):
        g = creator.gdata(self.guild.id)
        creator.add_credits(g, self.member.id, 300, "test")
        creator.save()
        prog = creator.progress_embed(self.guild, g, self.member)
        text = "\n".join((prog.description or "",
                          *(f"{f.name}\n{f.value}" for f in prog.fields)))
        self.assertIn("Creator", text)
        self.assertIn("300", text)
        self.assertIn("This week's missions", text)
        shop = creator.shop_embed()
        self.assertIn("Creator shop", shop.title)
        self.assertIn("In-game cash bundle", shop.description)
        self.assertIn("Double XP weekend", shop.description)
        self.assertIn("Mystery Cosmetic Drop", shop.description)
        self.assertIn("Mystery Cosmetic Drop",
                      "\n".join(f.name for f in shop.fields))
        board = creator.leaderboard_embed(self.guild, g)
        self.assertIn("leaderboard", board.title)

    async def test_wheel_redeem_rolls_a_named_cosmetic_and_flags_it_for_staff(self):
        g = creator.gdata(self.guild.id)
        creator.add_credits(g, self.member.id, 500, "test grant")
        creator.save()
        res = await creator.redeem(self.guild, self.member, "wheel")
        self.assertTrue(res["ok"])
        self.assertIn(res["cosmetic"], creator.COSMETIC_POOL)
        self.assertEqual(res["item"]["name"], "Mystery Cosmetic Drop")
        g = creator.gdata(self.guild.id)
        self.assertEqual(creator.credits(g, self.member.id), 100)
        red = g["redemptions"][res["id"]]
        self.assertEqual(red["cosmetic"], res["cosmetic"])
        self.assertEqual(red["wheel_prize"], res["cosmetic"])
        self.assertGreater(red["cosmetic_due_at"], red["created_at"])
        self.assertEqual(red["cosmetic_due_at"] - int(red["created_at"]),
                         creator.COSMETIC_DELIVERY_SECONDS)
        card = self.guild.channels["review"].sent[-1]
        self.assertIn("Cosmetic won", card.embed.description)
        self.assertIn(res["cosmetic"], card.embed.description)
        self.assertIn("<t:", card.embed.description)
        self.assertIn("Reroll window", card.embed.description)
        # The public announcement names the cosmetic AND the reroll window.
        text = creator.public_purchase_text(self.member, red, res["balance"])
        self.assertIn(res["cosmetic"], text)
        self.assertIn("Reroll Token (150 credits)", text)
        self.assertIn("12 hours", text)
        self.assertIn("to reroll", text)
        self.assertIn("<t:", text)

    async def test_extra_gold_redeem(self):
        g = creator.gdata(self.guild.id)
        creator.add_credits(g, self.member.id, 1000, "test grant")
        creator.save()
        res = await creator.redeem(self.guild, self.member, "gold")
        self.assertTrue(res["ok"], res)
        red = res["redemption"]
        self.assertEqual(red["gold_amount"], 100)
        self.assertEqual(red["delivery_due_at"] - int(red["created_at"]),
                         creator.DELIVERY_SECONDS)
        text = creator.public_purchase_text(self.member, red, res["balance"])
        self.assertIn("Extra Gold", text)
        self.assertIn("100 Gold", text)
        self.assertIn("12 hours", text)
        self.assertIn("<t:", text)
        card = self.guild.channels["review"].sent[-1]
        self.assertIn("100 Gold", card.embed.description)

    async def test_gift_drop_redeem_and_fulfill_dms_recipient(self):
        other = FakeMember(9, "Friend")
        other.guild = self.guild
        self.guild.members[9] = other
        g = creator.gdata(self.guild.id)
        creator.add_credits(g, self.member.id, 1000, "test grant")
        creator.save()
        res = await creator.redeem(self.guild, self.member, "gift", recipient=other)
        self.assertTrue(res["ok"], res)
        red = res["redemption"]
        self.assertEqual(red["user_id"], str(self.member.id))
        self.assertEqual(red["recipient_id"], "9")
        self.assertIn(red["cosmetic"], creator.COSMETIC_POOL)
        text = creator.public_purchase_text(self.member, red, res["balance"])
        self.assertIn("gifted a Mystery Cosmetic Drop", text)
        self.assertIn(red["cosmetic"], text)
        self.assertIn("12 hours", text)
        self.assertIn("<t:", text)
        self.assertIn("Reroll Token (150 credits)", text)
        self.assertIn("to reroll", text)
        done = await creator.fulfill_redemption(self.guild, g, red, self.staff)
        self.assertTrue(done["ok"])
        self.assertTrue(other.dms)
        self.assertIn(red["cosmetic"], other.dms[-1])
        self.assertIn("delivered", other.dms[-1])
        # Self-gifting is rejected.
        selfish = await creator.redeem(self.guild, self.member, "gift",
                                       recipient=self.member)
        self.assertFalse(selfish["ok"])
        self.assertIn("yourself", selfish["error"])

    async def test_reroll_swaps_cosmetic_resets_deadline_and_restores_on_refund(self):
        g = creator.gdata(self.guild.id)
        creator.add_credits(g, self.member.id, 3000, "test grant")
        creator.save()
        labels = iter([creator.COSMETIC_POOL[0], creator.COSMETIC_POOL[1]])
        orig_roll = creator.roll_wheel
        creator.roll_wheel = lambda rng=None: {"tier": "", "label": next(labels)}
        try:
            first = await creator.redeem(self.guild, self.member, "wheel")
            self.assertTrue(first["ok"], first)
            first_red = first["redemption"]
            self.assertEqual(first_red["cosmetic"], creator.COSMETIC_POOL[0])
            # No pending-drop reroll for someone else.
            other = FakeMember(9, "Friend")
            other.guild = self.guild
            self.guild.members[9] = other
            creator.add_credits(g, other.id, 500, "test grant")
            none_res = await creator.redeem(self.guild, other, "reroll")
            self.assertFalse(none_res["ok"])
            self.assertIn("no pending", none_res["error"].lower())
            res = await creator.redeem(self.guild, self.member, "reroll")
        finally:
            creator.roll_wheel = orig_roll
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["old_cosmetic"], creator.COSMETIC_POOL[0])
        self.assertEqual(res["cosmetic"], creator.COSMETIC_POOL[1])
        self.assertEqual(first_red["cosmetic"], creator.COSMETIC_POOL[1])
        self.assertTrue(first_red["rerolled"])
        self.assertEqual(first_red["cosmetic_history"][0]["cosmetic"],
                         creator.COSMETIC_POOL[0])
        self.assertEqual(first_red["delivery_due_at"] - int(res["redemption"]["created_at"]),
                         creator.DELIVERY_SECONDS)
        text = creator.public_purchase_text(self.member, res["redemption"], res["balance"])
        self.assertIn("Reroll Token", text)
        self.assertIn("→", text)
        self.assertIn("12 hours", text)
        self.assertIn("<t:", text)
        self.assertIn("one reroll used", text)
        # A second reroll on the same drop is refused.
        again = await creator.redeem(self.guild, self.member, "reroll")
        self.assertFalse(again["ok"])
        self.assertIn("already rerolled", again["error"])
        # Refunding the reroll restores the original cosmetic + deadline.
        back = await creator.refund_redemption(self.guild, g, res["redemption"], self.staff)
        self.assertTrue(back["ok"])
        self.assertEqual(first_red["cosmetic"], creator.COSMETIC_POOL[0])
        self.assertFalse(first_red["rerolled"])
        self.assertEqual(first_red["delivery_due_at"], first_red["prev_due_at"])

    async def test_double_credit_voucher_doubles_next_approval_once(self):
        g = creator.gdata(self.guild.id)
        creator.add_credits(g, self.member.id, 2000, "test grant")
        creator.save()
        res = await creator.redeem(self.guild, self.member, "doublecredit")
        self.assertTrue(res["ok"], res)
        red = res["redemption"]
        text = creator.public_purchase_text(self.member, red, res["balance"])
        self.assertIn("2× Credits Voucher", text)
        self.assertIn("12 hours", text)
        self.assertIn("<t:", text)
        done = await creator.fulfill_redemption(self.guild, g, red, self.staff)
        self.assertTrue(done["ok"])
        self.assertIsNotNone(creator.active_double_credit(g, self.member.id))
        self.assertIn("active", self.member.dms[-1])
        # Can't buy/activate a second while one is active.
        blocked = await creator.redeem(self.guild, self.member, "doublecredit")
        self.assertFalse(blocked["ok"])
        self.assertIn("active", blocked["error"])

        def make_sub(sid):
            sub = {"id": sid, "user_id": str(self.member.id), "status": "needs_review",
                   "title": "vid", "platform": "youtube",
                   "url": f"https://www.youtube.com/watch?v={sid}",
                   "checks": {"duration_s": None}, "reasons": []}
            g["submissions"][sid] = sub
            return sub

        before = creator.credits(g, self.member.id)
        sub1 = make_sub("VC-VOUCH1")
        ok1 = await creator.approve_submission(self.guild, sub1, self.staff, source="button")
        self.assertTrue(ok1["ok"], ok1)
        # 50 base + 25 first-video weekly mission = 75, doubled by the voucher.
        self.assertEqual(sub1["credits"], 150)
        self.assertEqual(sub1["double_credit_bonus"], 75)
        self.assertEqual(creator.credits(g, self.member.id), before + 150)
        self.assertIsNone(creator.active_double_credit(g, self.member.id))

        sub2 = make_sub("VC-VOUCH2")
        ok2 = await creator.approve_submission(self.guild, sub2, self.staff, source="button")
        self.assertTrue(ok2["ok"], ok2)
        self.assertEqual(sub2["credits"], 50)  # voucher consumed; no new mission bonus
        self.assertNotIn("double_credit_bonus", sub2)

    def _make_sub_for_window(self, g, sid, duration_s=400):
        sub = {"id": sid, "user_id": str(self.member.id), "status": "needs_review",
               "title": "vid", "platform": "youtube",
               "url": f"https://www.youtube.com/watch?v={sid}",
               "checks": {"duration_s": duration_s}, "reasons": []}
        g["submissions"][sid] = sub
        return sub

    async def test_double_window_doubles_every_approval_while_running(self):
        g = creator.gdata(self.guild.id)
        creator.set_double_window(g, 3600, by=self.staff)
        creator.save()
        self.assertIsNotNone(creator.double_window(g))
        sub1 = self._make_sub_for_window(g, "VC-WIN001")
        ok1 = await creator.approve_submission(self.guild, sub1, self.staff, source="button")
        self.assertTrue(ok1["ok"], ok1)
        # 50 base + 10 long + 25 weekly mission = 85, doubled by the window.
        self.assertEqual(sub1["credits"], 170)
        self.assertEqual(sub1["double_window_bonus"], 85)
        self.assertIn("Server double-credit event (x2)", sub1["credit_notes"])
        self.assertEqual(creator.credits(g, self.member.id), 170)
        # Progress shows the live event.
        prog = creator.progress_embed(self.guild, g, self.member)
        self.assertIn("Double credits event",
                      "\n".join(f.name for f in prog.fields))
        # Turn it off: next approval pays normal (50 base, mission already taken).
        creator.clear_double_window(g)
        sub2 = self._make_sub_for_window(g, "VC-WIN002", duration_s=None)
        ok2 = await creator.approve_submission(self.guild, sub2, self.staff, source="button")
        self.assertTrue(ok2["ok"], ok2)
        self.assertEqual(sub2["credits"], 50)
        self.assertNotIn("double_window_bonus", sub2)

    async def test_double_window_expired_does_not_double(self):
        g = creator.gdata(self.guild.id)
        creator.set_double_window(g, 3600, by=self.staff)
        g["double_window"]["ends_at"] = creator.now_ts() - 1
        sub = self._make_sub_for_window(g, "VC-WIN003")
        ok = await creator.approve_submission(self.guild, sub, self.staff, source="button")
        self.assertTrue(ok["ok"], ok)
        self.assertEqual(sub["credits"], 85)
        self.assertNotIn("double_window_bonus", sub)
        self.assertIsNone(creator.double_window(g))  # expired window cleared

    async def test_double_window_stacks_with_voucher(self):
        g = creator.gdata(self.guild.id)
        g["double_credit"][str(self.member.id)] = {
            "order_id": "RD-VOUCH", "activated_at": creator.now_ts(), "used_at": None}
        creator.set_double_window(g, 3600, by=self.staff)
        sub = self._make_sub_for_window(g, "VC-WIN004", duration_s=None)
        ok = await creator.approve_submission(self.guild, sub, self.staff, source="button")
        self.assertTrue(ok["ok"], ok)
        # 50 base + 25 mission = 75 -> window x2 = 150 -> voucher x2 = 300.
        self.assertEqual(sub["double_window_bonus"], 75)
        self.assertEqual(sub["double_credit_bonus"], 150)
        self.assertEqual(sub["credits"], 300)

    async def test_double_command_starts_stops_and_reports(self):
        g = creator.gdata(self.guild.id)

        def make_ctx(author):
            replies = []
            ctx = SimpleNamespace(
                guild=self.guild, author=author,
                channel=self.guild.channels["submissions"],
                message=SimpleNamespace(mentions=[]))

            async def reply(text=None, embed=None, view=None, mention_author=False):
                replies.append(text)
            ctx.reply = reply
            return ctx, replies

        ctx, replies = make_ctx(self.staff)
        await creator.cmd_creator(ctx, args="double 12h")
        self.assertIn("Double credits ON", replies[-1])
        self.assertIsNotNone(creator.double_window(g))
        # Announced in the approved/showcase channel too.
        self.assertTrue(any("Double credits ON" in (m.content or "")
                            for m in self.guild.channels["approved"].sent))
        await creator.cmd_creator(ctx, args="double")
        self.assertIn("Double credits are ON", replies[-1])
        await creator.cmd_creator(ctx, args="double off")
        self.assertIn("turned **off**", replies[-1])
        self.assertIsNone(creator.double_window(g))
        await creator.cmd_creator(ctx, args="double soon")
        self.assertIn("couldn't read", replies[-1])
        # Creators can't start one themselves.
        ctx2, replies2 = make_ctx(self.member)
        await creator.cmd_creator(ctx2, args="double 1w")
        self.assertIn("Only staff", replies2[-1])
        self.assertIsNone(creator.double_window(g))

    async def test_pending_order_blocks_buying_the_same_reward_again(self):
        """One pending order per reward: no stacking a pile of undelivered buys."""
        g = creator.gdata(self.guild.id)
        creator.add_credits(g, self.member.id, 3000, "test grant")
        creator.save()
        first = await creator.redeem(self.guild, self.member, "wheel")
        self.assertTrue(first["ok"], first)
        again = await creator.redeem(self.guild, self.member, "wheel")
        self.assertFalse(again["ok"])
        self.assertIn("already have that reward pending", again["error"])
        # A different reward can still be bought while the drop is pending.
        cash = await creator.redeem(self.guild, self.member, "cash")
        self.assertTrue(cash["ok"], cash)
        cash2 = await creator.redeem(self.guild, self.member, "cash")
        self.assertFalse(cash2["ok"])
        self.assertIn("already have that reward pending", cash2["error"])
        # Once staff deliver the drop, buying it again works.
        done = await creator.fulfill_redemption(
            self.guild, g, first["redemption"], self.staff)
        self.assertTrue(done["ok"])
        second = await creator.redeem(self.guild, self.member, "wheel")
        self.assertTrue(second["ok"], second)
        # The voucher keeps its specific one-at-a-time messages.
        v1 = await creator.redeem(self.guild, self.member, "doublecredit")
        self.assertTrue(v1["ok"], v1)
        v2 = await creator.redeem(self.guild, self.member, "doublecredit")
        self.assertFalse(v2["ok"])
        self.assertIn("waiting to be activated", v2["error"])
        self.assertEqual(creator.credits(g, self.member.id),
                         3000 - 400 - 250 - 400 - 600)

    async def test_purchase_announcement_also_posts_to_showcase_channel(self):
        g = creator.gdata(self.guild.id)
        creator.add_credits(g, self.member.id, 500, "test grant")
        creator.save()
        res = await creator.redeem(self.guild, self.member, "wheel")
        self.assertTrue(res["ok"])
        g = creator.gdata(self.guild.id)
        red = g["redemptions"][res["id"]]
        approved = self.guild.channels["approved"]
        before = len(approved.sent)
        ok = await creator.announce_purchase_publicly(
            self.guild, red, res.get("balance"))
        self.assertTrue(ok)
        self.assertEqual(len(approved.sent), before + 1)
        text = approved.sent[-1].content
        self.assertIn(res["cosmetic"], text)
        self.assertIn("12 hours", text)
        self.assertIn("Reroll Token (150 credits)", text)
        # No duplicate when the purchase already replied in the showcase channel.
        dup = await creator.announce_purchase_publicly(
            self.guild, red, res.get("balance"),
            exclude_channel_id=approved.id)
        self.assertFalse(dup)
        self.assertEqual(len(approved.sent), before + 1)

    async def test_delivery_announces_publicly_not_just_by_dm(self):
        g = creator.gdata(self.guild.id)
        creator.add_credits(g, self.member.id, 500, "test grant")
        creator.save()
        res = await creator.redeem(self.guild, self.member, "wheel")
        self.assertTrue(res["ok"])
        g = creator.gdata(self.guild.id)
        red = g["redemptions"][res["id"]]
        approved = self.guild.channels["approved"]
        before = len(approved.sent)
        done = await creator.fulfill_redemption(self.guild, g, red, self.staff)
        self.assertTrue(done["ok"])
        self.assertEqual(len(approved.sent), before + 1)
        text = approved.sent[-1].content
        self.assertIn("Delivered", text)
        self.assertIn(res["cosmetic"], text)
        self.assertIn(self.member.mention, text)
        self.assertTrue(any("delivered" in d for d in self.member.dms))

    async def test_public_announcement_falls_back_to_submissions_channel(self):
        # No showcase/approved channel set -> submissions channel is the
        # guaranteed public spot everyone can see.
        cur = creator._channel

        async def fake_channel(guild, key):
            if key == "approved_channel":
                return None
            return guild.channels.get({"submissions_channel": "submissions"}.get(key, key))
        creator._channel = fake_channel
        try:
            g = creator.gdata(self.guild.id)
            creator.add_credits(g, self.member.id, 500, "test grant")
            creator.save()
            res = await creator.redeem(self.guild, self.member, "wheel")
            self.assertTrue(res["ok"])
            g = creator.gdata(self.guild.id)
            red = g["redemptions"][res["id"]]
            subs = self.guild.channels["submissions"]
            before = len(subs.sent)
            ok = await creator.announce_purchase_publicly(self.guild, red)
            self.assertTrue(ok)
            self.assertEqual(len(subs.sent), before + 1)
            self.assertIn(res["cosmetic"], subs.sent[-1].content)
        finally:
            creator._channel = cur

    async def test_mystery_announcements_stay_in_the_purchase_channel(self):
        # Mystery reveals + deliveries post ONLY in the commands channel the
        # drop was bought in — never wiggle-vids (submissions) or showcase.
        cmd = FakeChannel(self.guild, "creator-commands")
        self.guild.channels["creator-commands"] = cmd
        g = creator.gdata(self.guild.id)
        creator.add_credits(g, self.member.id, 1000, "test grant")
        creator.save()
        res = await creator.redeem(self.guild, self.member, "wheel",
                                   channel_id=cmd.id)
        self.assertTrue(res["ok"])
        g = creator.gdata(self.guild.id)
        red = g["redemptions"][res["id"]]
        self.assertEqual(red["purchase_channel_id"], cmd.id)
        approved = self.guild.channels["approved"]
        subs = self.guild.channels["submissions"]
        app_before, sub_before = len(approved.sent), len(subs.sent)
        # Purchase already announced in the commands channel -> no duplicate,
        # and nothing lands in showcase/submissions either way.
        dup = await creator.announce_purchase_publicly(
            self.guild, red, res.get("balance"), exclude_channel_id=cmd.id)
        self.assertFalse(dup)
        ok = await creator.announce_purchase_publicly(
            self.guild, red, res.get("balance"))
        self.assertTrue(ok)
        self.assertEqual(len(cmd.sent), 1)
        self.assertIn(res["cosmetic"], cmd.sent[-1].content)
        self.assertEqual(len(approved.sent), app_before)
        self.assertEqual(len(subs.sent), sub_before)
        # Delivery announcement lands in the commands channel only too.
        done = await creator.fulfill_redemption(self.guild, g, red, self.staff)
        self.assertTrue(done["ok"])
        self.assertEqual(len(cmd.sent), 2)
        self.assertIn("Delivered", cmd.sent[-1].content)
        self.assertIn(res["cosmetic"], cmd.sent[-1].content)
        self.assertEqual(len(approved.sent), app_before)
        self.assertEqual(len(subs.sent), sub_before)
        self.assertTrue(any("delivered" in d for d in self.member.dms))

    async def test_duplicate_submission_is_rejected(self):
        async def fake_inspect(url, creator_doc, settings, session=None):
            return self.checks("approve")
        orig = creator.inspect_video
        creator.inspect_video = fake_inspect
        try:
            msg = FakeMessage(self.guild.channels["submissions"], self.member, "https://youtu.be/abc123")
            await creator.process_submission(self.guild, self.member, msg.content, msg)
            dup = await creator.process_submission(self.guild, self.member,
                                                  "https://www.youtube.com/watch?v=abc123")
        finally:
            creator.inspect_video = orig
        self.assertFalse(dup["ok"])
        self.assertEqual(dup["error"], "duplicate")


if __name__ == "__main__":
    unittest.main()

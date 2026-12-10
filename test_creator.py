import os
import unittest
from types import SimpleNamespace
from unittest import mock

import creator


def guild_data():
    return {
        "settings": dict(creator.DEFAULTS),
        "creators": {},
        "submissions": {},
        "credits": {},
        "ledger": [],
        "redemptions": {},
        "missions": {},
        "allowances": {},
    }


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self._data = creator.DATA
        creator.DATA = {"guilds": {}}

    def tearDown(self):
        creator.DATA = self._data

    def test_old_default_15s_moves_to_10s(self):
        creator.DATA = {"guilds": {"1": {"settings": {"min_seconds": 15}}}}
        self.assertEqual(creator.gdata(1)["settings"]["min_seconds"], 10)

    def test_staff_choice_is_kept(self):
        creator.DATA = {"guilds": {"1": {"settings": {"min_seconds": 30,
                                                      "min_seconds_custom": True}}}}
        self.assertEqual(creator.gdata(1)["settings"]["min_seconds"], 30)


class LinkTests(unittest.TestCase):
    def test_extracts_first_url_and_trims_punctuation(self):
        self.assertEqual(creator.extract_url("watch this https://youtu.be/abc123, lol"),
                         "https://youtu.be/abc123")
        self.assertIsNone(creator.extract_url("no link here"))

    def test_platform_detection(self):
        self.assertEqual(creator.platform_for("https://www.youtube.com/watch?v=x"), "youtube")
        self.assertEqual(creator.platform_for("https://vm.tiktok.com/x/"), "tiktok")
        self.assertEqual(creator.platform_for("https://clips.twitch.tv/abc"), "twitch")
        self.assertIsNone(creator.platform_for("https://example.com/video"))

    def test_youtube_id_and_normalization(self):
        self.assertEqual(creator.youtube_id("https://youtu.be/abc123?t=4"), "abc123")
        self.assertEqual(creator.youtube_id("https://www.youtube.com/shorts/xyz789"), "xyz789")
        self.assertEqual(creator.normalize_url("https://youtu.be/abc123?t=4"),
                         "https://www.youtube.com/watch?v=abc123")
        self.assertEqual(creator.normalize_url("https://www.tiktok.com/@a/video/1?is_from_webapp=1"),
                         "https://tiktok.com/@a/video/1")

    def test_iso_duration(self):
        self.assertEqual(creator.parse_iso_duration("PT1M7S"), 67)
        self.assertEqual(creator.parse_iso_duration("PT1H2M3S"), 3723)
        self.assertIsNone(creator.parse_iso_duration("bad"))


class CreditTests(unittest.TestCase):
    def test_tiers(self):
        self.assertEqual(creator.tier_for(0)["id"], "creator")
        self.assertEqual(creator.tier_for(9)["id"], "creator")
        self.assertEqual(creator.tier_for(10)["id"], "plus")
        self.assertEqual(creator.tier_for(25)["id"], "partner")
        self.assertEqual(creator.next_tier(0)["videos"], 10)

    def test_credits_base_long_video_and_tier_multiplier(self):
        g = guild_data()
        first = creator.credits_for(g, 1, 400)
        self.assertEqual(first["base"], 60)  # 50 base + 10 long video
        self.assertEqual(first["mission"], 25)  # first weekly mission included
        self.assertEqual(first["total"], 85)
        # 10 approved videos -> Creator Plus 1.25x
        for i in range(10):
            sid = f"V{i}"
            g["submissions"][sid] = {"id": sid, "user_id": "1", "status": "approved",
                                     "decided_at": creator.now_ts()}
        plus = creator.credits_for(g, 1, 60)
        self.assertEqual(plus["base"], 63)  # round(50 * 1.25)
        self.assertEqual(plus["tier"]["id"], "plus")

    def test_missions_award_once_per_week(self):
        g = guild_data()
        total = 0
        for _ in range(3):
            bonus, labels = creator.mission_bonus(g, 7, creator.now_ts())
            total += bonus
        self.assertEqual(total, 125)  # 25 for 1 video + 100 for 3 videos
        again, labels = creator.mission_bonus(g, 7, creator.now_ts())
        self.assertEqual(again, 0)
        self.assertEqual(labels, [])

    def test_credit_balance_and_ledger(self):
        g = guild_data()
        self.assertEqual(creator.add_credits(g, 5, 100, "test"), 100)
        self.assertEqual(creator.add_credits(g, 5, -30, "spend"), 70)
        self.assertEqual(creator.credits(g, 5), 70)
        self.assertEqual(g["ledger"][0]["amount"], -30)

    def test_duplicate_detection_ignores_rejected(self):
        g = guild_data()
        url = "https://youtu.be/abc123"
        g["submissions"]["A"] = {"id": "A", "url": creator.normalize_url(url),
                                 "status": "approved"}
        self.assertEqual(creator.duplicate_of(g, "https://www.youtube.com/watch?v=abc123"), "A")
        g["submissions"]["A"]["status"] = "rejected"
        self.assertIsNone(creator.duplicate_of(g, url))

    def test_shop_items_are_unique_and_positive(self):
        ids = [i["id"] for i in creator.REWARD_CATALOG]
        self.assertEqual(ids, ["cash", "wheel", "doublexp", "gold", "gift",
                               "reroll", "doublecredit"])
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(all(i["price"] > 0 for i in creator.REWARD_CATALOG))
        self.assertEqual(creator.find_item("cash")["price"], 250)
        self.assertEqual(creator.find_item("wheel")["price"], 400)
        self.assertEqual(creator.find_item("doublexp")["price"], 1500)
        self.assertEqual(creator.find_item("gold")["price"], 300)
        self.assertEqual(creator.find_item("gift")["price"], 450)
        self.assertEqual(creator.find_item("reroll")["price"], 150)
        self.assertEqual(creator.find_item("doublecredit")["price"], 600)
        self.assertEqual(creator.find_item("voucher")["id"], "doublecredit")
        self.assertEqual(creator.find_item("1")["id"], "cash")
        self.assertEqual(creator.find_item("3")["id"], "doublexp")
        self.assertEqual(creator.find_item("4")["id"], "gold")
        self.assertEqual(creator.find_item("7")["id"], "doublecredit")
        self.assertIsNone(creator.find_item("0"))
        self.assertIsNone(creator.find_item("9"))
        self.assertIsNone(creator.find_item("nope"))

    def test_mystery_cosmetic_pool_and_roll(self):
        self.assertEqual(len(creator.COSMETIC_POOL), 97)
        self.assertNotIn("Chickenrun text (only for chicken run)",
                         creator.COSMETIC_POOL)
        self.assertEqual(len(set(creator.COSMETIC_POOL)),
                         len(creator.COSMETIC_POOL))
        # Staff/admin-only items were deliberately left out of the pool.
        for banned in ("Admin Badge", "Admin Tag", "Owner Tag",
                       "Content Creator Tag", "Developer Tag",
                       "Moderator Tag", "Review Hat", "Mod Staff",
                       "Dayze Hat", "Dev Badge (real)", "BLNGHOST'",
                       "Discord Booster Cosemtic", "Gold VIP Shirt",
                       "Kick Hammer", "Admin Menu (PMA)",
                       "Real owner badge"):
            self.assertNotIn(banned, creator.COSMETIC_POOL)

        class Rng:
            def __init__(self, value):
                self.value = value

            def choice(self, seq):
                return seq[self.value % len(seq)]

        self.assertEqual(creator.roll_wheel(Rng(0))["label"],
                         creator.COSMETIC_POOL[0])
        self.assertEqual(creator.roll_wheel(Rng(1))["label"],
                         creator.COSMETIC_POOL[1])
        self.assertEqual(creator.roll_wheel(Rng(0))["tier"], "")

    def test_parse_duration_for_double_window(self):
        self.assertEqual(creator.parse_duration("12m"), 12 * 60)
        self.assertEqual(creator.parse_duration("12h"), 12 * 3600)
        self.assertEqual(creator.parse_duration("1d"), 86400)
        self.assertEqual(creator.parse_duration("1w"), 604800)
        self.assertEqual(creator.parse_duration("30"), 30 * 60)  # bare = minutes
        self.assertEqual(creator.parse_duration(" 2 Hours "), 7200)
        self.assertEqual(creator.parse_duration("45s"), 45)
        for bad in ("", "0", "0h", "-5h", "abc", "12x", "h12", "1.5h"):
            self.assertIsNone(creator.parse_duration(bad), bad)

    def test_cosmetic_due_text_flags_overdue(self):
        red = {"item": "wheel", "status": "requested",
               "cosmetic_due_at": 1000, "created_at": 0}
        self.assertIn("OVERDUE", creator.cosmetic_due_text(red, now=1001))
        self.assertNotIn("OVERDUE", creator.cosmetic_due_text(red, now=999))
        self.assertEqual(creator.cosmetic_due_text(
            {"item": "cash", "status": "requested", "cosmetic_due_at": 1},
            now=9), "")


class AllowanceTests(unittest.TestCase):
    def guild(self):
        return SimpleNamespace(
            id=42, roles=[],
            get_member=lambda uid: object() if int(uid) == 7 else None)

    def test_reward_owner_setting_wins(self):
        g = guild_data()
        g["settings"]["owner_id"] = 123
        guild = SimpleNamespace(owner_id=9)
        with mock.patch.dict(os.environ, {"CREATOR_OWNER_ID": ""}):
            self.assertEqual(creator.owner_ids(guild, g), [123])
            g["settings"]["owner_id"] = 0
            self.assertEqual(creator.owner_ids(guild, g), [9])

    def test_monthly_gold_defaults_to_500(self):
        g = guild_data()
        self.assertEqual(creator.allowance_gold(g), 500)
        g["settings"]["allowance_gold"] = "750"
        self.assertEqual(creator.allowance_gold(g), 750)
        g["settings"]["allowance_gold"] = "not a number"
        self.assertEqual(creator.allowance_gold(g), creator.MONTHLY_GOLD)

    def test_queue_is_once_per_month_and_survives_repeats(self):
        g = guild_data()
        g["creators"]["7"] = {"channel": "https://youtube.com/@x"}
        with mock.patch.object(creator, "save"):
            first = creator.queue_allowances(self.guild(), g, "2026-11")
            second = creator.queue_allowances(self.guild(), g, "2026-11")
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])
        self.assertEqual(g["allowances"]["7"]["gold"], 500)
        self.assertEqual(g["allowances"]["7"]["status"], "pending")

    def test_new_month_queues_again(self):
        g = guild_data()
        g["creators"]["7"] = {}
        with mock.patch.object(creator, "save"):
            creator.queue_allowances(self.guild(), g, "2026-11")
            creator.mark_allowance_paid(g, 7, by=8, month="2026-11")
            again = creator.queue_allowances(self.guild(), g, "2026-12")
        self.assertEqual(len(again), 1)
        self.assertEqual(g["allowances"]["7"]["month"], "2026-12")
        self.assertEqual(g["allowances"]["7"]["status"], "pending")

    def test_paid_and_disabled(self):
        g = guild_data()
        g["creators"]["7"] = {}
        with mock.patch.object(creator, "save"):
            creator.queue_allowances(self.guild(), g, "2026-11")
            self.assertTrue(creator.mark_allowance_paid(g, 7, by=8, month="2026-11"))
            self.assertFalse(creator.mark_allowance_paid(g, 7, by=8, month="2026-11"))
            self.assertEqual(creator.mark_all_allowances_paid(g, by=8, month="2026-11"), 0)
            g["settings"]["allowance_enabled"] = False
            self.assertEqual(creator.queue_allowances(self.guild(), g, "2027-01"), [])
        self.assertEqual(g["allowances"]["7"]["status"], "paid")


class EligibilityTests(unittest.IsolatedAsyncioTestCase):
    async def inspect(self, url, payloads, creator_doc=None, settings=None, api_key=""):
        async def fake_get(session, target):
            for part, value in payloads.items():
                if part in target:
                    return value
            return None
        settings = settings or dict(creator.DEFAULTS)
        with mock.patch.object(creator, "_get_json", fake_get), \
                mock.patch.dict(os.environ, {"YOUTUBE_API_KEY": api_key}):
            return await creator.inspect_video(url, creator_doc or {"channel_name": "Mock Creator"},
                                               settings, session=object())

    async def test_youtube_match_auto_approves(self):
        payloads = {
            "youtube.com/oembed": {"title": "Wigglesworth gameplay", "author_name": "Mock Creator",
                                   "author_url": "https://www.youtube.com/@MockCreator",
                                   "thumbnail_url": "https://img/x.jpg"},
            "googleapis.com": {"items": [{
                "snippet": {"title": "Wigglesworth gameplay", "channelTitle": "Mock Creator"},
                "contentDetails": {"duration": "PT8M12S"},
                "statistics": {"viewCount": "1234"},
                "status": {"privacyStatus": "public"},
            }]},
        }
        res = await self.inspect("https://youtu.be/abc123", payloads,
                                 creator_doc={"channel": "https://youtube.com/@mockcreator"},
                                 api_key="key")
        self.assertTrue(res["verified"])
        self.assertEqual(res["duration_s"], 492)
        self.assertEqual(res["views"], 1234)
        self.assertTrue(res["channel_match"])
        self.assertEqual(res["verdict"], "approve")
        self.assertEqual(res["reasons"], [])

    async def test_private_or_short_video_goes_to_review(self):
        payloads = {
            "youtube.com/oembed": {"title": "Clip", "author_name": "Mock Creator"},
            "googleapis.com": {"items": [{
                "snippet": {"title": "Clip", "channelTitle": "Mock Creator"},
                "contentDetails": {"duration": "PT8S"},
                "statistics": {"viewCount": "5"},
                "status": {"privacyStatus": "private"},
            }]},
        }
        res = await self.inspect("https://youtu.be/abc123", payloads, api_key="key")
        self.assertEqual(res["verdict"], "review")
        self.assertTrue(any("minimum" in r for r in res["reasons"]))
        self.assertTrue(any("not public" in r for r in res["reasons"]))

    async def test_short_skit_auto_approves_by_default(self):
        payloads = {
            "youtube.com/oembed": {"title": "Skid", "author_name": "Mock Creator",
                                   "author_url": "https://www.youtube.com/@MockCreator"},
            "googleapis.com": {"items": [{
                "snippet": {"title": "Skid", "channelTitle": "Mock Creator"},
                "contentDetails": {"duration": "PT26S"},
                "statistics": {"viewCount": "40"},
                "status": {"privacyStatus": "public"},
            }]},
        }
        res = await self.inspect("https://youtube.com/shorts/abc123", payloads,
                                 creator_doc={"channel": "https://youtube.com/@mockcreator"},
                                 api_key="key")
        self.assertEqual(res["duration_s"], 26)
        self.assertEqual(res["reasons"], [])
        self.assertEqual(res["verdict"], "approve")

    async def test_channel_mismatch_goes_to_review(self):
        payloads = {
            "youtube.com/oembed": {"title": "Repost", "author_name": "Reposter",
                                   "author_url": "https://www.youtube.com/@reposter"},
            "googleapis.com": {"items": [{
                "snippet": {"title": "Repost", "channelTitle": "Reposter"},
                "contentDetails": {"duration": "PT4M"},
                "statistics": {"viewCount": "99"},
                "status": {"privacyStatus": "public"},
            }]},
        }
        res = await self.inspect("https://youtu.be/abc123", payloads,
                                 creator_doc={"channel": "https://youtube.com/@mockcreator"},
                                 api_key="key")
        self.assertFalse(res["channel_match"])
        self.assertEqual(res["verdict"], "review")
        self.assertTrue(any("does not match" in r for r in res["reasons"]))

    def test_channel_handle_and_match(self):
        self.assertEqual(creator.channel_handle("https://youtube.com/@MockCreator"), "mockcreator")
        self.assertTrue(creator.channel_match(
            {"platform": "youtube", "author": "Mock Creator",
             "author_url": "https://www.youtube.com/@mockcreator"},
            {"channel": "https://youtube.com/@MockCreator"}))
        self.assertFalse(creator.channel_match(
            {"platform": "youtube", "author": "Other", "author_url": "https://youtube.com/@other"},
            {"channel": "https://youtube.com/@MockCreator"}))

    async def test_unverifiable_link_goes_to_review(self):
        res = await self.inspect("https://youtu.be/abc123", {})
        self.assertEqual(res["verdict"], "review")
        self.assertFalse(res["verified"])
        self.assertTrue(res["reasons"])

    async def test_unsupported_platform_goes_to_review(self):
        res = await self.inspect("https://example.com/video", {})
        self.assertEqual(res["platform"], "other")
        self.assertEqual(res["verdict"], "review")

    async def test_medal_is_always_human_reviewed(self):
        res = await self.inspect("https://medal.tv/games/x/clips/1", {})
        self.assertEqual(res["verdict"], "review")
        self.assertTrue(any("auto-verified" in r for r in res["reasons"]))


class ChannelLinkTests(unittest.TestCase):
    def test_bare_handle_with_platform_word(self):
        res = creator.normalize_channel_url("@MyChannel youtube")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["platform"], "youtube")
        self.assertEqual(res["url"], "https://www.youtube.com/@MyChannel")
        res = creator.normalize_channel_url("@you", platform_hint="tiktok")
        self.assertEqual(res["url"], "https://www.tiktok.com/@you")
        res = creator.normalize_channel_url("somechannel twitch")
        self.assertEqual(res["url"], "https://twitch.tv/somechannel")

    def test_schemeless_and_full_urls(self):
        res = creator.normalize_channel_url("youtube.com/@MyChannel")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["url"], "https://www.youtube.com/@MyChannel")
        res = creator.normalize_channel_url("https://www.tiktok.com/@you?lang=en")
        self.assertEqual(res["url"], "https://www.tiktok.com/@you")
        res = creator.normalize_channel_url("www.youtube.com/channel/UC123abc")
        self.assertEqual(res["url"], "https://www.youtube.com/channel/UC123abc")

    def test_video_link_is_not_a_channel(self):
        res = creator.normalize_channel_url("https://www.youtube.com/watch?v=abc123")
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("is_video"))
        res = creator.normalize_channel_url("https://www.tiktok.com/@you/video/12345")
        self.assertTrue(res.get("is_video"))

    def test_ambiguous_handle_asks_for_platform(self):
        res = creator.normalize_channel_url("@someone")
        self.assertFalse(res["ok"])
        self.assertIn("platform", res["error"].lower())
        res = creator.normalize_channel_url("https://www.youtube.com/")
        self.assertFalse(res["ok"])

    def test_multi_platform_storage_and_unlink(self):
        doc = {}
        creator.link_channel(doc, creator.normalize_channel_url("@MyChannel youtube"))
        creator.link_channel(doc, creator.normalize_channel_url("https://tiktok.com/@me"))
        channels = creator.linked_channels(doc)
        self.assertEqual(set(channels), {"youtube", "tiktok"})
        # legacy fields track the latest link for old code/tests
        self.assertEqual(doc["channel"], "https://www.tiktok.com/@me")
        self.assertEqual(doc["platform"], "tiktok")
        self.assertTrue(creator.unlink_channel(doc, "youtube"))
        self.assertEqual(set(creator.linked_channels(doc)), {"tiktok"})
        self.assertTrue(creator.unlink_channel(doc))
        self.assertEqual(creator.linked_channels(doc), {})
        self.assertEqual(doc["channel"], "")

    def test_legacy_doc_backfills_into_channels(self):
        doc = {"channel": "https://youtube.com/@mockcreator", "channel_name": "Mock Creator"}
        channels = creator.linked_channels(doc)
        self.assertEqual(channels["youtube"]["url"], "https://youtube.com/@mockcreator")

    def test_match_uses_video_platform_entry(self):
        doc = {}
        creator.link_channel(doc, creator.normalize_channel_url("@MyChannel youtube"))
        creator.link_channel(doc, creator.normalize_channel_url("@me tiktok"))
        self.assertTrue(creator.channel_match(
            {"platform": "tiktok", "author": "Me",
             "author_url": "https://www.tiktok.com/@me"}, doc))
        self.assertTrue(creator.channel_match(
            {"platform": "youtube", "author": "MyChannel",
             "author_url": "https://www.youtube.com/@MyChannel"}, doc))
        self.assertFalse(creator.channel_match(
            {"platform": "tiktok", "author": "Other",
             "author_url": "https://www.tiktok.com/@other"}, doc))

    def test_display_name_vs_handle_compact_match(self):
        self.assertTrue(creator._names_match("Mock Creator", "mockcreator"))

    def test_tutorial_embed_mentions_key_steps(self):
        em = creator.tutorial_embed()
        text = (em.description or "") + " " + " ".join(
            f"{f.name} {f.value}" for f in em.fields)
        self.assertIn(".creator link @YourHandle youtube", text)
        self.assertIn(".creator submit", text)
        self.assertIn("unlink", text)
        self.assertIn(".creator progress", text)


class ChannelLinkCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._data = creator.DATA
        creator.DATA = {"guilds": {}}

    def tearDown(self):
        creator.DATA = self._data

    def _ctx(self):
        replies = []

        async def reply(text=None, **kwargs):
            replies.append((text, kwargs))

        ctx = SimpleNamespace(
            guild=SimpleNamespace(id=4242),
            author=SimpleNamespace(id=7),
            reply=reply)
        return ctx, replies

    async def test_link_bare_handle_then_second_platform_then_unlink(self):
        ctx, replies = self._ctx()
        with mock.patch.object(creator, "save"):
            await creator.cmd_creator(ctx, args="link @MyChannel youtube")
            doc = creator.gdata(4242)["creators"]["7"]
            self.assertEqual(doc["channels"]["youtube"]["url"],
                             "https://www.youtube.com/@MyChannel")
            self.assertIn("Linked your **YouTube**", replies[-1][0])

            await creator.cmd_creator(ctx, args="link tiktok.com/@me")
            self.assertEqual(set(doc["channels"]), {"youtube", "tiktok"})

            await creator.cmd_creator(ctx, args="unlink youtube")
            self.assertEqual(set(creator.linked_channels(doc)), {"tiktok"})
            self.assertEqual(doc["channel"], "https://www.tiktok.com/@me")

    async def test_link_no_args_and_video_rescue(self):
        creator.gdata(4242)["creators"].pop("7", None)  # store may persist across tests
        ctx, replies = self._ctx()
        with mock.patch.object(creator, "save"):
            await creator.cmd_creator(ctx, args="link")
            self.assertIn("No channel linked yet", replies[-1][0])

        async def fake_get(session, target):
            return {"author_url": "https://www.youtube.com/@Rescued",
                    "author_name": "Rescued"}

        with mock.patch.object(creator, "_get_json", fake_get), \
                mock.patch.object(creator, "save"):
            await creator.cmd_creator(
                ctx, args="link https://www.youtube.com/watch?v=abc123")
            doc = creator.gdata(4242)["creators"]["7"]
            self.assertEqual(doc["channels"]["youtube"]["url"],
                             "https://www.youtube.com/@Rescued")


class CommandChannelTests(unittest.TestCase):
    def test_default_and_id_helper(self):
        self.assertEqual(creator.DEFAULTS["command_channel"], 0)
        self.assertEqual(creator.command_channel_id(
            {"settings": {"command_channel": 555}}), 555)
        self.assertEqual(creator.command_channel_id({"settings": {}}), 0)
        self.assertEqual(creator.command_channel_id(None), 0)

    def test_needs_command_channel(self):
        g = {"settings": {"command_channel": 555}}
        plain = SimpleNamespace(id=7)
        outside = SimpleNamespace(author=plain,
                                  channel=SimpleNamespace(id=999, parent_id=None))
        inside = SimpleNamespace(author=plain,
                                 channel=SimpleNamespace(id=555, parent_id=None))
        in_thread = SimpleNamespace(author=plain,
                                    channel=SimpleNamespace(id=1, parent_id=555))
        staff = SimpleNamespace(
            id=1,
            guild_permissions=SimpleNamespace(administrator=True,
                                              manage_guild=False,
                                              manage_messages=False))
        staff_outside = SimpleNamespace(author=staff,
                                        channel=SimpleNamespace(id=999, parent_id=None))
        no_setting = SimpleNamespace(author=plain,
                                     channel=SimpleNamespace(id=999, parent_id=None))
        self.assertTrue(creator.needs_command_channel(outside, g))
        self.assertFalse(creator.needs_command_channel(inside, g))
        self.assertFalse(creator.needs_command_channel(in_thread, g))
        self.assertFalse(creator.needs_command_channel(staff_outside, g))
        self.assertFalse(creator.needs_command_channel(
            no_setting, {"settings": {"command_channel": 0}}))

    def test_panel_embed_and_view_buttons(self):
        em = creator.panel_embed()
        text = f"{em.title}\n{em.description}"
        self.assertIn("Creator commands", text)
        self.assertIn("Submit video", text)
        self.assertIn(".creator progress", text)
        view = creator.CreatorPanelView()
        ids = {child.custom_id for child in view.children}
        self.assertEqual(ids, {"creator:panel:tutorial", "creator:panel:link",
                               "creator:panel:submit", "creator:panel:progress",
                               "creator:panel:shop"})
        self.assertTrue(view.timeout is None)


class CommandChannelCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._data = creator.DATA
        creator.DATA = {"guilds": {}}
        creator.gdata(4242)["settings"]["command_channel"] = 555

    def tearDown(self):
        creator.DATA = self._data

    def _ctx(self, channel_id):
        replies = []

        async def reply(text=None, **kwargs):
            replies.append((text, kwargs))

        ctx = SimpleNamespace(
            guild=SimpleNamespace(id=4242),
            author=SimpleNamespace(id=7),
            channel=SimpleNamespace(id=channel_id, parent_id=None),
            reply=reply)
        return ctx, replies

    async def test_command_outside_channel_redirects(self):
        ctx, replies = self._ctx(999)
        await creator.cmd_creator(ctx, args="progress")
        self.assertEqual(len(replies), 1)
        self.assertIn("<#555>", replies[0][0])
        self.assertIn("Creator commands live in", replies[0][0])

    async def test_command_inside_channel_runs(self):
        creator.gdata(4242)["creators"].pop("7", None)  # store may persist across tests
        ctx, replies = self._ctx(555)
        with mock.patch.object(creator, "save"):
            await creator.cmd_creator(ctx, args="link")
        self.assertIn("No channel linked yet", replies[-1][0])


if __name__ == "__main__":
    unittest.main()

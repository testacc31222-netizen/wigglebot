import unittest
from types import SimpleNamespace as NS

import bot


class ChatGroundingTests(unittest.TestCase):
    def test_real_command_alias_is_listed(self):
        names = bot.command_names()
        self.assertIn("whois", names)
        self.assertIn("userinfo", names)
        self.assertIn("rank", names)

    def test_application_link(self):
        for question in (
            "where do i apply for staff?",
            "where can i apply for content creator?",
            "link to the application site",
        ):
            answer = bot.grounded_reply(question)
            self.assertIsNotNone(answer, question)
            self.assertIn(bot.APPLICATIONS_URL, answer)

    def test_application_timing_is_realistic(self):
        answer = bot.grounded_reply("when will my application get read?")
        self.assertIsNotNone(answer)
        self.assertIn("no fixed ETA", answer)
        self.assertNotIn("#welcome", answer)

    def test_application_status_uses_site_not_fake_command(self):
        answer = bot.grounded_reply("how do i check my application status?")
        self.assertIsNotNone(answer)
        self.assertIn(bot.APPLICATIONS_URL, answer)
        self.assertIn("signing in", answer)
        bad = ("Hey! Usually staff reviews apps in a few days. You can check the status "
               "with the !status command or drop by the verify channel and a mod will let "
               "you know. Hang tight!")
        fixed = bot.ground_ai_answer(bad)
        self.assertIn(bot.APPLICATIONS_URL, fixed)
        self.assertNotIn("!status", fixed)
        self.assertNotIn("verify channel", fixed)

    def test_fake_and_wrong_prefix_commands(self):
        self.assertEqual(bot.grounded_reply("do you have !whois?"),
                         "I don't have a !whois command - the real one is .whois.")
        self.assertEqual(bot.grounded_reply("is there a .banall command?"),
                         "I don't have that command.")
        self.assertEqual(bot.grounded_reply("do you have a nukeall command?"),
                         "I don't have that command.")

    def test_real_command_question_is_not_blocked(self):
        self.assertIsNone(bot.grounded_reply("what does .rank do?"))

    def test_ai_answer_guard_removes_fake_commands(self):
        self.assertEqual(
            bot.ground_ai_answer("Use !whois to check a user."),
            "I don't have a !whois command - use .whois instead.",
        )
        self.assertEqual(
            bot.ground_ai_answer("Try .fakebot command."),
            "I don't have that command.",
        )
        self.assertEqual(
            bot.ground_ai_answer("You can see the member count in #welcome."),
            "I don't have a live member counter.",
        )
        self.assertEqual(
            bot.ground_ai_answer("Try .rank to see your level."),
            "Try .rank to see your level.",
        )

    def test_system_guide_mentions_real_facts(self):
        guide = bot.chat_guide()
        self.assertIn(bot.APPLICATIONS_URL, guide)
        self.assertIn(".whois", guide)
        self.assertIn("no fixed", guide)
        self.assertIn("never '!'", guide)


class AutoChatTests(unittest.TestCase):
    def test_auto_chat_only_in_configured_channel(self):
        msg = NS(content="hello there", channel=NS(id=123))
        self.assertTrue(bot.should_auto_chat(msg, {"chat_channel_id": 123}))
        self.assertFalse(bot.should_auto_chat(msg, {"chat_channel_id": 999}))
        self.assertFalse(bot.should_auto_chat(msg, {}))
        self.assertFalse(bot.should_auto_chat(
            msg, {"chat_channel_id": 123, "chat_enabled": False}))
        self.assertFalse(bot.should_auto_chat(
            NS(content=".rank", channel=NS(id=123)), {"chat_channel_id": 123}))
        self.assertFalse(bot.should_auto_chat(
            NS(content="   ", channel=NS(id=123)), {"chat_channel_id": 123}))


if __name__ == "__main__":
    unittest.main()

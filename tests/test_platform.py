import os
import unittest
import uuid

os.environ.setdefault("SECRET_KEY", "botworld-tests")
os.environ.setdefault("FERNET_KEY", "MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA=")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/botworld-tests.db")

import app as botworld


class ProjectPolicyTests(unittest.TestCase):
    def test_project_type_detection(self):
        self.assertEqual(botworld.infer_project_type("Build a responsive website"), "website")
        self.assertEqual(botworld.infer_project_type("Create a Telegram Mini App"), "mini_app")
        self.assertEqual(botworld.infer_project_type("Create a Telegram bot"), "telegram_bot")

    def test_restricted_project_types_are_blocked(self):
        self.assertTrue(botworld.ai_request_is_restricted("Build a gambling app"))
        self.assertTrue(botworld.ai_request_is_restricted("Create an AI chatbot product"))
        self.assertTrue(botworld.ai_request_is_restricted("Create a bot creator platform"))
        self.assertFalse(botworld.ai_request_is_restricted("Create a study planner website"))

    def test_public_channel_username_normalization(self):
        self.assertEqual(botworld.telegram_channel_chat_id("https://t.me/example_channel"), "@example_channel")
        self.assertEqual(botworld.telegram_channel_chat_id("@example_channel"), "@example_channel")
        with self.assertRaises(ValueError):
            botworld.telegram_channel_chat_id("https://t.me/+invitecode")

    def test_ai_chat_rejects_bot_tokens(self):
        self.assertTrue(botworld.contains_telegram_bot_token("123456789:abcdefghijklmnopqrstuvwxyz1234567890"))

    def test_generated_website_validation(self):
        valid = {"html": "<html><body><h1>Ready</h1></body></html>", "css": "h1{font-size:2rem}", "js": "console.log('ready');"}
        self.assertIsNone(botworld.validate_generated_website(valid))
        if __import__("shutil").which("node"):
            invalid = {"html": "<html><body><h1>Ready</h1></body></html>", "css": "", "js": "function broken("}
            self.assertEqual(botworld.validate_generated_website(invalid), "invalid_generated_javascript")
        from unittest.mock import patch
        with patch.object(botworld.shutil, "which", return_value=None):
            self.assertIsNone(botworld.validate_generated_website(valid))
            invalid = {"html": "<html><body><h1>Ready</h1></body></html>", "css": "", "js": "function broken("}
            self.assertEqual(botworld.validate_generated_website(invalid), "invalid_generated_javascript")

    def test_token_encryption_round_trip(self):
        token = "123456789:TEST_TOKEN_SHOULD_NOT_BE_LOGGED"
        encrypted = botworld.encrypt_token(token)
        self.assertNotEqual(encrypted, token)
        self.assertEqual(botworld.decrypt_token(encrypted), token)


class PlatformRouteTests(unittest.TestCase):
    def test_health_endpoint(self):
        response = botworld.app.test_client().get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["ok"])

    def test_mini_app_api_rejects_missing_telegram_authentication(self):
        response = botworld.app.test_client().get("/api/me")
        self.assertEqual(response.status_code, 401)


class PublishedWebsiteTests(unittest.TestCase):
    def test_published_site_is_sandboxed(self):
        slug = "ci-" + uuid.uuid4().hex
        with botworld.app.app_context():
            user = botworld.User(
                telegram_id=9000000000 + int(uuid.uuid4().hex[:7], 16),
                special_id=uuid.uuid4().hex[:8].upper(),
                first_name="CI Test",
            )
            botworld.db.session.add(user)
            botworld.db.session.flush()
            project = botworld.AIProject(user_id=user.id, name="CI Test Site", project_type="website")
            botworld.db.session.add(project)
            botworld.db.session.flush()
            item = botworld.PublishedApp(
                project_id=project.id,
                owner_id=user.id,
                slug=slug,
                title="CI Test Site",
                html_content="<html><head></head><body><h1>CI Test</h1></body></html>",
                css_content="body { font-family: sans-serif; }",
                js_content="console.log('ready');",
                published=True,
            )
            botworld.db.session.add(item)
            botworld.db.session.commit()
            try:
                response = botworld.app.test_client().get("/p/" + slug)
                self.assertEqual(response.status_code, 200)
                body = response.get_data(as_text=True)
                self.assertIn("sandbox='allow-scripts allow-forms allow-popups'", body)
                self.assertIn("CI Test Site", body)
                self.assertIn("Content-Security-Policy", response.headers)
            finally:
                botworld.db.session.delete(item)
                botworld.db.session.delete(project)
                botworld.db.session.delete(user)
                botworld.db.session.commit()


if __name__ == "__main__":
    unittest.main()

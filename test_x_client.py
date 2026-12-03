import unittest

from tw_x_client import XClient, retry_after_seconds


class FakeResponse:
    status_code = 200
    headers = {}

    def raise_for_status(self):
        return None

    def json(self):
        return {"data": {"id": "12345"}}


class FalseySession:
    def __init__(self):
        self.calls = []

    def __bool__(self):
        return False

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return FakeResponse()


class XClientValidationTests(unittest.TestCase):
    def test_rejects_empty_token_and_invalid_timeout(self):
        with self.assertRaises(ValueError):
            XClient("")
        with self.assertRaises(ValueError):
            XClient("token", timeout=0)
        for timeout in (True, "10"):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                XClient("token", timeout=timeout)
        with self.assertRaises(ValueError):
            XClient(None)

    def test_uses_an_injected_falsey_session(self):
        session = FalseySession()
        client = XClient("token", session=session)
        self.assertEqual(client.get_user_id("@valid_handle"), "12345")
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(
            session.calls[0][0],
            "https://api.x.com/2/users/by/username/valid_handle",
        )

    def test_rejects_path_injection_in_username(self):
        session = FalseySession()
        client = XClient("token", session=session)
        for username in ("../other", "name?x=1", "two words", "@@double"):
            with self.subTest(username=username):
                with self.assertRaises(ValueError):
                    client.get_user_id(username)
        self.assertEqual(session.calls, [])

    def test_validates_user_id_since_id_and_exclusions(self):
        client = XClient("token", session=FalseySession())
        with self.assertRaises(ValueError):
            client.get_recent_tweets("../123")
        with self.assertRaises(ValueError):
            client.get_recent_tweets("123", since_id="1/2")
        with self.assertRaises(ValueError):
            client.get_recent_tweets("123", exclude=["all"])

    def test_rate_limit_clock_must_be_finite(self):
        for now in (True, float("nan"), float("inf")):
            with self.subTest(now=now), self.assertRaises(ValueError):
                retry_after_seconds({}, now)

    def test_rate_limit_wait_is_bounded(self):
        self.assertEqual(retry_after_seconds({"x-rate-limit-reset": "1000"}, now=0), 900)
        self.assertEqual(retry_after_seconds({}, now=0), 60)


if __name__ == "__main__":
    unittest.main()

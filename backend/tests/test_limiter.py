import unittest
from unittest import mock

from limits.storage import MemoryStorage
from starlette.requests import Request

from app.core import limiter as lim


def _request(headers: dict[str, str]) -> Request:
    return Request({"type": "http", "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()], "client": ("9.9.9.9", 1)})


class StorageSelectionTests(unittest.TestCase):
    def test_unset_uses_memory(self):
        self.assertIsNone(lim._usable_storage_uri(""))
        self.assertIsInstance(lim.build_limiter("")._storage, MemoryStorage)

    def test_unsupported_scheme_uses_memory(self):
        self.assertIsNone(lim._usable_storage_uri("memcached://x"))
        self.assertIsInstance(lim.build_limiter("http://x")._storage, MemoryStorage)

    def test_missing_redis_package_uses_memory(self):
        with mock.patch.dict("sys.modules", {"redis": None}):
            self.assertIsNone(lim._usable_storage_uri("rediss://default:pw@host:6379"))
            self.assertIsInstance(lim.build_limiter("rediss://default:pw@host:6379")._storage, MemoryStorage)

    def test_construction_failure_falls_back(self):
        real = lim.Limiter
        calls = []

        def flaky(*args, **kwargs):
            calls.append(kwargs)
            if "storage_uri" in kwargs:
                raise ValueError("boom")
            return real(*args, **kwargs)

        with mock.patch.object(lim, "Limiter", flaky):
            built = lim.build_limiter("rediss://default:pw@host:6379")
        self.assertIsInstance(built._storage, MemoryStorage)
        self.assertEqual(len(calls), 2)

    def test_redis_uri_fails_open_and_has_fallback(self):
        built = lim.build_limiter("redis://127.0.0.1:1/0")  # nothing listens there
        self.assertTrue(built._swallow_errors)
        self.assertTrue(built._in_memory_fallback_enabled)
        self.assertEqual(built._storage_uri, "redis://127.0.0.1:1/0")


class ClientIpTests(unittest.TestCase):
    def test_prefers_real_ip_then_forwarded_then_peer(self):
        self.assertEqual(lim.client_ip(_request({"x-real-ip": "1.1.1.1", "x-forwarded-for": "2.2.2.2"})), "1.1.1.1")
        self.assertEqual(lim.client_ip(_request({"x-forwarded-for": "2.2.2.2, 3.3.3.3"})), "2.2.2.2")
        self.assertEqual(lim.client_ip(_request({})), "9.9.9.9")


if __name__ == "__main__":
    unittest.main()

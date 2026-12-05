from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config  # noqa: E402
from server.services import versioncheck  # noqa: E402


class VersionCheckTest(unittest.TestCase):
    def setUp(self) -> None:
        versioncheck.reset_cache()

    def tearDown(self) -> None:
        versioncheck.reset_cache()

    def test_semver_upgrade_detected(self) -> None:
        tags = [
            {'name': 'v1.2.0', 'commit': {'sha': 'aaa1111000000000000000000000000000000000'}},
            {'name': 'v1.3.0', 'commit': {'sha': 'bbb2222000000000000000000000000000000000'}},
        ]
        main_c = {
            'sha': 'bbb2222000000000000000000000000000000000',
            'html_url': 'https://github.com/ShourGG/xhx-manager/commit/bbb2222',
            'commit': {'message': 'release: v1.3.0\ndetails', 'committer': {'date': '2026-12-05T10:00:00Z'}},
        }
        res = versioncheck.evaluate_update('1.2.0', 'aaa1111', tags, main_c, 'ShourGG/xhx-manager')
        self.assertTrue(res['has_update'])
        self.assertEqual(res['update_kind'], 'version')
        self.assertEqual(res['latest_version'], '1.3.0')
        self.assertEqual(res['commit_message'], 'release: v1.3.0')

    def test_untagged_main_commit_detected_even_without_local_git(self) -> None:
        tags = [{'name': 'v1.2.0', 'commit': {'sha': 'aaa1111000000000000000000000000000000000'}}]
        main_c = {
            'sha': 'ccc3333000000000000000000000000000000000',
            'html_url': 'https://github.com/ShourGG/xhx-manager/commit/ccc3333',
            'commit': {'message': 'fix: merge PR #2', 'committer': {'date': '2026-12-05T11:00:00Z'}},
        }
        # Even when local_sha is empty (e.g. plain Docker build), tag baseline detects main is ahead
        res = versioncheck.evaluate_update('1.2.0', '', tags, main_c, 'ShourGG/xhx-manager')
        self.assertTrue(res['has_update'])
        self.assertEqual(res['update_kind'], 'commit')
        self.assertEqual(res['latest_commit'], 'ccc3333')

    def test_up_to_date_returns_false(self) -> None:
        sha = 'aaa1111000000000000000000000000000000000'
        tags = [{'name': 'v1.2.0', 'commit': {'sha': sha}}]
        main_c = {'sha': sha, 'commit': {'message': 'chore: release'}}
        res = versioncheck.evaluate_update('1.2.0', sha, tags, main_c, 'ShourGG/xhx-manager')
        self.assertFalse(res['has_update'])
        self.assertIsNone(res['update_kind'])

    def test_check_caches_and_gracefully_handles_network_error(self) -> None:
        calls = 0

        async def fake_fetch(repo: str):
            nonlocal calls
            calls += 1
            return (
                [{'name': 'v1.2.1', 'commit': {'sha': 'ddd4444000000000000000000000000000000000'}}],
                {'sha': 'ddd4444000000000000000000000000000000000', 'commit': {'message': 'fix: update'}},
            )

        with mock.patch.object(versioncheck, '_fetch_github', fake_fetch), \
                mock.patch.object(config, 'APP_VERSION', '1.2.0'):
            r1 = asyncio.run(versioncheck.check())
            r2 = asyncio.run(versioncheck.check())
            self.assertEqual(calls, 1)
            self.assertTrue(r1['has_update'])
            self.assertEqual(r2['latest_version'], '1.2.1')

        versioncheck.reset_cache()

        async def fail_fetch(repo: str):
            raise RuntimeError('network down')

        with mock.patch.object(versioncheck, '_fetch_github', fail_fetch):
            r_err = asyncio.run(versioncheck.check())
            self.assertFalse(r_err['checked'])
            self.assertFalse(r_err['has_update'])
            self.assertIn('network down', r_err['error'])


if __name__ == '__main__':
    unittest.main()

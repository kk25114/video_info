import sys
import unittest
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from get_transcripts import (  # noqa: E402
    build_youtube_audio_download_cmd,
    build_youtube_audio_download_strategies,
    build_youtube_extractor_args,
)


class YoutubeDownloadStrategyTests(unittest.TestCase):
    def test_cookie_strategy_adds_cookie_file(self):
        command = build_youtube_audio_download_cmd(
            'https://www.youtube.com/watch?v=Sotw8i4nlgU',
            '/tmp/audio.mp3',
            ['--js-runtimes', 'node:/opt/node'],
            ['--cookies', '/tmp/cookies.txt'],
            with_cookies=True,
        )

        self.assertIn('--cookies', command)
        self.assertIn('/tmp/cookies.txt', command)
        self.assertIn('--no-plugin-dirs', command)
        self.assertNotIn('--extractor-args', command)

    @patch('get_transcripts.get_youtube_po_token', return_value=None)
    def test_mweb_fallback_is_a_distinct_format(self, _token_mock):
        command = build_youtube_audio_download_cmd(
            'https://www.youtube.com/watch?v=Sotw8i4nlgU',
            '/tmp/audio.mp3',
            [],
            ['--cookies', '/tmp/cookies.txt'],
            player_client='mweb',
            format_selector='18',
        )

        format_index = command.index('-f')
        extractor_index = command.index('--extractor-args')
        self.assertEqual(command[format_index + 1], '18')
        self.assertEqual(
            command[extractor_index + 1],
            'youtube:player_client=mweb',
        )
        self.assertNotIn('--cookies', command)

    @patch('get_transcripts.get_youtube_po_token', return_value=None)
    def test_audio_download_falls_back_to_default_https_formats(self, _token_mock):
        strategies = build_youtube_audio_download_strategies(
            'https://www.youtube.com/watch?v=Sotw8i4nlgU',
            '/tmp/audio.mp3',
            [],
        )

        self.assertEqual(
            [description for description, _command in strategies],
            ['默认HTTPS音频格式', '兼容流(mweb/18,不带cookies)'],
        )
        primary = strategies[0][1]
        self.assertEqual(primary[primary.index('-f') + 1],
                         'bestaudio[ext=m4a][protocol=https]/bestaudio[protocol=https]/bestaudio/18/best[ext=mp4][protocol=https]/best')
        self.assertNotIn('--extractor-args', primary)
        fallback = strategies[1][1]
        format_index = fallback.index('-f')
        self.assertEqual(fallback[format_index + 1], '18')
        self.assertNotIn('--cookies', fallback)
        self.assertNotIn('bestaudio', fallback)

    @patch('get_transcripts.get_youtube_po_token', return_value=None)
    def test_audio_download_includes_cookie_fallback_when_provided(self, _token_mock):
        strategies = build_youtube_audio_download_strategies(
            'https://www.youtube.com/watch?v=Sotw8i4nlgU',
            '/tmp/audio.mp3',
            [],
            ['--cookies', '/tmp/cookies.txt'],
        )
        self.assertEqual(
            [description for description, _command in strategies],
            ['默认HTTPS音频格式', '默认HTTPS音频格式(带cookies)', '兼容流(mweb/18,不带cookies)'],
        )
        self.assertIn('--cookies', strategies[1][1])
        self.assertIn('/tmp/cookies.txt', strategies[1][1])

    @patch('get_transcripts.get_youtube_po_token', return_value='token-value')
    def test_po_token_uses_client_and_gvs_scope(self, _token_mock):
        self.assertEqual(
            build_youtube_extractor_args('mweb'),
            'youtube:player_client=mweb;po_token=mweb.gvs+token-value',
        )


if __name__ == '__main__':
    unittest.main()

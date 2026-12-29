"""Offline album HTTP regressions: no Picamera2 import or real camera capture."""

import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import types
import unittest
from http.client import HTTPConnection
from unittest import mock


class AlbumTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Import an isolated copy. app.py makes storage directories at import time.
        cls.sandbox = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.sandbox.cleanup)
        root = Path(cls.sandbox.name)
        home = root / 'home'
        home.mkdir()
        source = Path(__file__).resolve().parents[1] / 'app.py'
        isolated_app = root / 'app.py'
        shutil.copyfile(source, isolated_app)

        def forbidden_camera(*args, **kwargs):
            raise AssertionError('Hardware must not be initialized in this test')

        picamera = types.ModuleType('picamera2')
        picamera.Picamera2 = forbidden_camera
        encoders = types.ModuleType('picamera2.encoders')
        encoders.LibavH264Encoder = forbidden_camera
        outputs = types.ModuleType('picamera2.outputs')
        outputs.PyavOutput = forbidden_camera
        spec = importlib.util.spec_from_file_location('isolated_ccd_app', isolated_app)
        cls.app = importlib.util.module_from_spec(spec)
        old_cwd = os.getcwd()
        try:
            with mock.patch.dict(sys.modules, {
                'picamera2': picamera,
                'picamera2.encoders': encoders,
                'picamera2.outputs': outputs,
            }), mock.patch.dict(os.environ, {'HOME': str(home)}):
                spec.loader.exec_module(cls.app)
        finally:
            os.chdir(old_cwd)

    def setUp(self):
        self.media = tempfile.TemporaryDirectory(dir=self.sandbox.name)
        self.addCleanup(self.media.cleanup)
        root = Path(self.media.name)
        self.app.PHOTO_DIR = root / 'photos'
        self.app.VIDEO_DIR = root / 'videos'
        self.app.PHOTO_DIR.mkdir()
        self.app.VIDEO_DIR.mkdir()
        self.app.RECORDING = None

        class QuietHandler(self.app.Handler):
            def log_message(self, format, *args):
                pass

        self.server = self.app.Server(('127.0.0.1', 0), QuietHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def request(self, path, headers=None):
        conn = HTTPConnection('127.0.0.1', self.server.server_address[1], timeout=2)
        try:
            conn.request('GET', path, headers=headers or {})
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    @staticmethod
    def name(extension, suffix='abcdef'):
        return 'CCD_20261228_123000_' + suffix + '.' + extension

    def entries(self, kind):
        status, _, body = self.request('/api/' + kind)
        self.assertEqual(status, 200)
        return [item['name'] for item in json.loads(body)[kind]]

    def test_regular_media_and_video_range(self):
        photo = self.name('jpg')
        video = self.name('mp4')
        (self.app.PHOTO_DIR / photo).write_bytes(b'photo fixture')
        (self.app.VIDEO_DIR / video).write_bytes(b'video fixture')
        self.assertEqual(self.entries('photos'), [photo])
        self.assertEqual(self.entries('videos'), [video])
        status, headers, body = self.request('/photos/' + photo)
        self.assertEqual((status, headers['Content-Type'], body),
                         (200, 'image/jpeg', b'photo fixture'))
        status, headers, body = self.request('/videos/' + video, {'Range': 'bytes=0-4'})
        self.assertEqual((status, headers['Content-Range'], body),
                         (206, 'bytes 0-4/13', b'video'))
        self.assertEqual(self.request('/videos/' + video)[2], b'video fixture')

    def test_video_suffix_and_open_ended_ranges(self):
        video = self.name('mp4')
        (self.app.VIDEO_DIR / video).write_bytes(b'0123456789')
        for value, expected_range, expected_body in (
            ('bytes=-3', 'bytes 7-9/10', b'789'),
            ('bytes=-20', 'bytes 0-9/10', b'0123456789'),
            ('bytes=7-', 'bytes 7-9/10', b'789'),
            ('bytes=8-100', 'bytes 8-9/10', b'89'),
            ('bytes=8-' + '9' * 5000, 'bytes 8-9/10', b'89'),
            ('bytes=-' + '9' * 5000, 'bytes 0-9/10', b'0123456789'),
            ('bytes=' + '0' * 5000 + '8-', 'bytes 8-9/10', b'89'),
        ):
            with self.subTest(value=value[:60]):
                status, headers, body = self.request('/videos/' + video, {'Range': value})
                self.assertEqual(status, 206)
                self.assertEqual(headers.get('Content-Range'), expected_range)
                self.assertEqual(int(headers['Content-Length']), len(expected_body))
                self.assertEqual(body, expected_body)

    def test_unsatisfiable_and_invalid_video_ranges_report_size(self):
        video = self.name('mp4')
        (self.app.VIDEO_DIR / video).write_bytes(b'0123456789')
        for value in ('', 'bytes=10-', 'bytes=6-4', 'bytes=-0', 'bytes=-',
                      'bytes=0-1,4-5', 'bytes=' + '9' * 5000 + '-'):
            with self.subTest(value=value[:60]):
                status, headers, _ = self.request('/videos/' + video, {'Range': value})
                self.assertEqual(status, 416)
                self.assertEqual(headers.get('Content-Range'), 'bytes */10')

    def test_empty_video_has_no_satisfiable_range(self):
        video = self.name('mp4')
        (self.app.VIDEO_DIR / video).touch()
        status, headers, body = self.request('/videos/' + video)
        self.assertEqual((status, headers['Content-Length'], body), (200, '0', b''))
        status, headers, _ = self.request('/videos/' + video, {'Range': 'bytes=-1'})
        self.assertEqual(status, 416)
        self.assertEqual(headers.get('Content-Range'), 'bytes */0')

    def test_missing_media_returns_http_404(self):
        self.assertEqual(self.request('/photos/' + self.name('jpg'))[0], 404)
        self.assertEqual(self.request('/videos/' + self.name('mp4'))[0], 404)

    def test_invalid_entries_are_hidden_and_not_served(self):
        target = Path(self.media.name) / 'private-fixture'
        target.write_bytes(b'fixture not in album')
        for kind, extension, folder in (
            ('photos', 'jpg', self.app.PHOTO_DIR),
            ('videos', 'mp4', self.app.VIDEO_DIR),
        ):
            with self.subTest(kind=kind):
                (folder / ('CCD_invalid.' + extension)).write_bytes(b'invalid name')
                link = self.name(extension, '000001')
                directory = self.name(extension, '000002')
                fifo = self.name(extension, '000003')
                (folder / link).symlink_to(target)
                (folder / directory).mkdir()
                os.mkfifo(folder / fifo)
                self.assertEqual(self.entries(kind), [])
                for name in (link, directory, fifo, 'CCD_invalid.' + extension):
                    status, _, body = self.request('/' + kind + '/' + name)
                    self.assertEqual(status, 404)
                    self.assertNotIn(b'fixture not in album', body)

    def test_current_recording_is_hidden(self):
        video = self.name('mp4')
        (self.app.VIDEO_DIR / video).write_bytes(b'recording fixture')
        self.app.RECORDING = {'name': video, 'started': 0}
        self.assertEqual(self.entries('videos'), [])
        self.assertEqual(self.request('/videos/' + video)[0], 404)

    def test_gallery_limit_preserves_older_files(self):
        names = [self.name('jpg', f'{i:06x}') for i in range(101)]
        for name in names:
            (self.app.PHOTO_DIR / name).write_bytes(b'fixture')
        self.assertEqual(self.entries('photos'), list(reversed(names[1:])))
        self.assertTrue((self.app.PHOTO_DIR / names[0]).is_file())

    def test_missing_gallery_directory_is_empty(self):
        self.app.PHOTO_DIR.rmdir()
        self.app.VIDEO_DIR.rmdir()
        self.assertEqual(self.entries('photos'), [])
        self.assertEqual(self.entries('videos'), [])


if __name__ == '__main__':
    unittest.main()

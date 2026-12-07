"""Die eigene Web-Oberflaeche ist seit 2026-12-05 stillgelegt.

Die Wurzel leitet auf Saganta Kalender, die alten Pfade der Oberflaeche gibt es
nicht mehr, und die API daneben bleibt, wie sie war (Home Assistant pollt sie).
"""
import os
import unittest

os.environ.setdefault('DATABASE_URL', 'sqlite:////tmp/kalender-unittest-oberflaeche.db')
os.environ.setdefault('KALENDER_PASSWORD', 'test-password')
os.environ.setdefault('SECRET_KEY', 'test-secret')

from fastapi.testclient import TestClient

from backend.main import app


class OberflaecheWeg(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_wurzel_leitet_auf_die_web_app(self):
        r = self.client.get('/', follow_redirects=False)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r.headers['location'], 'https://calendar.home.arpa/')

    def test_alte_dateien_gibt_es_nicht_mehr(self):
        for pfad in ('/js/app.js', '/css/style.css'):
            self.assertEqual(self.client.get(pfad).status_code, 404, pfad)

    def test_health_bleibt(self):
        self.assertEqual(self.client.get('/health').json(), {'status': 'ok'})


if __name__ == '__main__':
    unittest.main()

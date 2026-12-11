"""Contract, accounting and offline-source acceptance tests."""

import json
import threading
import unittest
from http.client import HTTPConnection
from zipfile import ZipFile

from review import core
from review.api import PAGE, create_server
from review.build import bundle
from review.distribution import ARCHIVE, contents

BASE = "2026-01-01T00:00:00Z,2026-01-06T00:00:00Z,10000,1,3.111111,1.1,5,6"
LOSS = "2026-02-01T00:00:00Z,2026-02-06T00:00:00Z,10000,1,-7,2,4,5"


def csv_bytes(*lines):
    return ("\n".join((core.HEADER, *lines)) + "\n").encode()


class Review(unittest.TestCase):
    def test_micro_usdc(self):
        r = core.audit(csv_bytes(BASE, LOSS))
        self.assertEqual(r["base"]["net"], "2.011111")
        self.assertEqual(r["base"]["trade_net"], "-6.988889")
        self.assertEqual(r["base"]["without_best_month"], "-10.000000")
        self.assertEqual(r["double_cost"]["net"], "-1.088889")
        self.assertEqual(r["base"]["winning_entries"], 1)

    def test_idle(self):
        r = core.audit(csv_bytes(BASE.replace("1,3.111111,1.1,5", "0,0,0,6")))
        self.assertEqual(r["base"]["entries"], 0)
        self.assertEqual(r["base"]["excess"], "0.000000")

    def test_malformed(self):
        for line in [
            "",
            "bad",
            BASE.replace("3.111111", "NaN"),
            BASE.replace("1.1,", "-1.1,"),
            BASE.replace("111111", "1111111"),
            BASE.replace("10000", "0"),
            BASE.replace("Z", ""),
            BASE.replace(",1,3", ",0,3"),
            BASE.replace("3.111111", "=2+4"),
        ]:
            with self.subTest(line=line), self.assertRaises(ValueError):
                core.parse(csv_bytes(line))

    def test_sequence(self):
        for rows in [
            (BASE, BASE),
            (LOSS, BASE),
            (BASE, LOSS.replace("10000", "10001")),
            (BASE, LOSS.replace("02-01", "01-05")),
        ]:
            with self.assertRaises(ValueError):
                core.parse(csv_bytes(*rows))

    def test_windows_csv(self):
        self.assertEqual(
            core.parse(csv_bytes(BASE)),
            core.parse(b"\xef\xbb\xbf" + csv_bytes(BASE).replace(b"\n", b"\r\n")),
        )

    def test_published_pack(self):
        expected = contents()
        with ZipFile(ARCHIVE) as archive:
            self.assertEqual(archive.namelist(), list(expected))
            for name, data in expected.items():
                self.assertEqual(archive.read(name), data)

    def test_reference(self):
        ref = core.verify()
        self.assertEqual(ref["base"]["entries"], 15)
        self.assertEqual(ref["base"]["excess"], "251.473721")
        self.assertEqual(ref["double_cost"]["excess"], "232.375199")
        self.assertEqual(PAGE.read_bytes(), bundle().encode())

    def test_decomposition(self):
        _, data = core.replay()
        for row in data:
            p = row["proof"]
            if p["terms"]:
                self.assertAlmostEqual(
                    row["score"], sum(p["terms"].values()) + p["bias"], places=9
                )
            else:
                self.assertFalse(row["flags"]["ridge"])


class LocalAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = create_server("127.0.0.1", 0)
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.thread.join(timeout=3)

    def request(self, method, path, data=None, mime="text/csv"):
        client = HTTPConnection("127.0.0.1", self.srv.server_port, timeout=5)
        try:
            client.request(method, path, body=data, headers={"Content-Type": mime})
            r = client.getresponse()
            return r.status, r.read()
        finally:
            client.close()

    def test_api(self):
        self.assertEqual(self.request("GET", "/")[1], PAGE.read_bytes())
        self.assertEqual(self.request("GET", "/healthz")[0], 200)
        self.assertEqual(self.request("GET", "/README.md")[0], 404)
        code, body = self.request(
            "POST", "/v1/review", (core.DEMO / "ridge.csv").read_bytes()
        )
        self.assertEqual(code, 200)
        self.assertEqual(
            json.loads(body), json.loads(self.request("GET", "/v1/reference")[1])
        )

    def test_validation(self):
        self.assertEqual(self.request("POST", "/v1/review", b"INVALID")[0], 422)
        self.assertEqual(
            self.request("POST", "/v1/review", b"INVALID", "application/json")[0], 415
        )
        with self.assertRaises(ValueError):
            core.parse(b"x" * (core.LIMIT + 1))
        client = HTTPConnection("127.0.0.1", self.srv.server_port, timeout=5)
        try:
            client.request(
                "POST",
                "/v1/review",
                b"",
                headers={
                    "Content-Type": "text/csv",
                    "Content-Length": str(core.LIMIT + 1),
                },
            )
            self.assertEqual(client.getresponse().status, 413)
        finally:
            client.close()

"""Unit tests for AFV Serializer helpers. Run: .venv/bin/python -m unittest -q test_units"""
import asyncio
import base64
import json
import os
import subprocess  # nosec B404: test helper runs a fixed local script
import time
import unittest

import jwt
from cryptography import x509

import afv_serializer as afv
from codec import AudioPath, pcm16_to_ulaw, ulaw_to_pcm16
from observability import Metrics, label_value
from outcome_store import MemoryOutcomeStore

HERE = os.path.dirname(os.path.abspath(__file__))


class Helpers(unittest.TestCase):
    def test_e164(self):
        self.assertEqual(afv.to_e164("09876543210", "91"), "+919876543210")
        self.assertEqual(afv.to_e164("+919876543210", "91"), "+919876543210")
        self.assertEqual(afv.to_e164("919876543210", "91"), "+919876543210")
        self.assertEqual(afv.to_e164("tel:+14155550100", "91"), "+14155550100")
        self.assertEqual(afv.to_e164("sip:+918012345678@x.example.com", "91"), "+918012345678")
        self.assertEqual(afv.to_e164("", "91"), "")
        self.assertEqual(afv.to_e164("anonymous", "91"), "")

    def test_safe_id_blocks_traversal_and_injection(self):
        self.assertEqual(afv.safe_id("../../etc/passwd"), "....etcpasswd")
        self.assertEqual(afv.safe_id("abc\ndef"), "abcdef")
        self.assertEqual(afv.safe_id(None, "dflt"), "dflt")
        self.assertEqual(len(afv.safe_id("a" * 500)), 64)

    def test_mask(self):
        self.assertEqual(afv.mask_number("+919876543210", True), "+91******3210")
        self.assertEqual(afv.mask_number("+919876543210", False), "+919876543210")
        self.assertEqual(afv.mask_number("", True), "")

    def test_parse_frame(self):
        self.assertEqual(afv.parse_frame('{"event":"x"}'), {"event": "x"})
        for bad in ("nope", "[1,2]", "3"):
            with self.assertRaises(afv.FRAME_ERRORS):
                afv.parse_frame(bad)


class Jwt(unittest.TestCase):
    def test_claims(self):
        subprocess.run(["./make_dev_keys.sh"], cwd=HERE, check=True, capture_output=True)  # nosec B603
        os.environ.update({"AFV_URL": "ws://x", "AFV_ORG_ID": "00DSF000001lfqD", "AFV_CLIENT_ID": "t",
                           "AFV_PRIVATE_KEY_PATH": os.path.join(HERE, "keys/dev-private.pem")})
        cfg = afv.Config()
        cfg.validate()
        token = afv.mint_jwt(cfg)
        with open(os.path.join(HERE, "keys/dev-public.crt"), "rb") as fh:
            pub = x509.load_pem_x509_certificate(fh.read()).public_key()
        claims = jwt.decode(token, pub, algorithms=["RS256"])
        now = time.time()
        self.assertEqual(claims["iss"], "00DSF000001lfqD")
        self.assertNotIn("sub", claims)
        self.assertLess(claims["iat"], now)               # no clock-skew allowance at Salesforce
        self.assertLessEqual(claims["exp"] - now, 181)


class SipUui(unittest.TestCase):
    def test_uui_hex_json_and_claims(self):
        subprocess.run(["./make_dev_keys.sh"], cwd=HERE, check=True, capture_output=True)  # nosec B603
        os.environ.update({"AFV_URL": "wss://acme.my.salesforce-scrt.com/voice-bot/ws/v1/session",
                           "AFV_ORG_ID": "00DSF000001lfqD", "AFV_CLIENT_ID": "t", "AFV_SUB": "",
                           "AFV_PRIVATE_KEY_PATH": os.path.join(HERE, "keys/dev-private.pem")})
        cfg = afv.Config()
        cfg.validate()
        body = json.loads(bytes.fromhex(afv.build_uui(cfg)))
        self.assertEqual(set(body), {"orgId", "scrt2Domain", "token"})   # field is "token", not "jwt"
        self.assertEqual(body["scrt2Domain"], "acme.my.salesforce-scrt.com")
        with open(os.path.join(HERE, "keys/dev-public.crt"), "rb") as fh:
            pub = x509.load_pem_x509_certificate(fh.read()).public_key()
        claims = jwt.decode(body["token"], pub, algorithms=["RS256"])
        self.assertEqual(claims["iss"], "00DSF000001lfqD")
        self.assertLessEqual(claims["exp"] - time.time(), cfg.sip_jwt_ttl + 1)


class HandoffHeaders(unittest.TestCase):
    def test_context_headers_encoded_and_limited(self):
        outcome = {"voiceSessionId": "b690-88", "asaVoiceCallId": "0LQxx0000000001", "status": "HANDOFF",
                   "statusReason": "REASON_CALL_ESCALATED", "traceId": "t1",
                   "callContextData": {"exotelCallSid": "dup", "Case Id": "500&x=1\r\nInjected: y",
                                       **{f"k{i}": "v" for i in range(20)}, "big": "z" * 900}}
        params = afv.build_handoff_params(outcome, "CA1")
        pairs = params.split("&")
        self.assertLessEqual(len(pairs), afv.HANDOFF_MAX_HEADERS)
        self.assertLessEqual(len(params), afv.HANDOFF_MAX_TOTAL_BYTES)
        names = [p.split("=", 1)[0] for p in pairs]
        self.assertEqual(names[:6], ["X-AFV-CallSid", "X-AFV-Session", "X-AFV-VoiceCallId", "X-AFV-Status",
                                     "X-AFV-Reason", "X-AFV-TraceId"])
        self.assertIn("X-AFV-Ctx-Case-Id=500%26x%3D1%0D%0AInjected%3A%20y", pairs)  # no raw & = CR LF
        self.assertNotIn("X-AFV-Ctx-exotelCallSid", names)
        self.assertFalse(any("big" in n for n in names))  # >800 B header dropped
        for n in names:
            self.assertRegex(n, r"^[A-Za-z0-9-]+$")


class PassthruRouting(unittest.TestCase):
    """Who gets the caller after the bot: 200 -> Connect applet (human), 302 -> Hangup."""

    def test_routes(self):
        r = afv.route_for
        self.assertEqual(r({"result": "handoff", "status": "HANDOFF"}), (200, "handoff"))
        self.assertEqual(r({"result": "ended", "status": "ENDED"}), (302, "ended"))
        self.assertEqual(r({"result": "ended", "status": "TERMINATED"}), (302, "ended"))
        self.assertEqual(r({"result": "caller_hangup"}), (302, "caller_hangup"))
        for reason in ("AFV_HANDSHAKE_HTTP_401", "AFV_NO_INITIATE_RESPONSE", "REASON_INTERNAL_ERROR",
                       "AFV_CLOSED_1011", "SETUP_TIMEOUT"):
            self.assertEqual(r({"result": "error", "statusReason": reason}), (200, "bot_failure"), reason)
            self.assertEqual(r({"result": "error", "statusReason": reason}, "hangup"), (302, "bot_failure"))
        self.assertEqual(r({}), (200, "bot_failure"))  # bot never reached the bridge
        self.assertEqual(r({}, "hangup"), (302, "bot_failure"))
        for reason in afv.NO_FAILOVER_REASONS:  # rejected on purpose: never to a human
            self.assertEqual(r({"result": "error", "statusReason": reason}), (302, "rejected"))

    def test_failure_headers(self):
        params = afv.build_handoff_params({"result": "error", "statusReason": "AFV_HANDSHAKE_HTTP_401"}, "CA9")
        self.assertIn("X-AFV-Status=BOT_FAILED", params)
        self.assertIn("X-AFV-Reason=AFV_HANDSHAKE_HTTP_401", params)
        params = afv.build_handoff_params({"result": "handoff", "status": "HANDOFF"}, "CA9")
        self.assertIn("X-AFV-Status=HANDOFF", params)


class ExotelWireTypes(unittest.TestCase):
    """Exotel decodes bot frames into Go structs whose fields are all strings; a number ends the stream."""

    def test_player_sends_strings_only(self):
        sent = []

        class FakeCall:
            stream_sid = "s1"
            stats = {"agent_bytes_to_exotel": 0}
            seq = 0

            def next_exo_seq(self):
                self.seq += 1
                return str(self.seq)

            def on_agent_audio_out(self, data):
                pass

            async def exotel_send(self, msg):
                sent.append(msg)

        async def go():
            p = afv.ExotelPlayer(FakeCall(), 24000, 100)
            await p.add(b"\x00" * 9600)
            await p.flush()
        asyncio.run(go())
        self.assertGreaterEqual(len(sent), 2)
        for m in sent:
            self.assertIsInstance(m["sequence_number"], str)
            for k in ("chunk", "timestamp", "payload"):
                self.assertIsInstance(m["media"][k], str)
            n = len(base64.b64decode(m["media"]["payload"]))
            self.assertEqual(n % 320, 0)
            self.assertGreaterEqual(n, 3200)


class PlayerLatency(unittest.TestCase):
    def test_frame_end_sent_immediately_and_chunks_legal(self):
        """A Salesforce frame is forwarded in full at once (no tail wait) and every piece is Exotel-legal."""
        sent = []

        class FakeCall:
            stream_sid, stats, seq = "s1", {"agent_bytes_to_exotel": 0}, 0

            def next_exo_seq(self):
                self.seq += 1
                return str(self.seq)

            def on_agent_audio_out(self, data):
                pass

            async def exotel_send(self, msg):
                sent.append(len(base64.b64decode(msg["media"]["payload"])))

        async def go():
            p = afv.ExotelPlayer(FakeCall(), 24000, 100, tail_flush_ms=50)
            for n in (28742, 6400, 4960, 3520, 9920, 3200):
                sent.clear()
                await p.add(b"\x00" * n)
                self.assertEqual(sum(sent), n // 320 * 320)          # all whole blocks out now
                for size in sent:
                    self.assertEqual(size % 320, 0)
                    self.assertGreaterEqual(size, 3200)
                    self.assertLessEqual(size, 100_000)
                p.clear()
        asyncio.run(go())


class Codec(unittest.TestCase):
    def test_ulaw_roundtrip_close(self):
        pcm = b"".join(int(v).to_bytes(2, "little", signed=True) for v in (0, 100, -100, 8000, -8000, 32000))
        back = ulaw_to_pcm16(pcm16_to_ulaw(pcm))
        for a, b in zip(range(0, len(pcm), 2), range(0, len(back), 2)):
            x = int.from_bytes(pcm[a:a + 2], "little", signed=True)
            y = int.from_bytes(back[b:b + 2], "little", signed=True)
            self.assertLessEqual(abs(x - y), max(16, abs(x) // 16))

    def test_auto(self):
        self.assertTrue(AudioPath(24000, "auto").passthrough)
        self.assertEqual(AudioPath(8000, "auto").afv_format, {"encoding": "audio/x-mulaw", "sampleRate": "8000"})
        p16 = AudioPath(16000, "auto")
        self.assertTrue(p16.passthrough)
        self.assertEqual(p16.afv_format, {"encoding": "pcm16", "sampleRate": "16000"})
        self.assertEqual(AudioPath(8000, "passthrough").afv_format, {"encoding": "pcm16", "sampleRate": "8000"})
        with self.assertRaises(ValueError):
            AudioPath(44100, "auto")
        with self.assertRaises(ValueError):
            AudioPath(8000, "pcm16")


class Observability(unittest.TestCase):
    def test_label_cardinality_guard(self):
        self.assertEqual(label_value("REASON_CALL_ESCALATED"), "REASON_CALL_ESCALATED")
        self.assertEqual(label_value('bad"label\n'), "other")
        self.assertEqual(label_value("x" * 100), "other")
        m = Metrics()
        m.inc("afv_events_total", direction="afv_to_exotel", event='evil"}\n')
        self.assertIn('event="other"', m.render())


class Store(unittest.TestCase):
    def test_ttl_and_cap(self):
        async def go():
            s = MemoryOutcomeStore(ttl=3600, max_items=3)
            for i in range(5):
                await s.put(f"c{i}", {"result": "ended"})
            self.assertIsNone(await s.get("c0"))
            self.assertEqual((await s.get("c4"))["result"], "ended")
            self.assertEqual(len(s.items), 3)
            s2 = MemoryOutcomeStore(ttl=0, max_items=10)
            await s2.put("a", {"result": "handoff"})
            await asyncio.sleep(0.01)
            self.assertIsNone(await s2.get("a"))
        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()

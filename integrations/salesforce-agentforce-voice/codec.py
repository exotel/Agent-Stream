"""Audio helpers for AFV Serializer.

Exotel Voicebot audio: raw PCM, signed 16-bit little-endian, mono (8/16/24 kHz).
AFV audio:             "pcm16" at 24 kHz mono, or "audio/x-mulaw" (G.711 u-law) at 8 kHz mono.

Supported pairs (no resampling, by design):
  Exotel 24000 Hz PCM  <->  AFV pcm16 24000   : passthrough (bytes unchanged)
  Exotel  8000 Hz PCM  <->  AFV u-law  8000   : G.711 u-law encode/decode
AFV_ENCODING=auto picks the pair from the Voicebot URL's ?sample-rate= per call.
"""
import struct
import sys
from array import array

_BIAS = 0x84
_CLIP = 32635


def _lin2ulaw(sample: int) -> int:
    sign = 0x80 if sample < 0 else 0
    if sample < 0:
        sample = -sample
    if sample > _CLIP:
        sample = _CLIP
    sample += _BIAS
    exponent = max(((sample >> 7) & 0xFF).bit_length() - 1, 0)
    mantissa = (sample >> (exponent + 3)) & 0x0F
    return ~(sign | (exponent << 4) | mantissa) & 0xFF


def _ulaw2lin(u: int) -> int:
    u = ~u & 0xFF
    sign = u & 0x80
    exponent = (u >> 4) & 0x07
    mantissa = u & 0x0F
    sample = (((mantissa << 3) + _BIAS) << exponent) - _BIAS
    return -sample if sign else sample


# 64K-entry encode table indexed by the unsigned 16-bit view of the sample.
_ENC = bytes(_lin2ulaw(i if i < 32768 else i - 65536) for i in range(65536))
_DEC = [struct.pack("<h", _ulaw2lin(u)) for u in range(256)]


def pcm16_to_ulaw(pcm: bytes) -> bytes:
    if len(pcm) % 2:
        pcm = pcm[:-1]
    samples = array("H")
    samples.frombytes(pcm)
    if sys.byteorder == "big":
        samples.byteswap()
    return bytes(map(_ENC.__getitem__, samples))


def ulaw_to_pcm16(ulaw: bytes) -> bytes:
    return b"".join(map(_DEC.__getitem__, ulaw))


EXOTEL_RATES = (8000, 16000, 24000)  # Voicebot applet ?sample-rate= values (PCM16 LE mono)
AUTO_BY_RATE = {24000: "pcm16", 16000: "pcm16", 8000: "audio/x-mulaw"}

AFV_FORMATS = {
    "pcm16": {"encoding": "pcm16", "sampleRate": "24000"},
    "audio/x-mulaw": {"encoding": "audio/x-mulaw", "sampleRate": "8000"},
}


class AudioPath:
    """Converts audio between one Exotel stream and one AFV session. No resampling, ever.

    auto: 24000 -> pcm16 24000 (passthrough), 16000 -> pcm16 16000 (passthrough, relayed as-is;
    the bot endpoint must accept it), 8000 -> u-law 8000 (G.711 encode/decode).
    passthrough: PCM16 at the Exotel rate for every rate (8000 included).
    """

    def __init__(self, exotel_rate: int, afv_encoding: str):
        afv_encoding = afv_encoding.lower()
        if afv_encoding in ("auto", "passthrough"):
            if exotel_rate not in EXOTEL_RATES:
                raise ValueError(f"Exotel sample rate {exotel_rate} is not supported; "
                                 f"use ?sample-rate=24000, 16000 or 8000")
            afv_encoding = "pcm16" if afv_encoding == "passthrough" else AUTO_BY_RATE[exotel_rate]
            afv_format = ({"encoding": "pcm16", "sampleRate": str(exotel_rate)} if afv_encoding == "pcm16"
                          else dict(AFV_FORMATS[afv_encoding]))
        elif afv_encoding in AFV_FORMATS:
            afv_format = dict(AFV_FORMATS[afv_encoding])
            if exotel_rate != int(afv_format["sampleRate"]):
                raise ValueError(
                    f"Exotel sample rate {exotel_rate} does not match AFV {afv_encoding} @ "
                    f"{afv_format['sampleRate']}; use ?sample-rate={afv_format['sampleRate']} on the Voicebot URL")
        else:
            raise ValueError(f"unsupported AFV encoding {afv_encoding!r}")
        self.exotel_rate = exotel_rate
        self.afv_encoding = afv_encoding
        self.afv_format = afv_format
        self.passthrough = afv_encoding == "pcm16"
        self.afv_bytes_per_sec = exotel_rate * (2 if self.passthrough else 1)

    def to_afv(self, exotel_pcm: bytes) -> bytes:
        return exotel_pcm if self.passthrough else pcm16_to_ulaw(exotel_pcm)

    def to_exotel(self, afv_audio: bytes) -> bytes:
        return afv_audio if self.passthrough else ulaw_to_pcm16(afv_audio)

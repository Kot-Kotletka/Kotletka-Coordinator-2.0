#!/usr/bin/env python3
"""Exact Watchman DeviceID and seven-channel generator.

The routines in this module are direct, testable translations of the audited
Valve nRF52840 application:

* ``0x291A4`` converts raw nRF ``DEVICEADDR`` words to the five-byte
  Watchman ID used in the USB serial number and over the air;
* ``0x291FC`` is the 32-bit LFSR;
* ``0x295B4`` derives and shuffles the seven 1 MHz radio channels.
* ``0x29972`` clears the low three bits of the displayed ID's first byte
  before the ID is stored in the air-host state and passed to ``0x295B4``.

The 560-entry conversion table is embedded so a packaged coordinator does not
need the original firmware image at run time.
"""

from __future__ import annotations

import base64
import hashlib
import struct
import zlib
from dataclasses import dataclass


CHANNEL_MIN = 2
CHANNEL_MAX = 80
CHANNEL_COUNT = 7
CHANNEL_BUCKET_WIDTH = 11
# The nRF radio accepts values through 80, but Valve's seven 11-channel
# buckets are 2..12, 13..23, ..., 68..78.  The minimum-spacing correction
# cannot push a bucket beyond its original upper edge, so 79 and 80 are not
# emitted by the audited generator.
GENERATED_CHANNEL_MAX = CHANNEL_MIN + CHANNEL_COUNT * CHANNEL_BUCKET_WIDTH - 1
LOOKUP_COUNT = 560
RADIO_FIRST_BYTE_MASK = 0xF8
LOOKUP_SHA256 = "44b01dd0363aa1fd56f97c6918fa972e61e604e63732be18021833270f67cff4"

_LOOKUP_B85 = (
    "c-jTQQD_=x007{JfH&wx6NE*3S6wEH47NsViI?V&WjN+WOB^edmKCbKO*0zYxhv^O-NU%<t|8W2XrXp7@gcCXH`8{^(h#P9dVjWB"
    "FQYHQ!pQA!jAN2|wJe79Vc!Q#tSN1>5dx7Tlmmb)lNza$N-yfwd;83kdCdHtIc(O=R?DEJ-Pi4F_P6_ue$oo8-&iFpwu0A91LlEq"
    "Hr|%9>9(e=Z8L0XyJ*kaSM1QfY2UGv2h#_8C<i4{S*k=)^avfK&(l-%mvoL^q${*Wi-(j$RtM$qJ4%i|=WQo`gBgT_Xb=zLH)man"
    "3%^AUd4}K+9x}PTZrMHSR@^za`Zj(?e%Eyv9##+Ahv{M0Fyl#k@}6g&l2`Y>@^+61KFKHh6ko|#@nPSNk3PyB^^OEagb|b9;wKp|"
    "<70vh&s<@CVO}!dj?Rvv(fVk6lspEG$zxtH0%9NmcrXnvgB*ZB1ysNla0lq)p5q{RHMkZ`eP9V42}MIvNDiqX6l#B%`G`D$PJol}"
    "q<*qz!Zcx-a89@;#0eri5T?S;upG{Yb72_9Vf-=kiF68{QcuyR!Rh!J{fu!&IxC+wf0{Z+pJyX{Bp=y~;K)v-6Ujsuqiazu3NPRb"
    "DK^dCW1p}!_SI+jb0XFgC*tO~BQD0J_-uSB4kq)H)yekci^<v-#6@%wOpQ;;Q$&JEfJ8Wf5+fYTUE~rR&sDh^_XpSD3~rAD$@S!3"
    "lKqO{J$#Utd4-3(V|si#CM1L_0u)q17yc87R3Md2QE6Y=pXSm~ToaL)lFCw7>X)y|P}Z-hGscWEOJ^=+Dj6d~Ul*^V>%r{%*-P0T"
    "<u%2k$jXeueJ9K{=gK!KH_#2?X3s6lE$J4M6LRUCo_m=SZ$G*Xz9;6%d3oNRr}Do1SU#BVSx^@60=;;A(NwS$>;<tP7czyJCA9SG"
    "68(ea4!Q$>WQ(z4vWSXXMWfg)O3QFrTi#w~?k4Zb_s~81e)2y0iT;@`#Y*uKU(!qR1NeY=C_iLYrdQC4f0bFym0?*eYvo26R8o~r"
    "g@SGf;5ZDy2u#5=RNx$3fQ#?}RN*>&0+}_qw)4oXM%A)<0QI8*6h$JsimssynnO2H4PlgAFRdHv%x~y%?Q!F=tx8qLtEs9~Emyay"
    "e^pIS$XajBTyxg^HK``oOxgj>tNFE{#%iJlHFiVYc(&2m(0(VLN>A}qww|i5)OYKhdbd8d2{whzu|L_Z*cQLFvPJ75UDQ`~O%LEW"
    "zKqjY#4^5y=Wzjto)O#Hc4wPx*c+|}YT$-*hiM8;*u>5KCj49Z$I)`PnAT_uv;wWKTXM_1JFx5A9p804SDwe(e7n`&YX=O@5RI&{"
    "XcUcIqhru7_!m+~>Ci77|GK-rZm1jYUhc|W*xl=j`|>{A{~x8dD%="
)


def _load_lookup_table() -> tuple[int, ...]:
    raw = zlib.decompress(base64.b85decode(_LOOKUP_B85.encode("ascii")))
    if len(raw) != LOOKUP_COUNT * 2:
        raise RuntimeError("embedded Watchman conversion table has the wrong size")
    if hashlib.sha256(raw).hexdigest() != LOOKUP_SHA256:
        raise RuntimeError("embedded Watchman conversion table failed SHA-256")
    return struct.unpack(f"<{LOOKUP_COUNT}H", raw)


WATCHMAN_SUFFIX_TABLE = _load_lookup_table()


def _parse_watchman_id(value: int | str | bytes) -> int:
    if isinstance(value, int):
        result = value
    elif isinstance(value, bytes):
        if len(value) != 5:
            raise ValueError("Watchman ID bytes must contain exactly five bytes")
        result = int.from_bytes(value, "big")
    else:
        text = value.strip().upper().replace("0X", "").replace(":", "")
        if len(text) != 10:
            raise ValueError("Watchman ID must contain exactly 10 hexadecimal digits")
        result = int(text, 16)
    if not 0 <= result < (1 << 40):
        raise ValueError("Watchman ID must be an unsigned 40-bit value")
    return result


def format_watchman_id(value: int | str | bytes) -> str:
    return f"{_parse_watchman_id(value):010X}"


def lookup_index(raw_low: int) -> int:
    """Return the conversion-table index selected by DEVICEADDR[0]."""
    if not 0 <= raw_low <= 0xFFFFFFFF:
        raise ValueError("raw_low must be an unsigned 32-bit value")
    return ((raw_low & 0xFFFF) * 0x230) >> 16


def raw_to_watchman_id(raw_low: int, raw_high: int) -> int:
    """Translate the two physical/raw DEVICEADDR words exactly like firmware."""
    if not 0 <= raw_low <= 0xFFFFFFFF or not 0 <= raw_high <= 0xFFFFFFFF:
        raise ValueError("raw DEVICEADDR words must be unsigned 32-bit values")
    prefix = ((raw_low >> 16) | ((raw_high & 0xFFFF) << 16)) & 0x00CFFFFF
    return (prefix << 16) | WATCHMAN_SUFFIX_TABLE[lookup_index(raw_low)]


def lfsr_step(state: int) -> int:
    """Valve's right-shifting 32-bit LFSR (polynomial ``0xD0000001``)."""
    state &= 0xFFFFFFFF
    return ((state >> 1) ^ (0xD0000001 if state & 1 else 0)) & 0xFFFFFFFF


def radio_id_from_watchman_id(value: int | str | bytes) -> int:
    """Return the five-byte identity actually used by ``air_host_init``.

    The USB serial exposes all 40 generated bits, but the dongle clears the
    low three bits of the first (most significant) byte before storing the
    radio identity and before calling the seven-channel generator.  This is
    the ``BIC r0, #7`` at firmware address ``0x29972``.
    """
    watchman_id = _parse_watchman_id(value)
    first_byte = ((watchman_id >> 32) & 0xFF) & RADIO_FIRST_BYTE_MASK
    return (first_byte << 32) | (watchman_id & 0xFFFFFFFF)


def channels_from_radio_id(value: int | str | bytes) -> tuple[int, ...]:
    """Run the exact generator on an already-masked five-byte radio ID."""
    identity = _parse_watchman_id(value).to_bytes(5, "big")
    state = int.from_bytes(identity[1:5], "big") ^ identity[0]
    if state == 0:
        state = 1

    channels: list[int] = []
    for bucket in range(CHANNEL_COUNT):
        state = lfsr_step(state)
        channels.append(
            (state % CHANNEL_BUCKET_WIDTH)
            + (bucket * CHANNEL_BUCKET_WIDTH)
            + CHANNEL_MIN
        )
        for _ in range(3):
            state = lfsr_step(state)

    # The firmware first guarantees at least 5 MHz between the ordered bucket
    # picks, clamps the final bucket to channel 80, and only then shuffles.
    for index in range(1, CHANNEL_COUNT):
        difference = (channels[index] - channels[index - 1]) & 0xFF
        if difference < 5:
            channels[index] = (channels[index] + 5 - difference) & 0xFF
    channels[-1] = min(channels[-1], CHANNEL_MAX)

    # Exact firmware loop: Fisher-Yates iterations 6, 5, 4, 3, 2.  Index 1
    # is deliberately not processed.
    for index in range(CHANNEL_COUNT - 1, 1, -1):
        state = lfsr_step(state)
        other = state % (index + 1)
        channels[index], channels[other] = channels[other], channels[index]
        for _ in range(3):
            state = lfsr_step(state)

    return tuple(channels)


def channels_from_watchman_id(value: int | str | bytes) -> tuple[int, ...]:
    """Generate the seven RADIO.FREQUENCY values from a USB Watchman ID."""
    return channels_from_radio_id(radio_id_from_watchman_id(value))


def raw_low_interval_for_index(index: int) -> tuple[int, int]:
    """Return all 16-bit values that map to a given suffix-table index."""
    if not 0 <= index < LOOKUP_COUNT:
        raise ValueError(f"lookup index must be in 0..{LOOKUP_COUNT - 1}")
    start = (index * 65536 + LOOKUP_COUNT - 1) // LOOKUP_COUNT
    end = (((index + 1) * 65536 + LOOKUP_COUNT - 1) // LOOKUP_COUNT) - 1
    return start, min(end, 0xFFFF)


def closest_raw_low_for_index(physical_low: int, index: int) -> int:
    """Change only DEVICEADDR[0]'s low 16 bits, by the smallest amount."""
    start, end = raw_low_interval_for_index(index)
    original = physical_low & 0xFFFF
    selected = min(max(original, start), end)
    return (physical_low & 0xFFFF0000) | selected


@dataclass(frozen=True)
class IdentityCandidate:
    table_index: int
    raw_low: int
    raw_high: int
    watchman_id: int
    channels: tuple[int, ...]

    @property
    def watchman_id_text(self) -> str:
        return format_watchman_id(self.watchman_id)


def identity_candidates(physical_low: int, physical_high: int) -> tuple[IdentityCandidate, ...]:
    """Build all 560 conservative identities for one physical nRF52840.

    Only the low 16 bits of DEVICEADDR[0] vary.  Consequently the recognizable
    six-digit Watchman prefix stays unchanged while the frequency plan gains
    560 deterministic candidates.
    """
    candidates = []
    for index in range(LOOKUP_COUNT):
        raw_low = closest_raw_low_for_index(physical_low, index)
        watchman_id = raw_to_watchman_id(raw_low, physical_high)
        candidates.append(
            IdentityCandidate(
                table_index=index,
                raw_low=raw_low,
                raw_high=physical_high,
                watchman_id=watchman_id,
                channels=channels_from_watchman_id(watchman_id),
            )
        )
    return tuple(candidates)

"""Pure numeric compatibility for SQLite 3.53 default JSON1 scalar keys.

Port of public-domain SQLite version-3.53.0 src/util.c powerOfTen,
convertDecimalToFp, sqlite3AtoF, sqlite3FpDecode and src/printf.c %!.17g.
https://github.com/sqlite/sqlite/blob/version-3.53.0/src/util.c
This is deliberately not Python's shortest-roundtrip formatting. No database
engine is loaded. Older SQLite 15-digit keys require separately owned migration
compatibility; this module must not guess a historical connection version.
"""
from __future__ import annotations

import math

import struct

_M64 = (1 << 64) - 1
_M32 = (1 << 32) - 1
_THRESHOLD = (_M64 - 9) // 10
_BASE = (
    0x8000000000000000, 0xa000000000000000, 0xc800000000000000, 0xfa00000000000000,
    0x9c40000000000000, 0xc350000000000000, 0xf424000000000000, 0x9896800000000000,
    0xbebc200000000000, 0xee6b280000000000, 0x9502f90000000000, 0xba43b74000000000,
    0xe8d4a51000000000, 0x9184e72a00000000, 0xb5e620f480000000, 0xe35fa931a0000000,
    0x8e1bc9bf04000000, 0xb1a2bc2ec5000000, 0xde0b6b3a76400000, 0x8ac7230489e80000,
    0xad78ebc5ac620000, 0xd8d726b7177a8000, 0x878678326eac9000, 0xa968163f0a57b400,
    0xd3c21bcecceda100, 0x84595161401484a0, 0xa56fa5b99019a5c8,
)
_SCALE = (
    0x8049a4ac0c5811ae, 0xcf42894a5dce35ea, 0xa76c582338ed2621, 0x873e4f75e2224e68,
    0xda7f5bf590966848, 0xb080392cc4349dec, 0x8e938662882af53e, 0xe65829b3046b0afa,
    0xba121a4650e4ddeb, 0x964e858c91ba2655, 0xf2d56790ab41c2a2, 0xc428d05aa4751e4c,
    0x9e74d1b791e07e48, 0xcccccccccccccccc, 0xcecb8f27f4200f3a, 0xa70c3c40a64e6c51,
    0x86f0ac99b4e8dafd, 0xda01ee641a708de9, 0xb01ae745b101e9e4, 0x8e41ade9fbebc27d,
    0xe5d3ef282a242e81, 0xb9a74a0637ce2ee1, 0x95f83d0a1fb69cd9, 0xf24a01a73cf2dccf,
    0xc3b8358109e84f07, 0x9e19db92b4e31ba9,
)
_LOW = (
    0x205b896d, 0x52064cad, 0xaf2af2b8, 0x5a7744a7, 0xaf39a475, 0xbd8d794e,
    0x547eb47b, 0x0cb4a5a3, 0x92f34d62, 0x3a6a07f9, 0xfae27299, 0xaa97e14c,
    0x775ea265, 0xcccccccc, 0x00000000, 0x999090b6, 0x69a028bb, 0xe80e6f48,
    0x5ec05dd0, 0x14588f14, 0x8f1668c9, 0x6d953e2c, 0x4abdaf10, 0xbc633b39,
    0x0a862f81, 0x6c07a2c2,
)


def _power(p: int) -> tuple[int, int]:
    if 0 <= p < 27:
        return _BASE[p], 0
    if p == -1:
        return _SCALE[13], _LOW[13]
    g, n = divmod(p, 27)
    high, low = _SCALE[g+13], _LOW[g+13]
    if n == 0:
        return high, low
    q = high * _BASE[n] + ((low * _BASE[n]) >> 32)
    high, low = q >> 64, (q >> 32) & _M32
    if not high & (1 << 63):
        high = (high << 1) | (low >> 31)
        low = ((low << 1) | 1) & _M32
    return high, low


def _binary(d: int, p: int) -> float:
    if p < -348:
        return 0.0
    if p > 347:
        return math.inf
    bits = d.bit_length()
    lp = (p * 108853) >> 15
    exponent = 53 - bits - lp
    if exponent > 1074:
        if exponent >= 1130:
            return 0.0
        exponent = 1074
    shift = -(exponent - (64-bits) + lp + 3)
    high, low = _power(p)
    if low:
        high, low = (high+1) & _M64, (~low) & _M32
    x = d << (64-bits)
    product = x * high
    hi, mid1 = product >> 64, (product & _M64) >> 32
    sticky = 1
    if hi & ((1 << shift)-1) == 0:
        mid2 = ((x * (low << 32)) >> 96) & _M32
        sticky = int(((mid1-mid2) & _M32) > 1)
        hi = (hi - int(mid1 < mid2)) & _M64
    u = (hi >> shift) | sticky
    if u >= (1 << 55)-2:
        u = (u >> 1) | (u & 1)
        exponent -= 1
    mantissa = (u + 1 + ((u >> 2) & 1)) >> 2
    if exponent <= -972:
        return math.inf
    if mantissa & (1 << 52):
        mantissa = (mantissa & ~(1 << 52)) | ((1075-exponent) << 52)
    return struct.unpack('>d', struct.pack('>Q', mantissa))[0]


def json_number(token: str) -> int | float:
    """A validated strict JSON number token, with JSON1's int64/REAL typing."""
    if '.' not in token and 'e' not in token.lower():
        # Avoid Python's process-wide integer string length cap on valid JSON.
        if len(token.lstrip('-')) <= 19:
            integer = int(token)
            if -(1 << 63) <= integer < (1 << 63):
                return integer
    negative = token.startswith('-')
    text = token[1:] if negative else token
    number, _, exp = text.lower().partition('e')
    integer_part, _, fraction = number.partition('.')
    mantissa, power = 0, 0
    for digit in integer_part:
        if mantissa >= _THRESHOLD:
            power += 1
        else:
            mantissa = mantissa*10 + int(digit)
    for digit in fraction:
        if mantissa < _THRESHOLD:
            mantissa = mantissa*10 + int(digit)
            power -= 1
    if exp:
        exponent, sign = 0, -1 if exp.startswith('-') else 1
        for digit in exp.lstrip('+-'):
            exponent = exponent*10 + int(digit) if exponent < 10000 else 10000
        power += sign*exponent
    value = _binary(mantissa, power) if mantissa else 0.0
    return -value if negative else value


def _digits(value: float) -> tuple[str, int, str]:
    if value == 0:
        return '0', 1, ''
    sign, value = ('-' if value < 0 else ''), abs(value)
    if math.isinf(value):
        return 'Inf', 0, sign
    if math.isnan(value):
        raise ValueError('JSON1 NaN must be decoded as NULL')
    bits = struct.unpack('>Q', struct.pack('>d', value))[0]
    exponent, bits = (bits >> 52) & 2047, bits & ((1 << 52)-1)
    if exponent == 0:
        shift = 64-bits.bit_length()
        bits <<= shift
        exponent = -1074-shift
    else:
        bits = (bits << 11) | (1 << 63)
        exponent -= 1086
    power = 17 - (((exponent+63)*78913) >> 18)
    high = (bits * _power(power)[0]) >> 64
    high >>= -(exponent + ((power*108853) >> 15) + 2)
    number = (high + ((high << 1) & 2)) >> 1
    text = str(number)
    size, exp = len(text), -power
    point, keep = len(text)+exp, 17
    if keep < size:
        if text[14:16] == '99':
            j = 14
            while j > 0 and text[j-1] == '9':
                j -= 1
            candidate = int(text[:j])+1 if j else 1
            if value == _binary(candidate, exp+size-j):
                keep = j+1
        elif point >= size or text[13:16] == '000':
            j = 13
            while text[j-1] == '0':
                j -= 1
            if value == _binary(int(text[:j]), exp+size-j):
                keep = j+1
        if text[keep] >= '5':
            text = str(int(text[:keep])+1)
            if len(text) > keep:
                point += 1
        else:
            text = text[:keep]
    return text.rstrip('0'), point, sign


def real_text(value: float) -> str:
    """SQLite 3.53 default REAL concatenation spelling, including negative zero."""
    digits, point, sign = _digits(value)
    if digits == 'Inf':
        return sign+digits
    exponent = point-1
    if exponent < -4 or exponent >= 17:
        return sign + digits[0] + '.' + (digits[1:] or '0') + 'e' + ('+' if exponent >= 0 else '-') + str(abs(exponent)).zfill(2)
    if point <= 0:
        return sign+'0.'+'0'*(-point)+digits
    if point >= len(digits):
        return sign+digits+'0'*(point-len(digits))+'.0'
    return sign+digits[:point]+'.'+digits[point:]

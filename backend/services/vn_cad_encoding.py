"""Utilities for Vietnamese legacy CAD encodings (TCVN3, VNI) and CAD symbol escapes.

Ensures drawings authored with .VnTime/.VnArial (TCVN3), VNI-Times (VNI-Windows),
or .shx fonts (%%C, %%P, %%D) decode accurately to Unicode during AI planning and
write back with native encoding and symbols intact.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

# Standard TCVN3 (ABC) -> Unicode mapping
_TCVN3_CHARS = (
    "µ¸¶·¹¨»¾¼½Æ©ÇÊÈÉË®ÌÐÎÏÑªÒÕÓÔÖ×ÝØÜÞßáãâä«åèæçé¬êíëìîïóñòôõ÷öøùúûüþ¡¢£¤¥¦§"
)
_UNICODE_TCVN3 = (
    "àáảãạăằắẳẵặâầấẩẫậđèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵĂÂĐÊÔƠƯ"
)

_TCVN3_TO_UNICODE = {tc: uc for tc, uc in zip(_TCVN3_CHARS, _UNICODE_TCVN3)}
_TCVN3_EXTRA = {
    "\u00b5": "à", "\u00b8": "á", "\u00b6": "ả", "\u00b7": "ã", "\u00b9": "ạ",
    "\u00a8": "ă", "\u00bb": "ằ", "\u00be": "ắ", "\u00bc": "ẳ", "\u00bd": "ẵ", "\u00c6": "ặ",
    "\u00a9": "â", "\u00c7": "ầ", "\u00ca": "ấ", "\u00c8": "ẩ", "\u00c9": "ẫ", "\u00cb": "ậ",
    "\u00ae": "đ",
    "\u00cc": "è", "\u00d0": "é", "\u00ce": "ẻ", "\u00cf": "ẽ", "\u00d1": "ẹ",
    "\u00aa": "ê", "\u00d2": "ề", "\u00d5": "ế", "\u00d3": "ể", "\u00d4": "ễ", "\u00d6": "ệ",
    "\u00d7": "ì", "\u00dd": "í", "\u00d8": "ỉ", "\u00dc": "ĩ", "\u00de": "ị",
    "\u00df": "ò", "\u00e1": "ó", "\u00e3": "ỏ", "\u00e2": "õ", "\u00e4": "ọ",
    "\u00ab": "ô", "\u00e5": "ồ", "\u00e8": "ố", "\u00e6": "ổ", "\u00e7": "ỗ", "\u00e9": "ộ",
    "\u00ac": "ơ", "\u00ea": "ờ", "\u00ed": "ớ", "\u00eb": "ở", "\u00ec": "ỡ", "\u00ee": "ợ",
    "\u00ef": "ù", "\u00f3": "ú", "\u00f1": "ủ", "\u00f2": "ũ", "\u00f4": "ụ",
    "\u00ad": "ư", "\u00f5": "ừ", "\u00f8": "ứ", "\u00f6": "ử", "\u00f7": "ữ", "\u00f9": "ự",
    "\u00fa": "ỳ", "\u00fd": "ý", "\u00fb": "ỷ", "\u00fc": "ỹ", "\u00fe": "ỵ",
    "\u00a1": "Ă", "\u00a2": "Â", "\u00a3": "Đ", "\u00a4": "Ê", "\u00a5": "Ô",
    "\u00a6": "Ơ", "\u00a7": "Ư",
}
_TCVN3_TO_UNICODE.update(_TCVN3_EXTRA)
# Windows-1252 single-char remaps common in DXF readers for TCVN3 bytes 0x80-0x9F
_TCVN3_WIN1252_EXTRA = {
    "\u2026": "…",
    "\u0152": "Ă",
    "\u2018": "‘",
    "\u2019": "’",
    "\u201c": "“",
    "\u201d": "”",
    "\u2022": "•",
}
_UNICODE_TO_TCVN3 = {v: k for k, v in _TCVN3_EXTRA.items()}
_UNICODE_TO_TCVN3.update({
    "À": "µ", "Á": "¸", "Ả": "¶", "Ã": "·", "Ạ": "¹",
    "Ằ": "»", "Ắ": "¾", "Ẳ": "¼", "Ẵ": "½", "Ặ": "Æ",
    "Ầ": "Ç", "Ấ": "Ê", "Ẩ": "È", "Ẫ": "É", "Ậ": "Ë",
    "È": "Ì", "É": "Ð", "Ẻ": "Î", "Ẽ": "Ï", "Ẹ": "Ñ",
    "Ề": "Ò", "Ế": "Õ", "Ể": "Ó", "Ễ": "Ô", "Ệ": "Ö",
    "Ì": "×", "Í": "Ý", "Ỉ": "Ø", "Ĩ": "Ü", "Ị": "Þ",
    "Ò": "ß", "Ó": "á", "Ỏ": "ã", "Õ": "â", "Ọ": "ä",
    "Ồ": "å", "Ố": "è", "Ổ": "æ", "Ỗ": "ç", "Ộ": "é",
    "Ờ": "ê", "Ớ": "í", "Ở": "ë", "Ỡ": "ì", "Ợ": "î",
    "Ù": "\u00ef", "Ú": "\u00f3", "Ủ": "\u00f1", "Ũ": "\u00f2", "Ụ": "\u00f4",
    "Ừ": "\u00f5", "Ứ": "\u00f8", "Ử": "\u00f6", "Ữ": "\u00f7", "Ự": "\u00f9",
    "Ỳ": "\u00fa", "Ý": "\u00fd", "Ỷ": "\u00fb", "Ỹ": "\u00fc", "Ỵ": "\u00fe",
})

# VNI-Windows two-char / single-char combining sequences -> Unicode
_VNI_DIACRITICS = {
    "aø": "à", "aù": "á", "aû": "ả", "aõ": "ã", "aï": "ạ",
    "aê": "ă", "aè": "ằ", "aé": "ắ", "aú": "ẳ", "aü": "ẵ", "aë": "ặ",
    "aâ": "â", "aà": "ầ", "aá": "ấ", "aå": "ẩ", "aã": "ẫ", "aä": "ậ",
    "eø": "è", "eù": "é", "eû": "ẻ", "eõ": "ẽ", "eï": "ẹ",
    "eâ": "ê", "eà": "ề", "eá": "ế", "eå": "ể", "eã": "ễ", "eä": "ệ",
    "ì": "ì", "í": "í", "æ": "ỉ", "ó": "ĩ", "ò": "ị",
    "oø": "ò", "où": "ó", "oû": "ỏ", "oõ": "õ", "oï": "ọ",
    "oâ": "ô", "oà": "ồ", "oá": "ố", "oå": "ổ", "oã": "ỗ", "oä": "ộ",
    "ô": "ơ", "ôø": "ờ", "ôù": "ớ", "ôû": "ở", "ôõ": "ỡ", "ôï": "ợ",
    "uø": "ù", "uù": "ú", "uû": "ủ", "uõ": "ũ", "uï": "ụ",
    "ö": "ư", "öø": "ừ", "öù": "ứ", "öû": "ử", "öõ": "ữ", "öï": "ự",
    "yø": "ỳ", "yù": "ý", "yû": "ỷ", "yõ": "ỹ", "yï": "ỵ",
    "ñ": "đ", "Ñ": "Đ",
    "AØ": "À", "AÙ": "Á", "AÛ": "Ả", "AÕ": "Ã", "AÏ": "Ạ",
    "AÊ": "Ă", "AÈ": "Ằ", "AÉ": "Ắ", "AÚ": "Ẳ", "AÜ": "Ẵ", "AË": "Ặ",
    "AÂ": "Â", "AÀ": "Ầ", "AÁ": "Ấ", "AÅ": "Ẩ", "AÃ": "Ẫ", "AÄ": "Ậ",
    "EØ": "È", "EÙ": "É", "EÛ": "Ẻ", "EÕ": "Ẽ", "EÏ": "Ẹ",
    "EÂ": "Ê", "EÀ": "Ề", "EÁ": "Ế", "EÅ": "Ể", "EÃ": "Ễ", "EÄ": "Ệ",
    "Ì": "Ì", "Í": "Í", "Æ": "Ỉ", "Ó": "Ĩ", "Ò": "Ị",
    "OØ": "Ò", "OÙ": "Ó", "OÛ": "Ỏ", "OÕ": "Õ", "OÏ": "Ọ",
    "OÂ": "Ô", "OÀ": "Ồ", "OÁ": "Ố", "OÅ": "Ổ", "OÃ": "Ỗ", "OÄ": "Ộ",
    "Ô": "Ơ", "ÔØ": "Ờ", "ÔÙ": "Ớ", "ÔÛ": "Ở", "ÔÕ": "Ỡ", "ÔÏ": "Ợ",
    "UØ": "Ù", "UÙ": "Ú", "UÛ": "Ủ", "UÕ": "Ũ", "UÏ": "Ụ",
    "Ö": "Ư", "ÖØ": "Ừ", "ÖÙ": "Ứ", "ÖÛ": "Ử", "ÖÕ": "Ữ", "ÖÏ": "Ự",
    "YØ": "Ỳ", "YÙ": "Ý", "YÛ": "Ỷ", "YÕ": "Ỹ", "YÏ": "Ỵ",
}
_VNI_TWO_CHAR_KEYS = sorted((k for k in _VNI_DIACRITICS if len(k) == 2), key=len, reverse=True)
_UNICODE_TO_VNI = {v: k for k, v in _VNI_DIACRITICS.items()}

_SHX_BARE_NAMES = {
    "isocp", "isocp2", "isocp3", "isoct", "isoct2", "isoct3",
    "simplex", "complex", "duplex", "triplex", "txt", "romans", "romand", "romanc",
    "romant", "italic", "italicc", "italict", "scripts", "scriptc",
    "gothice", "gothicg", "gothici", "greekc", "greeks", "syastro", "symap", "symath",
    "symeteo", "symusic", "gdt", "amgdt", "monotxt", "vnsimple", "vn_simplex",
}

_CAD_ESCAPE_RE_C = re.compile(r"%%[cC]|\\U\+2205|\\u2205")
_CAD_ESCAPE_RE_P = re.compile(r"%%[pP]|\\U\+00[bB]1|\\u00[bB]1")
_CAD_ESCAPE_RE_D = re.compile(r"%%[dD]|\\U\+00[bB]0|\\u00[bB]0")
_TCVN3_DETECT_CHARS = set("µ¸¶·¹¨»¾¼½Æ©ÇÊÈÉË®ÌÐÎÏÑªÒÕÓÔÖ×ÝÜÞßáãâä«åèæçé¬êíëìîïóñòôõ÷öøùúûüþ¡¢£¤¥¦§")


def is_tcvn3_font(font_file: Optional[str] = "", style_name: Optional[str] = "") -> bool:
    """Return True when CAD font or text style indicates legacy TCVN3 (.Vn*) encoding."""
    for s in (font_file or "", style_name or ""):
        low = s.strip().lower()
        if not low:
            continue
        stem = Path(low).stem
        if low.startswith(".vn") or ".vn" in low or stem.startswith("vntime") or stem.startswith("vnarial"):
            return True
    return False


def is_vni_font(font_file: Optional[str] = "", style_name: Optional[str] = "") -> bool:
    """Return True when CAD font or text style indicates VNI-Windows encoding."""
    for s in (font_file or "", style_name or ""):
        low = s.strip().lower()
        if not low:
            continue
        if "vni-" in low or "vni_" in low or low.startswith("vni"):
            return True
    return False


def is_shx_font(font_file: Optional[str] = "", style_name: Optional[str] = "") -> bool:
    """Return True when target style uses an AutoCAD SHX vector font rather than TrueType."""
    ff = (font_file or "").strip().lower()
    if ff.endswith(".shx"):
        return True
    stem = Path(ff).stem if ff else ""
    if stem in _SHX_BARE_NAMES:
        return True
    if not ff and (style_name or "").strip().lower() in _SHX_BARE_NAMES:
        return True
    return False


def decode_tcvn3(text: str) -> str:
    """Convert TCVN3-encoded text to Unicode."""
    if not text:
        return text
    return "".join(_TCVN3_TO_UNICODE.get(ch, ch) for ch in text)


def encode_tcvn3(text: str) -> str:
    """Convert Unicode text to TCVN3 bytes-as-latin1 characters."""
    if not text:
        return text
    return "".join(_UNICODE_TO_TCVN3.get(ch, ch) for ch in text)


def decode_vni(text: str) -> str:
    """Convert VNI-Windows encoded text to Unicode."""
    if not text:
        return text
    out = []
    i = 0
    n = len(text)
    while i < n:
        if i + 1 < n and text[i : i + 2] in _VNI_DIACRITICS:
            out.append(_VNI_DIACRITICS[text[i : i + 2]])
            i += 2
            continue
        ch = text[i]
        out.append(_VNI_DIACRITICS.get(ch, ch))
        i += 1
    return "".join(out)


def encode_vni(text: str) -> str:
    """Convert Unicode text to VNI-Windows representation."""
    if not text:
        return text
    return "".join(_UNICODE_TO_VNI.get(ch, ch) for ch in text)


def decode_cad_symbols(text: str) -> str:
    """Normalize AutoCAD control sequences (%%C, %%P, %%D, \\U+...) into Unicode symbols."""
    if not text:
        return text
    res = _CAD_ESCAPE_RE_C.sub("Ø", text)
    res = _CAD_ESCAPE_RE_P.sub("±", res)
    res = _CAD_ESCAPE_RE_D.sub("°", res)
    return res


def normalize_cad_symbols_for_style(
    text: str,
    original_raw: str = "",
    font_file: str = "",
    style_name: str = "",
) -> str:
    """Convert Unicode Ø/±/° to %%C/%%P/%%D when the entity uses SHX or %% escapes."""
    if not text:
        return text
    orig_low = (original_raw or "").lower()
    use_percent_escapes = (
        "%%c" in orig_low
        or "%%p" in orig_low
        or "%%d" in orig_low
        or "\\u+2205" in orig_low
        or is_shx_font(font_file, style_name)
    )
    if not use_percent_escapes:
        return text
    res = text.replace("Ø", "%%C").replace("ø", "%%C").replace("⌀", "%%C")
    res = res.replace("±", "%%P")
    res = res.replace("°", "%%D")
    return res


def looks_like_tcvn3(text: str) -> bool:
    """Heuristic check for un-decoded TCVN3 strings inside non-UTF fonts."""
    if not text:
        return False
    # If text already has clear Unicode Vietnamese codepoints (> 0x0100), it is Unicode
    if any(ord(ch) > 0x0100 for ch in text):
        return False
    tcvn_hits = sum(1 for ch in text if ch in _TCVN3_DETECT_CHARS)
    # Require >= 2 TCVN3 markers or known common TCVN3 pairs like "TØ", "§", "®"
    if tcvn_hits >= 2:
        return True
    if tcvn_hits == 1 and any(ch in text for ch in ("µ", "¸", "©", "®", "ª", "«", "¬", "­", "§")):
        # Avoid false-positive on standalone 'µm' micron symbol
        if "µm" in text.lower() or "µ" in text and text.strip().endswith("µ"):
            return False
        return True
    return False


def decode_cad_text(
    raw: str,
    font_file: str = "",
    style_name: str = "",
) -> str:
    """Decode CAD text from TCVN3/VNI and %%C/%%P/%%D escapes into clean Unicode."""
    if not raw:
        return ""
    res = raw
    if is_tcvn3_font(font_file, style_name) or looks_like_tcvn3(res):
        res = decode_tcvn3(res)
    elif is_vni_font(font_file, style_name):
        res = decode_vni(res)
    res = decode_cad_symbols(res)
    return res


def encode_cad_text_for_entity(
    new_text: str,
    original_raw: str = "",
    font_file: str = "",
    style_name: str = "",
) -> str:
    """Encode planned Unicode text back into entity-compatible CAD encoding and escapes."""
    if not new_text:
        return new_text
    res = new_text
    if is_tcvn3_font(font_file, style_name) or looks_like_tcvn3(original_raw):
        orig_low = (original_raw or "").lower()
        tcvn_safe = res
        if "%%c" in orig_low or "%%p" in orig_low or "%%d" in orig_low or is_shx_font(font_file, style_name):
            tcvn_safe = tcvn_safe.replace("Ø", "%%C").replace("ø", "%%C").replace("⌀", "%%C")
            tcvn_safe = tcvn_safe.replace("±", "%%P").replace("°", "%%D")
        res = encode_tcvn3(tcvn_safe)
    elif is_vni_font(font_file, style_name):
        res = encode_vni(res)
    res = normalize_cad_symbols_for_style(
        res,
        original_raw=original_raw,
        font_file=font_file,
        style_name=style_name,
    )
    return res

"""
Local server-side OCR for matching a donor's Full Name and Date of Birth against
their uploaded ID proof document.

Security & scope notes:
- Runs strictly offline/locally using rapidocr-onnxruntime, pypdfium2, pypdf,
  OpenCV and Pillow. No document bytes or personal details are sent off-server.
- Multi-pass preprocessing (original, upscaled, grayscale, CLAHE contrast,
  and upper/lower card region crops) improves tolerance for mobile photos and
  compressed Aadhaar screenshots while keeping strict DOB verification intact.
- Searches the full text as well as contextual regions: under "To", beside
  the photo / above DOB, and after "Name:" / Malayalam "പേര്:".
- Does NOT loosen the exact Date of Birth check and does NOT approve
  unreadable documents.
- This is NOT government verification and never saves full ID numbers.
"""
import io
import logging
import re
import threading
import unicodedata
from dataclasses import dataclass
from datetime import date
from difflib import SequenceMatcher

import numpy as np
from django.conf import settings

from . import eligibility
from .translations import tr

logger = logging.getLogger(__name__)

_OCR_LOCK = threading.Lock()
_OCR_ENGINE = None

_MONTHS = {
    'jan': 1, 'january': 1,
    'feb': 2, 'february': 2,
    'mar': 3, 'march': 3,
    'apr': 4, 'april': 4,
    'may': 5,
    'jun': 6, 'june': 6,
    'jul': 7, 'july': 7,
    'aug': 8, 'august': 8,
    'sep': 9, 'sept': 9, 'september': 9,
    'oct': 10, 'october': 10,
    'nov': 11, 'november': 11,
    'dec': 12, 'december': 12,
}

# Strict 4-digit year date patterns (never loosens calendar date matching)
_RE_DMY = re.compile(r'(?<!\d)(\d{1,2})\s*[/\-\.]\s*(\d{1,2})\s*[/\-\.]\s*((?:19|20)\d{2})(?!\d)')
_RE_YMD = re.compile(r'(?<!\d)((?:19|20)\d{2})\s*[/\-\.]\s*(\d{1,2})\s*[/\-\.]\s*(\d{1,2})(?!\d)')
_RE_TEXT_MONTH = re.compile(
    r'(?<!\d)(\d{1,2})[\s,\-\./]+([A-Za-z]{3,9})[\s,\-\./]+((?:19|20)\d{2})(?!\d)'
)
_RE_MALAYALAM = re.compile(r'[\u0d00-\u0d7f]')
_RE_NON_WORD = re.compile(r'[^\w\s]+', re.UNICODE)
_RE_LABEL_NAME = re.compile(
    r'(?:^|\b)(?:name|holder\s*name|to|പേര്)\s*[:\-]?\s*(.+)$',
    re.IGNORECASE,
)

# Visual OCR lookalike groups (Latin letters commonly confused in low-res ID scans)
_OCR_EQUIV = [
    set('eb'), set('dl1i'), set('mn'), set('o0qd'), set('vw'),
    set('ck'), set('sz5'), set('gq'), set('hn'), set('tf'),
]

# Basic Malayalam -> Latin phonetic map for comparing Malayalam form names against English ID text
_ML_VOWELS = {
    'അ': 'a', 'ആ': 'aa', 'ഇ': 'i', 'ഈ': 'ee', 'ഉ': 'u', 'ഊ': 'oo',
    'ഋ': 'ri', 'എ': 'e', 'ഏ': 'e', 'ഐ': 'ai', 'ഒ': 'o', 'ഓ': 'o', 'ഔ': 'au',
}
_ML_MATRAS = {
    'ാ': 'a', 'ി': 'i', 'ീ': 'ee', 'ു': 'u', 'ൂ': 'oo', 'ൃ': 'ri',
    'െ': 'e', 'േ': 'e', 'ൈ': 'ai', 'ൊ': 'o', 'ോ': 'o', 'ൗ': 'au', 'ൌ': 'au',
    'ം': 'm', 'ഃ': 'h', '്': '',
}
_ML_CONSONANTS = {
    'ക': 'k', 'ഖ': 'kh', 'ഗ': 'g', 'ഘ': 'gh', 'ങ': 'ng',
    'ച': 'ch', 'ഛ': 'chh', 'ജ': 'j', 'jh': 'jh', 'ഞ': 'nj', 'ഝ': 'jh',
    'ട': 't', 'ഠ': 'th', 'ഡ': 'd', 'ഢ': 'dh', 'ണ': 'n',
    'ത': 'th', 'ഥ': 'th', 'ദ': 'd', 'ധ': 'dh', 'ന': 'n',
    'പ': 'p', 'ഫ': 'ph', 'ബ': 'b', 'ഭ': 'bh', 'മ': 'm',
    'യ': 'y', 'ര': 'r', 'ല': 'l', 'വ': 'v', 'ശ': 'sh',
    'ഷ': 'sh', 'സ': 's', 'ഹ': 'h', 'ള': 'l', 'ഴ': 'zh', 'റ': 'r',
    'ൻ': 'n', 'ൽ': 'l', 'ർ': 'r', 'ൺ': 'n', 'ൾ': 'l', 'ൿ': 'k',
}


@dataclass
class OCRVerificationResult:
    status: str          # 'MATCHED' | 'REJECTED' | 'OCR_UNAVAILABLE'
    reason_code: str     # machine code e.g. 'matched', 'dob_mismatch', 'name_mismatch', ...
    message: str         # localized user-facing summary (no ID numbers or raw OCR dump)

    @property
    def matched(self):
        return self.status == 'MATCHED'


def _get_ocr_engine():
    """Lazy-load RapidOCR once per worker process."""
    global _OCR_ENGINE
    if _OCR_ENGINE is not None:
        return _OCR_ENGINE
    with _OCR_LOCK:
        if _OCR_ENGINE is None:
            from rapidocr_onnxruntime import RapidOCR
            _OCR_ENGINE = RapidOCR()
    return _OCR_ENGINE


def _run_rapidocr_on_rgb(rgb_arr):
    engine = _get_ocr_engine()
    res, _ = engine(rgb_arr)
    if not res:
        return []
    lines = []
    for item in res:
        if len(item) >= 2 and isinstance(item[1], str) and item[1].strip():
            lines.append(item[1].strip())
    return lines


def _preprocess_pil_variants(pil_img):
    """
    Generate multiple tolerance passes for an ID image:
    1. Original RGB
    2. Upscaled RGB (when smaller than 1800px)
    3. Grayscale + CLAHE contrast + upscaled
    4. Tight upper/middle ("To" / "Name:") & lower ("beside photo" / card front) crops
       upscaled so small e-Aadhaar fonts are not shrunk below legibility by PP-OCR.
    """
    import cv2

    rgb = np.asarray(pil_img.convert('RGB'))
    h, w = rgb.shape[:2]
    variants = [rgb]

    scale = 2.0 if max(h, w) < 1800 else 1.5
    up_rgb = cv2.resize(rgb, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_CUBIC)
    variants.append(up_rgb)

    gray = cv2.cvtColor(up_rgb, cv2.COLOR_RGB2GRAY)
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
    variants.append(cv2.cvtColor(clahe, cv2.COLOR_GRAY2RGB))

    # Region crops when image is large enough to hold card sections (e.g. phone screenshots / e-Aadhaar)
    if h >= 300 and w >= 250:
        crops = [
            rgb[int(h * 0.14):int(h * 0.44), 0:int(w * 0.80)], # Tight "To" region
            rgb[int(h * 0.56):int(h * 0.88), 0:w],             # Card front + DOB beside photo
        ]
        for crop in crops:
            ch, cw = crop.shape[:2]
            if ch < 40 or cw < 40:
                continue
            cscale = max(2.0, min(3.2, 960.0 / max(ch, cw)))
            cup = cv2.resize(crop, (int(cw * cscale), int(ch * cscale)), interpolation=cv2.INTER_CUBIC)
            variants.append(cup)
            cgray = cv2.cvtColor(cup, cv2.COLOR_RGB2GRAY)
            cclahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(cgray)
            variants.append(cv2.cvtColor(cclahe, cv2.COLOR_GRAY2RGB))

    return variants


def _run_multipass_ocr_on_pil(pil_img):
    seen = set()
    all_lines = []
    for arr in _preprocess_pil_variants(pil_img):
        for line in _run_rapidocr_on_rgb(arr):
            if line not in seen:
                seen.add(line)
                all_lines.append(line)
    return all_lines


def extract_lines_from_upload(clean_upload):
    """
    Extract text lines from a validated CleanUpload ('pdf', 'jpg', 'png') using
    multi-pass preprocessing. Raises RuntimeError if OCR is disabled or fails.
    """
    if not getattr(settings, 'OCR_ENABLED', True):
        raise RuntimeError('OCR is disabled by configuration.')

    data = clean_upload.data
    ext = clean_upload.ext

    if ext == 'pdf':
        lines = []
        seen = set()
        try:
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(data))
            for page in reader.pages[:3]:
                txt = page.extract_text() or ''
                for line in txt.splitlines():
                    s = line.strip()
                    if s and s not in seen:
                        seen.add(s)
                        lines.append(s)
        except Exception as exc:  # noqa: BLE001
            logger.warning('pypdf embedded text read warning: %s', type(exc).__name__)

        try:
            import pypdfium2 as pdfium
            doc = pdfium.PdfDocument(data)
            try:
                for idx in range(min(len(doc), 3)):
                    page = doc[idx]
                    pil_img = page.render(scale=2.5).to_pil()
                    for line in _run_multipass_ocr_on_pil(pil_img):
                        if line not in seen:
                            seen.add(line)
                            lines.append(line)
            finally:
                doc.close()
        except Exception as exc:  # noqa: BLE001
            if not lines:
                logger.warning('PDF OCR failed: %s', type(exc).__name__)
                raise RuntimeError('PDF OCR engine failed.') from exc
        return lines

    from PIL import Image, ImageOps
    try:
        img = Image.open(io.BytesIO(data))
        img = ImageOps.exif_transpose(img)
        return _run_multipass_ocr_on_pil(img)
    except Exception as exc:  # noqa: BLE001
        logger.warning('Image OCR failed: %s', type(exc).__name__)
        raise RuntimeError('Image OCR engine failed.') from exc


def extract_dates(text):
    """Extract all valid calendar dates found in full `text`."""
    found = set()
    for d_s, m_s, y_s in _RE_DMY.findall(text):
        try:
            found.add(date(int(y_s), int(m_s), int(d_s)))
        except ValueError:
            continue
    for y_s, m_s, d_s in _RE_YMD.findall(text):
        try:
            found.add(date(int(y_s), int(m_s), int(d_s)))
        except ValueError:
            continue
    for d_s, mon_s, y_s in _RE_TEXT_MONTH.findall(text):
        mon = _MONTHS.get(mon_s.lower())
        if mon:
            try:
                found.add(date(int(y_s), mon, int(d_s)))
            except ValueError:
                continue
    return found


def transliterate_malayalam_to_latin_variants(text):
    """
    Convert Malayalam Unicode script into plausible English/Latin spellings
    (handles 'വ' -> 'v'/'w' and inherent 'a' -> 'a'/'e' variations in Kerala names
    e.g. 'എഡ്വിൻ ജോസഫ്' -> ['edvin josaph', 'edwin joseph']).
    """
    if not text or not _RE_MALAYALAM.search(text):
        return []
    text = unicodedata.normalize('NFKC', text).replace('\u200c', '').replace('\u200d', '')
    out = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in _ML_VOWELS:
            out.append(_ML_VOWELS[ch])
            i += 1
        elif ch in _ML_CONSONANTS:
            base = _ML_CONSONANTS[ch]
            nxt = text[i + 1] if i + 1 < n else ''
            if nxt in _ML_MATRAS:
                out.append(base + _ML_MATRAS[nxt])
                i += 2
            else:
                if ch in ('ൻ', 'ൽ', 'ർ', 'ൺ', 'ൾ', 'ൿ'):
                    out.append(base)
                else:
                    out.append(base + 'a')
                i += 1
        elif ch in _ML_MATRAS:
            out.append(_ML_MATRAS[ch])
            i += 1
        else:
            out.append(ch)
            i += 1
    primary = ''.join(out)
    variants = [primary]
    # Also produce English spelling variant ('v' -> 'w', 'ph' with preceding 'a' -> 'e')
    alt = primary.replace('v', 'w')
    alt2 = re.sub(r'a([bcdfghjklmnpqrstvwxyz]+)$', r'e\1', alt)
    # Also inside each word before trailing consonant clusters like josaph -> joseph
    alt3 = ' '.join(re.sub(r'a(ph|s|n|l|r|t|d)$', r'e\1', w) for w in alt.split())
    for cand in (alt, alt2, alt3):
        if cand and cand not in variants:
            variants.append(cand)
    return variants


def normalize_name_tokens(name):
    """
    Normalize a person's name into lowercase tokens:
    - NFKC Unicode normalization + strips zero-width joiners
    - Replaces punctuation (dots, commas, hyphens) with spaces
    - Casefolds consistently
    """
    if not name:
        return []
    cleaned = unicodedata.normalize('NFKC', name).replace('\u200c', '').replace('\u200d', '')
    cleaned = _RE_NON_WORD.sub(' ', cleaned).casefold()
    return [tok for tok in cleaned.split() if tok]


def extract_contextual_name_candidates(lines):
    """
    Pull lines specifically from places where ID cards print the holder's name:
    1. Under "To" / after "Enrolment No." / "Unique Identification Authority"
    2. After "Name:" / "പേര്:" labels
    3. Directly above "DOB" / "DoB" / "Year of Birth" / date lines (beside the photo)
    """
    candidates = []
    seen = set()

    def add(s):
        s = (s or '').strip()
        if s and s not in seen:
            seen.add(s)
            candidates.append(s)

    for idx, line in enumerate(lines):
        low = line.casefold().strip()
        # After Name: / To: on the same line
        m = _RE_LABEL_NAME.search(line)
        if m and m.group(1).strip():
            add(m.group(1))
        # Line(s) right below "To" or "Name:" or "Enrolment No."
        if low in ('to', 'to,', 'to:', 'name', 'name:', 'പേര്', 'പേര്:') or 'enrolment' in low or 'emrolment' in low:
            for offset in (1, 2):
                if idx + offset < len(lines):
                    add(lines[idx + offset])
        # Line(s) right above DOB / date line (beside the photo on Aadhaar / PAN / DL)
        if 'dob' in low or 'd0:' in low or 'do:' in low or 'birth' in low or _RE_DMY.search(line) or _RE_YMD.search(line):
            for offset in (1, 2):
                if idx - offset >= 0:
                    add(lines[idx - offset])
    return candidates


def _chars_visual_equiv(a, b):
    if a == b:
        return True
    return any(a in grp and b in grp for grp in _OCR_EQUIV)


def _token_ocr_similar(f_tok, d_tok):
    """Check if two single words match within tight visual OCR tolerance."""
    if f_tok == d_tok:
        return True
    if not f_tok or not d_tok:
        return False
    # Initial letter matching (e.g. 'b' matching 'bhaskaran') handled separately in token matching;
    # for full words >= 3 chars, allow bounded visual OCR errors while preventing unrelated names.
    if len(f_tok) < 3 or len(d_tok) < 3:
        return f_tok == d_tok
    if not _chars_visual_equiv(f_tok[0], d_tok[0]):
        return False
    ratio = SequenceMatcher(None, f_tok, d_tok).ratio()
    if ratio >= 0.72:
        return True
    # Visual character equivalence substitution bonus
    common_vis = sum(1 for ca, cb in zip(f_tok, d_tok) if _chars_visual_equiv(ca, cb))
    vis_ratio = (2.0 * common_vis) / (len(f_tok) + len(d_tok))
    return ratio >= 0.60 and vis_ratio >= 0.75


def _single_span_matches(form_tokens, span_tokens):
    """Exact/initial token match across a span of equal length."""
    if len(form_tokens) != len(span_tokens) or not form_tokens:
        return False
    full_word_matches = 0
    for f_tok, d_tok in zip(form_tokens, span_tokens):
        if f_tok == d_tok:
            if len(f_tok) > 1:
                full_word_matches += 1
        elif len(f_tok) == 1 and d_tok.startswith(f_tok):
            continue
        elif len(d_tok) == 1 and f_tok.startswith(d_tok):
            continue
        else:
            return False
    if full_word_matches >= 1:
        return True
    return len(form_tokens) == 1 and len(form_tokens[0]) >= 3 and form_tokens[0] == span_tokens[0]


def _tolerant_candidate_match(form_tokens, cand_line):
    """
    OCR-noise-tolerant match on a candidate line or joined adjacent lines:
    - Handles merged words without spaces ('BlwiJoseph', 'ElwiJoseph' for 'Edwin Joseph')
    - Handles minor low-resolution OCR letter errors ('Elwia Josph' for 'Edwin Joseph')
    - Requires ALL form words >= 3 chars to match cleanly in order (never accepts
      different first names sharing only a surname like 'Kevin Joseph' vs 'Edwin Joseph').
    """
    form_joined = ''.join(form_tokens)
    if len(form_joined) < 6:
        return False

    cand_tokens = normalize_name_tokens(cand_line)
    if not cand_tokens:
        return False

    # Case A: Candidate line matched as merged single/multiple tokens without spaces ('ElwiJoseph')
    for tok in cand_tokens:
        if len(tok) >= len(form_joined) - 3 and len(form_tokens) >= 2:
            # Split merged token proportionally / around form token lengths
            if not _chars_visual_equiv(form_tokens[0][0], tok[0]):
                continue
            joined_ratio = SequenceMatcher(None, form_joined, tok).ratio()
            # Also require each full word's start+body to align sequentially in the merged token
            pos = 0
            all_parts_ok = True
            for ft in form_tokens:
                if len(ft) == 1:
                    continue
                seg = tok[pos:pos + len(ft) + 1]
                # Prefer checking exact split when remaining tail matches next word
                if len(ft) >= 3 and _chars_visual_equiv(ft[0], tok[pos] if pos < len(tok) else ''):
                    # Try splitting at best boundary around len(ft)-1 .. len(ft)+1
                    best_r = max(
                        (SequenceMatcher(None, ft, tok[pos:end]).ratio(), end)
                        for end in range(min(len(tok), pos + max(2, len(ft) - 1)),
                                         min(len(tok) + 1, pos + len(ft) + 2))
                    )
                    if best_r[0] >= 0.65:
                        pos = best_r[1]
                        continue
                all_parts_ok = False
                break
            if joined_ratio >= 0.78 and all_parts_ok:
                return True

    # Case B: Multi-token sliding window with bounded visual OCR tolerance
    n = len(form_tokens)
    if len(cand_tokens) >= n:
        for i in range(len(cand_tokens) - n + 1):
            window = cand_tokens[i:i + n]
            compared_form = []
            compared_win = []
            all_ok = True
            for ft, dt in zip(form_tokens, window):
                if len(ft) == 1 and _chars_visual_equiv(ft, dt[0]):
                    compared_form.append(ft)
                    compared_win.append(ft)
                elif len(dt) == 1 and _chars_visual_equiv(dt, ft[0]):
                    compared_form.append(dt)
                    compared_win.append(dt)
                elif _token_ocr_similar(ft, dt):
                    compared_form.append(ft)
                    compared_win.append(dt)
                else:
                    all_ok = False
                    break
            if all_ok and any(len(ft) > 1 and len(dt) > 1 for ft, dt in zip(form_tokens, window)):
                if SequenceMatcher(None, ''.join(compared_form), ''.join(compared_win)).ratio() >= 0.75:
                    return True
    return False


def name_matches_lines(full_name, lines, *, allow_ocr_tolerance=True):
    """
    Search extracted text (and contextual "To" / "Name:" / beside-photo lines)
    for `full_name` in English and Malayalam.
    """
    form_variants = [normalize_name_tokens(full_name)]
    for latin_from_ml in transliterate_malayalam_to_latin_variants(full_name):
        latin_tokens = normalize_name_tokens(latin_from_ml)
        if latin_tokens and latin_tokens not in form_variants:
            form_variants.append(latin_tokens)

    form_variants = [ft for ft in form_variants if ft]
    if not form_variants:
        return False

    # Pass 1: Strict exact / initial / cross-line matching across ALL text lines
    doc_tokens = []
    for line in lines:
        line_tokens = normalize_name_tokens(line)
        if not line_tokens:
            continue
        doc_tokens.extend(line_tokens)
        for ft in form_variants:
            if len(line_tokens) >= len(ft):
                for i in range(len(line_tokens) - len(ft) + 1):
                    if _single_span_matches(ft, line_tokens[i:i + len(ft)]):
                        return True

    for ft in form_variants:
        n = len(ft)
        if len(doc_tokens) >= n:
            for i in range(len(doc_tokens) - n + 1):
                if _single_span_matches(ft, doc_tokens[i:i + n]):
                    return True

        form_full = [t for t in ft if len(t) > 1]
        form_initials = [t for t in ft if len(t) == 1]
        if form_full and len(form_full) + len(form_initials) >= 2:
            doc_set = set(doc_tokens)
            if all(w in doc_set for w in form_full):
                extra_words = [t for t in doc_tokens if t not in form_full]
                initials_ok = True
                for init in form_initials:
                    if init in extra_words:
                        extra_words.remove(init)
                    else:
                        matched_idx = next((idx for idx, w in enumerate(extra_words) if w.startswith(init)), None)
                        if matched_idx is None:
                            initials_ok = False
                            break
                        extra_words.pop(matched_idx)
                if initials_ok:
                    return True

    # Pass 2: Contextual & full-text OCR-noise-tolerant matching
    if not allow_ocr_tolerance:
        return False

    contextual = extract_contextual_name_candidates(lines)
    candidate_pool = list(contextual) + list(lines)
    # Also include consecutive line pairs in case first/last name wrapped across two lines
    for i in range(len(lines) - 1):
        candidate_pool.append(f'{lines[i]} {lines[i + 1]}')

    for ft in form_variants:
        for cand in candidate_pool:
            if _tolerant_candidate_match(ft, cand):
                return True
    return False


def verify_id_document(clean_upload, full_name, registered_dob, *, on_date=None):
    """
    Verify readability, age >= 18, exact Date of Birth match, and Name match locally.
    Never loosens the DOB rule and never approves unreadable documents.
    """
    on_date = on_date or date.today()

    if not registered_dob or not eligibility.is_adult(registered_dob, on_date):
        return OCRVerificationResult(
            status='REJECTED',
            reason_code='underage',
            message=tr('You must be at least 18 years old to register as a blood donor.'),
        )

    try:
        lines = extract_lines_from_upload(clean_upload)
    except Exception:  # noqa: BLE001
        return OCRVerificationResult(
            status='OCR_UNAVAILABLE',
            reason_code='ocr_unavailable',
            message=tr('Document checking is temporarily unavailable on the server. Please try again later.'),
        )

    # Unreadable document gate: require genuine readable text
    full_text = '\n'.join(lines)
    alpha_chars = sum(1 for ch in full_text if ch.isalpha())
    if not lines or alpha_chars < 4:
        return OCRVerificationResult(
            status='REJECTED',
            reason_code='unreadable',
            message=tr('The uploaded ID document could not be read clearly. Please upload a clearer photo or PDF of your ID and try again.'),
        )

    extracted_dates = extract_dates(full_text)
    if not extracted_dates:
        return OCRVerificationResult(
            status='REJECTED',
            reason_code='dob_unreadable',
            message=tr('Could not read a valid date of birth from the ID document. Please upload a clearer ID showing your full date of birth.'),
        )

    if registered_dob not in extracted_dates:
        return OCRVerificationResult(
            status='REJECTED',
            reason_code='dob_mismatch',
            message=tr('The date of birth on your ID document does not match the date of birth entered in the form. Please check and re-upload your ID.'),
        )

    if not name_matches_lines(full_name, lines):
        if _RE_MALAYALAM.search(full_name or ''):
            return OCRVerificationResult(
                status='REJECTED',
                reason_code='name_mismatch_malayalam',
                message=tr('The name did not match the text read from your ID document. Please enter your Full Name in English exactly as printed on your ID and re-upload.'),
            )
        return OCRVerificationResult(
            status='REJECTED',
            reason_code='name_mismatch',
            message=tr('The full name entered does not match the name read from your ID document. Please enter your name as printed on the ID and re-upload.'),
        )

    return OCRVerificationResult(
        status='MATCHED',
        reason_code='matched',
        message=tr('Details matched'),
    )

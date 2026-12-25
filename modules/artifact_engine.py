"""
artifact_engine.py
==================
Stage 4 — draw the story's "artifacts" (typed log, paper form, phone, text messages, database
record, handwritten note) as transparent 1920x1080 PNGs with Pillow.

Input:  template name and its fields (see TEMPLATES)
Output: PNG with one centred document, with a clear margin for a slow push-in later
Logs:   logs/artifact_engine.log

TEMPLATES describes the fields of every template. The plan's JSON schema, the validation and the
edit form on the job page are all built from it, so a field is only ever defined here.

Fonts are bundled in assets/fonts/ with their licences (SIL OFL 1.1 or Apache 2.0).
"""

# 1. Standard library
import random
import time
import zlib
from pathlib import Path
from typing import Callable, Optional

# 2. Third-party libraries
import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

# 3. Local modules
from utils.logger import setup_logger

logger = setup_logger('artifact_engine')

FONT_FILES = {
    'typewriter': 'special-elite/SpecialElite-Regular.ttf',
    'courier': 'courier-prime/CourierPrime-Regular.ttf',
    'mono': 'ibm-plex-mono/IBMPlexMono-Regular.ttf',
    'ui': 'inter/Inter-Variable.ttf',
    'hand': 'caveat/Caveat-Variable.ttf',
    'signature': 'homemade-apple/HomemadeApple-Regular.ttf',
}


def _text(key: str, label: str, longest: int, required: bool = False, kind: str = 'text') -> dict:
    """Describe a text field ('long' = several lines)."""
    return {'key': key, 'label': label, 'kind': kind, 'max': longest, 'required': required}


def _choice(key: str, label: str, options: list[str]) -> dict:
    """Describe a field with fixed options."""
    return {'key': key, 'label': label, 'kind': 'choice', 'options': options, 'required': True}


def _rows(key: str, label: str, low: int, high: int, columns: list[dict]) -> dict:
    """Describe a list of rows."""
    return {'key': key, 'label': label, 'kind': 'rows', 'min': low, 'max': high, 'columns': columns, 'required': True}


TEMPLATES = {
    'typed_log': {'label': 'Typed log', 'fields': [
        _text('heading', 'Heading', 40, True), _text('subheading', 'Line under the heading', 60),
        _rows('entries', 'Entries', 2, 6, [_text('time', 'Time', 10), _text('text', 'Text', 80, True)])]},
    'paper_form': {'label': 'Paper form', 'fields': [
        _text('heading', 'Heading', 32, True), _text('form_number', 'Form number', 14),
        _rows('rows', 'Boxes', 2, 6, [_text('label', 'Label', 28, True), _text('value', 'Typed value', 48)]),
        _text('signature_label', 'Signature label', 30), _text('signature', 'Signature', 24),
        _text('stamp', 'Rubber stamp', 14)]},
    'phone_screen': {'label': 'Phone screen', 'fields': [
        _choice('mode', 'Screen', ['incoming_call', 'outgoing_call', 'on_call', 'voicemail']),
        _text('name', 'Caller', 22, True), _text('detail', 'Small line (number, call time)', 34),
        _text('clock', 'Clock', 8), _text('transcript', 'Voicemail transcript', 200, kind='long')]},
    'text_messages': {'label': 'Text messages', 'fields': [
        _text('contact', 'Contact', 22, True), _text('clock', 'Clock', 8),
        _rows('messages', 'Messages', 1, 4, [_choice('sender', 'From', ['them', 'me']),
                                             _text('text', 'Text', 60, True)])]},
    'record': {'label': 'Database record', 'fields': [
        _text('window_title', 'Window title', 44, True), _text('heading', 'Record heading', 40, True),
        _rows('rows', 'Fields', 2, 7, [_text('label', 'Label', 24, True), _text('value', 'Value', 44)]),
        _text('status', 'Status bar', 60)]},
    'handwritten_note': {'label': 'Handwritten note', 'fields': [
        _text('text', 'Text', 220, True, 'long'), _text('signature', 'Signature', 24)]},
}


# ─── Fields ────────────────────────────────────────────────────────────────────

def _clean_text(spec: dict, value, trim: bool) -> str:
    """Tidy one text value; too long is trimmed at a word, or refused."""
    lines = [' '.join(line.split()) for line in str(value if value is not None else '').splitlines()]
    text = '\n'.join(lines).strip() if spec['kind'] == 'long' else ' '.join(' '.join(lines).split())
    if len(text) > spec['max']:
        if not trim:
            raise ValueError(f"{spec['label']} is {len(text)} characters — the limit is {spec['max']}")
        text = text[:spec['max'] + 1].rsplit(' ', 1)[0][:spec['max']].rstrip(' ,;:-')
    if spec['required'] and not text:
        raise ValueError(f"{spec['label']} is empty")
    return text


def _clean_choice(spec: dict, value) -> str:
    """Check a fixed-option value."""
    if value not in spec['options']:
        raise ValueError(f"{spec['label']} must be one of: {', '.join(spec['options'])}")
    return value


def clean_fields(template: str, raw: dict, trim: bool = False) -> dict:
    """
    Validate an artifact's fields.

    Args:
        template: Key of TEMPLATES.
        raw: Fields from Claude or the browser. Unknown ones are dropped.
        trim: Shorten text and row lists that are too long (used for Claude's plan) instead of
              refusing them (used for the owner's edits).

    Returns:
        dict: One value for every field of the template.

    Raises:
        ValueError: On an unknown template or a value that cannot be used.
    """
    if template not in TEMPLATES:
        raise ValueError(f'Unknown artifact template: {template}')
    raw = raw if isinstance(raw, dict) else {}
    out = {}
    for spec in TEMPLATES[template]['fields']:
        value = raw.get(spec['key'])
        if spec['kind'] == 'rows':
            rows = []
            for item in value if isinstance(value, list) else []:
                item = item if isinstance(item, dict) else {}
                if any(str(item.get(c['key']) or '').strip() for c in spec['columns'] if c['kind'] != 'choice'):
                    rows.append({c['key']: _clean_choice(c, item.get(c['key'])) if c['kind'] == 'choice'
                                 else _clean_text(c, item.get(c['key']), trim) for c in spec['columns']})
            if trim:
                rows = rows[:spec['max']]
            if not spec['min'] <= len(rows) <= spec['max']:
                raise ValueError(f"{spec['label']} needs {spec['min']} to {spec['max']} rows")
            out[spec['key']] = rows
        elif spec['kind'] == 'choice':
            out[spec['key']] = _clean_choice(spec, value)
        else:
            out[spec['key']] = _clean_text(spec, value, trim)
    return out


def fields_schema(template: str) -> dict:
    """
    JSON schema of a template's fields, for the plan prompt. Without descriptions, because the
    whole schema has to fit on a Windows command line (8,191 characters).

    Args:
        template: Key of TEMPLATES.

    Returns:
        dict: Object schema.
    """
    def one(spec: dict) -> dict:
        if spec['kind'] == 'choice':
            return {'type': 'string', 'enum': spec['options']}
        if spec['kind'] == 'rows':
            return {'type': 'array', 'minItems': spec['min'], 'maxItems': spec['max'],
                    'items': obj(spec['columns'])}
        return {'type': 'string', 'maxLength': spec['max']}

    def obj(specs: list[dict]) -> dict:
        return {'type': 'object', 'additionalProperties': False, 'required': [s['key'] for s in specs],
                'properties': {s['key']: one(s) for s in specs}}
    return obj(TEMPLATES[template]['fields'])


# ─── Drawing helpers ───────────────────────────────────────────────────────────

class _Kit:
    """Fonts, sizes and randomness for one artifact (same fields = same picture)."""

    def __init__(self, config: dict, seed: int) -> None:
        ac = config['visuals']['artifacts']
        self.width, self.height = config['visuals']['width'], config['visuals']['height']
        self.min_font, self.margin = ac['min_font_px'], ac['margin_px']
        self.font_dir = Path(ac['fonts_dir'])
        self.rng = random.Random(seed)
        self.noise = np.random.default_rng(seed)

    def font(self, name: str, size: int, weight: Optional[int] = None) -> ImageFont.FreeTypeFont:
        """Load a bundled font; weight applies to the variable ones."""
        font = ImageFont.truetype(str(self.font_dir / FONT_FILES[name]), int(size))
        if weight:
            font.set_variation_by_axes([min(max(int(size), 14), 32), weight] if name == 'ui' else [weight])
        return font

    def paper(self, width: int, height: int, colour: tuple, wear: float = 1.0) -> Image.Image:
        """A worn sheet: grain, soft stains, darker edges and fold lines."""
        grain = self.noise.normal(0, 3.2 * wear, (height, width))
        coarse = self.noise.normal(0, 1, (height // 60 + 2, width // 60 + 2))
        blotch = Image.fromarray(coarse.astype('float32')).resize((width, height), Image.BICUBIC)
        shade = grain + np.asarray(blotch) * 3.5 * wear
        y, x = np.mgrid[0:height, 0:width]
        edge = np.minimum.reduce([x, y, width - 1 - x, height - 1 - y]).astype('float32')
        shade -= 26 * wear * np.exp(-edge / 28)
        for fold in (height / 3, 2 * height / 3):
            shade += wear * (6 * np.exp(-np.abs(y - fold - 2) / 2) - 11 * np.exp(-np.abs(y - fold + 1) / 2))
        rgb = np.clip(np.array(colour, 'float32')[None, None, :] + shade[..., None] * np.array([1, 1.04, 1.18]), 0, 255)
        return Image.fromarray(rgb.astype('uint8'), 'RGB').convert('RGBA')

    def ink(self, sheet: Image.Image, layer: Image.Image, wear: float) -> None:
        """Put a text layer on paper with uneven ink."""
        h, w = sheet.height, sheet.width
        spots = Image.fromarray(self.noise.normal(0, 1, (h // 3 + 2, w // 3 + 2)).astype('float32'))
        keep = np.clip(1 - wear * np.abs(np.asarray(spots.resize((w, h), Image.BICUBIC))), 0.35, 1)
        alpha = Image.fromarray((np.asarray(layer.getchannel('A')) * keep).astype('uint8'))
        layer.putalpha(alpha)
        sheet.alpha_composite(layer)

    def place(self, card: Image.Image, angle: float = 0) -> Image.Image:
        """Centre a card on the transparent frame with a soft shadow."""
        if angle:
            card = card.rotate(angle, Image.BICUBIC, expand=True)
        frame = Image.new('RGBA', (self.width, self.height), (0, 0, 0, 0))
        x, y = (self.width - card.width) // 2, (self.height - card.height) // 2
        shadow = Image.new('L', frame.size, 0)
        shadow.paste(card.getchannel('A').point(lambda a: a * 150 // 255), (x + 6, y + 16))
        frame.putalpha(shadow.filter(ImageFilter.GaussianBlur(22)))
        frame.alpha_composite(card, (x, y))
        return frame


def _wrap(text: str, font: ImageFont.FreeTypeFont, width: float) -> list[str]:
    """Break text into lines that fit a width (very long words are split)."""
    lines = []
    for paragraph in text.split('\n'):
        line = ''
        for word in paragraph.split():
            while font.getlength(word) > width:
                cut = next(n for n in range(len(word), 0, -1) if n == 1 or font.getlength(word[:n]) <= width)
                if line:
                    lines.append(line)
                    line = ''
                lines.append(word[:cut])
                word = word[cut:]
            trial = f'{line} {word}'.strip()
            if font.getlength(trial) <= width:
                line = trial
            else:
                lines.append(line)
                line = word
        lines.append(line)
    return lines


def _fit(kit: _Kit, largest: int, room: float, measure: Callable[[int], float]) -> int:
    """Largest font size whose layout fits the room; never below the readable minimum."""
    for size in range(largest, kit.min_font - 1, -2):
        if measure(size) <= room:
            return size
    raise ValueError('There is too much text to stay readable — shorten it')


def _fit_line(kit: _Kit, text: str, name: str, largest: int, width: float, weight: Optional[int] = None):
    """Font for a single line, as large as fits the width."""
    size = _fit(kit, largest, width, lambda s: kit.font(name, s, weight).getlength(text))
    return kit.font(name, size, weight)


def _rounded(size: tuple, radius: int, fill: tuple) -> Image.Image:
    """Rounded rectangle with smooth corners."""
    big = Image.new('L', (size[0] * 4, size[1] * 4), 0)
    ImageDraw.Draw(big).rounded_rectangle((0, 0, big.width - 1, big.height - 1), radius * 4, fill=255)
    out = Image.new('RGBA', size, fill)
    out.putalpha(ImageChops.multiply(big.resize(size, Image.LANCZOS), Image.new('L', size, fill[3] if len(fill) > 3 else 255)))
    return out


# ─── Templates ─────────────────────────────────────────────────────────────────

def _typed_log(f: dict, kit: _Kit) -> Image.Image:
    """A service log typed on an old sheet."""
    w, h, pad = 1240, kit.height - 2 * kit.margin, 90
    sheet, layer = kit.paper(w, h, (222, 210, 182)), Image.new('RGBA', (w, h), (0, 0, 0, 0))
    draw, ink = ImageDraw.Draw(layer), (38, 32, 30, 255)
    draw.text((pad, 70), f['heading'].upper(), font=_fit_line(kit, f['heading'].upper(), 'typewriter', 54, w - 2 * pad), fill=ink)
    top = 146
    if f['subheading']:
        draw.text((pad, top), f['subheading'], font=_fit_line(kit, f['subheading'], 'typewriter', 34, w - 2 * pad), fill=ink)
        top += 54
    draw.line((pad, top + 8, w - pad, top + 8), fill=ink, width=3)
    top += 40

    def layout(size: int) -> tuple[float, list]:
        font = kit.font('typewriter', size)
        column = max([font.getlength(e['time']) for e in f['entries']] + [0])
        column = column + size if column else 0
        y, out = 0, []
        for e in f['entries']:
            lines = _wrap(e['text'], font, w - 2 * pad - column)
            out.append((y, e['time'], lines))
            y += len(lines) * size * 1.3 + size * 0.65
        return y, [font, column, out]
    size = _fit(kit, 42, h - top - 60, lambda s: layout(s)[0])
    font, column, entries = layout(size)[1]
    for y, stamp, lines in entries:
        draw.text((pad, top + y), stamp, font=font, fill=ink)
        for n, line in enumerate(lines):
            draw.text((pad + column + kit.rng.uniform(-1.5, 1.5), top + y + n * size * 1.3), line, font=font, fill=ink)
    kit.ink(sheet, layer, 0.22)
    return kit.place(sheet, -1.3)


def _paper_form(f: dict, kit: _Kit) -> Image.Image:
    """An official-looking form with boxes, a signature line and an optional stamp."""
    w, h, pad = 1160, kit.height - 2 * kit.margin, 64
    sheet, layer = kit.paper(w, h, (232, 226, 208), 0.8), Image.new('RGBA', (w, h), (0, 0, 0, 0))
    draw, ink, typed, inner = ImageDraw.Draw(layer), (52, 56, 66, 255), (28, 27, 34, 255), w - 2 * pad
    head_room = inner
    if f['form_number']:
        number = kit.font('ui', kit.min_font, 500)
        draw.text((w - pad, 66), f['form_number'], font=number, fill=ink, anchor='ra')
        head_room -= number.getlength(f['form_number']) + 40
    draw.text((pad, 52), f['heading'].upper(), fill=ink,
              font=_fit_line(kit, f['heading'].upper(), 'ui', 46, head_room, 800))
    draw.line((pad, 124, w - pad, 124), fill=ink, width=5)
    signed = bool(f['signature'] or f['signature_label'])
    top, bottom = 144, h - (190 if signed else 60)
    row = min(118, (bottom - top) / len(f['rows']))
    label_font = kit.font('ui', kit.min_font - 2, 600)
    for n, r in enumerate(f['rows']):
        y = top + n * row
        draw.rectangle((pad, y, w - pad, y + row), outline=ink, width=2)
        draw.text((pad + 16, y + 8), r['label'].upper(), font=label_font, fill=(92, 96, 108, 255))
        draw.text((pad + 26 + kit.rng.uniform(-3, 3), y + row - 14), r['value'], fill=typed, anchor='ls',
                  font=_fit_line(kit, r['value'], 'courier', 44, inner - 50))
    if signed:
        line = h - 84
        draw.line((pad, line, pad + 640, line), fill=ink, width=3)
        draw.text((pad + 640, line + 10), f['signature_label'] or 'Signature', font=label_font, fill=(92, 96, 108, 255), anchor='ra')
        if f['signature']:
            draw.text((pad + 34, line + 12), f['signature'], fill=(28, 42, 104, 255), anchor='ls',
                      font=_fit_line(kit, f['signature'], 'signature', 58, 580))
    kit.ink(sheet, layer, 0.1)
    if f['stamp']:
        font = _fit_line(kit, f['stamp'].upper(), 'ui', 64, 380, 800)
        tw = int(font.getlength(f['stamp'].upper())) + 60
        stamp = Image.new('RGBA', (tw, 116), (0, 0, 0, 0))
        sd, red = ImageDraw.Draw(stamp), (158, 34, 34, 225)
        sd.rounded_rectangle((4, 4, tw - 5, 111), 12, outline=red, width=7)
        sd.text((tw / 2, 58), f['stamp'].upper(), font=font, fill=red, anchor='mm')
        faded = Image.new('RGBA', stamp.size, (0, 0, 0, 0))
        kit.ink(faded, stamp, 0.4)
        faded = faded.rotate(9, Image.BICUBIC, expand=True)
        sheet.alpha_composite(faded, (w - pad - faded.width + 10, h - 60 - faded.height))
    return kit.place(sheet, 0.9)


def _phone(kit: _Kit, clock: str, screen: tuple) -> tuple[Image.Image, ImageDraw.ImageDraw, tuple]:
    """An unbranded phone. Returns (body, draw, screen box)."""
    w, h = 660, kit.height - 2 * kit.margin + 20
    body = _rounded((w, h), 74, (46, 48, 54, 255))
    body.alpha_composite(_rounded((w - 8, h - 8), 70, (10, 10, 12, 255)), (4, 4))
    box = (22, 22, w - 22, h - 22)
    body.alpha_composite(_rounded((box[2] - box[0], box[3] - box[1]), 54, (*screen, 255)), box[:2])
    draw = ImageDraw.Draw(body)
    if clock:
        draw.text((box[0] + 46, 46), clock, font=kit.font('ui', kit.min_font, 600), fill=(235, 238, 244, 255))
    x = box[2] - 100
    draw.rounded_rectangle((x, 52, x + 48, 74), 6, outline=(235, 238, 244, 200), width=2)
    draw.rectangle((x + 5, 57, x + 17, 69), fill=(230, 92, 80, 255))
    draw.rectangle((x + 50, 59, x + 53, 67), fill=(235, 238, 244, 200))
    return body, draw, box


def _phone_screen(f: dict, kit: _Kit) -> Image.Image:
    """A call or voicemail screen."""
    body, draw, box = _phone(kit, f['clock'], (17, 20, 27))
    mid, white, grey = body.width / 2, (244, 246, 250, 255), (150, 158, 172, 255)
    inner = box[2] - box[0] - 90
    voicemail = f['mode'] == 'voicemail'
    state = {'incoming_call': 'Incoming call', 'outgoing_call': 'Calling…', 'on_call': 'On call',
             'voicemail': 'Voicemail'}[f['mode']]
    draw.text((mid, 142), state, font=kit.font('ui', 32, 500), fill=grey, anchor='mm')
    draw.text((mid, 212), f['name'], font=_fit_line(kit, f['name'], 'ui', 60, inner, 600), fill=white, anchor='mm')
    if f['detail']:
        draw.text((mid, 274), f['detail'], font=_fit_line(kit, f['detail'], 'ui', 32, inner, 400), fill=grey, anchor='mm')
    if voicemail:
        for n in range(48):
            height = 6 + 40 * abs(kit.rng.gauss(0, 0.5)) % 46
            x = box[0] + 50 + n * (inner - 10) / 47
            draw.line((x, 356 - height / 2, x, 356 + height / 2), fill=(96, 165, 250, 255) if n < 17 else (74, 82, 96, 255), width=5)
        text = f['transcript'] or 'No transcript available'
        room = box[3] - 60 - 430
        size = _fit(kit, 38, room, lambda s: len(_wrap(text, kit.font('ui', s, 400), inner)) * s * 1.4)
        font = kit.font('ui', size, 400)
        for n, line in enumerate(_wrap(text, font, inner)):
            draw.text((box[0] + 45, 424 + n * size * 1.4), line, font=font, fill=white if f['transcript'] else grey)
        return kit.place(body)
    cy = 470
    draw.ellipse((mid - 100, cy - 100, mid + 100, cy + 100), fill=(46, 53, 68, 255))
    draw.text((mid, cy), f['name'][:1].upper(), font=kit.font('ui', 92, 500), fill=(186, 194, 208, 255), anchor='mm')
    red, green = (214, 62, 58, 255), (52, 178, 92, 255)
    buttons = [(mid - 130, red, 0), (mid + 130, green, 125)] if f['mode'] == 'incoming_call' else [(mid, red, 0)]
    for x, colour, turn in buttons:
        y = box[3] - 130
        body.alpha_composite(_rounded((116, 116), 58, colour), (int(x - 58), int(y - 58)))
        icon = Image.new('RGBA', (320, 320), (0, 0, 0, 0))   # a handset, drawn large and scaled down
        hd = ImageDraw.Draw(icon)
        hd.arc((50, 110, 270, 330), 212, 328, fill=white, width=44)
        hd.rounded_rectangle((38, 150, 100, 206), 14, fill=white)
        hd.rounded_rectangle((220, 150, 282, 206), 14, fill=white)
        icon = icon.rotate(turn, Image.BICUBIC).resize((80, 80), Image.LANCZOS)
        body.alpha_composite(icon, (int(x - 40), int(y - 40)))
    return kit.place(body)


def _text_messages(f: dict, kit: _Kit) -> Image.Image:
    """A text-message thread, newest at the bottom."""
    body, draw, box = _phone(kit, f['clock'], (15, 17, 23))
    white = (244, 246, 250, 255)
    draw.text((body.width / 2, 132), f['contact'], font=_fit_line(kit, f['contact'], 'ui', 38, 460, 600), fill=white, anchor='mm')
    draw.line((box[0], 176, box[2], 176), fill=(48, 54, 66, 255), width=2)
    bottom = box[3] - 104
    draw.rounded_rectangle((box[0] + 28, bottom + 14, box[2] - 28, bottom + 74), 30, outline=(66, 74, 90, 255), width=2)
    draw.text((box[0] + 56, bottom + 44), 'Message', font=kit.font('ui', kit.min_font, 400), fill=(110, 118, 134, 255), anchor='lm')
    limit = box[2] - box[0] - 120

    def layout(size: int) -> tuple[float, list]:
        font = kit.font('ui', size, 400)
        y, out = 0, []
        for m in f['messages']:
            lines = _wrap(m['text'], font, limit - 44)
            tall = len(lines) * size * 1.24 + 24
            out.append((y, tall, m['sender'], lines, max(font.getlength(x) for x in lines) + 44))
            y += tall + 12
        return y, [font, out]
    size = _fit(kit, 36, bottom - 196, lambda s: layout(s)[0])
    total, (font, items) = layout(size)
    start = min(200, bottom - total)
    for y, tall, sender, lines, wide in items:
        mine = sender == 'me'
        x = box[2] - 28 - wide if mine else box[0] + 28
        body.alpha_composite(_rounded((int(wide), int(tall)), 28, (38, 98, 214, 255) if mine else (50, 56, 69, 255)),
                             (int(x), int(start + y)))
        for n, line in enumerate(lines):
            draw.text((x + 22, start + y + 10 + n * size * 1.24), line, font=font, fill=white)
    return kit.place(body)


def _record(f: dict, kit: _Kit) -> Image.Image:
    """A window of an old office database."""
    w = 1360
    h = min(kit.height - 2 * kit.margin - 40, 178 + 92 * len(f['rows']) + 90)
    card = _rounded((w, h), 10, (198, 202, 206, 255))
    draw, ink = ImageDraw.Draw(card), (24, 28, 34, 255)
    draw.rounded_rectangle((4, 4, w - 5, 66), 8, fill=(38, 58, 92, 255))
    draw.text((26, 35), f['window_title'], font=_fit_line(kit, f['window_title'], 'ui', 32, w - 230, 600),
              fill=(238, 242, 248, 255), anchor='lm')
    for n, mark in enumerate(('–', '□', '×')):
        x = w - 156 + n * 50
        draw.rectangle((x, 15, x + 40, 55), fill=(198, 202, 206, 255), outline=(120, 126, 134, 255))
        draw.text((x + 20, 35), mark, font=kit.font('ui', 28, 600), fill=ink, anchor='mm')
    draw.text((44, 122), f['heading'].upper(), font=_fit_line(kit, f['heading'].upper(), 'ui', 42, w - 88, 700), fill=ink, anchor='lm')
    draw.line((44, 160, w - 44, 160), fill=(120, 126, 134, 255), width=3)
    row = min(92, (h - 86 - 178) / len(f['rows']))
    label_font = kit.font('ui', 30, 500)
    column = max(label_font.getlength(r['label']) for r in f['rows']) + 84
    for n, r in enumerate(f['rows']):
        y = 178 + n * row
        draw.text((column - 20, y + row / 2), r['label'], font=label_font, fill=(60, 66, 76, 255), anchor='rm')
        draw.rectangle((column, y + 7, w - 44, y + row - 7), fill=(250, 251, 250, 255), outline=(122, 128, 136, 255), width=2)
        draw.text((column + 20, y + row / 2), r['value'], fill=ink, anchor='lm',
                  font=_fit_line(kit, r['value'], 'mono', 38, w - 44 - column - 36))
    draw.line((4, h - 62, w - 5, h - 62), fill=(150, 156, 164, 255), width=2)
    draw.text((26, h - 32), f['status'] or 'Ready', font=_fit_line(kit, f['status'] or 'Ready', 'ui', 28, w - 60, 400),
              fill=(60, 66, 76, 255), anchor='lm')
    lines = np.zeros((h, w), 'uint8')
    lines[::3] = 13   # faint scan lines, as on an old monitor
    card.alpha_composite(Image.merge('RGBA', [Image.new('L', (w, h), 0)] * 3 + [
        ImageChops.multiply(Image.fromarray(lines), card.getchannel('A'))]))
    return kit.place(card)


def _handwritten_note(f: dict, kit: _Kit) -> Image.Image:
    """A torn, ruled notebook page with handwriting."""
    w, h, left = 1000, kit.height - 2 * kit.margin, 130
    sheet, draw_h = kit.paper(w, h, (236, 230, 210), 0.9), h - (150 if f['signature'] else 60)
    size = _fit(kit, 84, draw_h - 70, lambda s: len(_wrap(f['text'], kit.font('hand', s, 600), w - left - 70)) * s * 1.12)
    size = max(size, 40)
    step = size * 1.12
    ruled = ImageDraw.Draw(sheet)
    y = 70 + step
    while y < h - 30:
        ruled.line((0, y, w, y), fill=(168, 186, 204, 255), width=2)
        y += step
    ruled.line((left - 26, 0, left - 26, h), fill=(206, 130, 126, 255), width=2)
    layer = Image.new('RGBA', (w, h), (0, 0, 0, 0))
    draw, font, ink = ImageDraw.Draw(layer), kit.font('hand', size, 600), (30, 36, 72, 255)
    lines = _wrap(f['text'], font, w - left - 70)
    for n, line in enumerate(lines):
        x = left + kit.rng.uniform(-6, 8)
        for word in line.split():
            draw.text((x, 70 + (n + 1) * step - 8 + kit.rng.uniform(-3, 3)), word, font=font, fill=ink, anchor='ls')
            x += font.getlength(word + ' ')
    if f['signature']:
        draw.text((w - 80, h - 62), f['signature'], font=_fit_line(kit, f['signature'], 'signature', 54, 600), fill=ink, anchor='rs')
    kit.ink(sheet, layer, 0.12)
    torn = Image.new('L', (w, h), 255)
    points = [(x, 6 + kit.rng.uniform(0, 13)) for x in range(0, w + 12, 12)]
    ImageDraw.Draw(torn).polygon([(0, 0), *points, (w, 0)], fill=0)
    sheet.putalpha(torn)
    return kit.place(sheet, 1.8)


_DRAW = {'typed_log': _typed_log, 'paper_form': _paper_form, 'phone_screen': _phone_screen,
         'text_messages': _text_messages, 'record': _record, 'handwritten_note': _handwritten_note}


def render_artifact(template: str, fields: dict, target: Path, config: dict, job_id: str = '-') -> dict:
    """
    Draw one artifact.

    Args:
        template: Key of TEMPLATES.
        fields: Its fields.
        target: PNG to write (replaced only when the drawing succeeded).
        config: Merged channel config.
        job_id: Job id for the log.

    Returns:
        dict: {"success": True, "output_path", "fields"} or {"success": False, "error"}
    """
    started = time.monotonic()
    try:
        fields = clean_fields(template, fields)
        image = _DRAW[template](fields, _Kit(config, zlib.crc32(repr((template, fields)).encode())))
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix('.png.tmp')
        image.save(tmp, 'PNG')
        tmp.replace(target)
    except (ValueError, OSError) as e:
        logger.error(f'[JOB {job_id}] Artifact {template} failed: {e}', exc_info=True)
        return {'success': False, 'error': str(e)}
    logger.info(f'[JOB {job_id}] File created: {target} ({target.stat().st_size / 1_048_576:.2f} MB, '
                f'{time.monotonic() - started:.1f}s)')
    return {'success': True, 'output_path': target.as_posix(), 'fields': fields}

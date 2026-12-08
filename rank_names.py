"""Render multilingual nicknames with the installed fallback fonts."""
from functools import lru_cache
from pathlib import Path
import unicodedata

from PIL import Image, ImageDraw, ImageFont
import regex

FALLBACKS = (
    '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
    '/usr/share/fonts/truetype/freefont/FreeSans.ttf',
    '/usr/share/fonts/opentype/tlwg/Loma.otf',
    '/usr/share/fonts/opentype/unifont/unifont.otf',
    '/usr/share/fonts/opentype/unifont/unifont_upper.otf',
)
EMOJI = '/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf'


@lru_cache(maxsize=32)
def load_font(path, size):
    return ImageFont.truetype(path, size) if Path(path).is_file() else None


@lru_cache(maxsize=8192)
def visible_glyph(font, char):
    if char.isspace() or unicodedata.category(char) == 'Cf' or char in ('\ufe0e','\ufe0f'):
        return True
    mask = font.getmask(char)
    missing = font.getmask('\U0010ffff')
    return mask.size != missing.size or bytes(mask) != bytes(missing)


def glyphs(font, name):
    fonts = [font] + [fallback for path in FALLBACKS if (fallback := load_font(path, font.size))]
    emoji = load_font(EMOJI, 109)
    for cluster in regex.findall(r'\X',name):
        chosen = next((test for test in fonts if all(visible_glyph(test,char) for char in cluster)),None)
        if chosen:
            yield cluster,chosen,False
        elif emoji and all(visible_glyph(emoji,char) for char in cluster):
            yield cluster,emoji,True
        else:
            safe = unicodedata.normalize('NFKC',cluster)
            chosen = next((test for test in fonts if all(visible_glyph(test,char) for char in safe)),None)
            yield (safe,chosen,False) if chosen else ('·',font,False)


def draw_name(image, xy, nickname, primary, width=350):
    draw = ImageDraw.Draw(image)
    x,y = xy
    end = x + width
    for text,font,color in glyphs(primary,nickname):
        if color:
            l,t,r,b = font.getbbox(text)
            sprite = Image.new('RGBA',(max(1,r-l),max(1,b-t)))
            ImageDraw.Draw(sprite).text((-l,-t),text,font=font,embedded_color=True)
            sprite.thumbnail((primary.size+4,primary.size+4))
            span = sprite.width
        else:
            span = draw.textlength(text,font=font)
        if x + span > end - 15:
            draw.text((x,y),'…',font=primary,fill='#29382f',anchor='lt')
            break
        if color:
            image.paste(sprite,(round(x),y),sprite)
        else:
            draw.text((x,y),text,font=font,fill='#29382f',anchor='lt')
        x += span

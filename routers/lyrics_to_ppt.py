import os
import re
import math
import io
from typing import Optional
from urllib.parse import quote
import requests
from fastapi import APIRouter
from fastapi.responses import Response
from pydantic import BaseModel
from pptx import Presentation
from pptx.util import Inches, Pt
from pptx.dml.color import RGBColor
from pptx.enum.text import PP_ALIGN
import lyricsgenius

router = APIRouter()

# Načtení tokenu výhradně z prostředí (.env)
GENIUS_TOKEN = os.getenv("GENIUS_TOKEN", "").strip()

class SearchRequest(BaseModel):
    interpret: str
    pisen: str

class PPTXRequest(BaseModel):
    text_pisne: str
    max_radku: int = 4
    nazev_souboru: str = "Píseň"
    tema: str = "dark" # "dark", "light", "stage"

def _vycistit_text(text: str) -> str:
    """Sjednotí konce řádků, odstraní časové značky [mm:ss.xx] a zbytečné prázdné řádky."""
    vycisteny = text.replace('\r\n', '\n')
    vycisteny = re.sub(r"^\[\d{2}:\d{2}(?:\.\d{2,3})?\]\s*", "", vycisteny, flags=re.MULTILINE)
    vycisteny = re.sub(r'\n{3,}', '\n\n', vycisteny)
    return vycisteny.strip()


def _hledat_lrclib(pisen: str, interpret: str) -> Optional[dict]:
    """Vyhledá text písně přes oficiální JSON API LRCLIB."""
    headers = {"User-Agent": "YLeventdeck/3.0 (https://yleventdeck.cloud)"}
    dotazy = []
    if interpret:
        dotazy.append({"track_name": pisen, "artist_name": interpret})
        dotazy.append({"q": f"{interpret} {pisen}"})
    else:
        dotazy.append({"q": pisen})

    for params in dotazy:
        try:
            res = requests.get(
                "https://lrclib.net/api/search",
                params=params,
                headers=headers,
                timeout=10,
            )
            if not res.ok:
                continue
            polozky = res.json()
            if not isinstance(polozky, list):
                continue

            for item in polozky:
                surovy = (item.get("plainLyrics") or "").strip() or (item.get("syncedLyrics") or "").strip()
                if not surovy:
                    continue
                vycisteny = _vycistit_text(surovy)
                if vycisteny:
                    return {
                        "text": vycisteny,
                        "nazev": item.get("trackName") or pisen,
                        "umelec": item.get("artistName") or interpret,
                        "zdroj": "LRCLIB",
                    }
        except Exception:
            continue

    return None


def _hledat_lyrics_ovh(pisen: str, interpret: str) -> Optional[dict]:
    """Záložní vyhledání textu přes API lyrics.ovh (vyžaduje interpreta)."""
    if not interpret:
        return None
    try:
        url = f"https://api.lyrics.ovh/v1/{quote(interpret)}/{quote(pisen)}"
        res = requests.get(url, timeout=8)
        if not res.ok:
            return None
        data = res.json()
        surovy = (data.get("lyrics") or "").strip()
        if not surovy:
            return None
        vycisteny = _vycistit_text(surovy)
        if vycisteny:
            return {
                "text": vycisteny,
                "nazev": pisen,
                "umelec": interpret,
                "zdroj": "lyrics.ovh",
            }
    except Exception:
        pass
    return None


@router.post("/vyhledat-text")
def search_lyrics(req: SearchRequest):
    """
    Vyhledá text písně (primárně LRCLIB API, dále lyrics.ovh a volitelně Genius)
    a vyčistí nežádoucí značky.
    """
    pisen = req.pisen.strip()
    interpret = req.interpret.strip() if req.interpret else ""

    if not pisen:
        return {"chyba": "Zadej název písně."}

    # 1. Primární zdroj: LRCLIB JSON API (funguje spolehlivě i z VPS datacentra)
    vysledek = _hledat_lrclib(pisen, interpret)
    if vysledek:
        return vysledek

    # 2. Záložní zdroj: lyrics.ovh
    vysledek = _hledat_lyrics_ovh(pisen, interpret)
    if vysledek:
        return vysledek

    # 3. Poslední záloha: Genius (může být blokován Cloudflarem z VPS IP)
    if GENIUS_TOKEN:
        try:
            genius = lyricsgenius.Genius(GENIUS_TOKEN, verbose=False, timeout=8)
            song_data = genius.search_song(pisen, interpret)

            if song_data and song_data.lyrics:
                text = song_data.lyrics
                text = re.sub(r"^\d+ Contributors", "", text)
                text = re.sub(r"^.*?Lyrics", "", text, flags=re.DOTALL) if "Lyrics" in text[:60] else text
                text = re.sub(r"\[.*?\]", "", text)
                text = re.sub(r"\d*Embed$", "", text)
                vycisteny = _vycistit_text(text)
                if vycisteny:
                    return {
                        "text": vycisteny,
                        "nazev": song_data.title,
                        "umelec": song_data.artist,
                        "zdroj": "Genius",
                    }
        except Exception:
            pass

    return {"chyba": "Píseň nebyla nalezena. Zkus upřesnit název/interpreta nebo vlož text ručně."}

@router.post("/vytvorit-prezentaci")
def create_pptx(req: PPTXRequest):
    """
    Převede zadaný text písně na PowerPoint prezentaci (.pptx) v poměru 16:9.
    Vytvoří se přímo v paměti RAM a odešle uživateli bez ukládání na disk.
    """
    blocks = req.text_pisne.split("\n\n")
    blocks = [b.strip() for b in blocks if b.strip()]

    if not blocks:
        return {"chyba": "Žádný text k převodu."}

    prs = Presentation()
    prs.slide_width = Inches(13.333) # 16:9 širokoúhlý formát
    prs.slide_height = Inches(7.5)

    # Barvy podle zvoleného tématu
    if req.tema == "light":
        bg_color = RGBColor(248, 250, 252)
        font_color = RGBColor(15, 23, 42)
    elif req.tema == "stage":
        bg_color = RGBColor(10, 10, 15)
        font_color = RGBColor(250, 204, 21) # Žluté pódium
    else: # dark default
        bg_color = RGBColor(0, 0, 0)
        font_color = RGBColor(255, 255, 255)

    def add_slide(text_content):
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        slide.background.fill.solid()
        slide.background.fill.fore_color.rgb = bg_color
        
        txBox = slide.shapes.add_textbox(Inches(0.8), Inches(0.8), Inches(11.7), Inches(5.9))
        tf = txBox.text_frame
        tf.word_wrap = True
        
        lines = text_content.strip().splitlines()
        for idx, line in enumerate(lines):
            p = tf.paragraphs[0] if idx == 0 else tf.add_paragraph()
            p.text = line
            p.font.size = Pt(42)
            p.font.name = 'Arial'
            p.font.bold = True
            p.font.color.rgb = font_color
            p.alignment = PP_ALIGN.CENTER

    for block in blocks:
        lines = block.splitlines()
        if len(lines) <= req.max_radku:
            add_slide("\n".join(lines))
        else:
            num_parts = math.ceil(len(lines) / req.max_radku)
            chunk_size = math.ceil(len(lines) / num_parts)
            for i in range(0, len(lines), chunk_size):
                chunk = lines[i: i + chunk_size]
                add_slide("\n".join(chunk))

    # Uložení do paměťového streamu
    ppt_stream = io.BytesIO()
    prs.save(ppt_stream)
    ppt_stream.seek(0)

    bezpecny_nazev = quote(f"{req.nazev_souboru}.pptx")

    return Response(
        content=ppt_stream.read(),
        media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{bezpecny_nazev}"}
    )

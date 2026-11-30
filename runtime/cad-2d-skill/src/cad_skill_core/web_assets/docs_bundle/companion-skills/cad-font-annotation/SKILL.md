---
name: cad-font-annotation
description: Use when CAD text or annotations involve SHX/TTF fonts, BigFont pairing (gbenor.shx + gbcbig.shx), FangSong, Chinese/Unicode garbled text or question marks (???), AutoCAD control codes (%%c/%%d/%%p), diameter symbol disambiguation (⌀ U+2300 vs Φ U+03A6 vs Ø U+00D8), or font licensing boundaries (CAD 字体与符号专项：中文乱码问号排查、SHX 大字体配对、仿宋映射、直径公差符号转义与本地/分发授权核验).
---

# CAD Font & Engineering Symbol Annotation (`v2.14.0`)

Keep requested Unicode text unchanged, prevent garbled CJK or `???` missing-glyph boxes across both headless TTF renderers and native AutoCAD/ZWCAD/GstarCAD SHX engines, and separate **local drawing delivery** from **font file redistribution/bundling**.

## 1. Practical CAD font, SHX BigFont & symbol rules

### A. SHX Simplex + BigFont (`gbenor.shx` + `gbcbig.shx`) vs TrueType (`FangSong` / `msyh.ttc`)
- **Native AutoCAD / ZWCAD / GstarCAD SHX pairing**: GB/T CAD templates pair a single-byte Roman/engineering SHX font in DXF `STYLE` group code `3` (`gbenor.shx` upright or `gbeitc.shx` italic per `GB/T 14691`) with a Chinese BigFont in DXF `STYLE` group code `4` (`gbcbig.shx` or `hztxt.shx`):
  ```python
  doc.styles.add("GB_SHX", font="gbenor.shx", dxfattribs={"bigfont": "gbcbig.shx", "width": 0.70})
  ```
  Because `.shx` shape files have no Unicode `cmap` table inspectable by `fontTools`, `FontFace.is_shx` is `True` and `requires_render_verification` remains `True` until verified by native CAD plot/readback or paired with a verified TTF preview map (`build_auto_style_font_map`).
- **Headless SVG/PNG/PDF rendering & GB/T 长仿宋 TTF**: Headless `ezdxf` + `matplotlib` preview rendering requires a local `.ttf`/`.ttc`/`.otf` font with verified `cmap` coverage. The project policy (`knowledge/drawing-rules/font-policy.yaml`) orders `Arial Unicode MS` → `FangSong` (`simfang.ttf`, GB/T 长仿宋) → `STFangsong` → `Microsoft YaHei` (`msyh.ttc`, covers superscripts `⁴³`) → `SimSun` → `gbcbig` / `gbenor`.

### B. Engineering symbol & AutoCAD control-code disambiguation (Critical!)
Never confuse look-alike diameter characters or mix raw control codes blindly across backends:

| Meaning | Canonical Unicode | AutoCAD Control Code | Font Coverage Pitfall on Windows / CAD |
| --- | --- | --- | --- |
| **Engineering Diameter Sign** | `⌀` (`U+2300`) | `%%c` (in `TEXT` / `DIMENSION`) | Missing in Windows `simfang.ttf`, `simhei.ttf`, `simsun.ttc`, and `msyh.ttc`! Present in `Arial Unicode MS` / `DejaVu Sans` / `Unifont`. |
| **GB/T Common Diameter / Steel Grade** | `Φ` (`U+03A6`, Greek Capital Phi) | `\U+03A6` or literal `Φ` | **Supported in almost all Chinese TTFs** (`simfang.ttf`, `msyh.ttc`, `simsun.ttc`, `simhei.ttf`) and `gbcbig.shx`. Safe for headless CJK rendering when `U+2300` is absent in a chosen CJK font. |
| **Nordic Vowel (DO NOT USE as ⌀!)** | `Ø` (`U+00D8`, Latin Capital O with Stroke) | — | **A Scandinavian letter, NOT a diameter symbol!** Missing in `simfang.ttf` (`FangSong`) and `gbcbig.shx` (renders as `?`), and has wrong stroke slant/metrics. |
| **Math Empty Set (DO NOT USE as ⌀!)** | `∅` (`U+2205`) | — | Mathematical empty set; often missing or mis-proportioned in CAD fonts. |
| **Plus-Minus & Degree** | `±` (`U+00B1`), `°` (`U+00B0`) | `%%p` (`±`), `%%d` (`°`) | `ezdxf` translates `%%c`/`%%p`/`%%d` in `TEXT`/`DIMENSION`, whereas raw `MTEXT` prefers literal Unicode (`±`, `°`, `Φ`/`⌀`). |
| **Superscripts (`10⁴ m³/d`)** | `⁴` (`U+2074`), `³` (`U+00B3`) | `{\H0.7x;\S4^;}` in `MTEXT` | Missing in `simhei.ttf`! Always prefer `msyh.ttc` (`Microsoft YaHei`) or `Arial Unicode MS` when rendering Unicode superscripts. |

## 2. Resolution & verification contract

1. Preserve the exact requested Unicode string and its ordered `U+XXXX` code points unless the user explicitly authorizes a symbol normalization (recorded separately via `substitution_authorized`).
2. Build search roots with `cad_skill_core.fonts.build_font_search_roots(autocad_roots=..., windows_roots=...)` (keeping AutoCAD `Fonts/` ahead of `C:\Windows\Fonts`), then call `discover_fonts(roots)` and `load_font_policy` (via `cad_skill_core.web_assets.resolve_knowledge_dir() / "drawing-rules/font-policy.yaml"`).
3. Call `resolve_font(exact_text, inventory, policy)`. If `MissingGlyphError` is raised, report every missing character, `U+XXXX` code point, and `attempted_fonts`—never silently drop glyphs or emit `.notdef` / `□` / `?`.
4. **Separate Local Delivery vs Font Redistribution/Bundling Rights**:
   - **Local CAD / PDF / PNG drawing delivery (`release_allowed` / `local_delivery_allowed`)**: Requires `local_use_authorized: true`, `inventory_coverage: "complete"`, zero `missing_glyphs`, and all five render-evidence booleans `true` (`dxf_reopened`, `preview_rendered`, `published_outputs_reopened`, `glyphs_verified`, `backend_exact`). Locally licensed OS/AutoCAD fonts (`msyh.ttc`, `simfang.ttf`, `ARIALUNI.ttf`) **ARE allowed** to produce verified local drawings/previews without redistributing the `.ttf` file!
   - **Packaging or redistributing font files (`font_bundling_authorized`)**: `true` **only** when every selected font explicitly carries `redistribution_authorized: true` AND `bundling_authorized: true` (e.g., OFL/Apache/GPL+FE fonts such as Noto Sans CJK, DejaVu Sans, GNU Unifont). **Never copy or bundle proprietary Windows or AutoCAD `.ttf`/`.ttc`/`.shx` files into a Git repo or wheel.**

## 3. Authoritative machine-readable handoff (`FontVerificationDecision/v2`)

When downstream automation requests a strict JSON handoff, emit one standard JSON object (no `NaN`/`Infinity`, no duplicate keys):

```json
{
  "schema": "FontVerificationDecision/v2",
  "requested_text": "exact unchanged Unicode string",
  "requested_codepoints": ["U+XXXX"],
  "status": "failed | unverified | verified",
  "release_allowed": true,
  "local_delivery_allowed": true,
  "font_bundling_authorized": false,
  "inventory_coverage": "candidate | missing | complete",
  "missing_glyphs": [],
  "substitution_authorized": false,
  "substitution_applied": false,
  "shx_bigfont_pair": null,
  "font_attempts": [
    {
      "font": "FangSong",
      "source": "windows-fonts",
      "provenance": "C:\\Windows\\Fonts\\simfang.ttf",
      "license": {
        "description": "Locally installed OS font; authorized for local rendering, never bundled/redistributed",
        "local_use_authorized": true,
        "redistribution_authorized": false,
        "bundling_authorized": false
      },
      "attempted": true,
      "selected": true,
      "fallback": false,
      "outcome": "complete-coverage"
    }
  ],
  "verification_required": "verified",
  "evidence": {
    "dxf_reopened": true,
    "preview_rendered": true,
    "published_outputs_reopened": true,
    "glyphs_verified": true,
    "backend_exact": true
  }
}
```

### Cross-field invariants
- `inventory_coverage == "missing"` iff `missing_glyphs` is non-empty → forces `status: "failed"`, `release_allowed: false`, `local_delivery_allowed: false`.
- `status == "verified"` and `release_allowed == true` (`local_delivery_allowed == true`) require `inventory_coverage == "complete"`, empty `missing_glyphs`, all five `evidence` booleans `true`, and `local_use_authorized == true` on every selected font.
- `font_bundling_authorized` is `true` iff at least one font is selected and **every** selected font has both `redistribution_authorized: true` and `bundling_authorized: true`. `font_bundling_authorized: false` does **not** block `release_allowed` for local drawing/PDF/PNG generation; it strictly blocks copying font binaries into redistributable packages.

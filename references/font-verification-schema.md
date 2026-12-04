# Authoritative Font Verification Handoff Schema (`FontVerificationDecision/v2`)

When downstream CAD automation or acceptance tooling requests a strict machine-readable font verification handoff from `cad-font-annotation`, emit one standard JSON object (no `NaN`/`Infinity`, no duplicate keys):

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

## Cross-Field Invariants

- `inventory_coverage == "missing"` iff `missing_glyphs` is non-empty -> forces `status: "failed"`, `release_allowed: false`, `local_delivery_allowed: false`.
- `status == "verified"` and `release_allowed == true` (`local_delivery_allowed == true`) require `inventory_coverage == "complete"`, empty `missing_glyphs`, all five `evidence` booleans `true`, and `local_use_authorized == true` on every selected font.
- `font_bundling_authorized` is `true` iff at least one font is selected and **every** selected font has both `redistribution_authorized: true` and `bundling_authorized: true`. `font_bundling_authorized: false` does **not** block `release_allowed` for local drawing/PDF/PNG generation; it strictly blocks copying proprietary font binaries into redistributable packages or Git repositories.

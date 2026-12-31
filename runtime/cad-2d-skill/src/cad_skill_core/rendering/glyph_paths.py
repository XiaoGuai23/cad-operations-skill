"""Keep the winding of font contours separate from DXF hatch island detection."""
from ezdxf.addons.drawing.matplotlib import MatplotlibBackend
from ezdxf.addons.drawing.recorder import Recorder
from ezdxf.addons.drawing.unified_text_renderer import UnifiedTextRenderer
from ezdxf.fonts.font_manager import get_ttf_font_face
from ezdxf.lldxf.validator import make_table_key
from ezdxf.npshapes import to_matplotlib_path
from matplotlib.patches import PathPatch


_TEXT_TYPES = {"TEXT", "MTEXT", "ATTRIB", "ATTDEF"}
# Player does not replay enter_entity/exit_entity. A non-hex handle on the internal
# preview recording carries the glyph classification across copies and cropping.
_GLYPH = "text:"


class GlyphAwareRecorder(Recorder):
    def __init__(self):
        super().__init__()
        self._entity_types = []

    def enter_entity(self, entity, properties):
        self._entity_types.append(entity.dxftype())

    def exit_entity(self, entity):
        self._entity_types.pop()

    def draw_filled_paths(self, paths, properties):
        if self._entity_types and self._entity_types[-1] in _TEXT_TYPES:
            properties = properties._replace(handle=_GLYPH + str(properties.handle))
        super().draw_filled_paths(paths, properties)


class GlyphAwareMatplotlibBackend(MatplotlibBackend):
    def draw_filled_paths(self, paths, properties):
        recorded_text = str(properties.handle).startswith(_GLYPH)
        direct_text = self.entity_stack and self.entity_stack[-1][0].dxftype() in _TEXT_TYPES
        if not (recorded_text or direct_text):
            return super().draw_filled_paths(paths, properties)
        # Font contours are already oriented for nonzero fill. The bounding boxes
        # of the two counters in e.g. Ø overlap, confusing geometric hole detection.
        self.ax.add_patch(PathPatch(
            to_matplotlib_path(paths, detect_holes=False),
            color=properties.color, linewidth=0, fill=True, zorder=self._get_z(),
        ))


class _CheckedOutlineText(UnifiedTextRenderer):
    """Check actual plotted runs, including virtual text reached through INSERT and DIMENSION."""

    def __init__(self):
        super().__init__()
        self.missing: set[int] = set()
        self.failure = None

    def get_text_glyph_paths(self, text, font_face, cap_height=1.0):
        try:
            font = self.get_font(font_face)
            cmap = getattr(getattr(font, "glyph_cache", None), "cmap", None)
            if cmap is not None:
                self.missing.update(ord(c) for c in text if c.isprintable() and not c.isspace()
                                    and cmap.get(ord(c)) in (None, ".notdef"))
            return super().get_text_glyph_paths(text, font_face, cap_height)
        except (RuntimeError, ValueError) as exc:
            # The drawing pipeline catches these exceptions and skips the entire run.
            self.failure = exc
            raise

    def verify(self):
        if self.missing:
            codes = ", ".join(f"U+{cp:04X}" for cp in sorted(self.missing)[:16])
            raise ValueError(f"Missing glyphs in independent PDF outlines: {codes}")
        if self.failure is not None:
            raise ValueError("Independent PDF could not render a text run") from self.failure


def draw_checked_outline_layout(doc, layout, backend, config):
    """Render under the caller's font lock. Bind only the rendering context, never the DXF styles."""
    from ezdxf.addons.drawing import RenderContext
    from cad_skill_core.fonts.style_map import verified_style_replacements
    from cad_skill_core.rendering import preview
    from cad_skill_core.rendering.deterministic_hatch import DeterministicFrontend

    bindings = tuple(
        preview._FontBinding(name, doc.styles.get(name).dxf.font, path, path.name, chars)
        # Bind verified declarations as well as substitutions. ezdxf's local
        # font cache can be stale (e.g. a font was installed after first start).
        for name, (path, chars) in verified_style_replacements(doc, include_declared=True).items()
    )
    snapshot = preview._snapshot_font_caches(bindings)
    try:
        context = RenderContext(doc, export_mode=True)
        for binding in bindings:
            preview._bind_exact_backend_font(binding)
            context.fonts[make_table_key(binding.role)] = get_ttf_font_face(binding.path)
        frontend = DeterministicFrontend(context, backend, config=config)
        # Use a fresh engine: the library default caches fonts across drawings.
        engine = _CheckedOutlineText()
        frontend.pipeline.text_engine = engine
        frontend.draw_layout(layout)
        engine.verify()
        for binding in bindings:
            preview._verify_bound_backend_font(binding)
        return [{"layout": layout.name, "style": b.role, "requested": b.font, "selected": b.selected}
                for b in bindings]
    finally:
        preview._restore_font_caches(snapshot, bindings)

"""Recover painted PDF paths, including nested Form XObjects."""
from pypdf import PdfReader
from pypdf.generic import ContentStream

from .mechanical_trace import matrix, point


def extract(stream, number, sheet):
    reader = PdfReader(stream)
    page = reader.pages[number-1]
    if page.rotation:
        page.transfer_rotation_to_content()
    box = page.cropbox
    k = float(page.user_unit)*25.4/72
    base = matrix(k, 0, 0, k, -float(box.left)*k, -float(box.bottom)*k)
    remaining = 1000000

    def walk(content, resources, transform, names, dashed=False):
        nonlocal remaining
        if len(names) > 16:
            raise ValueError("excessive PDF form nesting")
        state, paths = [], []
        inline_index = 0
        here = start = None

        def pt(values):
            return point(transform, *values)

        def line(end):
            nonlocal here
            if here is not None:
                paths.append((here, end))
            here = end

        def paint():
            layer = "DASHED_SOURCE" if dashed else "VECTOR"
            curves = []
            for seg in paths:
                if curves and (len(seg) != 4 or seg[0] != curves[-1][-1] or len(curves) >= 16):
                    sheet.curves(curves, layer)
                    curves = []
                if len(seg) == 4:
                    curves.append(seg)
                else:
                    sheet.line(*seg, layer)
            if curves:
                sheet.curves(curves, layer)

        for args, op in ContentStream(content, reader).operations:
            remaining -= 1
            if remaining < 0:
                raise ValueError("PDF operation limit exceeded")
            if op == b"q":
                state.append((transform, dashed))
            elif op == b"Q" and state:
                transform, dashed = state.pop()
            elif op == b"cm":
                transform = transform @ matrix(*args)
            elif op == b"d":
                dashed = bool(args[0])
            elif op == b"m":
                start = here = pt(args)
            elif op == b"l":
                line(pt(args))
            elif op == b"re":
                x, y, w, h = map(float, args)
                start = here = pt((x, y))
                for p in ((x+w, y), (x+w, y+h), (x, y+h), (x, y)):
                    line(pt(p))
            elif op in (b"c", b"v", b"y") and here is not None:
                end = pt(args[-2:])
                paths.append((here, here if op == b"v" else pt(args[:2]),
                              end if op == b"y" else pt(args[-4:-2]), end))
                here = end
            elif op == b"h" and start is not None:
                line(start)
            elif op in (b"S", b"s", b"B", b"B*", b"b", b"b*", b"n", b"f", b"F", b"f*"):
                if op in (b"s", b"b", b"b*") and start is not None:
                    line(start)
                if op != b"n":
                    if op not in (b"s", b"S"):
                        sheet.warnings.add("Fills represented as boundaries; verify hatching and masks")
                    paint()
                paths.clear()
                start = here = None
            elif op == b"Do":
                obj = resources["/XObject"][args[0]]
                keys = names+[args[0]]
                if obj["/Subtype"] == "/Form":
                    walk(obj, obj["/Resources"] if "/Resources" in obj else resources,
                         transform @ matrix(*obj.get("/Matrix", [])), keys, dashed)
                elif obj["/Subtype"] == "/Image":
                    if int(obj["/Width"])*int(obj["/Height"]) > 40000000:
                        raise ValueError("image too large")
                    image = page.images[keys].image
                    sheet.image(image, transform @ matrix(1, 0, 0, -1, 0, 1))
            elif op in (b"W", b"W*"):
                sheet.warnings.add("Clipping requires visual review")
            elif op == b"INLINE IMAGE":
                if names:
                    sheet.warnings.add("Inline image in nested Form requires manual review")
                else:
                    image = page.images[f"~{inline_index}~"].image
                    inline_index += 1
                    sheet.image(image, transform @ matrix(1, 0, 0, -1, 0, 1))
            elif op in (b"Tj", b"TJ", b"'", b'"'):
                sheet.warnings.add("Rebuild text and dimensions separately")
    if page.get_contents() is not None:
        walk(page.get_contents(), page["/Resources"], base, [])

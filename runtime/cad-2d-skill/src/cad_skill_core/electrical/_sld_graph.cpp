// Optional SLD geometry kernels. All arrays belong to the caller and remain
// pinned under the GIL. None asks the caller to use its NumPy implementation.
#define PY_SSIZE_T_CLEAN
#define NOMINMAX
#include <Python.h>
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <limits>
#include <vector>

namespace {
using Index = std::int32_t;
using Indices = std::vector<Index>;
constexpr size_t max_rows = 5000000;

template<class T, char Format, int Width = 1>
struct Array {
    Py_buffer view{};
    size_t size = 0;
    Array() = default;
    Array(const Array&) = delete;
    ~Array() { if (view.obj) PyBuffer_Release(&view); }

    bool read(PyObject* obj) {
        if (PyObject_GetBuffer(obj, &view, PyBUF_C_CONTIGUOUS | PyBUF_FORMAT) < 0) {
            PyErr_Clear();
            return false;
        }
        if (view.ndim != (Width == 1 ? 1 : 2) || !view.shape ||
            (Width != 1 && view.shape[1] != Width) ||
            view.shape[0] < 0 || size_t(view.shape[0]) > max_rows ||
            view.itemsize != sizeof(T) || !view.format ||
            // NumPy also exports native 32-bit indices as 'l' on Windows.
            (view.format[0] != Format &&
             !(Format == 'i' && sizeof(long) == sizeof(T) && view.format[0] == 'l')) ||
            view.format[1] != '\0' ||
            !PyBuffer_IsContiguous(&view, 'C')) return false;
        size = size_t(view.shape[0]);
        return view.len >= 0 && size_t(view.len) == size * Width * sizeof(T) &&
               (!size || (view.buf && reinterpret_cast<uintptr_t>(view.buf) % alignof(T) == 0));
    }

    const T* row(size_t i) const { return static_cast<const T*>(view.buf) + Width * i; }
    T operator[](size_t i) const {
        T value;
        std::memcpy(&value, static_cast<const char*>(view.buf) + sizeof(T) * i, sizeof(T));
        return value;
    }
};

using Rows = Array<double, 'd', 4>;
using Ids = Array<Index, 'i'>;
using Flags = Array<unsigned char, '?'>;

bool valid(const Rows& input) {
    for (size_t i = 0; i < input.size; ++i)
        for (int k = 0; k < 4; ++k)
            if (!(std::abs(input.row(i)[k]) < 1e50)) return false;
    return true;
}

bool sorted_boxes(const Rows& rows, const Ids& ids) {
    if (rows.size != ids.size || !valid(rows)) return false;
    for (size_t i = 0; i < rows.size; ++i) {
        const auto b = rows.row(i);
        if (size_t(ids[i]) >= rows.size || b[0] > b[2] || b[1] > b[3] ||
            (i && b[0] < rows.row(i - 1)[0])) return false;
    }
    return true;
}

// Two equal length, row-major arrays for np.frombuffer. Every caller bounds
// the element count before allocating its result.
template<class T>
PyObject* two_rows(const std::vector<T>& a, const std::vector<T>& b) {
    const auto bytes = a.size() * sizeof(T);
    if (a.size() != b.size() || bytes > size_t(PY_SSIZE_T_MAX) / 2) Py_RETURN_NONE;
    PyObject* result = PyBytes_FromStringAndSize(nullptr, Py_ssize_t(bytes * 2));
    if (result && bytes) {
        char* dst = PyBytes_AS_STRING(result);
        std::memcpy(dst, a.data(), bytes);
        std::memcpy(dst + bytes, b.data(), bytes);
    }
    return result;
}

PyObject* pairs(PyObject* args) {
    PyObject *boxes, *order;
    double tol;
    if (!PyArg_ParseTuple(args, "OOd", &boxes, &order, &tol)) return nullptr;
    Rows bs;
    Ids ids;
    if (!(tol >= 0.0 && tol < 1e50) || !bs.read(boxes) || !ids.read(order) ||
        !sorted_boxes(bs, ids)) Py_RETURN_NONE;
    Indices left, right;
    left.reserve(bs.size);
    right.reserve(bs.size);
    size_t candidates = 0;
    for (size_t i = 0; i < bs.size; ++i) {
        const auto a = bs.row(i);
        const auto xmax = a[2] + tol, ymin = a[1] - tol, ymax = a[3] + tol;
        for (size_t j = i + 1; j < bs.size && bs.row(j)[0] <= xmax; ++j) {
            if (++candidates > 2000000) Py_RETURN_NONE;
            const auto b = bs.row(j);
            if (b[1] <= ymax && b[3] >= ymin) {
                left.push_back(std::min(ids[i], ids[j]));
                right.push_back(std::max(ids[i], ids[j]));
            }
        }
    }
    return two_rows(left, right);
}

PyObject* bipartite(PyObject* args) {
    PyObject *first, *second, *order;
    double tol;
    if (!PyArg_ParseTuple(args, "OOOd", &first, &second, &order, &tol)) return nullptr;
    Rows as, bs;
    Ids ids;
    if (!(tol >= 0.0 && tol < 1e50) || !as.read(first) || !bs.read(second) ||
        !ids.read(order) || !valid(as) || !sorted_boxes(bs, ids)) Py_RETURN_NONE;
    std::vector<double> rightmost(bs.size);
    double edge = -std::numeric_limits<double>::infinity();
    for (size_t i = 0; i < bs.size; ++i)
        rightmost[i] = edge = std::max(edge, bs.row(i)[2]);
    Indices left, right;
    left.reserve(as.size);
    right.reserve(as.size);
    size_t candidates = 0;
    size_t start = 0;
    for (size_t i = 0; i < as.size; ++i) {
        const auto a = as.row(i);
        const double xmin = a[0] - tol, xmax = a[2] + tol;
        const double ymin = a[1] - tol, ymax = a[3] + tol;
        // Nearby wire elements often share the same span of devices.
        // Use a local search first, with binary search for large jumps.
        if (start < bs.size && rightmost[start] < xmin) {
            const auto stop = std::min(bs.size, start + 8);
            while (start < stop && rightmost[start] < xmin) ++start;
            if (start < bs.size && rightmost[start] < xmin)
                start = size_t(std::lower_bound(rightmost.begin() + start, rightmost.end(), xmin) - rightmost.begin());
        } else if (start && rightmost[start - 1] >= xmin) {
            const auto stop = start > 8 ? start - 8 : 0;
            while (start > stop && rightmost[start - 1] >= xmin) --start;
            if (start && rightmost[start - 1] >= xmin)
                start = size_t(std::lower_bound(rightmost.begin(), rightmost.begin() + start, xmin) - rightmost.begin());
        }
        for (size_t j = start; j < bs.size && bs.row(j)[0] <= xmax; ++j) {
            if (++candidates > 2500000) Py_RETURN_NONE;
            const auto b = bs.row(j);
            if (b[2] >= xmin && b[1] <= ymax && b[3] >= ymin) {
                left.push_back(Index(i));
                right.push_back(ids[j]);
            }
        }
    }
    return two_rows(left, right);
}

PyObject* roots(PyObject* args) {
    PyObject *us, *vs, *initial;
    Py_ssize_t count;
    if (!PyArg_ParseTuple(args, "nOOO", &count, &us, &vs, &initial)) return nullptr;
    Ids u, v, init;
    const auto n = size_t(count);
    if (n > max_rows || !u.read(us) || !v.read(vs) || u.size != v.size) Py_RETURN_NONE;
    const bool has_init = initial != Py_None;
    if (has_init && (!init.read(initial) || init.size != n)) Py_RETURN_NONE;
    Indices p(n);
    for (size_t i = 0; i < n; ++i) {
        p[i] = has_init ? init[i] : Index(i);
        if (size_t(p[i]) > i || p[p[i]] != p[i]) Py_RETURN_NONE;
    }
    auto find = [&p](Index i) {
        while (i != p[i]) {
            p[i] = p[p[i]];
            i = p[i];
        }
        return i;
    };
    for (size_t i = 0; i < u.size; ++i) {
        const auto a = u[i], b = v[i];
        if (size_t(a) >= n || size_t(b) >= n) Py_RETURN_NONE;
        const auto ra = find(a), rb = find(b);
        p[std::max(ra, rb)] = std::min(ra, rb);
    }
    for (size_t i = 0; i < n; ++i) p[i] = p[p[i]];
    return PyBytes_FromStringAndSize(reinterpret_cast<const char*>(p.data()), Py_ssize_t(n * sizeof(Index)));
}

double segment_distance2(double px, double py, const double* s) {
    const double dx = s[2] - s[0], dy = s[3] - s[1];
    const double l2 = dx * dx + dy * dy;
    const double t = l2 > 1e-12
        ? std::clamp(((px - s[0]) * dx + (py - s[1]) * dy) / l2, 0.0, 1.0)
        : 0.0;
    const double rx = px - (s[0] + t * dx), ry = py - (s[1] + t * dy);
    return rx * rx + ry * ry;
}

double endpoint_distance2(const double* a, const double* b) {
    auto d2 = [](const double* p, const double* q) {
        const double dx = p[0] - q[0], dy = p[1] - q[1];
        return dx * dx + dy * dy;
    };
    return std::min(std::min(d2(a, b), d2(a, b + 2)),
                    std::min(d2(a + 2, b), d2(a + 2, b + 2)));
}

double endpoints_to_segment2(const double* a, const double* b) {
    return std::min(segment_distance2(a[0], a[1], b), segment_distance2(a[2], a[3], b));
}

bool crosses(const double* a, const double* b) {
    auto straddles = [](const double* p, const double* s) {
        const double dx = s[2] - s[0], dy = s[3] - s[1];
        const double u = dx * (p[1] - s[1]) - dy * (p[0] - s[0]);
        const double v = dx * (p[3] - s[1]) - dy * (p[2] - s[0]);
        return (u > 0 && v < 0) || (u < 0 && v > 0);
    };
    return straddles(a, b) && straddles(b, a);
}

PyObject* contacts(PyObject* args) {
    PyObject *rows, *us, *vs, *kinds;
    double tol;
    if (!PyArg_ParseTuple(args, "OOOOd", &rows, &us, &vs, &kinds, &tol)) return nullptr;
    Rows geom;
    Ids u, v;
    Array<std::int8_t, 'b'> kind;
    if (!(tol >= 0.0 && tol < 1e50) || !geom.read(rows) || !kind.read(kinds) ||
        !u.read(us) || !v.read(vs) || u.size != v.size ||
        kind.size != geom.size || !valid(geom)) Py_RETURN_NONE;
    std::vector<unsigned char> hits(u.size);
    const double tol2 = tol * tol;
    for (size_t i = 0; i < u.size; ++i) {
        const auto j = u[i], k = v[i];
        if (size_t(j) >= geom.size || size_t(k) >= geom.size) Py_RETURN_NONE;
        const auto a = geom.row(j), b = geom.row(k);
        const auto ka = kind[j], kb = kind[k];
        if (ka == 1 && kb == 1) {
            hits[i] = endpoint_distance2(a, b) <= tol2 || crosses(a, b) ||
                      endpoints_to_segment2(a, b) <= tol2 || endpoints_to_segment2(b, a) <= tol2;
        } else if (ka == 2 && kb == 2) {
            const double dx = a[0] - b[0], dy = a[1] - b[1], limit = a[2] + b[2] + tol;
            hits[i] = dx * dx + dy * dy <= limit * limit;
        } else if ((ka == 1 && kb == 2) || (ka == 2 && kb == 1)) {
            const auto c = ka == 2 ? a : b;
            const double limit = c[2] + tol;
            hits[i] = segment_distance2(c[0], c[1], ka == 2 ? b : a) <= limit * limit;
        } else Py_RETURN_NONE;
    }
    return PyBytes_FromStringAndSize(reinterpret_cast<const char*>(hits.data()), Py_ssize_t(hits.size()));
}

PyObject* wire_masks(PyObject* args) {
    PyObject *rows, *us, *vs, *jumpers;
    double touch2, join2, metal2;
    if (!PyArg_ParseTuple(args, "OOOOddd", &rows, &us, &vs, &jumpers, &touch2, &join2, &metal2))
        return nullptr;
    Rows geom;
    Ids u, v;
    Flags jumper;
    if (jumpers != Py_None && !jumper.read(jumpers)) Py_RETURN_NONE;
    if (!(touch2 >= 0 && join2 >= 0 && metal2 >= 0) ||
        !geom.read(rows) || !u.read(us) || !v.read(vs) || u.size != v.size ||
        (jumpers != Py_None && jumper.size != geom.size) || !valid(geom)) Py_RETURN_NONE;
    std::vector<unsigned char> masks(3 * u.size);
    for (size_t i = 0; i < u.size; ++i) {
        const auto j = u[i], k = v[i];
        if (size_t(j) >= geom.size || size_t(k) >= geom.size) Py_RETURN_NONE;
        const auto a = geom.row(j), b = geom.row(k);
        double d2 = endpoint_distance2(a, b);
        masks[i] = d2 <= touch2;
        // A wire crossing is conductive only at a terminal or T-junction.
        // Jumpers can attach at their ends, never along their span.
        if (d2 > std::min(join2, metal2)) {
            if (!jumper.size || !jumper[k]) d2 = std::min(d2, endpoints_to_segment2(a, b));
            if (!jumper.size || !jumper[j]) d2 = std::min(d2, endpoints_to_segment2(b, a));
        }
        masks[i + u.size] = d2 <= join2;
        masks[i + 2 * u.size] = d2 <= metal2;
    }
    return PyBytes_FromStringAndSize(reinterpret_cast<const char*>(masks.data()), Py_ssize_t(masks.size()));
}

PyObject* bus_taps(PyObject* args) {
    PyObject *lines, *buses, *jumpers;
    double tol, metal;
    if (!PyArg_ParseTuple(args, "OOOdd", &lines, &buses, &jumpers, &tol, &metal)) return nullptr;
    Rows wires, bars;
    Flags jumper;
    if (!(tol >= metal && metal >= 0.0 && tol < 1e50) ||
        !wires.read(lines) || !bars.read(buses) || !jumper.read(jumpers) ||
        jumper.size != wires.size || (bars.size && wires.size > 2500000 / bars.size) ||
        !valid(wires) || !valid(bars)) Py_RETURN_NONE;
    Indices records;
    const double join2 = tol * tol, metal2 = metal * metal;
    for (size_t b = 0; b < bars.size; ++b) {
        const auto bar = bars.row(b);
        const double xmin = std::min(bar[0], bar[2]) - tol, xmax = std::max(bar[0], bar[2]) + tol;
        const double ymin = std::min(bar[1], bar[3]) - tol, ymax = std::max(bar[1], bar[3]) + tol;
        auto candidate = [=](const double* p) {
            return p[0] >= xmin && p[0] <= xmax && p[1] >= ymin && p[1] <= ymax;
        };
        for (size_t w = 0; w < wires.size; ++w) {
            if (jumper[w]) continue;
            const auto a = wires.row(w);
            if (std::min(a[0], a[2]) > xmax || std::max(a[0], a[2]) < xmin ||
                std::min(a[1], a[3]) > ymax || std::max(a[1], a[3]) < ymin) continue;
            const double d1 = segment_distance2(a[0], a[1], bar), d2 = segment_distance2(a[2], a[3], bar);
            const double d = std::min(d1, d2);
            // Retain both conventions: rounded sqrt for reported taps,
            // squared distances for graph and direct metallic contacts.
            const bool tap = (candidate(a) && std::sqrt(d1) <= tol) ||
                             (candidate(a + 2) && std::sqrt(d2) <= tol);
            const Index flags = Index(tap) | (Index(d <= join2) << 1) | (Index(d <= metal2) << 2);
            if (flags) {
                records.push_back(Index(b));
                records.push_back(Index(w));
                records.push_back(flags);
            }
        }
    }
    return PyBytes_FromStringAndSize(reinterpret_cast<const char*>(records.data()),
                                     Py_ssize_t(records.size() * sizeof(Index)));
}

PyObject* terminal_masks(PyObject* args) {
    PyObject *w, *w_ids, *c_ids, *starts, *counts, *kinds, *geom, *bounds;
    double tol;
    if (!PyArg_ParseTuple(args, "OOOOOOOOd", &w, &w_ids, &c_ids, &starts, &counts,
                          &kinds, &geom, &bounds, &tol)) return nullptr;
    Rows wires, primitives, boxes;
    Ids wi, ci, offsets, lengths;
    Array<std::int8_t, 'b'> kind;
    if (!(tol >= 0.0 && tol < 1e50) || !wires.read(w) || !primitives.read(geom) ||
        !wi.read(w_ids) || !ci.read(c_ids) || !offsets.read(starts) || !lengths.read(counts) ||
        !kind.read(kinds) || !boxes.read(bounds) || !valid(boxes) ||
        wi.size != ci.size || boxes.size != offsets.size ||
        offsets.size != lengths.size || kind.size != primitives.size ||
        !valid(wires) || !valid(primitives)) Py_RETURN_NONE;
    const double tol2 = tol * tol;
    std::vector<unsigned char> hits(wi.size), first(wi.size);
    size_t work = 0;
    for (size_t i = 0; i < wi.size; ++i) {
        const auto id = wi[i], c = ci[i];
        if (size_t(id) >= wires.size || size_t(c) >= offsets.size) Py_RETURN_NONE;
        const size_t start = size_t(offsets[c]), n = size_t(lengths[c]);
        if (start > kind.size || n > kind.size - start) Py_RETURN_NONE;
        const auto wire = wires.row(id), box = boxes.row(c);
        auto inside = [box, tol](const double* p) {
            return p[0] >= box[0] - tol && p[0] <= box[2] + tol &&
                   p[1] >= box[1] - tol && p[1] <= box[3] + tol;
        };
        const bool in1 = inside(wire), in2 = inside(wire + 2);
        first[i] = in1;
        if (!in1 && !in2) continue;
        work += n;
        if (work > 3500000) Py_RETURN_NONE;
        double best[2] = {std::numeric_limits<double>::infinity(),
                          std::numeric_limits<double>::infinity()};
        for (size_t j = start; j < start + n; ++j) {
            const auto p = primitives.row(j);
            if (kind[j] != 1 && kind[j] != 2) Py_RETURN_NONE;
            for (int e = !in1; e <= int(in2); ++e) {
                const auto x = wire[2 * e], y = wire[2 * e + 1];
                double d2;
                if (kind[j] == 1) {
                    d2 = segment_distance2(x, y, p);
                } else {
                    const auto d = std::max(0.0, std::hypot(x - p[0], y - p[1]) - p[2]);
                    d2 = d * d;
                }
                best[e] = std::min(best[e], d2);
            }
        }
        if (best[1] < best[0]) first[i] = 0;
        hits[i] = std::min(best[0], best[1]) <= tol2;
    }
    return two_rows(hits, first);
}

PyObject* crossings(PyObject* args) {
    PyObject* lines;
    if (!PyArg_ParseTuple(args, "O", &lines)) return nullptr;
    Rows rows;
    if (!rows.read(lines) || !valid(rows)) Py_RETURN_NONE;
    struct Span { double position, lo, hi; };
    std::vector<Span> h, v;
    for (size_t i = 0; i < rows.size; ++i) {
        const auto p = rows.row(i);
        const bool horizontal = std::abs(p[1] - p[3]) < 1e-6, vertical = std::abs(p[0] - p[2]) < 1e-6;
        if (horizontal == vertical) continue;
        if (horizontal) h.push_back({p[1], std::min(p[0], p[2]), std::max(p[0], p[2])});
        else v.push_back({p[0], std::min(p[1], p[3]), std::max(p[1], p[3])});
    }
    std::sort(v.begin(), v.end(), [](Span a, Span b) { return a.position < b.position; });
    size_t candidates = 0;
    std::vector<double> xy;
    for (auto s : h) {
        auto begin = std::upper_bound(v.begin(), v.end(), s.lo,
                                      [](double x, Span b) { return x < b.position; });
        for (auto it = begin; it != v.end() && it->position < s.hi; ++it) {
            if (++candidates > 2500000) Py_RETURN_NONE;
            if (it->lo < s.position && s.position < it->hi) {
                xy.push_back(it->position);
                xy.push_back(s.position);
            }
        }
    }
    return PyBytes_FromStringAndSize(reinterpret_cast<const char*>(xy.data()), Py_ssize_t(xy.size() * sizeof(double)));
}

template<PyObject* (*Function)(PyObject*)>
PyObject* invoke(PyObject*, PyObject* args) {
    try { return Function(args); }
    catch (const std::bad_alloc&) { return PyErr_NoMemory(); }
    catch (...) { Py_RETURN_NONE; }
}

PyMethodDef methods[] = {
    {"pairs", invoke<pairs>, METH_VARARGS, "Enumerate sorted overlapping box pairs."},
    {"bipartite", invoke<bipartite>, METH_VARARGS, "Enumerate wire and device box pairs."},
    {"roots", invoke<roots>, METH_VARARGS, "Minimum-index connected-component roots."},
    {"contacts", invoke<contacts>, METH_VARARGS, "Equipment contact masks."},
    {"wire_masks", invoke<wire_masks>, METH_VARARGS, "Endpoint, branch and metallic adjacency."},
    {"bus_taps", invoke<bus_taps>, METH_VARARGS, "Wire taps, bus adjacency and metallic contacts."},
    {"terminal_masks", invoke<terminal_masks>, METH_VARARGS, "Classify nearest wire endpoints."},
    {"crossings", invoke<crossings>, METH_VARARGS, "Strict horizontal and vertical crossings."},
    {nullptr, nullptr, 0, nullptr}
};
PyModuleDef module = {PyModuleDef_HEAD_INIT, "_sld_graph", nullptr, -1, methods};
}  // namespace

PyMODINIT_FUNC PyInit__sld_graph() { return PyModule_Create(&module); }

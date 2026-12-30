// Optional decoder for the flat LINE, CIRCLE, ARC and TEXT records in electrical.sld.
// No file access or persistent drawing state. An unrecognized layout returns
// None so the Python reader can parse the original bytes from the beginning.
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <math.h>
#include <stdint.h>
#include <string.h>

namespace {
struct Span {
    const char* data;
    Py_ssize_t size;

    bool equals(Span other) const {
        return size == other.size && memcmp(data, other.data, size) == 0;
    }
};

struct Reader {
    const char* pos;
    const char* end;

    template <size_t N>
    bool take(const char (&literal)[N]) {
        if (end - pos < static_cast<Py_ssize_t>(N - 1) ||
            memcmp(pos, literal, N - 1) != 0) {
            return false;
        }
        pos += N - 1;
        return true;
    }

    bool field(Span& value, bool allow_empty = false) {
        // Short DXF fields dominate the hot path. Skip only complete words
        // known to contain no LF. The scalar tail handles either byte order,
        // unaligned start addresses, and the last unterminated field.
        const char* initial = pos;
        while (end - pos >= 8) {
            uint64_t chunk;
            memcpy(&chunk, pos, sizeof(chunk));
            chunk ^= UINT64_C(0x0a0a0a0a0a0a0a0a);
            const uint64_t zero = (chunk - UINT64_C(0x0101010101010101))
                                  & ~chunk & UINT64_C(0x8080808080808080);
            if (zero) break;
            pos += sizeof(chunk);
        }
        while (pos != end && *pos != '\n') ++pos;
        value = {initial, pos - initial};
        if (pos != end) ++pos;
        return (allow_empty || value.size != 0) && !value.equals({"  0", 3});
    }

    bool alignment(int& value) {
        Span digit;
        if (!field(digit) || digit.size != 1 || digit.data[0] < '0' || digit.data[0] > '9') {
            return false;
        }
        value = digit.data[0] - '0';
        return true;
    }
};

struct Number {
    Span text;
    double value;
};

// Accept a plain decimal only when both the numerator and the denominator
// are exact binary64 integers. A single division then rounds the rational
// once, including at a snap threshold. All other spellings use CPython.
bool short_decimal(Span text, double& result) {
    if (text.size == 0 || text.size > 18) return false;
    const bool negative = text.data[0] == '-';
    const Py_ssize_t first = negative ? 1 : 0;
    uint64_t digits = 0;  // At most 18 decimal digits, even for invalid input.
    Py_ssize_t dot = -1;
    for (Py_ssize_t i = first; i < text.size; ++i) {
        const unsigned digit = static_cast<unsigned>(text.data[i] - '0');
        if (digit < 10) digits = 10 * digits + digit;
        else if (text.data[i] == '.' && dot == -1) dot = i;
        else return false;
    }
    if (dot <= first || dot + 1 == text.size || digits > (UINT64_C(1) << 53)) return false;
    // A leading digit and the decimal point leave at most 16 fractional digits.
    static constexpr double powers[] = {1., 1e1, 1e2, 1e3, 1e4, 1e5, 1e6, 1e7, 1e8, 1e9,
                                        1e10, 1e11, 1e12, 1e13, 1e14, 1e15, 1e16};
    result = static_cast<double>(digits) / powers[text.size - dot - 1];
    if (negative) result = -result;
    return true;
}

// Keep only borrowed spans into this invocation's immutable input. Repeated
// coordinates are common on bus bars. Hash collisions require a byte match.
constexpr size_t kSlots = 1 << 15;
bool number(Reader& input, Number* memo, double bound, double& result) {
    Span text;
    if (!input.field(text) || text.size > 64) return false;
    uint64_t hash = 0;
    if (text.size >= 8) {
        memcpy(&hash, text.data, 8);
        uint64_t tail;
        memcpy(&tail, text.data + text.size - 8, 8);
        hash += tail * 33;
    } else {
        memcpy(&hash, text.data, text.size);
    }
    auto& entry = memo[(hash * UINT64_C(11400714819323198485)) >> 49];
    if (text.equals(entry.text)) {
        result = entry.value;
        return true;
    }
    if (short_decimal(text, result)) {
        if (fabs(result) > bound) return false;
        entry = {text, result};
        return true;
    }
    // Use CPython's locale-independent, correctly rounded decimal conversion.
    // A bounded copy avoids passing an unterminated field to the C API.
    char token[65];
    memcpy(token, text.data, text.size);
    token[text.size] = '\0';
    char* tail = nullptr;
    result = PyOS_string_to_double(token, &tail, nullptr);
    if (PyErr_Occurred()) {
        if (PyErr_ExceptionMatches(PyExc_ValueError)) PyErr_Clear();
        return false;
    }
    if (tail != token + text.size || !isfinite(result) || fabs(result) > bound) return false;
    entry = {text, result};
    return true;
}

struct Buffers {
    double* coords;
    unsigned char* layers;
    PyObject* other;
    Number* memo;
    ~Buffers() {
        PyMem_Free(coords);
        PyMem_Free(layers);
        Py_XDECREF(other);
        PyMem_Free(memo);
    }
};

// Non-linear records stay in drawing order and are classified by the same
// Python layer and geometry checks as the regular expression decoder.
PyObject* curve(Reader& input, Number* memo, double bound, Span name, bool arc) {
    double x, y, radius;
    if (!input.take("100\nAcDbCircle\n 10\n") || !number(input, memo, bound, x) ||
        !input.take(" 20\n") || !number(input, memo, bound, y) ||
        !input.take(" 30\n0.0\n 40\n") || !number(input, memo, bound, radius)) return nullptr;
    if (!arc) return Py_BuildValue("(y#ddd)", name.data, name.size, x, y, radius);
    double start, stop;
    if (!input.take("100\nAcDbArc\n 50\n") || !number(input, memo, bound, start) ||
        !input.take(" 51\n") || !number(input, memo, bound, stop)) return nullptr;
    return Py_BuildValue("(y#ddddd)", name.data, name.size, x, y, radius, start, stop);
}

PyObject* label(Reader& input, Number* memo, double bound, Span name) {
    double x, y, height, ax, ay, rotation = 0.0;
    int halign = 0, valign;
    Span text, style, title{nullptr, 0};
    if (!input.take("100\nAcDbText\n 10\n") || !number(input, memo, bound, x) ||
        !input.take(" 20\n") || !number(input, memo, bound, y) ||
        !input.take(" 30\n0.0\n 40\n") || !number(input, memo, bound, height) ||
        !input.take("  1\n") || !input.field(text, true) ||
        (input.take(" 50\n") && !number(input, memo, bound, rotation)) ||
        !input.take("  7\n") || !input.field(style) ||
        (input.take(" 72\n") && !input.alignment(halign)) ||
        !input.take(" 11\n") || !number(input, memo, bound, ax) ||
        !input.take(" 21\n") || !number(input, memo, bound, ay) ||
        !input.take(" 31\n0.0\n100\nAcDbText\n 73\n") || !input.alignment(valign) ||
        (input.take("1001\nCAD_TITLEBLOCK\n1000\n") && !input.field(title))) return nullptr;
    return Py_BuildValue("(y#dddy#diddiy#)", name.data, name.size, x, y, height,
                         text.data, text.size, rotation, halign, ax, ay, valign,
                         title.data, title.size);
}

PyObject* parse_entities(PyObject*, PyObject* args) {
    PyObject* data;
    Py_ssize_t start, stop, limit;
    double bound;
    int whole_section = 0;
    if (!PyArg_ParseTuple(args, "Snnnd|p:parse_entities", &data, &start, &stop, &limit, &bound,
                          &whole_section)) {
        return nullptr;
    }
    if (start < 0 || stop <= start || stop > PyBytes_GET_SIZE(data) ||
        limit <= 0 || !isfinite(bound) || bound <= 0) {
        Py_RETURN_NONE;
    }
    const char* raw = PyBytes_AS_STRING(data);
    Reader input{raw + start, raw + stop};
    const Py_ssize_t size = stop - start;
    // A canonical line header alone exceeds 64 bytes. This bounds the
    // allocation and the multiplication by 4 * sizeof(double) below.
    const Py_ssize_t capacity = limit < size / 64 ? limit : size / 64;
    if (capacity == 0) Py_RETURN_NONE;
    Buffers buf{
        static_cast<double*>(PyMem_Malloc(capacity * 4 * sizeof(double))),
        static_cast<unsigned char*>(PyMem_Malloc(capacity)),
        PyList_New(0),
        static_cast<Number*>(PyMem_Calloc(kSlots, sizeof(Number))),
    };
    if (!buf.coords || !buf.layers || !buf.other || !buf.memo) return PyErr_NoMemory();

    constexpr Py_ssize_t kLayerCapacity = 128;
    Span names[kLayerCapacity];
    Py_ssize_t layer_count = 0, lines = 0, others = 0;
    Py_ssize_t section_end = -1;
    while (input.pos < input.end) {
        const char* begin = input.pos;
        if (!input.take("  0\n")) Py_RETURN_NONE;
        if (whole_section && input.take("ENDSEC\n")) {
            section_end = begin - raw - 1;
            break;
        }
        if (lines + others >= limit) Py_RETURN_NONE;
        bool line = input.take("LINE\n  5\n");
        bool arc = false, text = false;
        if (!line) {
            arc = input.take("ARC\n  5\n");
            if (!arc) text = input.take("TEXT\n  5\n");
            if (!arc && !text && !input.take("CIRCLE\n  5\n")) Py_RETURN_NONE;
        }
        Span ignored, name;
        if (!input.field(ignored) || !input.take("330\n") || !input.field(ignored) ||
            !input.take("100\nAcDbEntity\n  8\n") || !input.field(name)) Py_RETURN_NONE;
        if (!line) {
            PyObject* row = text ? label(input, buf.memo, bound, name)
                                 : curve(input, buf.memo, bound, name, arc);
            if (!row) {
                if (PyErr_Occurred()) return nullptr;
                Py_RETURN_NONE;
            }
            const int status = PyList_Append(buf.other, row);
            Py_DECREF(row);
            if (status != 0) return nullptr;
            ++others;
            continue;
        }
        if (lines >= capacity) Py_RETURN_NONE;
        auto* row = buf.coords + lines * 4;
        if (!input.take("100\nAcDbLine\n 10\n") || !number(input, buf.memo, bound, row[0]) ||
            !input.take(" 20\n") || !number(input, buf.memo, bound, row[1]) ||
            !input.take(" 30\n0.0\n 11\n") || !number(input, buf.memo, bound, row[2]) ||
            !input.take(" 21\n") || !number(input, buf.memo, bound, row[3]) ||
            !input.take(" 31\n0.0") || (input.pos != input.end && !input.take("\n"))) {
            if (PyErr_Occurred()) return nullptr;
            Py_RETURN_NONE;
        }
        Py_ssize_t index = 0;
        while (index < layer_count && !names[index].equals(name)) ++index;
        if (index == layer_count) {
            if (layer_count == kLayerCapacity) Py_RETURN_NONE;
            names[layer_count++] = name;
        }
        buf.layers[lines++] = static_cast<unsigned char>(index);
    }
    if (whole_section && section_end < start) Py_RETURN_NONE;
    PyObject* layers = PyTuple_New(layer_count);
    if (!layers) return nullptr;
    for (Py_ssize_t i = 0; i < layer_count; ++i) {
        auto* layer = PyBytes_FromStringAndSize(names[i].data, names[i].size);
        if (!layer) {
            Py_DECREF(layers);
            return nullptr;
        }
        PyTuple_SET_ITEM(layers, i, layer);
    }
    return Py_BuildValue("(y#y#NOnn)", reinterpret_cast<const char*>(buf.coords),
                         static_cast<Py_ssize_t>(lines * 4 * sizeof(double)),
                         reinterpret_cast<const char*>(buf.layers), lines, layers, buf.other, others,
                         whole_section ? section_end : stop);
}

PyMethodDef methods[] = {
    {"parse_entities", parse_entities, METH_VARARGS, "Read standard LINE, CIRCLE, ARC and TEXT records."},
    {nullptr, nullptr, 0, nullptr},
};
PyModuleDef module = {
    PyModuleDef_HEAD_INIT, "_sld_ascii", nullptr, -1, methods,
};
}  // namespace

PyMODINIT_FUNC PyInit__sld_ascii() {
    return PyModule_Create(&module);
}

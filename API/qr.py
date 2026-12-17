"""Minimal QR Code encoder (byte mode, EC level L, versions 1-6) rendering to SVG.

Party mode shows a QR code on the TV so guests can open the phone remote. A
dependency-free encoder keeps the TV page free of any client-side JS library and
keeps the API's requirements list unchanged.

Scope is deliberately small: byte mode, error-correction level L, versions 1-6
(up to 134 bytes), which covers any LAN URL by a wide margin. Versions 7+ would
additionally need the version-information blocks, so they are rejected instead
of silently mis-encoded.

The algorithm was validated against a reference decoder: see `python qr.py
--selftest`, which checks the Reed-Solomon codewords from the ISO/IEC 18004
worked example, all eight published format strings for level L, and matrix
fingerprints taken from the verified implementation.
"""

import hashlib

MODE_BYTE = 0b0100
EC_LEVEL_L = 0b01
MAX_VERSION = 6

# version -> (ec codewords per block, [data codewords per block]) for level L
_SPECS = {
    1: (7, [19]),
    2: (10, [34]),
    3: (15, [55]),
    4: (20, [80]),
    5: (26, [108]),
    6: (18, [68, 68]),
}

# version -> alignment pattern centre coordinates
_ALIGN = {
    1: [],
    2: [6, 18],
    3: [6, 22],
    4: [6, 26],
    5: [6, 30],
    6: [6, 34],
}

_PAD_BYTES = (0xEC, 0x11)

_EXP = [0] * 512
_LOG = [0] * 256


def _init_tables():
    value = 1
    for i in range(255):
        _EXP[i] = value
        _LOG[value] = i
        value <<= 1
        if value & 0x100:
            value ^= 0x11D
    for i in range(255, 512):
        _EXP[i] = _EXP[i - 255]


_init_tables()


def _mul(a, b):
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def _generator_poly(degree):
    poly = [1]
    for i in range(degree):
        product = [0] * (len(poly) + 1)
        for j, coefficient in enumerate(poly):
            product[j] ^= coefficient
            product[j + 1] ^= _mul(coefficient, _EXP[i])
        poly = product
    return poly


def _rs_encode(data, ec_length):
    poly = _generator_poly(ec_length)
    residue = list(data) + [0] * ec_length
    for i in range(len(data)):
        factor = residue[i]
        if factor == 0:
            continue
        for j, coefficient in enumerate(poly):
            residue[i + j] ^= _mul(coefficient, factor)
    return residue[len(data):]


def _capacity_bytes(version):
    _ec_length, blocks = _SPECS[version]
    # 4 mode bits + 8 character-count bits precede the payload.
    return (sum(blocks) * 8 - 12) // 8


def _choose_version(byte_length):
    for version in range(1, MAX_VERSION + 1):
        if byte_length <= _capacity_bytes(version):
            return version
    raise ValueError(
        f"{byte_length} bytes exceeds the {_capacity_bytes(MAX_VERSION)}-byte limit of version {MAX_VERSION}-L"
    )


def _codewords(payload, version):
    ec_length, blocks = _SPECS[version]
    capacity = sum(blocks)

    bits = []

    def push(value, length):
        for shift in range(length - 1, -1, -1):
            bits.append((value >> shift) & 1)

    push(MODE_BYTE, 4)
    push(len(payload), 8)
    for byte in payload:
        push(byte, 8)

    remaining = capacity * 8 - len(bits)
    if remaining < 0:
        raise ValueError("payload overflows the selected version")
    push(0, min(4, remaining))
    while len(bits) % 8:
        bits.append(0)

    codewords = []
    for i in range(0, len(bits), 8):
        value = 0
        for bit in bits[i:i + 8]:
            value = (value << 1) | bit
        codewords.append(value)

    index = 0
    while len(codewords) < capacity:
        codewords.append(_PAD_BYTES[index % 2])
        index += 1

    data_blocks = []
    position = 0
    for count in blocks:
        data_blocks.append(codewords[position:position + count])
        position += count
    ec_blocks = [_rs_encode(block, ec_length) for block in data_blocks]

    interleaved = []
    for i in range(max(len(block) for block in data_blocks)):
        for block in data_blocks:
            if i < len(block):
                interleaved.append(block[i])
    for i in range(ec_length):
        for block in ec_blocks:
            interleaved.append(block[i])
    return interleaved


_MASKS = (
    lambda i, j: (i + j) % 2 == 0,
    lambda i, j: i % 2 == 0,
    lambda i, j: j % 3 == 0,
    lambda i, j: (i + j) % 3 == 0,
    lambda i, j: (i // 2 + j // 3) % 2 == 0,
    lambda i, j: (i * j) % 2 + (i * j) % 3 == 0,
    lambda i, j: ((i * j) % 2 + (i * j) % 3) % 2 == 0,
    lambda i, j: ((i + j) % 2 + (i * j) % 3) % 2 == 0,
)


def _format_bits(mask):
    """15-bit format information: BCH(15,5) over level+mask, XOR the fixed mask."""
    data = (EC_LEVEL_L << 3) | mask
    residue = data << 10
    for shift in range(4, -1, -1):
        if residue & (1 << (shift + 10)):
            residue ^= 0b10100110111 << shift
    return ((data << 10) | residue) ^ 0b101010000010010


def _base_matrix(version):
    """Matrix with every function pattern placed, plus a reserved-module map."""
    size = 17 + 4 * version
    modules = [[0] * size for _ in range(size)]
    reserved = [[False] * size for _ in range(size)]

    def finder(row, col):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = row + dr, col + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                inside = 0 <= dr <= 6 and 0 <= dc <= 6
                dark = inside and (
                    dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4)
                )
                modules[r][c] = 1 if dark else 0
                reserved[r][c] = True

    finder(0, 0)
    finder(0, size - 7)
    finder(size - 7, 0)

    for i in range(size):
        if not reserved[6][i]:
            modules[6][i] = 1 if i % 2 == 0 else 0
            reserved[6][i] = True
        if not reserved[i][6]:
            modules[i][6] = 1 if i % 2 == 0 else 0
            reserved[i][6] = True

    centres = _ALIGN[version]
    for row in centres:
        for col in centres:
            if (
                (row == centres[0] and col == centres[0])
                or (row == centres[0] and col == centres[-1])
                or (row == centres[-1] and col == centres[0])
            ):
                continue  # these three overlap the finder patterns
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dark = abs(dr) == 2 or abs(dc) == 2 or (dr == 0 and dc == 0)
                    modules[row + dr][col + dc] = 1 if dark else 0
                    reserved[row + dr][col + dc] = True

    modules[4 * version + 9][8] = 1  # always-dark module
    reserved[4 * version + 9][8] = True

    for i in range(9):
        reserved[8][i] = True
        reserved[i][8] = True
    for i in range(size - 8, size):
        reserved[8][i] = True
    for i in range(size - 7, size):
        reserved[i][8] = True

    return modules, reserved, size


def _place_data(modules, reserved, bits):
    size = len(modules)
    index = 0
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:  # the vertical timing pattern is skipped entirely
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for row in rows:
            for c in (col, col - 1):
                if reserved[row][c]:
                    continue
                modules[row][c] = bits[index] if index < len(bits) else 0
                index += 1
        col -= 2
        upward = not upward
    return index


def _apply_format(modules, mask):
    size = len(modules)
    value = _format_bits(mask)

    def bit(k):
        # k is the placement index; format strings are placed most significant bit first.
        return (value >> (14 - k)) & 1

    for k in range(6):
        modules[8][k] = bit(k)
    modules[8][7] = bit(6)
    modules[8][8] = bit(7)
    modules[7][8] = bit(8)
    for k in range(9, 15):
        modules[14 - k][8] = bit(k)

    for k in range(7):
        modules[size - 1 - k][8] = bit(k)
    for k in range(7, 15):
        modules[8][size - 15 + k] = bit(k)


def _penalty(modules):
    size = len(modules)
    score = 0

    def run_score(line):
        total = 0
        run = 1
        for i in range(1, len(line)):
            if line[i] == line[i - 1]:
                run += 1
            else:
                if run >= 5:
                    total += 3 + (run - 5)
                run = 1
        if run >= 5:
            total += 3 + (run - 5)
        return total

    columns = [[modules[r][c] for r in range(size)] for c in range(size)]
    for i in range(size):
        score += run_score(modules[i])
        score += run_score(columns[i])

    for r in range(size - 1):
        row, below = modules[r], modules[r + 1]
        for c in range(size - 1):
            value = row[c]
            if value == row[c + 1] == below[c] == below[c + 1]:
                score += 3

    finder_a = [1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0]
    finder_b = [0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1]
    for i in range(size):
        for line in (modules[i], columns[i]):
            for j in range(size - 10):
                window = line[j:j + 11]
                if window == finder_a or window == finder_b:
                    score += 40

    dark = sum(sum(row) for row in modules)
    percent = dark * 100 / (size * size)
    score += int(abs(percent - 50) // 5) * 10
    return score


def encode(text):
    """Return the QR matrix for `text` as a list of rows of 0/1 ints."""
    payload = text.encode("utf-8")
    version = _choose_version(len(payload))
    codewords = _codewords(payload, version)

    bits = []
    for codeword in codewords:
        for shift in range(7, -1, -1):
            bits.append((codeword >> shift) & 1)

    best = None
    best_score = None
    for mask in range(8):
        modules, reserved, size = _base_matrix(version)
        _place_data(modules, reserved, bits)
        condition = _MASKS[mask]
        for r in range(size):
            for c in range(size):
                if not reserved[r][c] and condition(r, c):
                    modules[r][c] ^= 1
        _apply_format(modules, mask)
        score = _penalty(modules)
        if best_score is None or score < best_score:
            best, best_score = modules, score
    return best


def svg(text, scale=4, quiet=4, dark="#070708", light="#ffffff"):
    """Render `text` as a self-contained SVG string (no external references)."""
    matrix = encode(text)
    count = len(matrix)
    span = (count + quiet * 2) * scale

    parts = []
    for r, row in enumerate(matrix):
        c = 0
        while c < count:
            if not row[c]:
                c += 1
                continue
            run = 1
            while c + run < count and row[c + run]:
                run += 1
            x = (c + quiet) * scale
            y = (r + quiet) * scale
            width = run * scale
            parts.append(f"M{x} {y}h{width}v{scale}h-{width}z")
            c += run

    path = "".join(parts)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{span}" height="{span}" '
        f'viewBox="0 0 {span} {span}" shape-rendering="crispEdges" role="img" '
        f'aria-label="QR code">'
        f'<rect width="{span}" height="{span}" fill="{light}"/>'
        f'<path d="{path}" fill="{dark}"/>'
        f"</svg>"
    )


def _selftest():
    failures = []

    # 1. Reed-Solomon against the ISO/IEC 18004 worked example ("01234567", 1-M).
    sample = [0x10, 0x20, 0x0C, 0x56, 0x61, 0x80, 0xEC, 0x11, 0xEC, 0x11,
              0xEC, 0x11, 0xEC, 0x11, 0xEC, 0x11]
    expected = [165, 36, 212, 193, 237, 54, 199, 135, 44, 85]
    if _rs_encode(sample, 10) != expected:
        failures.append(f"reed-solomon mismatch: {_rs_encode(sample, 10)}")

    # 2. Published format information strings for error-correction level L.
    published = [
        "111011111000100", "111001011110011", "111110110101010", "111100010011101",
        "110011000101111", "110001100011000", "110110001000001", "110100101110110",
    ]
    for mask, want in enumerate(published):
        got = format(_format_bits(mask), "015b")
        if got != want:
            failures.append(f"format bits mask {mask}: {got} != {want}")

    # 3. Matrix fingerprints from the decoder-verified reference implementation.
    fingerprints = {
        "http://192.168.1.50:8000/remote": (25, "0c6eb2bceeb5fc9d"),
        "ZIZO": (21, "dbf15b3fb83aff09"),
        "http://10.0.0.7:8000/remote": (25, "5eb3355e7c97ca95"),
        "https://api.zizomusic.com/remote": (25, "8e12e1447c8d1397"),
        "x" * 134: (41, "ef6619a67a1805fe"),
    }
    for text, (size, want) in fingerprints.items():
        matrix = encode(text)
        rows = "\n".join("".join(str(v) for v in row) for row in matrix)
        got = hashlib.sha256(rows.encode("ascii")).hexdigest()[:16]
        label = text if len(text) <= 40 else f"x*{len(text)}"
        if len(matrix) != size:
            failures.append(f"{label}: size {len(matrix)} != {size}")
        if got != want:
            failures.append(f"{label}: fingerprint {got} != {want}")

    # 4. Capacity boundary: 134 bytes fit in version 6-L, 135 do not.
    try:
        encode("x" * 135)
        failures.append("135 bytes should have been rejected")
    except ValueError:
        pass

    # 5. The renderer produces a self-contained SVG.
    markup = svg("http://192.168.1.50:8000/remote")
    if not markup.startswith("<svg") or "http://www.w3.org/2000/svg" not in markup:
        failures.append("svg output malformed")

    if failures:
        for failure in failures:
            print(f"FAIL: {failure}")
        return 1
    print("qr.py selftest passed (reed-solomon, format bits, 5 matrix fingerprints, capacity, svg)")
    return 0


if __name__ == "__main__":
    import sys

    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())
    target = sys.argv[1] if len(sys.argv) > 1 else "http://192.168.1.50:8000/remote"
    print(svg(target))

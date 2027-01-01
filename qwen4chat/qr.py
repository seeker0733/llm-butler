"""零依赖二维码生成：字节模式、纠错等级 L、版本 1–9，输出 PNG。

仅使用 Python 标准库，便于私有部署环境离线生成绑定二维码。
连接串为 ASCII 时可容纳最多 230 字节（版本 9-L）。
"""
import struct
import zlib

# 版本 1–9，纠错等级 L：(每块数据码字数, 每块纠错码字数, 分块数)
_VERSIONS = (
    (19, 7, 1), (34, 10, 1), (55, 15, 1),
    (80, 20, 1), (108, 26, 1), (68, 18, 2),
    (78, 20, 2), (97, 24, 2), (116, 30, 2),
)
_ALIGN = (
    (), (6, 18), (6, 22), (6, 26), (6, 30),
    (6, 34), (6, 22, 38), (6, 24, 42), (6, 26, 46),
)


class QRError(Exception):
    pass


def _gf_mul(x, y):
    z = 0
    for i in range(7, -1, -1):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z


def _rs_divisor(degree):
    poly = [1]
    root = 1
    for _ in range(degree):
        out = [0] * (len(poly) + 1)
        for i, c in enumerate(poly):
            out[i] ^= c
            out[i + 1] ^= _gf_mul(c, root)
        poly = out
        root = _gf_mul(root, 0x02)
    return poly


def _rs_remainder(data, divisor):
    res = list(data) + [0] * (len(divisor) - 1)
    for i in range(len(data)):
        coef = res[i]
        if coef:
            for j in range(1, len(divisor)):
                res[i + j] ^= _gf_mul(divisor[j], coef)
    return res[len(data):]


def _format_bits(mask):
    """纠错等级 L (01) + 掩码编号，BCH(15,5) 编码并异或 0x5412。"""
    data = (0b01 << 3) | mask
    rem = data << 10
    for i in range(14, 9, -1):
        if rem & (1 << i):
            rem ^= 0x537 << (i - 10)
    return ((data << 10) | rem) ^ 0x5412


def _version_bits(version):
    """版本 7+ 的 18 位版本信息：6 位版本号 + BCH(18,6)，生成多项式 0x1F25。"""
    rem = version
    for _ in range(12):
        rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
    return (version << 12) | rem


def _mask_fn(mask):
    if mask == 0:
        return lambda x, y: (x + y) % 2 == 0
    if mask == 1:
        return lambda x, y: y % 2 == 0
    if mask == 2:
        return lambda x, y: x % 3 == 0
    if mask == 3:
        return lambda x, y: (x + y) % 3 == 0
    if mask == 4:
        return lambda x, y: (x // 3 + y // 2) % 2 == 0
    if mask == 5:
        return lambda x, y: (x * y) % 2 + (x * y) % 3 == 0
    if mask == 6:
        return lambda x, y: ((x * y) % 2 + (x * y) % 3) % 2 == 0
    return lambda x, y: ((x + y) % 2 + (x * y) % 3) % 2 == 0


def _encode_data(text, version):
    data_per_block, ec_per_block, blocks = _VERSIONS[version - 1]
    capacity = data_per_block * blocks
    raw = text.encode("utf-8") if isinstance(text, str) else bytes(text)
    max_len = capacity - 2  # 模式 4 bit + 字符计数 8 bit = 2 字节
    if len(raw) > max_len:
        raise QRError(f"内容过长（{len(raw)} 字节），当前最多支持 {max_len} 字节")

    bits = []
    def append(val, length):
        for i in range(length - 1, -1, -1):
            bits.append((val >> i) & 1)

    append(0b0100, 4)          # 字节模式
    append(len(raw), 8)        # 版本 1–9 字节模式字符计数为 8 bit
    for b in raw:
        append(b, 8)
    append(0, min(4, capacity * 8 - len(bits)))
    while len(bits) % 8:
        bits.append(0)
    data = [int("".join(str(b) for b in bits[i:i + 8]), 2)
            for i in range(0, len(bits), 8)]
    pad_idx = 0
    while len(data) < capacity:
        data.append((0xEC, 0x11)[pad_idx % 2])
        pad_idx += 1

    dblocks = [data[i * data_per_block:(i + 1) * data_per_block] for i in range(blocks)]
    divisor = _rs_divisor(ec_per_block)
    eblocks = [_rs_remainder(b, divisor) for b in dblocks]
    out = []
    for i in range(data_per_block):
        for b in dblocks:
            out.append(b[i])
    for i in range(ec_per_block):
        for b in eblocks:
            out.append(b[i])
    bits = []
    for byte in out:
        for i in range(7, -1, -1):
            bits.append((byte >> i) & 1)
    return bits


def _draw_patterns(size, version):
    mods = [[False] * size for _ in range(size)]
    func = [[False] * size for _ in range(size)]

    def put(x, y, dark):
        if 0 <= x < size and 0 <= y < size and not func[y][x]:
            mods[y][x] = dark
            func[y][x] = True

    def finder(x, y):
        for dy in range(-1, 8):
            for dx in range(-1, 8):
                xx, yy = x + dx, y + dy
                if 0 <= xx < size and 0 <= yy < size:
                    dist = max(abs(dx - 3), abs(dy - 3))
                    put(xx, yy, dist != 2 and dist != 4)

    finder(0, 0)
    finder(size - 7, 0)
    finder(0, size - 7)
    # 对齐图案：所有组合，跳过与定位图形重叠的三处
    centers = _ALIGN[version - 1]
    n = len(centers)
    for i, cx in enumerate(centers):
        for j, cy in enumerate(centers):
            if (i == 0 and j == 0) or (i == 0 and j == n - 1) or (i == n - 1 and j == 0):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    put(cx + dx, cy + dy, max(abs(dx), abs(dy)) != 1)
    for i in range(size):
        put(6, i, i % 2 == 0)
        put(i, 6, i % 2 == 0)
    if version >= 7:
        vb = _version_bits(version)
        for i in range(18):
            dark = ((vb >> i) & 1) != 0
            a = size - 11 + i % 3
            b = i // 3
            put(a, b, dark)
            put(b, a, dark)
    # 预留格式信息区与固定黑模块（索引 6 属于时序图案，不可覆盖）
    for i in range(9):
        if i != 6:
            put(8, i, False)
            put(i, 8, False)
    for i in range(8):
        put(size - 1 - i, 8, False)
    for i in range(7):
        put(8, size - 7 + i, False)
    put(8, size - 8, True)
    return mods, func


def _draw_format(mods, size, mask):
    bits = _format_bits(mask)
    def bit(i):
        return ((bits >> i) & 1) != 0
    for i in range(6):
        mods[i][8] = bit(i)
    mods[7][8] = bit(6)
    mods[8][8] = bit(7)
    mods[8][7] = bit(8)
    for i in range(9, 15):
        mods[8][14 - i] = bit(i)
    for i in range(8):
        mods[8][size - 1 - i] = bit(i)
    for i in range(8, 15):
        mods[size - 15 + i][8] = bit(i)


def _penalty(mods):
    size = len(mods)
    score = 0
    # 规则 1：连续同色 >= 5
    for line in list(mods) + [[mods[y][x] for y in range(size)] for x in range(size)]:
        run, prev = 1, line[0]
        for cur in line[1:]:
            if cur == prev:
                run += 1
            else:
                if run >= 5:
                    score += 3 + run - 5
                run, prev = 1, cur
        if run >= 5:
            score += 3 + run - 5
    # 规则 2：2x2 同色
    for y in range(size - 1):
        for x in range(size - 1):
            v = mods[y][x]
            if v == mods[y][x + 1] == mods[y + 1][x] == mods[y + 1][x + 1]:
                score += 3
    # 规则 3：类似定位图形
    pat1 = [True, False, True, True, True, False, True, False, False, False, False]
    pat2 = [False, False, False, False, True, False, True, True, True, False, True]
    for line in list(mods) + [[mods[y][x] for y in range(size)] for x in range(size)]:
        for i in range(len(line) - 10):
            seg = line[i:i + 11]
            if seg == pat1 or seg == pat2:
                score += 40
    # 规则 4：深色比例偏离 50%
    dark = sum(sum(row) for row in mods)
    total = size * size
    score += 10 * (abs(dark * 20 - total * 10) // total)
    return score


def matrix(text):
    """返回二维布尔矩阵，True 为深色模块。"""
    raw = text.encode("utf-8") if isinstance(text, str) else bytes(text)
    version = next((v for v, spec in enumerate(_VERSIONS, 1)
                    if len(raw) <= spec[0] * spec[2] - 2), None)
    if version is None:
        raise QRError("内容超过二维码容量（最多 230 字节）")
    bits = _encode_data(text, version)
    size = version * 4 + 17
    base, func = _draw_patterns(size, version)

    best, best_score = None, None
    for mask in range(8):
        mods = [row[:] for row in base]
        mask_at = _mask_fn(mask)
        idx = 0
        upward = True
        right = size - 1
        while right >= 1:
            if right == 6:
                right = 5  # 跳过纵向时序图案所在的第 6 列
            for vert in range(size):
                y = size - 1 - vert if upward else vert
                for j in range(2):
                    x = right - j
                    if not func[y][x]:
                        mods[y][x] = (bits[idx] if idx < len(bits) else False) ^ mask_at(x, y)
                        idx += 1
            upward = not upward
            right -= 2
        _draw_format(mods, size, mask)
        penalty = _penalty(mods)
        if best_score is None or penalty < best_score:
            best, best_score = mods, penalty
    return best


def _png(rows, scale=6, quiet=4):
    size = len(rows)
    px = (size + quiet * 2) * scale
    raw = bytearray()
    for y in range(px):
        raw.append(0)  # PNG 滤波方式 0
        my = (y // scale) - quiet
        for x in range(px):
            mx = (x // scale) - quiet
            dark = 0 <= mx < size and 0 <= my < size and rows[my][mx]
            c = 0 if dark else 255
            raw.extend((c, c, c))
    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data +
                struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))
    ihdr = struct.pack(">IIBBBBB", px, px, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) +
            chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b""))


def write_png(text, path, scale=6, quiet=4):
    """生成二维码 PNG 文件，返回路径。"""
    data = _png(matrix(text), scale=scale, quiet=quiet)
    with open(path, "wb") as f:
        f.write(data)
    return path

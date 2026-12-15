"""Build orgrecon's logo (logo.svg): an original green-on-black pixel-art covered wagon.

Usage: python3 tools/make_logo.py logo.svg

One SVG unit = one pixel; crispEdges keeps it blocky at any size.
"""
import sys

W, H = 160, 112
G = "#5fa83a"      # phosphor green
BG = "#000"
px: set[tuple[int, int]] = set()


def put(x, y):
    if 0 <= x < W and 0 <= y < H:
        px.add((x, y))


def sprite(rows, ox, oy):
    for y, row in enumerate(rows):
        for x, c in enumerate(row):
            if c == "#":
                put(ox + x, oy + y)


# Mountains: a jagged ridge, filled with vertical stripes (every other column).
peaks = [(0, 14), (12, 6), (20, 11), (31, 3), (40, 10), (47, 8), (58, 15), (70, 5),
         (79, 12), (88, 9), (99, 2), (110, 11), (118, 7), (131, 13), (142, 4), (152, 10), (159, 8)]
for (x0, y0), (x1, y1) in zip(peaks, peaks[1:]):
    for x in range(x0, x1 + 1):
        top = round(y0 + (y1 - y0) * (x - x0) / (x1 - x0))
        bottom = 22 + (x * 7 // 13) % 3          # uneven foothill edge
        for y in range(top, bottom):
            if x % 2 == 0 or y == top:
                put(x, y)

# Ground: striped band with a solid top line.
for x in range(W):
    put(x, 74)
    for y in range(76, H):
        if x % 2 == 0:
            put(x, y)

# Covered wagon, facing right: arched canvas with hoop seams, a plank bed.
WAGON = [
    "        ######################        ",
    "     ############################     ",
    "   ################################   ",
    "  ##########.###########.##########   ",
    "  ##########.###########.###########  ",
    " ###########.###########.###########  ",
    " ###########.###########.############ ",
    " ###########.###########.############ ",
    " ###########.###########.############ ",
    " ###########.###########.############ ",
    " ###########.###########.############ ",
    " ###########.###########.############ ",
    "  ##########.###########.###########  ",
    "  ##########.###########.###########  ",
    "  ##################################  ",
    "######################################",
    "#.....#.......#.......#.......#.....##",
    "######################################",
]
sprite(WAGON, 22, 38)


def wheel(cx, cy, r=8):
    for x in range(cx - r, cx + r + 1):
        for y in range(cy - r, cy + r + 1):
            d = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5
            if r - 1.2 <= d <= r + 0.3:                       # rim
                put(x, y)
    for i in range(-r + 1, r):                                   # spokes: + and x
        put(cx + i, cy); put(cx, cy + i)
        if abs(i) < r - 2:
            put(cx + i, cy + i); put(cx + i, cy - i)


wheel(31, 65)
wheel(52, 65)

# Tongue from the wagon bed to the yoke.
for x in range(60, 88):
    put(x, 63)

# Ox, facing right, head down, with a yoke over the neck.
OX = [
    "                              #    #",
    "                              ##  ##",
    "                               ####  ",
    "                            #########",
    "    ####################   ##########",
    "  ##########################.#######",
    " ##############################  ##",
    "##############################   ",
    "#############################    ",
    "#############################    ",
    "############################     ",
    " ##########################      ",
    "  ########################       ",
    "  #######          #######       ",
    "  ###  ##          ###  ##       ",
    "  ###  ##          ###  ##       ",
    "  ##   ##          ##   ##       ",
    "  ##    ##        ##    ##       ",
    " ###   ###       ###   ###       ",
]
sprite(OX, 86, 55)
for y in range(56, 70):                                          # yoke bow
    put(113, y); put(114, y)

# Title plate: double-ruled box on the ground band.
bx0, by0, bx1, by1 = 18, 86, 141, 106
for x in range(bx0, bx1 + 1):
    for y in range(by0, by1 + 1):
        px.discard((x, y))
for x in range(bx0, bx1 + 1):
    put(x, by0); put(x, by1)
for y in range(by0, by1 + 1):
    put(bx0, y); put(bx1, y)
for x in range(bx0 + 2, bx1 - 1):
    put(x, by0 + 2); put(x, by1 - 2)
for y in range(by0 + 2, by1 - 1):
    put(bx0 + 2, y); put(bx1 - 2, y)


def runs():
    """Merge horizontal runs of pixels into rects to keep the file small."""
    out = []
    for y in range(H):
        x = 0
        while x < W:
            if (x, y) in px:
                s = x
                while (x, y) in px:
                    x += 1
                out.append(f'<rect x="{s}" y="{y}" width="{x - s}" height="1"/>')
            else:
                x += 1
    return out


svg = f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W * 4}" height="{H * 4}" shape-rendering="crispEdges" role="img" aria-label="orgrecon: pixel-art covered wagon">
<title>orgrecon</title>
<rect width="{W}" height="{H}" fill="{BG}"/>
<g fill="{G}">
{chr(10).join(runs())}
</g>
<text x="80" y="99.5" fill="{G}" font-family="'Courier New', Courier, monospace" font-weight="bold" font-size="11" text-anchor="middle" letter-spacing="1">Org Recon</text>
</svg>
'''
open(sys.argv[1], "w").write(svg)
print(len(svg), "bytes")

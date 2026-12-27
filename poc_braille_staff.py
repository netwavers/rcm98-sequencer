#!/usr/bin/env python3
"""PoC: 端末ブラille文字で五線譜（ト音記号）を描く検証。
heaven.mid（SMU-log復元→変換）の track 8 を2小節分レンダリングする。
結論メモは DESIGN.md §3.3 参照。"""
import struct, sys

def read_track_notes(data):
    fmt, ntrk, div = struct.unpack_from(">HHH", data, 8)
    off = 8 + struct.unpack_from(">I", data, 4)[0]
    tracks = []
    for _ in range(ntrk):
        ln = struct.unpack_from(">I", data, off + 4)[0]
        end = off + 8 + ln
        p = off + 8; tick = 0; status = 0
        notes = []; active = {}
        while p < end:
            delta = 0
            while True:
                b = data[p]; p += 1; delta = (delta << 7) | (b & 0x7F)
                if not (b & 0x80): break
            tick += delta
            b = data[p]
            if b & 0x80: status = b; p += 1
            if status == 0xFF:
                p += 1; l = 0
                while True:
                    b = data[p]; p += 1; l = (l << 7) | (b & 0x7F)
                    if not (b & 0x80): break
                p += l
            elif status in (0xF0, 0xF7):
                l = 0
                while True:
                    b = data[p]; p += 1; l = (l << 7) | (b & 0x7F)
                    if not (b & 0x80): break
                p += l
            else:
                hi = status & 0xF0
                if hi in (0x90, 0x80):
                    note, vel = data[p], data[p + 1]; p += 2
                    if hi == 0x90 and vel > 0:
                        active.setdefault(note, []).append(tick)
                    elif note in active and active[note]:
                        t0 = active[note].pop(0); notes.append((t0, tick - t0, note))
                elif hi in (0xC0, 0xD0): p += 1
                else: p += 2
        tracks.append(notes); off = end
    return div, tracks

PC2DIA = {0:(0,0),1:(0,1),2:(1,0),3:(1,1),4:(2,0),5:(3,0),6:(3,1),7:(4,0),8:(4,1),9:(5,0),10:(5,1),11:(6,0)}
def dia_of(midi):
    off, sharp = PC2DIA[midi % 12]
    return (midi // 12 - 1) * 7 + off, sharp

BITS = {(0,0):1,(0,1):2,(0,2):4,(1,0):8,(1,1):16,(1,2):32,(0,3):64,(1,3):128}

def render(notes, start_tick, meas_ticks=192, sixteenth=12):
    steps = meas_ticks // sixteenth
    dotw = steps * 6
    top_dia = dia_of(81)[0]
    bot_dia = dia_of(50)[0]
    H = top_dia - bot_dia + 1; W = dotw + 8
    g = [[0] * W for _ in range(H)]
    def y(dia): return top_dia - dia
    for m in (64, 67, 71, 74, 77):
        yy = y(dia_of(m)[0])
        for x in range(4, W): g[yy][x] = 1
    for (t0, dur, note) in notes:
        if not (start_tick <= t0 < start_tick + meas_ticks): continue
        dia, sharp = dia_of(note)
        if not (bot_dia <= dia <= top_dia): continue
        x = 4 + int((t0 - start_tick) / sixteenth) * 6 + (2 if sharp else 0)
        yy = y(dia)
        for dx in range(3):
            if 0 <= yy < H and 0 <= x + dx < W: g[yy][x + dx] = 1
        if dia < dia_of(71)[0]:
            for dy in range(1, 7):
                if 0 <= yy - dy < H: g[yy - dy][x + 2] = 1
        else:
            for dy in range(1, 7):
                if 0 <= yy + dy < H: g[yy + dy][x] = 1
    rows = []
    for cy in range(0, H, 4):
        line = ""
        for cx in range(0, W, 2):
            bits = 0
            for dy in range(4):
                for dx in range(2):
                    if cy + dy < H and cx + dx < W and g[cy + dy][cx + dx]:
                        bits |= BITS[(dx, dy)]
            line += chr(0x2800 + bits) if bits else " "
        rows.append(line.rstrip())
    return "\n".join(rows)

if __name__ == "__main__":
    path = sys.argv[1] if len(sys.argv) > 1 else "../smu-log/midi_out/9010/HEAVEN/heaven.mid"
    data = open(path, "rb").read()
    div, tracks = read_track_notes(data)
    notes = sorted(tracks[8])
    print(render(notes, 192))
    print()
    print(render(notes, 384))

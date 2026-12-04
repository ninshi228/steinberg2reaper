#!/usr/bin/python3
"""Convert a Steinberg project (.npr Nuendo / .cpr Cubase) into a REAPER project.

    steinberg2rpp.py "Song.cpr" [-o out.rpp]

The source project and its audio are only read. The .rpp and a text report are
written next to the source (or to -o). Reverse engineered and tested on
Nuendo 4.3 and Cubase 5.1.1 projects.
"""
import argparse, collections, math, os, struct, sys, unicodedata

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from stein_format import load, u32

PPQ = 480.0
TRACKS = ("MAudioTrackEvent", "MMidiTrackEvent", "MDeviceTrackEvent", "MFolderTrack")
UNITY = 25856.0          # fader value that means 0 dB
FADER_EXP = 2.93         # fits 32767 = +6.02 dB; the curve in between is approximate


class Project:
    def __init__(self, path):
        self.path = os.path.abspath(path)
        self.dir = os.path.dirname(self.path)
        self.d, self.A, self.root, self.nodes = load(self.path)
        if not self.nodes:
            raise SystemExit("Не нашёл в файле проектных данных: " + path)
        self.clips = {n.start - 4 - self.A: n for n in self.nodes if n.cls == "PAudioClip"}
        self.warn = collections.Counter()
        self.files = {}
        self.audiofiles = None
        self._index_audio()

    # ---------- small readers
    def f64(self, i):
        return struct.unpack_from(">d", self.d, i)[0]

    def string(self, i):
        n = u32(self.d, i)
        if n > 1024:
            return ""
        raw = self.d[i + 4:i + 4 + n].split(b"\0")[0]
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("cp1251", "replace")

    @staticmethod
    def walk(node):
        stack = list(reversed(node.ch))
        while stack:
            c = stack.pop()
            yield c
            stack.extend(reversed(c.ch))

    @staticmethod
    def owner(node, classes):
        p = node.parent
        while p is not None and p.cls not in classes:
            p = p.parent
        return p

    # ---------- time base
    def unit(self, holder, spt):
        """Seconds per position unit inside a list or part. After its name comes the
        time base: 0 = musical (positions in ticks), 1 = linear (positions in seconds)."""
        if holder is None:
            return spt
        i = holder.start + 4 + u32(self.d, holder.start)
        kind = u32(self.d, i)
        if kind == 1 and self.f64(i + 4) == 1.0:
            return 1.0
        if kind != 0:
            self.warn["неизвестный тип временной базы (принят музыкальный)"] += 1
        return spt

    def list_unit(self, node, spt):
        """The unit of the positions of the events lying directly on a track."""
        return self.unit(next((c for c in node.ch if c.cls in ("MListNode", "MTrackList")), None), spt)

    # ---------- tempo
    def tempo(self):
        bpm, num, den = 120.0, 4, 4
        for n in self.nodes:
            if n.cls == "MTempoTrackEvent":
                count = u32(self.d, n.start)
                fixed = struct.unpack_from(">f", self.d, n.end - 10)[0]
                use_fixed = struct.unpack_from(">H", self.d, n.end - 6)[0]
                if use_fixed == 1 and 10 < fixed < 400:
                    bpm = fixed
                    if count != 1:
                        self.warn["в проекте есть темповая дорожка, но включён фиксированный темп"] += 1
                else:
                    raise SystemExit("Проект использует темповую дорожку: этот случай пока не поддержан.")
            elif n.cls == "MSignatureTrackEvent" and n.size >= 12:
                num, den = struct.unpack_from(">HH", self.d, n.start + 8)
        return bpm, num or 4, den or 4

    # ---------- audio files
    def _index_audio(self):
        self.audio_index = collections.defaultdict(list)
        for base, _, names in os.walk(self.dir):
            for name in names:
                self.audio_index[unicodedata.normalize("NFC", name).lower()].append(os.path.join(base, name))

    def file_info(self, fnpath):
        name = self.string(fnpath.start)
        winpath = ""
        for piece in self.d[fnpath.start:fnpath.end].split(b"\0"):
            k = piece.find(b":\\")
            if k > 0:
                winpath = piece[k - 1:].decode("utf-8", "replace")
                break
        path = None
        found = self.audio_index.get(unicodedata.normalize("NFC", name).lower(), [])
        if found:
            parts = [p for p in winpath.replace("\\", "/").split("/") if p]
            folder = parts[-1].lower() if parts else "audio"
            path = sorted(found, key=lambda p: (os.path.basename(os.path.dirname(p)).lower() != folder, len(p)))[0]
        return name, path

    def audio_file(self, ref):
        """AudioFile record by its reference: (name, path, rate, frames)."""
        if self.audiofiles is None:
            self.audiofiles = {}
            for n in self.nodes:
                if n.cls != "AudioFile":
                    continue
                fn = next((c for c in n.ch if c.cls == "FNPath"), None)
                if fn is None:                      # plain clip: the path sits next to the cluster
                    clip = self.owner(n, ("PAudioClip",))
                    fn = next((c for c in clip.ch if c.cls == "FNPath"), None) if clip else None
                if fn is None:
                    continue
                name, path = self.file_info(fn)
                self.audiofiles[n.start - 4 - self.A] = (
                    name, path, struct.unpack_from(">f", self.d, n.start + 14)[0],
                    struct.unpack_from(">Q", self.d, n.start)[0])
        return self.audiofiles.get(ref)

    def clip_info(self, clip):
        """The clip as a list of pieces: (clip position, length, file start, file) in samples.
        An untouched clip is one piece; offline-processed clips splice in files from Edits."""
        if clip.start in self.files:
            return self.files[clip.start]
        info = {"name": self.string(clip.start), "segments": [], "rate": None}
        cluster = next((c for c in clip.ch if c.cls == "AudioCluster"), None)
        if cluster is not None:
            for seg in (c for c in cluster.ch if c.cls == "AClusterSegment"):
                ref = u32(self.d, seg.start)
                fstart, length, pos = struct.unpack_from(">QQQ", self.d, seg.start + 4)
                f = self.audio_file(ref)
                if f is None:
                    self.warn["кусок клипа ссылается на неизвестный файл"] += 1
                    continue
                info["segments"].append((pos, length, fstart, f))
                info["rate"] = info["rate"] or f[2]
        self.files[clip.start] = info
        return info

    def event_clip(self, e):
        for c in e.ch:
            if c.cls == "PAudioClip" and c.tag - e.start < 80:
                return c
        return self.clips.get(u32(self.d, e.start + 26))

    # ---------- events
    def fade(self, e, cls):
        for f in e.ch:
            if f.cls != cls:
                continue
            for ip in f.ch:
                if "Interpolator" in ip.cls or "Spline" in ip.cls:
                    n = u32(self.d, ip.start)
                    if not 2 <= n <= 64 or 4 + 16 * n > ip.size:
                        continue
                    pts = [struct.unpack_from(">dd", self.d, ip.start + 4 + 16 * i) for i in range(n)]
                    if ip.cls == "MEqualPowerInterpolator":
                        shape = 1
                    elif ip.cls == "MLinearInterpolator" and n == 2:
                        shape = 0
                    else:
                        shape = 1
                        self.warn["фейд с произвольной кривой (длина точная, форма приближена)"] += 1
                    return (max(p[0] for p in pts) - min(p[0] for p in pts), shape)
        return (0.0, 0)

    def audio_item(self, e, part, track_unit, spt):
        flags = struct.unpack_from(">H", self.d, e.start)[0]
        start, length, offset = (self.f64(e.start + k) for k in (2, 10, 18))
        clip = self.event_clip(e)
        if clip is None:
            self.warn["событие без распознанного аудиоклипа (пропущено)"] += 1
            return []
        info = self.clip_info(clip)
        rate = info["rate"]
        if not rate:
            self.warn["клип без данных о файле (пропущен)"] += 1
            return []
        volume = struct.unpack_from(">f", self.d, e.end - 8)[0]
        if not 0.0 <= volume <= 16.0:
            self.warn["не удалось прочитать громкость события"] += 1
            volume = 1.0
        fin, finshape = self.fade(e, "MFadeIn")
        fout, foutshape = self.fade(e, "MFadeOut")
        it = {"len": length / rate, "off": offset / rate, "vol": volume, "mute": bool(flags & 1),
              "fin": fin / rate, "finshape": finshape, "fout": fout / rate, "foutshape": foutshape,
              "name": info["name"]}
        if part is None:
            it["pos"] = start * track_unit
        else:
            pstart, plen, poff = (self.f64(part.start + k) for k in (2, 10, 18))
            inner = self.unit(next((c for c in part.ch if c.cls == "MAudioPart"), None), spt)
            pos = pstart * track_unit + (start - poff) * inner
            lo, hi = pstart * track_unit, (pstart + plen) * track_unit
            if pos < lo:
                cut = lo - pos
                pos, it["off"], it["len"], it["fin"] = lo, it["off"] + cut, it["len"] - cut, 0.0
            if pos + it["len"] > hi:
                it["len"], it["fout"] = hi - pos, 0.0
            if it["len"] <= 1e-6:
                return []
            it["pos"] = pos
            if struct.unpack_from(">H", self.d, part.start)[0] & 1:
                it["mute"] = True
        return self.split_by_segments(it, info)

    def split_by_segments(self, it, info):
        """One REAPER item per file piece that the event passes through."""
        rate = info["rate"]
        s, e = it["off"], it["off"] + it["len"]
        out, covered = [], 0.0
        for pos, length, fstart, (name, path, frate, frames) in sorted(info["segments"]):
            a, b = max(s, pos / rate), min(e, (pos + length) / rate)
            if b - a <= 2e-4:
                continue
            piece = dict(it, pos=it["pos"] + a - s, len=b - a, off=fstart / rate + a - pos / rate,
                         file=name, path=path)
            if a > s + 2e-4:
                piece["fin"] = 0.0
            if b < e - 2e-4:
                piece["fout"] = 0.0
            if piece["off"] + piece["len"] > frames / rate + 0.002:
                self.warn["событие длиннее своего файла"] += 1
            covered += b - a
            out.append(piece)
        if e - s - covered > 0.002:
            self.warn["событие выходит за пределы своего клипа"] += 1
        return out

    @staticmethod
    def resolve_overlaps(items):
        """Steinberg plays only the topmost event; REAPER plays all. Items are in
        stacking order (later = on top). A matched fade-out/fade-in pair is a
        crossfade and stays; anything else that is covered gets cut away."""
        stats = collections.Counter()
        done = []
        for top in items:
            if top["mute"]:
                done.append(top)
                continue
            s, e = top["pos"], top["pos"] + top["len"]
            kept = []
            for low in done:
                a, b = low["pos"], low["pos"] + low["len"]
                ov = min(b, e) - max(a, s)
                if low["mute"] or ov <= 1e-4:
                    kept.append(low)
                    continue
                xf_tail = a < s < b <= e and low["fout"] >= ov * 0.9 and top["fin"] >= ov * 0.9
                xf_head = s < a < e <= b and top["fout"] >= ov * 0.9 and low["fin"] >= ov * 0.9
                if xf_tail or xf_head:
                    stats["crossfade"] += 1
                    kept.append(low)
                    continue
                stats["covered"] += 1
                if a < s - 1e-4:                       # part left of the top event
                    left = dict(low, len=s - a, fout=min(low["fout"], s - a) if b <= s else 0.0)
                    left["fout"] = 0.0
                    kept.append(left)
                if b > e + 1e-4:                       # part right of the top event
                    cut = e - a
                    kept.append(dict(low, pos=e, off=low["off"] + cut, len=b - e, fin=0.0))
            kept.append(top)
            done = kept
        return sorted(done, key=lambda i: i["pos"]), stats

    # ---------- MIDI
    def midi_part(self, ev, track_unit, spt):
        pstart, plen, poff = (self.f64(ev.start + k) for k in (2, 10, 18))
        part = next((c for c in ev.ch if c.cls == "MMidiPart"), None)
        if part is None:
            return None
        name_len = u32(self.d, part.start)
        head = part.start + 4 + name_len
        count = u32(self.d, head + 12)
        decls = [c for c in part.ch]
        i = decls[-1].end if decls else head + 17
        events = []
        for _ in range(count):
            kind = self.d[i]
            if kind not in (0x90, 0xA0, 0xB0, 0xC0, 0xD0, 0xE0) or i + 18 > part.end:
                self.warn["MIDI: часть событий не распознана"] += 1
                break
            pos = self.f64(i + 1)
            data1, data2 = self.d[i + 10], self.d[i + 11]
            if kind == 0x90:
                length = self.f64(i + 18)
                events.append((pos, kind, data1, data2, length, self.d[i + 42]))
                i += 43
            else:
                events.append((pos, kind, data1, data2, 0.0, 0))
                i += 18
        inner = self.unit(part, spt) / spt          # part units -> ticks
        ticks = plen * track_unit / spt
        out = []
        for pos, kind, d1, d2, length, off_vel in events:
            t, length = (pos - poff) * inner, length * inner
            if t < -1e-6 or t >= ticks:
                continue
            if kind == 0x90:
                out.append((t, 1, 0x90, d1 & 127, max(1, d2 & 127)))
                out.append((min(t + length, ticks), 0, 0x80, d1 & 127, off_vel & 127))
            else:
                out.append((t, 1, kind, d1 & 127, d2 & 127))
        flags = struct.unpack_from(">H", self.d, ev.start)[0]
        return {"midi": sorted(out), "pos": pstart * track_unit, "len": plen * track_unit, "ticks": ticks,
                "name": self.string(part.start), "mute": bool(flags & 1)}

    # ---------- tracks
    def channel(self, t):
        dev = self.d[t.start:t.end]
        res = {"vol": None, "pan": 0.0, "raw": None, "plugins": []}
        k = dev.find(b"\0\0\0\x07Volume\0")
        if k >= 0:
            v = dev.find(b"Value\0\x00\x04", k, k + 80)
            if v >= 0:
                raw = struct.unpack_from(">d", dev, v + 8)[0]
                res["raw"] = raw
                res["vol"] = (raw / UNITY) ** FADER_EXP if raw > 0 else 0.0
        k = dev.find(b"Standard Panner\0")
        if k >= 0:
            a = dev.find(b"audioComponent", k)
            if a >= 0:
                x, y = struct.unpack_from("<ff", dev, a + 23)
                if x == y and 0 <= x <= 1:
                    res["pan"] = x * 2 - 1
                elif not (x == 0.0 and y == 1.0):
                    self.warn["нестандартная стереопанорама (оставлена по центру)"] += 1
        i = 0
        while True:
            i = dev.find(b"\0\0\0\x0cPlugin Name\0", i + 1)
            if i < 0:
                break
            name = self.string(t.start + i + 16 + 3)
            if name and name != "Standard Panner":
                res["plugins"].append(name)
        return res

    def tracks(self, spt):
        out = []

        def children(parent):
            return [n for n in self.nodes if n.cls in TRACKS and self.owner(n, TRACKS) is parent]

        def emit(t, depth, inherited_mute):
            flags = struct.unpack_from(">H", self.d, t.start)[0]
            holder = next((c for c in t.ch if c.cls in ("MListNode", "MTrackList")), None)
            name = self.string(holder.start) if holder else ""
            muted = bool(flags & 0x41)
            rec = {"name": name, "kind": t.cls, "depth": depth, "mute": muted, "items": [],
                   "overlap": collections.Counter(), "chan": None}
            out.append(rec)
            if t.cls == "MFolderTrack":
                kids = children(t)
                rec["folder"] = bool(kids)
                for k in kids:
                    emit(k, depth + 1, muted or inherited_mute)
                return
            rec["chan"] = self.channel(t)
            mine = [n for n in self.walk(t) if self.owner(n, TRACKS) is t]
            unit = self.list_unit(t, spt)
            rec["linear"] = unit == 1.0
            if t.cls == "MAudioTrackEvent":
                items, count = [], 0
                for e in mine:
                    if e.cls == "MAudioEvent":
                        part = self.owner(e, ("MAudioPartEvent",) + TRACKS)
                        part = part if part.cls == "MAudioPartEvent" else None
                        pieces = self.audio_item(e, part, unit, spt)
                        count += bool(pieces)
                        items += pieces
                rec["events"] = count
                rec["items"], rec["overlap"] = self.resolve_overlaps(items)
            elif t.cls == "MMidiTrackEvent":
                for e in mine:
                    if e.cls == "MMidiPartEvent":
                        p = self.midi_part(e, unit, spt)
                        if p:
                            rec["items"].append(p)

        for t in children(None):
            emit(t, 0, False)
        return out

    def markers(self, spt):
        res = []
        for n in self.nodes:
            if n.cls == "MMarkerEvent" and self.owner(n, ("MMarkerTrackEvent", "PAudioClip")) is not None \
                    and self.owner(n, ("MMarkerTrackEvent", "PAudioClip")).cls == "MMarkerTrackEvent":
                track = self.owner(n, ("MMarkerTrackEvent",))
                pos = self.f64(n.start + 2) * self.list_unit(track, spt)
                if 0 <= pos < 36000:
                    res.append(pos)
        return sorted(res)


# ---------------------------------------------------------------- RPP writer
def q(text):
    text = (text or "").replace("\r", " ").replace("\n", " ")
    for mark in ('"', "'", "`"):
        if mark not in text:
            return mark + text + mark
    return '"' + text.replace('"', "'") + '"'


def midi_source(item, bpm):
    lines = ["      <SOURCE MIDI", "        HASDATA 1 %d QN" % PPQ]
    last = 0
    for t, _, status, d1, d2 in item["midi"]:
        tick = int(round(t))
        lines.append("        E %d %02x %02x %02x" % (tick - last, status, d1, d2))
        last = tick
    lines.append("        E %d b0 7b 00" % max(0, int(round(item["ticks"])) - last))
    lines.append("      >")
    return lines


def write_rpp(project, out_path):
    bpm, num, den = project.tempo()
    spt = 60.0 / bpm / PPQ
    tracks = project.tracks(spt)
    rates = collections.Counter(f[2] for f in (project.audiofiles or {}).values())
    rate = int(rates.most_common(1)[0][0]) if rates else 48000
    out_dir = os.path.dirname(os.path.abspath(out_path))
    L = ['<REAPER_PROJECT 0.1 "7.0" 0', "  SAMPLERATE %d 1 0" % rate,
         "  TEMPO %.6f %d %d" % (bpm, num, den)]
    for i, pos in enumerate(project.markers(spt), 1):
        L.append('  MARKER %d %.9f "Marker %d" 0' % (i, pos, i))

    prev_depth_after = []
    for n, t in enumerate(tracks):
        nxt = tracks[n + 1]["depth"] if n + 1 < len(tracks) else 0
        if t["kind"] == "MFolderTrack" and t.get("folder"):
            bus = "1 1"
        elif nxt < t["depth"]:
            bus = "2 %d" % (nxt - t["depth"])
        else:
            bus = "0 0"
        chan = t["chan"] or {"vol": None, "pan": 0.0}
        vol = 1.0 if chan["vol"] is None else chan["vol"]
        L += ["  <TRACK", "    NAME " + q(t["name"]),
              "    VOLPAN %.9f %.6f -1 -1 1" % (vol, chan["pan"]),
              "    MUTESOLO %d 0 0" % t["mute"], "    ISBUS " + bus]
        for it in t["items"]:
            L += ["    <ITEM", "      POSITION %.10f" % it["pos"], "      LENGTH %.10f" % it["len"],
                  "      LOOP 0", "      MUTE %d 0" % it["mute"], "      NAME " + q(it["name"])]
            if "midi" in it:
                L += midi_source(it, bpm)
            else:
                path = it["path"] or os.path.join(project.dir, "Audio", it["file"] or "missing.wav")
                rel = os.path.relpath(path, out_dir)
                src = path if rel.startswith("..") else rel
                L += ["      FADEIN %d %.10f 0 %d 0 0 0" % (it["finshape"], it["fin"], it["finshape"]),
                      "      FADEOUT %d %.10f 0 %d 0 0 0" % (it["foutshape"], it["fout"], it["foutshape"]),
                      "      VOLPAN %.9f 0 1 -1" % it["vol"], "      SOFFS %.10f" % it["off"],
                      "      <SOURCE WAVE", "        FILE " + q(src), "      >"]
            L.append("    >")
        L.append("  >")
    L.append(">")
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(L) + "\n")
    return bpm, num, den, rate, tracks


def report(project, out_path, bpm, num, den, rate, tracks):
    audio = [i for t in tracks for i in t["items"] if "file" in i]
    midi = [i for t in tracks for i in t["items"] if "midi" in i]
    missing = sorted({i["file"] for i in audio if not i["path"]})
    overlap = sum((t["overlap"] for t in tracks), collections.Counter())
    R = ["Источник: " + project.path, "Результат: " + out_path,
         "Темп %g, размер %d/%d, частота %d Гц" % (bpm, num, den, rate),
         "Дорожек и папок: %d; аудиособытий в оригинале: %d; аудиоайтемов в REAPER: %d; MIDI-партий: %d"
         % (len(tracks), sum(t.get("events", 0) for t in tracks), len(audio), len(midi)),
         "Используется аудиофайлов: %d; не найдено: %d" % (len({i["file"] for i in audio}), len(missing)),
         "Наложения: кроссфейдов сохранено %d, перекрытых участков обрезано %d" % (overlap["crossfade"], overlap["covered"])]
    R += ["  НЕ НАЙДЕН: " + m for m in missing]
    linear = sum(bool(t.get("linear")) for t in tracks if t["kind"] != "MFolderTrack")
    if linear:
        R.append("Дорожек с линейной временной базой (позиции в секундах): %d" % linear)
    if project.warn:
        R.append("Предупреждения:")
        R += ["  %s: %d" % kv for kv in project.warn.items()]
    R.append("")
    R.append("Дорожки (фейдер: значение из оригинала -> дБ приблизительно; плагины только перечислены):")
    for t in tracks:
        c = t["chan"]
        vol = ""
        if c and c["raw"] is not None:
            db = "-inf" if c["vol"] == 0 else "%+.1f дБ" % (20 * math.log10(c["vol"]))
            vol = " | фейдер %.0f -> %s" % (c["raw"], db)
        plug = " | плагины: " + ", ".join(c["plugins"]) if c and c["plugins"] else ""
        R.append("%s%s%s | айтемов %d%s%s" % ("  " * t["depth"], t["name"] or "(без имени)",
                 " [mute]" if t["mute"] else "", len(t["items"]), vol, plug))
    return "\n".join(R) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("project")
    ap.add_argument("-o", "--output")
    ap.add_argument("--no-overwrite", action="store_true")
    a = ap.parse_args()
    out = a.output or os.path.splitext(os.path.abspath(a.project))[0] + " (from %s).rpp" % os.path.splitext(a.project)[1][1:]
    if a.no_overwrite and os.path.exists(out):
        print(out)
        return
    project = Project(a.project)
    result = write_rpp(project, out)
    text = report(project, out, *result)
    with open(os.path.splitext(out)[0] + " - report.txt", "w", encoding="utf-8") as fh:
        fh.write(text)
    sys.stdout.write(text)


if __name__ == "__main__":
    main()

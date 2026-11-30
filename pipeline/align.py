"""Align textbook article audio (whole-article recordings) to sentence boundaries.

Method (no ASR available for Taiwanese here, so this is a heuristic):
  1. ffmpeg silencedetect gives pauses (>= MIN_PAUSE s) and the speech span.
  2. Text is reduced to syllable-weighted units (1 per Han char, 1 per Latin syllable);
     candidate cut points are punctuation positions (strong: 。！？；, paragraph ends; weak: ，：、).
  3. A monotonic dynamic programme matches pauses to cut points, assuming a constant
     speaking rate, penalising unmatched long pauses and unmatched sentence ends.
  4. Read-aloud passages are cut only at *matched strong* boundaries whose pause is long
     and whose timing residual is small; articles that fit poorly yield no passages.
Output per article: list of {t0, t1, text, fit} passages (seconds, original text with para breaks).
"""
import json, os, re, subprocess

MIN_PAUSE = 0.35
STRONG = set("。！？；!?;")
WEAK = set("，：、,:")
LATIN = re.compile(r"[A-Za-zÀ-ɏ̀-ͯ]+(?:-[A-Za-zÀ-ɏ̀-ͯ]+)*")


def pauses(path):
    out = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", path, "-af",
                          f"silencedetect=noise=-38dB:d={MIN_PAUSE}", "-f", "null", "-"],
                         capture_output=True, text=True).stderr
    s = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", out)]
    e = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", out)]
    t = re.findall(r"time=(\d+):(\d+):([\d.]+)", out)
    h, m, sec = t[-1]
    dur = int(h) * 3600 + int(m) * 60 + float(sec)
    if len(e) < len(s):
        e.append(dur)
    return [(max(0.0, a), b) for a, b in zip(s, e)], dur


def units(text):
    """Yield (weight, char) over text: Latin syllable runs count per syllable, Han chars count 1."""
    i = 0
    while i < len(text):
        m = LATIN.match(text, i)
        if m:
            yield m.group().count("-") + 1, text[i:m.end()]
            i = m.end()
            continue
        ch = text[i]
        w = 1 if ("㐀" <= ch <= "鿿" or "\U00020000" <= ch <= "\U0003ffff" or ch.isdigit()) else 0
        yield w, ch
        i += 1


def cut_points(title, paras):
    """Return (total_weight, points) where points = [(weight_offset, char_index_in_body, strength)].
    char_index is an index into body = '\n'.join(paras) (title excluded; title is spoken first)."""
    pts = []
    w = sum(x for x, _ in units(title))
    pts.append((w, 0, 2))  # end of title = start of body
    body = "\n".join(paras)
    ci = 0
    for x, ch in units(body):
        w += x
        ci += len(ch)
        if ch == "\n":
            pts[-1] = (pts[-1][0], pts[-1][1], 2) if pts and pts[-1][1] == ci - 1 else pts[-1]
            pts.append((w, ci, 2))
        elif ch in STRONG:
            pts.append((w, ci, 2))
        elif ch in WEAK:
            pts.append((w, ci, 1))
    # strip trailing closing quotes into the boundary
    return w, pts, body


def align(path, title, paras):
    P, dur = pauses(path)
    if not P:
        return None
    # speech span: after leading silence, before trailing silence
    s0 = P[0][1] if P[0][0] <= 0.05 else 0.0
    s1 = P[-1][0] if P[-1][1] >= dur - 0.05 else dur
    inner = [(a, b) for a, b in P if a > s0 + 0.05 and b < s1 - 0.05]
    N, pts, body = cut_points(title, paras)
    r = (s1 - s0) / N  # seconds per syllable (pauses included)
    K, M = len(inner), len(pts)
    mids = [(a + b) / 2 for a, b in inner]
    INF = float("inf")

    def seg_cost(dt, dw):
        exp = r * dw
        return (dt - exp) ** 2 / (0.04 * exp * exp + 0.5 * exp + 1.0)

    def unmatched_pause_pen(i0, i1):  # pauses strictly between i0 and i1
        return sum(max(0.0, (inner[k][1] - inner[k][0]) - 0.4) * 6 for k in range(i0 + 1, i1))

    def unmatched_pts_pen(j0, j1):
        return sum(1.5 if pts[k][2] == 2 else 0.0 for k in range(j0 + 1, j1))

    # dp over states (i, j): pause i matched to point j; virtual start state (-1, -1) at (s0, 0)
    best = {}
    back = {}
    for i in range(K):
        for j in range(M):
            pred = s0 + r * pts[j][0]
            if abs(mids[i] - pred) > 25:
                continue
            cands = [((-1, -1), seg_cost(mids[i] - s0, pts[j][0]) + unmatched_pause_pen(-1, i) + unmatched_pts_pen(-1, j))]
            for i2 in range(max(0, i - 5), i):
                for j2 in range(max(0, j - 12), j):
                    if (i2, j2) in best:
                        c = best[(i2, j2)] + seg_cost(mids[i] - mids[i2], pts[j][0] - pts[j2][0]) \
                            + unmatched_pause_pen(i2, i) + unmatched_pts_pen(j2, j)
                        cands.append(((i2, j2), c))
            prev, c = min(cands, key=lambda x: x[1])
            best[(i, j)] = c
            back[(i, j)] = prev
    if not best:
        return None
    # finish: last matched to end
    fin = []
    for (i, j), c in best.items():
        fin.append(((i, j), c + seg_cost(s1 - mids[i], N - pts[j][0]) + unmatched_pause_pen(i, K) + unmatched_pts_pen(j, M)))
    (i, j), total = min(fin, key=lambda x: x[1])
    match = []
    while (i, j) != (-1, -1):
        match.append((i, j))
        i, j = back[(i, j)]
    match.reverse()
    # local residual: compare each matched time with interpolation between its matched neighbours
    resid = []
    tl = [s0] + [mids[i] for i, _ in match] + [s1]
    wl = [0] + [pts[j][0] for _, j in match] + [N]
    for k in range(1, len(tl) - 1):
        a, b = k - 1, k + 1
        exp = tl[a] + (tl[b] - tl[a]) * (wl[k] - wl[a]) / max(1e-9, wl[b] - wl[a])
        resid.append(abs(tl[k] - exp))
    strong_total = sum(1 for p in pts if p[2] == 2)
    strong_matched = sum(1 for _, j in match if pts[j][2] == 2)
    long_unmatched = sum(1 for k, (a, b) in enumerate(inner) if b - a >= 0.7 and k not in {i for i, _ in match})
    fit = dict(rate=round(1 / r, 2), cost=round(total / max(1, len(match)), 3),
               strong=f"{strong_matched}/{strong_total}", long_unmatched=long_unmatched, n=len(match))
    return dict(s0=s0, s1=s1, inner=inner, match=match, pts=pts, body=body, fit=fit, resid=resid)


def passages(res, tmin=45, tmax=88, wmin=110):
    """Cut read-aloud passages at confident strong boundaries."""
    if not res:
        return []
    inner, pts, body = res["inner"], res["pts"], res["body"]
    ok = []  # (weight, char_index, t_cut_start, t_cut_end)
    ok.append((pts[0][0], 0, None, None))  # start of body; time from title pause if matched
    title_time = None
    for (i, j), rr in zip(res["match"], res["resid"]):
        a, b = inner[i]
        conf = pts[j][2] == 2 and (b - a) >= 0.55 and rr <= 2.5
        if j == 0:
            title_time = (a, b)
            ok[0] = (pts[0][0], 0, a, b) if conf or (b - a) >= 0.5 else ok[0]
            continue
        if conf:
            ok.append((pts[j][0], pts[j][1], a, b))
    end_w = pts[-1][0] if pts else 0
    # passage end at the end of the article (trailing silence)
    total_w = sum(x for x, _ in units(body)) + pts[0][0]
    ok.append((total_w, len(body), res["s1"], res["s1"] + 0.5))
    out = []
    k = 0
    while k < len(ok) - 1:
        st = ok[k]
        if st[2] is None:
            k += 1
            continue
        t_start = max(0.0, st[3] - 0.25)
        best = None
        for m in range(k + 1, len(ok)):
            dt = ok[m][2] + 0.35 - t_start
            if dt > tmax:
                break
            if dt >= tmin and ok[m][0] - st[0] >= wmin:
                best = m
                # prefer to stop at a paragraph end
                if body[ok[m][1]:ok[m][1] + 1] == "\n" or ok[m][1] >= len(body):
                    break
        if best is None:
            k += 1
            continue
        en = ok[best]
        out.append(dict(t0=round(t_start, 2), t1=round(en[2] + 0.35, 2), text=body[st[1]:en[1]].strip(), w=en[0] - st[0]))
        k = best
    return out

if __name__ == "__main__":
    import sys
    ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    A = json.load(open(os.path.join(ROOT, "app/public/data/articles.json")))
    for a in A:
        if sys.argv[1:] and a["id"] not in sys.argv[1:]:
            continue
        paras = ["".join(s["t"] for s in p) for p in a["paras"]]
        res = align(os.path.join(ROOT, "app/public/audio", a["audio"]), a["title"], paras)
        ps = passages(res)
        print(a["id"], a["title"], res and res["fit"], [(p["t0"], p["t1"], p["w"]) for p in ps])
        if sys.argv[1:]:
            for p in ps:
                print("  ", p["t0"], p["t1"], p["text"][:30], "…", p["text"][-15:])

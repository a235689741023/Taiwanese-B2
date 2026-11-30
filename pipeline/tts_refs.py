"""Synthesize audio for speaking-task reference answers (AI-written + official sample texts).

Pipeline (network required; results are cached so re-runs are offline):
  1. Han → Tâi-lô (KIP) with 意傳 hokbu `/tau` (word segmentation + reading).
  2. Each segmented word is checked against the MOE dictionary (pipeline/dictionary.py):
     - word in dictionary but reading not among its readings → flagged for manual review (not replaced:
       a single dictionary reading can be wrong in context, e.g. 人工智慧 jîn-kang, 這陣囡仔 tsit-tīn);
     - word not in dictionary → each syllable checked against its character's readings; mismatches flagged.
  3. Tâi-lô → speech with 意傳 hapsing `/bangtsam`, one sentence per request, joined with short pauses.
Outputs:
  app/public/audio/ref/<key>.mp3, content/tts/refs.json (romanisation + flags), content/tts/report.md.
The voice is synthetic: tone sandhi / polyphone errors are possible. The terms of use of the two
services could not be verified (2026-12); see README.
"""
import hashlib, json, os, re, subprocess, sys, time, unicodedata, urllib.parse, urllib.request

sys.path.insert(0, os.path.dirname(__file__))
from dictionary import Dict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE = os.path.join(ROOT, "data-raw", "tts-cache")
OUT_AUDIO = os.path.join(ROOT, "app", "public", "audio", "ref")
OUT_JSON = os.path.join(ROOT, "content", "tts", "refs.json")
REPORT = os.path.join(ROOT, "content", "tts", "report.md")
UA = {"User-Agent": "taigi-b2-study-pipeline/1.0"}

nfc = lambda s: unicodedata.normalize("NFC", s)

# Hand-checked corrections of the automatic romanisation (each verified against the MOE dictionary and
# the sentence context in content/tts/report.md). Applied by segmented word, so only add words whose
# reading does not depend on context. NOT included on purpose: 這陣 (tsit-tīn "this group" in 這陣囡仔),
# 人工 (jîn-kang in 人工智慧), 十分 (tsa̍p-hun in 五十分).
OVERRIDES = {
    "就是": "tō-sī", "是按怎": "sī-án-tsuánn", "仝款": "kāng-khuán", "啥物": "siánn-mih",
    "牌子": "pâi-tsú", "指出": "tsí-tshut", "彼種": "hit-tsióng", "𨑨迌物仔": "tshit-thô-mih-á",
}


def items():
    P = json.load(open(os.path.join(ROOT, "content", "ai", "prompts.json")))
    out = []
    for k in ("situational", "picture", "speech"):
        for it in P[k]:
            out.append((it["id"], it["ref"]))
    ex = json.load(open(os.path.join(ROOT, "content", "exam-sample.json")))
    for i, p in enumerate(ex["speaking"]["parts"]):
        text = p["prompt"] if p["title"] == "文章朗讀" else p["ref"]
        out.append((f"official-s{i}", text))
    return out


def cached(kind, key, fetch):
    os.makedirs(CACHE, exist_ok=True)
    h = hashlib.sha1(key.encode()).hexdigest()[:16]
    ext = "json" if kind == "kip" else "mp3"
    fp = os.path.join(CACHE, f"{kind}-{h}.{ext}")
    if not os.path.exists(fp):
        for attempt in range(7):
            try:
                data = fetch()
                break
            except Exception as e:  # network hiccup: back off and retry
                print("  retry", kind, attempt, e)
                time.sleep(10 * (attempt + 1))
        else:
            raise RuntimeError(f"{kind} failed for {key[:30]}")
        with open(fp, "wb") as f:
            f.write(data)
        time.sleep(1.2)
    return fp


def kip(text):
    def fetch():
        req = urllib.request.Request("https://hokbu.ithuan.tw/tau", data=urllib.parse.urlencode({"taibun": text}).encode(), headers=UA)
        return urllib.request.urlopen(req, timeout=90).read()
    return json.load(open(cached("kip", text, fetch)))


def tts(lo):
    def fetch():
        req = urllib.request.Request("https://hapsing.ithuan.tw/bangtsam?" + urllib.parse.urlencode({"taibun": lo}), headers=UA)
        data = urllib.request.urlopen(req, timeout=90).read()
        if len(data) < 500 or not (data[:3] == b"ID3" or data[:2] == b"\xff\xf3" or data[:2] == b"\xff\xfb"):
            raise RuntimeError("not mp3")
        return data
    return cached("tts", lo, fetch)


def strip_marks(r):
    return re.sub(r"^【.】", "", r).lstrip("-").lower()


def check(D, tokens):
    """tokens: list of (han, lo). Returns corrected list and flags."""
    fixed, flags = [], []
    for han, lo in tokens:
        if not re.search(r"[㐀-鿿\U00020000-\U0003ffff]", han):
            fixed.append((han, lo)); continue
        han_c = han.replace("-", "")
        if han_c in OVERRIDES:
            fixed.append((han, OVERRIDES[han_c])); continue
        lo_n = nfc(lo).lower()
        rs = [nfc(strip_marks(x)) for r in D.readings(han_c) for x in r.split("/")]
        if rs:
            # compare syllables only: hyphens, spaces and neutral-tone marks are not treated as differences
            key = lambda r: re.sub(r"[-\s]+", "-", r).strip("-")
            if key(lo_n) not in {key(r) for r in rs}:
                uniq = sorted(set(rs))
                flags.append(f"{han_c}：{lo}（辭典讀音 {' / '.join(uniq[:4])}）")
            fixed.append((han, lo)); continue
        # not a dictionary word: syllable-by-character check
        chars = [c for c in han_c]
        syls = lo_n.split("-")
        if len(chars) == len(syls):
            for c, s in zip(chars, syls):
                cr = [nfc(strip_marks(r)) for r in D.readings(c)]
                if cr and s not in cr:
                    flags.append(f"{han_c} 的「{c}」：{s}（辭典單字讀音 {' / '.join(sorted(set(cr))[:4])}）")
        fixed.append((han, lo))
    return fixed, flags


def join_lo(tokens):
    out = ""
    for han, lo in tokens:
        if lo in (",", ".", "?", "!", ";", ":") or not re.search(r"\w", lo):
            out += lo if lo in ",.?!;:" else ""
        else:
            out += (" " if out and not out.endswith(" ") else "") + lo
    out = out.strip().lower()
    # sentence-initial capitals only
    return re.sub(r"(^|[.?!]\s+)(\w)", lambda m: m.group(1) + m.group(2).upper(), out)


def main():
    D = Dict()
    os.makedirs(OUT_AUDIO, exist_ok=True)
    os.makedirs(os.path.dirname(OUT_JSON), exist_ok=True)
    result, report = {}, []
    todo = items()
    for n, (key, text) in enumerate(todo, 1):
        text = re.sub(r"\s+", "", text)
        k = kip(text)
        tokens = []
        for seg in k["分詞"].split(" "):
            if "｜" in seg:
                h, l = seg.split("｜", 1)
                tokens.append((h, l))
        fixed, flags = check(D, tokens)
        # sentences for synthesis: split on . ? ! ; and long comma runs
        lo_full = join_lo(fixed)
        sents = [s.strip() for s in re.split(r"(?<=[.?!;])\s*", lo_full) if re.search(r"\w", s)]
        parts = [tts(s) for s in sents]
        dst = os.path.join(OUT_AUDIO, f"{key}.mp3")
        # concat with 0.35 s pauses, normalise loudness, mono 48 kbps
        args = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
        for p in parts:
            args += ["-i", p]
        args += ["-f", "lavfi", "-t", "0.35", "-i", "anullsrc=r=16000:cl=mono"]
        sil = len(parts)
        chain = "".join(f"[{i}:a][{sil}:a]" if i < len(parts) - 1 else f"[{i}:a]" for i in range(len(parts)))
        nseg = 2 * len(parts) - 1
        args += ["-filter_complex", f"{chain}concat=n={nseg}:v=0:a=1,loudnorm=I=-18:TP=-1.5[o]", "-map", "[o]",
                 "-ar", "22050", "-ac", "1", "-b:a", "48k", dst]
        subprocess.run(args, check=True)
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", dst],
                                   capture_output=True, text=True).stdout.strip())
        result[key] = dict(roman=lo_full, audio=f"ref/{key}.mp3", dur=round(dur, 1), flags=flags)
        report.append((key, text, lo_full, dur, flags))
        print(f"[{n}/{len(todo)}] {key} {len(sents)} sents {dur:.1f}s flags={len(flags)}")
    json.dump(result, open(OUT_JSON, "w"), ensure_ascii=False, indent=1)
    with open(REPORT, "w") as f:
        f.write("# 口說參考答案語音合成報告\n\n")
        f.write("- 漢字轉臺羅：意傳 hokbu `/tau`；語音：意傳 hapsing `/bangtsam`（合成語音，非真人）。\n")
        f.write("- 每個斷詞都和教育部常用詞辭典比對；下面列出辭典讀音不一致的地方，請優先人工檢查。\n")
        f.write(f"- 共 {len(report)} 則，旗標 {sum(len(r[4]) for r in report)} 筆。\n\n")
        for key, text, lo, dur, flags in report:
            f.write(f"## {key}（{dur:.0f} 秒）\n\n{text}\n\n{lo}\n\n")
            for fl in flags:
                f.write(f"- {fl}\n")
            f.write("\n")


if __name__ == "__main__":
    main()

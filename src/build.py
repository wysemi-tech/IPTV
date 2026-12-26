#!/usr/bin/env python3
"""Build a mainland-China-only Extended M3U playlist."""

import argparse
import json
import math
import re
import sys
import time
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, urljoin, urlsplit


USER_AGENT = "Mozilla/5.0 (Linux; Android 11; TV) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
ATTRIBUTE_RE = re.compile(r'([\w-]+)="([^"]*)"')
SPACE_RE = re.compile(r"\s+")

# Mainland-only means Hong Kong, Macao, Taiwan, overseas and adult channels are
# intentionally excluded. Shopping and test channels are omitted for usability.
BLOCKED_TEXT = (
    "香港", "澳门", "澳門", "台湾", "台灣", "凤凰", "鳳凰", "翡翠", "明珠",
    "tvb", "viutv", "rthk", "hktv", "澳门", "macao", "macau", "taiwan",
    "hong kong", "geo-blocked", "voa", "supreme master", "pet club", "adult", "xxx", "成人", "购物", "購物", "导购", "測試", "测试",
    "韩国", "日本", "美国", "英国", "法国", "德国", "俄罗斯", "海外",
    "nhk", "abn china", "angel tv", "ando tv", "tv brics",
    "更新时间", "维护时间", "维护内容", "温馨提示", "免费订阅", "请勿贩卖",
    # Taiwan broadcasters whose channel names do not contain 台湾
    "三立", "东森", "東森", "中天", "八大", "公视", "公視", "民视", "民視",
    "纬来", "緯來", "靖天", "靖洋", "龙华", "龍華", "龙祥", "龍祥", "华视",
    "華視", "台视", "台視", "中视", "中視", "非凡", "年代", "壹电视", "壹電視",
    "镜电视", "鏡電視", "寰宇", "好消息", "大爱", "大愛", "人间卫视", "人間衛視",
    "tvbs", "set tv", "ebc", "cti tv", "gala tv", "pts", "ftv", "videoland",
)

BLOCKED_NAMES = {"j2", "cna", "home plus", "pet club", "supreme master", "voa tv china", "voa tv china (1080p)"}

GROUP_ORDER = {
    "央视": 0,
    "卫视": 1,
    "地方台": 2,
    "其他": 3,
}

EXPIRING_QUERY_KEYS = {
    "auth_key", "expires", "expire", "expiration", "sign", "signature",
    "token", "txsecret", "txtime", "user_session_id",
}


@dataclass(frozen=True)
class Entry:
    name: str
    url: str
    attrs: Tuple[Tuple[str, str], ...] = ()

    def attr_dict(self) -> Dict[str, str]:
        return dict(self.attrs)


@dataclass(frozen=True)
class ProbeResult:
    ok: bool
    final_url: str
    latency_ms: int = 0
    speed_kbps: int = 0
    resolution: str = ""
    reason: str = ""


@dataclass(frozen=True)
class VerifiedEntry:
    entry: Entry
    probe: ProbeResult


def _get_bytes(url: str, timeout: int, limit: int = 512 * 1024) -> Tuple[bytes, str, float]:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    started = time.monotonic()
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read(limit)
        final_url = response.geturl()
    return body, final_url, max(time.monotonic() - started, 0.001)


# MPEG-TS stream_type values for video codecs many TVs cannot decode in HLS.
TS_VIDEO_STREAM_TYPES = {0x01, 0x02, 0x10, 0x1B, 0x24, 0x42, 0xD1, 0xEA}
TS_BAD_VIDEO_STREAM_TYPES = {0x24}  # HEVC; AV1/VP9 arrive as private streams below
TS_BAD_REGISTRATIONS = {b"AV01", b"VP09", b"HVC1", b"HEV1"}


def ts_stream_types(segment: bytes):
    """Return (stream_types, registration_ids) from the first PMT in a TS segment.

    Direct media playlists carry no CODECS declaration, so HEVC and
    audio-only streams slipped past the master-playlist check. Parsing the
    PAT/PMT catches both. Returns (None, set()) when no PMT is present in
    the sampled bytes, in which case the caller must not reject the stream.
    """
    pmt_pids = set()
    packet = 188
    for offset in range(0, len(segment) - packet + 1, packet):
        pkt = segment[offset:offset + packet]
        if pkt[0] != 0x47:
            continue
        payload_start = bool(pkt[1] & 0x40)
        pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
        adaptation = (pkt[3] >> 4) & 0x3
        pos = 4
        if adaptation in (2, 3):
            pos += 1 + pkt[4]
        if adaptation == 2 or pos >= packet:
            continue
        payload = pkt[pos:]
        if not payload_start:
            continue
        if not payload:
            continue
        pointer = payload[0]
        if pointer + 1 >= len(payload):
            continue
        section = payload[1 + pointer:]
        if len(section) < 12 or section[0] not in (0x00, 0x02):
            continue
        section_length = ((section[1] & 0x0F) << 8) | section[2]
        section = section[:3 + section_length]
        if section[0] == 0x00:  # PAT
            body = section[8:-4]
            for i in range(0, len(body) - 3, 4):
                program = (body[i] << 8) | body[i + 1]
                if program:
                    pmt_pids.add(((body[i + 2] & 0x1F) << 8) | body[i + 3])
        elif pid in pmt_pids or not pmt_pids:  # PMT
            if len(section) < 16:
                continue
            program_info_length = ((section[10] & 0x0F) << 8) | section[11]
            pos2 = 12 + program_info_length
            types = set()
            registrations = set()
            while pos2 + 5 <= len(section) - 4:
                stream_type = section[pos2]
                es_info_length = ((section[pos2 + 3] & 0x0F) << 8) | section[pos2 + 4]
                descriptors = section[pos2 + 5:pos2 + 5 + es_info_length]
                dpos = 0
                while dpos + 2 <= len(descriptors):
                    tag, dlen = descriptors[dpos], descriptors[dpos + 1]
                    if tag == 0x05 and dlen >= 4:
                        registrations.add(descriptors[dpos + 2:dpos + 6])
                    dpos += 2 + dlen
                types.add(stream_type)
                pos2 += 5 + es_info_length
            if types:
                return types, registrations
    return None, set()


def probe_stream(url: str, timeout: int = 8, min_speed_kbps: int = 1000) -> ProbeResult:
    query_keys = {key.casefold() for key, _ in parse_qsl(urlsplit(url).query, keep_blank_values=True)}
    if query_keys & EXPIRING_QUERY_KEYS:
        return ProbeResult(False, url, reason="包含临时签名参数")
    if "/memfs/" in urlsplit(url).path.casefold():
        return ProbeResult(False, url, reason="临时转流地址(memfs)会过期")
    try:
        payload, final_url, playlist_seconds = _get_bytes(url, timeout)
        text = decode_payload(payload)
        if not text.lstrip().startswith("#EXTM3U"):
            return ProbeResult(False, final_url, reason="不是 HLS 播放列表")
        resolution = ""
        if "#EXT-X-STREAM-INF:" in text:
            lines = [line.strip() for line in text.replace("\r", "").split("\n")]
            variants = []
            for index, line in enumerate(lines):
                if not line.startswith("#EXT-X-STREAM-INF:"):
                    continue
                target = next(
                    (candidate for candidate in lines[index + 1:] if candidate and not candidate.startswith("#")),
                    "",
                )
                match = re.search(r"RESOLUTION=(\d+x\d+)", line, re.I)
                size = match.group(1).lower() if match else ""
                pixels = 0
                if size:
                    width, height = (int(value) for value in size.split("x", 1))
                    pixels = width * height
                codecs_match = re.search(r'CODECS="([^"]*)"', line, re.I)
                codecs = codecs_match.group(1).casefold() if codecs_match else ""
                if any(c in codecs for c in ("hvc1", "hev1", "hevc", "av01", "vp09")):
                    continue  # many TVs cannot decode HEVC/AV1 HLS
                bandwidth_match = re.search(r"BANDWIDTH=(\d+)", line, re.I)
                bandwidth = int(bandwidth_match.group(1)) if bandwidth_match else 0
                if target:
                    variants.append((pixels, bandwidth, size, target))
            if not variants:
                return ProbeResult(False, final_url, reason="主播放列表没有电视可解码的变体")
            _, _, resolution, variant_path = max(variants)
            payload, final_url, _ = _get_bytes(urljoin(final_url, variant_path), timeout)
            text = decode_payload(payload)
            if not text.lstrip().startswith("#EXTM3U"):
                return ProbeResult(False, final_url, reason="变体不是 HLS 播放列表")
        if "#EXT-X-ENDLIST" in text:
            return ProbeResult(False, final_url, reason="点播或已结束的播放列表")
        segment_paths = [
            line.strip()
            for line in text.replace("\r", "").split("\n")
            if line.strip() and not line.lstrip().startswith("#")
        ][-2:]
        if len(segment_paths) < 2:
            return ProbeResult(False, final_url, reason="媒体分片不足")
        downloaded = 0
        segment_seconds = 0.0
        for segment_path in segment_paths:
            segment, _, elapsed = _get_bytes(urljoin(final_url, segment_path), timeout)
            if not segment:
                return ProbeResult(False, final_url, reason="媒体分片为空")
            is_ts = segment[0:1] == b"\x47" and (len(segment) < 189 or segment[188:189] == b"\x47")
            is_fmp4 = len(segment) > 8 and segment[4:8] in (b"ftyp", b"styp", b"moof")
            if not (is_ts or is_fmp4):
                return ProbeResult(False, final_url, reason="媒体分片不是 TS/fMP4")
            if is_ts:
                types, registrations = ts_stream_types(segment)
                if types is not None:
                    if types & TS_BAD_VIDEO_STREAM_TYPES or registrations & TS_BAD_REGISTRATIONS:
                        return ProbeResult(False, final_url, reason="视频编码电视不兼容(HEVC/AV1/VP9)")
                    if not types & TS_VIDEO_STREAM_TYPES:
                        return ProbeResult(False, final_url, reason="无视频流(纯音频)")
            downloaded += len(segment)
            segment_seconds += elapsed
        speed_kbps = round(downloaded * 8 / max(segment_seconds, 0.001) / 1000)
        if speed_kbps < min_speed_kbps:
            return ProbeResult(
                False,
                final_url,
                latency_ms=round(playlist_seconds * 1000),
                speed_kbps=speed_kbps,
                resolution=resolution,
                reason="下载速率低于 {} kbps".format(min_speed_kbps),
            )
        return ProbeResult(
            True,
            final_url,
            latency_ms=round(playlist_seconds * 1000),
            speed_kbps=speed_kbps,
            resolution=resolution,
        )
    except Exception as error:
        return ProbeResult(False, url, reason=str(error))


def probe_stream_with_retry(url: str, timeout: int = 8, min_speed_kbps: int = 1000) -> ProbeResult:
    result = probe_stream(url, timeout, min_speed_kbps)
    if result.ok:
        return result
    # One retry separates transient failures from dead streams; a stream that
    # fails twice (403, timeout, non-HLS body) is excluded from the output.
    return probe_stream(url, timeout, min_speed_kbps)


def decode_payload(payload: bytes) -> str:
    for encoding in ("utf-8-sig", "gb18030", "big5"):
        try:
            return payload.decode(encoding)
        except UnicodeDecodeError:
            pass
    return payload.decode("utf-8", errors="replace")


def fetch(url: str, timeout: int = 25) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return decode_payload(response.read())


def parse_extinf(line: str) -> Tuple[str, Dict[str, str]]:
    attrs = dict(ATTRIBUTE_RE.findall(line))
    name = line.rsplit(",", 1)[-1].strip() if "," in line else "未命名频道"
    return name or "未命名频道", attrs


def parse_m3u(text: str) -> List[Entry]:
    entries: List[Entry] = []
    pending: Optional[Tuple[str, Dict[str, str]]] = None
    for raw_line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw_line.strip().lstrip("\ufeff")
        if not line:
            continue
        if line.upper().startswith("#EXTINF:"):
            pending = parse_extinf(line)
            continue
        if line.startswith("#"):
            continue
        if pending and re.match(r"^(?:https?|rtsp|rtmp|udp|rtp)://", line, re.I):
            name, attrs = pending
            entries.append(Entry(name=name, url=line, attrs=tuple(sorted(attrs.items()))))
        pending = None
    return entries


# Channel alias table borrowed from Guovin/iptv-api (config/alias.txt):
# main name,alias1,alias2,... with optional re: regex aliases.
ALIAS_FILE = Path(__file__).resolve().parent.parent / "config" / "alias.txt"
EPG_URL = "https://epg.112114.xyz/pp.xml.gz"
_ALIAS_MAP = None
_ALIAS_REGEX = None


def _load_aliases():
    global _ALIAS_MAP, _ALIAS_REGEX
    if _ALIAS_MAP is not None:
        return _ALIAS_MAP, _ALIAS_REGEX
    mapping, regexes = {}, []
    try:
        lines = ALIAS_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 2:
            continue
        main = parts[0]
        mapping[main.casefold()] = main
        for alias in parts[1:]:
            if alias.startswith("re:"):
                try:
                    regexes.append((re.compile(alias[3:]), main))
                except re.error:
                    continue
            elif alias:
                mapping[alias.casefold()] = main
    _ALIAS_MAP, _ALIAS_REGEX = mapping, regexes
    return mapping, regexes


def canonical_name(name: str) -> str:
    mapping, regexes = _load_aliases()
    hit = mapping.get(name.strip().casefold())
    if hit:
        return hit
    for pattern, main in regexes:
        if pattern.match(name.strip()):
            return main
    return name


def normalized_name(name: str) -> str:
    value = name.casefold().replace("中央电视台", "cctv").replace("央视", "cctv")
    value = re.sub(r"(?:高清|超清|蓝光|标清|频道|台|hd|fhd|uhd|4k|8k)", "", value)
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", value)


def channel_key(name: str) -> str:
    normalized = normalized_name(name)
    cctv = re.search(r"cctv(\d+\+?)", normalized)
    return "cctv" + cctv.group(1) if cctv else normalized


def _resolution_pixels(resolution: str) -> int:
    match = re.fullmatch(r"(\d+)x(\d+)", resolution)
    return int(match.group(1)) * int(match.group(2)) if match else 0


def _stream_identity(url: str) -> Tuple[str, Optional[int], str, str]:
    parsed = urlsplit(url)
    port = parsed.port
    if (parsed.scheme.casefold(), port) in {("http", 80), ("https", 443)}:
        port = None
    return ((parsed.hostname or "").casefold(), port, parsed.path, parsed.query)


def select_verified(candidates: Iterable[VerifiedEntry], per_channel: int = 3) -> List[VerifiedEntry]:
    candidate_list = [candidate for candidate in candidates if candidate.probe.ok]
    identity_channels: Dict[Tuple[str, Tuple[str, Optional[int], str, str]], set] = {}
    for candidate in candidate_list:
        for kind, url in (("original", candidate.entry.url), ("final", candidate.probe.final_url)):
            identity = (kind, _stream_identity(url))
            identity_channels.setdefault(identity, set()).add(channel_key(candidate.entry.name))
    conflicting = {identity for identity, channels in identity_channels.items() if len(channels) > 1}

    grouped: Dict[str, List[VerifiedEntry]] = {}
    for candidate in candidate_list:
        identities = {
            ("original", _stream_identity(candidate.entry.url)),
            ("final", _stream_identity(candidate.probe.final_url)),
        }
        if not identities & conflicting:
            grouped.setdefault(channel_key(candidate.entry.name), []).append(candidate)

    selected: List[VerifiedEntry] = []
    for key in sorted(grouped):
        ranked = sorted(
            grouped[key],
            key=lambda item: (
                0 if item.entry.url.casefold().startswith("https://") else 1,
                -item.probe.speed_kbps,
                -_resolution_pixels(item.probe.resolution),
                item.probe.latency_ms,
                item.entry.url,
            ),
        )
        hosts = set()
        for candidate in ranked:
            host = (urlsplit(candidate.entry.url).hostname or "").casefold()
            if not host or host in hosts:
                continue
            hosts.add(host)
            selected.append(candidate)
            if len(hosts) >= per_channel:
                break
    return selected


def is_mainland(entry: Entry) -> bool:
    attrs = entry.attr_dict()
    haystack = " ".join((entry.name, attrs.get("group-title", ""), attrs.get("tvg-country", ""))).casefold()
    if any(keyword.casefold() in haystack for keyword in BLOCKED_TEXT):
        return False
    if entry.name.strip().casefold() in BLOCKED_NAMES:
        return False
    country = attrs.get("tvg-country", "").strip().upper()
    if country and country not in {"CN", "CHN"}:
        return False
    tvg_id = attrs.get("tvg-id", "").casefold()
    if re.search(r"\.(tw|hk|mo)(@|$)", tvg_id):
        return False
    return bool(entry.name.strip() and entry.url.strip())


def channel_group(name: str, original_group: str = "") -> str:
    folded = name.casefold()
    if re.search(r"(?:cctv|央视|中央)", folded):
        return "央视"
    if "卫视" in name:
        return "卫视"
    if original_group in {"央视", "卫视", "地方台"}:
        return original_group
    return "地方台"


def clean_name(name: str) -> str:
    return SPACE_RE.sub(" ", name).strip().replace('"', "'")


def aggregate(playlists: Iterable[str]) -> List[Entry]:
    result: List[Entry] = []
    seen_urls = set()
    seen_pairs = set()
    for playlist in playlists:
        for entry in parse_m3u(playlist):
            if not is_mainland(entry):
                continue
            attrs = entry.attr_dict()
            name = canonical_name(clean_name(entry.name))
            if not is_mainland(Entry(name=name, url=entry.url, attrs=entry.attrs)):
                continue  # alias rename must not smuggle blocked channels back in
            url = entry.url.strip()
            pair = (normalized_name(name), url)
            if url in seen_urls or pair in seen_pairs:
                continue
            seen_urls.add(url)
            seen_pairs.add(pair)
            group = channel_group(name, attrs.get("group-title", ""))
            kept = {
                key: value
                for key, value in attrs.items()
                if key in {"tvg-id", "tvg-name", "tvg-logo"} and value
            }
            kept["group-title"] = group
            kept["tvg-id"] = name
            kept["tvg-name"] = name
            result.append(Entry(name=name, url=url, attrs=tuple(sorted(kept.items()))))
    return sorted(
        result,
        key=lambda item: (
            GROUP_ORDER[channel_group(item.name, item.attr_dict().get("group-title", ""))],
            normalized_name(item.name),
        ),
    )


def render(entries: Sequence[Entry]) -> str:
    lines = ['#EXTM3U x-tvg-url="{}"'.format(EPG_URL)]
    for entry in entries:
        attributes = " ".join(
            '{}="{}"'.format(key, value.replace('"', "'")) for key, value in entry.attrs
        )
        prefix = "#EXTINF:-1" + ((" " + attributes) if attributes else "")
        lines.extend(("{},{}".format(prefix, entry.name), entry.url))
    return "\n".join(lines) + "\n"


def _probe_candidates(
    entries: Sequence[Entry], timeout: int, workers: int, candidate_limit: int,
    min_speed_kbps: int,
) -> List[VerifiedEntry]:
    candidates: List[Entry] = []
    counts: Dict[str, int] = {}
    # HTTPS first: some TVs/players block plain-http HLS, and the candidate
    # cap would otherwise keep whichever sources happened to come first.
    entries = sorted(
        entries,
        key=lambda e: 0 if e.url.casefold().startswith("https://") else 1,
    )
    for entry in entries:
        if not entry.url.casefold().startswith(("http://", "https://")):
            continue
        key = channel_key(entry.name)
        if counts.get(key, 0) >= candidate_limit:
            continue
        counts[key] = counts.get(key, 0) + 1
        candidates.append(entry)

    verified: List[VerifiedEntry] = []
    failures = Counter()
    print("[CHECK] 开始验证 {} 个候选".format(len(candidates)), flush=True)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        futures = {
            executor.submit(probe_stream_with_retry, entry.url, timeout, min_speed_kbps): entry
            for entry in candidates
        }
        for future in as_completed(futures):
            entry = futures[future]
            result = future.result()
            if result.ok:
                verified.append(VerifiedEntry(entry, result))
            else:
                failures[result.reason or "未知错误"] += 1
    print(
        "[CHECK] {} 个候选，{} 个通过连续分片验证".format(len(candidates), len(verified)),
        flush=True,
    )
    if failures:
        summary = "; ".join(
            "{}: {}".format(reason, count) for reason, count in failures.most_common(8)
        )
        print("[CHECK] 主要失败原因: {}".format(summary), flush=True)
    return verified


def _media_sequence(text: str) -> Optional[int]:
    match = re.search(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", text)
    return int(match.group(1)) if match else None


def _last_segment(text: str) -> str:
    segments = [l.strip() for l in text.replace("\r", "").split("\n")
                if l.strip() and not l.lstrip().startswith("#")]
    return segments[-1] if segments else ""


def recheck_freshness(selected: List[VerifiedEntry], timeout: int, workers: int,
                      wait_seconds: int = 7) -> List[VerifiedEntry]:
    """Drop streams whose playlist stopped advancing (dead but still served)."""
    def snapshot(item: VerifiedEntry):
        try:
            payload, final_url, _ = _get_bytes(item.entry.url, timeout)
            text = decode_payload(payload)
            if "#EXT-X-STREAM-INF:" in text:
                lines = [l.strip() for l in text.replace("\r", "").split("\n")]
                target = next((l for l in lines if l and not l.startswith("#")), "")
                if target:
                    payload, final_url, _ = _get_bytes(urljoin(final_url, target), timeout)
                    text = decode_payload(payload)
            return (_media_sequence(text), _last_segment(text))
        except Exception:
            return None
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        first = list(ex.map(snapshot, selected))
    time.sleep(wait_seconds)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        second = list(ex.map(snapshot, selected))
    kept = []
    for item, a, b in zip(selected, first, second):
        if a is None or b is None:
            continue
        if a[0] is not None and b[0] is not None and b[0] <= a[0] and a[1] == b[1]:
            continue
        if a[0] is None and a[1] and a[1] == b[1]:
            continue
        kept.append(item)
    print("[CHECK] 新鲜度复检 {} -> {} 条".format(len(selected), len(kept)), flush=True)
    return kept


def _entry_with_quality(verified: VerifiedEntry) -> Entry:
    attrs = verified.entry.attr_dict()
    attrs["x-latency-ms"] = str(verified.probe.latency_ms)
    attrs["x-speed-kbps"] = str(verified.probe.speed_kbps)
    if verified.probe.resolution:
        attrs["x-resolution"] = verified.probe.resolution
    return Entry(verified.entry.name, verified.entry.url, tuple(sorted(attrs.items())))


def _channel_count(text: str) -> int:
    return len({channel_key(entry.name) for entry in parse_m3u(text)})


def load_sources(path: Path) -> List[Dict[str, object]]:
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    return [source for source in data["sources"] if source.get("enabled", True)]


def build(
    source_file: Path,
    output: Path,
    timeout: int = 5,
    workers: int = 48,
    per_channel: int = 3,
    candidate_limit: int = 4,
    min_retention_ratio: float = 0.5,
    min_speed_kbps: int = 1000,
) -> int:
    texts: List[str] = []
    failures: List[str] = []
    for source in load_sources(source_file):
        name, url = str(source["name"]), str(source["url"])
        try:
            text = fetch(url, timeout=timeout)
            count = len(parse_m3u(text))
            if count == 0:
                raise ValueError("没有找到频道")
            texts.append(text)
            print("[OK] {}: {} 个条目".format(name, count))
        except Exception as error:  # Continue when one upstream is temporarily down.
            failures.append("{}: {}".format(name, error))
            print("[WARN] {}: {}".format(name, error), file=sys.stderr)

    if not texts:
        raise RuntimeError("所有上游源均不可用")
    entries = aggregate(texts)
    if not entries:
        raise RuntimeError("过滤后没有可写入的中国大陆频道")
    verified = _probe_candidates(entries, timeout, workers, candidate_limit, min_speed_kbps)
    # Freshness-check backups too, then trim: if the fastest source stops
    # advancing, the next verified source for that channel takes its place
    # instead of the channel disappearing until the next scheduled build.
    pooled = recheck_freshness(
        select_verified(verified, per_channel=max(per_channel, 3)), timeout, workers
    )
    selected = []
    per_channel_counts: Dict[str, int] = {}
    for item in pooled:
        key = channel_key(item.entry.name)
        if per_channel_counts.get(key, 0) >= per_channel:
            continue
        per_channel_counts[key] = per_channel_counts.get(key, 0) + 1
        selected.append(item)
    if not selected:
        raise RuntimeError("没有直播源通过连续媒体分片验证")
    rendered_entries = [_entry_with_quality(item) for item in selected]
    new_text = render(rendered_entries)

    if output.exists() and min_retention_ratio > 0:
        previous_text = output.read_text(encoding="utf-8")
        previous_channels = _channel_count(previous_text)
        current_channels = _channel_count(new_text)
        minimum = math.ceil(previous_channels * min_retention_ratio)
        if previous_channels and current_channels < minimum:
            raise RuntimeError(
                "健康频道从 {} 降至 {}，低于安全阈值 {}，保留上一版订阅".format(
                    previous_channels, current_channels, minimum
                )
            )
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(new_text)
    temporary.replace(output)
    print(
        "[DONE] {}: {} 个频道，{} 条优质线路".format(
            output, _channel_count(new_text), len(rendered_entries)
        )
    )
    if failures:
        print("[INFO] {} 个上游暂时失败，已使用其余上游生成".format(len(failures)))
    return len(rendered_entries)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sources", type=Path, default=Path("sources.json"))
    parser.add_argument("--output", type=Path, default=Path("dist/china.m3u8"))
    parser.add_argument("--timeout", type=int, default=5)
    parser.add_argument("--workers", type=int, default=48)
    parser.add_argument("--per-channel", type=int, default=1)
    parser.add_argument("--candidate-limit", type=int, default=4)
    parser.add_argument("--min-speed-kbps", type=int, default=1000)
    parser.add_argument("--min-retention-ratio", type=float, default=0.5)
    parser.add_argument(
        "--force",
        action="store_true",
        help="忽略上一版健康频道数量安全阈值",
    )
    args = parser.parse_args()
    build(
        args.sources,
        args.output,
        timeout=args.timeout,
        workers=args.workers,
        per_channel=args.per_channel,
        candidate_limit=args.candidate_limit,
        min_retention_ratio=0 if args.force else args.min_retention_ratio,
        min_speed_kbps=args.min_speed_kbps,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
